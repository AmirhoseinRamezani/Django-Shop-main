from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from idempotency.models import IdempotencyRecord


pytestmark = pytest.mark.django_db


def _valid_record_data(**overrides):
    data = {
        "scope": "refund.create",
        "idempotency_key": "request-key-001",
        "owner_type": "payment",
        "owner_id": "payment-123",
        "request_fingerprint": "a" * 64,
        "fingerprint_version": 1,
        "status": IdempotencyRecord.Status.IN_PROGRESS,
        "lease_expires_at": timezone.now() + timedelta(minutes=5),
        "lease_token": uuid4(),
        "completed_at": None,
        "result_type": "",
        "result_id": "",
        "failure_code": "",
        "failure_payload": {},
    }
    data.update(overrides)
    return data


def _create_record(**overrides):
    return IdempotencyRecord.objects.create(**_valid_record_data(**overrides))


class TestIdempotencyRecordCreation:
    def test_creates_in_progress_record_with_active_lease(self):
        record = _create_record()

        assert record.pk is not None
        assert record.status == IdempotencyRecord.Status.IN_PROGRESS
        assert record.lease_expires_at is not None
        assert record.lease_token is not None
        assert record.completed_at is None

    def test_creates_succeeded_record(self):
        completed_at = timezone.now()
        record = _create_record(
            status=IdempotencyRecord.Status.SUCCEEDED,
            lease_expires_at=None,
            lease_token=None,
            completed_at=completed_at,
        )

        assert record.status == IdempotencyRecord.Status.SUCCEEDED
        assert record.completed_at == completed_at
        assert record.lease_expires_at is None
        assert record.lease_token is None

    def test_creates_failed_record_with_normalized_failure(self):
        completed_at = timezone.now()
        record = _create_record(
            status=IdempotencyRecord.Status.FAILED,
            lease_expires_at=None,
            lease_token=None,
            completed_at=completed_at,
            failure_code="PROVIDER_REJECTED",
            failure_payload={"category": "provider_rejection"},
        )

        assert record.status == IdempotencyRecord.Status.FAILED
        assert record.failure_code == "PROVIDER_REJECTED"
        assert record.failure_payload == {"category": "provider_rejection"}
        assert record.completed_at == completed_at


class TestIdempotencyRecordIdentityConstraints:
    def test_rejects_duplicate_scoped_owner_key(self):
        _create_record()

        with pytest.raises(IntegrityError), transaction.atomic():
            _create_record()

    def test_allows_same_key_for_different_owner(self):
        first = _create_record()
        second = _create_record(owner_id="payment-456")

        assert first.idempotency_key == second.idempotency_key
        assert first.owner_id != second.owner_id

    def test_allows_same_key_for_different_scope(self):
        first = _create_record()
        second = _create_record(scope="payment.initiate")

        assert first.idempotency_key == second.idempotency_key
        assert first.scope != second.scope

    @pytest.mark.parametrize("field", ["owner_type", "owner_id"])
    def test_database_rejects_empty_owner_identity(self, field):
        with pytest.raises(IntegrityError), transaction.atomic():
            _create_record(**{field: ""})


class TestIdempotencyRecordLifecycleConstraints:
    def test_database_rejects_in_progress_without_lease_token(self):
        with pytest.raises(IntegrityError), transaction.atomic():
            _create_record(lease_token=None)

    def test_database_rejects_succeeded_without_completion_timestamp(self):
        with pytest.raises(IntegrityError), transaction.atomic():
            _create_record(
                status=IdempotencyRecord.Status.SUCCEEDED,
                lease_expires_at=None,
                lease_token=None,
                completed_at=None,
            )

    def test_database_rejects_failed_without_failure_code(self):
        with pytest.raises(IntegrityError), transaction.atomic():
            _create_record(
                status=IdempotencyRecord.Status.FAILED,
                lease_expires_at=None,
                lease_token=None,
                completed_at=timezone.now(),
                failure_code="",
            )

    @pytest.mark.parametrize(
        ("result_type", "result_id"),
        [("payment", ""), ("", "payment-123")],
    )
    def test_database_rejects_unpaired_result_reference(self, result_type, result_id):
        with pytest.raises(IntegrityError), transaction.atomic():
            _create_record(result_type=result_type, result_id=result_id)


class TestIdempotencyRecordFingerprintConstraints:
    def test_database_rejects_fingerprint_with_invalid_length(self):
        with pytest.raises(IntegrityError), transaction.atomic():
            _create_record(request_fingerprint="a" * 63)

    def test_database_rejects_non_positive_fingerprint_version(self):
        with pytest.raises(IntegrityError), transaction.atomic():
            _create_record(fingerprint_version=0)
