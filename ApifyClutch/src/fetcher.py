"""HTTP transport for Clutch.co, with browser-grade TLS fingerprinting.

Clutch sits behind a Cloudflare managed challenge on every path: a plain Python
client is refused with `403` and `cf-mitigated: challenge` even on `robots.txt`.
What clears it is the TLS/HTTP2 handshake, not the originating address.

Measured 2026-08-20, 150 distinct profile pages fetched back-to-back with
`curl_cffi` impersonating Chrome and no proxy: 0 challenges, 100% valid
responses, 0.12s median latency. IMPORTANT: that run was from a residential IP,
not the platform. The light `.md` profile/search pages stay reliable direct on
the platform too, but the heavy directory pages (1.2 to 2.7 MB HTML/md) get a
Cloudflare **soft challenge** from the platform's shared datacenter egress: a 200
with a partial or empty body and no `cf-mitigated` header (found 2026-09-07).

So the routing is split. Profile and search fetches go **direct** and escalate
to Unblocker only on a real challenge. Directory fetches start at **Unblocker**
(`start_tier="unblocker"`), Apify's first-party anti-bot proxy, billed per
successful request; at that per-request rate a heavy directory page is cheap
enough to keep the listing margin. Residential ($8/GB on multi-MB pages) was
rejected as a margin-killer. No proxy toggle is exposed in the input schema:
under pay-per-event the platform bills the developer, so a visible toggle would
let a caller spend on the developer's account for nothing.

Error-text discipline: HTTP client exceptions embed the full request URL, so a
raw `str(exc)` reaching a log line or a dataset row would publish internal
request detail. Every failure is mapped to a constant phrase AT THIS LAYER,
never at the call site.
"""
from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field

TIMEOUT_SECONDS = 40
MAX_ATTEMPTS = 3
IMPERSONATE = "chrome"
# With a run clock (see `fetch`): no attempt starts with less than this many
# seconds left, so an attempt always has a real chance to answer.
ATTEMPT_MIN_SECONDS = 2.0
# Safety net on top of the client's own timeout, in case the client overruns it.
ATTEMPT_GRACE_SECONDS = 1.0
# Longest the one-time proxy setup may take. It is two platform calls that
# normally answer in well under a second; without a limit a hung call would
# hold the whole run (or server) before its first page.
PROXY_SETUP_SECONDS = 30.0

# Header set kept consistent with the impersonated TLS fingerprint. Adding
# unusual headers on top of an impersonation profile is a known way to make the
# handshake and the HTTP layer disagree, which reads as automation.
DEFAULT_HEADERS = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "accept-language": "en-US,en;q=0.9",
    "upgrade-insecure-requests": "1",
    "sec-fetch-dest": "document",
    "sec-fetch-mode": "navigate",
    "sec-fetch-site": "none",
    "sec-fetch-user": "?1",
}

# Body markers of a real interstitial. The `cf-mitigated` signal is a response
# HEADER and is checked separately: scanning the body for that name false-matches
# served pages that merely mention it.
_CHALLENGE_MARKERS = ("just a moment", "captcha-delivery", "enable javascript and cookies")

ERR_TIMEOUT = f"the request timed out after {TIMEOUT_SECONDS} seconds"
ERR_CONNECT = "could not connect to the site"
ERR_BLOCKED = "the site declined to serve this page (anti-bot challenge)"
ERR_BAD_URL = "the URL could not be requested"
ERR_UNEXPECTED = "an unexpected error occurred while fetching the page"
# The run's time ran out before the page was read. Never pushed as an error
# row: the caller stops the run and the page is read again after a resurrect.
ERR_OUT_OF_TIME = "the time available for this page ran out"


class FetchError(RuntimeError):
    """A fetch failure, already phrased for the user. Never carries raw
    exception text or the request URL."""


def describe_status(status: int) -> str:
    """Customer-safe text for an HTTP status. Never echoes the response body."""
    if status == 404:
        return "that page was not found on the site"
    if status == 429:
        return "the site is rate limiting requests right now"
    if status in (401, 403):
        return ERR_BLOCKED
    if 500 <= status < 600:
        return "the site returned a server error"
    return f"the site returned HTTP {status}"


def describe_error(exc: Exception) -> str:
    """Map a client exception to a constant phrase.

    The exception is consulted only for its TYPE. Its message is deliberately
    discarded because `curl_cffi` and `requests` both build exception strings
    from the request URL, which would leak query strings and redirect chains
    into a public run log while every static grep stayed green.
    """
    name = type(exc).__name__.lower()
    if "timeout" in name:
        return ERR_TIMEOUT
    if "connection" in name or "proxy" in name or "dns" in name:
        return ERR_CONNECT
    if "request" in name or "http" in name:
        return ERR_BAD_URL
    return ERR_UNEXPECTED


def looks_like_challenge(status: int, body: str, headers=None) -> bool:
    """True if the response is a Cloudflare challenge or a block.

    Signals, in order: a blocking status code; the `cf-mitigated` response
    header (set to `challenge` on a managed challenge); or an interstitial
    marker in the page body.
    """
    if status in (403, 429):
        return True
    if headers is not None:
        try:
            if headers.get("cf-mitigated"):
                return True
        except Exception:
            pass
    head = (body or "")[:2000].lower()
    return any(marker in head for marker in _CHALLENGE_MARKERS)


@dataclass
class FetchResult:
    url: str
    status: int
    text: str
    ok: bool
    tier: str          # "direct" | "datacenter" | "residential"
    error: str | None = None
    # True when the fetch was given up because the caller's clock ran out, not
    # because the site refused. The page was not read and may be tried again.
    cut: bool = False


@dataclass
class ClutchFetcher:
    """Fetches Clutch pages, escalating tiers when a page comes back challenged.

    `proxy_urls` maps a tier name to a proxy URL. Phase 0 measured a 0% challenge
    rate with no proxy, but that was from a residential IP; on the platform's
    datacenter egress Clutch soft-challenges the heavy directory pages. So the
    profile/search path stays "direct" (light `.md` pages, reliable) and only
    escalates to "unblocker" on a real challenge, while directory mode starts at
    "unblocker" (via `start_tier`), Apify's first-party anti-bot proxy.
    """
    proxy_urls: dict[str, str | None] = field(default_factory=lambda: {"direct": None})
    impersonate: str = IMPERSONATE
    timeout: int = TIMEOUT_SECONDS
    max_attempts: int = MAX_ATTEMPTS
    tier_order: tuple[str, ...] = ("direct", "unblocker")
    # Optional hook (tier, exception_type_name) for operational logging. Never
    # receives the exception message, which would embed the proxy credentials.
    on_error: object | None = None
    # Optional hook (seconds_the_failed_try_took, next_try, tries) called when a
    # try failed and another one follows, so a slow page that is requested
    # again can be announced. Never receives the URL or any error text.
    on_retry: object | None = None

    def _retrying(self, started: float, next_try: int, tries: int) -> None:
        if self.on_retry is not None:
            try:
                self.on_retry(time.monotonic() - started, next_try, tries)
            except Exception:  # noqa: BLE001
                pass

    def _on_error(self, tier: str, exc_name: str) -> None:
        if self.on_error is not None:
            try:
                self.on_error(tier, exc_name)
            except Exception:  # noqa: BLE001
                pass

    def _tiers(self, start_tier: str | None = None) -> list[tuple[str, str | None]]:
        """Tiers to try, in order. `start_tier` skips the cheaper tiers before it
        (directory mode passes "unblocker" so it never wastes a flaky direct hit).

        If the requested start tier is not provisioned (no Unblocker entitlement),
        degrade to whatever tiers exist rather than returning nothing, so the run
        still executes on the direct tier instead of erroring out.
        """
        order = self.tier_order
        if start_tier is not None and start_tier in order:
            order = order[order.index(start_tier):]
        tiers = [(t, self.proxy_urls[t]) for t in order if t in self.proxy_urls]
        if not tiers:
            tiers = [(t, self.proxy_urls[t]) for t in self.tier_order
                     if t in self.proxy_urls]
        return tiers

    async def fetch(
        self, url: str, expect: str | None = None, start_tier: str | None = None,
        clock=None,
    ) -> FetchResult:
        """Fetch one URL. Returns a FetchResult; never raises for HTTP problems.

        `clock`, when given, is the time this fetch may use (a `RunClock` of
        the shared run-state package: the run's time limit in a batch run, the
        request's budget in server mode). Every attempt's timeout is cut to the
        time left, no attempt or back-off starts once less than
        ATTEMPT_MIN_SECONDS remain, and a fetch given up this way comes back
        with `cut=True` instead of an error text. Without a clock nothing
        changes.

        `expect`, when given, is a substring that a genuine full response must
        contain. Some datacenter IPs get a soft challenge from Clutch: a 200
        with a stripped-down body that carries no `cf-mitigated` header and no
        interstitial marker, so `looks_like_challenge` cannot see it, yet the
        page is missing its real content. Passing the marker that a full page
        always carries (a listing wrapper class, say) lets such a response
        escalate to the next proxy tier instead of being parsed into 0 rows and
        silently reported as success. Verified 2026-09: directory HTML pages
        intermittently came back sparse from the platform's shared egress; the
        markers are absent on those and present on a real page.
        """
        from curl_cffi.requests import AsyncSession

        def out_of_time() -> bool:
            return clock is not None and clock.out_of_time(ATTEMPT_MIN_SECONDS)

        def cut_result(tier: str) -> FetchResult:
            return FetchResult(url, 0, "", False, tier, ERR_OUT_OF_TIME, cut=True)

        last: FetchResult | None = None
        tiers = self._tiers(start_tier)
        tries = self.max_attempts * len(tiers)
        tried = 0
        for tier_index, (tier, proxy) in enumerate(tiers):
            more_tiers = tier_index + 1 < len(tiers)
            proxies = {"http": proxy, "https": proxy} if proxy else None
            # Unblocker does its own browser emulation and terminates the TLS
            # connection itself (a MITM that presents its own certificate), so:
            # (a) forcing a Chrome-impersonated handshake through it breaks the
            # connection, and (b) its cert does not chain to a public CA. So the
            # unblocker tier talks as a plain client (no impersonation) and skips
            # cert verification; only the direct tier impersonates and verifies.
            is_unblocker = tier == "unblocker"
            imp = None if is_unblocker else self.impersonate
            verify = not is_unblocker
            for attempt in range(1, self.max_attempts + 1):
                if out_of_time():
                    return cut_result(tier)
                # Micro-jitter so bursts never land in lockstep.
                await asyncio.sleep(random.uniform(0.02, 0.08))
                timeout = self.timeout if clock is None else clock.capped(self.timeout)
                tried += 1
                started = time.monotonic()
                try:
                    async with AsyncSession() as session:
                        resp = await asyncio.wait_for(session.get(
                            url,
                            headers=DEFAULT_HEADERS,
                            impersonate=imp,
                            proxies=proxies,
                            verify=verify,
                            timeout=timeout,
                            # Clutch 301-redirects some paginated paths to their
                            # canonical form, so redirects are followed. A 3xx
                            # here is canonicalization, never a block.
                            allow_redirects=True,
                            max_redirects=5,
                        ), timeout=timeout + ATTEMPT_GRACE_SECONDS)
                    body = resp.text or ""
                    if not looks_like_challenge(resp.status_code, body, resp.headers):
                        if resp.status_code >= 400:
                            last = FetchResult(url, resp.status_code, "", False, tier,
                                               describe_status(resp.status_code))
                            # A 404 is definitive; escalating tiers cannot fix it.
                            if resp.status_code == 404:
                                return last
                        elif expect is not None and expect not in body:
                            # Soft challenge: a 200 that is missing its real
                            # content. Escalate to the next tier rather than
                            # accept a stripped page.
                            last = FetchResult(url, resp.status_code, "", False, tier, ERR_BLOCKED)
                            if more_tiers:
                                self._retrying(started, tried + 1, tries)
                            break
                        else:
                            return FetchResult(url, resp.status_code, body, True, tier)
                    else:
                        last = FetchResult(url, resp.status_code, "", False, tier, ERR_BLOCKED)
                        if more_tiers:
                            self._retrying(started, tried + 1, tries)
                        break
                except Exception as exc:
                    # Log the exception TYPE only (never the message: it embeds
                    # the proxy URL with credentials). Helps diagnose tier issues.
                    self._on_error(tier, type(exc).__name__)
                    last = FetchResult(url, 0, "", False, tier, describe_error(exc))
                if out_of_time():
                    # No back-off and no further attempt: the time is up.
                    return cut_result(tier)
                if attempt < self.max_attempts or more_tiers:
                    self._retrying(started, tried + 1, tries)
                await asyncio.sleep(0.4 * attempt)
            if out_of_time():
                return cut_result(tier)
        return last or FetchResult(url, 0, "", False, "direct", ERR_UNEXPECTED)


async def build_fetcher(actor, use_proxy_fallback: bool = True,
                        setup_timeout: float = PROXY_SETUP_SECONDS) -> ClutchFetcher:
    """Construct a fetcher with a direct tier plus Apify's Unblocker.

    `setup_timeout` bounds the proxy setup; a batch run passes the smaller of
    PROXY_SETUP_SECONDS and the time it has left. A setup that does not answer
    in time degrades to the direct tier, exactly like one that fails.

    Unblocker (`groups=['UNBLOCKER']`) is Apify's first-party anti-bot proxy,
    billed per successful request. It handles the Cloudflare soft-challenge that
    the platform's shared datacenter egress trips on the heavy directory pages.
    Proxy credentials come from the platform at run time; there is no third-party
    vendor and no API key anywhere in this actor.
    """
    tiers: dict[str, str | None] = {"direct": None}
    if use_proxy_fallback:
        async def unblocker_url() -> str | None:
            cfg = await actor.create_proxy_configuration(groups=["UNBLOCKER"])
            return await cfg.new_url() if cfg else None

        try:
            url = await asyncio.wait_for(unblocker_url(), timeout=max(1.0, float(setup_timeout)))
            if url:
                tiers["unblocker"] = url
        except Exception as exc:  # noqa: BLE001
            # No Unblocker entitlement degrades to direct rather than crashing;
            # directory mode will still run, just without the escalation tier.
            # Only the exception's type name is logged, taken outside the
            # f-string so the static leak check sees no exception in a message.
            exc_name = type(exc).__name__
            actor.log.warning(
                f"Apify Unblocker proxy is unavailable ({exc_name}); directory "
                "pages will use a direct connection and may be rate limited on some categories.")
    actor.log.info(f"Fetcher tiers provisioned: {list(tiers)}")

    def _log_err(tier: str, exc_name: str) -> None:
        actor.log.info(f"fetch error on tier={tier}: {exc_name}")

    return ClutchFetcher(proxy_urls=tiers, on_error=_log_err)
