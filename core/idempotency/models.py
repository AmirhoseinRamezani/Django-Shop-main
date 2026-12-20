from __future__ import annotations

from django.db import models
from django.db.models import Q
from django.db.models.functions import Length
from django.db.models.lookups import Exact


class IdempotencyRecord(models.Model):
    """Durable, domain-agnostic identity and execution lease for one request.

    Owner and result references are intentionally logical references rather
    than foreign keys. The application service owns fingerprint generation,
    execution, lease renewal/recovery, and result resolution.
    """

    class Status(models.TextChoices):
        IN_PROGRESS = "IN_PROGRESS", "In progress"
        SUCCEEDED = "SUCCEEDED", "Succeeded"
        FAILED = "FAILED", "Failed"

    scope = models.CharField(max_length=100)
    idempotency_key = models.CharField(max_length=128)
    owner_type = models.CharField(max_length=64)
    owner_id = models.CharField(max_length=128)

    request_fingerprint = models.CharField(max_length=64)
    fingerprint_version = models.PositiveSmallIntegerField()

    status = models.CharField(max_length=16, choices=Status.choices)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    lease_token = models.UUIDField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    result_type = models.CharField(max_length=64, blank=True, default="")
    result_id = models.CharField(max_length=128, blank=True, default="")

    failure_code = models.CharField(max_length=64, blank=True, default="")
    failure_payload = models.JSONField(
        default=dict,
        blank=True,
        help_text="Normalized, non-sensitive failure data only; never raw exceptions or gateway payloads.",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("scope", "owner_type", "owner_id", "idempotency_key"),
                name="idem_scope_owner_key_uniq",
            ),
            models.CheckConstraint(
                condition=~Q(owner_type="") & ~Q(owner_id=""),
                name="idem_owner_identity_required",
            ),
            models.CheckConstraint(
                condition=Exact(Length("request_fingerprint"), 64),
                name="idem_fingerprint_length_64",
            ),
            models.CheckConstraint(
                condition=Q(fingerprint_version__gt=0),
                name="idem_fingerprint_version_pos",
            ),
            models.CheckConstraint(
                condition=(
                    Q(
                        status="IN_PROGRESS",
                        lease_expires_at__isnull=False,
                        lease_token__isnull=False,
                        completed_at__isnull=True,
                        failure_code="",
                    )
                    | Q(
                        status="SUCCEEDED",
                        lease_expires_at__isnull=True,
                        lease_token__isnull=True,
                        completed_at__isnull=False,
                        failure_code="",
                    )
                    | (
                        Q(
                            status="FAILED",
                            lease_expires_at__isnull=True,
                            lease_token__isnull=True,
                            completed_at__isnull=False,
                        )
                        & ~Q(failure_code="")
                    )
                ),
                name="idem_lifecycle_consistent",
            ),
            models.CheckConstraint(
                condition=(
                    Q(result_type="", result_id="")
                    | (~Q(result_type="") & ~Q(result_id=""))
                ),
                name="idem_result_reference_paired",
            ),
        ]
        indexes = [
            models.Index(
                fields=("status", "lease_expires_at"),
                name="idem_status_lease_idx",
            ),
            models.Index(
                fields=("owner_type", "owner_id"),
                name="idem_owner_lookup_idx",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"{self.scope}:{self.owner_type}:{self.owner_id}:"
            f"{self.idempotency_key}"
        )
