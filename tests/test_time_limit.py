"""Offline test: the run ends on its own before its time limit.

The platform kills a run at its timeout (status TIMED-OUT, whatever was in
flight lost). The batch path now stops 36 seconds before it, on its own, with
every stored row charged and its place saved, so the run ends SUCCEEDED and a
resurrect continues. Checked here on a clock the test moves by hand:

- nothing is fetched and no row is started once the clock has run out;
- the status message is the shared package's standard text;
- a run whose timeout leaves no working time does nothing and charges nothing;
- a fetch the clock cuts is not an error row, and the page is read again later;
- the business-email lookup is cut by the clock and its row is not stored;
- the page fetcher itself: attempt timeouts are cut to the time left, and no
  attempt or back-off starts once the time is up.
"""
from __future__ import annotations

import asyncio
import sys
import types

from _fakes import (  # noqa: E402
    BASE, LISTING, PROFILE, REVIEW, FakeActor, FakeClock, Site, _TimedRunState, check, finish, identity, run_main,
)
from apify_run_state import RunClock  # noqa: E402

from src import fetcher as F  # noqa: E402
from src import main as M  # noqa: E402

TIME_TEXT = "Stopped at the time limit after"
STANDARD_TAIL = ("Everything charged was delivered. Resurrect the run to continue where it stopped, "
                 "or start it with a longer timeout.")


def profiles_site(clock, n=6, *, declared=10, first=10, seconds=2.0) -> tuple[Site, list[str]]:
    site = Site(clock, seconds)
    slugs = [f"agency-{i}" for i in range(n)]
    for slug in slugs:
        site.add_profile(slug, declared=declared, first=first)
    return site, slugs


# --------------------------------------------------------------------------- 1. profiles: stops on its own
clock = FakeClock()
site, slugs = profiles_site(clock)
run_input = {"mode": "profiles", "profileUrls": slugs, "maxReviewsPerProfile": 10}
# 100 s timeout: the clock gives 64 s of work. Six page fetches take 12 s, then
# every row takes 2 s (one push, one charge).
actor = FakeActor(run_input, timeout_in=100, clock=clock, step=1.0)
started = clock.now
guard = run_main(actor, site)

check("time limit: the run was started with the 36 s margin",
      _TimedRunState.last_kwargs.get("margin") == M.EXIT_MARGIN_SECONDS == 36.0)
check("time limit: the margin keeps every attempt out of the last 35 s",
      M.EXIT_MARGIN_SECONDS - F.ATTEMPT_GRACE_SECONDS >= 35.0)
check("time limit: 25 rows were delivered before the clock ran out", len(actor.rows) == 25, len(actor.rows))
check("time limit: every stored row was charged",
      actor.billed.get(PROFILE) == 3 and actor.billed.get(REVIEW) == 22, dict(actor.billed))
check("time limit: store, then charge, row by row",
      [c[0] for c in actor.calls] == ["push", "charge"] * 25)
check("time limit: nothing ran after the clock ran out", clock.now - started <= 64.0, clock.now - started)
check("time limit: no error row", actor.errors() == [])
terminal = actor.terminal()
check("time limit: one terminal status, the standard text",
      len(terminal) == 1 and terminal[0] == f"{TIME_TEXT} 2 of 6 profile(s) and 25 row(s). {STANDARD_TAIL}",
      terminal)
check("time limit: the status is also a log line", any(TIME_TEXT in t for t in actor.log.texts()))
check("time limit: no 'Done.' status", not any(s.startswith("Done.") for s, _ in actor.statuses))
state = actor.kv.get("RUN_STATE") or {}
check("time limit: the place was saved", state.get("done") == ["agency-0", "agency-1"] and state.get("finished") is False,
      state)
check("time limit: the free-tier guard was closed", guard.closed)
check("time limit: the guard was told about every charge", len(guard.recorded) == 25)

# A resurrect with enough time finishes the job: nothing twice.
again = actor.restart()
site2, _ = profiles_site(clock)
run_main(again, site2)
keys = [identity(r) for r in again.results()]
check("time limit, resurrect: 66 rows, none twice", len(keys) == 66 and len(set(keys)) == 66, len(keys))
check("time limit, resurrect: charged once per row",
      again.billed.get(PROFILE) == 6 and again.billed.get(REVIEW) == 60, dict(again.billed))
check("time limit, resurrect: the two finished profiles were not read again",
      not any(s in u for u in site2.calls for s in ("agency-0", "agency-1")), site2.calls)
check("time limit, resurrect: ends Done with the running total",
      again.terminal() == ["Done. 66 row(s) collected."], again.terminal())
check("time limit, resurrect: says it continued",
      any(t.startswith("Continuing after a restart:") for t in again.log.texts()))

# --------------------------------------------------------------------------- 2. short timeouts work like main
# A container that starts with under SHORT_RUN_SECONDS left is a short run: it
# works until 2 s before the timeout and starts what `main` would start (the
# QA lead's rule of 2026-12-16; before it, these runs fetched nothing while
# `main` returned rows). It may end TIMED-OUT on the platform, as `main` does.
clock = FakeClock()
site, slugs = profiles_site(clock)
actor = FakeActor({"mode": "profiles", "profileUrls": slugs}, timeout_in=45, clock=clock, step=1.0)
started = clock.now
run_main(actor, site)
check("short timeout: the run is started with the 2 s margin",
      _TimedRunState.last_kwargs.get("margin") == M.SHORT_MARGIN_SECONDS == 2.0)
check("short timeout: rows are delivered (main returns rows here)", len(actor.results()) == 16, len(actor.results()))
check("short timeout: store, then charge, row by row",
      [c[0] for c in actor.calls] == ["push", "charge"] * 16)
check("short timeout: every stored row was charged",
      actor.billed.get(PROFILE) == 2 and actor.billed.get(REVIEW) == 14, dict(actor.billed))
check("short timeout: nothing ran past the timeout (a row may start in the last 2 s, as on main)",
      clock.now - started <= 45.0, clock.now - started)
check("short timeout: no fetch was started with under 2 s left",
      all(left is None or left >= F.ATTEMPT_MIN_SECONDS for left in site.left_at_call))
check("short timeout: the start says the limit is short and promises no clean stop",
      any(t.startswith("Starting: 6 company profile(s)") and "The time limit is short (about " in t
          and "may end as timed out" in t for t in actor.log.texts()), actor.log.texts()[:3])
check("short timeout: no 'close to the time limit' promise of a clean stop",
      not any(t.startswith("Close to the time limit") for t in actor.log.texts()))
again = actor.restart(timeout_in=600)
site2, _ = profiles_site(clock)
run_main(again, site2)
keys = [identity(r) for r in again.results()]
check("short timeout, resurrect with a long timeout: 66 rows, none twice",
      len(keys) == 66 and len(set(keys)) == 66, len(keys))
check("short timeout, resurrect: charged once per row",
      again.billed.get(PROFILE) == 6 and again.billed.get(REVIEW) == 60, dict(again.billed))
check("short timeout, resurrect: uses the normal 36 s margin again",
      _TimedRunState.last_kwargs.get("margin") == M.EXIT_MARGIN_SECONDS)

# Killed at the timeout (TIMED-OUT, no clean-up): the resurrect still stores
# and charges nothing twice.
clock = FakeClock()
site, slugs = profiles_site(clock, n=3)
actor = FakeActor({"mode": "profiles", "profileUrls": slugs}, timeout_in=30, clock=clock, step=1.0,
                  kill_at=("charge", 9))
run_main(actor, site)
check("short timeout, killed: rows stored before the kill are kept", len(actor.results()) == 9, len(actor.results()))
again = actor.restart(timeout_in=600, kill_at=None)
site2, _ = profiles_site(clock, n=3)
run_main(again, site2)
keys = [identity(r) for r in again.results()]
check("short timeout, killed, resurrect: 33 rows, none twice", len(keys) == 33 and len(set(keys)) == 33, len(keys))
check("short timeout, killed, resurrect: nothing charged twice (the row stored at the kill stays "
      "unbilled, as on main)",
      again.billed.get(PROFILE) == 3 and again.billed.get(REVIEW) == 29, dict(again.billed))

# At the bound and above it, the normal rule holds.
clock = FakeClock()
site, slugs = profiles_site(clock)
actor = FakeActor({"mode": "profiles", "profileUrls": slugs}, timeout_in=M.SHORT_RUN_SECONDS + 4, clock=clock,
                  step=1.0)
run_main(actor, site)
check("bound: a run with more than SHORT_RUN_SECONDS left keeps the 36 s margin",
      _TimedRunState.last_kwargs.get("margin") == M.EXIT_MARGIN_SECONDS
      and not any("time limit is short" in t for t in actor.log.texts()))

# --------------------------------------------------------------------------- 3. review pages stop at the clock
clock = FakeClock()
site = Site(clock, 2.0)
site.add_profile("deep", declared=40, first=10, per_page=10)
# 100 s timeout: 64 s of work. Profile 2 s, 11 rows 22 s (t=24); page 2 (t=26),
# 10 rows (t=46); page 3 starts with 18 s left (t=48); its rows stop with
# under 3 s left; page 4 would need 15 s.
actor = FakeActor({"mode": "profiles", "profileUrls": ["deep"]}, timeout_in=100, clock=clock, step=1.0)
run_main(actor, site)
check("review pages: no further page is asked for with under 15 s left",
      site.calls == [f"{BASE}/profile/deep.md", f"{BASE}/profile/deep.md?page=2", f"{BASE}/profile/deep.md?page=3"]
      and all(left >= 15.0 for url, left in zip(site.calls, site.left_at_call) if "?page=" in url),
      (site.calls, site.left_at_call))
check("review pages: the rows read are delivered and charged",
      len(actor.rows) == 28 and actor.billed.get(REVIEW) == 27, (len(actor.rows), dict(actor.billed)))
check("review pages: stopped at the time limit, profile not finished",
      actor.terminal() == [f"{TIME_TEXT} 0 of 1 profile(s) and 28 row(s). {STANDARD_TAIL}"], actor.terminal())
check("review pages: no fetch was started with under 2 s left",
      all(left is None or left >= F.ATTEMPT_MIN_SECONDS for left in site.left_at_call))
again = actor.restart()
site2 = Site(clock, 2.0)
site2.add_profile("deep", declared=40, first=10, per_page=10)
run_main(again, site2)
keys = [identity(r) for r in again.results()]
check("review pages, resurrect: 41 rows, none twice", len(keys) == 41 and len(set(keys)) == 41, len(keys))
check("review pages, resurrect: 1 profile and 40 reviews charged",
      again.billed.get(PROFILE) == 1 and again.billed.get(REVIEW) == 40, dict(again.billed))

# --------------------------------------------------------------------------- 4. a fetch cut by the clock
clock = FakeClock()
site, slugs = profiles_site(clock, n=3)
site.slow[f"{BASE}/profile/agency-1.md"] = 500.0      # never answers in time
actor = FakeActor({"mode": "profiles", "profileUrls": slugs}, timeout_in=120, clock=clock, step=1.0)
run_main(actor, site)
check("cut fetch: no error row for a page the clock cut", actor.errors() == [], actor.errors())
check("cut fetch: stopped at the time limit", any(TIME_TEXT in s for s in actor.terminal()), actor.terminal())
check("cut fetch: nothing stored after the clock ran out", actor.rows == [], len(actor.rows))
again = actor.restart()
site2, _ = profiles_site(clock, n=3)
run_main(again, site2)
check("cut fetch, resurrect: the page is read again and everything is delivered",
      len(again.results()) == 33 and again.billed.get(PROFILE) == 3, (len(again.results()), dict(again.billed)))

# --------------------------------------------------------------------------- 5. directory mode
clock = FakeClock()
site = Site(clock, 2.0)
url = site.add_directory("web-developers", "web", [50])
actor = FakeActor({"mode": "directory", "directoryUrls": [url]}, timeout_in=100, clock=clock, step=1.0)
run_main(actor, site)
check("directory: 30 listings fit before the clock ran out", len(actor.rows) == 30, len(actor.rows))
check("directory: each one charged", actor.billed.get(LISTING) == 30, dict(actor.billed))
check("directory: stopped at the time limit, page not finished",
      actor.terminal() == [f"{TIME_TEXT} 0 of 1 directory page(s) and 30 row(s). {STANDARD_TAIL}"], actor.terminal())
again = actor.restart()
site2 = Site(clock, 2.0)
site2.add_directory("web-developers", "web", [50])
run_main(again, site2)
keys = [identity(r) for r in again.results()]
check("directory, resurrect: 50 listings, no company twice", len(keys) == 50 and len(set(keys)) == 50, len(keys))
check("directory, resurrect: 50 listing events", again.billed.get(LISTING) == 50, dict(again.billed))

# A directory page the clock cut mid-read is not delivered in part.
clock = FakeClock()
site = Site(clock, 2.0)
url = site.add_directory("web-developers", "web", [50, 50])
site.slow[f"{url}?page=2"] = 500.0
actor = FakeActor({"mode": "directory", "directoryUrls": [url], "maxPagesPerDirectory": 2}, timeout_in=200,
                  clock=clock, step=0.1)
run_main(actor, site)
check("directory, cut page: no error row, nothing stored late",
      actor.errors() == [] and len(actor.rows) == 0, (actor.errors(), len(actor.rows)))


# --------------------------------------------------------------------------- 6. the business-email lookup
def lookup_taking(seconds: float, clock: FakeClock, seen: list):
    async def enrich(rows, *, actor_input, actor, time_left=None, **_kw):
        seen.append(time_left)
        if time_left is not None and seconds > time_left:
            clock.advance(max(0.0, time_left))
            raise M.EnrichCut()
        clock.advance(seconds)
        return [{**rows[0], "business_email_status": "not_found"}]
    return enrich


clock = FakeClock()
site = Site(clock, 2.0)
url = site.add_directory("web-developers", "web", [5])
seen: list = []
# 136 s timeout: 100 s of work. The small page is read three times (6 s). Row 1:
# lookup 60 s, stored and charged by t=68. Row 2 starts with 32 s left (enough
# to start), but its lookup needs 60 s and is cut 3 s before the end.
actor = FakeActor({"mode": "directory", "directoryUrls": [url], "enrichBusinessEmail": True}, timeout_in=136,
                  clock=clock, step=1.0)
run_main(actor, site, enrich=lookup_taking(60.0, clock, seen))
check("add-on: the lookup is handed the time left, less the time to store the row",
      seen == [91.0, 29.0], seen)
check("add-on: the row whose lookup was cut is not stored", len(actor.rows) == 1, len(actor.rows))
check("add-on: one row, one charge", actor.billed.get(LISTING) == 1, dict(actor.billed))
check("add-on: stopped at the time limit", any(TIME_TEXT in s for s in actor.terminal()), actor.terminal())
check("add-on: the work ended before the clock ran out", clock.now - 1000.0 <= 100.0, clock.now - 1000.0)

clock = FakeClock()
site = Site(clock, 2.0)
url = site.add_directory("web-developers", "web", [5])
seen = []
# A lookup is not started with under 30 s left.
actor = FakeActor({"mode": "directory", "directoryUrls": [url], "enrichBusinessEmail": True}, timeout_in=110,
                  clock=clock, step=1.0)
run_main(actor, site, enrich=lookup_taking(40.0, clock, seen))
check("add-on: no lookup is started with under 30 s left", len(seen) == 1 and len(actor.rows) == 1, (seen, len(actor.rows)))


# --------------------------------------------------------------------------- 7. the page fetcher and the clock
class _Session:
    """Stands in for curl_cffi's AsyncSession; records the timeout of each attempt."""

    timeouts: list = []
    clock: FakeClock | None = None
    outcome = "raise"

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, **kwargs):
        _Session.timeouts.append(kwargs.get("timeout"))
        if _Session.outcome == "ok":
            return types.SimpleNamespace(status_code=200, text="hello Pricing, Services", headers={})

        class ConnectTimeout(Exception):
            pass
        if _Session.clock is not None:
            _Session.clock.advance(kwargs.get("timeout") or 0)
        raise ConnectTimeout("timed out")


async def fetch_with(clock_obj, outcome="raise", **kwargs):
    fake = types.ModuleType("curl_cffi.requests")
    fake.AsyncSession = _Session
    real_module = sys.modules.get("curl_cffi.requests")
    sys.modules["curl_cffi.requests"] = fake
    _Session.timeouts = []
    _Session.outcome = outcome
    slept: list = []
    real_sleep = F.asyncio.sleep

    async def fake_sleep(seconds):
        slept.append(seconds)

    F.asyncio.sleep = fake_sleep
    try:
        fetcher = F.ClutchFetcher(proxy_urls={"direct": None, "unblocker": None})
        result = await fetcher.fetch("https://clutch.co/profile/x.md", clock=clock_obj, **kwargs)
    finally:
        F.asyncio.sleep = real_sleep
        if real_module is not None:
            sys.modules["curl_cffi.requests"] = real_module
        else:
            sys.modules.pop("curl_cffi.requests", None)
    return result, list(_Session.timeouts), slept


fake = FakeClock()
_Session.clock = fake
result, timeouts, slept = asyncio.run(fetch_with(RunClock(10.0, clock=fake), outcome="ok"))
check("fetcher: an attempt's timeout is cut to the time left", timeouts == [10.0] and result.ok, timeouts)

fake = FakeClock()
_Session.clock = fake
result, timeouts, slept = asyncio.run(fetch_with(RunClock(10.0, clock=fake)))
check("fetcher: one attempt, then the time is up", timeouts == [10.0], timeouts)
check("fetcher: the fetch comes back cut, not as an error", result.cut and not result.ok and result.text == "")
check("fetcher: no back-off once the time is up", all(s < 0.1 for s in slept), slept)

fake = FakeClock()
_Session.clock = fake
result, timeouts, slept = asyncio.run(fetch_with(RunClock(1.0, clock=fake)))
check("fetcher: no attempt with under 2 s left", timeouts == [] and result.cut, timeouts)

fake = FakeClock()
_Session.clock = fake
result, timeouts, slept = asyncio.run(fetch_with(RunClock(100.0, clock=fake)))
check("fetcher: attempts stop when the clock runs out (40 + 40 + 20 s)", timeouts == [40, 40, 20.0], timeouts)
check("fetcher: cut after the last attempt it had time for", result.cut)

_Session.clock = None
result, timeouts, slept = asyncio.run(fetch_with(None))
check("fetcher: without a clock, three attempts per tier at 40 s, as before", timeouts == [40] * 6, timeouts)
check("fetcher: without a clock, the old timeout text", (not result.cut) and result.error == F.ERR_TIMEOUT, result.error)
check("fetcher: the cut text is not the 40 s timeout text", F.ERR_OUT_OF_TIME != F.ERR_TIMEOUT)

result, timeouts, slept = asyncio.run(fetch_with(RunClock(None), outcome="ok"))
check("fetcher: an unlimited clock changes nothing", timeouts == [40] and result.ok, timeouts)

# --------------------------------------------------------------------------- the one-time proxy setup
class _ProxyActor:
    """Only what build_fetcher uses: a log and the proxy configuration call."""

    def __init__(self, *, hang: bool = False, url: str | None = "http://proxy.invalid:8000") -> None:
        self.log = FakeActor().log
        self.hang = hang
        self.url = url

    async def create_proxy_configuration(self, **_kwargs):
        if self.hang:
            await asyncio.sleep(3600)
        url = self.url

        class _Cfg:
            async def new_url(self):
                return url
        return _Cfg()


built = asyncio.run(F.build_fetcher(_ProxyActor()))
check("proxy setup: both tiers when the setup answers", list(built.proxy_urls) == ["direct", "unblocker"],
      list(built.proxy_urls))
stuck = _ProxyActor(hang=True)
built = asyncio.run(F.build_fetcher(stuck, setup_timeout=1.0))
check("proxy setup: a setup that never answers is given up after its time limit",
      list(built.proxy_urls) == ["direct"], list(built.proxy_urls))
check("proxy setup: given up with the same warning as a failed setup, type only",
      any("proxy is unavailable (TimeoutError)" in t for t in stuck.log.texts()), stuck.log.texts())
check("proxy setup: the default limit is 30 s and the batch run caps it by its clock",
      F.PROXY_SETUP_SECONDS == 30.0 and "state.clock.capped(PROXY_SETUP_SECONDS)" in
      (M.__file__ and open(M.__file__).read()))

finish("time-limit")
