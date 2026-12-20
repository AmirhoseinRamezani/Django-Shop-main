from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import close_old_connections
from django.utils import timezone

from idempotency.exceptions import (
    IdempotencyKeyReuseError,
    IdempotencyLeaseLost,
    InvalidIdempotencyRequest,
)
from idempotency.models import IdempotencyRecord
from idempotency.services import AcquisitionState, IdempotencyService


pytestmark = pytest.mark.django_db(transaction=True)


def _acquire(**overrides):
    values = {
        "scope": "refund.create",
        "idempotency_key": "request-key-001",
        "owner_type": "payment",
        "owner_id": "payment-123",
        "request_fingerprint": "a" * 64,
        "fingerprint_version": 1,
        "lease_ttl": timedelta(minutes=5),
    }
    values.update(overrides)
    return IdempotencyService.acquire(**values)


def test_first_request_acquires_execution_lease():
    result = _acquire()

    assert result.state is AcquisitionState.ACQUIRED
    assert result.acquired is True
    assert result.lease_token is not None
    assert result.lease_expires_at is not None
    record = IdempotencyRecord.objects.get(pk=result.record_id)
    assert record.status == IdempotencyRecord.Status.IN_PROGRESS
    assert record.lease_token == result.lease_token


def test_duplicate_request_reports_in_progress_without_issuing_second_token():
    first = _acquire()
    second = _acquire()

    assert first.state is AcquisitionState.ACQUIRED
    assert second.state is AcquisitionState.IN_PROGRESS
    assert second.lease_token is None
    assert second.record_id == first.record_id
    assert second.lease_expires_at == first.lease_expires_at


@pytest.mark.parametrize("field,value", [("request_fingerprint", "b" * 64), ("fingerprint_version", 2)])
def test_key_reuse_with_different_fingerprint_identity_is_rejected(field, value):
    _acquire()

    with pytest.raises(IdempotencyKeyReuseError):
        _acquire(**{field: value})


def test_succeeded_request_is_replayable_and_never_reacquires_lease():
    acquired = _acquire()
    completed = IdempotencyService.complete_success(
        record_id=acquired.record_id,
        lease_token=acquired.lease_token,
        result_type="refund",
        result_id="refund-987",
    )

    replay = _acquire()

    assert completed.status == IdempotencyRecord.Status.SUCCEEDED
    assert completed.lease_token is None
    assert completed.lease_expires_at is None
    assert replay.state is AcquisitionState.SUCCEEDED
    assert replay.replayable is True
    assert replay.lease_token is None
    assert replay.result_type == "refund"
    assert replay.result_id == "refund-987"


def test_failed_request_is_replayable_with_normalized_failure():
    acquired = _acquire()
    completed = IdempotencyService.complete_failure(
        record_id=acquired.record_id,
        lease_token=acquired.lease_token,
        failure_code="PROVIDER_REJECTED",
        failure_payload={"category": "provider_rejection"},
    )

    replay = _acquire()

    assert completed.status == IdempotencyRecord.Status.FAILED
    assert completed.lease_token is None
    assert completed.lease_expires_at is None
    assert replay.state is AcquisitionState.FAILED
    assert replay.replayable is True
    assert replay.failure_code == "PROVIDER_REJECTED"
    assert replay.failure_payload == {"category": "provider_rejection"}


def test_expired_lease_is_not_taken_over_automatically():
    now = timezone.now()
    with patch("idempotency.services.timezone.now", return_value=now):
        acquired = _acquire(lease_ttl=timedelta(seconds=1))
    with patch("idempotency.services.timezone.now", return_value=now + timedelta(seconds=2)):
        replay = _acquire(lease_ttl=timedelta(seconds=1))

    assert replay.state is AcquisitionState.LEASE_EXPIRED
    assert replay.lease_token is None
    assert IdempotencyRecord.objects.get(pk=acquired.record_id).lease_token == acquired.lease_token


def test_expired_lease_cannot_be_renewed_or_completed():
    now = timezone.now()
    with patch("idempotency.services.timezone.now", return_value=now):
        acquired = _acquire(lease_ttl=timedelta(seconds=1))
    expired_at = now + timedelta(seconds=2)

    with patch("idempotency.services.timezone.now", return_value=expired_at):
        with pytest.raises(IdempotencyLeaseLost):
            IdempotencyService.renew_lease(
                record_id=acquired.record_id,
                lease_token=acquired.lease_token,
                lease_ttl=timedelta(minutes=1),
            )
        with pytest.raises(IdempotencyLeaseLost):
            IdempotencyService.complete_success(
                record_id=acquired.record_id,
                lease_token=acquired.lease_token,
            )


def test_stale_or_unknown_token_cannot_finalize_active_record():
    acquired = _acquire()

    with pytest.raises(IdempotencyLeaseLost):
        IdempotencyService.complete_success(
            record_id=acquired.record_id,
            lease_token=uuid4(),
        )

    record = IdempotencyRecord.objects.get(pk=acquired.record_id)
    assert record.status == IdempotencyRecord.Status.IN_PROGRESS
    assert record.lease_token == acquired.lease_token


def test_lease_can_be_renewed_only_by_current_token():
    acquired = _acquire()
    renewed = IdempotencyService.renew_lease(
        record_id=acquired.record_id,
        lease_token=acquired.lease_token,
        lease_ttl=timedelta(minutes=10),
    )

    assert renewed.lease_expires_at > acquired.lease_expires_at


def test_completion_requires_result_reference_pair():
    acquired = _acquire()

    with pytest.raises(InvalidIdempotencyRequest):
        IdempotencyService.complete_success(
            record_id=acquired.record_id,
            lease_token=acquired.lease_token,
            result_type="refund",
            result_id="",
        )

    assert IdempotencyRecord.objects.get(pk=acquired.record_id).status == IdempotencyRecord.Status.IN_PROGRESS


def test_failure_requires_stable_code_and_object_payload():
    acquired = _acquire()

    with pytest.raises(InvalidIdempotencyRequest):
        IdempotencyService.complete_failure(
            record_id=acquired.record_id,
            lease_token=acquired.lease_token,
            failure_code="",
            failure_payload={},
        )
    with pytest.raises(InvalidIdempotencyRequest):
        IdempotencyService.complete_failure(
            record_id=acquired.record_id,
            lease_token=acquired.lease_token,
            failure_code="FAILED",
            failure_payload=["not", "an", "object"],
        )


def test_concurrent_same_key_has_exactly_one_lease_owner():
    barrier = Barrier(2)

    def worker():
        close_old_connections()
        try:
            barrier.wait(timeout=10)
            result = _acquire()
            return result.state, result.record_id, result.lease_token
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: worker(), range(2)))

    states = sorted(state.value for state, _, _ in results)
    assert states == [AcquisitionState.ACQUIRED.value, AcquisitionState.IN_PROGRESS.value]
    assert len({record_id for _, record_id, _ in results}) == 1
    assert sum(token is not None for _, _, token in results) == 1
    assert IdempotencyRecord.objects.count() == 1
