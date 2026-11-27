"""Immutable public instrument-rule version repository."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.ports.market_data_persistence import InstrumentReference
from app.domain.models.market_data import InstrumentRules
from app.infrastructure.database.mappings.reference_configuration import (
    InstrumentRuleVersionRow,
)
from app.infrastructure.repositories.market_data._shared import (
    canonical_json_checksum,
    source_symbol,
)
from app.infrastructure.repositories.market_data.errors import ImmutableRecordConflictError


class SqlAlchemyInstrumentRuleVersionRepository:
    """Insert or verify the exact public filters used by simulation later."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add_or_get(
        self,
        instrument_reference: InstrumentReference,
        rules: InstrumentRules,
    ) -> UUID:
        """Reuse one immutable version and reject an unexplained current change."""
        if rules.instrument != instrument_reference.instrument:
            raise ImmutableRecordConflictError("instrument rules do not match their instrument")
        symbol = source_symbol(rules.instrument)
        payload: dict[str, str | bool] = {
            "source": "BINANCE",
            "source_symbol": symbol,
            "price_tick": format(rules.price_tick, "f"),
            "quantity_step": format(rules.quantity_step, "f"),
            "minimum_quantity": format(rules.minimum_quantity, "f"),
            "minimum_notional": format(rules.minimum_notional, "f"),
        }
        checksum = canonical_json_checksum(payload)
        existing = self._session.get(InstrumentRuleVersionRow, rules.version_id.value)
        if existing is not None:
            self._verify(existing, instrument_reference, payload, checksum)
            return existing.id

        current = self._session.scalar(
            select(InstrumentRuleVersionRow).where(
                InstrumentRuleVersionRow.instrument_id == instrument_reference.persistence_id,
                InstrumentRuleVersionRow.source == "BINANCE",
                InstrumentRuleVersionRow.effective_to.is_(None),
            )
        )
        if current is not None:
            if current.source_checksum == checksum:
                return current.id
            raise ImmutableRecordConflictError(
                "a different current instrument-rule version already exists"
            )

        row = InstrumentRuleVersionRow(
            id=rules.version_id.value,
            instrument_id=instrument_reference.persistence_id,
            source="BINANCE",
            source_symbol=symbol,
            price_tick=rules.price_tick,
            quantity_step=rules.quantity_step,
            minimum_quantity=rules.minimum_quantity,
            minimum_notional=rules.minimum_notional,
            maximum_quantity=None,
            maximum_notional=None,
            effective_from=rules.effective_from,
            effective_to=None,
            observed_at=rules.observed_at,
            source_payload=payload,
            source_checksum=checksum,
        )
        self._session.add(row)
        self._session.flush()
        return row.id

    @staticmethod
    def _verify(
        row: InstrumentRuleVersionRow,
        instrument_reference: InstrumentReference,
        payload: dict[str, str | bool],
        checksum: bytes,
    ) -> None:
        if (
            row.instrument_id != instrument_reference.persistence_id
            or row.source_payload != payload
            or row.source_checksum != checksum
        ):
            raise ImmutableRecordConflictError(
                "instrument-rule identity exists with different immutable values"
            )
