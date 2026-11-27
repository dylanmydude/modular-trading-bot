"""Deterministic configuration fixtures."""

from uuid import UUID

import pytest

from app.config.models import EffectiveConfiguration, InstrumentRuleReference
from app.domain.models.configuration import OperatingMode


@pytest.fixture
def effective_configuration() -> EffectiveConfiguration:
    """Return a fully resolved deterministic backtest configuration."""
    return EffectiveConfiguration(
        mode=OperatingMode.BACKTEST,
        historical_dataset_id=UUID("33333333-3333-4333-8333-333333333333"),
        instrument_rule_versions=(
            InstrumentRuleReference(
                instrument="BTC/USDT",
                version_id=UUID("11111111-1111-4111-8111-111111111111"),
            ),
            InstrumentRuleReference(
                instrument="ETH/USDT",
                version_id=UUID("22222222-2222-4222-8222-222222222222"),
            ),
        ),
    )
