"""Offline test: the run never bills past the customer's spending limit, and
never charges for something it does not deliver.

The limit is the run's maximum cost (or what is left of the account's usage
limit). The rules checked here, for every charge site of the batch path:

- ask before buying: no page is fetched and no row is started when the limit
  does not cover one more row and the platform's fee for storing it;
- store first, charge second, on every event, the two add-on events included;
- the SDK's limit flag after a charge means "nothing more fits", not "this
  charge failed": the row that was charged stays delivered;
- a capped run that is resurrected fetches, stores and charges nothing more.

Every case runs under both ways the SDK answers a charge that does not fit:
before apify 4.2 it bills only what fits, from 4.2 on it bills what fits plus
one. The Actor ships on the first and must stay right if it moves to the second.

The business-email add-on is driven through the real `email-enrich` library
with a scripted website and a scripted verifier, so its real charge decisions
(a verified address, the attempt fee on a miss, nothing when no work was done)
are what is checked.
"""
from __future__ import annotations

import functools
from decimal import Decimal

from _fakes import (  # noqa: E402
    BASE, BRONZE, FREE, LISTING, LOOKUP, PROFILE, REVIEW, ROW_FEE, VERIFIED, FakeActor, Site, check, finish,
    run_main,
)
from business_enrich.crawl import FakeFetcher  # noqa: E402
from enrich_core.verifiers.types import VerifyResult  # noqa: E402

from src import enrich_addon as E  # noqa: E402

BUDGET_TEXT = "the maximum cost per run, or your account's remaining usage limit, was reached"
SDK_RULES = ((False, "apify before 4.2"), (True, "apify 4.2 or later"))


def events(actor: FakeActor) -> dict:
    return {e: n for e, n in actor.billed.items() if e != ROW_FEE}


def usd(actor: FakeActor) -> Decimal:
    return actor.billed_usd()


def stored_then_charged(actor: FakeActor) -> bool:
    """Every charge of this container follows a stored row; nothing is charged
    before the first row or after a row that was not stored."""
    seen_push = False
    for call in actor.calls:
        if call[0] == "push":
            seen_push = call[1] > 0
        elif not seen_push:
            return False
    return True


def directory_site(n: int = 10) -> tuple[Site, str]:
    site = Site()
    return site, site.add_directory("web-developers", "web", [n])


def profile_site() -> Site:
    site = Site()
    site.add_profile("alpha", declared=25, first=10)        # review pages 2 and 3
    site.add_profile("beta", declared=3, first=3)
    return site


for plus_one, sdk in SDK_RULES:
    # ----------------------------------------------------------------------- directory rows
    # One listing row costs its event plus the row fee: $0.00031 at BRONZE.
    site, url = directory_site()
    run_input = {"mode": "directory", "directoryUrls": [url]}

    # A limit that pays for exactly ten rows.
    actor = FakeActor(run_input, max_total="0.0031", plus_one=plus_one)
    run_main(actor, site)
    check(f"{sdk}: exact fill: ten rows delivered, ten charged",
          len(actor.results()) == 10 and events(actor) == {LISTING: 10}, (len(actor.results()), events(actor)))
    check(f"{sdk}: exact fill: billed the limit to the cent, not more", usd(actor) == Decimal("0.0031"), usd(actor))
    check(f"{sdk}: exact fill: store, then charge, row by row", stored_then_charged(actor)
          and [c[0] for c in actor.calls] == ["push", "charge"] * 10, actor.calls)
    check(f"{sdk}: exact fill: the last row, charged in full with the limit flag set, was kept",
          actor.results()[-1]["profile_url"].endswith("web-co-9"), actor.results()[-1].get("profile_url"))

    # A limit that ends between two rows.
    site, url = directory_site()
    actor = FakeActor(run_input, max_total="0.001", plus_one=plus_one)
    run_main(actor, site)
    check(f"{sdk}: between rows: three rows delivered, three charged",
          len(actor.results()) == 3 and events(actor) == {LISTING: 3}, (len(actor.results()), events(actor)))
    check(f"{sdk}: between rows: $0.00093 billed, under the $0.001 limit", usd(actor) == Decimal("0.00093"),
          usd(actor))
    check(f"{sdk}: between rows: no row stored that was not charged",
          len(actor.rows) == 3 and actor.billed.get(ROW_FEE) == 3, (len(actor.rows), dict(actor.billed)))
    check(f"{sdk}: between rows: the status says why the run stopped",
          len(actor.terminal()) == 1 and BUDGET_TEXT in actor.terminal()[0]
          and "Everything charged was delivered" in actor.terminal()[0], actor.terminal())
    check(f"{sdk}: between rows: the old warning line is still logged",
          "Charge limit reached after 3 listing(s). Stopping early." in actor.log.texts())

    # The capped run resurrected: the limit is the same, so nothing more fits.
    again = actor.restart(plus_one=plus_one)
    site2, _ = directory_site()
    run_main(again, site2)
    check(f"{sdk}: capped run resurrected: nothing fetched", site2.calls == [], site2.calls)
    check(f"{sdk}: capped run resurrected: nothing stored, nothing charged",
          again.pushed == [] and again.charges == [] and usd(again) == Decimal("0.00093"), usd(again))
    check(f"{sdk}: capped run resurrected: says so again", BUDGET_TEXT in again.terminal()[-1], again.terminal())
    # With the SDK's own counter behind after the restart the answer is the same.
    again = actor.restart(plus_one=plus_one, sdk_remembers=False)
    site2, _ = directory_site()
    run_main(again, site2)
    check(f"{sdk}: capped run resurrected, SDK counter behind: nothing fetched or charged",
          site2.calls == [] and again.charges == [], (site2.calls, again.charges))

    # A resurrect with a raised limit carries on after the last delivered row.
    more = actor.restart(plus_one=plus_one, max_total="0.002")
    site2, _ = directory_site()
    run_main(more, site2)
    check(f"{sdk}: resurrected with a higher limit: six rows in all, each company once",
          len(more.results()) == 6 and len({r['profile_url'] for r in more.results()}) == 6
          and events(more) == {LISTING: 6} and usd(more) == Decimal("0.00186"), (len(more.results()), usd(more)))

    # A limit below one row: nothing is fetched, stored or charged.
    site, url = directory_site()
    actor = FakeActor(run_input, max_total="0.0003", plus_one=plus_one)
    run_main(actor, site)
    check(f"{sdk}: limit under one row: no page fetched", site.calls == [], site.calls)
    check(f"{sdk}: limit under one row: nothing stored or charged",
          actor.rows == [] and actor.charges == [] and usd(actor) == 0, (len(actor.rows), actor.charges))
    check(f"{sdk}: limit under one row: the status says why", BUDGET_TEXT in actor.terminal()[-1], actor.terminal())

    # FREE-plan prices: a row is $0.00041.
    site, url = directory_site()
    actor = FakeActor(run_input, max_total="0.001", prices=FREE, plus_one=plus_one)
    run_main(actor, site)
    check(f"{sdk}: FREE prices, $0.001: two rows, $0.00082",
          len(actor.results()) == 2 and usd(actor) == Decimal("0.00082"), (len(actor.results()), usd(actor)))

    # No limit at all: the guard changes nothing.
    site, url = directory_site()
    actor = FakeActor(run_input, plus_one=plus_one)
    run_main(actor, site)
    check(f"{sdk}: no limit: all ten rows, ends Done",
          len(actor.results()) == 10 and actor.terminal() == ["Done. 10 row(s) collected."], actor.terminal())

    # ----------------------------------------------------------------------- profiles and reviews
    # A profile row is $0.00251 and a review row $0.00031 at BRONZE.
    run_input = {"mode": "profiles", "profileUrls": ["alpha", "beta"]}

    # Room for the profile and nine reviews; the tenth does not fit.
    site = profile_site()
    actor = FakeActor(run_input, max_total="0.0055", plus_one=plus_one)
    run_main(actor, site)
    check(f"{sdk}: profile, $0.0055: the profile and nine reviews",
          events(actor) == {PROFILE: 1, REVIEW: 9} and len(actor.results()) == 10, events(actor))
    check(f"{sdk}: profile, $0.0055: $0.0053 billed", usd(actor) == Decimal("0.0053"), usd(actor))
    check(f"{sdk}: profile, $0.0055: no review page was fetched for reviews that cannot be paid for",
          not any("?page=" in u for u in site.calls), site.calls)
    check(f"{sdk}: profile, $0.0055: store, then charge", stored_then_charged(actor), actor.calls)

    # Room for the profile and all ten reviews of its page, and nothing more:
    # the next review page is not fetched.
    site = profile_site()
    actor = FakeActor(run_input, max_total="0.00561", plus_one=plus_one)
    run_main(actor, site)
    check(f"{sdk}: profile, exact fill of the first page: eleven rows, $0.00561",
          len(actor.results()) == 11 and usd(actor) == Decimal("0.00561"), (len(actor.results()), usd(actor)))
    check(f"{sdk}: profile, exact fill: review page 2 was not fetched",
          not any("?page=" in u for u in site.calls), site.calls)

    # The run stops, as it always did, when another profile no longer fits,
    # even though single reviews still would.
    site = profile_site()
    actor = FakeActor(run_input, max_total="0.004", plus_one=plus_one)
    run_main(actor, site)
    check(f"{sdk}: profile, $0.004: stops after the profile row, as before",
          events(actor) == {PROFILE: 1} and usd(actor) == Decimal("0.00251"), events(actor))

    # A capped run that stopped inside the reviews, resurrected with more
    # money: the profile row is not stored or charged again.
    site = profile_site()
    first = FakeActor(run_input, max_total="0.0055", plus_one=plus_one)
    run_main(first, site)
    second = first.restart(plus_one=plus_one, max_total="1")
    run_main(second, profile_site())
    check(f"{sdk}: profile, resurrected with a higher limit: every row once",
          events(second) == {PROFILE: 2, REVIEW: 28} and len(second.results()) == 30, events(second))

    # A limit under one profile: the profile page is not fetched.
    site = profile_site()
    actor = FakeActor(run_input, max_total="0.0025", plus_one=plus_one)
    run_main(actor, site)
    check(f"{sdk}: limit under one profile: nothing fetched, stored or charged",
          site.calls == [] and actor.rows == [] and actor.charges == [], (site.calls, actor.charges))

    # Search mode: no search is run when not even one profile can be paid for.
    site = profile_site()
    site.add_search("shopify", ["alpha", "beta"])
    actor = FakeActor({"mode": "search", "searchQueries": ["shopify"]}, max_total="0.002", plus_one=plus_one)
    run_main(actor, site)
    check(f"{sdk}: search, limit under one profile: no search run", site.calls == [] and actor.rows == [],
          site.calls)


# --------------------------------------------------------------------------- the business-email add-on
class Verifier:
    """Says every address on a company's own domain is valid."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def verify(self, email: str) -> VerifyResult:
        self.asked.append(email)
        return VerifyResult(email=email, status="valid", confidence=0.97)


def addon_site(n: int = 3) -> tuple[Site, str, FakeFetcher]:
    """Company 0 publishes an address on its own domain; the others publish none."""
    site, url = directory_site(n)
    # The library ignores addresses on placeholder domains, so the companies
    # of this directory get websites on a domain of their own.
    site.pages[f"{url}.md"] = site.pages[f"{url}.md"].replace(".example.com", ".agency-site.test")
    web = FakeFetcher(pages={"https://web-co-0.agency-site.test/": "<html><body>Write to "
                                                                   "info@web-co-0.agency-site.test</body></html>",
                             "https://web-co-1.agency-site.test/": "<html><body>No address here.</body></html>",
                             "https://web-co-2.agency-site.test/": "<html><body>Nor here.</body></html>"})
    return site, url, web


def with_addon(web: FakeFetcher, verifier: Verifier):
    return functools.partial(E.maybe_enrich_business_rows, fetcher=web, verifier=verifier)


ADDON_INPUT = {"mode": "directory", "enrichBusinessEmail": True}

for plus_one, sdk in SDK_RULES:
    # No limit: what each row is charged, and in what order.
    site, url, web = addon_site()
    actor = FakeActor({**ADDON_INPUT, "directoryUrls": [url]}, plus_one=plus_one)
    run_main(actor, site, enrich=with_addon(web, Verifier()))
    rows = actor.results()
    check(f"{sdk}: add-on: three rows, one verified address, two attempt fees",
          len(rows) == 3 and events(actor) == {LISTING: 3, VERIFIED: 1, LOOKUP: 2}, events(actor))
    check(f"{sdk}: add-on: the row is stored first, then its own event, then the add-on event",
          actor.calls == [("push", 1), ("charge", LISTING, 1), ("charge", VERIFIED, 1),
                          ("push", 1), ("charge", LISTING, 1), ("charge", LOOKUP, 1),
                          ("push", 1), ("charge", LISTING, 1), ("charge", LOOKUP, 1)], actor.calls)
    check(f"{sdk}: add-on: the verified address is in its row",
          rows[0].get("business_email") == "info@web-co-0.agency-site.test"
          and rows[0].get("business_email_status") == "valid", rows[0].get("business_email_status"))
    check(f"{sdk}: add-on: a miss delivers the row without an address",
          rows[1].get("business_email") is None and rows[1].get("business_email_status") == "not_found",
          rows[1].get("business_email_status"))
    check(f"{sdk}: add-on: $0.02343 billed (3 rows, 1 verified, 2 attempts)", usd(actor) == Decimal("0.02343"),
          usd(actor))
    check(f"{sdk}: add-on: ends Done", actor.terminal() == ["Done. 3 row(s) collected."], actor.terminal())

    # The limit covers the row but not the verified address on top of it: the
    # address is withheld and not charged; the row is delivered and charged.
    site, url, web = addon_site()
    actor = FakeActor({**ADDON_INPUT, "directoryUrls": [url]}, max_total="0.0128", plus_one=plus_one)
    run_main(actor, site, enrich=with_addon(web, Verifier()))
    rows = actor.results()
    check(f"{sdk}: add-on, $0.0128: the address that cannot be paid for is withheld, its row delivered",
          rows[0].get("business_email") is None and rows[0].get("business_email_status") == "skipped_budget",
          rows[0].get("business_email_status"))
    check(f"{sdk}: add-on, $0.0128: no verified event charged, the attempts that fit were",
          events(actor) == {LISTING: 3, LOOKUP: 2}, events(actor))
    check(f"{sdk}: add-on, $0.0128: $0.01093 billed, under the limit",
          usd(actor) == Decimal("0.01093") and usd(actor) <= Decimal("0.0128"), usd(actor))
    check(f"{sdk}: add-on, $0.0128: store, then charge", stored_then_charged(actor), actor.calls)

    # One cent more than a row with its verified address: both delivered and
    # charged, and the rows after it go on without a lookup.
    site, url, web = addon_site()
    verifier = Verifier()
    actor = FakeActor({**ADDON_INPUT, "directoryUrls": [url]}, max_total="0.01343", plus_one=plus_one)
    run_main(actor, site, enrich=with_addon(web, verifier))
    rows = actor.results()
    check(f"{sdk}: add-on, $0.01343: row, address and one more row; nothing past the limit",
          events(actor) == {LISTING: 3, VERIFIED: 1} and usd(actor) == Decimal("0.01343"), (events(actor), usd(actor)))
    check(f"{sdk}: add-on, $0.01343: rows after the money ran short are delivered without a lookup",
          [r.get("business_email_status") for r in rows] == ["valid", "skipped_budget", "skipped_budget"],
          [r.get("business_email_status") for r in rows])
    check(f"{sdk}: add-on, $0.01343: no website was read for a lookup that could not be paid for",
          verifier.asked == ["info@web-co-0.agency-site.test"], verifier.asked)

    # The limit does not cover the row itself: no lookup is started for it.
    site, url, web = addon_site()
    verifier = Verifier()
    actor = FakeActor({**ADDON_INPUT, "directoryUrls": [url]}, max_total="0.0003", plus_one=plus_one)
    run_main(actor, site, enrich=with_addon(web, verifier))
    check(f"{sdk}: add-on, limit under one row: nothing fetched, looked up, stored or charged",
          site.calls == [] and verifier.asked == [] and actor.rows == [] and actor.charges == [],
          (site.calls, actor.charges))

    # A hard kill between the row and its add-on charge: the row is in the
    # dataset, so the restart does not store it, look it up or charge it again.
    # (Known and accepted: that one add-on charge is not made.)
    site, url, web = addon_site()
    first = FakeActor({**ADDON_INPUT, "directoryUrls": [url]}, kill_at=("charge", 2), plus_one=plus_one)
    run_main(first, site, enrich=with_addon(web, Verifier()))
    check(f"{sdk}: add-on, killed before the add-on charge: the row was stored, its own event charged",
          len(first.results()) == 1 and events(first) == {LISTING: 1}, events(first))
    second = first.restart(plus_one=plus_one)
    site2, _, web2 = addon_site()
    verifier = Verifier()
    run_main(second, site2, enrich=with_addon(web2, verifier))
    check(f"{sdk}: add-on, restart: each company once, the first not looked up again",
          len(second.results()) == 3 and verifier.asked == []
          and events(second) == {LISTING: 3, LOOKUP: 2}, (events(second), verifier.asked))

    # The row cannot be stored: its add-on is not charged either.
    site, url, web = addon_site()
    actor = FakeActor({**ADDON_INPUT, "directoryUrls": [url]}, plus_one=plus_one)
    actor.push_fails = True
    run_main(actor, site, enrich=with_addon(web, Verifier()))
    check(f"{sdk}: add-on, row not stored: nothing charged at all", actor.charges == [] and usd(actor) == 0,
          actor.charges)

    # The add-on charge itself fails: the run stops with its place saved.
    site, url, web = addon_site()
    actor = FakeActor({**ADDON_INPUT, "directoryUrls": [url]}, plus_one=plus_one)
    actor.charge_fails = {VERIFIED}
    run_main(actor, site, enrich=with_addon(web, Verifier()))
    check(f"{sdk}: add-on, charge call fails: the run stops after that row",
          len(actor.results()) == 1 and events(actor) == {LISTING: 1}, events(actor))
    check(f"{sdk}: add-on, charge call fails: only the error's type is logged",
          any("Could not charge the business-email-verified event (RuntimeError); stopping." in t
              for t in actor.log.texts()) and "s3cret" not in actor.everything()
          and "upstream-vendor" not in actor.everything())


# --------------------------------------------------------------------------- the up-front estimate
# Before it fetches, the run plans no more directory pages (at 90 rows a page)
# or profiles (with every review asked for) than its whole limit pays for. The
# estimate uses what a row really costs this customer: the event at the price
# of their plan plus the row fee, not a fixed figure.
def planned(actor: FakeActor) -> list[str]:
    return [t for t in actor.log.texts() if "Run budget covers" in t or "skipped (run budget)" in t]


def three_page_site() -> tuple[Site, str]:
    site = Site()
    return site, site.add_directory("web-developers", "web", [5, 5, 5])


site, url = three_page_site()
actor = FakeActor({"mode": "directory", "directoryUrls": [url], "maxPagesPerDirectory": 3}, max_total="0.06")
run_main(actor, site)
check("estimate, BRONZE, $0.06, 3 pages asked: two pages planned (a row is $0.00031)",
      planned(actor) == ["Run budget covers about 2 directory page(s); 3 were requested. "
                         "Raise the budget or split the run."] and len(actor.results()) == 10, planned(actor))
site, url = three_page_site()
actor = FakeActor({"mode": "directory", "directoryUrls": [url], "maxPagesPerDirectory": 3}, max_total="0.073",
                  prices=FREE)
run_main(actor, site)
check("estimate, FREE, $0.073, 3 pages asked: one page planned (a row is $0.00041)",
      planned(actor) == ["Run budget covers about 1 directory page(s); 3 were requested. "
                         "Raise the budget or split the run."] and len(actor.results()) == 5, planned(actor))


def five_profiles() -> tuple[Site, list[str]]:
    site = Site()
    slugs = [f"agency-{i}" for i in range(5)]
    for slug in slugs:
        site.add_profile(slug, declared=3, first=3)
    return site, slugs


site, slugs = five_profiles()
actor = FakeActor({"mode": "profiles", "profileUrls": slugs}, max_total="0.07")
run_main(actor, site)
check("estimate, BRONZE, $0.07, 5 profiles with up to 100 reviews each: two planned ($0.03351 each)",
      planned(actor) == ["Processing 2 of 5 profile(s); 3 skipped (run budget). Raise the budget or split the run."]
      and events(actor) == {PROFILE: 2, REVIEW: 6} and usd(actor) == Decimal("0.00688"), (planned(actor), usd(actor)))
site, slugs = five_profiles()
actor = FakeActor({"mode": "profiles", "profileUrls": slugs}, max_total="0.086", prices=FREE)
run_main(actor, site)
check("estimate, FREE, $0.086: one planned ($0.04391 each)",
      planned(actor) == ["Processing 1 of 5 profile(s); 4 skipped (run budget). Raise the budget or split the run."]
      and events(actor) == {PROFILE: 1, REVIEW: 3}, (planned(actor), events(actor)))
# A restarted run plans the same profiles as its first start, whatever it has spent.
site, slugs = five_profiles()
first = FakeActor({"mode": "profiles", "profileUrls": slugs}, max_total="0.07", kill_at=("push", 6))
run_main(first, site)
second = first.restart()
run_main(second, five_profiles()[0])
check("estimate, restart: the same two profiles planned, each row once",
      events(second) == {PROFILE: 2, REVIEW: 6} and len(second.results()) == 8, events(second))
# When the run reports no price for its events, the old fixed figures are used.
site, url = three_page_site()
actor = FakeActor({"mode": "directory", "directoryUrls": [url], "maxPagesPerDirectory": 3}, max_total="0.06",
                  prices={ROW_FEE: "0.00001"})
run_main(actor, site)
check("estimate, no event price reported: falls back to $0.0004 a row (one page planned)",
      planned(actor) == ["Run budget covers about 1 directory page(s); 3 were requested. "
                         "Raise the budget or split the run."], planned(actor))

# --------------------------------------------------------------------------- the stand-in itself
class _Budget:
    """A spending-limit guard with fixed prices and a fixed amount left."""

    def __init__(self, left):
        self.left = None if left is None else Decimal(left)

    def left_usd(self):
        return self.left

    def price(self, event):
        return Decimal(BRONZE.get(event, "0"))


import asyncio  # noqa: E402

holder = E.AddonCharges(FakeActor(), _Budget("0.01281"), LISTING)
answer = asyncio.run(holder.charge(VERIFIED, count=1))
check("stand-in: a charge that fits on top of the row is accepted and kept, not made",
      answer.charged_count == 1 and answer.event_charge_limit_reached is False and holder.events == {VERIFIED: 1})
answer = asyncio.run(holder.charge(LOOKUP, count=1))
check("stand-in: a second charge that no longer fits is refused and not kept",
      answer.charged_count == 0 and answer.event_charge_limit_reached is True and holder.events == {VERIFIED: 1})
holder = E.AddonCharges(FakeActor(), _Budget("0.0128"), LISTING)
answer = asyncio.run(holder.charge(VERIFIED, count=1))
check("stand-in: one hundred-thousandth short of row plus address: refused",
      answer.charged_count == 0 and holder.events == {}, holder.events)
check("stand-in: money left for the add-on is what remains after the row's own cost",
      holder.left_usd() == Decimal("0.01249") and holder.get_max_total_charge_usd() == Decimal("0.01249")
      and holder.calculate_total_charged_amount() == 0, holder.left_usd())
holder = E.AddonCharges(FakeActor(), _Budget(None), PROFILE)
answer = asyncio.run(holder.charge(VERIFIED, count=1))
check("stand-in: no limit: accepted", answer.charged_count == 1 and holder.left_usd() is None)
holder = E.AddonCharges(FakeActor())
answer = asyncio.run(holder.charge(LOOKUP, count=1))
check("stand-in: no budget given: accepted", answer.charged_count == 1 and holder.events == {LOOKUP: 1})

# Off the platform the library's dry-run charger is used and nothing is kept to charge.
site, url, web = addon_site()
actor = FakeActor({**ADDON_INPUT, "directoryUrls": [url]}, at_home=False, ppe=False)
run_main(actor, site, enrich=with_addon(web, Verifier()))
check("local run: rows enriched, nothing charged",
      len(actor.results()) == 3 and actor.charges == []
      and actor.results()[0].get("business_email") == "info@web-co-0.agency-site.test", actor.charges)

# --------------------------------------------------------------------------- the status of a capped profile run
# Found on beta 0.9.1 (6 profiles, limit $0.008, BRONZE): the budget estimate kept
# 3, all 3 were stored and charged, the flag after the third ended the run, and
# the status said "2 of 3 profile(s)": the last profile was not counted and the
# total was the estimate's, not the 6 asked for.
for plus_one, sdk in SDK_RULES:
    site = Site()
    slugs = [f"co-{i}" for i in range(6)]
    for slug in slugs:
        site.add_profile(slug)
    run_input = {"mode": "profiles", "profileUrls": slugs, "includeReviews": False}
    actor = FakeActor(run_input, max_total="0.008", plus_one=plus_one)
    run_main(actor, site)
    check(f"{sdk}: capped profiles: 3 stored and charged",
          len(actor.results()) == 3 and events(actor) == {PROFILE: 3}, (len(actor.results()), events(actor)))
    check(f"{sdk}: capped profiles: the status counts all 3 out of the 6 asked for",
          actor.terminal() == ["Stopped after 3 of 6 profile(s) and 3 row(s): " + BUDGET_TEXT
                               + ". Everything charged was delivered. Raise the limit to get more."],
          actor.terminal())
    again = actor.restart(max_total="0.02")
    run_main(again, site)
    check(f"{sdk}: capped profiles resurrected with a higher limit: the other 3, none twice",
          sorted(r["slug"] for r in again.results()) == sorted(slugs) and events(again) == {PROFILE: 6},
          ([r["slug"] for r in again.results()], events(again)))

    # A profile whose reviews are still to come is not counted as finished:
    # a resurrect delivers its reviews and not its profile row again.
    site = Site()
    site.add_profile("alpha", declared=12, first=10)
    site.add_profile("beta")
    actor = FakeActor({"mode": "profiles", "profileUrls": ["alpha", "beta"]}, max_total="0.0027",
                      plus_one=plus_one)
    run_main(actor, site)
    check(f"{sdk}: reviews to come: only the profile row, and it is not counted as finished",
          len(actor.results()) == 1
          and actor.terminal() == ["Stopped after 0 of 2 profile(s) and 1 row(s): " + BUDGET_TEXT
                                   + ". Everything charged was delivered. Raise the limit to get more."],
          (len(actor.results()), actor.terminal()))
    again = actor.restart(max_total="1")
    run_main(again, site)
    kinds = [r["result_type"] for r in again.results()]
    check(f"{sdk}: reviews to come, resurrected: 12 reviews and beta, one alpha profile row",
          kinds.count("profile") == 2 and kinds.count("review") == 12
          and sum(r.get("slug") == "alpha" for r in again.results() if r["result_type"] == "profile") == 1,
          kinds)

finish("spending-limit")
