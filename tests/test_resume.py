"""Offline test: a restarted run carries on where it stopped.

A migration, a forced reboot, or a resurrect after an abort, a timeout or a
failure gives the run a new container with the same input, the same dataset,
the same key-value store and the same charge counters. Before, the Actor
started over: the same rows stored twice and charged twice. Checked here, for
every way a container can end:

- hard kill (no warning, nothing saved at that moment), also with the SDK's
  own charge counter behind after the restart, and with a dataset listing that
  has not caught up;
- graceful abort and migration (the place is saved, in-flight work abandoned);
- a finished run resurrected: nothing is fetched, stored or charged;
- directory, profiles and search modes, a URL given twice, maxItems.

The yardstick is always the clean run of the same input: the restarted run
must end with the same rows and the same charged events, nothing twice.
"""
from __future__ import annotations

import asyncio
from collections import Counter

from _fakes import (  # noqa: E402
    BASE, LISTING, PROFILE, REVIEW, ROW_FEE, FakeActor, FakeClock, Site, check, finish, identity, run_main,
)

from src import main as M  # noqa: E402


def site_profiles() -> Site:
    site = Site()
    site.add_profile("alpha", declared=25, first=10)       # pages 2 and 3
    site.add_profile("beta", declared=3, first=3)
    site.add_profile("gamma", declared=12, first=10)       # page 2
    site.add_profile("delta", declared=0, first=0)
    return site


PROFILES_INPUT = {"mode": "profiles", "profileUrls": ["alpha", "beta", "gamma", "delta", "missing"]}


def same_rows(actor: FakeActor, clean: FakeActor) -> bool:
    return Counter(identity(r) for r in actor.results()) == Counter(identity(r) for r in clean.results())


def events(actor: FakeActor) -> dict:
    return {e: n for e, n in actor.billed.items() if e != ROW_FEE}


# --------------------------------------------------------------------------- the clean run (the yardstick)
clean = FakeActor(PROFILES_INPUT)
clean_site = site_profiles()
run_main(clean, clean_site)
check("clean: 44 result rows and one error row", len(clean.results()) == 44 and len(clean.errors()) == 1,
      (len(clean.results()), len(clean.errors())))
check("clean: 4 profiles and 40 reviews charged", events(clean) == {PROFILE: 4, REVIEW: 40}, events(clean))
check("clean: ends Done", clean.terminal() == ["Done. 44 row(s) collected."], clean.terminal())
check("clean: the only key-value record is the finished mark, written once",
      clean.kv_writes == ["RUN_STATE"] and clean.kv["RUN_STATE"]["finished"] is True, clean.kv_writes)
check("clean: no 'Continuing after a restart' line",
      not any("Continuing after a restart" in t for t in clean.log.texts()))

# --------------------------------------------------------------------------- hard kill, at several points
for kind, at in (("push", 1), ("push", 2), ("push", 12), ("push", 30), ("push", 44), ("charge", 1), ("charge", 12),
                 ("charge", 37)):
    first = FakeActor(PROFILES_INPUT, kill_at=(kind, at))
    run_main(first, site_profiles())
    stored_before = len(first.results())
    second = first.restart()
    site = site_profiles()
    run_main(second, site)
    label = f"hard kill at {kind} {at}"
    check(f"{label}: same rows as a clean run, none twice", same_rows(second, clean),
          (len(second.results()), len(clean.results())))
    if kind == "push":
        check(f"{label}: same charged events as a clean run", events(second) == events(clean), events(second))
    else:
        # Known and accepted: the one row stored just before the kill was not
        # charged yet, and is not charged after the restart either.
        short = sum(events(clean).values()) - sum(events(second).values())
        check(f"{label}: the one row stored but not yet charged stays uncharged, nothing else differs",
              short == 1 and stored_before == at, (short, stored_before))
    check(f"{label}: the restart ends Done with the full count",
          second.terminal() == ["Done. 44 row(s) collected."], second.terminal())

# The SDK's own counter can be behind after a restart; the dataset still decides.
first = FakeActor(PROFILES_INPUT, kill_at=("push", 20))
run_main(first, site_profiles())
second = first.restart(sdk_remembers=False)
run_main(second, site_profiles())
check("hard kill, SDK counter behind: same rows, same events",
      same_rows(second, clean) and events(second) == events(clean), events(second))

# A dataset listing that has not caught up is read again before anything is fetched.
first = FakeActor(PROFILES_INPUT, kill_at=("push", 20))
run_main(first, site_profiles())
second = first.restart()
second.dataset.lag_reads, second.dataset.lag_rows = 1, 4
run_main(second, site_profiles())
check("hard kill, lagging listing: same rows, none twice",
      same_rows(second, clean) and events(second) == events(clean), len(second.results()))
check("hard kill, lagging listing: the dataset was read again", second.dataset.reads >= 2, second.dataset.reads)
check("restart: only two small fields of each row are read on the platform",
      second.dataset.fields_asked[0] == ["result_type", "profile_url"], second.dataset.fields_asked[:1])


# --------------------------------------------------------------------------- graceful abort and migration
def run_with_event(event: str, *, at_url: str, every_s=0.0):
    """Fire a platform event while the fetch of `at_url` is in flight."""
    actor = FakeActor(PROFILES_INPUT)
    site = site_profiles()
    site.hang.add(at_url)

    async def before(url):
        if url == at_url:
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(actor.emit(event)))

    site.before_fetch = before
    run_main(actor, site, every_s=every_s)
    return actor, site


# The abort lands while the third review page of the first profile is being read.
actor, site = run_with_event("aborting", at_url=f"{BASE}/profile/alpha.md?page=3")
check("abort: the run stopped at once, with what it had delivered",
      len(actor.results()) == 21 and events(actor) == {PROFILE: 1, REVIEW: 20}, events(actor))
check("abort: says so, with how to continue",
      actor.terminal() == ["Aborted after 0 of 5 profile(s) and 21 row(s). "
                           "Resurrect the run to continue where it stopped."], actor.terminal())
check("abort: the place was saved", actor.kv["RUN_STATE"]["finished"] is False)
second = actor.restart()
site2 = site_profiles()
run_main(second, site2)
check("abort, resurrect: same rows as a clean run", same_rows(second, clean), len(second.results()))
check("abort, resurrect: same charged events", events(second) == events(clean), events(second))
check("abort, resurrect: one error row, as in a clean run", len(second.errors()) == 1, len(second.errors()))

# The same on a later profile: the finished ones are skipped after the restart.
actor, site = run_with_event("aborting", at_url=f"{BASE}/profile/gamma.md?page=2")
check("abort, later: two profiles were finished and saved",
      actor.kv["RUN_STATE"]["done"] == ["alpha", "beta"], actor.kv["RUN_STATE"])
second = actor.restart()
site2 = site_profiles()
run_main(second, site2)
check("abort, later, resurrect: finished profiles are not read again",
      not any("alpha" in u or "beta" in u for u in site2.calls), site2.calls)
check("abort, later, resurrect: same rows and events as a clean run",
      same_rows(second, clean) and events(second) == events(clean), events(second))

actor, site = run_with_event("migrating", at_url=f"{BASE}/profile/alpha.md?page=3")
check("migration: the run asked for its reboot", actor.rebooted == 1, actor.rebooted)
check("migration: status says the run continues, and is not terminal",
      actor.statuses[-1] == ("Moving to another server after 0 of 5 profile(s) and 21 row(s); "
                             "the run continues automatically.", False), actor.statuses[-1:])
second = actor.restart(sdk_remembers=False)
run_main(second, site_profiles())
check("migration, new server: same rows and events as a clean run",
      same_rows(second, clean) and events(second) == events(clean), events(second))
check("migration, new server: ends Done", second.terminal()[-1] == "Done. 44 row(s) collected.", second.terminal())

# --------------------------------------------------------------------------- a finished run resurrected
again = clean.restart()
site = site_profiles()
run_main(again, site)
check("finished run resurrected: nothing fetched", site.calls == [], site.calls)
check("finished run resurrected: nothing stored, nothing charged", again.pushed == [] and again.charges == [])
check("finished run resurrected: says so", again.terminal() == [M.FINISHED_MESSAGE], again.terminal())
check("finished run resurrected: totals unchanged",
      len(again.rows) == len(clean.rows) and events(again) == events(clean))

# --------------------------------------------------------------------------- an error row is not repeated
first = FakeActor({"mode": "profiles", "profileUrls": ["missing", "alpha"]})
site = site_profiles()
site.hang.add(f"{BASE}/profile/alpha.md?page=3")


async def abort_then(url):
    if url.endswith("alpha.md?page=3"):
        asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(first.emit("aborting")))

site.before_fetch = abort_then
run_main(first, site)
second = first.restart()
run_main(second, site_profiles())
check("failed profile: its error row is not repeated after a restart", len(second.errors()) == 1, len(second.errors()))

# --------------------------------------------------------------------------- a URL given twice
TWICE = {"mode": "profiles", "profileUrls": ["alpha", "beta", "alpha"]}
clean_twice = FakeActor(TWICE)
run_main(clean_twice, site_profiles())
check("URL twice, clean: delivered and charged twice, as before",
      len(clean_twice.results()) == 56 and events(clean_twice) == {PROFILE: 3, REVIEW: 53}, events(clean_twice))
for at in (5, 31, 40, 55):
    first = FakeActor(TWICE, kill_at=("push", at))
    run_main(first, site_profiles(), every_s=0.0)
    second = first.restart()
    run_main(second, site_profiles())
    check(f"URL twice, hard kill at push {at}: same rows and events as its clean run",
          same_rows(second, clean_twice) and events(second) == events(clean_twice),
          (len(second.results()), events(second)))

# --------------------------------------------------------------------------- maxItems
CAPPED = {"mode": "profiles", "profileUrls": ["alpha", "beta"], "maxItems": 17}
clean_capped = FakeActor(CAPPED)
run_main(clean_capped, site_profiles())
first = FakeActor(CAPPED, kill_at=("push", 9))
run_main(first, site_profiles())
second = first.restart()
run_main(second, site_profiles())
check("maxItems: a restarted run stops at the same count",
      len(second.results()) == 17 == len(clean_capped.results()) and same_rows(second, clean_capped),
      len(second.results()))
check("maxItems: ends Done", second.terminal() == ["Done. 17 row(s) collected."], second.terminal())


# --------------------------------------------------------------------------- directory mode
def site_directories() -> Site:
    site = Site()
    site.add_directory("web-developers", "web", [50, 30, 0])
    site.add_directory("seo", "seo", [48, 20])
    # The second directory's page 2 repeats ten companies of the first directory.
    from _fakes import directory_html
    site.pages[f"{BASE}/seo?page=2"] = directory_html("web", 10, 45) + directory_html("seo", 20, 48)
    return site


DIR_INPUT = {"mode": "directory", "directoryUrls": [f"{BASE}/web-developers", "seo"], "maxPagesPerDirectory": 3}
clean_dir = FakeActor(DIR_INPUT)
run_main(clean_dir, site_directories())
check("directory, clean: 148 companies, each once", len(clean_dir.results()) == 148
      and len({identity(r) for r in clean_dir.results()}) == 148, len(clean_dir.results()))
check("directory, clean: 148 listing events", events(clean_dir) == {LISTING: 148}, events(clean_dir))
for kind, at in (("push", 1), ("push", 60), ("push", 100), ("push", 148), ("charge", 75)):
    first = FakeActor(DIR_INPUT, kill_at=(kind, at))
    run_main(first, site_directories(), every_s=0.0)
    second = first.restart()
    site = site_directories()
    run_main(second, site)
    label = f"directory, hard kill at {kind} {at}"
    check(f"{label}: same companies as a clean run, none twice", same_rows(second, clean_dir), len(second.results()))
    expected = 148 if kind == "push" else 147
    check(f"{label}: listing events", events(second) == {LISTING: expected}, events(second))
first = FakeActor(DIR_INPUT, kill_at=("push", 100))
run_main(first, site_directories(), every_s=0.0)
second = first.restart()
site = site_directories()
run_main(second, site)
check("directory, restart: pages finished before the kill are not read again",
      f"{BASE}/web-developers.md" not in site.calls and f"{BASE}/web-developers?page=2" not in site.calls, site.calls)
check("directory, restart: the status counts pages of the whole run",
      second.terminal() == ["Done. 148 row(s) collected."], second.terminal())

# --------------------------------------------------------------------------- search mode
def site_search() -> Site:
    site = site_profiles()
    site.add_search("shopify", ["alpha", "beta", "missing"])
    site.add_search("brand", ["beta", "gamma"])
    return site


SEARCH_INPUT = {"mode": "search", "searchQueries": ["shopify", "brand"]}
clean_search = FakeActor(SEARCH_INPUT)
run_main(clean_search, site_search())
check("search, clean: three companies found and delivered",
      events(clean_search) == {PROFILE: 3, REVIEW: 40}, events(clean_search))
first = FakeActor(SEARCH_INPUT, kill_at=("push", 30))
run_main(first, site_search(), every_s=0.0)
second = first.restart()
site = site_search()
run_main(second, site)
check("search, restart: same rows and events as a clean run",
      same_rows(second, clean_search) and events(second) == events(clean_search), events(second))
check("search, restart: the searches are not run again", not any("/search?" in u for u in site.calls), site.calls)
check("search, restart: says it kept the list",
      any("the search found before the restart" in t for t in second.log.texts()))
first = FakeActor(SEARCH_INPUT, kill_at=("push", 5))
run_main(first, site_search())          # killed before any checkpoint was written
second = first.restart()
run_main(second, site_search())
check("search, restart without a checkpoint: searched again, same rows and events",
      same_rows(second, clean_search) and events(second) == events(clean_search), events(second))

# A search that finds nothing: the resurrect does nothing.
nothing = FakeActor({"mode": "search", "searchQueries": ["nobody"]})
site = site_search()
site.add_search("nobody", [])
run_main(nothing, site)
check("search, nothing found: the same error rows and status as before",
      nothing.terminal() == ["No company profiles matched those search queries."]
      and [r.get("error_type") for r in nothing.rows] == ["FetchError", "NoResults"],
      [r.get("error_type") for r in nothing.rows])
again = nothing.restart()
site = site_search()
run_main(again, site)
check("search, nothing found, resurrected: nothing fetched, no further error row",
      len(again.rows) == 2 and site.calls == [], (len(again.rows), site.calls))

# --------------------------------------------------------------------------- what the checkpoint holds
actor, site = run_with_event("aborting", at_url=f"{BASE}/profile/gamma.md?page=2")
record = actor.kv["RUN_STATE"]
check("checkpoint: version, fingerprint, finished units, cursor, finished flag only",
      sorted(record) == ["cursor", "done", "fingerprint", "finished", "v"], sorted(record))

finish("resume")
