"""Tests for non-behavioural intent and lifecycle contracts."""

from dataclasses import fields

from app.domain.models.intents import ApprovedTradeIntent, ProposedTradeIntent
from app.domain.models.state import JobStatus, ProcessingPhase


def test_strategy_proposal_has_no_authoritative_quantity() -> None:
    """Only the risk-approved type owns executable quantity."""
    proposed_fields = {field.name for field in fields(ProposedTradeIntent)}
    approved_fields = {field.name for field in fields(ApprovedTradeIntent)}

    assert "quantity" not in proposed_fields
    assert "approved_quantity" not in proposed_fields
    assert "approved_quantity" in approved_fields


def test_close_open_and_job_lifecycle_states_are_explicit() -> None:
    """Processing phases and worker states have stable machine-readable values."""
    assert tuple(ProcessingPhase) == (ProcessingPhase.CLOSE, ProcessingPhase.OPEN)
    assert {status.value for status in JobStatus} == {
        "queued",
        "claimed",
        "running",
        "completed",
        "failed",
        "cancelled",
    }
