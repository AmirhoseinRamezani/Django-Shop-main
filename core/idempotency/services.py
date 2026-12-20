from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import UUID, uuid4

from django.utils import timezone

from idempotency.exceptions import (
    IdempotencyKeyReuseError,
    IdempotencyLeaseLost,
    IdempotencyRecordNotFound,
    InvalidIdempotencyRequest,
)
from idempotency.models import IdempotencyRecord


class AcquisitionState(StrEnum):
    ACQUIRED = "ACQUIRED"
    IN_PROGRESS = "IN_PROGRESS"
    LEASE_EXPIRED = "LEASE_EXPIRED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class Acquisition:
    state: AcquisitionState
    record_id: int
    lease_token: UUID | None = None
    lease_expires_at: datetime | None = None
    result_type: str = ""
    result_id: str = ""
    failure_code: str = ""
    failure_payload: dict | None = None
    completed_at: datetime | None = None

    @property
    def acquired(self) -> bool:
        return self.state is AcquisitionState.ACQUIRED

    @property
    def replayable(self) -> bool:
        return self.state in {
            AcquisitionState.SUCCEEDED,
            AcquisitionState.FAILED,
        }


class IdempotencyService:
    """Atomic claim and fenced lifecycle transitions for idempotent requests.

    This service deliberately does not execute business callbacks, calculate
    fingerprints, resolve logical result references, or take over expired
    leases. Those policies belong to their respective application workflows.
    """

    @classmethod
    def acquire(
        cls,
        *,
        scope: str,
        idempotency_key: str,
        owner_type: str,
        owner_id: str,
        request_fingerprint: str,
        fingerprint_version: int,
        lease_ttl: timedelta,
    ) -> Acquisition:
        cls._validate_identity(
            scope=scope,
            idempotency_key=idempotency_key,
            owner_type=owner_type,
            owner_id=owner_id,
            request_fingerprint=request_fingerprint,
            fingerprint_version=fingerprint_version,
            lease_ttl=lease_ttl,
        )
        current_time = timezone.now()

        lease_token = uuid4()
        identity = {
            "scope": scope,
            "owner_type": owner_type,
            "owner_id": owner_id,
            "idempotency_key": idempotency_key,
        }
        defaults = {
            "request_fingerprint": request_fingerprint,
            "fingerprint_version": fingerprint_version,
            "status": IdempotencyRecord.Status.IN_PROGRESS,
            "lease_expires_at": current_time + lease_ttl,
            "lease_token": lease_token,
        }

        # QuerySet.get_or_create uses a savepoint around INSERT and relies on
        # the database unique constraint to arbitrate concurrent claimants.
        record, created = IdempotencyRecord.objects.get_or_create(
            **identity,
            defaults=defaults,
        )
        if created:
            return Acquisition(
                state=AcquisitionState.ACQUIRED,
                record_id=record.pk,
                lease_token=lease_token,
                lease_expires_at=record.lease_expires_at,
            )

        if (
            record.request_fingerprint != request_fingerprint
            or record.fingerprint_version != fingerprint_version
        ):
            raise IdempotencyKeyReuseError(
                "The idempotency key is already bound to a different request fingerprint."
            )

        if record.status == IdempotencyRecord.Status.SUCCEEDED:
            state = AcquisitionState.SUCCEEDED
        elif record.status == IdempotencyRecord.Status.FAILED:
            state = AcquisitionState.FAILED
        elif record.lease_expires_at <= current_time:
            # Expiry is not proof that the previous side effect did not happen.
            # Never replace the fencing token or silently re-execute here.
            state = AcquisitionState.LEASE_EXPIRED
        else:
            state = AcquisitionState.IN_PROGRESS

        return Acquisition(
            state=state,
            record_id=record.pk,
            lease_expires_at=record.lease_expires_at,
            result_type=record.result_type,
            result_id=record.result_id,
            failure_code=record.failure_code,
            failure_payload=record.failure_payload,
            completed_at=record.completed_at,
        )

    @classmethod
    def renew_lease(
        cls,
        *,
        record_id: int,
        lease_token: UUID,
        lease_ttl: timedelta,
    ) -> IdempotencyRecord:
        cls._validate_lease(lease_token=lease_token, lease_ttl=lease_ttl)
        current_time = timezone.now()

        updated = IdempotencyRecord.objects.filter(
            pk=record_id,
            status=IdempotencyRecord.Status.IN_PROGRESS,
            lease_token=lease_token,
            lease_expires_at__gt=current_time,
        ).update(
            lease_expires_at=current_time + lease_ttl,
            updated_at=current_time,
        )
        if not updated:
            cls._raise_lease_lost(record_id)
        return cls._get_record(record_id)

    @classmethod
    def complete_success(
        cls,
        *,
        record_id: int,
        lease_token: UUID,
        result_type: str = "",
        result_id: str = "",
    ) -> IdempotencyRecord:
        cls._validate_lease_token(lease_token)
        cls._validate_result_reference(result_type=result_type, result_id=result_id)
        current_time = timezone.now()

        updated = IdempotencyRecord.objects.filter(
            pk=record_id,
            status=IdempotencyRecord.Status.IN_PROGRESS,
            lease_token=lease_token,
            lease_expires_at__gt=current_time,
        ).update(
            status=IdempotencyRecord.Status.SUCCEEDED,
            lease_expires_at=None,
            lease_token=None,
            completed_at=current_time,
            result_type=result_type,
            result_id=result_id,
            failure_code="",
            failure_payload={},
            updated_at=current_time,
        )
        if not updated:
            cls._raise_lease_lost(record_id)
        return cls._get_record(record_id)

    @classmethod
    def complete_failure(
        cls,
        *,
        record_id: int,
        lease_token: UUID,
        failure_code: str,
        failure_payload: dict,
    ) -> IdempotencyRecord:
        cls._validate_lease_token(lease_token)
        if not isinstance(failure_code, str) or not failure_code.strip():
            raise InvalidIdempotencyRequest("failure_code must be a non-empty string")
        if failure_code != failure_code.strip():
            raise InvalidIdempotencyRequest("failure_code must not contain surrounding whitespace")
        if len(failure_code) > 64:
            raise InvalidIdempotencyRequest("failure_code exceeds 64 characters")
        # Callers must pass normalized, non-sensitive data; never pass raw
        # exceptions, stack traces, credentials, or provider response bodies.
        if not isinstance(failure_payload, dict):
            raise InvalidIdempotencyRequest("failure_payload must be a JSON object")
        current_time = timezone.now()

        updated = IdempotencyRecord.objects.filter(
            pk=record_id,
            status=IdempotencyRecord.Status.IN_PROGRESS,
            lease_token=lease_token,
            lease_expires_at__gt=current_time,
        ).update(
            status=IdempotencyRecord.Status.FAILED,
            lease_expires_at=None,
            lease_token=None,
            completed_at=current_time,
            result_type="",
            result_id="",
            failure_code=failure_code,
            failure_payload=failure_payload,
            updated_at=current_time,
        )
        if not updated:
            cls._raise_lease_lost(record_id)
        return cls._get_record(record_id)

    @staticmethod
    def _validate_identity(
        *,
        scope: str,
        idempotency_key: str,
        owner_type: str,
        owner_id: str,
        request_fingerprint: str,
        fingerprint_version: int,
        lease_ttl: timedelta,
    ) -> None:
        values = (
            ("scope", scope, 100),
            ("idempotency_key", idempotency_key, 128),
            ("owner_type", owner_type, 64),
            ("owner_id", owner_id, 128),
        )
        for name, value, max_length in values:
            if not isinstance(value, str) or not value.strip():
                raise InvalidIdempotencyRequest(f"{name} must be a non-empty string")
            if value != value.strip():
                raise InvalidIdempotencyRequest(f"{name} must not contain surrounding whitespace")
            if len(value) > max_length:
                raise InvalidIdempotencyRequest(f"{name} exceeds {max_length} characters")
        if not isinstance(request_fingerprint, str) or len(request_fingerprint) != 64:
            raise InvalidIdempotencyRequest("request_fingerprint must contain exactly 64 characters")
        if (
            not isinstance(fingerprint_version, int)
            or isinstance(fingerprint_version, bool)
            or not 0 < fingerprint_version <= 32767
        ):
            raise InvalidIdempotencyRequest("fingerprint_version must be between 1 and 32767")
        if not isinstance(lease_ttl, timedelta) or lease_ttl <= timedelta(0):
            raise InvalidIdempotencyRequest("lease_ttl must be a positive timedelta")

    @staticmethod
    def _validate_lease(*, lease_token: UUID, lease_ttl: timedelta) -> None:
        IdempotencyService._validate_lease_token(lease_token)
        if not isinstance(lease_ttl, timedelta) or lease_ttl <= timedelta(0):
            raise InvalidIdempotencyRequest("lease_ttl must be a positive timedelta")

    @staticmethod
    def _validate_lease_token(lease_token: UUID) -> None:
        if not isinstance(lease_token, UUID):
            raise InvalidIdempotencyRequest("lease_token must be a UUID")

    @staticmethod
    def _validate_result_reference(*, result_type: str, result_id: str) -> None:
        if not isinstance(result_type, str) or not isinstance(result_id, str):
            raise InvalidIdempotencyRequest("result_type and result_id must be strings")
        if bool(result_type) != bool(result_id):
            raise InvalidIdempotencyRequest("result_type and result_id must be populated together")
        if len(result_type) > 64 or len(result_id) > 128:
            raise InvalidIdempotencyRequest("result reference exceeds the model field length")

    @staticmethod
    def _get_record(record_id: int) -> IdempotencyRecord:
        try:
            return IdempotencyRecord.objects.get(pk=record_id)
        except IdempotencyRecord.DoesNotExist as exc:
            raise IdempotencyRecordNotFound from exc

    @classmethod
    def _raise_lease_lost(cls, record_id: int) -> None:
        if not IdempotencyRecord.objects.filter(pk=record_id).exists():
            raise IdempotencyRecordNotFound
        raise IdempotencyLeaseLost(
            "The execution lease is expired, replaced, or no longer active."
        )
