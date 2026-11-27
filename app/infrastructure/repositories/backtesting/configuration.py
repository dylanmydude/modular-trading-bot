"""Immutable effective-configuration and instrument-rule replay reads."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config.models import EffectiveConfiguration
from app.config.snapshots import ConfigurationSnapshot
from app.domain.models.configuration import ExecutionAssumptions, OperatingMode, StopParameters
from app.domain.models.market_data import InstrumentId, InstrumentRules
from app.domain.value_objects.identifiers import (
    ConfigurationId,
    DatasetId,
    InstrumentRuleVersionId,
)
from app.infrastructure.database.mappings.reference_configuration import (
    ConfigurationSnapshotRow,
    InstrumentRow,
    InstrumentRuleVersionRow,
    StrategyDefinitionRow,
)

CONFIGURATION_NAMESPACE = UUID("ca04abb2-4306-5fdc-9045-98a6b997699c")


class RuntimeConfigurationError(RuntimeError):
    """Raised when immutable run configuration cannot be reproduced."""


def stop_parameters_for(session: Session, configuration_id: ConfigurationId) -> StopParameters:
    """Read position levels from the fill's immutable configuration identity."""
    row = session.get(ConfigurationSnapshotRow, configuration_id.value)
    if row is None:
        raise RuntimeConfigurationError("configuration snapshot does not exist")
    strategy = EffectiveConfiguration.model_validate(row.canonical_configuration).strategy
    return StopParameters(
        atr_multiple=strategy.stop_loss_atr_multiple,
        reward_to_risk_multiple=strategy.reward_to_risk_multiple,
    )


@dataclass(frozen=True, slots=True)
class RuntimeConfiguration:
    """Accepted configuration plus resolved database authorities."""

    configuration_id: ConfigurationId
    strategy_definition_id: UUID
    dataset_id: DatasetId | None
    effective: EffectiveConfiguration
    execution_assumptions: ExecutionAssumptions
    instrument_rules: tuple[InstrumentRules, ...]
    checksum: bytes

    def rules_for(self, instrument: InstrumentId) -> InstrumentRules:
        matches = tuple(rule for rule in self.instrument_rules if rule.instrument == instrument)
        if len(matches) != 1:
            raise RuntimeConfigurationError(
                f"configuration has no unique rule version for {instrument}"
            )
        return matches[0]


class SqlAlchemyConfigurationRepository:
    """Persist and resolve immutable backtest or paper configuration."""

    required_mode: OperatingMode | None = None

    def __init__(self, session: Session) -> None:
        self._session = session

    def add_or_get(
        self,
        snapshot: ConfigurationSnapshot,
        *,
        created_by_actor: str,
        created_at: object,
    ) -> RuntimeConfiguration:
        from datetime import datetime

        if not isinstance(created_at, datetime):
            raise TypeError("configuration creation time must be a datetime")
        if not created_by_actor.strip():
            raise ValueError("configuration actor must be non-empty")
        effective = snapshot.effective_configuration
        if self.required_mode is not None and effective.mode is not self.required_mode:
            raise RuntimeConfigurationError(
                f"configuration repository requires {self.required_mode.value} mode"
            )
        strategy = self._session.scalar(
            select(StrategyDefinitionRow).where(
                StrategyDefinitionRow.strategy_name == effective.strategy.strategy_name,
                StrategyDefinitionRow.strategy_version == effective.strategy.strategy_version,
            )
        )
        if strategy is None:
            raise RuntimeConfigurationError("strategy definition is not registered")
        identity = ConfigurationId.from_stable_key(
            CONFIGURATION_NAMESPACE,
            snapshot.checksum.hex(),
        )
        self._session.execute(
            insert(ConfigurationSnapshotRow)
            .values(
                id=identity.value,
                strategy_definition_id=strategy.id,
                canonical_configuration=effective.model_dump(mode="json"),
                configuration_checksum=snapshot.checksum,
                schema_version=effective.schema_version,
                created_by_actor=created_by_actor,
                created_at=created_at,
            )
            .on_conflict_do_nothing(
                index_elements=(ConfigurationSnapshotRow.configuration_checksum,)
            )
        )
        row = self._session.scalar(
            select(ConfigurationSnapshotRow).where(
                ConfigurationSnapshotRow.configuration_checksum == snapshot.checksum
            )
        )
        if row is None or row.id != identity.value:
            raise RuntimeConfigurationError("configuration checksum identity conflicts")
        return self._runtime(row)

    def get(self, configuration_id: ConfigurationId) -> RuntimeConfiguration:
        row = self._session.get(ConfigurationSnapshotRow, configuration_id.value)
        if row is None:
            raise RuntimeConfigurationError("configuration snapshot does not exist")
        runtime = self._runtime(row)
        if self.required_mode is not None and runtime.effective.mode is not self.required_mode:
            raise RuntimeConfigurationError(
                f"configuration repository requires {self.required_mode.value} mode"
            )
        return runtime

    def _runtime(
        self, row: ConfigurationSnapshotRow
    ) -> RuntimeConfiguration:
        effective = EffectiveConfiguration.model_validate(row.canonical_configuration)
        rules: list[InstrumentRules] = []
        for reference in sorted(
            effective.instrument_rule_versions,
            key=lambda item: item.instrument,
        ):
            rule_row = self._session.get(InstrumentRuleVersionRow, reference.version_id)
            if rule_row is None:
                raise RuntimeConfigurationError("instrument rule version does not exist")
            instrument_row = self._session.get(InstrumentRow, rule_row.instrument_id)
            if instrument_row is None or instrument_row.canonical_symbol != reference.instrument:
                raise RuntimeConfigurationError("instrument rule reference conflicts")
            rules.append(
                InstrumentRules(
                    version_id=InstrumentRuleVersionId(rule_row.id),
                    instrument=InstrumentId.parse(instrument_row.canonical_symbol),
                    minimum_quantity=rule_row.minimum_quantity,
                    quantity_step=rule_row.quantity_step,
                    price_tick=rule_row.price_tick,
                    minimum_notional=rule_row.minimum_notional,
                    effective_from=rule_row.effective_from,
                    observed_at=rule_row.observed_at,
                )
            )
        return RuntimeConfiguration(
            configuration_id=ConfigurationId(row.id),
            strategy_definition_id=row.strategy_definition_id,
            dataset_id=(
                None
                if effective.historical_dataset_id is None
                else DatasetId(effective.historical_dataset_id)
            ),
            effective=effective,
            execution_assumptions=ExecutionAssumptions(
                fee_rate=effective.execution.fee_rate,
                total_spread_rate=effective.execution.total_spread_rate,
                adverse_slippage_rate=effective.execution.adverse_slippage_rate,
                execution_delay_intervals=(
                    effective.execution.execution_delay_intervals
                ),
            ),
            instrument_rules=tuple(rules),
            checksum=row.configuration_checksum,
        )


class SqlAlchemyBacktestConfigurationRepository(SqlAlchemyConfigurationRepository):
    """Resolve only immutable historical replay configuration."""

    required_mode = OperatingMode.BACKTEST


class SqlAlchemyPaperConfigurationRepository(SqlAlchemyConfigurationRepository):
    """Resolve only immutable current public-data paper configuration."""

    required_mode = OperatingMode.PAPER


BacktestConfigurationError = RuntimeConfigurationError
BacktestRuntimeConfiguration = RuntimeConfiguration


__all__ = [
    "BacktestConfigurationError",
    "BacktestRuntimeConfiguration",
    "RuntimeConfiguration",
    "RuntimeConfigurationError",
    "SqlAlchemyBacktestConfigurationRepository",
    "SqlAlchemyConfigurationRepository",
    "SqlAlchemyPaperConfigurationRepository",
]
