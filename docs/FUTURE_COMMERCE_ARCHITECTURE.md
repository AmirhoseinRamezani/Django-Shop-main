# Future Commerce Architecture (Design Only)

This document is a forward-looking design. It does not add Auction, bidding, contest, campaign, or payment features to the current codebase.

## 1. Product Commerce Model

Keep the current standard checkout as the first sales channel. Future channels (flash sale, limited-time sale, auction and campaign) produce a validated purchase entitlement or winning settlement; they do not write Payment state directly.

## 2. Bounded Contexts

```text
Catalog -> Pricing -> Inventory -> Commerce
                              |             |
                     Standard Checkout   Auction / Bidding
                              \             /
                               Order Management
                                      |
                                  Payment Core
                                      |
                                  Refund Core
                                      |
                                  Fulfillment
```

- Catalog owns product identity and descriptive data.
- Pricing owns price rules and quote snapshots.
- Inventory owns stock and reservation semantics.
- Commerce coordinates checkout channels.
- Auction owns auction lifecycle and bid acceptance.
- Order Management owns accepted purchase obligations.
- Payment and Refund remain independent financial aggregates.
- Fulfillment owns post-payment delivery and returns execution.

## 3. Auction Domain

Candidate entities: `Auction`, `AuctionItem`, `AuctionParticipant`, `Bid`, `BidHistory`, `AuctionWinner`, `AuctionSettlement`, and `AuctionEvent`.

`Bid` is append-only and auditable. `Auction` owns its state; `AuctionSettlement` records the result accepted for conversion into an Order. Avoid duplicating Payment, Refund, Order or Inventory state inside Auction.

## 4. Auction Types

| Type | Behavior | Complexity / V1 suitability |
|---|---|---|
| English | Public ascending bids | Medium; best V1 candidate |
| Sealed-bid | Private bids until close | High; confidentiality and tie policy required |
| Dutch | Price descends until accepted | Medium-high; atomic first acceptance required |
| Reserve-price | English-style with hidden/minimum reserve | Medium; clear reserve disclosure rules needed |
| Limited-time | Time-boxed auction wrapper | Medium; expiration race must be deterministic |

Start with one English auction variant and a single explicit reserve-price policy only if product requirements justify it.

## 5. Bid Integrity and State

Persist server timestamp, bidder identity, auction ID, amount, currency, idempotency key and accepted sequence/version. PostgreSQL is the acceptance authority. Redis is only a cache, fan-out and coordination aid.

A candidate state model is `DRAFT -> SCHEDULED -> LIVE -> ENDED -> SETTLED`, with terminal `CANCELLED`. Bid acceptance must lock or compare-and-swap the Auction row, validate state/window/currency/minimum increment, insert the Bid and Outbox event in one transaction.

## 6. Concurrency and Tie-breaking

Use a single serialization point per Auction (row lock or version CAS). Two simultaneous bids are ordered by committed database acceptance sequence. The first successfully serialized valid bid is accepted; a second bid must re-evaluate against the updated highest bid and increment. Do not use client timestamps. Store a monotonic accepted sequence per Auction; timestamp is audit metadata, not the tie-break authority.

## 7. Anti-sniping

If enabled, extend close time when a valid bid is accepted inside a configured final window. Define maximum extension duration and count. Compare against PostgreSQL time in the same transaction that accepts the bid. A bid racing with expiration is accepted only if the database-time check and row-lock serialization place acceptance before the persisted close boundary.

## 8. Inventory Integration

Reserve inventory before the auction becomes LIVE. A single reservation identity must prevent one physical unit from being committed to multiple active auctions. Winner settlement consumes or converts the reservation idempotently. Non-winning and cancelled auctions release reservations idempotently. A winner payment deadline and non-payment reassignment policy must be explicit before launch. Existing Inventory Reservation behavior is not changed by this document.

## 9. Winner Settlement and Payment

```text
Auction Ended -> Winner Determined -> Settlement Created
    -> Order Creation -> Existing Payment Initiation
    -> Existing Payment Verification -> Canonical Order Finalization
```

Auction cannot create or mutate Payment directly. It requests Order creation through the authorized Order application service. Payment remains subject to existing gateway uncertainty, idempotency and recovery contracts.

## 10. Competitive Commerce / Contests

Do not conflate these product models:

1. Highest-price bidding (Auction).
2. Purchase-based points or ranking.
3. Prize campaign with eligibility and a defined winner rule.
4. Random draw/lottery.
5. Time- or inventory-limited sale.

For every non-auction contest, specify fairness, eligibility, entry rules, deterministic/auditable winner selection, fraud controls, rate limits, financial exposure, disputes, refund policy and jurisdictional legal review. Paid entry tied to chance-based prizes may be regulated or prohibited depending on country and business model; obtain local legal advice before design approval.

## 11. Events and Realtime

Use transactional Outbox events for accepted bids and lifecycle changes. WebSocket delivery via Django Channels/ASGI and Redis Pub/Sub or Streams is best-effort delivery, not the source of truth. Clients recover by fetching current Auction state and the persisted event/bid sequence from PostgreSQL. Version event payloads and make consumers idempotent.

## 12. Security and Anti-fraud

Threats include bid flooding, fake accounts, Sybil participation, collusion, bid manipulation, bots, account takeover and dispute abuse. Controls include rate limits per account/session/network signal, verified eligibility, audit trails, anomaly detection, idempotency, moderation and appeal procedures. Collect only necessary device/session signals and define retention/access controls.

## 13. Performance

Partition or archive high-volume bid history only after measured growth. Index `(auction_id, accepted_sequence)` and the bidder/time access patterns actually needed. Keep hot auction state compact. Avoid Redis as the final arbiter and avoid cross-auction global locks.

## 14. MVP Phases

| Phase | Scope | Main risks / dependencies |
|---|---|---|
| V1 | English auction, fixed close, one item/reservation, one winner, deterministic settlement | Concurrency, inventory reservation, winner non-payment, legal review |
| V2 | Realtime updates, anti-sniping, reserve price, richer bidder controls | Event ordering, fan-out, rate limits, observability |
| V3 | Sealed/Dutch formats, campaigns and prize competitions | Legal/compliance, fraud, fairness, financial exposure, dispute operations |

## 15. Testing and Deployment

Use PostgreSQL integration tests for concurrent bid acceptance, equal bids, retries, expiration races, duplicate idempotency keys, inventory contention, settlement retries and Outbox redelivery. Run load tests against realistic hot-auction contention. Deploy behind feature flags, use backward-compatible schema changes, monitor bid rejection/latency and provide an operator kill switch. Keep Payment Core changes outside the Auction release train.

## 16. Technical Risks

The largest risks are ambiguous tie rules, late bid/expiration races, inventory double reservation, winner non-payment, inconsistent event delivery, contest regulation and fraud. These are product-policy and operational dependencies, not problems Redis or a larger worker pool can solve.
