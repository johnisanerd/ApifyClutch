"""Offline test: live progress messages of a batch run.

A customer watching a run must always see that work is moving. Checked here
over the shared fakes (no network, no sleeps except the short real waits of
the heartbeat checks):

- a start message first, in the customer's terms;
- one message per page or profile as it finishes, with running counts;
- a message before a retry, and a "slow to answer" line from the fetcher;
- a heartbeat during one long await, so the longest gap between log lines
  stays under the heartbeat interval plus a margin;
- the restart message on a run that starts with rows already saved, and no
  row saved before the restart announced again as new;
- near-limit messages (time and spending limit) before the stop, and the end
  summary, including profiles whose page came back unreadable;
- no vendor, host, key or traceback text in any message;
- nothing at all in server (STANDBY) mode; a failing status update never
  fails the run.
"""
from __future__ import annotations

import asyncio
import gc
import logging
import math
import re
import sys
import time
import types
import warnings
from types import SimpleNamespace

from _fakes import (  # noqa: E402
    BASE, BRONZE, LEAKY, FakeActor, FakeClock, Site, check, finish, run_main,
)

from src import fetcher as F  # noqa: E402
from src import main as M  # noqa: E402
from src import progress as P  # noqa: E402

BUDGET_TEXT = ("the maximum cost per run, or your account's remaining usage limit, was reached. "
               "Everything charged was delivered. Raise the limit to get more.")
# Strings that must never be in a message: vendor and host names of the
# fetch path, key-like text, tracebacks, and the fakes' leak marker.
FORBIDDEN = ("proxy.internal", "s3cret", "token=", "upstream-vendor", "Traceback", "apify.com/v2",
             "curl_cffi", "impit")


def statuses(actor) -> list[str]:
    return [text for text, _ in actor.statuses]


def clean(actor, label: str) -> None:
    lines = actor.log.texts() + statuses(actor)
    bad = [line for line in lines for word in FORBIDDEN if word.lower() in line.lower()]
    check(f"{label}: no vendor, host, key or traceback text in any message", not bad, bad[:3])


# --------------------------------------------------------------------------- 1. profiles
clock = FakeClock()
site = Site(clock, 1.0)
urls = [site.add_profile(f"co-{i}", declared=15, first=10, per_page=5) for i in range(3)]
# A profile page that comes back without its company name (a known fault of
# some live pages): the row is kept and billed as before; the run says so.
site.pages[f"{BASE}/profile/co-1.md"] = "Pricing, Services\n\na page in a layout the parser cannot read"
actor = FakeActor({"mode": "profiles", "profileUrls": urls + ["missing-co"], "maxReviewsPerProfile": 12},
                  clock=clock, timeout_in=600)
run_main(actor, site)
log = actor.log.texts()
check("profiles: the first log line is the start message",
      log[0] == "Starting: 4 company profile(s), with up to 12 review(s) each, at most 1000 row(s).", log[:2])
check("profiles: the first status is the start message", statuses(actor)[0] == log[0], statuses(actor)[:1])
check("profiles: each profile page read is said with a running count",
      [t for t in log if t.startswith("Profile page ")] ==
      [f"Profile page {i} of 4 in batch 1 of 1 read." for i in range(1, 5)], log)
check("profiles: each review page is said with running counts",
      "Profile 1 of 4 (co-0): review page 2 read, 12 review(s) so far, 13 row(s) in total." in log, log)
check("profiles: each finished profile is said with running counts",
      "Profile 1 of 4 (co-0) done: 13 row(s) saved, 13 in total." in log
      and "Profile 3 of 4 (co-2) done: 13 row(s) saved, 27 in total." in log, log)
check("profiles: an unreadable profile page is said plainly",
      any(t.startswith("Profile 2 of 4 (co-1): the page came back in a layout this Actor could not fully read")
          for t in log), log)
check("profiles: its row is still delivered and billed as before",
      sum(1 for r in actor.results() if r.get("result_type") == "profile") == 3
      and actor.billed.get("profile-scraped") == 3, dict(actor.billed))
check("profiles: a profile that could not be read is said, with the reason",
      "Profile 4 of 4 (missing-co) could not be read: that page was not found on the site." in log, log)
summary = [t for t in log if t.startswith("Summary:")]
check("profiles: one end summary with what was delivered and what failed",
      summary == ["Summary: 3 profile(s) and 24 review(s) saved in this run. 1 profile(s) could not be read; "
                  "the error rows in the dataset say why. 1 profile page(s) came back in a layout this Actor "
                  "could not fully read (no company name found); those rows were saved as received."], summary)
check("profiles: the terminal status is unchanged", actor.terminal() == ["Done. 27 row(s) collected."],
      actor.terminal())
check("profiles: the old log lines are kept",
      "Collecting 4 company profile(s)." in log and "Chunk 1: 4 profile(s)." in log
      and "profile chunk returned 4 result(s)" in log and "Run complete: 27 row(s) collected." in log)
check("profiles: the batch start says what it waits for and how long",
      "Reading 4 company profile page(s) (batch 1 of 1), up to 5 at a time; a slow page can take up to "
      "40 s per try." in log, log)
clean(actor, "profiles")

# --------------------------------------------------------------------------- 2. directory, with a page read again
clock = FakeClock()
site = Site(clock, 1.0)
url = site.add_directory("web-developers", "web", [30, 20])
actor = FakeActor({"mode": "directory", "directoryUrls": [url], "maxPagesPerDirectory": 2},
                  clock=clock, timeout_in=600)
run_main(actor, site)
log = actor.log.texts()
check("directory: start message first",
      log[0] == "Starting: 1 directory URL(s), up to 2 page(s) each, at most 1000 row(s).", log[:1])
check("directory: a thin page is read again, and the retry is said before it",
      "Directory page 1 of 2 came back with 30 companies; reading it again for a fuller copy (try 2 of 3)."
      in log, log)
check("directory: each page read is said with a running count",
      "Directory page 1 of 2 read: 30 companies listed (1 of 2 in this batch)." in log, log)
check("directory: each page done is said with the running total",
      "Directory page 1 of 2 done: 30 new listing(s) saved, 30 row(s) in total." in log
      and "Directory page 2 of 2 done: 20 new listing(s) saved, 50 row(s) in total." in log, log)
check("directory: summary", "Summary: 50 listing(s) saved in this run." in log, log)
check("directory: terminal status unchanged", actor.terminal() == ["Done. 50 row(s) collected."], actor.terminal())
clean(actor, "directory")

# A page that cannot be read is retried with a message, then reported.
clock = FakeClock()
site = Site(clock, 1.0)
url = site.add_directory("seo", "seo", [50])
site.pages[f"{url}.md"] = F.FetchResult(f"{url}.md", 500, "", False, "unblocker", F.describe_status(500))
actor = FakeActor({"mode": "directory", "directoryUrls": [url]}, clock=clock, timeout_in=600)
run_main(actor, site)
log = actor.log.texts()
check("directory: a failed page is retried with a message first",
      "Directory page 1 of 1 could not be read; trying again (try 2 of 3)." in log
      and "Directory page 1 of 1 could not be read; trying again (try 3 of 3)." in log, log)
check("directory: the failure is in the summary",
      any(t.startswith("Summary: no new rows saved in this run. 1 directory page(s) could not be read") for t in log),
      log)
clean(actor, "directory failure")

# --------------------------------------------------------------------------- 3. search
clock = FakeClock()
site = Site(clock, 1.0)
for slug in ("a-co", "b-co"):
    site.add_profile(slug)
site.add_search("web design", ["a-co"])
site.add_search("seo", ["b-co"])
actor = FakeActor({"mode": "search", "searchQueries": ["web design", "seo"], "includeReviews": False},
                  clock=clock, timeout_in=600)
run_main(actor, site)
log = actor.log.texts()
check("search: start message first",
      log[0] == "Starting: 2 search(es), then the company profiles they find, without reviews, "
                "at most 1000 row(s).", log[:1])
check("search: each search read is said",
      "Search 1 of 2 read." in log and "Search 2 of 2 read." in log and "Search found 2 profile(s)." in log, log)
clean(actor, "search")

# --------------------------------------------------------------------------- 4. the add-on is announced
clock = FakeClock()
site = Site(clock, 1.0)
url = site.add_directory("web-developers", "web", [2])


async def enrich(rows, *, actor_input, actor, time_left=None, **_kw):
    clock.advance(20.0)
    return [{**rows[0], "business_email_status": "not_found"}]

actor = FakeActor({"mode": "directory", "directoryUrls": [url], "enrichBusinessEmail": True},
                  clock=clock, timeout_in=600)
run_main(actor, site, enrich=enrich)
log = actor.log.texts()
check("add-on: start says it is on", log[0].endswith(", plus the business-email lookup."), log[:1])
check("add-on: each lookup is announced before it runs",
      sum(1 for t in log if t.startswith("Looking up a business email for Web Co ")
          and t.endswith("this can take a few minutes.")) == 2, log)

# --------------------------------------------------------------------------- 5. restart
clock = FakeClock()
site = Site(clock, 1.0)
urls = [site.add_profile(f"r-{i}", declared=5, first=5) for i in range(4)]
first = FakeActor({"mode": "profiles", "profileUrls": urls}, clock=clock, timeout_in=600, kill_at=("push", 9))
run_main(first, site)
saved = len(first.results())
second = first.restart(timeout_in=600, kill_at=None)
run_main(second, site)
log = second.log.texts()
mine = [t for t in log if t.startswith("Resumed after a restart:")]
check("restart: the restart is said, with what was already saved",
      mine == [f"Resumed after a restart: {saved} row(s) already saved; continuing with the rest. "
               "Nothing saved before the restart is stored or charged again."], (saved, mine))
check("restart: it comes before any new work",
      log.index(mine[0]) < min(i for i, t in enumerate(log) if t.startswith("Chunk ")), log)
check("restart: it is the first status, and no fresh 'Starting' is said",
      statuses(second)[0] == mine[0] and not any(t.startswith("Starting") for t in log + statuses(second)),
      statuses(second)[:2])
check("restart: the first progress lines are about the restart",
      log[0].startswith("Continuing after a restart:") and log[1] == mine[0], log[:2])
announced = sum(int(m.group(1)) for t in log if (m := re.search(r" done: (\d+) row\(s\) saved", t)))
check("restart: nothing saved before the restart is announced as new",
      announced == len(second.pushed) == 24 - saved, (announced, len(second.pushed), saved))
check("restart: the summary counts the rows of this start and the total",
      f"Summary: {24 - saved - 4} review(s) saved since the restart" not in log
      and any(t.startswith("Summary:") and f"24 row(s) in total, with the {saved} saved before it" in t
              for t in log), [t for t in log if t.startswith("Summary")])
clean(second, "restart")

# --------------------------------------------------------------------------- 6. near the time limit
clock = FakeClock()
site = Site(clock, 2.0)
urls = [site.add_profile(f"t-{i}", declared=10, first=10) for i in range(6)]
actor = FakeActor({"mode": "profiles", "profileUrls": urls, "maxReviewsPerProfile": 10},
                  clock=clock, timeout_in=130, step=1.0)
run_main(actor, site)
log = actor.log.texts()
near = [i for i, t in enumerate(log) if t.startswith("Close to the time limit: about ")]
stop = [i for i, t in enumerate(log) if t.startswith("Stopped at the time limit after")]
check("time limit: said once, before the stop", len(near) == 1 and stop and near[0] < stop[0], (near, stop, log))
check("time limit: the stop says what to do", "Resurrect the run to continue" in log[stop[0]], log[stop[0]])
check("time limit: a summary comes before the stop message",
      any(t.startswith("Summary:") for t in log[:stop[0]]), log)
clean(actor, "time limit")

# --------------------------------------------------------------------------- 7. near the spending limit
clock = FakeClock()
site = Site(clock, 1.0)
url = site.add_directory("web-developers", "web", [30])
actor = FakeActor({"mode": "directory", "directoryUrls": [url]}, clock=clock, timeout_in=600,
                  max_total="0.005")
run_main(actor, site)
log = actor.log.texts()
near = [i for i, t in enumerate(log) if t.startswith("Close to the spending limit: about ")]
stop = [i for i, t in enumerate(log) if BUDGET_TEXT in t]
check("spending limit: said once, before the stop", len(near) == 1 and stop and near[0] < stop[0], (near, stop))
check("spending limit: the warning names both causes",
      log[near[0]] == "Close to the spending limit: about 10 more row(s) fit under the maximum cost per run, "
                      "or your account's remaining usage limit.", log[near[0]])
check("spending limit: billing unchanged by the messages",
      actor.billed.get("listing-scraped") == len(actor.results()) == 16, (dict(actor.billed), len(actor.results())))
clean(actor, "spending limit")


# --------------------------------------------------------------------------- 8. heartbeat and the longest gap
class TimedLog:
    """Wraps the fake log: the wall-clock time of every line."""

    def __init__(self, log):
        self.log, self.times = log, []
        original = log._add

        def add(level, msg, *args):
            self.times.append(time.monotonic())
            original(level, msg, *args)
        log._add = add

    def longest_gap(self) -> float:
        return max((b - a for a, b in zip(self.times, self.times[1:])), default=0.0)


class SlowSite(Site):
    """Pages that take real time (a slow source)."""

    def __init__(self, delay: float):
        super().__init__(None, 0.0)
        self.delay = delay

    async def fetch(self, url, expect=None, start_tier=None, clock=None):
        await asyncio.sleep(self.delay)
        return await super().fetch(url, expect=expect, start_tier=start_tier, clock=clock)


asyncio_records: list[logging.LogRecord] = []


class _Grab(logging.Handler):
    def emit(self, record):
        asyncio_records.append(record)


logging.getLogger("asyncio").addHandler(_Grab())
saved_beat, saved_every = P.HEARTBEAT_SECONDS, P.STATUS_EVERY_SECONDS
P.HEARTBEAT_SECONDS = 0.1
P.STATUS_EVERY_SECONDS = 0.15     # the 15 s throttle, scaled like the heartbeat
try:
    site = SlowSite(0.45)       # every page 0.45 s: a profile batch of 3 at a time is one long await
    urls = [site.add_profile(f"s-{i}") for i in range(6)]
    actor = FakeActor({"mode": "profiles", "profileUrls": urls, "includeReviews": False})
    timed = TimedLog(actor.log)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        saved_conc = M.CONCURRENCY
        M.CONCURRENCY = 3
        try:
            run_main(actor, site)
        finally:
            M.CONCURRENCY = saved_conc
        gc.collect()
    log = actor.log.texts()
    beats = [t for t in log if t.startswith("Still working: reading profile batch 1 of 1, ")]
    check("heartbeat: 'Still working' lines during the long await, with running counts",
          len(beats) >= 3 and any(" 0 of 6 page(s) read" in t for t in beats)
          and any(" 3 of 6 page(s) read" in t for t in beats), beats)
    check("heartbeat: each says how long so far", all(re.search(r"\(\d+ s so far\)\.$", t) for t in beats), beats)
    check("heartbeat: the status message is refreshed too",
          any(s.startswith("Still working:") for s in statuses(actor)), statuses(actor))
    check("heartbeat: the longest gap between log lines is under the interval plus a margin",
          timed.longest_gap() < P.HEARTBEAT_SECONDS + 0.15, round(timed.longest_gap(), 3))
    check("heartbeat: it stops with the await (no line after the run ends)",
          not any(t.startswith("Still working") for t in log[log.index("Run complete: 6 row(s) collected."):]))
    bad = [r.getMessage() for r in asyncio_records
           if "never retrieved" in r.getMessage() or "was destroyed" in r.getMessage()]
    check("heartbeat: no 'never retrieved' or 'Task was destroyed' warnings",
          not bad and not [w for w in caught if "never awaited" in str(w.message)], bad)
    check("heartbeat: the rows are unchanged", len(actor.results()) == 6 and actor.terminal() ==
          ["Done. 6 row(s) collected."], actor.terminal())

    # The same slow run without heartbeats would leave a long silent gap.
    async def silent_gap() -> float:
        progress = P.Progress(SimpleNamespace(log=SimpleNamespace(info=lambda *_: None),
                                              configuration=None), enabled=True)
        lines = []
        progress.log = lambda text: lines.append(time.monotonic())
        start = time.monotonic()
        async with progress.heartbeat("x", every=0.05):
            await asyncio.sleep(0.3)
        return max(b - a for a, b in zip([start] + lines, lines + [time.monotonic()]))
    check("heartbeat: a 0.3 s await with a 0.05 s heartbeat never goes 0.15 s silent",
          asyncio.run(silent_gap()) < 0.15)

    # Cancelled from outside (an abort): the heartbeat ends with it, no traceback.
    async def cancelled() -> bool:
        progress = P.Progress(FakeActor(None), enabled=True)

        async def body():
            async with progress.heartbeat("y", every=0.01):
                await asyncio.sleep(10)
        task = asyncio.ensure_future(body())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            return all(t.done() for t in asyncio.all_tasks() if t is not asyncio.current_task())
        return False
    check("heartbeat: a cancelled await cancels its heartbeat cleanly", asyncio.run(cancelled()))
finally:
    P.HEARTBEAT_SECONDS, P.STATUS_EVERY_SECONDS = saved_beat, saved_every

# --------------------------------------------------------------------------- 9. a slow try is announced
lines: list[str] = []
progress = P.Progress(SimpleNamespace(log=SimpleNamespace(info=lines.append, debug=lines.append),
                                      configuration=None), clock=FakeClock(), enabled=True)
progress.retry_note(1.0, 2, 3)
check("retry: a quick failed try is not announced", lines == [], lines)
progress.retry_note(40.2, 2, 3)
check("retry: a slow failed try is announced before the next one",
      lines == ["A page was slow to answer (40 s) and is being requested again (try 2 of up to 3)."], lines)
progress.retry_note(40.2, 3, 3)
check("retry: at most one such line per 10 s", len(lines) == 1, lines)


class FakeResp:
    def __init__(self, status, text):
        self.status_code, self.text, self.headers = status, text, {}


class ReadTimeout(Exception):
    pass


class FakeSession:
    plan: list = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, **_kw):
        step = FakeSession.plan.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


fake_time = SimpleNamespace(now=0.0)


def monotonic():
    fake_time.now += 10.0       # every reading is 10 s after the one before: a try "takes" 10 s
    return fake_time.now


import curl_cffi.requests as _cr  # noqa: E402

saved_session, saved_time = _cr.AsyncSession, F.time
_cr.AsyncSession = FakeSession
F.time = SimpleNamespace(monotonic=monotonic)
try:
    FakeSession.plan = [ReadTimeout(LEAKY), FakeResp(200, "Pricing, Services ok")]
    calls: list = []
    fetcher = F.ClutchFetcher(proxy_urls={"direct": None, "unblocker": "http://u"},
                              on_retry=lambda *a: calls.append(a))
    result = asyncio.run(fetcher.fetch(f"{BASE}/profile/x.md", expect="Pricing", start_tier="unblocker"))
    check("fetcher: a failed try that another follows calls the retry hook",
          result.ok and len(calls) == 1 and calls[0][1:] == (2, 3) and calls[0][0] >= 5.0, calls)
    FakeSession.plan = [FakeResp(404, "")]
    calls = []
    asyncio.run(fetcher.fetch(f"{BASE}/profile/x.md", start_tier="unblocker"))
    check("fetcher: no retry hook when nothing follows", calls == [], calls)
    lines = []
    progress = P.Progress(SimpleNamespace(log=SimpleNamespace(info=lines.append, debug=lines.append),
                                          configuration=None), clock=FakeClock(), enabled=True)
    fetcher.on_retry = progress.retry_note
    FakeSession.plan = [ReadTimeout(LEAKY), FakeResp(200, "Pricing, Services ok")]
    asyncio.run(fetcher.fetch(f"{BASE}/profile/x.md", expect="Pricing", start_tier="unblocker"))
    check("fetcher: the slow try is announced through the progress object, without error text",
          len(lines) == 1 and lines[0].startswith("A page was slow to answer (") and "s3cret" not in lines[0], lines)
finally:
    _cr.AsyncSession, F.time = saved_session, saved_time

# --------------------------------------------------------------------------- 10. throttle and failures
actor = FakeActor(None)
clock = FakeClock()
progress = P.Progress(actor, clock=clock)


async def burst():
    await progress.status("one")
    await progress.status("two")
    clock.advance(14.0)
    await progress.status("three")
    clock.advance(1.5)
    await progress.status("four")
    await progress.status("five", force=True)
asyncio.run(burst())
check("throttle: the interval is 15 s", P.STATUS_EVERY_SECONDS == 15.0, P.STATUS_EVERY_SECONDS)
check("throttle: every text is logged", actor.log.texts() == ["one", "two", "three", "four", "five"],
      actor.log.texts())
check("throttle: the status is set at most every 15 s, always when forced",
      statuses(actor) == ["one", "four", "five"], statuses(actor))

# 100 units over 120 s: at most ceil(120 / 15) throttled updates plus the forced ones.
actor = FakeActor(None)
clock = FakeClock()
progress = P.Progress(actor, clock=clock)


async def hundred():
    await progress.status("Starting.", force=True)
    for i in range(100):
        clock.advance(1.2)
        await progress.status(f"Unit {i + 1} of 100 done.")
asyncio.run(hundred())
check("throttle: 100 units in 120 s make at most 8 throttled status calls plus the forced start",
      len(actor.statuses) <= math.ceil(120 / 15) + 1 and len(actor.log.texts()) == 101,
      (len(actor.statuses), statuses(actor)))

# The same through a whole batch run: 100 listings, 1.2 s each (fake time).
clock = FakeClock()
site = Site(clock, 1.0)
url = site.add_directory("web-developers", "web", [100])
actor = FakeActor({"mode": "directory", "directoryUrls": [url]}, clock=clock, timeout_in=900, step=0.6)
saved_clock = M._progress_clock
M._progress_clock = clock
try:
    started = clock.now
    run_main(actor, site)
finally:
    M._progress_clock = saved_clock
took = clock.now - started
forced = [s for s in statuses(actor) if s.startswith("Starting") or s.startswith("Done.")]
check("whole run: 100 listings, about 120 s of fake time",
      len(actor.results()) == 100 and 115 <= took <= 130, (len(actor.results()), took))
check("whole run: status calls at most ceil(time / 15) plus the start and the end",
      len(actor.statuses) <= math.ceil(took / 15) + len(forced) and len(forced) == 2,
      (len(actor.statuses), statuses(actor)))
check("whole run: the status still moves during the work", len(actor.statuses) >= 5, statuses(actor))
page_lines = [t for t in actor.log.texts() if t.startswith("Directory page ")]
check("whole run: no line per listing; a 'saved so far' line every 10 s while a long page is stored",
      2 < len(page_lines) <= 2 + math.ceil(took / 10)
      and "Directory page 1 of 1: 10 listing(s) saved so far, 10 row(s) in total." in page_lines,
      page_lines)


class Failing(FakeActor):
    async def set_status_message(self, message, *, is_terminal=False):
        if not is_terminal:
            raise RuntimeError(f"platform said no {LEAKY}")
        await super().set_status_message(message, is_terminal=is_terminal)


clock = FakeClock()
site = Site(clock, 1.0)
urls = [site.add_profile(f"f-{i}", declared=3, first=3) for i in range(2)]
actor = Failing({"mode": "profiles", "profileUrls": urls}, clock=clock, timeout_in=600)
run_main(actor, site)
check("failing status: the run still finishes the same",
      len(actor.results()) == 8 and actor.terminal() == ["Done. 8 row(s) collected."] and not actor.errors(),
      (len(actor.results()), actor.terminal()))
check("failing status: a generic debug line, never the error's text",
      any(t == "Could not update the status message (RuntimeError)." for t in actor.log.texts())
      and "s3cret" not in actor.everything())

# --------------------------------------------------------------------------- 10b. an unexpected error ends with a terminal status
clock = FakeClock()
site = Site(clock, 1.0)
urls = [site.add_profile("b-0")]
actor = FakeActor({"mode": "profiles", "profileUrls": urls}, clock=clock, timeout_in=600)
actor.push_fails = True         # rows cannot be stored: the run raises after its stop message
run_main(actor, site)
check("rows not stored: the run keeps its own stop status (not replaced by the generic one)",
      bool(actor.statuses) and actor.statuses[-1][1] is True
      and actor.statuses[-1][0].startswith("Stopped after ") and "could not be stored" in actor.statuses[-1][0],
      actor.statuses)

clock = FakeClock()
actor = FakeActor(["not", "an", "object"], clock=clock, timeout_in=600)   # breaks the run after it starts
run_main(actor, Site(clock, 1.0))
check("unexpected error: the run ends on a terminal status, never on a progress line",
      bool(actor.statuses) and actor.statuses[-1][1] is True
      and actor.statuses[-1][0].startswith("The run stopped on an unexpected error.")
      and "s3cret" not in actor.everything(), actor.statuses)

# --------------------------------------------------------------------------- 11. STANDBY mode: nothing
actor = FakeActor(None, origin="STANDBY")
progress = P.Progress(actor)


async def standby_calls():
    await progress.status("x", force=True)
    async with progress.heartbeat("y", every=0.01):
        await asyncio.sleep(0.05)
    progress.retry_note(30.0, 2, 3)
asyncio.run(standby_calls())
check("standby: the progress object writes nothing", actor.log.lines == [] and actor.statuses == [],
      (actor.log.lines, actor.statuses))

import src.standby as S  # noqa: E402

served = []


async def fake_serve():
    served.append(True)

saved_serve = S.serve
S.serve = fake_serve
try:
    actor = FakeActor({"mode": "profiles", "profileUrls": ["x"]}, origin="STANDBY")
    run_main(actor, Site())
finally:
    S.serve = saved_serve
check("standby: main() in server mode sets no status and logs no progress",
      served == [True] and actor.statuses == []
      and not any(t.startswith(("Starting:", "Still working", "Summary:")) for t in actor.log.texts()),
      (actor.statuses, actor.log.texts()))

finish("progress-message")
