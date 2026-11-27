from datetime import datetime
from hashlib import sha256
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import Connection, text

from app.config.models import (
    DataConfiguration,
    EffectiveConfiguration,
    InstrumentRuleReference,
)
from app.config.snapshots import ConfigurationSnapshot
from app.domain.models.configuration import OperatingMode
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.backtesting.configuration import (
    RuntimeConfiguration,
    SqlAlchemyPaperConfigurationRepository,
)

BTC_INSTRUMENT_ID = UUID("00000000-0000-5000-8000-000000000001")
ETH_INSTRUMENT_ID = UUID("00000000-0000-5000-8000-000000000002")


def create_paper_configuration(
    *,
    connection: Connection,
    session_factory: SessionFactory,
    key: str,
    created_at: datetime,
) -> RuntimeConfiguration:
    btc_rule = uuid5(NAMESPACE_URL, f"phase-15-btc-rule:{key}")
    eth_rule = uuid5(NAMESPACE_URL, f"phase-15-eth-rule:{key}")
    for rule_id, instrument_id, symbol in (
        (btc_rule, BTC_INSTRUMENT_ID, "BTCUSDT"),
        (eth_rule, ETH_INSTRUMENT_ID, "ETHUSDT"),
    ):
        connection.execute(
            text(
                """
                INSERT INTO instrument_rule_versions
                    (id, instrument_id, source, source_symbol, price_tick,
                     quantity_step, minimum_quantity, minimum_notional,
                     maximum_quantity, maximum_notional, effective_from,
                     effective_to, observed_at, source_payload, source_checksum)
                VALUES
                    (:id, :instrument_id, 'BINANCE', :symbol, 0.01, 0.00001,
                     0.00001, 5, NULL, NULL, :created_at, NULL, :created_at,
                     '{}'::jsonb, :checksum)
                """
            ),
            {
                "id": rule_id,
                "instrument_id": instrument_id,
                "symbol": symbol,
                "created_at": created_at,
                "checksum": sha256(f"{symbol}:{key}".encode()).digest(),
            },
        )
    effective = EffectiveConfiguration(
        mode=OperatingMode.PAPER,
        data=DataConfiguration(instruments=("BTC/USDT", "ETH/USDT")),
        instrument_rule_versions=(
            InstrumentRuleReference(instrument="BTC/USDT", version_id=btc_rule),
            InstrumentRuleReference(instrument="ETH/USDT", version_id=eth_rule),
        ),
    )
    with session_factory() as session, session.begin():
        return SqlAlchemyPaperConfigurationRepository(session).add_or_get(
            ConfigurationSnapshot.create(effective),
            created_by_actor="phase-15-test",
            created_at=created_at,
        )


__all__ = [
    "BTC_INSTRUMENT_ID",
    "ETH_INSTRUMENT_ID",
    "create_paper_configuration",
]
