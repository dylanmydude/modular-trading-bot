"""Immutable canonical-candle persistence repository."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.ports.market_data_persistence import (
    CandleMatch,
    CandleMatchKind,
    InstrumentReference,
)
from app.domain.models.market_data import CompletedCandle
from app.domain.services.candle_validation import canonical_candle_checksum
from app.domain.value_objects.identifiers import CandleId
from app.infrastructure.database.mappings.market_data import CandleRow
from app.infrastructure.repositories.market_data._shared import source_symbol


class SqlAlchemyCanonicalCandleRepository:
    """Compare by natural key and never update a canonical source fact."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def classify(
        self,
        instrument_reference: InstrumentReference,
        candles: tuple[CompletedCandle, ...],
    ) -> tuple[CandleMatch, ...]:
        """Classify exact duplicates separately from conflicting source values."""
        if not candles:
            return ()
        for candle in candles:
            if candle.instrument != instrument_reference.instrument:
                raise ValueError("candle instrument does not match the repository lookup")
        openings = tuple(candle.open_timestamp for candle in candles)
        rows = self._session.scalars(
            select(CandleRow).where(
                CandleRow.source == "BINANCE",
                CandleRow.instrument_id == instrument_reference.persistence_id,
                CandleRow.interval_code == "15m",
                CandleRow.open_time.in_(openings),
            )
        ).all()
        existing_by_open = {row.open_time: row for row in rows}
        matches: list[CandleMatch] = []
        for candle in candles:
            checksum = canonical_candle_checksum(candle)
            existing = existing_by_open.get(candle.open_timestamp)
            if existing is None:
                matches.append(
                    CandleMatch(
                        candle=candle,
                        kind=CandleMatchKind.NEW,
                        canonical_candle_id=candle.candle_id,
                        canonical_checksum=checksum,
                    )
                )
                continue
            kind = (
                CandleMatchKind.IDENTICAL
                if existing.canonical_checksum == checksum
                else CandleMatchKind.CONFLICT
            )
            matches.append(
                CandleMatch(
                    candle=candle,
                    kind=kind,
                    canonical_candle_id=CandleId(existing.id),
                    canonical_checksum=checksum,
                )
            )
        return tuple(matches)

    def insert_new(
        self,
        instrument_reference: InstrumentReference,
        matches: tuple[CandleMatch, ...],
        *,
        ingested_at: datetime,
    ) -> None:
        """Insert only facts proven absent during the locked page transaction."""
        symbol = source_symbol(instrument_reference.instrument)
        for match in matches:
            if match.kind is not CandleMatchKind.NEW:
                continue
            candle = match.candle
            self._session.add(
                CandleRow(
                    id=match.canonical_candle_id.value,
                    source="BINANCE",
                    instrument_id=instrument_reference.persistence_id,
                    source_symbol=symbol,
                    source_identifier=candle.source_identity,
                    interval_code=candle.interval.value,
                    open_time=candle.open_timestamp,
                    close_time=candle.close_timestamp,
                    open=candle.open,
                    high=candle.high,
                    low=candle.low,
                    close=candle.close,
                    volume=candle.volume,
                    source_trade_count=None,
                    is_closed=True,
                    validation_status="VALID",
                    ingested_at=ingested_at,
                    canonical_checksum=match.canonical_checksum,
                    raw_payload_checksum=match.canonical_checksum,
                )
            )
        self._session.flush()
