"""Pure kill-switch transition checks."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class ResetChecks:
    active: bool
    acknowledged: bool
    requested: bool
    reconciliation_matched: bool
    ledger_unchanged: bool
    no_pending_entries: bool
    no_open_uncertainty: bool

    @property
    def approved(self) -> bool:
        return all(
            (
                self.active,
                self.acknowledged,
                self.requested,
                self.reconciliation_matched,
                self.ledger_unchanged,
                self.no_pending_entries,
                self.no_open_uncertainty,
            )
        )

    def as_dict(self) -> dict[str, bool]:
        return {field: getattr(self, field) for field in self.__dataclass_fields__}


__all__ = ["ResetChecks"]
