"""Shared SQLAlchemy declarative metadata."""

from sqlalchemy import MetaData
from sqlalchemy.orm import DeclarativeBase

from app.infrastructure.database.naming import NAMING_CONVENTION


class Base(DeclarativeBase):
    """Base class for infrastructure-only persistence mappings."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)
