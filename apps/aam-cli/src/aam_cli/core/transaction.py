"""A small transaction helper: undo steps run in reverse order on failure.

Install and update change several things (project files, package directories,
the lock file). Each step registers how to undo itself; the lock file is
published last. Rollback material (old package directories, snapshots) is
discarded only by :meth:`Transaction.commit`, after the record is published.
"""

################################################################################
#                                                                              #
# IMPORTS & DEPENDENCIES                                                       #
#                                                                              #
################################################################################

import logging
import shutil
from collections.abc import Callable
from pathlib import Path

from aam_cli.registry.errors import RegistryError

logger = logging.getLogger(__name__)

################################################################################
#                                                                              #
# TRANSACTION                                                                  #
#                                                                              #
################################################################################


class RecoveryIncompleteError(RegistryError):
    """Rolling back failed; the paths named in the message hold the surviving old data."""

    def __init__(self, original: BaseException, tx: "Transaction") -> None:
        where = ", ".join(str(p) for p in tx.recovery_paths) or "the staging folder under .aam/packages"
        super().__init__(
            "AAM_RECOVERY_INCOMPLETE",
            f"The operation failed ({original}) and could not be undone completely. "
            f"The previous package is kept for recovery in: {where}. "
            "Move it back by hand before running aam again.",
        )


def check_no_pending_recovery(packages_dir: Path) -> None:
    """Refuse to start while a failed rollback left an old package tree in staging."""
    staging = packages_dir / ".staging"
    if staging.is_dir():
        held = sorted(p for p in staging.iterdir() if p.name.endswith(".old"))
        if held:
            raise RegistryError(
                "AAM_RECOVERY_PENDING",
                "An earlier operation could not be undone; its previous package is kept for "
                f"recovery in {held[0]}. Move it back to {packages_dir} (drop the '.old' suffix) "
                "and delete the .staging folder, then run aam again.",
            )


class Transaction:
    """Collects undo steps and cleanup steps for one install or update."""

    def __init__(self) -> None:
        self._undo: list[Callable[[], None]] = []
        self._cleanup: list[Callable[[], None]] = []
        self.failures: list[str] = []
        self.recovery_paths: list[Path] = []

    @property
    def incomplete(self) -> bool:
        """True when a rollback step failed: recovery material must not be deleted."""
        return bool(self.failures)

    def fail_with(self, original: BaseException) -> BaseException:
        """Roll back and return the exception to raise: the original, or a recovery notice."""
        self.rollback()
        return RecoveryIncompleteError(original, self) if self.incomplete else original

    def on_rollback(self, step: Callable[[], None]) -> None:
        """Register how to undo the step that just succeeded."""
        self._undo.append(step)

    def on_commit(self, step: Callable[[], None]) -> None:
        """Register cleanup that may run only after the record is published."""
        self._cleanup.append(step)

    def rollback(self) -> None:
        """Undo everything, newest first. Every undo step runs even if one fails."""
        while self._undo:
            step = self._undo.pop()
            try:
                step()
            except Exception as exc:
                logger.exception("Rollback step failed")
                self.failures.append(str(exc))
        if not self.incomplete:
            self._cleanup.clear()

    def commit(self) -> None:
        """Discard rollback material."""
        self._undo.clear()
        while self._cleanup:
            try:
                self._cleanup.pop()()
            except Exception:
                logger.exception("Cleanup step failed")

    def swap_directory(self, new: Path, final: Path, holder: Path) -> None:
        """Replace *final* with *new*; the old directory waits in *holder*.

        Each rename is tracked on its own: if the second one fails the first
        is undone, and the old directory is deleted only on commit.
        """
        if holder.exists():
            shutil.rmtree(holder)
        had_old = final.exists()
        if had_old:
            final.rename(holder)

            def restore_old() -> None:
                if holder.exists():
                    if final.exists():
                        shutil.rmtree(final)
                    holder.rename(final)

            self.recovery_paths.append(holder)
            self.on_rollback(restore_old)
            self.on_commit(lambda: shutil.rmtree(holder, ignore_errors=True))

        new.rename(final)

        def remove_new() -> None:
            if final.exists() and not new.exists():
                shutil.rmtree(final)

        self.on_rollback(remove_new)
