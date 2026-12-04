"""Smoke test against the real Apify SDK, in local mode (no network, no token).

The other offline tests use a fake SDK. This one runs the Actor's real main()
in a child process on the installed SDK (apify 4.3.0 on this branch) with
local storage; only the page fetcher is replaced by the scripted site of
_fakes.py. It checks that the calls the batch run makes exist and behave on
this SDK: the dataset listing, the key-value store, the charging manager in
the SDK's local pay-per-event test mode (where every event without a price,
the row fee included, costs $1) with a spending limit, and a restart after a
hard kill between two rows, which must not store a row twice.

Local mode cannot show what only the platform does (charge counters that
survive a restart, the real event prices, a real migration); the fake-SDK
tests and the platform gate cover those. Exits non-zero on any failed check.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ACTOR_DIR = HERE.parent / "ApifyClutch"

CHILD = r'''
import asyncio, os, sys
sys.path.insert(0, os.environ["CLUTCH_ACTOR_DIR"])
sys.path.insert(0, os.environ["CLUTCH_TESTS_DIR"])
from _fakes import Site
from src import main as M

site = Site()
site.add_directory("web-developers", "web", [10])
site.add_profile("alpha", declared=25, first=10)
kill_at = int(os.environ.get("CLUTCH_KILL_AT_PUSH") or 0)
pushes = 0
real_push = M.Actor.push_data

async def push_data(*args, **kwargs):
    global pushes
    pushes += 1
    if kill_at and pushes == kill_at:
        os._exit(137)                      # a hard kill: no clean-up of any kind
    return await real_push(*args, **kwargs)

async def build_fetcher(_actor, **_kwargs):
    return site

M.build_fetcher = build_fetcher
M.Actor.push_data = push_data
asyncio.run(M.main())
'''

failures: list[str] = []
passes = 0


def check(name: str, cond: object, detail: object = "") -> None:
    global passes
    print(("PASS: " if cond else "FAIL: ") + name + ("" if cond or detail == "" else f" - {detail}"))
    if cond:
        passes += 1
    else:
        failures.append(name)


def write_input(storage: str, run_input: dict) -> None:
    store = Path(storage) / "key_value_stores" / "default"
    store.mkdir(parents=True, exist_ok=True)
    (store / "INPUT.json").write_text(json.dumps(run_input))


def run_child(storage: str, **env: str) -> dict:
    full = dict(os.environ)
    full.update({
        "CLUTCH_ACTOR_DIR": str(ACTOR_DIR),
        "CLUTCH_TESTS_DIR": str(HERE),
        "CRAWLEE_STORAGE_DIR": storage,
        "APIFY_LOCAL_STORAGE_DIR": storage,
        "APIFY_LOG_LEVEL": "INFO",
    })
    full.update(env)
    for name in ("APIFY_TOKEN", "APIFY_IS_AT_HOME", "ACTOR_RUN_ID", "APIFY_META_ORIGIN", "ACTOR_TIMEOUT_AT",
                 "APIFY_TIMEOUT_AT", "FREE_MAX", "SUPABASE_URL", "SUPABASE_KEY"):
        full.pop(name, None)
    done = subprocess.run([sys.executable, "-c", CHILD], env=full, capture_output=True, text=True, timeout=180,
                          cwd=str(ACTOR_DIR))
    return {"code": done.returncode, "log": done.stdout + done.stderr}


def dataset(storage: str) -> list:
    folder = Path(storage) / "datasets" / "default"
    rows = []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        if path.name.startswith("__"):
            continue
        rows.append(json.loads(path.read_text()))
    return rows


def record(storage: str, key: str):
    store = Path(storage) / "key_value_stores" / "default"
    for path in (store / key, store / f"{key}.json"):
        if path.is_file():
            return json.loads(path.read_text())
    return None


def listings(rows: list) -> list:
    return [r["profile_url"] for r in rows if r.get("result_type") == "listing"]


def main() -> None:
    import apify

    print(f"apify SDK {apify.__version__}, Python {sys.version.split()[0]}")
    check("the SDK this branch ships is installed", apify.__version__ == "4.3.0", apify.__version__)
    directory = {"mode": "directory", "directoryUrls": ["https://clutch.co/web-developers"]}

    # ---- a clean run, then the same run started again
    with tempfile.TemporaryDirectory() as storage:
        write_input(storage, directory)
        first = run_child(storage, CRAWLEE_PURGE_ON_START="1")
        rows = dataset(storage)
        check("clean run: exits 0", first["code"] == 0, first["log"][-1500:])
        check("clean run: 10 listings, none twice", len(listings(rows)) == 10 == len(set(listings(rows))),
              len(rows))
        check("clean run: says how many rows", "Run complete: 10 row(s) collected." in first["log"],
              first["log"][-800:])
        check("clean run: marked finished", (record(storage, "RUN_STATE") or {}).get("finished") is True,
              record(storage, "RUN_STATE"))
        check("clean run: no read, store or charge warnings", "Could not" not in first["log"], first["log"][-800:])
        again = run_child(storage, CRAWLEE_PURGE_ON_START="0")
        check("started again: nothing stored",
              again["code"] == 0 and len(dataset(storage)) == 10, (again["code"], again["log"][-600:]))
        check("started again: says the run had already finished",
              "This run had already finished. Nothing was fetched, stored or charged again." in again["log"])

    # ---- profiles with reviews: hard kill between two rows, restart on the same storage
    profiles = {"mode": "profiles", "profileUrls": ["alpha"], "maxReviewsPerProfile": 25}
    with tempfile.TemporaryDirectory() as storage:
        write_input(storage, profiles)
        first = run_child(storage, CRAWLEE_PURGE_ON_START="1", CLUTCH_KILL_AT_PUSH="8")
        check("killed run: died hard after 7 rows", first["code"] == 137 and len(dataset(storage)) == 7,
              (first["code"], len(dataset(storage)), first["log"][-600:]))
        second = run_child(storage, CRAWLEE_PURGE_ON_START="0")
        rows = dataset(storage)
        reviews = [(r.get("title"), r.get("review_date")) for r in rows if r.get("result_type") == "review"]
        check("restart: exits 0", second["code"] == 0, second["log"][-1500:])
        check("restart: says where it continues", "Continuing after a restart" in second["log"],
              second["log"][-800:])
        check("restart: one profile and 25 reviews, none twice",
              sum(r.get("result_type") == "profile" for r in rows) == 1 and len(reviews) == 25
              and len(set(reviews)) == 25, (len(rows), len(set(reviews))))

    # ---- a spending limit in the SDK's local pay-per-event test mode: a listing
    #      costs $1 and its row fee $1, so $9 pays for four rows and not a fifth
    with tempfile.TemporaryDirectory() as storage:
        write_input(storage, directory)
        capped = run_child(storage, CRAWLEE_PURGE_ON_START="1", ACTOR_TEST_PAY_PER_EVENT="1",
                           ACTOR_MAX_TOTAL_CHARGE_USD="9")
        rows = dataset(storage)
        check("capped run: exits 0", capped["code"] == 0, capped["log"][-1500:])
        check("capped run: exactly the 4 rows the $9 limit pays for", len(listings(rows)) == 4, len(rows))
        check("capped run: no error row", all(r.get("result_type") == "listing" for r in rows), rows[-1:])
        check("capped run: says the limit was reached", "the maximum cost per run" in capped["log"],
              capped["log"][-800:])
        check("capped run: place saved, not finished", (record(storage, "RUN_STATE") or {}).get("finished") is False,
              record(storage, "RUN_STATE"))
        check("capped run: no charge failed", "Could not charge" not in capped["log"], capped["log"][-800:])
        # Local mode forgets the charges when the process ends, so a second
        # process gets the limit anew; what it must still do is carry on
        # without delivering a listing twice.
        resumed = run_child(storage, CRAWLEE_PURGE_ON_START="0", ACTOR_TEST_PAY_PER_EVENT="1",
                            ACTOR_MAX_TOTAL_CHARGE_USD="9")
        rows = dataset(storage)
        check("capped run started again: 4 more, none twice",
              len(listings(rows)) == 8 and len(set(listings(rows))) == 8, (len(rows), resumed["log"][-600:]))

    if failures:
        print(f"\n{len(failures)} failure(s): {failures}", file=sys.stderr)
        sys.exit(1)
    print(f"\nAll {passes} real-SDK checks passed.")


if __name__ == "__main__":
    main()
