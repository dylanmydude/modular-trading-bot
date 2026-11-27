"""Append-only source-observation repository."""

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.application.ports.market_data_persistence import SourceObservation
from app.infrastructure.database.mappings.market_data import CandleSourceObservationRow
from app.infrastructure.repositories.market_data._shared import (
    OBSERVATION_NAMESPACE,
    source_symbol,
    stable_uuid,
)


class SqlAlchemySourceObservationRepository:
    """Record public-data evidence idempotently within one job context."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def add(self, observation: SourceObservation) -> None:
        """Insert once by source, job and payload checksum."""
        identity_key = ":".join(
            (
                "BINANCE",
                str(observation.job_id),
                observation.payload_checksum.hex(),
            )
        )
        statement = (
            insert(CandleSourceObservationRow)
            .values(
                id=stable_uuid(OBSERVATION_NAMESPACE, identity_key),
                source="BINANCE",
                source_symbol=source_symbol(observation.instrument_reference.instrument),
                interval_code="15m",
                instrument_id=observation.instrument_reference.persistence_id,
                observed_open_time=observation.observed_open_time,
                candle_id=(
                    observation.canonical_candle_id.value
                    if observation.canonical_candle_id is not None
                    else None
                ),
                outcome=observation.outcome.value,
                raw_payload=observation.payload,
                raw_payload_checksum=observation.payload_checksum,
                validation_errors=list(observation.validation_codes),
                job_id=observation.job_id.value,
                paper_session_id=None,
                observed_at=observation.observed_at,
            )
            .on_conflict_do_nothing(
                index_elements=(
                    CandleSourceObservationRow.source,
                    CandleSourceObservationRow.raw_payload_checksum,
                    CandleSourceObservationRow.job_id,
                ),
                index_where=CandleSourceObservationRow.job_id.is_not(None),
            )
        )
        self._session.execute(statement)
