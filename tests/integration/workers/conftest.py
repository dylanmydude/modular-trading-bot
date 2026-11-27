"""Isolated PostgreSQL harness for Phase 13 worker tests."""

import os
from collections.abc import Iterator
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from app.infrastructure.database.mappings.contexts_jobs import JobAttemptRow, JobRow
from app.infrastructure.database.session import SessionFactory
from app.infrastructure.services.jobs import JobQueueService


@dataclass(slots=True)
class WorkerRepositoryHarness:
    session_factory: SessionFactory
    jobs: JobQueueService
    key_prefix: str
    tracked_job_ids: set[UUID]

    def key(self, suffix: str) -> str:
        return f"{self.key_prefix}:{suffix}"

    def track(self, job_id: UUID) -> None:
        self.tracked_job_ids.add(job_id)


@pytest.fixture
def worker_repository_harness() -> Iterator[WorkerRepositoryHarness]:
    engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True)
    factory: SessionFactory = sessionmaker(
        bind=engine,
        class_=Session,
        autoflush=False,
        expire_on_commit=False,
    )
    key_prefix = f"phase13-test:{uuid4()}"
    harness = WorkerRepositoryHarness(
        session_factory=factory,
        jobs=JobQueueService(factory),
        key_prefix=key_prefix,
        tracked_job_ids=set(),
    )
    try:
        yield harness
    finally:
        with engine.begin() as connection:
            job_ids = select(JobRow.id).where(
                JobRow.unique_job_key.like(f"{key_prefix}%")
                | JobRow.id.in_(harness.tracked_job_ids)
            )
            connection.execute(
                delete(JobAttemptRow).where(JobAttemptRow.job_id.in_(job_ids))
            )
            connection.execute(
                delete(JobRow).where(
                    JobRow.unique_job_key.like(f"{key_prefix}%")
                    | JobRow.id.in_(harness.tracked_job_ids)
                )
            )
        engine.dispose()
