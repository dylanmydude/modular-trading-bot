"""Sealed two-instrument dataset and direct backtest fixture builder."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import Connection, text

from app.backtesting.run_service import BacktestRunService
from app.config.models import (
    DataConfiguration,
    EffectiveConfiguration,
    InstrumentRuleReference,
    StrategyConfiguration,
)
from app.config.snapshots import ConfigurationSnapshot
from app.domain.models.configuration import OperatingMode
from app.domain.value_objects.identifiers import DatasetId, RunId
from app.infrastructure.database.session import SessionFactory

START = datetime(2024, 1, 1, tzinfo=UTC)
INTERVAL = timedelta(minutes=15)
CANDLE_COUNT = 39
BTC_INSTRUMENT_ID = UUID("00000000-0000-5000-8000-000000000001")
ETH_INSTRUMENT_ID = UUID("00000000-0000-5000-8000-000000000002")


@dataclass(frozen=True, slots=True)
class BacktestDatabaseHarness:
    """Database identities and services for one rollback-isolated replay."""

    connection: Connection
    session_factory: SessionFactory
    run_id: RunId
    dataset_id: DatasetId
    run_service: BacktestRunService


def create_backtest_harness(
    *,
    connection: Connection,
    session_factory: SessionFactory,
    key: str,
    strategy: StrategyConfiguration | None = None,
) -> BacktestDatabaseHarness:
    """Create one sealed rising/flat dataset with deterministic trade boundaries."""
    dataset_id = DatasetId(uuid5(NAMESPACE_URL, f"phase-11-dataset:{key}"))
    btc_rule_id = uuid5(NAMESPACE_URL, f"phase-11-btc-rule:{key}")
    eth_rule_id = uuid5(NAMESPACE_URL, f"phase-11-eth-rule:{key}")
    end = START + CANDLE_COUNT * INTERVAL
    _insert_rules(connection, btc_rule_id=btc_rule_id, eth_rule_id=eth_rule_id)
    connection.execute(
        text(
            """
            INSERT INTO historical_datasets
                (id, dataset_key, source, interval_code, requested_start,
                 requested_end, status, dataset_checksum, candle_count,
                 created_at, sealed_at, failure_summary)
            VALUES
                (:id, :key, 'BINANCE', '15m', :start, :end, 'BUILDING',
                 NULL, 0, :start, NULL, NULL)
            """
        ),
        {
            "id": dataset_id.value,
            "key": f"phase-11:{key}",
            "start": START,
            "end": end,
        },
    )
    for index in range(CANDLE_COUNT):
        opening = START + index * INTERVAL
        _insert_candle_and_membership(
            connection,
            dataset_id=dataset_id,
            instrument_id=BTC_INSTRUMENT_ID,
            symbol="BTCUSDT",
            index=index,
            opening=opening,
            values=_btc_values(index),
        )
        _insert_candle_and_membership(
            connection,
            dataset_id=dataset_id,
            instrument_id=ETH_INSTRUMENT_ID,
            symbol="ETHUSDT",
            index=index,
            opening=opening,
            values=_eth_values(index),
        )
    dataset_checksum = sha256(f"phase-11:{key}:sealed".encode()).digest()
    connection.execute(
        text(
            """
            UPDATE historical_datasets
            SET status = 'SEALED', dataset_checksum = :checksum,
                candle_count = :count, sealed_at = :end
            WHERE id = :id
            """
        ),
        {
            "checksum": dataset_checksum,
            "count": CANDLE_COUNT * 2,
            "end": end,
            "id": dataset_id.value,
        },
    )
    effective = EffectiveConfiguration(
        mode=OperatingMode.BACKTEST,
        strategy=strategy or StrategyConfiguration(),
        data=DataConfiguration(instruments=("BTC/USDT", "ETH/USDT")),
        instrument_rule_versions=(
            InstrumentRuleReference(
                instrument="BTC/USDT",
                version_id=btc_rule_id,
            ),
            InstrumentRuleReference(
                instrument="ETH/USDT",
                version_id=eth_rule_id,
            ),
        ),
        historical_dataset_id=dataset_id.value,
    )
    run_service = BacktestRunService(session_factory)
    run = run_service.create(
        run_key=f"phase-11-run:{key}",
        configuration_snapshot=ConfigurationSnapshot.create(effective),
        opening_quote_balance=Decimal("10000"),
        created_at=START,
    )
    return BacktestDatabaseHarness(
        connection=connection,
        session_factory=session_factory,
        run_id=run.run_id,
        dataset_id=dataset_id,
        run_service=run_service,
    )


def _insert_rules(
    connection: Connection,
    *,
    btc_rule_id: UUID,
    eth_rule_id: UUID,
) -> None:
    for rule_id, instrument_id, symbol in (
        (btc_rule_id, BTC_INSTRUMENT_ID, "BTCUSDT"),
        (eth_rule_id, ETH_INSTRUMENT_ID, "ETHUSDT"),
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
                     0.00001, 5, NULL, NULL, :start, NULL, :start,
                     '{}'::jsonb, :checksum)
                """
            ),
            {
                "id": rule_id,
                "instrument_id": instrument_id,
                "symbol": symbol,
                "start": START,
                "checksum": sha256(f"{symbol}:rules".encode()).digest(),
            },
        )


def _insert_candle_and_membership(
    connection: Connection,
    *,
    dataset_id: DatasetId,
    instrument_id: UUID,
    symbol: str,
    index: int,
    opening: datetime,
    values: tuple[Decimal, Decimal, Decimal, Decimal, Decimal],
) -> None:
    open_price, high, low, close, volume = values
    candle_id = uuid5(
        NAMESPACE_URL,
        f"phase-11-candle:{dataset_id}:{symbol}:{opening.isoformat()}",
    )
    identity = f"{symbol}:15m:{int(opening.timestamp())}"
    checksum = sha256(
        "|".join(
            (
                identity,
                format(open_price, "f"),
                format(high, "f"),
                format(low, "f"),
                format(close, "f"),
                format(volume, "f"),
            )
        ).encode()
    ).digest()
    connection.execute(
        text(
            """
            INSERT INTO candles
                (id, source, instrument_id, source_symbol, source_identifier,
                 interval_code, open_time, close_time, open, high, low, close,
                 volume, source_trade_count, is_closed, validation_status,
                 ingested_at, canonical_checksum, raw_payload_checksum)
            VALUES
                (:id, 'BINANCE', :instrument_id, :symbol, :identity, '15m',
                 :opening, :closing, :open, :high, :low, :close, :volume,
                 1, true, 'VALID', :closing, :checksum, :checksum)
            """
        ),
        {
            "id": candle_id,
            "instrument_id": instrument_id,
            "symbol": symbol,
            "identity": identity,
            "opening": opening,
            "closing": opening + INTERVAL,
            "open": open_price,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
            "checksum": checksum,
        },
    )
    connection.execute(
        text(
            """
            INSERT INTO historical_dataset_candles
                (id, historical_dataset_id, candle_id, instrument_id,
                 ordinal, added_at)
            VALUES
                (:id, :dataset_id, :candle_id, :instrument_id, :ordinal, :added_at)
            """
        ),
        {
            "id": uuid5(
                NAMESPACE_URL,
                f"phase-11-member:{dataset_id}:{candle_id}",
            ),
            "dataset_id": dataset_id.value,
            "candle_id": candle_id,
            "instrument_id": instrument_id,
            "ordinal": index,
            "added_at": opening + INTERVAL,
        },
    )


def _btc_values(
    index: int,
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    if index <= 20:
        close = Decimal(100 + index)
        return (
            close - Decimal("0.25"),
            close + Decimal("0.50"),
            close - Decimal("0.75"),
            close,
            Decimal("20") if index == 20 else Decimal("10"),
        )
    return (
        Decimal("121"),
        Decimal("122"),
        Decimal("120"),
        Decimal("121"),
        Decimal("10"),
    )


def _eth_values(
    index: int,
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    if index < 36:
        return (
            Decimal("100"),
            Decimal("101"),
            Decimal("99"),
            Decimal("100"),
            Decimal("10"),
        )
    if index == 36:
        return (
            Decimal("105"),
            Decimal("111"),
            Decimal("104"),
            Decimal("110"),
            Decimal("20"),
        )
    return (
        Decimal("110"),
        Decimal("111"),
        Decimal("109"),
        Decimal("110"),
        Decimal("10"),
    )


__all__ = [
    "CANDLE_COUNT",
    "INTERVAL",
    "START",
    "BacktestDatabaseHarness",
    "create_backtest_harness",
]
