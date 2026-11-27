"""Fixed PostgreSQL type policy for version-one persistence."""

from decimal import Decimal
from typing import Final
from uuid import UUID

from sqlalchemy import DateTime, LargeBinary, Numeric, Uuid

UUID_TYPE: Final[Uuid[UUID]] = Uuid(as_uuid=True)
TIMESTAMPTZ: Final[DateTime] = DateTime(timezone=True)
TRADING_NUMERIC: Final[Numeric[Decimal]] = Numeric(38, 18)
RATE_NUMERIC: Final[Numeric[Decimal]] = Numeric(20, 12)
SHA256_BYTES: Final[LargeBinary] = LargeBinary()
