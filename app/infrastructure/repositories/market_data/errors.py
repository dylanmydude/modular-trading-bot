"""Stable persistence failures for historical market-data workflows."""


class MarketDataPersistenceError(RuntimeError):
    """Base class for sanitised market-data persistence failures."""


class InstrumentNotFoundError(MarketDataPersistenceError):
    """A fixed version-one instrument seed is missing or inactive."""


class ImmutableRecordConflictError(MarketDataPersistenceError):
    """An idempotency key exists with different immutable facts."""


class DatasetStateError(MarketDataPersistenceError):
    """A dataset transition is not valid from its current state."""


class CheckpointConflictError(MarketDataPersistenceError):
    """The locked import cursor no longer matches the fetched page."""
