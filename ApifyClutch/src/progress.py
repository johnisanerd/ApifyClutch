"""Live progress for a batch run: what the customer sees while the run works.

Every message goes to the run log (`Actor.log.info`) and, at most once every
`STATUS_EVERY_SECONDS` (15 s), to the run's status message (what Console shows
under the run status and what the API returns as `statusMessage`). Each status
update is a platform call of about 0.3 s at 128 MB, so per-unit lines only
reach the status through the throttle. Only the start (or restart), a limit
warning and the run's end are sent at once (`force=True`); the final and
early-exit statuses are set by the caller.

`heartbeat()` covers one long await: every `HEARTBEAT_SECONDS` it logs
"Still working: <label> (N s so far)." and refreshes the status message
through the same throttle, so the log never stands still for long.

Status updates never fail the run: an error from the platform is swallowed
and noted in a debug line without its text. In server (STANDBY) mode the
object does nothing at all: the server never writes a status message.

Messages are fixed sentences built by this Actor. Callers never pass error
text from a library or the network into them.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any, Callable, Optional, Union

STATUS_EVERY_SECONDS = 15.0     # least time between two status message updates (0.3 s each at 128 MB)
HEARTBEAT_SECONDS = 10.0        # a "Still working" line this often during one long await
SLOW_TRY_SECONDS = 5.0          # a try that took this long before failing is announced
RETRY_NOTE_EVERY_SECONDS = 10.0 # at most one "trying again" line per this many seconds

Label = Union[str, Callable[[], str]]


class Progress:
    """The run's progress messages (batch mode only)."""

    def __init__(self, actor: Any, *, clock: Callable[[], float] = time.monotonic,
                 enabled: Optional[bool] = None) -> None:
        self._actor = actor
        self._clock = clock
        if enabled is None:
            origin = getattr(getattr(actor, "configuration", None), "meta_origin", None)
            enabled = actor is not None and origin != "STANDBY"
        self.enabled = bool(enabled)
        self._last_set: Optional[float] = None   # when the status message was last set
        self._shown: Optional[str] = None        # the text it shows
        self._latest: Optional[str] = None       # the newest text, shown or not
        self._last_retry_note: Optional[float] = None
        self._last_every: Optional[float] = None

    # -- the two primitives
    def log(self, text: str) -> None:
        """One line in the run log; never raises."""
        if not self.enabled:
            return
        try:
            self._actor.log.info(text)
        except Exception:  # noqa: BLE001
            pass

    async def status(self, text: str, *, force: bool = False) -> None:
        """Log `text` and show it as the status message, unless the status was
        set less than STATUS_EVERY_SECONDS ago (then only the log line is
        written; the next update shows the newest text)."""
        if not self.enabled:
            return
        self.log(text)
        self._latest = text
        await self._show(text, force=force)

    async def _show(self, text: str, *, force: bool = False) -> None:
        now = self._clock()
        if not force and self._last_set is not None and now - self._last_set < STATUS_EVERY_SECONDS:
            return
        self._last_set = now
        self._shown = text
        try:
            await self._actor.set_status_message(text)
        except Exception as exc:  # noqa: BLE001
            kind = type(exc).__name__
            try:
                self._actor.log.debug(f"Could not update the status message ({kind}).")
            except Exception:  # noqa: BLE001
                pass

    async def every(self, text: Label, seconds: Optional[float] = None) -> None:
        """For a long loop of small steps (rows): log `text` and offer it to
        the throttled status only when `seconds` (the heartbeat interval) have
        passed since the last such line. Cheap to call on every step."""
        if not self.enabled:
            return
        now = self._clock()
        interval = HEARTBEAT_SECONDS if seconds is None else float(seconds)
        if self._last_every is None:
            self._last_every = now
            return
        if now - self._last_every < interval:
            return
        self._last_every = now
        await self.status(text() if callable(text) else text)

    # -- waits
    def retry_note(self, took: float, attempt: int, attempts: int) -> None:
        """A page try that failed after `took` seconds is tried again. Said
        only when the try was slow, and at most every RETRY_NOTE_EVERY_SECONDS,
        so a burst of quick retries never floods the log."""
        if not self.enabled or took < SLOW_TRY_SECONDS:
            return
        now = self._clock()
        if self._last_retry_note is not None and now - self._last_retry_note < RETRY_NOTE_EVERY_SECONDS:
            return
        self._last_retry_note = now
        self.log(f"A page was slow to answer ({took:.0f} s) and is being requested again "
                 f"(try {attempt} of up to {attempts}).")

    @contextlib.asynccontextmanager
    async def heartbeat(self, label: Label, every: Optional[float] = None):
        """Keep the log and the status message moving while the body awaits
        something long. `label` is a text or a function returning the current
        text (so it can carry running counts)."""
        if not self.enabled:
            yield
            return
        interval = HEARTBEAT_SECONDS if every is None else float(every)
        started = self._clock()

        def text() -> str:
            try:
                current = label() if callable(label) else label
            except Exception:  # noqa: BLE001
                current = "the current step"
            seconds = max(0, int(round(self._clock() - started)))
            return f"Still working: {current} ({seconds} s so far)."

        async def beat() -> None:
            while True:
                await asyncio.sleep(interval)
                line = text()
                self.log(line)
                await self._show(line)

        task = asyncio.ensure_future(beat())
        try:
            yield
        finally:
            task.cancel()
            # The heartbeat task only ever ends by this cancel; wait for it so
            # no "Task was destroyed" or "exception never retrieved" warning
            # is left behind. `asyncio.wait` does not raise the task's own
            # outcome, so a cancel of the caller itself still propagates.
            await asyncio.wait([task])
            if not task.cancelled():
                task.exception()


class _Off(Progress):
    """A Progress that never writes anything (tests, helpers without one)."""

    def __init__(self) -> None:
        super().__init__(None, enabled=False)


OFF = _Off()
