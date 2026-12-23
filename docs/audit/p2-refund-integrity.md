# P2 — Refund Financial Integrity Audit

**Baseline:** `685c5e8b065e69c78dc1934ddda43b2e008bbfe0`
**Audit source:** user-supplied documentation archive plus committed source/test
changes through the baseline above
**Audit mode:** source, test, commit, and user-reported PostgreSQL test-result review
**Status:** **CLOSED — P2 acceptance criteria satisfied**
**Production changes:** none
**Tests added:** `tests/concurrency/test_refund_pending_capacity.py` and
`tests/concurrency/test_refund_order_finalization.py`
**Schema/migration changes:** none
**Full-suite evidence:** user-reported `1056 passed in 1673.20s (0:27:53)`

> Line references below are relative to `core/`. They were read from the supplied
> source snapshot. The archive does not contain `.git`, Docker Compose files,
> project-level pytest configuration, or a live PostgreSQL catalog; those items
> are not represented as independently verified facts.

## 1. Executive finding

No reproducible production defect was established in the inspected refund path.
The financial capacity decision is serialized by the canonical Order then
Payment row locks. The reservation query counts both `PENDING` and `SUCCESS`,
while successful financial completion is computed from persisted `SUCCESS`
Refund rows only. Gateway execution and provider inquiry occur after the
reservation/reconciliation transaction has exited.

The initial test-evidence gaps have been closed:
1. R-5: concurrent complementary partial refunds now prove exact cumulative
   finalization and exactly one REFUNDED OrderEvent plus matching OutboxEvent.
2. R-6: committed PostgreSQL concurrency tests cover unknown Gateway outcomes,
   pending-capacity reservation, inert same-key replay, exact remaining
   capacity, and rejection beyond that capacity.

No production-code, schema, migration, lock-order, Gateway contract, or refund
idempotency change was required. The proposed Refund-versus-cancellation race
was evaluated as supplemental R-16 and classified NOT APPLICABLE under the
current Order transition policy; see §5.

## 2. Cross-layer review (A–J)

### A. Repository and build layer

The user's terminal evidence identifies branch `payment`, clean working
tree, `git diff --check` clean, and HEAD
`685c5e8b065e69c78dc1934ddda43b2e008bbfe0` (also reported as
`origin/payment`). The user supplied a full-suite result of
`1056 passed in 1673.20s (0:27:53)`. The preceding focused regression run
reported `17 passed in 53.72s` across refund concurrency and Order consistency
tests. These are user-reported executions; this audit does not claim to have
executed Docker or pytest independently. The documentation archive does not
include `.git`, Compose configuration, Dockerfiles, or root build
configuration, so those runtime details cannot be independently revalidated
from the archive.

The project handoff specifies `--reuse-db` and forbids `--create-db` because
the migrator role has `NOCREATEDB`; no proposed P2 test or documentation change
requires database creation or schema changes.

### B. Database layer

Refund-level database constraints are defined in `payment/models/refund.py`:

- `refund_amount_positive` (lines 254–257)
- `refund_currency_required` (259–262)
- `refund_v1_currency_irr` (268–271)
- `refund_idempotency_key_required` (277–280)
- `refund_finished_state_valid` (292–308)
- `refund_finish_after_request` (310–317)
- `refund_success_requires_gateway_identity` (323–332)
- `refund_success_no_failure_reason` (334–341)
- `refund_failed_requires_failure_reason` (347–354)
- partial unique `(payment, gateway_reference)`:
  `refund_payment_gateway_ref_uniq` (362–369)
- partial unique `(payment, gateway_transaction_id)`:
  `refund_payment_gateway_tx_uniq` (371–378)
- `idempotency_key` is globally unique at the field level (106–112).

Refund capacity is an aggregate across rows and is **not** enforced by a
row-local CHECK constraint. Its authoritative serialization point is the
Payment row lock, followed by the aggregate query (see §3 and R-1–R-3).

Other relevant database protections visible in the source:

- `payment_one_success_per_order` is introduced by
  `payment/migrations/0009_payment_one_success_per_order.py`; this is a
  Payment Policy A guard and is out of scope for P2.
- Order paid-date consistency is declared by `order/models.py:389–420`
  (`order_paid_date_consistent`).
- PostgreSQL financial snapshot triggers are installed in
  `payment/migrations/0005_order_payment_financial_snapshot_guards.py:4–125`.
  The migration validates existing data before installing them
  (`145–185`); it fails closed rather than repairing legacy rows.
- GatewayLog ownership is `PaymentAttempt XOR Refund`, documented in
  `payment/models/gateway_log.py:19–67` and enforced by model constraints
  at `314` onward.

The archive cannot prove the live catalog's installed constraints/triggers or
the runtime/migrator grants; the J-03 test source is present, but execution
evidence is supplied separately by the user.

### C. Django model layer

`Refund` owns immutable request/financial identity and the closed refund
lifecycle (`payment/models/refund.py:26–64, 406` onward). Its domain transitions
and terminal evidence guards are exercised in
`tests/payment/models/test_refund.py`. `PaymentModel.refund()` only records
the aggregate fully-refunded fact (`payment/models/payment.py:234–241`);
`OrderModel.can_refund()` restricts refundable commercial states to
`PAID`, `PROCESSING`, and `RETURNED` (`order/models.py:501–506`).

`OrderModel.save()` prevents bypassing `OrderStateMachine` for status changes
(`order/models.py:422–467`). PaymentAttempt is treated as execution evidence;
RefundService locks the latest successful attempt when creating a refund
(`payment/services/refund.py:215–225`).

### D. Repository layer

`RefundRepository` explicitly leaves transaction ownership to the service
and identifies Payment as the aggregate synchronization point
(`payment/repositories/refund_repository.py:50–64`). Its lock methods use
`select_for_update()` (`208–242`, `302–325`, `356–371`). Capacity is calculated
by `reserved_amount_for_payment()` from `PENDING + SUCCESS` rows
(`581–614`); the successful-only aggregate is separate
(`541–578`). `PaymentRepository.get_for_update()` is used by the service
before aggregate authorization.

### E. Application service layer

The refund call graph and transaction boundaries are documented in §3.
`reconcile_pending_refund()` performs provider inquiry only; it does not
re-execute the refund endpoint (`payment/services/refund.py:457–583`).
Payment verification and callback workflows remain separate and are guarded
against refund initiation by the concurrency tests cited under R-14.
No change to those workflows is proposed.

### F. Policy layer

`OrderPolicy.authorize_refund_actor()` enforces staff authorization and
`can_refund_order()` enforces the commercial Order lifecycle
(`order/policies.py:42–71`). `PaymentPolicy.can_refund()` requires a successful,
consumed, not-yet-refunded Payment (`payment/policies.py:418–467`). These
policies authorize eligibility; reservation, locking, gateway execution, and
financial finalization remain in RefundService.

### G. Event and outbox layer

`OrderStateMachine.transition()` locks the Order and validates the transition
matrix (`order/services/state_machine.py:57–123`). A `REFUNDED` transition is
restricted to the RefundService capability (`97–114`), and the event is
recorded as part of the transition (`181–189`). `record_order_event()` writes
the OrderEvent and OutboxEvent in the caller's transaction
(`order/services/events.py:8–38`). Existing tests assert event/outbox atomicity
and idempotent finalization.

### H. Concurrency layer

The concurrency helper is `tests/concurrency/_helpers.py::run_concurrently`
(lines 11–94). Each worker uses an independent thread-local connection,
closes it in `finally`, signals completion only after cleanup, and the main
thread waits and joins before returning. Existing refund concurrency tests
are in `tests/concurrency/test_refund.py`; callback/direct-verification races
are in `tests/concurrency/test_refund_payment_race.py`.

New multi-thread tests must use `run_concurrently` and assert persisted final
database state. No new worker-thread harness is required.

### I. Security layer

`tests/security/test_postgres_runtime_privileges.py` contains direct
PostgreSQL privilege checks and uses the runtime secret/role environment
(`21–54`). `GatewayLog` documents sanitized evidence and explicitly assigns
sanitization to the adapter before persistence (`payment/models/gateway_log.py:
43–67, 165–175`). P2 does not change permissions, gateway logging, or secrets
handling. The ZIP cannot establish the current live role grants or Compose
environment; no such change is proposed.

### J. Test harness layer

`tests/conftest.py` and the test source are included. The archive does not
include root pytest configuration, Django settings, or Compose service
definitions, so environment variables, service roles, and bootstrap ownership
cannot be re-derived here. The user's observed full-suite run is the validation
evidence for this baseline. Continue to use `--reuse-db`; do not use
`--create-db`.

## 3. RefundService source-grounded call graph

### 3.1 `RefundService.refund()`

`payment/services/refund.py:118–380`

1. Normalize amount and idempotency key; validate internal operation type
   (`142–156`).
2. Begin a short transaction; read the Payment identity, lock Order, then lock
   Payment (`158–181`).
3. Authorize actor and validate immutable Order/Payment financial snapshot
   (`172–181`).
4. Resolve legacy Refund by global idempotency key before kernel acquisition;
   validate immutable request identity and return existing operation on replay
   (`183–198`).
5. Validate Order and Payment eligibility, lock latest successful Attempt, and
   calculate reserved capacity (`200–243`).
6. Acquire the refund kernel claim; resolve `SUCCEEDED`, reject `FAILED`, and
   fail closed for unresolved `IN_PROGRESS`/`LEASE_EXPIRED` (`245–276`).
7. Create and persist a `PENDING` Refund and complete the kernel claim in the
   same transaction (`278–313`).
8. Exit the transaction, then call `GatewayService.refund()` (`315–333`).
9. Confirmed rejection goes to `_finalize_failure()`; unknown outcome or
   untrusted success identity goes to `_record_pending_gateway_evidence()`;
   trusted success goes to `_finalize_success()` (`335–380`).

### 3.2 `RefundService.refund_order()`

`payment/services/refund.py:383–455`

1. Lock Order, authorize staff, lock Payment, and validate ownership/snapshot
   (`399–419`).
2. Resolve a legacy key replay before recalculating amount (`421–437`).
3. Calculate `Payment.amount - PENDING/SUCCESS reservations` while the
   Order→Payment locks are held (`439–446`).
4. Exit the adapter transaction and delegate to `refund()` with
   `_operation_type="full"` (`448–455`). The delegated service re-locks and
   revalidates capacity before reserving, so a competing refund cannot cause
   over-reservation in the gap between the adapter and delegate transactions.

### 3.3 `RefundService.reconcile_pending_refund()`

`payment/services/refund.py:457–583`

1. Read Refund/Payment references without locks to discover immutable ownership.
2. Lock Order → Payment → successful Attempt → Refund (`473–504`).
3. Commit before calling `GatewayService.inquire_refund()` (`506–519`).
4. Validate inquiry provider/financial identity; map PENDING to evidence-only,
   definitive FAILED to `_finalize_failure()`, and trusted SUCCESS to
   `_finalize_success()` (`521–583`).
5. This path is inquiry/reconciliation, not a second refund execution.

### 3.4 `_finalize_success()`

`payment/services/refund.py:585–669`

1. Lock Order → Payment → exact Refund (`598–610`).
2. Verify ownership and apply trusted gateway success evidence (`612` onward).
3. Persist Refund SUCCESS, aggregate persisted successful refunds, and validate
   the total against Payment amount (`645–656`).
4. Synchronize `Payment.is_refunded`; only when the exact total equals
   `Payment.amount` transition Order to REFUNDED (`658–668`).

### 3.5 `_finalize_failure()`

`payment/services/refund.py:671–712`

Locks Order → Payment → Refund, returns if already terminal, then marks and
persists FAILED (`682–712`). Its callers are definitive negative gateway
results or definitive negative inquiry evidence; transport/unknown outcomes
do not call this path.

### 3.6 `_record_pending_gateway_evidence()`

`payment/services/refund.py:714–769`

Delegates to a short transaction locking Order → Payment → Refund, verifies
ownership, refuses to mutate terminal Refunds, and stores normalized response
evidence without changing PENDING to FAILED (`741–769`).

### 3.7 `_sync_payment_refund_state()`

`payment/services/refund.py:771–794`

Re-aggregates persisted SUCCESS Refund rows; rejects totals above Payment
amount; sets `is_refunded` only when successful total equals Payment amount;
persists through `PaymentRepository.save_refund_state()` only when the flag
changes.

### 3.8 `_sync_order_refund_state()`

`payment/services/refund.py:796–843`

No-op if Order is already REFUNDED. Otherwise accepts only PAID, PROCESSING,
or RETURNED and delegates to `OrderStateMachine.transition()` with the private
Refund finalization capability. The state machine writes the OrderEvent and
OutboxEvent in the same transaction.

## 4. Invariant matrix R-1…R-15

| ID | Invariant | Source evidence | Existing test evidence | Assessment |
|---|---|---|---|---|
| R-1 | SUCCESS + financially reserved PENDING total never exceeds Payment amount. | `refund.py:227–243`; `refund_repository.py:581–614` | `tests/concurrency/test_refund.py::test_concurrent_refunds_never_over_refund_one_payment`; `::test_concurrent_full_and_partial_refunds_never_over_reserve_payment` | **No production defect.** Payment lock serializes aggregate check and reservation. |
| R-2 | A distinct key cannot reserve beyond remaining refundable balance. | `refund.py:227–243`; `refund_repository.py:581–614` | `tests/services/payment/test_refund.py::TestRefundService::test_pending_refund_reservation_blocks_over_refund`; concurrency tests above | **No production defect.** Integrated unknown-outcome capacity scenario remains a test gap (R-6). |
| R-3 | Concurrent distinct-key refunds cannot double-reserve. | `refund.py:158–165, 227–243` | `tests/concurrency/test_refund.py::test_concurrent_refunds_never_over_refund_one_payment` | **No gap** for over-reservation; complementary full-finalization race is separately missing under R-5. |
| R-4 | Same key with different immutable request identity fails closed. | `refund.py:183–198`; `_validate_idempotent_request()` at `943–1006`; Refund key uniqueness `refund/models.py:106–112` | `tests/services/payment/test_refund.py::test_same_idempotency_key_with_different_amount_is_rejected`; `tests/services/payment/test_refund_idempotency_matrix.py::test_c2_same_key_different_amount_does_not_mutate_original_refund`; `::test_same_key_cannot_be_reused_with_different_immutable_request_identity`; `::test_c3_same_key_cannot_be_reused_for_another_payment` | **No gap** in inspected coverage. |
| R-5 | Concurrent complementary partial refunds that reach the exact Payment amount finalize Order to REFUNDED exactly once through OrderStateMachine. | `refund.py:658–668, 796–843`; `order/services/state_machine.py:97–114, 181–189`; `order/services/events.py:8–38` | Existing sequential consistency tests plus `tests/concurrency/test_refund_order_finalization.py::test_concurrent_complementary_partial_refunds_finalize_order_once` | **COVERED.** Two independent workers with distinct keys refund 600,000 + 400,000; persisted SUCCESS total equals Payment amount; Payment and Order are finalized; exactly one REFUNDED OrderEvent and one matching OutboxEvent. |
| R-6 | Unknown outcome remains PENDING, retains capacity, and is not re-executed by ordinary same-key retry; distinct keys cannot over-reserve remaining capacity. | `refund.py:315–341, 714–769`; `refund_repository.py:581–614` | `tests/concurrency/test_refund_pending_capacity.py::test_concurrent_unknown_outcomes_cannot_over_reserve_refundable_capacity`; `::test_unknown_outcome_replay_and_exact_remaining_capacity_are_enforced` | **COVERED.** A real `PaymentGatewayTimeoutError` leaves a PENDING reservation; concurrent over-capacity requests serialize; same-key replay does not repeat Gateway I/O; different-key over-capacity requests fail; exact remaining capacity is accepted and further capacity is rejected. |
| R-7 | `Payment.is_refunded` becomes true iff persisted SUCCESS total equals Payment amount. | `refund.py:647–668, 771–794`; `refund_repository.py:541–578`; `payment/models/payment.py:234–241` | `tests/services/payment/test_refund_order_consistency.py::test_full_refund_atomically_finalizes_payment_order_event_and_outbox`; `::test_partial_refunds_preserve_order_until_cumulative_total_is_full` | **No production defect.** Existing two-step sequence proves exact-full transition; a three-step variant is optional strengthening, not a proven gap. |
| R-8 | Refund lifecycle is closed; FAILED is terminal and only definitive rejection releases capacity. | `refund/models/refund.py:282–354, 406` onward; `refund.py:343–351, 548–555, 671–712` | `tests/payment/models/test_refund.py::test_success_to_failed_is_rejected`; `::test_failed_to_success_is_rejected`; `::test_terminal_refund_rejects_gateway_evidence_updates`; `tests/services/payment/test_refund.py::test_definitive_gateway_rejection_marks_refund_failed`; `::test_pending_refund_recovery_marks_definitive_failure` | **No production defect found.** Unknown transport paths remain PENDING and do not call failure finalization. |
| R-9 | Refund paths preserve Order → Payment → PaymentAttempt → Refund lock order. | `refund.py:158–165, 215–220, 473–504, 598–610, 682–694, 741–754`; ADR `docs/adr/payment-lock-hierarchy.md:104–127` | `tests/concurrency/test_refund.py`; `tests/concurrency/test_refund_payment_race.py`; `tests/concurrency/test_refund_recovery_lock.py` | **No production defect found.** No lock-order change proposed. |
| R-10 | Gateway HTTP I/O never runs while Payment/Order/Refund row locks are held. | `refund.py:305–333, 473–519`; transaction blocks end before gateway calls | `tests/services/payment/test_refund.py::test_gateway_is_called_after_reservation_commit`; `tests/services/payment/test_refund.py::test_pending_refund_recovery_does_not_retry_refund_execution` | **No gap found.** The explicit commit-boundary test exists. The later plan's “R-10 partial sequence” label conflicts with this R-10 definition. |
| R-11 | Successful refund aggregate used for finalization equals persisted SUCCESS Refund rows at that point. | `refund.py:645–656, 771–784`; `refund_repository.py:541–578` | `tests/services/payment/test_refund_order_consistency.py::test_full_refund_atomically_finalizes_payment_order_event_and_outbox`; `::test_partial_refunds_preserve_order_until_cumulative_total_is_full`; `tests/services/payment/test_refund_idempotency_matrix.py::test_c8_repeated_success_finalization_has_no_duplicate_effects` | **No gap found** in the inspected finalization path. The later plan's “R-11 Refund vs cancellation race” is a different invariant and needs a separate identifier. |
| R-12 | `(payment, gateway_reference)` and `(payment, gateway_transaction_id)` identities are DB-unique. | `payment/models/refund.py:356–378` | `tests/payment/repositories/test_refund_repository.py::test_gateway_identity_is_scoped_by_database_payment_constraint`; `tests/payment/models/test_refund.py::test_success_identity_conflict_is_rejected_without_overwrite`; `tests/services/payment/test_refund.py::test_duplicate_success_with_conflicting_gateway_identity_is_rejected` | **No gap found.** The later plan's “R-12 unknown gateway outcome” is R-6, not this R-12. |
| R-13 | Refund initiation requires an eligible Order lifecycle and refundable Payment. | `order/policies.py:42–53`; `order/models.py:501–506`; `payment/policies.py:418–467`; `refund.py:200–213` | `tests/services/payment/test_refund_order_consistency.py::test_full_refund_does_not_revive_an_order_that_left_refundable_state`; `::test_processing_order_remains_processing_until_cumulative_full_refund` | **No gap found** for the source policy. |
| R-14 | Refund cannot start while direct verification/callback processing is in flight. | `refund.py:158–225`; verification/callback coordination is outside this file | `tests/concurrency/test_refund_payment_race.py::test_refund_cannot_start_while_callback_verification_is_in_flight`; `::test_refund_cannot_start_while_direct_verification_is_in_flight` | **No gap found** in the supplied coverage. |
| R-15 | `refund_order()` computes remaining balance under Order→Payment locks and delegates to `refund()` safely. | `refund.py:383–455`; delegated capacity is rechecked at `158–243` | `tests/services/payment/test_refund_order_consistency.py::test_repeated_full_refund_order_request_returns_existing_refund`; `::test_failed_full_refund_replay_keeps_original_amount_after_later_partial_refund`; `::test_refund_order_rejects_partial_refund_key_reuse`; `tests/services/payment/test_refund_idempotency_matrix.py::test_c1_repeated_full_refund_order_request_creates_one_financial_operation`; `tests/concurrency/test_refund.py::test_concurrent_full_and_partial_refunds_never_over_reserve_payment` | **No production defect found.** The adapter releases its transaction before delegation, but `refund()` re-locks and revalidates capacity, preventing stale calculation from over-reserving. |

## 5. P2 test-gap disposition

The two actionable test-only gaps identified in the initial audit have been
implemented and validated. No production change was justified.

| Finding | Implemented test | Evidence | Disposition |
|---|---|---|---|
| R-5 complementary concurrent partial refunds | `tests/concurrency/test_refund_order_finalization.py::test_concurrent_complementary_partial_refunds_finalize_order_once` | Two concurrent requests with distinct idempotency keys (600,000 + 400,000); both succeed; two SUCCESS Refund rows; exact successful aggregate; Payment and Order finalized; exactly one REFUNDED OrderEvent and one matching OutboxEvent. | **CLOSED — COVERED** |
| R-6 unknown outcome, reservation capacity, and replay | `tests/concurrency/test_refund_pending_capacity.py::test_concurrent_unknown_outcomes_cannot_over_reserve_refundable_capacity`; `::test_unknown_outcome_replay_and_exact_remaining_capacity_are_enforced` | Timeout/unknown outcome leaves PENDING and reserves capacity; concurrent over-reservation is rejected; same-key replay returns the original Refund without Gateway re-execution; exact remaining capacity is accepted; excess capacity is rejected. | **CLOSED — COVERED** |

Both tests use `tests/concurrency/_helpers.py::run_concurrently` for
multi-worker execution and assert persisted database state. The user reports
that the related regression command covering
`tests/concurrency/test_refund.py`,
`tests/concurrency/test_refund_pending_capacity.py`,
`tests/concurrency/test_refund_order_finalization.py`, and
`tests/services/payment/test_refund_order_consistency.py` completed with
`17 passed in 53.72s`.

### Existing coverage intentionally not duplicated

- Three-step partial sequence `400,000 + 400,000 + 200,000` remains optional
  strengthening. The existing two-step sequence already proves that Order
  remains paid until cumulative successful refunds exactly equal Payment
  amount.
- Gateway I/O outside transaction is covered by
  `test_refund.py::test_gateway_is_called_after_reservation_commit`.
- Successful aggregate consistency is covered by the full/partial consistency
  tests and `test_c8`.
- Gateway identity uniqueness is enforced by partial unique constraints and
  repository/model tests.

### Supplemental cancellation-race proposal (R-16) — NOT APPLICABLE

The initial handoff proposed a Refund-versus-Order-cancellation race as a
supplemental R-16. Review of the state-machine contract shows that
`PAID -> CANCELLED` is illegal, while refund initiation requires an eligible
refundable Order state. The existing
`tests/concurrency/test_order_cancellation_invariants.py::test_paid_order_cannot_be_cancelled_through_model_method`
also asserts that a paid Order remains PAID and has no cancellation timestamp
when cancellation is attempted through the model API.

A dedicated race test would therefore race a valid refund against an invalid
state transition; it would not exercise two competing valid lifecycle
operations or establish an independent financial invariant. No separate R-16
test is warranted under the current state machine. This is a scope decision,
not a claim that a concurrent Refund-versus-cancellation test was executed.

## 6. Numbering conflict in the handoff — resolved

The authoritative R-1…R-15 identifiers remain those in the invariant matrix.
The later test-plan references that reused R-10, R-11, and R-12 are not
authoritative:
- Partial-sequence strengthening maps to the already-covered cumulative
  finalization behavior (principally R-7), not a new R-10.
- Refund-versus-cancellation was evaluated as supplemental R-16 and classified
  NOT APPLICABLE for the current transition policy.
- Unknown gateway outcomes map to R-6, not R-12.

No invariant was silently renumbered, and no duplicate test was added.

## 7. Out-of-scope observations (not addressed)

- `refund_order()` calculates an amount under Order→Payment locks, commits, then
  delegates; `refund()` reacquires locks and revalidates capacity. This is safe
  against over-reservation but can cause a full-refund adapter request to fail
  if another refund consumes capacity in the gap. No evidence shows a financial
  inconsistency; do not change this without a separately approved contract.
- `GatewayLog` relies on adapters to sanitize payloads before persistence.
  This is documented by the model but cannot be independently validated from
  the refund service audit.
- Live PostgreSQL grants, Compose environment, pytest configuration, and
  migration state were not included in the archive and were not queried.

## 8. P2 closure decision

**P2 IS CLOSED.**

Closure is based on the following evidence:

1. No reproducible production defect was established in the inspected refund
   implementation; no production-code change was required.
2. R-5 is covered by the committed concurrent complementary partial-refund
   test. The test verifies exact cumulative financial completion and exactly
   one Order REFUNDED event plus one matching outbox event.
3. R-6 is covered by committed tests for real unknown Gateway outcomes,
   pending-capacity reservation, same-key replay without Gateway re-execution,
   exact remaining capacity, and rejection beyond that capacity.
4. The user reports the related regression selection passed:
   `17 passed in 53.72s`.
5. The user reports the complete test suite passed:
   `1056 passed in 1673.20s (0:27:53)`.
6. The reported Git state is clean, `git diff --check` is clean, and HEAD is
   `685c5e8b065e69c78dc1934ddda43b2e008bbfe0` on `payment` and
   `origin/payment`.
7. No schema, migration, lock-order, Gateway contract, or refund idempotency
   semantics were changed as part of this P2 closure.

### Closure boundary

This decision closes the P2 refund financial-integrity audit against the
reviewed baseline and test evidence. It does not certify external Gateway
behavior, live production database grants, deployment configuration, or
operational reconciliation procedures beyond the inspected sources and
reported tests. The out-of-scope observations in §7 remain separate work and
must not be treated as unresolved P2 blockers.

**Final disposition:** R-1…R-15 reviewed; R-5 and R-6 test gaps closed;
supplemental R-16 NOT APPLICABLE; no proven production defect; full suite
reported green; **P2 CLOSED**.