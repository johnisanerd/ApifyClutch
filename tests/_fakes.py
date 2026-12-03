"""Offline fakes shared by the time-limit, resume, spending-limit and server
tests (not a test itself).

FakeActor mimics the parts of the Apify SDK the Actor uses: dataset, key-value
store, events, and a pay-per-event charging manager with a spending limit and
the SDK's two charging rules (apify 4.2+: a charge that does not fit bills what
fits plus one; before: only what fits). Its `restart()` returns a new container
that shares the first one's dataset, key-value store and charges, which is what
a migrated, rebooted or resurrected run gets. `Site` stands in for the page
fetcher with generated directory and profile pages. `run_main()` drives the
Actor's real `main()` over these fakes, on a clock the tests move by hand, so
no test sleeps and nothing touches the network.

FakeActor and FakeManager are modelled on the fakes of the apify-run-state
test suite.
"""
from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

THIS_DIR = Path(__file__).resolve().parent
ACTOR_DIR = THIS_DIR.parent / "ApifyClutch"
for _path in (str(ACTOR_DIR), str(THIS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

for _name in ("ACTOR_TIMEOUT_AT", "APIFY_TIMEOUT_AT", "EMAIL_ENRICH_FORCE_FREE_PLAN", "EMAIL_ENRICH_DISABLE"):
    os.environ.pop(_name, None)

from apify_run_state import RunClock, RunState  # noqa: E402

from src import fetcher as F  # noqa: E402
from src import main as M  # noqa: E402

failures: list[str] = []
passes = 0


def check(name: str, cond, detail="") -> None:
    global passes
    if cond:
        passes += 1
        print(f"PASS: {name}")
    else:
        print(f"FAIL: {name}" + (f" - {detail}" if detail != "" else ""))
        failures.append(name)


def finish(label: str) -> None:
    if failures:
        print(f"\n{len(failures)} failure(s): {failures}", file=sys.stderr)
        sys.exit(1)
    print(f"\nAll {passes} {label} checks passed.")
    sys.exit(0)


# --------------------------------------------------------------------------- the SDK
INF = Decimal("Infinity")
ROW_FEE = "apify-default-dataset-item"
LISTING = "listing-scraped"
PROFILE = "profile-scraped"
REVIEW = "review-scraped"
VERIFIED = "business-email-verified"
LOOKUP = "business-email-lookup"
# The live prices of this Actor, as given to the builder on 2026-11-25.
BRONZE = {LISTING: "0.0003", PROFILE: "0.0025", REVIEW: "0.0003", VERIFIED: "0.0125", LOOKUP: "0.005",
          ROW_FEE: "0.00001"}
FREE = {LISTING: "0.0004", PROFILE: "0.0029", REVIEW: "0.0004", VERIFIED: "0.0125", LOOKUP: "0.005",
        ROW_FEE: "0.00001"}
# Text that must never reach a log line, a status message, a row or a record.
# (Built in two parts so the repo-wide credential scan does not read it as a real URL.)
LEAKY = "https://user:" + "s3cret@proxy.internal.example:8000/x?token=abc upstream-vendor.example Traceback"


class Killed(BaseException):
    """A hard kill: nothing in the Actor gets to clean up after it."""


class FakeClock:
    """A monotonic clock the tests move by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class FakeManager:
    """The SDK charging manager: prices, the run's cost limit and what was charged."""

    def __init__(self, *, ppe=True, max_total=INF, prices=None, plus_one=True):
        self.ppe = ppe
        self.max_total = Decimal(str(max_total))
        self.prices = {k: Decimal(str(v)) for k, v in (prices or {}).items()}
        self.counts: dict[str, int] = {}
        self.plus_one = plus_one    # apify 4.2+: a charge that does not fit bills what fits plus one

    def get_pricing_info(self):
        return SimpleNamespace(is_pay_per_event=self.ppe, pricing_model="PAY_PER_EVENT" if self.ppe else None,
                               per_event_prices=dict(self.prices) if self.ppe else {},
                               max_total_charge_usd=self.max_total)

    def get_max_total_charge_usd(self):
        return self.max_total

    def spent(self) -> Decimal:
        return sum((self.prices.get(e, Decimal(0)) * n for e, n in self.counts.items()), Decimal(0))

    def calculate_total_charged_amount(self):
        return self.spent()

    def get_charged_event_count(self, event_name):
        return self.counts.get(event_name, 0)

    def fit(self, event_name):
        price = self.prices.get(event_name)
        if not price or not self.max_total.is_finite():
            return None
        return max(0, math.floor((self.max_total - self.spent()) / price))

    def limit_reached(self, event_name):
        fit = self.fit(event_name)
        return fit is not None and fit <= 0

    def take(self, event_name, count):
        """How many of `count` the SDK charges."""
        fit = self.fit(event_name)
        if fit is None or count <= fit:
            return count
        if self.plus_one:
            return fit + 1 if self.spent() <= self.max_total else 0
        return fit


class FakeLog:
    def __init__(self):
        self.lines: list[tuple[str, str]] = []

    def _add(self, level, msg, *args):
        try:
            text = str(msg) % args if args else str(msg)
        except Exception:  # noqa: BLE001
            text = f"{msg} {args}"
        self.lines.append((level, text))

    def info(self, msg, *a, **k):
        self._add("info", msg, *a)

    def warning(self, msg, *a, **k):
        self._add("warning", msg, *a)

    def error(self, msg, *a, **k):
        self._add("error", msg, *a)

    def debug(self, msg, *a, **k):
        self._add("debug", msg, *a)

    def exception(self, msg, *a, **k):
        self._add("error", msg, *a)

    def texts(self) -> list[str]:
        return [text for _, text in self.lines]


class FakeDataset:
    """The run's default dataset. `lag_reads` hides the newest `lag_rows` rows
    for that many reads, like a listing that has not caught up yet."""

    def __init__(self, shared):
        self._shared = shared
        self.reads = 0
        self.lag_reads = 0
        self.lag_rows = 0
        self.fail = False
        self.fields_asked: list = []

    async def get_data(self, *, offset=0, limit=None, fields=None, **_k):
        self.reads += 1
        self.fields_asked.append(fields)
        if self.fail:
            raise RuntimeError("dataset unavailable")
        rows = self._shared["rows"]
        if self.lag_reads > 0:
            self.lag_reads -= 1
            rows = rows[: max(0, len(rows) - self.lag_rows)]
        page = rows[offset: None if limit is None else offset + limit]
        if fields:
            page = [{k: r[k] for k in fields if k in r} for r in page]
        return SimpleNamespace(items=[copy.deepcopy(r) for r in page])


class FakeActor:
    """One container of a run.

    `clock` and `step`: every platform call (a push, a charge) moves the fake
    clock by `step` seconds. `kill_at=("push", n)` or `("charge", n)` raises a
    hard kill instead of making that container's n-th push or charge.
    `on_call(kind, n)` is called before each push and charge (kind "push" or
    "charge"), to fire a platform event at a chosen moment.
    """

    def __init__(self, run_input=None, *, at_home=True, prices=BRONZE, max_total=INF, ppe=True, plus_one=True,
                 timeout_in=None, shared=None, sdk_remembers=True, clock=None, step=0.0, kill_at=None,
                 on_call=None, origin=None):
        self.shared = shared if shared is not None else {"rows": [], "kv": {}, "platform_counts": {}}
        self.run_input = run_input
        self._at_home = at_home
        self.manager = FakeManager(ppe=ppe, max_total=max_total, prices=prices, plus_one=plus_one)
        if sdk_remembers:
            self.manager.counts = dict(self.shared["platform_counts"])
        self.log = FakeLog()
        self.dataset = FakeDataset(self.shared)
        self.timeout_in = timeout_in
        self.configuration = SimpleNamespace(
            actor_run_id="run123",
            meta_origin=origin,
            timeout_at=None if timeout_in is None else datetime.now(timezone.utc) + timedelta(seconds=timeout_in),
        )
        self.apify_client = SimpleNamespace(run=lambda _run_id: SimpleNamespace(get=self._run_record))
        self.listeners: dict[str, list] = {}
        self.calls: list[tuple] = []        # ("push", n) / ("charge", event, n) in order
        self.pushed: list[dict] = []        # rows this container stored
        self.charges: list[tuple[str, int]] = []   # (event, count asked) this container charged
        self.kv_writes: list[str] = []
        self.push_fails = False
        self.charge_fails: set[str] = set()     # events whose charge call raises
        self.rebooted = 0
        self.statuses: list[tuple[str, bool]] = []
        self.clock = clock
        self.step = float(step)
        self.kill_at = kill_at
        self.on_call = on_call
        self._n = {"push": 0, "charge": 0}
        self._kwargs = dict(run_input=run_input, at_home=at_home, prices=prices, max_total=max_total, ppe=ppe,
                            plus_one=plus_one, clock=clock, step=step)

    def restart(self, *, sdk_remembers=True, timeout_in=None, **changes) -> "FakeActor":
        """A new container of the same run: same dataset, key-value store and charges."""
        return FakeActor(shared=self.shared, sdk_remembers=sdk_remembers, timeout_in=timeout_in,
                         **{**self._kwargs, **changes})

    async def _run_record(self):
        return SimpleNamespace(charged_event_counts=dict(self.shared["platform_counts"]))

    # -- what the tests read
    @property
    def rows(self) -> list[dict]:
        """Every row of the run's dataset, from all its containers."""
        return self.shared["rows"]

    def results(self) -> list[dict]:
        return [r for r in self.rows if r.get("result_type") in ("listing", "profile", "review")]

    def errors(self) -> list[dict]:
        return [r for r in self.rows if r.get("result_type") == "error"]

    @property
    def kv(self) -> dict:
        return self.shared["kv"]

    @property
    def billed(self) -> dict[str, int]:
        """Events the run was charged for, from all its containers."""
        return self.shared["platform_counts"]

    def billed_usd(self) -> Decimal:
        return sum((self.manager.prices.get(e, Decimal(0)) * n for e, n in self.billed.items()), Decimal(0))

    def terminal(self) -> list[str]:
        return [text for text, is_terminal in self.statuses if is_terminal]

    def everything(self) -> str:
        """Rows, log lines, status messages and key-value records, as one text."""
        return json.dumps([self.rows, self.log.texts(), [s for s, _ in self.statuses], self.kv], default=str)

    # -- SDK surface
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_input(self):
        return self.run_input

    def is_at_home(self) -> bool:
        return self._at_home

    def get_charging_manager(self) -> FakeManager:
        return self.manager

    async def open_dataset(self) -> FakeDataset:
        return self.dataset

    async def get_value(self, key, default_value=None):
        return self.kv.get(key, default_value)

    async def set_value(self, key, value, **_k):
        self.kv[key] = value
        self.kv_writes.append(key)

    def _count(self, event, n):
        if n:
            self.manager.counts[event] = self.manager.counts.get(event, 0) + n
            self.billed[event] = self.billed.get(event, 0) + n

    def _row_fee_priced(self) -> bool:
        return bool(self._at_home and self.manager.ppe and self.manager.prices.get(ROW_FEE))

    def _before(self, kind: str) -> None:
        self._n[kind] += 1
        if self.on_call is not None:
            self.on_call(kind, self._n[kind])
        if self.kill_at == (kind, self._n[kind]):
            raise Killed()
        if self.clock is not None and self.step:
            self.clock.advance(self.step)

    async def push_data(self, data, *, charged_event_name=None):
        self._before("push")
        if self.push_fails:
            raise RuntimeError(f"dataset unavailable {LEAKY}")
        batch = [data] if isinstance(data, dict) else list(data)
        stored = len(batch)
        if self._row_fee_priced():
            fit = self.manager.fit(ROW_FEE)
            if fit is not None and fit < stored:
                # What fits, or one row when nothing does and the run is not over its limit yet.
                stored = fit if fit > 0 else (1 if self.manager.spent() <= self.manager.max_total else 0)
        kept = [copy.deepcopy(r) for r in batch[:stored]]
        self.rows.extend(kept)
        self.pushed.extend(kept)
        self._count(ROW_FEE, stored if self._row_fee_priced() else 0)
        self.calls.append(("push", stored))
        return SimpleNamespace(charged_count=stored, event_charge_limit_reached=self.manager.limit_reached(ROW_FEE),
                               chargeable_within_limit={})

    # SDK 4 signature: count is keyword-only. A positional count raises TypeError.
    async def charge(self, event_name, *, count=1):
        self._before("charge")
        self.charges.append((event_name, count))
        if event_name in self.charge_fails:
            raise RuntimeError(f"api 500 {LEAKY}")
        if not self.manager.ppe:
            return SimpleNamespace(charged_count=0, event_charge_limit_reached=False, chargeable_within_limit={})
        taken = self.manager.take(event_name, count)
        self._count(event_name, taken)
        self.calls.append(("charge", event_name, taken))
        return SimpleNamespace(charged_count=taken,
                               event_charge_limit_reached=taken == 0 or self.manager.limit_reached(event_name),
                               chargeable_within_limit={})

    def on(self, event, listener):
        self.listeners.setdefault(str(getattr(event, "value", event)), []).append(listener)
        return listener

    async def emit(self, name):
        for listener in self.listeners.get(name, []):
            await listener(None)

    async def reboot(self):
        self.rebooted += 1

    async def set_status_message(self, message, *, is_terminal=False):
        self.statuses.append((message, is_terminal))


class FakeGuard:
    """The free-tier guard: told about every charge; can run out after `allowance` events."""

    def __init__(self, allowance: int | None = None, blocked: bool = False):
        self.allowance = allowance
        self.recorded: list[tuple[str, int]] = []
        self.blocked = blocked
        self.exhausted = False
        self.closed = False

    async def record(self, event_name, count=1):
        self.recorded.append((event_name, count))
        if self.allowance is not None and sum(n for _, n in self.recorded) >= self.allowance:
            self.exhausted = True
            return True
        return False

    async def close(self):
        self.closed = True


# --------------------------------------------------------------------------- the site
BASE = "https://clutch.co"


def review_md(slug: str, i: int) -> str:
    return (
        f"#### Project {i} for {slug}\n**The Project**\n- Services: Web Development\n"
        f"- Project size: $10,000 to $49,999\n\n**Project Summary**: Summary {i}\n\n"
        f"**Review Rating**: 5.0\n- Quality: 5.0\n\n**The Reviewer**\nCEO, Client {i}\n"
        f"- Industry: Retail\n- Verified\n\n**The Review** — Jan {1 + i % 28}, 20{10 + i // 28}\n\n"
        f"**Feedback Summary**: Feedback {i}\n\n---\n\n"
    )


def profile_md(slug: str, declared: int, first: int) -> str:
    name = slug.replace("-", " ").title()
    return (
        f"# {name}\n{name} Reviews ({declared}), Pricing, Services & Verified Ratings\n"
        f"- 4.8 out of 5 average review rating\n\n"
        f"[Visit Website](https://{slug}.example.com/?utm_source=clutch.co)\n\nWe build things.\n\n"
        f"## Reviews\n\n### {name} Reviews\n\n" + "".join(review_md(slug, i) for i in range(first))
    )


def reviews_page_md(slug: str, start: int, count: int) -> str:
    return "# Reviews\n\n" + "".join(review_md(slug, i) for i in range(start, start + count))


def directory_md(tag: str, count: int, start: int = 0) -> str:
    out = ["# Top Companies\n"]
    for i in range(start, start + count):
        slug = f"{tag}-co-{i}"
        out.append(
            f"### [{tag.title()} Co {i}]({BASE}/profile/{slug})\n\n"
            f"#### 4.{i % 10} out of 5 star rating ({10 + i} reviews)\n- $5,000+ minimum project size\n"
            f"- 10 - 49 employees\n- $50 - $99 / hr\n- Austin, TX\n\n#### Services provided\n"
            f"- 60% Web Development\n- 40% UX/UI Design\n\n#### Company description\nWe are company {i}.\n"
            f"[Visit Website](https://{slug}.example.com/?utm_source=clutch.co)\n"
        )
    return "\n".join(out)


def directory_html(tag: str, count: int, start: int = 0) -> str:
    cards = []
    for i in range(start, start + count):
        slug = f"{tag}-co-{i}"
        cards.append(
            f'<h3 class="provider__title"><a class="provider__title-link" href="/profile/{slug}">'
            f'{tag.title()} Co {i}</a></h3><span class="sg-rating__number">4.5</span>'
            f'<a class="sg-rating__reviews">{10 + i} reviews</a>'
        )
    return "<html><body>" + "\n".join(cards) + "</body></html>"


def search_html(slugs: list[str]) -> str:
    return "<html><body>" + "".join(f'<a href="/profile/{s}">{s}</a>' for s in slugs) + "</body></html>"


class Site:
    """Stand-in for the page fetcher (`ClutchFetcher`), with scripted pages.

    `pages` maps a URL to its body, to a FetchResult, to an exception to raise,
    or to a callable returning one of those. Every fetch takes `seconds` on the
    fake clock. Like the real fetcher, a fetch that is handed a clock gives up
    with `cut=True` when the clock has under two seconds left, or runs out
    while the page is being read.
    """

    def __init__(self, clock: FakeClock | None = None, seconds: float = 0.0) -> None:
        self.pages: dict[str, object] = {}
        self.calls: list[str] = []
        self.left_at_call: list[float | None] = []
        self.clock = clock
        self.seconds = float(seconds)
        self.slow: dict[str, float] = {}        # per-URL duration
        self.hang: set[str] = set()             # URLs that never answer
        self.before_fetch = None                # async callable(url), e.g. to fire an event

    # -- content
    def add_profile(self, slug: str, *, declared: int = 0, first: int = 0, per_page: int = 10) -> str:
        """A company with `declared` reviews, `first` of them on the profile
        page and the rest `per_page` at a time on the review pages 2, 3, ..."""
        url = f"{BASE}/profile/{slug}"
        self.pages[f"{url}.md"] = profile_md(slug, declared, first)
        self.pages[url] = "<html><body>profile html</body></html>"
        start, page = first, 2
        while start < declared:
            count = min(per_page, declared - start)
            self.pages[f"{url}.md?page={page}"] = reviews_page_md(slug, start, count)
            start += count
            page += 1
        return url

    def add_directory(self, path: str, tag: str, pages: list[int]) -> str:
        """A directory whose page N lists `pages[N]` companies, numbered on."""
        url = f"{BASE}/{path}"
        start = 0
        for index, count in enumerate(pages):
            if index == 0:
                self.pages[f"{url}.md"] = directory_md(tag, count, start)
            else:
                self.pages[f"{url}?page={index + 1}"] = directory_html(tag, count, start)
            start += count
        return url

    def add_search(self, query: str, slugs: list[str]) -> None:
        from src.clutch import search_url
        self.pages[search_url(query)] = search_html(slugs)

    # -- the fetcher's interface
    async def fetch(self, url, expect=None, start_tier=None, clock=None):
        self.calls.append(url)
        self.left_at_call.append(None if clock is None else clock.left())
        if self.before_fetch is not None:
            await self.before_fetch(url)
        if clock is not None and clock.out_of_time(F.ATTEMPT_MIN_SECONDS):
            return F.FetchResult(url, 0, "", False, "unblocker", F.ERR_OUT_OF_TIME, cut=True)
        if url in self.hang:
            await asyncio.sleep(3600)
        took = self.slow.get(url, self.seconds)
        if took:
            left = None if clock is None else clock.left()
            if left is not None and took > left:
                # The time runs out while the page is being read.
                if self.clock is not None:
                    self.clock.advance(left)
                return F.FetchResult(url, 0, "", False, "unblocker", F.ERR_OUT_OF_TIME, cut=True)
            if self.clock is not None:
                self.clock.advance(took)
        page = self.pages.get(url)
        if callable(page):
            page = page()
        if isinstance(page, BaseException):
            raise page
        if isinstance(page, F.FetchResult):
            return page
        if page is None:
            return F.FetchResult(url, 404, "", False, "unblocker", F.describe_status(404))
        if expect is not None and expect not in page:
            return F.FetchResult(url, 200, "", False, "unblocker", F.ERR_BLOCKED)
        return F.FetchResult(url, 200, page, True, "unblocker")


# --------------------------------------------------------------------------- driving main()
class _TimedRunState(RunState):
    """RunState whose clock is the test's fake clock."""

    fake_clock: FakeClock | None = None
    timeout_in: float | None = None
    every_s: float | None = None

    @classmethod
    async def start(cls, *args, **kwargs):
        state = await super().start(*args, **kwargs)
        if cls.fake_clock is not None:
            margin = kwargs.get("margin", 25.0)
            seconds = None if cls.timeout_in is None else cls.timeout_in - margin
            state.clock = RunClock(seconds, clock=cls.fake_clock)
        if cls.every_s is not None:
            state.checkpoint._every_s = cls.every_s
        _TimedRunState.last = state
        _TimedRunState.last_kwargs = dict(kwargs)
        return state


async def _main_with(actor: FakeActor, site: Site, guard, enrich, clock, every_s) -> None:
    saved = (M.Actor, M.FreeTierGuard, M.build_fetcher, M.RunState, M.maybe_enrich_business_rows, M._guard)

    async def start_guard():
        return guard

    async def fake_build_fetcher(_actor, **_kwargs):
        return site

    _TimedRunState.fake_clock = clock
    _TimedRunState.timeout_in = actor.timeout_in
    _TimedRunState.every_s = every_s
    M.Actor = actor
    M.FreeTierGuard = SimpleNamespace(start=start_guard)
    M.build_fetcher = fake_build_fetcher
    M.RunState = _TimedRunState
    if enrich is not None:
        M.maybe_enrich_business_rows = enrich
    M._guard = None
    try:
        await M.main()
    finally:
        (M.Actor, M.FreeTierGuard, M.build_fetcher, M.RunState, M.maybe_enrich_business_rows, M._guard) = saved


def run_main(actor: FakeActor, site: Site, *, guard=None, enrich=None, clock: FakeClock | None = None,
             every_s: float | None = None) -> FakeGuard:
    """Run the Actor's real main() once over the fakes. A hard kill (Killed)
    ends it the way the platform would: with no clean-up. Returns the guard."""
    guard = guard if guard is not None else FakeGuard()
    clock = clock if clock is not None else actor.clock
    try:
        asyncio.run(_main_with(actor, site, guard, enrich, clock, every_s))
    except Killed:
        pass
    return guard


def identity(row: dict) -> tuple:
    """What makes a result row the same row in two runs."""
    kind = row.get("result_type")
    if kind == "review":
        return (kind, row.get("profile_url"), row.get("title"), row.get("review_date"))
    return (kind, row.get("profile_url"))


def without_clock(row: dict) -> dict:
    out = dict(row)
    out.pop("fetched_at", None)
    return out
