"""`Run`: one command's console, log file and Report, kept in step.

Every step of a backup (and later a restore) goes through a `Run`, which shows it on the
console, writes it to the log file and records it in the Report, so the three never disagree.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from resticbackups3 import restic, runlog, ui
from resticbackups3.errors import Rbs3Error
from resticbackups3.report import Report


@dataclass
class Run:
    """Console + log + report for one run."""

    report: Report
    log: runlog.RunLog
    values: Mapping[str, str]

    # Console, log and report all get the redacted text: restic's output may quote a secret.

    def step(self, msg: str) -> None:
        ui.info(self.log.redact(msg))
        self.log.line(msg)

    def warn(self, msg: str) -> None:
        msg = self.log.redact(msg)
        ui.warn(msg)
        self.log.line(f"WARNING: {msg}")
        self.report.warn(msg)

    def fail(self, msg: str, *, console: bool = True) -> None:
        msg = self.log.redact(msg)
        if console:
            ui.error(msg)
        self.log.line(f"FAILED: {msg}")
        self.report.fail(msg)

    def _logged(self, args: Sequence[str], call: Callable[[], restic.Result]) -> restic.Result:
        self.log.line("$ restic " + " ".join(args))
        r = call()
        self.log.line(f"exit {r.returncode}")
        if r.returncode != 0 and r.tail():
            self.log.line(r.tail(20))
        return r

    def call(self, args: Sequence[str], timeout: float = restic.REPO_TIMEOUT) -> restic.Result:
        """`restic <args>`, logged."""
        return self._logged(args, lambda: restic.run(args, self.values, timeout=timeout))

    def call_timed(self, args: Sequence[str], *, timeout: float) -> tuple[restic.Result, float]:
        """`call`, plus how many seconds it took."""
        start = time.monotonic()
        r = self.call(args, timeout=timeout)
        return r, time.monotonic() - start

    def call_stream(
        self, args: Sequence[str], on_message: Callable[[dict[str, Any]], None]
    ) -> restic.Result:
        return self._logged(args, lambda: restic.stream(args, self.values, on_message))

    def call_json[T](self, args: Sequence[str], what: str, kind: type[T]) -> T | None:
        """`restic <args>` (a --json command)'s document, if it is a `kind`; otherwise None and
        a warning naming `what`. Never raises: a missing number must not fail the run."""
        try:
            r = self.call(args)
        except Rbs3Error as e:  # a timeout, or restic gone
            self.warn(f"could not read {what}: {e}")
            return None
        doc = restic.json_or_none(r) if r.returncode == 0 else None
        if not isinstance(doc, kind):
            self.warn(f"could not read {what}: {r.tail(1) or 'no JSON from restic'}")
            return None
        return doc
