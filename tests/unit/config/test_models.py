"""Tests for immutable fail-closed effective configuration."""

from decimal import Decimal
from typing import Any, cast
from uuid import UUID

import pytest
from pydantic import ValidationError

from app.config.models import (
    DataConfiguration,
    EffectiveConfiguration,
    ExecutionConfiguration,
    InstrumentRuleReference,
)
from app.domain.models.configuration import OperatingMode


def test_fixed_defaults_are_exact_decimals(
    effective_configuration: EffectiveConfiguration,
) -> None:
    """The snapshot model captures every fixed version-one numeric default."""
    configuration = effective_configuration

    assert configuration.strategy.fast_ema_period == 9
    assert configuration.strategy.slow_ema_period == 21
    assert configuration.strategy.volume_lookback == 20
    assert configuration.strategy.volume_multiplier == Decimal("1.5")
    assert configuration.strategy.atr_period == 14
    assert configuration.strategy.stop_loss_atr_multiple == Decimal("1.5")
    assert configuration.strategy.reward_to_risk_multiple == Decimal("2.0")
    assert configuration.strategy.maximum_holding_candles == 16
    assert configuration.risk.risk_per_trade_rate == Decimal("0.005")
    assert configuration.risk.maximum_notional_rate_per_instrument == Decimal("0.20")
    assert configuration.risk.maximum_daily_realised_loss_rate == Decimal("0.02")
    assert configuration.risk.consecutive_losing_trade_limit == 3
    assert configuration.execution.fee_rate == Decimal("0.0010")
    assert configuration.execution.total_spread_rate == Decimal("0.0002")
    assert configuration.execution.adverse_slippage_rate == Decimal("0.0001")
    assert configuration.execution.execution_delay_intervals == 1
    assert configuration.data.interval == "15m"
    assert configuration.data.paper_stale_after_seconds == 60
    assert configuration.decimal_context.precision == 38
    assert configuration.decimal_context.rate_scale == 12


@pytest.mark.parametrize("mode", ["live", "simulation", ""])
def test_unknown_modes_are_rejected(mode: str) -> None:
    """Only backtest and paper modes are accepted."""
    with pytest.raises(ValidationError):
        EffectiveConfiguration(
            mode=cast(Any, mode),
            instrument_rule_versions=(),
        )


def test_binary_float_configuration_is_rejected() -> None:
    """Trading rates never enter configuration through binary floating point."""
    with pytest.raises(ValidationError, match="binary floats are forbidden"):
        ExecutionConfiguration(fee_rate=cast(Any, 0.001))


def test_unsupported_instrument_is_rejected() -> None:
    """Version-one configuration accepts only the two fixed spot instruments."""
    with pytest.raises(ValidationError):
        DataConfiguration(instruments=cast(Any, ("SOL/USDT",)))


def test_rule_versions_must_cover_selected_instruments() -> None:
    """Every selected instrument has exactly one immutable public-rules identity."""
    with pytest.raises(ValidationError, match="exactly cover"):
        EffectiveConfiguration(
            mode=OperatingMode.PAPER,
            instrument_rule_versions=(
                InstrumentRuleReference(
                    instrument="BTC/USDT",
                    version_id=UUID("11111111-1111-4111-8111-111111111111"),
                ),
            ),
        )


def test_mode_controls_dataset_identity() -> None:
    """Backtests require datasets and paper sessions cannot claim one."""
    reference = InstrumentRuleReference(
        instrument="BTC/USDT",
        version_id=UUID("11111111-1111-4111-8111-111111111111"),
    )
    data = DataConfiguration(instruments=("BTC/USDT",))

    with pytest.raises(ValidationError, match="requires a historical dataset"):
        EffectiveConfiguration(
            mode=OperatingMode.BACKTEST,
            data=data,
            instrument_rule_versions=(reference,),
        )
    with pytest.raises(ValidationError, match="must not reference"):
        EffectiveConfiguration(
            mode=OperatingMode.PAPER,
            data=data,
            instrument_rule_versions=(reference,),
            historical_dataset_id=UUID("33333333-3333-4333-8333-333333333333"),
        )


def test_credential_shaped_extra_field_is_rejected() -> None:
    """Effective trading configuration cannot acquire credential fields."""
    with pytest.raises(ValidationError, match="api_key"):
        EffectiveConfiguration(
            mode=OperatingMode.PAPER,
            instrument_rule_versions=(),
            **cast(Any, {"api_key": "forbidden"}),
        )


def test_configuration_is_immutable(
    effective_configuration: EffectiveConfiguration,
) -> None:
    """An effective configuration cannot be mutated in place."""
    with pytest.raises(ValidationError):
        effective_configuration.mode = OperatingMode.PAPER
