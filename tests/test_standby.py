"""Offline test: the Server Actor HTTP server (src/standby.py).

Runs the real aiohttp app and the Actor's real profile lookup (the batch run's
fetch_page_twice, build_profile_row and prepare_input) over the scripted site
of _fakes.py, so nothing touches the network. Covers the readiness probe, the
index, what one request may ask for (one profile, no reviews, no html, no
add-on, no directory or search), the batch run's own input messages, the row
and the billing equal to a one-profile batch run without reviews (checked
against the real main() on the same site), unbilled failures with fixed text
(404 -> 422, blocked -> 502, raised -> 502, time budget -> 502), nothing
returned when a charge fails (402 / 503), the charge call itself against a
stand-in for the platform's charge endpoint (idempotency key, retries, a
dropped connection, no retry on a 4xx), the free-pool allowance, the platform
reads, the dispatch in main(), and that a batch run imports nothing of the
server. No raw error text and no raw caller ID may reach a response or a log.
"""
from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from _fakes import BASE, LEAKY, PROFILE, ROW_FEE, FakeActor, Site, check, finish, run_main, without_clock  # noqa: E402

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from apify_free_tier.db import UsageDBError  # noqa: E402

import src.standby as S  # noqa: E402
from src import main as M  # noqa: E402

HERE = Path(__file__).resolve().parent
ACTOR_DIR = HERE.parent / "ApifyClutch"
HEAD = {"x-actor-request-id": "req1", "x-apify-user-id": "user-1"}
BANNED = ("s3cret", "proxy.internal", "upstream-vendor", "traceback", "user-1")
REAL_CHARGE = S.charge_caller


class LogTap(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())

    def text(self) -> str:
        return "\n".join(self.lines)


TAP = LogTap()
LOG = logging.getLogger("standby-test")
LOG.addHandler(TAP)
LOG.setLevel(logging.DEBUG)
LOG.propagate = False


class ServerActor:
    """The part of the SDK the server uses."""

    def __init__(self, at_home: bool = True) -> None:
        self.log = LOG
        self.at_home = at_home
        self.configuration = SimpleNamespace(
            api_base_url="http://127.0.0.1:1", actor_run_id="pool-run", token="tok", actor_id="act1",
            web_server_port=0, meta_origin="STANDBY")
        self.listeners: dict = {}

    def is_at_home(self) -> bool:
        return self.at_home

    def on(self, event, listener):
        self.listeners.setdefault(str(event), []).append(listener)


class Env:
    def __init__(self) -> None:
        self.charges: list[tuple[str, str, int]] = []
        self.charge_error: Exception | None = None

    async def charge(self, _session, request_id, event, count, **_kw):
        if self.charge_error is not None:
            raise self.charge_error
        self.charges.append((request_id, event, count))

    def billed(self) -> dict:
        out: dict = {}
        for _, event, count in self.charges:
            out[event] = out.get(event, 0) + count
        return out


def site() -> Site:
    s = Site()
    s.add_profile("alpha", declared=25, first=10)      # reviews on the page and on two more pages
    s.add_profile("beta", declared=0, first=0)
    return s


def no_leak(label: str, text: str) -> None:
    low = text.lower()
    check(f"{label}: nothing raw or private", not any(b in low for b in BANNED), [b for b in BANNED if b in low])


async def call(method: str, path: str, *, env: Env, the_site: Site, params=None, body=None, raw=None,
               headers=None, allowance=None, at_home=True):
    S.Actor = ServerActor(at_home)
    S.charge_caller = env.charge
    server = S.StandbyServer(session=None, fetcher=the_site, allowance=allowance)
    client = TestClient(TestServer(server.app()))
    await client.start_server()
    try:
        hdrs = dict(HEAD if headers is None else headers)
        if method == "GET":
            resp = await client.get(path, params=params, headers=hdrs)
        elif raw is not None:
            resp = await client.post(path, data=raw, headers={**hdrs, "content-type": "application/json"})
        else:
            resp = await client.post(path, json=body, headers=hdrs)
        text = await resp.text()
        try:
            data = json.loads(text)
        except ValueError:
            data = text
        return resp.status, data
    finally:
        await client.close()


def run(coro):
    return asyncio.run(coro)


def batch(profile_input: dict, the_site: Site) -> tuple[list[dict], dict]:
    """Rows and events (row fee left out) of a real batch run on the same site."""
    actor = FakeActor(profile_input)
    run_main(actor, the_site)
    events = {e: n for e, n in actor.billed.items() if e != ROW_FEE}
    return [without_clock(r) for r in actor.results()], events


# --------------------------------------------------------------------------- probe and index
env = Env()
s0 = site()
status, data = run(call("GET", "/profile", env=env, the_site=s0,
                        headers={"x-apify-container-server-readiness-probe": "1"}))
check("readiness probe answers ok", status == 200 and str(data).strip() == "ok", (status, data))
check("readiness probe fetches and bills nothing", s0.calls == [] and env.charges == [])
status, data = run(call("GET", "/", env=env, the_site=s0))
check("index lists /profile and the billing", status == 200 and "GET /profile" in data["endpoints"]
      and PROFILE in data["billing"], data)

# --------------------------------------------------------------------------- the row and the billing
alpha = f"{BASE}/profile/alpha"
for label, how, formats in (
    ("GET slug, default formats", "GET", None),
    ("POST URL, json only", "POST", ["json"]),
    ("POST URL, markdown only", "POST", ["markdown"]),
    ("GET, json,markdown", "GET", ["json", "markdown"]),
):
    env = Env()
    s1 = site()
    if how == "GET":
        params = {"profileUrl": "alpha"}
        if formats:
            params["outputFormats"] = ",".join(formats)
        status, data = run(call("GET", "/profile", env=env, the_site=s1, params=params))
    else:
        body = {"profileUrl": alpha}
        if formats:
            body["outputFormats"] = formats
        status, data = run(call("POST", "/profile", env=env, the_site=s1, body=body))
    batch_input = {"mode": "profiles", "profileUrls": [alpha], "includeReviews": False}
    if formats:
        batch_input["outputFormats"] = formats
    rows, events = batch(batch_input, site())
    check(f"{label}: 200 with one profile", status == 200 and data.get("result", {}).get("result_type") == "profile",
          (status, data))
    check(f"{label}: the row equals the batch run's dataset row",
          [without_clock(data.get("result", {}))] == rows, (data.get("result"), rows))
    check(f"{label}: billed what the one-profile batch run bills", env.billed() == events == {PROFILE: 1},
          (env.billed(), events))
    check(f"{label}: billedEvents says so", data.get("billedEvents") == {PROFILE: 1})
    check(f"{label}: charged with the request ID", env.charges == [("req1", PROFILE, 1)], env.charges)
    check(f"{label}: one page read, no review page, no html", s1.calls == [f"{alpha}.md"], s1.calls)
    check(f"{label}: the fetch ran on the request's clock (150 s)",
          s1.left_at_call and s1.left_at_call[0] is not None and 140 < s1.left_at_call[0] <= 150, s1.left_at_call)
    check(f"{label}: fetched_at set", bool(data.get("result", {}).get("fetched_at")))
want_md = run(call("POST", "/profile", env=Env(), the_site=site(), body={"profileUrl": alpha,
                                                                        "outputFormats": ["json"]}))[1]
check("json only: no markdown field", "markdown" not in want_md["result"], list(want_md["result"]))
env = Env()
status, data = run(call("POST", "/profile", env=env, the_site=site(), body={"profileUrls": [{"url": alpha}]}))
check("profileUrls with one entry is accepted", status == 200 and env.billed() == {PROFILE: 1}, (status, data))
env = Env()
status, data = run(call("GET", "/profile", env=env, the_site=site(), params={"profileUrl": "beta"}))
check("a profile without reviews: 200, one profile billed", status == 200 and env.billed() == {PROFILE: 1})

# --------------------------------------------------------------------------- what one request may not ask for
REFUSED = [
    ("two profiles", "POST", {"profileUrls": ["alpha", "beta"]}, S.ONE_PER_REQUEST_MESSAGE),
    ("profileUrl and profileUrls", "POST", {"profileUrl": "alpha", "profileUrls": ["beta"]}, S.ONE_PER_REQUEST_MESSAGE),
    ("profileUrl twice (GET)", "GET", [("profileUrl", "alpha"), ("profileUrl", "beta")], S.ONE_PER_REQUEST_MESSAGE),
    ("reviews", "POST", {"profileUrl": "alpha", "includeReviews": True}, S.REVIEWS_MESSAGE),
    ("reviews (GET)", "GET", {"profileUrl": "alpha", "includeReviews": "true"}, S.REVIEWS_MESSAGE),
    ("html format", "POST", {"profileUrl": "alpha", "outputFormats": ["json", "html"]}, S.HTML_MESSAGE),
    ("html format (GET)", "GET", {"profileUrl": "alpha", "outputFormats": "html"}, S.HTML_MESSAGE),
    ("add-on", "POST", {"profileUrl": "alpha", "enrichBusinessEmail": True}, S.ADDON_MESSAGE),
    ("directory mode", "POST", {"mode": "directory", "directoryUrls": [f"{BASE}/web-developers"]},
     S.PROFILES_ONLY_MESSAGE),
    ("search", "GET", {"searchQueries": "seo"}, S.PROFILES_ONLY_MESSAGE),
    ("boolean not a boolean", "GET", {"profileUrl": "alpha", "includeReviews": "maybe"},
     "includeReviews must be true or false."),
    ("boolean not a boolean (POST)", "POST", {"profileUrl": "alpha", "includeReviews": "yes"},
     "includeReviews must be true or false."),
    ("body not an object", "POST", ["alpha"], "The request body must be a JSON object"),
    ("no profile", "GET", {}, "No valid Clutch profile URLs were provided."),
    ("not a profile URL", "POST", {"profileUrl": "https://example.com/x/y"},
     "No valid Clutch profile URLs were provided."),
]
for label, how, payload, text in REFUSED:
    env = Env()
    s2 = site()
    if how == "GET":
        status, data = run(call("GET", "/profile", env=env, the_site=s2, params=payload))
    else:
        status, data = run(call("POST", "/profile", env=env, the_site=s2, body=payload))
    check(f"refused, {label}: 400 with the text", status == 400 and text in str(data.get("error")), (status, data))
    check(f"refused, {label}: nothing fetched or billed", s2.calls == [] and env.charges == [], (s2.calls, env.charges))
env = Env()
status, data = run(call("POST", "/profile", env=env, the_site=site(), raw="{not json"))
check("invalid JSON: 400, unbilled", status == 400 and env.charges == [], (status, data))
try:
    M.prepare_input({"mode": "profiles", "profileUrls": []})
    batch_text = ""
except M.InputError as err:
    batch_text = str(err)
status, data = run(call("GET", "/profile", env=Env(), the_site=site(), params={"profileUrl": " "}))
check("the batch run's own input message, word for word", data.get("error") == batch_text
      and data.get("error_type") == "InvalidInput", data)
env = Env()
s3 = site()
status, data = run(call("GET", "/profile", env=env, the_site=s3, params={"profileUrl": "alpha"}, headers={}))
check("no request ID on the platform: 400, nothing fetched or billed",
      status == 400 and s3.calls == [] and env.charges == [], (status, data))
env = Env()
status, data = run(call("GET", "/profile", env=env, the_site=site(), params={"profileUrl": "alpha"}, headers={},
                        at_home=False))
check("local run without request ID: served, nothing charged", status == 200 and env.charges == [], (status, data))

# --------------------------------------------------------------------------- unbilled failures
TAP.lines.clear()
env = Env()
status, data = run(call("GET", "/profile", env=env, the_site=site(), params={"profileUrl": "no-such-company"}))
check("unknown profile: 422, not billed", status == 422 and env.charges == [] and data.get("billedEvents") == {},
      (status, data))
check("unknown profile: the batch row's fixed text", data.get("error") == "that page was not found on the site", data)

s4 = site()
s4.pages[f"{alpha}.md"] = "<html>Just a page without the marker</html>"
env = Env()
status, data = run(call("GET", "/profile", env=env, the_site=s4, params={"profileUrl": "alpha"}))
check("blocked page: 502, not billed", status == 502 and env.charges == [], (status, data))
check("blocked page: tried twice, as the batch run does", s4.calls == [f"{alpha}.md"] * 2, s4.calls)

s5 = site()
s5.pages[f"{alpha}.md"] = RuntimeError(f"connect failed {LEAKY}")
env = Env()
status, data = run(call("GET", "/profile", env=env, the_site=s5, params={"profileUrl": "alpha"}))
check("a fetch that raises: 502 with fixed text, not billed",
      status == 502 and data.get("error") == S.FAILED_MESSAGE and env.charges == [], (status, data))
no_leak("a fetch that raises, response", json.dumps(data))

s6 = site()
s6.slow[f"{alpha}.md"] = 200.0          # longer than the request's 150 s budget
env = Env()
status, data = run(call("GET", "/profile", env=env, the_site=s6, params={"profileUrl": "alpha"}))
check("not read inside the time budget: 502, not billed",
      status == 502 and data.get("error") == S.FAILED_MESSAGE and env.charges == [], (status, data))

saved_cap = S.REQUEST_HARD_CAP_SECONDS
S.REQUEST_HARD_CAP_SECONDS = 0.3
s7 = site()
s7.hang.add(f"{alpha}.md")
env = Env()
status, data = run(call("GET", "/profile", env=env, the_site=s7, params={"profileUrl": "alpha"}))
S.REQUEST_HARD_CAP_SECONDS = saved_cap
check("a hung fetch: the hard cap answers 502, not billed", status == 502 and env.charges == [], (status, data))
check("the hard cap is above the clock's budget", S.REQUEST_HARD_CAP_SECONDS > S.REQUEST_BUDGET_SECONDS
      and S.REQUEST_HARD_CAP_SECONDS + S.CHARGE_TIMEOUT_SECONDS * S.CHARGE_ATTEMPTS + sum(S.CHARGE_BACKOFF_SECONDS)
      < 300)
no_leak("unbilled failures, log", TAP.text())

# --------------------------------------------------------------------------- a charge that does not go through
for label, error, want in (
    ("refused (HTTP 402)", S.BillingError("refused", 402), 402),
    ("refused (HTTP 403)", S.BillingError("refused", 403), 402),
    ("rate limited after retries", S.BillingError("busy", 429), 503),
    ("no answer", S.BillingError("none", None), 503),
    ("server error", S.BillingError("5xx", 500), 503),
):
    env = Env()
    env.charge_error = error
    status, data = run(call("GET", "/profile", env=env, the_site=site(), params={"profileUrl": "alpha"}))
    check(f"charge {label}: HTTP {want} and no row", status == want and "result" not in data, (status, data))

# --------------------------------------------------------------------------- the charge call itself
class ChargeEndpoint:
    """A stand-in for POST /v2/actor-runs/{runId}/charge."""

    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.seen: list[dict] = []

    async def handle(self, request: web.Request) -> web.StreamResponse:
        self.seen.append({"path": request.path, "key": request.headers.get("Idempotency-Key"),
                          "auth": request.headers.get("Authorization"), "body": await request.json()})
        step = self.script.pop(0) if self.script else 200
        if step == "drop":
            request.transport.close()
            await asyncio.sleep(0.05)
            return web.Response(status=200)
        if step == "slow":
            await asyncio.sleep(1.0)
        return web.Response(status=200 if step == "slow" else step, text="{}")


async def charge_against(script: list) -> tuple[Exception | None, ChargeEndpoint, list]:
    endpoint = ChargeEndpoint(script)
    app = web.Application()
    app.router.add_post("/v2/actor-runs/{run}/charge", endpoint.handle)
    server = TestServer(app)
    await server.start_server()
    S.Actor = ServerActor()
    saved = (S.CHARGE_BACKOFF_SECONDS, S.CHARGE_TIMEOUT_SECONDS)
    S.CHARGE_BACKOFF_SECONDS = (0.0, 0.0, 0.0)
    S.CHARGE_TIMEOUT_SECONDS = 0.5
    error = None
    try:
        from aiohttp import ClientSession
        async with ClientSession() as session:
            await REAL_CHARGE(session, "req9", PROFILE, 1, api_base_url=str(server.make_url("")),
                              run_id="pool-run", token="tok")
    except Exception as exc:  # noqa: BLE001
        error = exc
    finally:
        S.CHARGE_BACKOFF_SECONDS, S.CHARGE_TIMEOUT_SECONDS = saved
        await server.close()
    return error, endpoint, []


error, ep, _ = run(charge_against([200]))
check("charge: confirmed on the first attempt", error is None and len(ep.seen) == 1, (error, ep.seen))
check("charge: the run's charge path and token", ep.seen and ep.seen[0]["path"] == "/v2/actor-runs/pool-run/charge"
      and ep.seen[0]["auth"] == "Bearer tok")
check("charge: body names the event, count and request",
      ep.seen and ep.seen[0]["body"] == {"eventName": PROFILE, "count": 1, "requestId": "req9"}, ep.seen)
check("charge: idempotency key is request:event", ep.seen and ep.seen[0]["key"] == f"req9:{PROFILE}")
error, ep, _ = run(charge_against([500, 503, 200]))
check("charge: a 5xx is retried with the same key", error is None and len(ep.seen) == 3
      and len({s["key"] for s in ep.seen}) == 1, (error, len(ep.seen)))
error, ep, _ = run(charge_against([429, 200]))
check("charge: a 429 is retried", error is None and len(ep.seen) == 2, (error, len(ep.seen)))
error, ep, _ = run(charge_against([402]))
check("charge: a 402 is not retried and is reported", isinstance(error, S.BillingError) and error.status == 402
      and len(ep.seen) == 1, (error, len(ep.seen)))
error, ep, _ = run(charge_against(["drop", 200]))
check("charge: a dropped connection is retried, not raised", error is None and len(ep.seen) == 2,
      (type(error).__name__ if error else None, len(ep.seen)))
error, ep, _ = run(charge_against(["slow", "slow", "slow", "slow"]))
check("charge: four timeouts end in BillingError without status",
      isinstance(error, S.BillingError) and error.status is None and len(ep.seen) == 4, (error, len(ep.seen)))
error, ep, _ = run(charge_against(["drop", "drop", "drop", "drop"]))
check("charge: four dropped connections end in BillingError",
      isinstance(error, S.BillingError) and len(ep.seen) == 4, (type(error).__name__ if error else None, len(ep.seen)))

# --------------------------------------------------------------------------- free pool
class FakeDB:
    def __init__(self, spent="0", fail=False) -> None:
        self.spent = Decimal(spent)
        self.fail = fail
        self.added: list[Decimal] = []

    async def get_usage(self, _user, _actor):
        if self.fail:
            raise UsageDBError("db down " + LEAKY)
        return self.spent

    async def increment_usage(self, _user, _actor, amount):
        self.added.append(amount)
        return self.spent + amount


async def with_allowance(db: FakeDB) -> tuple[int, dict, Env, Site]:
    allowance = S.FreePoolAllowance(db, "act1", Decimal("0.05"), {PROFILE: Decimal("0.0029")})
    env = Env()
    s = site()
    status, data = await call("GET", "/profile", env=env, the_site=s, params={"profileUrl": "alpha"},
                              allowance=allowance)
    await allowance.close()
    return status, data, env, s


status, data, env, s8 = run(with_allowance(FakeDB("0.01")))
check("free pool: under the allowance, served and billed", status == 200 and env.billed() == {PROFILE: 1})
db = FakeDB("0.01")
run(with_allowance(db))
check("free pool: the charge is metered at the FREE price", db.added == [Decimal("0.0029")], db.added)
status, data, env, s9 = run(with_allowance(FakeDB("0.05")))
check("free pool: allowance used up -> 402, nothing fetched or billed",
      status == 402 and s9.calls == [] and env.charges == [], (status, data))
TAP.lines.clear()
status, data, env, _ = run(with_allowance(FakeDB(fail=True)))
check("free pool: a ledger error fails open", status == 200 and env.billed() == {PROFILE: 1}, (status, data))
no_leak("free pool ledger error, log", TAP.text())


async def built(pool, env_vars):
    import os
    saved = {k: os.environ.get(k) for k in ("FREE_MAX", "SUPABASE_URL", "SUPABASE_KEY")}
    os.environ.update(env_vars)
    for key in set(saved) - set(env_vars):
        os.environ.pop(key, None)
    S.Actor = ServerActor()
    saved_prices = S.free_tier_prices

    async def prices(_session, *a, **k):
        return {PROFILE: Decimal("0.0029")}
    S.free_tier_prices = prices
    try:
        return await S.build_allowance(None, pool)
    finally:
        S.free_tier_prices = saved_prices
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

keys = {"FREE_MAX": "0.5", "SUPABASE_URL": "https://db.example", "SUPABASE_KEY": "k"}
check("allowance only in the free pool", run(built("MULTI_TENANT_PAID_USERS", keys)) is None)
check("allowance in the free pool with FREE_MAX and the ledger", isinstance(run(built(S.FREE_POOL, keys)),
                                                                            S.FreePoolAllowance))
check("no allowance without FREE_MAX", run(built(S.FREE_POOL, {"SUPABASE_URL": "u", "SUPABASE_KEY": "k"})) is None)

# --------------------------------------------------------------------------- platform reads
infos = [
    {"startedAt": "2026-01-01T00:00:00Z", "pricingPerEvent": {"actorChargeEvents": {PROFILE: {"eventPriceUsd": 0.003}}}},
    {"startedAt": "2026-08-25T00:00:00Z", "pricingPerEvent": {"actorChargeEvents": {PROFILE: {
        "eventPriceUsd": 0.0025, "eventTieredPricingUsd": {"FREE": {"tieredEventPriceUsd": 0.0029}}}}}},
    {"startedAt": "2099-01-01T00:00:00Z", "pricingPerEvent": {"actorChargeEvents": {PROFILE: {"eventPriceUsd": 9}}}},
]
check("the price list in force skips a scheduled one", S._live_price_list(infos)["startedAt"].startswith("2026-08"))


async def platform_reads():
    app = web.Application()

    async def act(_r):
        return web.json_response({"data": {"pricingInfos": infos}})

    async def run_rec(_r):
        return web.json_response({"data": {"standby": {"deployment": S.FREE_POOL}}})

    async def broken(_r):
        return web.Response(status=500, text=LEAKY)
    app.router.add_get("/v2/acts/act1", act)
    app.router.add_get("/v2/actor-runs/pool-run", run_rec)
    app.router.add_get("/v2/acts/act2", broken)
    server = TestServer(app)
    await server.start_server()
    S.Actor = ServerActor()
    base = str(server.make_url(""))
    from aiohttp import ClientSession
    async with ClientSession() as session:
        prices = await S.free_tier_prices(session, api_base_url=base, actor_id="act1", token="tok")
        pool = await S.run_pool(session, api_base_url=base, run_id="pool-run", token="tok")
        none = await S.free_tier_prices(session, api_base_url=base, actor_id="act2", token="tok")
        dead = await S.run_pool(session, api_base_url="http://127.0.0.1:9", run_id="x", token="tok")
    await server.close()
    return prices, pool, none, dead

TAP.lines.clear()
prices, pool, none, dead = run(platform_reads())
check("FREE-tier price read from the live price list", prices == {PROFILE: Decimal("0.0029")}, prices)
check("the pool read from the run's standby deployment", pool == S.FREE_POOL, pool)
check("a failed price read gives no prices", none == {})
check("an unreachable platform gives no pool, no raise", dead == "")
no_leak("platform reads, log", TAP.text())

# --------------------------------------------------------------------------- the log of a served request
TAP.lines.clear()
run(call("GET", "/profile", env=Env(), the_site=site(), params={"profileUrl": "alpha"}))
check("the log names the caller by a hash, never the raw ID",
      S.caller_tag("user-1") in TAP.text() and "user-1" not in TAP.text(), TAP.text()[-400:])
check("caller tag is a short sha256 prefix", len(S.caller_tag("user-1")) == 8 and S.caller_tag("") == "unknown")

# --------------------------------------------------------------------------- static: server mode writes nothing
source = (ACTOR_DIR / "src" / "standby.py").read_text()
check("server mode never stores rows, records or status messages",
      not any(word in source for word in ("push_data", "set_value", "set_status_message", "Actor.charge(")))
check("charge and platform reads catch aiohttp's ClientError", source.count("ClientError") >= 3)
check("no exception text interpolated into a log or response",
      "{exc}" not in source and "{exc!r}" not in source and "str(exc)" not in source)

# --------------------------------------------------------------------------- dispatch in main()
served: list[str] = []


async def fake_serve():
    served.append("served")

saved_serve = S.serve
S.serve = fake_serve
standby_actor = FakeActor({"mode": "profiles", "profileUrls": ["alpha"]}, origin="STANDBY")
run_main(standby_actor, site())
S.serve = saved_serve
check("STANDBY origin: main() hands over to the server", served == ["served"], served)
check("STANDBY origin: no row, no charge, no status, no record",
      standby_actor.rows == [] and standby_actor.billed == {} and standby_actor.statuses == []
      and standby_actor.kv == {}, (standby_actor.rows, standby_actor.statuses))
batch_actor = FakeActor({"mode": "profiles", "profileUrls": [alpha], "includeReviews": False})
run_main(batch_actor, site())
check("any other origin: the batch run as before", len(batch_actor.results()) == 1 and served == ["served"])

probe = subprocess.run(
    [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import src.main; "
     "print('src.standby' in sys.modules, 'aiohttp.web' in sys.modules)", str(ACTOR_DIR)],
    capture_output=True, text=True, timeout=120)
check("a batch run imports nothing of the server", probe.stdout.split() == ["False", "False"],
      (probe.stdout, probe.stderr[-300:]))

# --------------------------------------------------------------------------- openapi and actor.json
spec = json.loads((ACTOR_DIR / ".actor" / "openapi.json").read_text())
actor_json = json.loads((ACTOR_DIR / ".actor" / "actor.json").read_text())
check("openapi 3.0.3 with the Actor's server URL", spec["openapi"] == "3.0.3"
      and spec["servers"][0]["url"] == "https://johnvc--clutch-agency-api.apify.actor")
check("openapi has GET and POST /profile", set(spec["paths"]["/profile"]) == {"get", "post"})
check("actor.json points to the openapi file", actor_json.get("webServerSchema") == "./openapi.json")
check("server hostname fits one DNS label", len("johnvc--" + actor_json["name"]) <= 63)
check("memory pin unchanged", actor_json["minMemoryMbytes"] == actor_json["maxMemoryMbytes"] == 128)

finish("server")
