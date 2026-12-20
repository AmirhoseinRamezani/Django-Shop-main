# ADR: Cross-Aggregate Database Lock Hierarchy

- **Status:** Accepted
- **Date:** 2026-12-20
- **Scope:** Django-Shop payment, order, refund, inventory, and coupon workflows
- **Decision owners:** Backend / Payment Core

## 1. Context

The application coordinates several independently persisted aggregates during checkout and payment finalization. Concurrent requests, gateway callbacks, expiry workers, refund operations, and recovery workers can touch overlapping rows. A transaction that acquires the same rows in a different order can deadlock even when each individual service is locally correct.

The lock contract must therefore describe the actual lock graph, not impose one artificial linear chain on every workflow. Some operations do not need every aggregate. Inventory and coupon reservations are sibling resource branches; a refund does not universally precede or follow a reservation. Checkout also has a narrowly scoped creation-time exception because the Order does not exist when the cart and Product rows are first locked.

This ADR governs database row-lock acquisition (`SELECT ... FOR UPDATE`) and transaction boundaries. It does not replace domain state machines, database constraints, optimistic concurrency, or provider-side consistency rules.

## 2. Decision

Use a **partial-order lock hierarchy (lock DAG)** with the following rules:

1. When a transaction needs both an existing `Order` and one of its payment-side aggregates, lock `Order` first.
2. Within the payment branch, lock `Payment` before its `PaymentAttempt`, and lock a `Refund` only after the owning `Payment` (and after `PaymentAttempt` when that workflow needs the attempt row).
3. Within the inventory branch, lock `InventoryReservation` rows before the affected `Product` rows. Lock multiple reservations and products in deterministic ascending-key order.
4. Within the coupon branch, lock `Coupon` before `CouponReservation`, and lock `CouponReservationReconciliation` after its related aggregate rows. Payment-aware coupon reconciliation must lock `Order`, then its payment rows and attempts, then `Coupon`, reservation, and reconciliation record.
5. Do not infer an ordering edge between sibling branches unless a transaction actually acquires both. In particular, there is no general `Refund -> Reservation` or `Reservation -> Refund` rule.
6. A transaction that begins in a child-only subgraph must not later acquire an ancestor row. If an Order-level decision becomes necessary, end the child-only transaction and start a new transaction rooted at `Order`.
7. Never hold database row locks while performing gateway or other network I/O.

The hierarchy is a partial order: a workflow may stop at any node it does not need, but it must not acquire a node that is earlier in its applicable branch after acquiring a later node.

## 3. Lock graph

The following edges represent supported acquisition order. They are not a requirement that every transaction lock every node.

```text
Existing Order
  |
  +--> Payment
  |      |
  |      +--> PaymentAttempt
  |      |       |
  |      |       +--> PaymentResolution
  |      |       |
  |      |       +--> Refund   [only in flows that require the attempt]
  |      |
  |      +--> Refund           [flows that do not need an attempt row]
  |
  +--> InventoryReservation --> Product
  |
  +--> Coupon --> CouponReservation
  |
  +--> Payment(s) --> PaymentAttempt(s) --> Coupon
                                      --> CouponReservation
                                      --> CouponReservationReconciliation
```

The coupon branch is intentionally shown with two valid shapes:

- Checkout reservation: `Order -> Coupon -> CouponReservation`.
- Payment-aware reconciliation: `Order -> Payment(s) -> PaymentAttempt(s) -> Coupon -> CouponReservation -> CouponReservationReconciliation`.

The inventory branch does not require a Payment lock for ordinary reservation, restoration, or consumption. When the caller first needs to decide whether an unresolved payment outcome makes release unsafe, it must establish that decision under the Order root and inspect payment evidence before releasing the reservation.

### 3.1 Child-only payment subgraph

Some provider-result persistence and verification phases use:

```text
Payment -> PaymentAttempt
```

These are isolated transactions that persist or validate a payment/attempt snapshot. They must not acquire `Order` later in the same transaction. Any subsequent Order state transition or payment consumption runs in a separate transaction and reacquires locks in the canonical order:

```text
Order -> Payment -> PaymentAttempt
```

This separation is deliberate; it is not permission to acquire `Order` after `Payment` in a single transaction.

### 3.2 Checkout creation exception

`OrderService.create_online_order()` locks the CartItem and Product rows before creating the new Order. The Order is not yet an existing, externally addressable aggregate at that point. The same transaction then creates the Order and establishes its inventory and coupon reservations.

This is a constrained creation-time exception, not a reusable alternative hierarchy. It is safe only while the newly created Order remains uncommitted and inaccessible to competing application transactions. Do not copy this pattern into workflows operating on an existing Order. Preserve deterministic Product ordering (`pk` ascending) when locking multiple products.

## 4. Canonical workflow contracts

### 4.1 Payment initiation and retry

For phases that reserve or persist an attempt against an existing Order:

```text
Order -> Payment -> PaymentAttempt
```

Resolve the immutable `order_id` from an unlocked reference read if necessary, lock the Order, then re-read and lock Payment and Attempt. Do not trust a stale ORM instance after waiting for a lock.

Gateway initiation is split into database phases. Persist the local attempt state in a short transaction, perform the provider call after that transaction commits, then persist the provider result in a new transaction rooted at Order. No network request may run while Order, Payment, or Attempt row locks are held.

### 4.2 Verification and first-confirmed-payment finalization

Provider verification/result persistence may use the child-only `Payment -> PaymentAttempt` subgraph described in §3.1. Canonical Order finalization must use:

```text
Order -> Payment -> PaymentAttempt
```

`confirm_order_payment()` is the canonical consumption/finalization boundary. It locks Order before Payment and the successful Attempt, validates ownership and state, and performs Order state/event changes in the same database transaction. Do not introduce a second finalization path that bypasses this boundary.

The database uniqueness constraint for one successful Payment per Order and Payment optimistic-version compare-and-swap remain independent integrity controls. Correct lock order does not replace either control.

### 4.3 Refund reservation and finalization

Refund workflows that require the successful Attempt use:

```text
Order -> Payment -> PaymentAttempt -> Refund
```

A workflow that does not need to lock an Attempt may use:

```text
Order -> Payment -> Refund
```

A Refund reference may be read without a row lock to discover its immutable `payment_id`; then resolve the Order identity, lock Order, re-read/lock Payment, and finally lock the Refund. Never lock Refund first and then acquire Payment or Order in the same transaction.

The refund workflow reserves a durable Refund operation in a database transaction, commits, performs gateway I/O outside row locks, and finalizes the exact Refund in a later transaction. An unknown provider outcome remains pending/recoverable; it must not be converted into a confirmed failure merely to release a lock or capacity.

Refund recovery/advisory locks are coordination primitives, not permission to reverse the row-lock order. If a recovery transaction also touches Order or Payment, it must follow the same root-first row-lock rules.

### 4.4 Inventory reservation lifecycle

For an existing Order:

```text
Order -> InventoryReservation(s) -> Product(s)
```

Lock reservation rows in deterministic order by `(order_item_id, pk)` or the more specific stable owner/product ordering used by the operation. Lock all affected Product rows in ascending `pk` order. Do not lock Product first and later acquire an existing Order in the same transaction.

Reservation creation, restoration, and consumption must remain idempotent under the owning Order lock and existing uniqueness constraints. A reservation must not be released solely because its nominal expiry elapsed when a payment-provider outcome is still unresolved. Payment evidence and Order lifecycle state must be reconciled before inventory is returned to saleable stock.

### 4.5 Coupon reservation and reconciliation

Checkout reservation for an existing Order follows:

```text
Order -> Coupon -> CouponReservation
```

Payment-aware coupon reconciliation follows:

```text
Order -> Payment(s) [ascending pk]
      -> PaymentAttempt(s) [deterministic attempt order]
      -> Coupon -> CouponReservation -> CouponReservationReconciliation
```

The Order lock serializes lifecycle decisions. Payment and Attempt rows are locked before deciding whether an unresolved provider outcome prevents release. Coupon capacity and reservation/reconciliation rows are then locked in the order above. Do not release coupon capacity while a payment outcome remains unresolved.

The legacy direct coupon rollback/counter path is not a substitute for reservation-specific release. It must not be reintroduced into modern reservation workflows without an explicit redesign and regression coverage.

### 4.6 Order events and outbox

Order state transitions and their domain event/outbox writes must remain in the same database transaction. The canonical event path is responsible for persisting the OrderEvent and corresponding OutboxEvent atomically. Event publication or delivery to external systems must happen asynchronously and outside the row-locking transaction.

This ADR does not assert an event-level uniqueness or stable-event-ID guarantee. Those guarantees must be established by the event/outbox schema and delivery implementation, and reviewed separately.

## 5. Deterministic ordering for row sets

Whenever one transaction locks more than one row of the same model/level:

- Order by the model's stable primary key, unless a documented domain owner key is required first.
- For InventoryReservation, use the stable owner/product ordering already encoded by the service, then `pk` as a tie-breaker.
- For Payment rows belonging to one Order, use ascending `pk`.
- For PaymentAttempt rows, use a stable `(attempt_number, pk)` order when acquiring a set; if the operation intentionally selects the latest attempt, document the descending selection and ensure no competing path locks the same set in an incompatible order.
- For Product rows, use ascending `pk`.
- For CouponReservation and reconciliation rows, use stable owner identity followed by `pk`.

Do not rely on the incidental order returned by an unconstrained QuerySet when acquiring multiple row locks.

## 6. Transaction and external-I/O boundaries

- Application services own `transaction.atomic()` boundaries. Repositories expose locking/query operations but do not silently open transactions.
- A `select_for_update()` query must execute inside an active transaction on databases that support row locking.
- Keep lock-holding transactions short. Do not perform HTTP, gateway, email, filesystem, or broker operations while holding row locks.
- Persist intent/evidence, commit, perform external I/O, then persist the result in a new transaction.
- A timeout or transport exception is an unknown external outcome unless the provider contract proves otherwise. Preserve pending state and reconcile; do not make a destructive release decision from absence of a response.
- Use database constraints as the final authority for uniqueness and structural invariants. Pre-checks are not concurrency controls.
- Keep optimistic concurrency/CAS checks where defined; row locks and CAS protect different failure modes.

## 7. Batch workers and `SKIP LOCKED`

`SELECT ... FOR UPDATE SKIP LOCKED` is appropriate for independent batch work items where workers may safely process disjoint rows. It is not a shortcut around the aggregate hierarchy.

A worker that selects a child row with `SKIP LOCKED` and later needs its parent must not acquire the parent in the same transaction. Instead, use one of these designs:

1. Select candidate IDs without holding child locks, then process each candidate in a fresh transaction rooted at its parent; or
2. Make the worker's durable claim/lease protocol explicit and ensure its row-lock order is compatible with all lifecycle writers.

Use bounded batches, deterministic ordering, durable retry state, and idempotent handlers. A skipped row is deferred work, not a failed operation.

## 8. Prohibited patterns

The following are prohibited unless a new ADR explicitly changes this contract:

- `Payment -> Order`, `PaymentAttempt -> Order`, `Refund -> Payment`, or `Refund -> Order` row-lock acquisition in one transaction.
- Locking Product/Coupon first and then acquiring an already-existing Order in the same transaction.
- A generic linear hierarchy that invents an ordering between sibling branches (for example `Refund -> InventoryReservation`) without a real workflow requiring both.
- Gateway/network I/O while database row locks are held.
- Releasing inventory/coupon reservations solely on wall-clock expiry while payment outcome is unresolved.
- Treating application-level existence checks as a replacement for unique constraints.
- Depending on unspecified QuerySet ordering for multi-row locks.
- Starting a second canonical payment-finalization path outside `confirm_order_payment()`.

## 9. Required review checklist for new workflows

Any change that adds or changes row locking must answer all of the following in its PR:

1. What is the transaction root aggregate?
2. Which rows are locked, and in what exact order?
3. Does any helper called later acquire an ancestor or sibling row implicitly?
4. Are multi-row locks ordered deterministically?
5. Is any network or slow external operation performed before the transaction commits?
6. What happens when the provider outcome is unknown?
7. Which database constraints and idempotency checks remain authoritative under concurrent requests?
8. Is the path covered by a concurrency regression test that exercises the competing transaction(s)?

If a workflow must acquire two branches not ordered by this ADR, do not guess an order. Document the complete combined path, analyze deadlock cycles, add concurrency tests, and amend this ADR before merging.

## 10. Implementation references

The current implementation points relevant to this contract include:

- `order/services/confirm_payment.py` — canonical Order-first payment consumption/finalization.
- `payment/services/services.py` — payment initiation phases and result persistence.
- `payment/services/verify.py` — isolated Payment/Attempt verification phases and separate Order-rooted finalization.
- `payment/services/refund.py` — Order/Payment-rooted refund reservation and finalization phases.
- `order/services/inventory.py` — Order, reservation, and Product lock ordering.
- `order/services/coupon.py` — Order-rooted coupon reservation and payment-aware reconciliation.
- `order/services/order.py` — checkout creation-time CartItem/Product lock exception.
- `order/services/events.py` — transactional OrderEvent and OutboxEvent persistence.

These references are implementation guidance, not a substitute for re-auditing actual lock acquisition whenever the code changes.

## 11. Consequences

### Positive

- Documents the actual partial order instead of implying a false universal chain.
- Makes lock inversions and implicit helper locks reviewable.
- Preserves short database transactions and keeps gateway I/O outside critical sections.
- Provides a consistent basis for future idempotency, reservation, and reconciliation work.

### Costs and limitations

- Every new workflow must identify its transaction root and lock path explicitly.
- The checkout creation exception requires careful containment and must not spread to existing-Order workflows.
- This ADR does not prove that every code path in the repository has been exhaustively audited; implementation references and tests must evolve with the code.
- The OutboxEvent model/schema and delivery guarantees require separate verification because this ADR intentionally does not claim uniqueness or stable event identity.
