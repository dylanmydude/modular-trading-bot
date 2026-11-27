"""Process settings excluded from immutable trading configuration snapshots."""

from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Safe local application and database process settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    app_env: Literal["development", "test"] = Field(
        default="development",
        validation_alias="APP_ENV",
    )
    database_url: SecretStr = Field(
        default=SecretStr(
            "postgresql+psycopg://trading_app:local-app-only@postgres:5432/trading_bot"
        ),
        validation_alias="DATABASE_URL",
    )
    management_read_token: SecretStr | None = Field(
        default=None,
        validation_alias="MANAGEMENT_READ_TOKEN",
    )
    management_operator_token: SecretStr | None = Field(
        default=None,
        validation_alias="MANAGEMENT_OPERATOR_TOKEN",
    )
    management_read_actor: str = Field(
        default="management-reader",
        min_length=1,
        max_length=100,
        validation_alias="MANAGEMENT_READ_ACTOR",
    )
    management_operator_actor: str = Field(
        default="management-operator",
        min_length=1,
        max_length=100,
        validation_alias="MANAGEMENT_OPERATOR_ACTOR",
    )
