"""Server mode: one Clutch company profile per HTTP request.

Runs when Apify starts the Actor as a Server Actor (meta.origin STANDBY). In
multi-tenant mode one run serves many callers at once. The run belongs to the
Actor's owner, so each charge is attributed to the caller by the request ID
the platform stamps on every proxied request (X-Actor-Request-ID) and posted
to the run's charge endpoint. There is no caller-side maxTotalChargeUsd to
check: the caller's account settles each charge.

Callers are routed to separate pools of runs by plan. Every caller gets the
same profile a batch run delivers. A free-plan caller also gets the batch
run's monthly allowance (FREE_MAX), keyed by the caller's user ID
(X-Apify-User-ID) in the shared free-tier ledger, so a free user's batch runs
and HTTP calls share one allowance.

Endpoints:

    GET  /          what this server offers (free)
    GET  /profile   one company profile, parameters as a query string
    POST /profile   the same, parameters as a JSON body

/profile takes one company per request as `profileUrl` (a Clutch profile URL
or just its slug), checked by the batch run's own input checks with the same
messages, and `outputFormats` (json, markdown). A `profileUrls` list is
accepted when it holds exactly one entry. The response holds the same profile
row a batch run pushes to its dataset.

What stays a normal Actor run, answered here with a 400 that says so:
directory pages and keyword searches, several profiles at once, client reviews
(`includeReviews`), the raw `html` output format (a second request for a large
page) and the business-email add-on (`enrichBusinessEmail`), which starts a
verification that can take minutes, reads the run's own price list to decide
who may use it and runs under the token of the run it is in.

Billing matches a one-profile batch run without reviews: one `profile-scraped`
per returned profile. Invalid input, a profile the site does not have and a
page that could not be read are free. The charge goes through before the row
is returned; if it does not go through, no row is returned.

Latency: the whole lookup runs on a clock of REQUEST_BUDGET_SECONDS, well
inside the platform's 5-minute request limit. It is the same clock object the
batch run hands the page fetcher, so every attempt's timeout is cut to the
time left; a profile not read by then answers 502 unbilled.

Nothing here writes to the pool run's dataset, key-value store or status
message, and no error text of a client or of the platform is logged or
returned as it is.
"""

from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import os
import time
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Optional

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from apify import Actor, Event
from apify_free_tier import messages as free_tier_messages
from apify_free_tier.db import UsageDB, UsageDBError
from apify_run_state import RunClock

from .clutch import markdown_url
from .fetcher import build_fetcher
from .main import (
    PROFILE_EVENT,
    InputError,
    _clean,
    _now,
    build_profile_row,
    fetch_page_twice,
    prepare_input,
)

# Sent by the platform until the server answers; any response means ready.
READINESS_PROBE_HEADER = "x-apify-container-server-readiness-probe"
# Stamped by the Standby controller on every request it proxies.
REQUEST_ID_HEADER = "x-actor-request-id"
# Set by the platform after it validates the caller's token: the caller's
# Apify user ID, nothing else.
CALLER_ID_HEADER = "x-apify-user-id"

# A run's standby.deployment names the pool it serves.
FREE_POOL = "MULTI_TENANT_FREE_USERS"

# Charges on one run slow down when several land at once (measured
# 2026-10-31: 5 in parallel took ~6 s each, 10 took ~10 s; one at a time ~1 s).
# Every attempt reuses the idempotency key, which the platform keeps for
# 3 minutes, so retrying never bills twice. Worst case is about 64 s.
CHARGE_TIMEOUT_SECONDS = 15.0
CHARGE_ATTEMPTS = 4
CHARGE_BACKOFF_SECONDS = (0.5, 1.0, 2.0)
# Too many requests is worth retrying; any other 4xx will not change.
RETRYABLE_4XX = {429}

# The whole lookup of one request, well inside the platform's 5 minutes. The
# page fetcher gets a clock of this length and cuts every attempt to the time
# left on it; the outer wait is a safety net on top.
REQUEST_BUDGET_SECONDS = 150.0
REQUEST_HARD_CAP_SECONDS = REQUEST_BUDGET_SECONDS + 10.0

# Header names (never values) of the first few requests are logged, so the
# run log shows what the platform passes through about each caller.
HEADER_NAMES_TO_LOG = 3
# Never logged even by name; values are never logged at all.
_PRIVATE_HEADERS = {"authorization", "cookie", "x-apify-token"}

# The marker a real profile page always carries (the batch run's check).
PROFILE_MARKER = "Pricing, Services"
# What the fetcher answers for a page the site does not have.
NOT_FOUND_STATUS = 404

ONE_PER_REQUEST_MESSAGE = (
    "Send exactly one company per request as `profileUrl`. For several companies, "
    "start a normal Actor run with the `profileUrls` list."
)
PROFILES_ONLY_MESSAGE = (
    "Over HTTP this Actor returns one company profile per request (`profileUrl`). "
    "Directory pages and keyword searches run as a normal Actor run "
    "(mode 'directory' with `directoryUrls`, or mode 'search' with `searchQueries`)."
)
REVIEWS_MESSAGE = (
    "Client reviews are returned by a normal Actor run (mode 'profiles' with `includeReviews`). "
    "Over HTTP, leave `includeReviews` out or set it to false."
)
HTML_MESSAGE = (
    "The raw `html` output format is returned by a normal Actor run. "
    "Over HTTP, `outputFormats` may hold `json` and `markdown`."
)
ADDON_MESSAGE = (
    "The business-email add-on (`enrichBusinessEmail`) runs in a normal Actor run. "
    "Over HTTP, leave it out or set it to false."
)
NO_REQUEST_ID_MESSAGE = (
    "Call this Actor over HTTP at its Actor URL "
    "(https://<username>--<actor>.apify.actor) with an Apify API token."
)
FAILED_MESSAGE = "The profile could not be read in time. Nothing was billed. Try again."

_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}
_BOOLEAN_FIELDS = ("includeReviews", "enrichBusinessEmail")
_OFFERED_FORMATS = {"json", "markdown"}


class BillingError(RuntimeError):
    """The caller could not be charged, so no result may be returned."""

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------- input
def _values(query: Any, name: str) -> list[str]:
    if name not in query:
        return []
    raw = query.getall(name) if hasattr(query, "getall") else [query.get(name)]
    return [str(value).strip() for value in raw if str(value).strip()]


def parse_query(query: Any) -> tuple[Dict[str, Any], Optional[str]]:
    """Turn query-string parameters into the body `parse_body` checks.

    Booleans are true/false (or 1/0); `outputFormats` may be repeated or
    comma-separated. Unknown parameters are ignored, like unknown Actor input
    fields.
    """
    body: Dict[str, Any] = {}
    one = _values(query, "profileUrl")
    many = _values(query, "profileUrls")
    if len(one) > 1:
        many, one = many + one, []
    if one:
        body["profileUrl"] = one[0]
    if many:
        body["profileUrls"] = many
    for name in ("mode",):
        if _values(query, name):
            body[name] = _values(query, name)[0]
    for name in ("directoryUrls", "searchQueries"):
        if _values(query, name):
            body[name] = _values(query, name)
    formats = [part.strip() for value in _values(query, "outputFormats") for part in value.split(",") if part.strip()]
    if formats:
        body["outputFormats"] = formats
    for name in _BOOLEAN_FIELDS:
        values = _values(query, name)
        if not values:
            continue
        if values[0].lower() in _TRUE:
            body[name] = True
        elif values[0].lower() in _FALSE:
            body[name] = False
        else:
            return {}, f"{name} must be true or false."
    return parse_body(body)


def parse_body(body: Any) -> tuple[Dict[str, Any], Optional[str]]:
    """Check a JSON body and reduce it to what one request may ask for.

    Returns the batch-style input of a one-profile run without reviews:
    `{"mode": "profiles", "profileUrls": [<one entry or none>],
    "outputFormats": [...], "includeReviews": False}`, or an error text.
    """
    if not isinstance(body, dict):
        return {}, "The request body must be a JSON object with the Actor's input fields."

    for name in _BOOLEAN_FIELDS:
        if body.get(name) is not None and not isinstance(body[name], bool):
            return {}, f"{name} must be true or false."
    mode = body.get("mode")
    if mode is not None and not isinstance(mode, str):
        return {}, "mode must be a string."
    if (mode or "profiles").strip().lower() != "profiles" or body.get("directoryUrls") or body.get("searchQueries"):
        return {}, PROFILES_ONLY_MESSAGE

    wanted: list = []
    single = body.get("profileUrl")
    if single is not None:
        if not isinstance(single, str):
            return {}, "profileUrl must be a string."
        if single.strip():
            wanted.append(single)
    listed = body.get("profileUrls")
    if listed is not None:
        if isinstance(listed, (str, dict)):
            listed = [listed]
        if not isinstance(listed, list):
            return {}, "profileUrls must be a list."
        for entry in listed:
            value = entry.get("url") if isinstance(entry, dict) else entry
            if not isinstance(value, str):
                return {}, "profileUrls must hold profile URLs or slugs."
            if value.strip():
                wanted.append(value)
    if len(wanted) > 1:
        return {}, ONE_PER_REQUEST_MESSAGE

    formats = body.get("outputFormats")
    if formats is not None:
        if isinstance(formats, str):
            formats = [formats]
        if not isinstance(formats, list) or not all(isinstance(item, str) for item in formats):
            return {}, "outputFormats must be a list of format names."
        if any(item.strip().lower() == "html" for item in formats):
            return {}, HTML_MESSAGE
    if body.get("includeReviews") is True:
        return {}, REVIEWS_MESSAGE
    if body.get("enrichBusinessEmail") is True:
        return {}, ADDON_MESSAGE

    out: Dict[str, Any] = {"mode": "profiles", "profileUrls": wanted, "includeReviews": False}
    if formats:
        out["outputFormats"] = formats
    return out, None


# --------------------------------------------------------------------------- the platform
def _at_home() -> bool:
    return Actor.is_at_home()


async def charge_caller(
    session: ClientSession,
    request_id: str,
    event: str,
    count: int,
    *,
    api_base_url: Optional[str] = None,
    run_id: Optional[str] = None,
    token: Optional[str] = None,
) -> None:
    """Charge `count` of `event` to the caller of one Standby request.

    The idempotency key is the request ID plus the event name, so a retry
    after a lost response never bills twice. Raises BillingError when the
    charge is not confirmed. The run's own API URL, ID and token are used
    unless given.
    """
    config = Actor.configuration
    api_base_url = api_base_url or config.api_base_url
    run_id = run_id or config.actor_run_id
    token = token or config.token
    if not run_id or not token:
        raise BillingError("The run has no ID or token to charge with.")
    url = f"{api_base_url.rstrip('/')}/v2/actor-runs/{run_id}/charge"
    headers = {
        "Authorization": f"Bearer {token}",
        "Idempotency-Key": f"{request_id}:{event}",
    }
    body = {"eventName": event, "count": count, "requestId": request_id}
    status: Optional[int] = None
    for attempt in range(CHARGE_ATTEMPTS):
        if attempt:
            await asyncio.sleep(CHARGE_BACKOFF_SECONDS[min(attempt, len(CHARGE_BACKOFF_SECONDS)) - 1])
        try:
            async with session.post(
                url, json=body, headers=headers, timeout=ClientTimeout(total=CHARGE_TIMEOUT_SECONDS)
            ) as response:
                status = response.status
                if response.status < 300:
                    if attempt:
                        Actor.log.info(f"Charge confirmed on attempt {attempt + 1}.")
                    return
                if response.status < 500 and response.status not in RETRYABLE_4XX:
                    break  # a 4xx will not change on retry
                Actor.log.warning(f"Charge attempt {attempt + 1} returned HTTP {response.status}.")
        except (asyncio.TimeoutError, OSError, ClientError) as exc:
            # ClientError covers a dropped connection (ServerDisconnectedError,
            # ClientPayloadError), which is not an OSError: it is retried with
            # the same idempotency key like a timeout, never left unhandled.
            status = None
            exc_name = type(exc).__name__
            Actor.log.warning(f"Charge attempt {attempt + 1} did not complete ({exc_name}).")
    raise BillingError(
        f"The charge was not confirmed (HTTP {status if status is not None else 'none'}).", status
    )


def caller_tag(caller_id: str) -> str:
    """A short, stable stand-in for a caller ID in the run log."""
    if not caller_id:
        return "unknown"
    return hashlib.sha256(caller_id.encode("utf-8")).hexdigest()[:8]


async def _get_json(session: ClientSession, url: str, token: str) -> Optional[Dict[str, Any]]:
    try:
        async with session.get(
            url, headers={"Authorization": f"Bearer {token}"}, timeout=ClientTimeout(total=10)
        ) as response:
            if response.status >= 300:
                Actor.log.warning(f"Platform API returned HTTP {response.status}.")
                return None
            body = await response.json()
            return body.get("data") if isinstance(body, dict) else None
    except (asyncio.TimeoutError, OSError, ClientError, ValueError) as exc:
        exc_name = type(exc).__name__
        Actor.log.warning(f"Platform API call failed ({exc_name}).")
        return None


async def run_pool(session: ClientSession, *, api_base_url: Optional[str] = None,
                   run_id: Optional[str] = None, token: Optional[str] = None) -> str:
    """The pool this run serves (its standby.deployment), or "" if unknown."""
    config = Actor.configuration
    api_base_url = api_base_url or config.api_base_url
    run_id = run_id or config.actor_run_id
    token = token or config.token
    if not run_id or not token:
        return ""
    run = await _get_json(session, f"{api_base_url.rstrip('/')}/v2/actor-runs/{run_id}", token)
    standby = (run or {}).get("standby") or {}
    return str(standby.get("deployment") or "") if isinstance(standby, dict) else ""


def _live_price_list(infos: list, now: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    """The price list in force: the last one whose start is not in the future
    (a scheduled list is not chargeable yet), else the last one."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    live = None
    for info in infos:
        if not isinstance(info, dict):
            continue
        started = info.get("startedAt")
        try:
            starts = datetime.datetime.fromisoformat(str(started).replace("Z", "+00:00")) if started else None
        except ValueError:
            starts = None
        if starts is None or starts <= now:
            live = info
    if live is None and infos and isinstance(infos[-1], dict):
        live = infos[-1]
    return live or {}


async def free_tier_prices(session: ClientSession, events=(PROFILE_EVENT,), *,
                           api_base_url: Optional[str] = None, actor_id: Optional[str] = None,
                           token: Optional[str] = None) -> Dict[str, Decimal]:
    """The FREE-tier price of each event, read from the Actor's live pricing.

    Events whose price cannot be read are left out; with none at all the
    free-pool allowance is not enforced (it fails open, like the batch guard).
    """
    config = Actor.configuration
    api_base_url = api_base_url or config.api_base_url
    actor_id = actor_id or config.actor_id
    token = token or config.token
    if not actor_id or not token:
        return {}
    actor = await _get_json(session, f"{api_base_url.rstrip('/')}/v2/acts/{actor_id}", token)
    infos = (actor or {}).get("pricingInfos") or []
    if not infos:
        return {}
    charge_events = ((_live_price_list(infos).get("pricingPerEvent") or {}).get("actorChargeEvents") or {})
    prices: Dict[str, Decimal] = {}
    for event in events:
        info = charge_events.get(event) or {}
        tiered = ((info.get("eventTieredPricingUsd") or {}).get("FREE") or {}).get("tieredEventPriceUsd")
        price = tiered if tiered is not None else info.get("eventPriceUsd")
        try:
            if price is not None and Decimal(str(price)) > 0:
                prices[event] = Decimal(str(price))
        except InvalidOperation:
            continue
    return prices


class FreePoolAllowance:
    """The batch Actor's monthly free allowance, applied per caller in the free pool.

    Reads and writes the same ledger row (caller, Actor) as a batch run's
    FreeTierGuard, so a free user's batch runs and HTTP calls share one
    allowance. The event is metered at its FREE price, as a batch run meters
    it. Fails open: a ledger error never blocks a caller.
    """

    def __init__(self, db: Any, actor_id: str, free_max: Decimal, prices: Dict[str, Decimal]) -> None:
        self.db = db
        self.actor_id = actor_id
        self.free_max = free_max
        self.prices = prices
        self.tasks: set[asyncio.Task] = set()

    def cost(self, events: Dict[str, int]) -> Decimal:
        return sum((self.prices.get(e, Decimal(0)) * n for e, n in events.items()), Decimal(0))

    async def exhausted(self, caller_id: str) -> bool:
        try:
            spent = await self.db.get_usage(caller_id, self.actor_id)
        except UsageDBError as exc:
            exc_name = type(exc).__name__
            Actor.log.warning(f"Free allowance check skipped ({exc_name}).")
            return False
        return spent >= self.free_max

    def record(self, caller_id: str, events: Dict[str, int]) -> None:
        """Add the charge to the ledger in the background."""
        amount = self.cost(events)
        if amount <= 0:
            return

        async def add() -> None:
            try:
                await self.db.increment_usage(caller_id, self.actor_id, amount)
            except UsageDBError as exc:
                exc_name = type(exc).__name__
                Actor.log.warning(f"Free allowance not updated ({exc_name}).")

        task = asyncio.get_running_loop().create_task(add())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def close(self) -> None:
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=5)
        aclose = getattr(self.db, "aclose", None)
        if aclose:
            await aclose()


async def build_allowance(session: ClientSession, pool: str) -> Optional[FreePoolAllowance]:
    """A FreePoolAllowance when this run serves free-plan callers and the
    Actor has opted in (FREE_MAX plus the ledger credentials); otherwise None."""
    if pool != FREE_POOL:
        return None
    try:
        free_max = Decimal(os.getenv("FREE_MAX") or "0")
    except InvalidOperation:
        free_max = Decimal(0)
    url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_KEY")
    actor_id = Actor.configuration.actor_id or ""
    if free_max <= 0 or not url or not key or not actor_id:
        Actor.log.warning("Free-plan pool, but no free allowance is configured: free-plan callers are not capped.")
        return None
    prices = await free_tier_prices(session)
    if not prices:
        Actor.log.warning("Free-plan pool, but the free-tier prices could not be read: free-plan callers are not capped.")
        return None
    Actor.log.info(f"Free-plan pool: each caller gets {free_tier_messages.money(free_max)} a month.")
    return FreePoolAllowance(UsageDB(url, key), actor_id, free_max, prices)


# --------------------------------------------------------------------------- the server
class StandbyServer:
    def __init__(self, session: ClientSession, fetcher: Any,
                 allowance: Optional[FreePoolAllowance] = None) -> None:
        self.session = session
        self.fetcher = fetcher
        self.allowance = allowance
        self.served = 0
        self.header_logs = 0

    @web.middleware
    async def probe(self, request: web.Request, handler: Any) -> web.StreamResponse:
        if request.headers.get(READINESS_PROBE_HEADER):
            return web.Response(text="ok\n")
        return await handler(request)

    async def index(self, _request: web.Request) -> web.Response:
        return web.json_response({
            "actor": "Clutch.co Agency API",
            "endpoints": {
                "GET /profile": (
                    "query string: profileUrl (required: a Clutch profile URL such as "
                    "https://clutch.co/profile/ignite-visibility, or just the slug), "
                    "outputFormats (json, markdown; default both)"
                ),
                "POST /profile": "JSON body with the same fields, one company per request",
            },
            "billing": (
                f"Each returned profile bills one {PROFILE_EVENT}, the same as a one-profile batch run "
                "without reviews. Invalid input, a profile the site does not have and a page that could "
                "not be read are not billed."
            ),
            "batch only": (
                "Directory pages, keyword searches, several profiles at once, client reviews, the raw html "
                "format and the business-email add-on run as a normal Actor run."
            ),
        })

    def _log_header_names(self, request: web.Request) -> None:
        if self.header_logs >= HEADER_NAMES_TO_LOG:
            return
        self.header_logs += 1
        names = sorted({name.lower() for name in request.headers} - _PRIVATE_HEADERS)
        Actor.log.info(f"Request header names: {', '.join(names)}")

    async def _lookup(self, profile_url: str, formats: set) -> tuple[Optional[dict], Any]:
        """The batch run's lookup of one profile, on this request's own clock.
        Returns (row, None) or (None, the failed fetch result)."""
        clock = RunClock(REQUEST_BUDGET_SECONDS)
        res = await fetch_page_twice(self.fetcher, markdown_url(profile_url), expect=PROFILE_MARKER, clock=clock)
        if res is None or not res.ok:
            return None, res
        # Without the html format this makes no further request. The reviews
        # the page carries are not returned and not billed, as in a batch run
        # with includeReviews off.
        row, _reviews = await build_profile_row(self.fetcher, profile_url, res.text, formats, clock=clock)
        if row is None:
            return None, None
        return _clean({**row, "fetched_at": _now()}), None

    async def profile(self, request: web.Request) -> web.Response:
        self.served += 1
        self._log_header_names(request)

        if request.method == "POST":
            try:
                raw = await request.json()
            except (json.JSONDecodeError, ValueError):
                return web.json_response({"error": "The request body is not valid JSON."}, status=400)
            actor_input, error = parse_body(raw)
        else:
            actor_input, error = parse_query(request.query)
        if error:
            return web.json_response({"error": error}, status=400)

        # The batch run's own input checks, with its messages.
        try:
            plan = prepare_input(actor_input)
        except InputError as err:
            return web.json_response({"error": err.args[0], "error_type": err.error_type}, status=400)
        profile_url = plan["profile_urls"][0]
        formats = plan["formats"] & _OFFERED_FORMATS or set(_OFFERED_FORMATS)

        # Without the controller's request ID nobody can be billed, so nothing
        # is fetched. Only a request that bypassed the Actor URL lacks it.
        request_id = request.headers.get(REQUEST_ID_HEADER, "")
        if _at_home() and not request_id:
            return web.json_response({"error": NO_REQUEST_ID_MESSAGE}, status=400)

        caller_id = request.headers.get(CALLER_ID_HEADER, "")
        if self.allowance and caller_id and await self.allowance.exhausted(caller_id):
            return web.json_response(
                {"error": free_tier_messages.exhausted(self.allowance.free_max)}, status=402
            )

        tag = f"Request {request_id or '(local)'} from caller {caller_tag(caller_id)}"
        started = time.monotonic()
        try:
            row, failed = await asyncio.wait_for(
                self._lookup(profile_url, formats), timeout=REQUEST_HARD_CAP_SECONDS)
        except asyncio.TimeoutError:
            Actor.log.warning(f"{tag}: no answer within {int(REQUEST_HARD_CAP_SECONDS)} s, not billed.")
            return web.json_response({"error": FAILED_MESSAGE, "billedEvents": {}}, status=502)
        except Exception as exc:  # noqa: BLE001
            # The text of a client error carries the request and proxy
            # address: log the type only, answer with fixed text.
            exc_name = type(exc).__name__
            Actor.log.warning(f"{tag}: lookup did not complete ({exc_name}), not billed.")
            return web.json_response({"error": FAILED_MESSAGE, "billedEvents": {}}, status=502)

        took = int(time.monotonic() - started)
        if row is None:
            # A fetch the clock cut, or one the site refused. The text is the
            # fixed, customer-safe one a batch run puts in its error row; a
            # profile the site does not have answers 422, anything else 502.
            if failed is None or getattr(failed, "cut", False):
                Actor.log.warning(f"{tag}: not read inside the time budget ({took} s), not billed.")
                return web.json_response({"error": FAILED_MESSAGE, "billedEvents": {}}, status=502)
            status = 422 if getattr(failed, "status", 0) == NOT_FOUND_STATUS else 502
            Actor.log.warning(f"{tag}: no profile returned (HTTP {status}) after {took} s, not billed.")
            return web.json_response(
                {"error": failed.error or "the profile could not be read", "error_type": "FetchError",
                 "billedEvents": {}},
                status=status,
            )

        try:
            json.dumps(row)
        except Exception as exc:  # noqa: BLE001
            exc_name = type(exc).__name__
            Actor.log.warning(f"{tag}: the profile could not be serialized ({exc_name}), not billed.")
            return web.json_response({"error": FAILED_MESSAGE, "billedEvents": {}}, status=502)

        events = {PROFILE_EVENT: 1}

        # Charge first, row second: a failed charge returns no row.
        if _at_home():
            try:
                for event, count in events.items():
                    await charge_caller(self.session, request_id, event, count)
            except BillingError as billing:
                refused = billing.status
                Actor.log.error(
                    f"{tag}: the charge was not confirmed (HTTP {refused if refused is not None else 'none'}). "
                    "No result returned.")
                if refused is not None and 400 <= refused < 500 and refused not in RETRYABLE_4XX:
                    # The platform refused the charge, e.g. no credit left or a
                    # spending limit reached. Retrying will not help.
                    return web.json_response(
                        {"error": "Your Apify account could not be charged for this profile, so no result "
                                  "was returned. Check your account's credit and usage limits."},
                        status=402,
                    )
                return web.json_response(
                    {"error": "Billing is temporarily unavailable, so no result was returned. Try again."},
                    status=503,
                )
            if self.allowance and caller_id:
                self.allowance.record(caller_id, events)

        Actor.log.info(
            f"{tag}: profile read in {took} s, "
            f"billed {', '.join(f'{name} x{count}' for name, count in events.items())}."
        )
        return web.json_response({"result": row, "cached": False, "billedEvents": events})

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self.probe])
        app.router.add_get("/", self.index)
        app.router.add_get("/profile", self.profile)
        app.router.add_post("/profile", self.profile)
        return app


async def serve() -> None:
    """Serve requests until the platform winds the run down."""
    stopping = asyncio.Event()

    async def on_aborting(*_args: Any) -> None:
        stopping.set()

    Actor.on(Event.ABORTING, on_aborting)

    # One page fetcher (and its one-time proxy setup, which has its own time
    # limit) for the whole pool run. It keeps nothing between requests.
    fetcher = await build_fetcher(Actor)

    async with ClientSession() as session:
        pool = await run_pool(session) if _at_home() else ""
        Actor.log.info(f"Serving pool: {pool or 'unknown'}.")
        allowance = await build_allowance(session, pool)
        server = StandbyServer(session, fetcher, allowance)
        runner = web.AppRunner(server.app())
        await runner.setup()
        port = Actor.configuration.web_server_port
        await web.TCPSite(runner, "0.0.0.0", port).start()
        Actor.log.info(f"Server Actor listening on port {port}.")
        try:
            await stopping.wait()
        finally:
            Actor.log.info(f"Shutting down after {server.served} profile request(s).")
            await runner.cleanup()
            if allowance:
                await allowance.close()
