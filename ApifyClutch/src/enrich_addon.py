"""Optional Module B business-email enrichment bolt-in for ApifyClutch.

Never raises into the host run. Opt-in via ``enrichBusinessEmail`` (default False).
Uses BounceVerify for verification and ``maxBusinessEmailsPerRun`` to cap charged
attempts (miss fees included).

Charging order: the library decides during the lookup what the row costs (a
verified address, or the attempt fee when work was done and none was found).
Those charges are not made there. ``AddonCharges`` answers the library the way
the SDK would and keeps what it accepted; the caller makes the charges once the
row is stored, so nothing is charged for a row that is not delivered.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

# The platform's own fee per stored row.
ROW_FEE_EVENT = "apify-default-dataset-item"

_BUSINESS_EVENTS = (
    "business-email-lookup",
    "business-email-verified",
    "business-email-candidate",
)

# One lookup reads up to five pages of the company's website (8 s each) and
# then waits for one verification, which gives up on its own after 300 s. This
# is the longest a lookup may take even when the run has no time limit.
ENRICH_MAX_SECONDS = 420.0


class EnrichCut(Exception):
    """The run's time ran out while a lookup was in flight. Nothing was
    charged for it; the row is not stored and is handled again after a
    resurrect."""


def enrich_requested(actor_input: dict[str, Any]) -> bool:
    """Whether the run asked for the add-on (default off)."""
    return bool(actor_input.get("enrichBusinessEmail", False))


class AddonCharges:
    """The add-on charges of one row, held back until the row is stored.

    Stands in for the Actor while the library works. Each charge the library
    asks for is answered at once, as the SDK would answer it: accepted, or
    refused when the spending limit does not cover it on top of the row itself
    (the row's own event and the platform's row fee, which are charged first).
    A refused charge bills nothing and the library withholds what it would
    have sold, exactly as when the SDK refuses a charge. Accepted charges are
    kept in ``events`` (``{event: count}``); the caller charges them after the
    row is in the dataset and drops them when it is not.

    ``budget`` is the run's spending-limit guard (``RunState.budget``) and
    ``row_event`` the event of the row being enriched. Without a budget every
    charge is accepted.
    """

    def __init__(self, actor: Any, budget: Any = None, row_event: str | None = None) -> None:
        self.log = getattr(actor, "log", None)
        self._budget = budget
        self._row_event = row_event
        self.events: dict[str, int] = {}

    def left_usd(self) -> Decimal | None:
        """Money left for the add-on: what the run may still spend, less the
        row's own cost and the charges already accepted. None means no limit."""
        if self._budget is None:
            return None
        left = self._budget.left_usd()
        if left is None:
            return None
        left -= self._budget.price(self._row_event) + self._budget.price(ROW_FEE_EVENT)
        for name, count in self.events.items():
            left -= self._budget.price(name) * count
        return left

    # -- the part of the SDK the library's charging adapter uses
    def get_charging_manager(self) -> "AddonCharges":
        return self

    def get_max_total_charge_usd(self) -> Decimal | None:
        return self.left_usd()

    def calculate_total_charged_amount(self) -> Decimal:
        return Decimal(0)

    async def charge(self, event_name: str, *, count: int = 1) -> Any:
        left = self.left_usd()
        if left is not None and self._budget.price(event_name) * count > left:
            return SimpleNamespace(charged_count=0, event_charge_limit_reached=True)
        self.events[event_name] = self.events.get(event_name, 0) + count
        return SimpleNamespace(charged_count=count, event_charge_limit_reached=False)


async def maybe_enrich_business_rows(
    rows: list[dict[str, Any]],
    *,
    actor_input: dict[str, Any],
    actor: Any,
    time_left: float | None = None,
    charges: AddonCharges | None = None,
    fetcher: Any = None,
    verifier: Any = None,
) -> list[dict[str, Any]]:
    """
    Enrich Clutch listing/profile rows with Module B fields when opted in.

    Returns ``rows`` unchanged when disabled, when the library is missing, or
    when enrichment fails (failures are logged; host delivery continues).

    ``time_left`` is the time the run still has for this lookup (None means no
    limit). A lookup still in flight when it runs out is abandoned and
    ``EnrichCut`` is raised. ``fetcher`` and ``verifier`` replace the
    production website fetcher and verifier in offline tests.

    On the platform nothing is charged in here. What the lookup costs is left
    in ``charges.events`` for the caller to charge once the row is stored; when
    the lookup is cut, times out or fails, ``charges.events`` is left empty.
    """
    if not rows:
        return rows
    if not enrich_requested(actor_input):
        return rows

    try:
        from business_enrich.adapters import clutch as adapter
        from business_enrich.bolt_in import enrich_business_rows
        from business_enrich.crawl import HttpFetcher
        from enrich_core.actor_runner import ApifyActorRunner
        from enrich_core.apify_adapter import ApifyChargingAdapter
        from enrich_core.charging import (
            DryRunCharger,
            prices_from_book,
            pricing_info_from_prices,
            resolve_run_pricing,
        )
        from enrich_core.price_book import load_price_book
        from enrich_core.verifiers import BounceVerifyVerifier
    except ImportError as exc:
        exc_name = type(exc).__name__
        actor.log.warning(
            f"enrichBusinessEmail requested but email-enrich is not installed: {exc_name}"
        )
        return rows

    book = load_price_book()
    prices = prices_from_book(book, events=list(_BUSINESS_EVENTS))
    max_business = max(
        1, min(int(actor_input.get("maxBusinessEmailsPerRun") or 50), 500)
    )

    try:
        if actor.is_at_home():
            # Platform prices win when the event is already effective. Until
            # then (scheduled PPE, e.g. 2026-09-30) use the price-book fallback
            # so the free-plan gate does not skip the add-on.
            try:
                info = actor.get_charging_manager().get_pricing_info()
                resolved = resolve_run_pricing(info, book, list(_BUSINESS_EVENTS))
            except Exception:  # noqa: BLE001
                resolved = resolve_run_pricing(None, book, list(_BUSINESS_EVENTS))
            prices = resolved.prices
            pricing_info = resolved.pricing_info
            if resolved.using_book_fallback:
                actor.log.warning(
                    "business-email PPE events are not effective yet; "
                    "charging at price-book fallback "
                    f"(verified ${prices['business-email-verified']}, "
                    f"lookup ${prices['business-email-lookup']}). "
                    "Apify will not invoice these until they appear in pricing info."
                )
            # The adapter gets the stand-in, not the Actor: charges are kept
            # for the caller instead of being made before the row exists.
            if charges is None:
                charges = AddonCharges(actor)
            charge: Any = ApifyChargingAdapter(
                charges, prices, platform_events=resolved.platform_events
            )
        else:
            charge = DryRunCharger(per_event_prices=prices)
            pricing_info = pricing_info_from_prices(prices)

        lookup = enrich_business_rows(
            rows,
            enabled=True,
            to_business_input=adapter.to_business_input,
            merge_back=adapter.merge_back,
            is_enrichable=adapter.is_enrichable_row,
            charge=charge,
            pricing_info=pricing_info,
            fetcher=fetcher if fetcher is not None else HttpFetcher(),
            verifier=(verifier if verifier is not None
                      else BounceVerifyVerifier(runner=ApifyActorRunner())),
            max_business_emails=max_business,
            found_by_actor="johnvc/clutch-agency-api",
            price_book=book,
        )
        # The website pages have their own timeouts, but the verification step
        # waits on another service, so the whole lookup is bounded here: by the
        # run's time limit when that is nearer, else by ENRICH_MAX_SECONDS.
        by_clock = time_left is not None and time_left < ENRICH_MAX_SECONDS
        limit = max(1.0, time_left) if by_clock else ENRICH_MAX_SECONDS
        try:
            return await asyncio.wait_for(lookup, timeout=limit)
        except asyncio.TimeoutError:
            # Abandoned mid-way: whatever it had decided to charge is dropped.
            if charges is not None:
                charges.events.clear()
            if by_clock:
                raise EnrichCut() from None
            actor.log.warning(
                f"business email enrichment gave no answer within {int(limit)} seconds; "
                "the row is delivered without it."
            )
            from business_enrich.contract import ERROR_RESULT
            return [
                adapter.merge_back(row, ERROR_RESULT) if adapter.is_enrichable_row(row) else row
                for row in rows
            ]
    except EnrichCut:
        raise
    except Exception as exc:  # noqa: BLE001 - never fail the host
        if charges is not None:
            charges.events.clear()
        exc_name = type(exc).__name__
        actor.log.warning(f"business email enrichment skipped after error: {exc_name}")
        return rows
