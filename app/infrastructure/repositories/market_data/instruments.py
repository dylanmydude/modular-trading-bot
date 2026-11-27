"""Seeded instrument lookup repository."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.ports.market_data_persistence import InstrumentReference
from app.domain.models.market_data import InstrumentId
from app.infrastructure.database.mappings.reference_configuration import InstrumentRow
from app.infrastructure.repositories.market_data.errors import InstrumentNotFoundError


class SqlAlchemyInstrumentRepository:
    """Resolve only active fixed version-one instrument rows."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def require(self, instrument: InstrumentId) -> InstrumentReference:
        """Return the seeded row or fail closed when schema state is unsafe."""
        row = self._session.scalar(
            select(InstrumentRow).where(
                InstrumentRow.canonical_symbol == str(instrument),
                InstrumentRow.active.is_(True),
            )
        )
        if row is None:
            raise InstrumentNotFoundError(f"active instrument {instrument} is not registered")
        if row.base_asset != instrument.base_asset or row.quote_asset != instrument.quote_asset:
            raise InstrumentNotFoundError(f"instrument seed {instrument} has conflicting assets")
        return InstrumentReference(persistence_id=row.id, instrument=instrument)
