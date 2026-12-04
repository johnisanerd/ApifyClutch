"""Offline test: upstream work the run stops waiting for leaves nothing in the log.

When the run's time limit, the stop signal (an abort or a migration) or a
server request's budget cuts an upstream attempt, the attempt may still be
running and fail later, typically with a read timeout whose text names the
host and can carry the request's query string or the proxy address. If that
late failure ends up in an asyncio future or task nobody awaits any more,
asyncio logs "Future exception was never retrieved" (or "Task exception was
never retrieved") with the exception's repr when it is collected, and the
text reaches the customer's run log.

This drives the real code: the page fetcher (ClutchFetcher.fetch and
fetch_page_twice), the batch run's own wait on the stop signal
(_Batch.upstream around _Batch.fetch_many, which is wait_or_stop), the
business-email add-on's own time limit, the server route's handler (its
request budget and its hard cap), and the free-plan ledger's background
task. Only the HTTP client underneath is replaced: the page client by one
that answers through a loop future settled from a thread after the attempt
was given up (the way the real client's transfer callback settles it), or by
a coroutine that sleeps and raises; the website fetcher of the add-on in the
same way; the ledger's HTTP transport by one that answers late with a read
timeout. Every log record of the process and everything written to stderr is
captured, the abandoned futures are collected, and no record may carry the
host, the key or the error text. No network, no key.
"""
from __future__ import annotations

import asyncio
import gc
import io
import json
import logging
import sys
import threading
import time
import types
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _fakes import check, finish, FakeActor  # noqa: E402
from src import enrich_addon as E  # noqa: E402
from src import fetcher as F  # noqa: E402
from src import main as M  # noqa: E402
import src.standby as S  # noqa: E402

import httpx  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from apify_free_tier.db import UsageDB  # noqa: E402
from apify_run_state import RunClock, StopSignal, Stopped  # noqa: E402

HOST = "api.upstream-vendor.example"
KEY = "k3y-0f-th3-bu1ld-1234567890"
# Built in parts so the repo-wide credential scan does not read it as a real URL.
PROXY = "http://user:" + "s3cret@proxy.internal.example:8000"
ERROR_TEXT = (f"Failed to perform, curl: (28) Operation timed out. "
              f"url=https://{HOST}/search?api_key={KEY} proxy={PROXY}")
BANNED = (HOST, KEY, "s3cret", "proxy.internal", "Operation timed out", "Failed to perform",
          "never retrieved", "Traceback")
ReadTimeout = type("ReadTimeout", (OSError,), {})       # named like the client's own error classes
ConnectionError_ = type("ConnectionError", (OSError,), {})


class Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        text = record.getMessage()
        if record.exc_info:
            text += " " + logging.Formatter().formatException(record.exc_info)
        self.records.append(text)


class Tee(io.TextIOBase):
    """Stderr, kept as well as shown."""

    def __init__(self, real) -> None:
        self.real = real
        self.text = ""

    def write(self, s: str) -> int:
        self.text += s
        self.real.write(s)
        return len(s)

    def flush(self) -> None:
        self.real.flush()


class Late:
    """Book-keeping of every late answer, so the test can wait until all have landed."""

    started = 0
    finished = 0


def _late_in_thread(loop, fut, delay: float, exc: BaseException) -> None:
    """Settle `fut` with `exc` after `delay` seconds, from a thread, the way the
    real client's transfer callback settles its future (only if not done yet)."""
    Late.started += 1

    def run() -> None:
        try:
            time.sleep(delay)

            def settle() -> None:
                if not fut.done():
                    fut.set_exception(exc)
            try:
                loop.call_soon_threadsafe(settle)
            except RuntimeError:
                pass        # the loop is gone
        finally:
            Late.finished += 1

    threading.Thread(target=run, daemon=True).start()


class SlowSession:
    """Stands in for the page client's AsyncSession.

    mode "thread": the answer comes through a loop future settled from a thread
    after `delay(timeout)` seconds, with a read timeout naming the host.
    mode "coro": the same, as a coroutine that sleeps and raises.
    mode "fast": fails at once with the same text."""

    mode = "thread"
    delay = staticmethod(lambda timeout: float(timeout) + F.ATTEMPT_GRACE_SECONDS + 0.5)
    calls = 0

    def __init__(self, *a, **k) -> None:
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, **kwargs):
        SlowSession.calls += 1
        timeout = kwargs.get("timeout") or 40
        if SlowSession.mode == "fast":
            raise ConnectionError_(ERROR_TEXT)
        wait = SlowSession.delay(timeout)
        if SlowSession.mode == "coro":
            Late.started += 1
            try:
                await asyncio.sleep(wait)
            finally:
                Late.finished += 1
            raise ReadTimeout(f"{ERROR_TEXT} (read timeout={timeout})")
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        _late_in_thread(loop, fut, wait, ReadTimeout(f"{ERROR_TEXT} (read timeout={timeout})"))
        return await fut


async def settle() -> None:
    """Wait until every late answer has landed, then collect the futures."""
    deadline = time.monotonic() + 15
    while Late.finished < Late.started and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    for _ in range(5):
        await asyncio.sleep(0.05)
        gc.collect()


def clean(label: str, capture: Capture, tee: Tee, *extra: str) -> None:
    text = "\n".join(capture.records) + "\n" + tee.text + "\n" + "\n".join(extra)
    found = [token for token in BANNED if token.lower() in text.lower()]
    check(f"{label}: no log record or stderr line carries the host, the key or the error text", not found,
          (found, text[-800:]))
    check(f"{label}: every late answer landed before the check", Late.finished == Late.started,
          (Late.started, Late.finished))


def fetcher(on_error=None) -> F.ClutchFetcher:
    return F.ClutchFetcher(proxy_urls={"direct": None, "unblocker": PROXY}, on_error=on_error)


def batch_for(fetch, stop: StopSignal, clock: RunClock) -> M._Batch:
    state = SimpleNamespace(rows=0, resume=SimpleNamespace(delivered=SimpleNamespace(by_unit={})),
                            stop=stop, clock=clock)
    return M._Batch(state, None, fetch, {}, {})


class ServerActor:
    def __init__(self) -> None:
        self.log = logging.getLogger("abandoned-fetch-server")
        self.configuration = SimpleNamespace(api_base_url="http://127.0.0.1:1", actor_run_id="pool-run",
                                             token="tok", actor_id="act1", web_server_port=0,
                                             meta_origin="STANDBY")

    def is_at_home(self) -> bool:
        return False


async def route_call(fetch) -> tuple[int, dict]:
    server = S.StandbyServer(session=None, fetcher=fetch, allowance=None)
    client = TestClient(TestServer(server.app()))
    await client.start_server()
    try:
        resp = await client.get("/profile", params={"profileUrl": "alpha"})
        text = await resp.text()
        try:
            return resp.status, json.loads(text)
        except ValueError:
            return resp.status, {"raw": text}
    finally:
        await client.close()


class LateWebsite:
    """Stands in for the add-on's website fetcher: every page answers late
    with a read timeout naming the host."""

    calls = 0

    async def fetch(self, url):
        LateWebsite.calls += 1
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        _late_in_thread(loop, fut, 1.5, ReadTimeout(f"{ERROR_TEXT} page={url}"))
        return await fut


class NeverVerify:
    async def verify(self, email):
        raise AssertionError("not reached")


async def scenarios(capture: Capture, tee: Tee) -> None:
    errors_seen: list[tuple[str, str]] = []

    def on_error(tier, exc_name):
        errors_seen.append((tier, exc_name))

    for mode in ("thread", "coro"):
        # 1. Batch path: the run's time limit cuts the attempt (the fetch the batch run makes).
        capture.records.clear()
        SlowSession.mode = mode
        SlowSession.delay = staticmethod(lambda timeout: float(timeout) + F.ATTEMPT_GRACE_SECONDS + 0.5)
        res = await M.fetch_page_twice(fetcher(on_error), "https://clutch.co/profile/alpha.md",
                                       expect="Reviews", clock=RunClock(1.2))
        check(f"time limit, batch ({mode}): the cut fetch comes back cut, with no text of the error",
              res is not None and res.cut and not res.ok and HOST not in str(res.error), res)
        await settle()
        clean(f"time limit, batch ({mode})", capture, tee, str(res.error))

        # 2. Batch path: an abort or a migration fires the stop signal while pages are in flight.
        capture.records.clear()
        SlowSession.delay = staticmethod(lambda _timeout: 1.0)
        stop = StopSignal()
        batch = batch_for(fetcher(on_error), stop, RunClock(30.0))
        asyncio.get_running_loop().call_later(0.3, stop.set, "aborted")
        urls = [f"https://clutch.co/profile/p{i}.md" for i in range(3)]
        try:
            await batch.upstream(batch.fetch_many(urls))
            outcome = "answered"
        except Stopped:
            outcome = "stopped"
        check(f"stop signal, batch ({mode}): the pages are abandoned as Stopped",
              outcome == "stopped" and batch.reason == "aborted", (outcome, batch.reason))
        await settle()
        clean(f"stop signal, batch ({mode})", capture, tee)

        # 3. Server route: the request's budget cuts the attempt.
        capture.records.clear()
        SlowSession.delay = staticmethod(lambda timeout: float(timeout) + F.ATTEMPT_GRACE_SECONDS + 0.5)
        saved = (S.REQUEST_BUDGET_SECONDS, S.REQUEST_HARD_CAP_SECONDS)
        S.REQUEST_BUDGET_SECONDS, S.REQUEST_HARD_CAP_SECONDS = 1.2, 30.0
        try:
            status, data = await route_call(fetcher(on_error))
        finally:
            S.REQUEST_BUDGET_SECONDS, S.REQUEST_HARD_CAP_SECONDS = saved
        check(f"time budget, server ({mode}): 502 with the fixed text, not billed",
              status == 502 and data.get("error") == S.FAILED_MESSAGE and data.get("billedEvents") == {},
              (status, data))
        await settle()
        clean(f"time budget, server ({mode})", capture, tee, json.dumps(data))

        # 4. Server route: the hard cap cancels the lookup in the middle of an attempt.
        capture.records.clear()
        SlowSession.delay = staticmethod(lambda _timeout: 1.0)
        saved = (S.REQUEST_BUDGET_SECONDS, S.REQUEST_HARD_CAP_SECONDS)
        S.REQUEST_BUDGET_SECONDS, S.REQUEST_HARD_CAP_SECONDS = 30.0, 0.4
        try:
            status, data = await route_call(fetcher(on_error))
        finally:
            S.REQUEST_BUDGET_SECONDS, S.REQUEST_HARD_CAP_SECONDS = saved
        check(f"hard cap, server ({mode}): 502, not billed",
              status == 502 and data.get("billedEvents") == {}, (status, data))
        await settle()
        clean(f"hard cap, server ({mode})", capture, tee, json.dumps(data))

    # 5. Requests that fail at once: the fixed text, the type name only in the log.
    capture.records.clear()
    SlowSession.mode = "fast"
    one_try = F.ClutchFetcher(proxy_urls={"direct": None, "unblocker": PROXY}, on_error=on_error, max_attempts=1)
    res = await M.fetch_page_twice(one_try, "https://clutch.co/profile/alpha.md", clock=RunClock(30.0))
    check("fast failure: a fixed error text, no upstream text", res is not None and not res.ok
          and HOST not in str(res.error) and KEY not in str(res.error), res)
    check("fast failure: only the type name reaches the error hook",
          errors_seen and all(name in ("ConnectionError", "ReadTimeout", "TimeoutError") for _, name in errors_seen),
          errors_seen[-3:])
    await settle()
    clean("fast failure", capture, tee, str(res.error))

    # 6. Business-email add-on: its own time limit abandons a website page in flight.
    capture.records.clear()
    actor = FakeActor({"enrichBusinessEmail": True}, at_home=False)
    rows = [{"result_type": "profile", "name": "Alpha", "website": "https://alpha.example.com",
             "profile_url": "https://clutch.co/profile/alpha"}]
    try:
        await E.maybe_enrich_business_rows(rows, actor_input={"enrichBusinessEmail": True}, actor=actor,
                                           time_left=1.0, fetcher=LateWebsite(), verifier=NeverVerify())
        outcome = "answered"
    except E.EnrichCut:
        outcome = "cut"
    check("add-on, time limit: the lookup is cut", outcome == "cut" and LateWebsite.calls >= 1,
          (outcome, LateWebsite.calls))
    await settle()
    clean("add-on, time limit", capture, tee, actor.everything())

    # 7. Business-email add-on: the stop signal abandons it, as the batch run waits on it.
    capture.records.clear()
    calls_before = LateWebsite.calls
    stop = StopSignal()
    batch = batch_for(fetcher(on_error), stop, RunClock(30.0))
    asyncio.get_running_loop().call_later(0.3, stop.set, "aborted")
    try:
        await batch.upstream(E.maybe_enrich_business_rows(
            rows, actor_input={"enrichBusinessEmail": True}, actor=actor, time_left=30.0,
            fetcher=LateWebsite(), verifier=NeverVerify()))
        outcome = "answered"
    except Stopped:
        outcome = "stopped"
    check("add-on, stop signal: abandoned as Stopped", outcome == "stopped" and LateWebsite.calls > calls_before,
          (outcome, LateWebsite.calls))
    await settle()
    clean("add-on, stop signal", capture, tee, actor.everything())

    # 8. Free-plan ledger: the background update outlives the server's 5 s wait at shutdown
    #    and then fails with a read timeout naming the database host and carrying the key.
    capture.records.clear()
    saved_actor = S.Actor
    S.Actor = ServerActor()
    db = UsageDB(f"https://{HOST}", KEY)

    async def late_ledger(request: httpx.Request) -> httpx.Response:
        Late.started += 1
        try:
            await asyncio.sleep(5.6)
        finally:
            Late.finished += 1
        raise httpx.ReadTimeout(f"{ERROR_TEXT} {request.url}", request=request)

    await db._client.aclose()
    db._client = httpx.AsyncClient(transport=httpx.MockTransport(late_ledger), base_url=f"https://{HOST}")
    allowance = S.FreePoolAllowance(db, "act1", Decimal("5"), {"profile-scraped": Decimal("0.0029")})
    try:
        allowance.record("user-1", {"profile-scraped": 1})
        await allowance.close()
        await settle()
    finally:
        S.Actor = saved_actor
    clean("free-plan ledger, abandoned at shutdown", capture, tee)


def main() -> None:
    capture = Capture()
    root = logging.getLogger()
    root.addHandler(capture)
    root.setLevel(logging.DEBUG)
    for name in ("abandoned-fetch-server",):
        logging.getLogger(name).setLevel(logging.DEBUG)
    tee = Tee(sys.stderr)
    saved_stderr = sys.stderr
    sys.stderr = tee

    fake_module = types.ModuleType("curl_cffi.requests")
    fake_module.AsyncSession = SlowSession
    real_module = sys.modules.get("curl_cffi.requests")
    sys.modules["curl_cffi.requests"] = fake_module
    saved_actor = S.Actor
    saved_limits = (F.ATTEMPT_MIN_SECONDS, F.ATTEMPT_GRACE_SECONDS)
    # Shorter than in production so the test takes seconds; the code paths are the same.
    F.ATTEMPT_MIN_SECONDS, F.ATTEMPT_GRACE_SECONDS = 0.5, 0.3
    S.Actor = ServerActor()
    try:
        asyncio.run(scenarios(capture, tee))
        gc.collect()
        clean("after the event loop closed", capture, tee)
    finally:
        F.ATTEMPT_MIN_SECONDS, F.ATTEMPT_GRACE_SECONDS = saved_limits
        S.Actor = saved_actor
        if real_module is not None:
            sys.modules["curl_cffi.requests"] = real_module
        else:
            sys.modules.pop("curl_cffi.requests", None)
        sys.stderr = saved_stderr
        root.removeHandler(capture)
    finish("abandoned-fetch")


if __name__ == "__main__":
    main()
