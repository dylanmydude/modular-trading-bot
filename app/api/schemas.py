"""Closed, size-limited management API request contracts."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.config.models import EffectiveConfiguration, ExactDecimal
from app.domain.models.configuration import OperatingMode
from app.reporting.read_models import ReportFormat

DatasetKey = Annotated[
    str,
    Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$"),
]
Priority = Annotated[int, Field(ge=-100, le=100)]


class ApiRequest(BaseModel):
    """Fail closed on all undocumented input surfaces."""

    model_config = ConfigDict(extra="forbid")


class ConfigurationCreateRequest(ApiRequest):
    configuration: EffectiveConfiguration

    @model_validator(mode="after")
    def supported_mode_only(self) -> Self:
        if self.configuration.mode not in {OperatingMode.BACKTEST, OperatingMode.PAPER}:
            raise ValueError("only backtest or paper configuration is accepted")
        return self


class DatasetImportRequest(ApiRequest):
    dataset_key: DatasetKey
    requested_start: datetime
    requested_end: datetime
    priority: Priority = 0

    @model_validator(mode="after")
    def valid_range(self) -> Self:
        if any(
            timestamp.tzinfo is None or timestamp.utcoffset() != timedelta(0)
            for timestamp in (self.requested_start, self.requested_end)
        ):
            raise ValueError("dataset timestamps must use UTC")
        if self.requested_end <= self.requested_start:
            raise ValueError("dataset end must follow its start")
        if ".." in self.dataset_key:
            raise ValueError("dataset key must not contain path traversal segments")
        return self


class BacktestSubmitRequest(ApiRequest):
    configuration_id: UUID
    opening_quote_balance: ExactDecimal = Field(gt=0)
    priority: Priority = 0


class ReportSubmitRequest(ApiRequest):
    report_format: ReportFormat
    priority: Priority = 0


class PaperSessionCreateRequest(ApiRequest):
    configuration_id: UUID
    opening_quote_balance: ExactDecimal = Field(gt=0)


class PaperSessionStartRequest(ApiRequest):
    priority: Priority = 0


class PaperSessionStopRequest(ApiRequest):
    """Explicit empty stop body rejects every undocumented input."""


class MutationEnvelope(BaseModel):
    """Stable response marker for created or replayed logical resources."""

    model_config = ConfigDict(extra="forbid")

    resource: dict[str, object]
    replayed: bool


class ReconciliationTriggerRequest(ApiRequest):
    repair_safe_projections: bool = False


class KillActivationRequest(ApiRequest):
    reason_code: Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[A-Z][A-Z0-9_]*$")]
    reason: Annotated[str, Field(min_length=1, max_length=500)]


class KillActionRequest(ApiRequest):
    reason: Annotated[str, Field(min_length=1, max_length=500)]


__all__ = [
    "BacktestSubmitRequest",
    "ConfigurationCreateRequest",
    "DatasetImportRequest",
    "KillActionRequest",
    "KillActivationRequest",
    "MutationEnvelope",
    "PaperSessionCreateRequest",
    "PaperSessionStartRequest",
    "PaperSessionStopRequest",
    "ReconciliationTriggerRequest",
    "ReportSubmitRequest",
]
