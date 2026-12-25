# Marketlift delivery operations (v1)

The private courier app uses the existing marketplace session, CSRF validation and
local-delivery order/settlement authority. It never handles checkout provider
credentials, a seller payout, marketplace fees, or automatic refunds.

## Contract

All paths begin with `/api/v1/delivery/`. Send existing session cookies and
`X-CSRFToken` on writes. Responses are private/no-store. Coordinates are
optional, foreground rider-provided observations (not independent proof).

| Method and path | Purpose |
| --- | --- |
| GET `me/` | {id, active, available, onboarding_status} |
| POST `onboarding/` | Empty object, explicit application; pending, never self-activation |
| PATCH `availability/` | {available: boolean}, manual dispatch preference |
| GET `assignments/?history=0&limit=25&offset=0` | Queue; history=1 returns archived own dispatches |
| GET `assignments/{id}/` | Own current or archived dispatch |
| POST `assignments/{id}/accept/` | Accept offered dispatch |
| POST `assignments/{id}/decline/` | Decline before pickup |
| POST `assignments/{id}/start/` | Confirm physical pickup and begin delivery |
| POST `assignments/{id}/complete/` | {pin: string}; six-digit buyer PIN |
| POST `assignments/{id}/exception/` | {reason: approved reason code} |
| POST `assignments/{id}/return/` | Confirm physical return; does not refund or deliver |
| POST `assignments/{id}/location/` | {latitude, longitude, recorded_at: ISO8601} |
| GET `orders/{order_id}/progress/` | Buyer/seller own local order progress |
| GET `admin/riders/` | Admin roster including pending applicants |
| POST `admin/riders/{user_id}/activate/` | {active: boolean}, MFA administrator only |
| GET `admin/assignments/?history=0&limit=25&offset=0` | Eligible dispatch work or history=1 archive |
| POST `admin/assign/` | {order_id,rider_id,pickup_address?}, assigns/reassigns before custody or after return |
| POST `admin/assignments/{id}/cancel/` | Cancel pre-pickup dispatch |
| POST `admin/assignments/{id}/resume/` | Resume investigated active exception |
| POST `admin/assignments/{id}/confirm_return/` | {reason: 10–120 characters}, audited physical-return confirmation |

Page envelope: `{results,count,limit,offset}`; limits 1–100, offsets 0–10,000.
Assignment `id` is the dispatch UUID and **rotates on reassignment**, while
`order_id` is the stable commerce order UUID. Projection includes reference,
title, quantity, state, order_status, allowed_actions, shipping_address, pickup_address (optional explicit dispatcher-supplied text, visible only pre-pickup),
assigned_at, accepted_at, started_at, completed_at, updated_at and
latest_location. Timestamps are ISO8601 or null; shipping address is empty
for archived, inactive, disputed or unpaid assignments. Admin projection adds
rider_id, rider_name and exception_reason; no GPS. Customer progress excludes
rider identity, address, PIN and financial metadata. Only the buyer can receive
the latest location while the rider has valid active custody.

Workflow states: unassigned → assigned → accepted → out_for_delivery →
delivered; before pickup decline/cancel; after pickup exception → resume or
physical return. An order can be dispatched again after return without
generating new fees or releasing the seller settlement. Pending, disputed,
cancelled/refunded or unpaid orders cannot start or complete; physical custody
can be returned without altering independent refund/dispute state. Assignment
to the order buyer or seller is forbidden. Legacy GraphQL remains compatible
with its original shape and one-step start, but payment/settlement objects,
buyer/seller/listing identity and numerical financial fields are redacted with
neutral schema-compatible values. New integrations should use the courier API.

Exception reason enum: recipient_unavailable, address_problem, refused,
damaged, vehicle_problem, safety, other. The rider should share no secrets or
private explanations in reason metadata. Confirm actual handoff before
entering PIN. Incorrect PIN retries with the same UUID `Idempotency-Key` do
not increment the failure count twice; five failures trigger a 15 minute lock.
Successful state transitions are serialized and safe to retry; repeated
requests do not settle twice. Status 401 authentication_required, 403
forbidden, 404 not_found, 400 invalid_request, 409 state_conflict or
pin_invalid, 429 pin_locked or rate_limited. CSRF failures remain governed by
Django's existing middleware.

Location is accepted only on an active started paid dispatch, timestamp
within five minutes of server time (up to 30 seconds future clock drift), at
least ten seconds apart. Same exact sample is idempotent. Only one latest
sample is stored, never route history; omitted from audit logs; on exception,
return/completion or reassignment it is erased, freshness expires after
five minutes, and the scheduled bounded purge removes samples older than one
hour. This is not independent evidence of identity or location.

## Release procedure and prerequisites

Run Django checks, migration consistency, full test suite on isolated
PostGIS/Redis, and authenticated HTTP integration tests. This change adds
payments migration 0009; existing assignments retain a migration-safe dispatch
UUID and honest unknown historical timestamps. Deploy backend migration before
new courier app/admin UI. Test with synthetic paid orders, no live provider,
then review. Operational prerequisites: approved rider identities and training,
dispatch personnel, pickup arrangements (existing checkout stores destination
address, not a distinct verified seller pickup address), jurisdiction-specific
driver/privacy/insurance rules, and mobile distribution/signing. No new
commercial fee or courier-payout rule was introduced. Do not enable a live
payment provider or merge/deploy from this draft.
