"""Regression test: Actor.charge must receive count as a keyword.

apify 4 changed the signature to charge(event_name, *, count=1). A positional
call raises TypeError; when that was swallowed, every row was delivered for
free. The batch path now stores and charges each row through the shared
apify-run-state package, so this test drives the real main() over a fake Actor
whose charge() has the SDK's keyword-only signature and checks that every row
is charged once, by keyword, after it was stored. It also locks the free-tier
guard's part: the guard is told about each charge (record), and never makes a
second charge of its own.

Exits non-zero on any failed check so run_all.sh can gate publish on it.

Layout note: tests/ is at the repo root; the actor (with src/) is in ApifyClutch/.
"""
from __future__ import annotations

import inspect
import sys
from pathlib import Path

THIS_DIR = Path(__file__).resolve().parent
ACTOR_DIR = THIS_DIR.parent / "ApifyClutch"   # the actor subfolder that contains src/
sys.path.insert(0, str(ACTOR_DIR))
sys.path.insert(0, str(THIS_DIR))

from _fakes import LISTING, PROFILE, REVIEW, FakeActor, FakeGuard, Site, check, finish, run_main  # noqa: E402

# 1. The installed SDK's contract. If this ever flips back, the checks below
#    still hold; the keyword form works on both signatures.
import apify  # noqa: E402

_kind = inspect.signature(apify.Actor.charge).parameters["count"].kind
check("installed apify: Actor.charge count is keyword-only",
      _kind is inspect.Parameter.KEYWORD_ONLY, f"kind={_kind}, apify {apify.__version__}")
check("the fake Actor has the same keyword-only signature",
      inspect.signature(FakeActor.charge).parameters["count"].kind is inspect.Parameter.KEYWORD_ONLY)

# 2. Profiles mode: one profile-scraped, then one review-scraped per review,
#    each right after its row was stored.
site = Site()
site.add_profile("alpha", declared=3, first=3)
actor = FakeActor({"mode": "profiles", "profileUrls": ["alpha"]})
guard = run_main(actor, site, guard=FakeGuard())
check("profiles: every row charged once, count by keyword",
      actor.charges == [(PROFILE, 1), (REVIEW, 1), (REVIEW, 1), (REVIEW, 1)], actor.charges)
check("profiles: store first, then charge", [c[0] for c in actor.calls] == ["push", "charge"] * 4, actor.calls)
check("profiles: no charge failed (no warning)", not any(level == "warning" for level, _ in actor.log.lines),
      actor.log.lines)
check("profiles: the guard is told about each charge and makes none itself",
      guard.recorded == [(PROFILE, 1), (REVIEW, 1), (REVIEW, 1), (REVIEW, 1)], guard.recorded)

# 3. Directory mode: one listing-scraped per company row.
site = Site()
url = site.add_directory("web-developers", "web", [4])
actor = FakeActor({"mode": "directory", "directoryUrls": [url]})
run_main(actor, site)
check("directory: every listing charged once, count by keyword", actor.charges == [(LISTING, 1)] * 4, actor.charges)

# 4. The guard's verdict stops the run: the free monthly allowance is spent.
site = Site()
url = site.add_directory("web-developers", "web", [4])
actor = FakeActor({"mode": "directory", "directoryUrls": [url]})
guard = run_main(actor, site, guard=FakeGuard(allowance=2))
check("guard: the run stops when the allowance is spent", len(actor.rows) == 2 and actor.charges == [(LISTING, 1)] * 2,
      (len(actor.rows), actor.charges))
check("guard: its own terminal status is not overwritten", not any(s.startswith("Done.") for s, _ in actor.statuses),
      actor.statuses)

# 5. Local runs and runs that are not billed per event never charge.
site = Site()
site.add_profile("alpha", declared=3, first=3)
actor = FakeActor({"mode": "profiles", "profileUrls": ["alpha"]}, at_home=False, ppe=False)
run_main(actor, site)
check("local: rows stored, nothing charged", len(actor.rows) == 4 and actor.charges == [], actor.charges)

finish("Actor.charge keyword regression")
