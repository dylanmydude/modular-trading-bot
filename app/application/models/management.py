"""Framework-independent authenticated management request identity."""

from dataclasses import dataclass
from enum import StrEnum


class ManagementRole(StrEnum):
    """Closed management roles; operators also have read access."""

    READ = "read"
    OPERATOR = "operator"


@dataclass(frozen=True, slots=True)
class AuthenticatedActor:
    """Stable authenticated identity propagated to application and audit layers."""

    actor_id: str
    role: ManagementRole


__all__ = ["AuthenticatedActor", "ManagementRole"]
