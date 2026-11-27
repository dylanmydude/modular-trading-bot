"""Transaction-owning paper-session lifecycle application service."""

from datetime import datetime

from app.domain.value_objects.identifiers import ConfigurationId, SessionId
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.repositories.backtesting.configuration import (
    RuntimeConfiguration,
    SqlAlchemyPaperConfigurationRepository,
)
from app.infrastructure.repositories.paper_sessions import (
    PaperSessionRecord,
    SqlAlchemyPaperSessionRepository,
)


class PaperSessionService:
    """Read and advance an explicitly managed paper-session lifecycle."""

    def __init__(self, session_factory: SessionFactory) -> None:
        self._session_factory = session_factory

    def get(self, session_id: SessionId) -> PaperSessionRecord:
        with self._session_factory() as session:
            return SqlAlchemyPaperSessionRepository(session).get(session_id)

    def runtime_configuration(self, session_id: SessionId) -> RuntimeConfiguration:
        with self._session_factory() as session:
            record = SqlAlchemyPaperSessionRepository(session).get(session_id)
            return SqlAlchemyPaperConfigurationRepository(session).get(
                ConfigurationId(record.configuration_id.value)
            )

    def mark_running(
        self, session_id: SessionId, *, started_at: datetime
    ) -> PaperSessionRecord:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyPaperSessionRepository(session).mark_running(
                session_id,
                started_at=started_at,
            )

    def mark_stopped(
        self, session_id: SessionId, *, stopped_at: datetime
    ) -> PaperSessionRecord:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyPaperSessionRepository(session).mark_stopped(
                session_id,
                stopped_at=stopped_at,
            )

    def mark_paused(
        self, session_id: SessionId, *, paused_at: datetime
    ) -> PaperSessionRecord:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyPaperSessionRepository(session).mark_paused(
                session_id,
                paused_at=paused_at,
            )

    def set_poll_after(
        self,
        session_id: SessionId,
        *,
        poll_after: datetime,
        updated_at: datetime,
    ) -> PaperSessionRecord:
        with self._session_factory() as session, session.begin():
            return SqlAlchemyPaperSessionRepository(session).set_poll_after(
                session_id,
                poll_after=poll_after,
                updated_at=updated_at,
            )


__all__ = ["PaperSessionService"]
