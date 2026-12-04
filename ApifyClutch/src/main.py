"""Apify Actor entry point for the Clutch.co API.

Three modes. `directory` (the default) walks any Clutch directory or category
page and returns one row per listed company. `profiles` collects specific
company profiles in full, optionally with every client review. `search` runs a
keyword query and then collects the profiles it finds.

Profiles and reviews come from Clutch's own markdown rendering
(`/profile/{slug}.md`), which the site publishes for AI agents. It is smaller
than the HTML, better structured, and carries fields the HTML cards omit, so a
profile row can carry publish-ready `markdown` at no extra fetch. Raw `html` is
an opt-in format because it costs a second request.

Directory mode reads page 0 from the directory's `.md` twin (lighter and more
reliable, and it carries website and description the HTML cards omit) and deeper
pages from the paginating HTML, because the `.md` twin ignores `?page=`. Every
directory fetch escalates through the proxy tiers on a soft challenge. Directory
rows carry structured fields; `markdown` and `html` formats apply to profile rows.

Charges pay-per-event: `listing-scraped` per directory row, `profile-scraped`
per company profile, `review-scraped` per client review.

Every row is stored first and charged right after, one row at a time, through
the shared `apify-run-state` package. The same package tells a restarted run
(a migration, a reboot, a resurrect) what its dataset already holds, so nothing
is stored or charged twice, and it ends the run on its own shortly before the
time limit, with its rows kept, instead of letting the platform kill it.

Spending limit: the run asks whether the customer's limit still covers a row
before it fetches a page, before it starts a row and before it stores one; a
row the limit cannot pay for is neither fetched nor stored nor charged. The
opt-in business-email add-on is charged after its row is stored, never before.
"""

from __future__ import annotations

# MCP origin compatibility shim - must run before any Apify SDK call that
# triggers run-origin validation (e.g. set_status_message in SDK 3.x). Without
# it, runs initiated via the hosted Apify MCP server (meta.origin='MCP') crash
# in pydantic validation. Rule #30. Idempotent and fully guarded.
from .origin_compat import patch_unknown_run_origins  # noqa: E402
patch_unknown_run_origins()

import asyncio
import datetime
import os
import traceback
from collections import Counter
from decimal import Decimal

from apify import Actor
from apify_free_tier import FreeTierGuard
from apify_run_state import (
    ABORTED, BUDGET, ERROR, ROW_FEE_EVENT, TIME, RunState, Stopped, wait_or_stop,
)
from dotenv import load_dotenv

from .clutch import (
    directory_page_url,
    markdown_url,
    normalize_directory_url,
    normalize_profile_url,
    parse_directory_html,
    parse_directory_markdown,
    parse_profile_html,
    parse_profile_markdown,
    parse_reviews_markdown,
    parse_search_html,
    review_page_url,
    search_url,
)
from .enrich_addon import AddonCharges, EnrichCut, enrich_requested, maybe_enrich_business_rows
from .fetcher import PROXY_SETUP_SECONDS, build_fetcher

load_dotenv()

# What one row costs when the run's own price for it cannot be read. The
# up-front estimate normally uses the customer's live price (see `_row_cost`);
# these stand in only when the charging manager reports none.
LISTING_COST = Decimal("0.0004")
PROFILE_COST = Decimal("0.0028")
REVIEW_COST = Decimal("0.0004")

MAX_ITEMS = 10000            # hard per-run delivery cap
MAX_DIRECTORY_URLS = 100
MAX_PROFILE_URLS = 500
MAX_QUERIES = 20
MAX_PAGES_PER_DIRECTORY = 50
MAX_REVIEWS_PER_PROFILE = 2000
# Directory pages carry 70-91 companies (organic plus sponsored and featured
# blocks). The budget estimate deliberately uses the high end so a run never
# plans more pages than it can pay for.
LISTINGS_PER_PAGE = 90

CHUNK = 10                   # targets per chunk: push+charge before fetching more
CONCURRENCY = 5              # parallel fetches inside one chunk
# Clutch serves directory pages with variable completeness even through the
# Unblocker proxy: the same category can come back with 50 companies or a partial
# 9. A partial page still contains the listing marker, so the fetcher cannot
# reject it. Defence: fetch a directory page up to DIR_MAX_TRIES times (Unblocker
# rotates IP each time) and keep the fullest result; stop early once a page looks
# complete (a full page-0 is ~50, so DIR_FULL_ROWS trades a little cost for
# reliability). Genuinely small categories just return their stable max.
DIR_FULL_ROWS = 45
DIR_MAX_TRIES = 3

LISTING_EVENT = "listing-scraped"
PROFILE_EVENT = "profile-scraped"
REVIEW_EVENT = "review-scraped"
# The three kinds of result row. Error rows and the free-tier notice row are
# not results: they are never charged an event and never counted.
RESULT_TYPES = ("listing", "profile", "review")

# --- Time limit ------------------------------------------------------------
# The run's clock runs out this long before the platform's timeout. After it,
# nothing is fetched and no new row is started; what is left is the closing
# bookkeeping (under a second) and the end of the process, which takes 14 to
# 20 s in this Actor's 128 MB container. 36 s keeps every upstream attempt,
# including the 1 s safety net on its timeout, out of the last 35 s of the run.
EXIT_MARGIN_SECONDS = 36.0
# Least time (before the clock runs out) worth starting another batch of page
# fetches, or one more review page, with.
FETCH_NEED_SECONDS = 15.0
# Storing one row and charging it is two platform calls: a row is only started
# when this much time is left for them.
ROW_NEED_SECONDS = 3.0
# A row with the business-email add-on first reads the company's website and
# waits for a verification; it is only started with this much time left, and
# the lookup is cut ROW_NEED_SECONDS before the clock runs out.
ENRICH_NEED_SECONDS = 30.0

FINISHED_MESSAGE = (
    "This run had already finished. Nothing was fetched, stored or charged again. "
    "Start a new run to get fresh results."
)


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _clean(row: dict) -> dict:
    """Drop None-valued keys before pushing. The dataset schema validates pushed
    items at runtime, so a null value would fail validation; omitting is valid."""
    return {k: v for k, v in row.items() if v is not None}


# Set once in _run() after the free-tier guard starts; closed in main().
_guard = None


async def _fail(message: str, error_type: str) -> None:
    Actor.log.error(message)
    await Actor.push_data(_clean({
        "result_type": "error",
        "error_message": message,
        "error_type": error_type,
        "fetched_at": _now(),
    }))
    await Actor.set_status_message(message, is_terminal=True)


async def _push_error(label: str, message: str, error_type: str = "FetchError") -> None:
    await Actor.push_data(_clean({
        "result_type": "error",
        "source_url": label,
        "error_message": message,
        "error_type": error_type,
        "fetched_at": _now(),
    }))


def _describe_failure(failure: BaseException) -> str:
    """An unexpected error, safe for the run log: its type and the places in
    this Actor's own source it passed through (`main.py:812 < main.py:640`,
    innermost first). Never its message and never a frame outside `src/`."""
    own_dir = os.path.dirname(os.path.abspath(__file__))
    places: list[str] = []
    for frame in reversed(traceback.extract_tb(failure.__traceback__)):
        if os.path.dirname(os.path.abspath(frame.filename)) == own_dir:
            places.append(f"{os.path.basename(frame.filename)}:{frame.lineno}")
    kind = type(failure).__name__
    return f"{kind} at {' < '.join(places[:6])}" if places else kind


def _formats(actor_input: dict) -> set[str]:
    raw = actor_input.get("outputFormats") or ["json", "markdown"]
    if isinstance(raw, str):
        raw = [raw]
    picked = {str(f).strip().lower() for f in raw if str(f).strip()}
    return picked & {"json", "markdown", "html"} or {"json", "markdown"}


def _row_cost(budget, event: str, fallback: Decimal) -> Decimal:
    """What one row of `event` costs this customer: the event at the price of
    their plan plus the platform's fee for storing the row. `fallback` is used
    when the run reports no price for the event."""
    price = budget.price(event)
    if price <= 0:
        return fallback
    return price + budget.price(ROW_FEE_EVENT)


def _budget_units(unit_cost: Decimal) -> int | None:
    """How many billable units this run can pay for, or None when uncapped.

    Measured against the run's whole limit, not what is left of it, so a
    restarted run plans the same pages or profiles as its first start; the
    check before every row (`_Batch.halt`) is what keeps the run inside the
    money that is really left."""
    if not Actor.is_at_home() or unit_cost <= 0:
        return None
    try:
        max_budget = Actor.get_charging_manager().get_max_total_charge_usd()
    except Exception:  # noqa: BLE001
        Actor.log.warning("Could not read the run budget; proceeding uncapped by budget.")
        return None
    if max_budget is None:
        return None
    # No charge cap on this run (unmonetized actor, or a user with no spend
    # limit) comes back as Infinity. int(Infinity) raises, and a missing cap
    # simply means there is nothing to cap against.
    if not Decimal(str(max_budget)).is_finite():
        return None
    return int(Decimal(str(max_budget)) / unit_cost)


# ---------------------------------------------------------------------------
# Input
# ---------------------------------------------------------------------------
class InputError(ValueError):
    """Input the Actor cannot work with. The text is shown to the customer."""

    def __init__(self, message: str, error_type: str = "InvalidInput") -> None:
        super().__init__(message)
        self.error_type = error_type


def prepare_input(actor_input: dict) -> dict:
    """Validate and normalize the input: the mode, the limits and the URL or
    query list of that mode. Raises InputError with the customer-facing text.

    The checks, their order and their texts are the Actor's input contract;
    every entry point goes through this one function so they cannot drift.
    """
    mode = (actor_input.get("mode") or "directory").strip().lower()
    if mode not in ("directory", "profiles", "search"):
        raise InputError(f"Unknown mode '{mode}'. Use 'directory', 'profiles', or 'search'.")

    formats = _formats(actor_input)
    include_reviews = bool(actor_input.get("includeReviews", True))
    max_items = max(1, min(int(actor_input.get("maxItems") or 1000), MAX_ITEMS))
    max_pages = max(1, min(int(actor_input.get("maxPagesPerDirectory") or 1),
                           MAX_PAGES_PER_DIRECTORY))
    max_reviews = max(1, min(int(actor_input.get("maxReviewsPerProfile") or 100),
                             MAX_REVIEWS_PER_PROFILE))

    directory_urls: list[str] = []
    profile_urls: list[str] = []
    queries: list[str] = []

    if mode == "directory":
        for raw in (actor_input.get("directoryUrls") or [])[:MAX_DIRECTORY_URLS]:
            value = raw.get("url") if isinstance(raw, dict) else raw
            if (norm := normalize_directory_url(str(value or ""))):
                directory_urls.append(norm)
        if not directory_urls:
            raise InputError(
                "No valid Clutch directory URLs were provided. Give at least one URL like "
                "https://clutch.co/web-developers or https://clutch.co/us/agencies/digital-marketing.")
    elif mode == "profiles":
        for raw in (actor_input.get("profileUrls") or [])[:MAX_PROFILE_URLS]:
            value = raw.get("url") if isinstance(raw, dict) else raw
            if (norm := normalize_profile_url(str(value or ""))):
                profile_urls.append(norm)
        if not profile_urls:
            raise InputError(
                "No valid Clutch profile URLs were provided. Give at least one URL like "
                "https://clutch.co/profile/ignite-visibility (or just the slug).")
    else:
        queries = [str(q).strip() for q in (actor_input.get("searchQueries") or [])
                   if str(q or "").strip()][:MAX_QUERIES]
        if not queries:
            raise InputError("No search queries were provided. Give at least one keyword.")

    return {
        "mode": mode,
        "formats": formats,
        "include_reviews": include_reviews,
        "max_items": max_items,
        "max_pages": max_pages,
        "max_reviews": max_reviews,
        "directory_urls": directory_urls,
        "profile_urls": profile_urls,
        "queries": queries,
    }


# ---------------------------------------------------------------------------
# What a restarted run already has
# ---------------------------------------------------------------------------
def _is_result_row(row: dict) -> bool:
    """Whether a dataset row is a delivered listing, profile or review."""
    return row.get("result_type") in RESULT_TYPES


def _row_unit(row: dict) -> str | None:
    """The unit a delivered row belongs to: all listings form one group (they
    are told apart by company), a profile and its reviews by the profile URL."""
    if row.get("result_type") == "listing":
        return "listings"
    return row.get("profile_url")


def _row_key(row: dict) -> str | None:
    """Identity of a delivered listing: the company it lists. A run never
    delivers one company twice, before or after a restart."""
    if row.get("result_type") == "listing":
        return row.get("profile_url")
    return None


def _fingerprint(plan: dict, actor_input: dict) -> dict:
    """The input that decides what is fetched and delivered. Progress stored by
    a run is continued only by a run with the same work."""
    return {
        "mode": plan["mode"],
        "directoryUrls": plan["directory_urls"],
        "profileUrls": plan["profile_urls"],
        "searchQueries": plan["queries"],
        "formats": sorted(plan["formats"]),
        "includeReviews": plan["include_reviews"],
        "maxItems": plan["max_items"],
        "maxPagesPerDirectory": plan["max_pages"],
        "maxReviewsPerProfile": plan["max_reviews"],
        "enrichBusinessEmail": enrich_requested(actor_input),
    }


# ---------------------------------------------------------------------------
# Profile pages
# ---------------------------------------------------------------------------
async def fetch_page_twice(fetcher, url: str, expect: str | None = None, clock=None):
    """Fetch one light page through Unblocker, with one more try through a
    fresh Unblocker IP on failure. Returns the last FetchResult."""
    last = None
    for _ in range(2):
        res = await fetcher.fetch(url, expect=expect, start_tier="unblocker", clock=clock)
        if res.ok or res.cut:
            return res
        last = res
    return last


async def build_profile_row(fetcher, profile_url: str, text: str, formats: set[str],
                            clock=None) -> tuple[dict | None, list[dict]]:
    """The profile row of one company and the reviews its page carries.

    Returns (None, []) when the raw-HTML request was given up because the time
    ran out; the profile is then read again after a resurrect.
    """
    row = parse_profile_markdown(text, profile_url)
    reviews = row.pop("reviews", []) or []

    # Raw HTML is a second request, so it is opt-in only.
    if "html" in formats:
        html_res = await fetcher.fetch(profile_url, start_tier="unblocker", clock=clock)
        if html_res.cut:
            return None, []
        if html_res.ok:
            row["html"] = html_res.text
            # JSON-LD carries phone and a full postal address, which
            # the markdown does not expose.
            for key, value in parse_profile_html(html_res.text, profile_url).items():
                row.setdefault(key, value)
            if not row.get("phone"):
                row["phone"] = parse_profile_html(
                    html_res.text, profile_url).get("phone")
    if "markdown" in formats:
        row["markdown"] = text
    return row, reviews


def review_row(review: dict, profile_row: dict, profile_url: str) -> dict:
    """One review as the row the dataset gets."""
    return {
        **review,
        "company_name": profile_row.get("name"),
        "company_slug": profile_row.get("slug"),
        "profile_url": profile_url,
        "fetched_at": _now(),
    }


def _review_identity(review: dict) -> tuple:
    return (review.get("title"), review.get("review_date"))


# ---------------------------------------------------------------------------
# The batch run
# ---------------------------------------------------------------------------
class _Batch:
    """One batch run: its state, its row counter and why it has to stop."""

    def __init__(self, state: RunState, guard, fetcher, plan: dict, actor_input: dict) -> None:
        self.state = state
        self.guard = guard
        self.fetcher = fetcher
        self.plan = plan
        self.actor_input = actor_input
        self.total = state.rows          # rows delivered, including before a restart
        self.reason: str | None = None   # stopped early: time, abort, migration, limit, storage
        self.capped = False              # maxItems reached: the job is complete
        self.allowance_spent = False     # the free monthly allowance ended the run
        self.enrich = enrich_requested(actor_input)
        # Rows of each profile the dataset held when this container started.
        self.before: dict[str, int] = dict(state.resume.delivered.by_unit)

    @property
    def over(self) -> bool:
        return self.reason is not None or self.capped or self.allowance_spent

    def halt(self, need_seconds: float, event: str | None = None) -> bool:
        """Asked before anything new is started. True, with the reason kept,
        when the run was told to stop (abort, migration), fewer than
        `need_seconds` are left on its clock, or, with `event`, the customer's
        spending limit no longer covers one more row of that event and the
        platform's fee for storing it. Nothing is fetched for a row that
        cannot be paid for.

        The shared package lets the very first unit of a run use the exit
        margin; this Actor does not: at 128 MB the process needs up to 20 s to
        end, so no unit, first or not, may start inside the margin."""
        if self.reason is None:
            state = self.state
            if state.stop.is_set():
                self.reason = state.stop.reason or ABORTED
            elif state.clock.out_of_time(need_seconds):
                self.reason = TIME
            else:
                self.reason = state.why_stop(need_seconds=need_seconds, event=event,
                                             rows_per_unit=1 if event else 0)
        return self.reason is not None

    async def upstream(self, awaitable):
        """Await upstream work; abandon it the moment the run is aborted or is
        being moved to another server. Raises Stopped with the reason kept."""
        try:
            return await wait_or_stop(awaitable, self.state.stop)
        except Stopped:
            self.reason = self.reason or self.state.stop.reason or ABORTED
            raise

    async def deliver(self, row: dict, event: str, *, unit: str, noun: str,
                      enrichable: bool = False) -> bool:
        """Store one row, then charge it (in that order, in one step).

        Returns True when the run must stop here; the row itself may or may
        not have been delivered. A company row gets the opt-in business-email
        lookup first, as before; what the lookup costs is charged after the
        row is stored (see `charge_addon`).
        """
        with_addon = enrichable and self.enrich
        if self.halt(ENRICH_NEED_SECONDS if with_addon else ROW_NEED_SECONDS, event=event):
            return True
        addon: AddonCharges | None = None
        if with_addon:
            left = self.state.clock.left()
            addon = AddonCharges(Actor, self.state.budget, event)
            try:
                enriched = await self.upstream(maybe_enrich_business_rows(
                    [row], actor_input=self.actor_input, actor=Actor,
                    time_left=None if left is None else left - ROW_NEED_SECONDS,
                    charges=addon,
                ))
            except Stopped:
                return True
            except EnrichCut:
                # The lookup could not finish in the time left. The row is not
                # stored; a resurrect handles it again.
                self.reason = TIME
                return True
            row = enriched[0]

        delivery = await self.state.deliver([_clean(row)], unit=unit, event=event, per_row=True)
        stop = False
        if delivery.pushed:
            self.total += delivery.pushed
            # The free-tier guard is told about every charge, as it was when it
            # made the charge itself. True means the monthly allowance is spent;
            # the guard has already said so in the log, the status and a row.
            if await self.guard.record(event, delivery.charged):
                self.allowance_spent = True
                stop = True
            if addon is not None and addon.events and delivery.stop != ERROR:
                if not await self.charge_addon(addon):
                    return True
        if delivery.stop:
            self.reason = self.reason or delivery.stop
            stop = True
        if stop and delivery.stop != ERROR:
            Actor.log.warning(
                f"Charge limit reached after {self.total} {noun}(s). Stopping early.")
        return stop

    async def charge_addon(self, addon: AddonCharges) -> bool:
        """Charge what the business-email lookup of the row just stored costs.
        False when a charge could not be made and the run has to stop.

        The lookup was only allowed these charges because the spending limit
        covered them on top of the row, so they fit. The SDK's limit flag on
        one of them means no further lookup fits; rows without a lookup may
        still fit, so the run goes on and the next row decides.
        """
        for name, count in addon.events.items():
            try:
                await Actor.charge(name, count=count)
            except Exception as exc:  # noqa: BLE001
                exc_name = type(exc).__name__
                Actor.log.warning(f"Could not charge the {name} event ({exc_name}); stopping.")
                self.reason = self.reason or ERROR
                return False
        return True

    # ------------------------------------------------------------------
    # directory mode
    # ------------------------------------------------------------------
    async def run_directory(self) -> None:
        plan, state, fetcher = self.plan, self.state, self.fetcher
        directory_urls = plan["directory_urls"]
        max_pages, max_items = plan["max_pages"], plan["max_items"]

        # Cap pagination depth BEFORE fetching: every page is a separate
        # request, so trimming after the fact would pay for rows never sold.
        affordable = _budget_units(_row_cost(state.budget, LISTING_EVENT, LISTING_COST))
        page_budget = max_pages * len(directory_urls)
        if affordable is not None:
            affordable_pages = max(1, affordable // LISTINGS_PER_PAGE)
            if affordable_pages < page_budget:
                Actor.log.warning(
                    f"Run budget covers about {affordable_pages} directory page(s); "
                    f"{page_budget} were requested. Raise the budget or split the run.")
                page_budget = affordable_pages

        # Page 0 is read from the directory's `.md` twin: it carries website and
        # description fields the HTML cards omit. Deeper pages have no working
        # `.md` (the `.md` ignores ?page=), so they use the paginating HTML. Both
        # go through Apify Unblocker (`start_tier="unblocker"`): the platform's
        # shared datacenter egress soft-challenges these heavy pages, returning a
        # partial or empty body that direct-tier detection cannot catch. The
        # content marker still gives a second line of defence (escalate on a
        # stripped page); Unblocker's per-request price keeps the listing margin.
        #
        # Each page is one unit of the run, named by the position of its URL in
        # the input and its page number, so a restarted run knows which pages
        # are behind it.
        targets: list[dict] = []
        for index, url in enumerate(directory_urls):
            for page in range(max_pages):
                if len(targets) >= page_budget:
                    break
                if page == 0:
                    targets.append({"url": url, "page": 0, "fetch": markdown_url(url),
                                    "expect": "### [", "kind": "md",
                                    "unit": f"{index}:0"})
                else:
                    targets.append({"url": url, "page": page,
                                    "fetch": directory_page_url(url, page),
                                    "expect": "provider__title-link", "kind": "html",
                                    "unit": f"{index}:{page}"})
        state.total_units = len(targets)

        await Actor.set_status_message(
            f"Reading {len(targets)} directory page(s) from {len(directory_urls)} URL(s).")
        # Companies the dataset already lists (empty on a first start).
        seen_companies: set[str | None] = set(state.keys)

        def _parse_dir(text: str, tgt: dict) -> list:
            return (parse_directory_markdown(text, tgt["url"]) if tgt["kind"] == "md"
                    else parse_directory_html(text, tgt["url"]))

        async def fetch_dir_chunk(items: list[dict]) -> list:
            sem = asyncio.Semaphore(CONCURRENCY)

            async def one(t: dict):
                # Best-of-N: fetch up to DIR_MAX_TRIES times and keep the fullest
                # parse. Clutch returns partial pages at random even through
                # Unblocker; a fresh IP per retry usually yields the full page.
                async with sem:
                    best_rows: list = []
                    best_res = None
                    for _ in range(DIR_MAX_TRIES):
                        res = await fetcher.fetch(
                            t["fetch"], expect=t["expect"], start_tier="unblocker",
                            clock=state.clock)
                        if res.cut:
                            # Out of time before the page was read in full. A
                            # partial read is not delivered: the page is read
                            # again after a resurrect.
                            return t, res, []
                        if not res.ok:
                            best_res = best_res or res
                            continue
                        rows = _parse_dir(res.text, t)
                        if len(rows) > len(best_rows):
                            best_rows, best_res = rows, res
                        if len(rows) >= DIR_FULL_ROWS:
                            break
                    return t, best_res, best_rows

            # return_exceptions=True: a raised fetch must never bubble out and
            # abort the whole run silently (the /developers 0-row silent exit).
            return await asyncio.gather(
                *(one(t) for t in items), return_exceptions=True)

        # Pages finished before a restart are not read again.
        pending = [t for t in targets if not state.is_done(t["unit"])]
        for start in range(0, len(pending), CHUNK):
            if self.over or self.halt(FETCH_NEED_SECONDS, event=LISTING_EVENT):
                break
            chunk = pending[start:start + CHUNK]
            Actor.log.info(f"Chunk {start // CHUNK + 1}: {len(chunk)} directory page(s).")
            try:
                results = await self.upstream(fetch_dir_chunk(chunk))
            except Stopped:
                break
            for target, item in zip(chunk, results):
                if self.over:
                    break
                if isinstance(item, BaseException):
                    # The type only: the text of a client error carries the
                    # request and proxy address.
                    raised = type(item).__name__
                    Actor.log.warning(f"Directory page fetch raised: {raised}")
                    await _push_error("directory", "the page could not be read")
                    await state.unit_done(target["unit"], log=False)
                    continue
                tgt, res, rows = item
                Actor.log.info(
                    f"page {tgt['page']} kind={tgt['kind']} "
                    f"ok={res.ok if res else False} tier={res.tier if res else '-'} "
                    f"rows={len(rows)}")
                if res is not None and res.cut:
                    self.reason = self.reason or TIME
                    break
                if res is None or not res.ok:
                    await _push_error(
                        tgt["url"], (res.error if res else None) or "the page could not be read")
                    await state.unit_done(tgt["unit"], log=False)
                    continue
                if not rows:
                    if tgt["page"] == 0:
                        # A real category page always lists companies. Zero rows
                        # on page 0 of a 200 that passed the marker check means
                        # the layout changed; surface it rather than hide it.
                        await _push_error(tgt["url"],
                                          "the directory page returned no companies",
                                          "EmptyDirectory")
                    else:
                        # A later page with nothing is the end of pagination.
                        Actor.log.info("No listings on this page; treating as end of results.")
                    await state.unit_done(tgt["unit"], log=False)
                    continue
                for row in rows:
                    if self.total >= max_items:
                        self.capped = True
                        break
                    # Sponsored and featured cards repeat across pages, so the
                    # same company can appear on several. De-duplicate for the
                    # whole run: a caller must never be billed twice for one row.
                    key = row.get("profile_url")
                    if key in seen_companies:
                        continue
                    if await self.deliver({**row, "fetched_at": _now()}, LISTING_EVENT,
                                          unit="listings", noun="listing", enrichable=True):
                        break
                    seen_companies.add(key)
                else:
                    await state.unit_done(tgt["unit"], log=False)

    # ------------------------------------------------------------------
    # profiles and search modes
    # ------------------------------------------------------------------
    async def find_profiles(self) -> list[str] | None:
        """Search mode: the profile URLs the queries find, or None when the run
        has to stop or found nothing (the reason was then already reported)."""
        state, fetcher, queries = self.state, self.fetcher, self.plan["queries"]

        # A restarted run keeps the list its searches found the first time, so
        # it goes on with the same companies in the same order.
        kept = state.cursor.get("found") if isinstance(state.cursor, dict) else None
        if isinstance(kept, list) and kept and all(isinstance(u, str) for u in kept):
            Actor.log.info(
                f"Continuing with the {len(kept)} profile(s) the search found before the restart.")
            return list(kept)

        if self.halt(FETCH_NEED_SECONDS, event=PROFILE_EVENT):
            return None
        await Actor.set_status_message(f"Searching {len(queries)} query/queries.")
        try:
            results = await self.upstream(
                self.fetch_many([search_url(q) for q in queries], expect="/profile/"))
        except Stopped:
            return None
        found: list[str] = []
        for res in results:
            if not isinstance(res, BaseException) and res is not None and res.cut:
                self.reason = self.reason or TIME
                return None
            if isinstance(res, BaseException) or res is None or not res.ok:
                await _push_error("search", "the search page could not be read")
                continue
            found.extend(parse_search_html(res.text))
        # De-duplicate while preserving discovery order.
        seen: set[str] = set()
        profile_urls = [u for u in found if not (u in seen or seen.add(u))]
        if not profile_urls:
            await _fail("No company profiles matched those search queries.", "NoResults")
            return None
        Actor.log.info(f"Search found {len(profile_urls)} profile(s).")
        state.cursor = {"found": profile_urls}
        await state.tick()
        return profile_urls

    async def fetch_many(self, urls: list[str], expect: str | None = None) -> list:
        """Fetch a chunk concurrently, preserving input order.

        Every fetch goes through Unblocker (the platform's datacenter egress
        soft-challenges even the light `.md` pages intermittently), with one
        retry through a fresh Unblocker IP on failure. Returns FetchResults or,
        for a fetch that raised, the exception (return_exceptions), so the caller
        never aborts the whole run silently.
        """
        sem = asyncio.Semaphore(CONCURRENCY)
        fetcher, clock = self.fetcher, self.state.clock

        async def one(u: str):
            async with sem:
                return await fetch_page_twice(fetcher, u, expect=expect, clock=clock)
        return await asyncio.gather(*(one(u) for u in urls), return_exceptions=True)

    async def run_profiles(self, profile_urls: list[str]) -> None:
        plan, state = self.plan, self.state
        include_reviews, max_reviews = plan["include_reviews"], plan["max_reviews"]

        budget = state.budget
        per_profile_cost = _row_cost(budget, PROFILE_EVENT, PROFILE_COST) + (
            _row_cost(budget, REVIEW_EVENT, REVIEW_COST) * max_reviews if include_reviews
            else Decimal("0"))
        affordable = _budget_units(per_profile_cost)
        targets = profile_urls if affordable is None else profile_urls[:max(1, affordable)]
        if (skipped := len(profile_urls) - len(targets)) > 0:
            Actor.log.warning(
                f"Processing {len(targets)} of {len(profile_urls)} profile(s); {skipped} "
                f"skipped (run budget). Raise the budget or split the run.")
        # The status message counts profiles out of those the customer asked
        # for, not out of the ones the budget estimate kept.
        state.total_units = len(profile_urls)

        await Actor.set_status_message(f"Collecting {len(targets)} company profile(s).")

        # Each profile is one unit of the run, named by its slug (a URL given
        # twice gets "#1", "#2" on its repeats, and is delivered twice, as before).
        occurrences: Counter = Counter()
        units: list[tuple[str, str]] = []
        for url in targets:
            slug = url.rsplit("/", 1)[-1]
            units.append((slug if not occurrences[url] else f"{slug}#{occurrences[url]}", url))
            occurrences[url] += 1
        # Profiles finished before a restart are not read again. A URL that is
        # in the input more than once is always read again instead: the rows
        # the dataset holds for it cannot be told apart by occurrence, so they
        # are counted off one occurrence after the other (see `self.before`).
        pending = [(unit, url) for unit, url in units
                   if occurrences[url] > 1 or not state.is_done(unit)]

        for start in range(0, len(pending), CHUNK):
            chunk = pending[start:start + CHUNK]
            # The first company of the chunk needs its profile row paid for,
            # or, when that row was delivered before a restart, one review.
            first_event = REVIEW_EVENT if self.before.get(chunk[0][1], 0) > 0 else PROFILE_EVENT
            if self.over or self.halt(FETCH_NEED_SECONDS, event=first_event):
                break
            Actor.log.info(f"Chunk {start // CHUNK + 1}: {len(chunk)} profile(s).")
            try:
                results = await self.upstream(self.fetch_many(
                    [markdown_url(u) for _, u in chunk], expect="Pricing, Services"))
            except Stopped:
                break
            Actor.log.info(f"profile chunk returned {len(results)} result(s)")

            for (unit, profile_url), res in zip(chunk, results):
                if self.over:
                    break
                Actor.log.info(
                    f"profile {profile_url.rsplit('/', 1)[-1]}: "
                    f"exc={isinstance(res, BaseException)} "
                    f"ok={getattr(res, 'ok', None)} tier={getattr(res, 'tier', '-')} "
                    f"status={getattr(res, 'status', '-')} bytes={len(getattr(res, 'text', '') or '')}")
                if getattr(res, "cut", False):
                    self.reason = self.reason or TIME
                    break
                if isinstance(res, BaseException) or res is None or not res.ok:
                    Actor.log.info(f"profile fetch failed: {profile_url}")
                    await _push_error(
                        profile_url,
                        (res.error if res and not isinstance(res, BaseException) else None)
                        or "the profile could not be read")
                    await state.unit_done(unit, log=False)
                    continue
                try:
                    finished = await self.one_profile(profile_url, res.text)
                except Stopped:
                    break
                if finished:
                    await state.unit_done(unit, log=False)

    def _reviews_follow(self, row: dict, reviews: list) -> bool:
        """Whether reviews of this profile would still be delivered after its
        profile row: reviews were asked for and the page carries some, or the
        profile declares some that the review pages would bring."""
        if not self.plan["include_reviews"]:
            return False
        return bool(reviews[:self.plan["max_reviews"]]) or (row.get("review_count") or 0) > 0

    async def one_profile(self, profile_url: str, text: str) -> bool:
        """Deliver one company: its profile row, then its reviews page by page.
        True when the profile is finished, False when the run had to stop or
        reached maxItems first."""
        plan, state, fetcher = self.plan, self.state, self.fetcher
        max_items, max_reviews = plan["max_items"], plan["max_reviews"]

        row, reviews = await self.upstream(
            build_profile_row(fetcher, profile_url, text, plan["formats"], clock=state.clock))
        if row is None:
            self.reason = self.reason or TIME
            return False

        if self.total >= max_items:
            self.capped = True
            return False
        if self.before.get(profile_url, 0) > 0:
            # The profile row is already in the dataset (stored and charged
            # before the restart); only its remaining reviews are left.
            self.before[profile_url] -= 1
        else:
            stored_before = self.total
            if await self.deliver({**row, "fetched_at": _now()}, PROFILE_EVENT,
                                  unit=profile_url, noun="profile", enrichable=True):
                # The run stops here. A profile whose row was stored and that
                # has no reviews to follow is finished (and counted so in the
                # status message); one with reviews still to come is not, so
                # a resurrect continues with its reviews.
                return self.total > stored_before and not self._reviews_follow(row, reviews)

        if not plan["include_reviews"]:
            return True

        async def deliver_reviews(batch: list[dict]) -> bool:
            for review in batch:
                if self.before.get(profile_url, 0) > 0:
                    self.before[profile_url] -= 1      # delivered before the restart
                    continue
                if self.total >= max_items:
                    self.capped = True
                    return False
                # Reviews are not enrichable; push without Module B work.
                if await self.deliver(review_row(review, row, profile_url), REVIEW_EVENT,
                                      unit=profile_url, noun="row"):
                    return False
            return True

        # Page 1 reviews already arrived with the profile; only paginate
        # when the caller asked for more than that page delivered.
        first = list(reviews[:max_reviews])
        collected = len(first)
        declared = row.get("review_count") or 0
        seen_reviews = {_review_identity(r) for r in first}
        if not await deliver_reviews(first):
            return False
        # Pages 0 and 1 serve the same first block, so deeper paging
        # starts at 2. Each page is delivered when it arrives.
        page = 2
        while (collected < max_reviews and collected < declared
               and page <= MAX_PAGES_PER_DIRECTORY):
            if self.halt(FETCH_NEED_SECONDS, event=REVIEW_EVENT):
                return False
            r = await self.upstream(fetcher.fetch(
                review_page_url(profile_url, page), start_tier="unblocker", clock=state.clock))
            if r.cut:
                self.reason = self.reason or TIME
                return False
            if not r.ok:
                await _push_error(profile_url, r.error or "a review page could not be read")
                break
            fresh = [
                rv for rv in parse_reviews_markdown(r.text)
                if _review_identity(rv) not in seen_reviews
            ]
            if not fresh:
                break
            for rv in fresh:
                seen_reviews.add(_review_identity(rv))
            batch = fresh[:max_reviews - collected]
            collected += len(batch)
            if not await deliver_reviews(batch):
                return False
            page += 1
        return True


async def _run() -> None:
    actor_input = await Actor.get_input() or {}

    # 1. Validate and normalize input BEFORE touching anything else, so an
    #    empty-input run exits cleanly.
    try:
        plan = prepare_input(actor_input)
    except InputError as err:
        await _fail(str(err), err.error_type)
        return
    mode = plan["mode"]

    # Free-tier cap. Paying users are unaffected and make no database call; a
    # free user already over their monthly allowance is turned away here, after
    # the cheap local validation but before any network fetch. close() in main().
    global _guard
    _guard = await FreeTierGuard.start()
    if _guard.blocked:
        return

    # Where does this run stand? A first start finds nothing. A restarted run
    # (migration, reboot, resurrect) finds the rows its dataset already holds
    # and, usually, a checkpoint of the pages or profiles it had finished.
    state = await RunState.start(
        _fingerprint(plan, actor_input),
        unit_of=_row_unit,
        key_of=_row_key,
        is_result=_is_result_row,
        fields=["result_type", "profile_url"],
        events=[LISTING_EVENT, PROFILE_EVENT, REVIEW_EVENT],
        unit_label="directory page" if mode == "directory" else "profile",
        row_label="row",
        margin=EXIT_MARGIN_SECONDS,
        actor=Actor,
    )
    if state.resume.finished:
        Actor.log.info(FINISHED_MESSAGE)
        await Actor.set_status_message(FINISHED_MESSAGE, is_terminal=True)
        await state.close()
        return

    fetcher = await build_fetcher(Actor, setup_timeout=state.clock.capped(PROXY_SETUP_SECONDS))
    batch = _Batch(state, _guard, fetcher, plan, actor_input)

    if mode == "directory":
        await batch.run_directory()
    else:
        profile_urls = plan["profile_urls"]
        if mode == "search":
            profile_urls = await batch.find_profiles()
        if profile_urls:
            await batch.run_profiles(profile_urls)
        elif batch.reason is None:
            # The searches found no company: said in an error row and the
            # status message. Marked finished so a resurrect does nothing.
            await state.close(final_write=True)
            return

    # The guard sets its own terminal message when the allowance is spent; only
    # save the place, so a later resurrect does not start over.
    if batch.allowance_spent or _guard.exhausted:
        Actor.log.info(f"Run complete: {batch.total} row(s) collected.")
        await state.save()
        return
    if batch.reason is not None:
        # Time limit, abort, move to another server, spending limit, or rows
        # that could not be stored: save the place and say so in the status
        # message. A resurrect continues after the last delivered row.
        if batch.reason == BUDGET:
            Actor.log.info(f"Run complete: {batch.total} row(s) collected.")
        if await state.close(batch.reason):
            return      # moving to another server; the run restarts there
        if batch.reason == ERROR:
            raise RuntimeError("results could not be stored")
        return

    # Emit the final count as a real log line. `set_status_message` sets the run's
    # status message, which is NOT part of the log stream, and the dataset
    # itemCount metadata is eventually-consistent (reads 0 for seconds after a run
    # finishes). Neither is a reliable post-run ground truth, so a run-summary log
    # line is the thing to read when judging output. (2026-09-08: the lagging
    # itemCount once looked like a profiles/search reliability bug that was not real.)
    Actor.log.info(f"Run complete: {batch.total} row(s) collected.")
    # Mark the run finished, so resurrecting it does nothing.
    await state.close(final_write=True)
    await Actor.set_status_message(f"Done. {batch.total} row(s) collected.", is_terminal=True)


async def main() -> None:
    async with Actor:
        # Server Actor mode: started by the platform to answer HTTP requests
        # (src/standby.py). Imported only here, so a batch run loads nothing
        # of the server and nothing in the batch path below changes.
        if getattr(getattr(Actor, "configuration", None), "meta_origin", None) == "STANDBY":
            from .standby import serve
            await serve()
            return
        try:
            await _run()
        except Exception as failure:  # noqa: BLE001
            # A raised _run() must not exit silently with 0 rows. Say what
            # kind of error it was and where in this Actor's own code, and
            # surface an error row so the failure is visible. The error's text
            # and the full traceback stay out of the run log: they can carry a
            # request address with proxy credentials, or the paths of the
            # libraries underneath.
            described = _describe_failure(failure)
            Actor.log.error(f"Run failed: {described}")
            try:
                await _push_error("run", "the run failed unexpectedly", "RunError")
            except Exception:  # noqa: BLE001
                pass
        finally:
            if _guard is not None:
                await _guard.close()
            Actor.log.info(
                "Thanks for running this Actor. Support, docs, and more data "
                "sources: https://www.alphaosint.com"
            )
