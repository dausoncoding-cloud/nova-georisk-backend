# Abliner Mobile Money payments: release record

Branch `feat/abliner-payments` (backend and frontend). Backend rebased on `main` `2f90ed0` (r12, tag `firris-science-2-r12`; see §4.4). Design: `docs/ABLINER_PAYMENTS_PLAN.md`.
**Not merged, not deployed.** The independent review's findings and their fixes are in §4; the reviewer re-verifies before merge.

Ships switched off: `ABLINER_PAYMENTS_ENABLED=false`. Billing enforcement is unchanged.
Secrets come only from the server environment (`ABLINER_API_KEY`, `ABLINER_WEBHOOK_SECRET`), set by the owner over SSH. No value appears in code, tests (placeholders `tsl_live_TEST…`, `whsec_TEST…`), logs, API responses or the console.

## 1. Production request path (from the r8 nginx audit)

`https://app.novageorisk.com/api/*` → edge `frontend-app.conf` on the app host → **BFF directly**. The gateway (`gateway.conf`) is **not** on this path today.

The BFF route is therefore self-sufficient (B2): its own rate limit, size cap and header allowlist. Since the security review (L8) the edge also has an exact-match `location = /api/v1/webhooks/abliner` with `client_max_body_size 64k` (B1e), so an oversized body is refused before the edge buffers it. The gateway location (B1) is kept as defence in depth in case routing changes. Nothing relies on it.

## 2. Security-review list (rows B1–B12, every hunk in a shared or security-sensitive file)

| # | File and hunk | Milestone | What | Failure behaviour |
|---|---|---|---|---|
| B1 | `deploy/nginx/conf.d/gateway.conf` line 3 (`limit_req_zone … nova_gateway_webhook 5r/s`) and lines 76–101 (`location = /api/v1/webhooks/abliner`, before `^~ /api/`) | M2 | **Not on the production path.** POST only (else JSON 404), burst 20, `client_max_body_size 64k`, to the BFF. Blanks `Cookie`, `Authorization`, `X-Internal-Secret`, `X-Nova-User-Id`, `X-Nova-Organization-Id`, `X-Nova-Role`, `X-Nova-Session-Ref`. Checked with `nginx -t` in nginx 1.27. | Fails closed |
| B1e | `deploy/nginx/production-edge/frontend-app.conf`: `location = /api/v1/webhooks/abliner` before `^~ /api/` | Review L8 | **On the production path.** `client_max_body_size 64k` at the edge; same BFF upstream; blanks `Cookie`, `Authorization` and every identity header. `tests/unit/test_upload_limits.py` allows exactly one 64k per file, inside this location; 20m/50m rules unchanged (M1). Checked with `nginx -t` in nginx 1.27. | 413 at the edge |
| B2 | `app/bff/main.py`: line 17 (import `JSONResponse`); line 23 (`webhook_limit` import); line 44 (`client_ip` import); lines 357–398 (`ABLINER_WEBHOOK_PATH`, `abliner_webhook`), **before** the `@app.api_route("/api/v1/{path:path}")` session proxy. New file `app/bff/webhook_limit.py`. | M2, M3 step 1 | **The production entry point and the only route without a session, CSRF or cookies**: exact path, POST only. `tests/unit/test_bff_webhook_route.py` fails if any other route is exempt. Rate limit in Redis: 30 per 10 s per source (`client_ip` behind trusted proxies, else "unknown"), 300 per 10 s in total; fails open to the HMAC check. Size cap: a declared `Content-Length` over 64 KB, or a streamed body over 64 KB, gets 413. It forwards only the raw body, `content-type` and the three `x-webhook-*` headers, plus the internal secret, to `http://api:8000`. It holds no Abliner secret, sets no user headers, and returns at most 2 KB of the upstream reply. | 413 / 429; an upstream error gives 502; never authenticates a user |
| B3 | `app/services/sessions/client_ip.py` lines 32–37 | M3 step 1 | Fix: if the direct peer cannot be parsed, return `None`. `X-Forwarded-For` is never trusted on its own. This was found by the BFF rate-limit test. It also applies to the sign-in history, where it only narrows what is trusted. | Fails closed (no IP) |
| B4 | `app/api/v1/endpoints/abliner_webhooks.py` (new); `app/api/v1/router.py` +2 imports, +2 includes | M2 | `verify_internal_secret`, then an HMAC-SHA256 over `"{ts}.{rawBody}"` (bytes, `hmac.compare_digest`), ±300 s, and a dedupe on `x-webhook-id` (savepoint insert). Service context with no principal. Not in the OpenAPI schema. | 401 / 503; unverified data is never settled |
| B5 | `app/services/abliner/client.py` (new) | M1 | Bearer key from `SecretStr`, signed deposits, one attempt, the same `Idempotency-Key` on any operator retry, timeouts of 5 s connect and 15 s read. `repr` and errors never show the key. | No secret in logs or errors |
| B6 | `app/services/abliner/settlement.py` (new), `webhooks.py`, `reconcile.py`; `app/services/billing/payments.py` (`record_test_payment`, new function; existing functions unchanged) | M2, M3, review M3/M5/L4 | Row lock on the intent. **The transaction must be the intent's own** (`belongs_to`): its `customer_reference` equals our reference, or, with no reference, its id equals the intent's `abliner_tx_id`; reconciliation picks that transaction first (M3). Then amount and currency are checked, and the existing payment service runs with actor `system:abliner` and key `abliner:<intent>`. A `completed` after `expired` or `failed` goes to review. A completed intent that hears a reversal, refund, failure or unknown event goes to review with an `abliner.alert` audit row (M5). A transaction id shared by several intents settles none (L4). A test intent records purpose `test`: no credits, no ledger line. | Not the intent's, a mismatch, or a shared id: `review`, no credits |
| B7 | `app/models/billing.py` lines 22, 141–142 (purpose `test` added to `PAYMENT_PURPOSES` and `ck_payment_purpose`); migration `d7f9b1c3e5a8`; migration `f3b5d7e9a1c4` (review M4) | M3 | Widens one CHECK constraint. Downgrade refuses while test payments exist (payments are append-only). `f3b5d7e9a1c4` drops `payment_intents.phone_sha256`; its downgrade re-adds the column nullable (the hashes were never kept). | — |
| B8 | Customer endpoints `/api/v1/billing/abliner/{offers,payments,payments/{id}}` (new) | M1 | Only owners and admins create payments; members can see offers. Organisation-scoped (another organisation gets 404). Behind the flag; Idempotency-Key per the A1 rule; 5 per organisation per 10 minutes; one open intent per subscription and purpose (unique index). Phone numbers are stored masked only (review M4: the unsalted hash is dropped). An Idempotency-Key replay with a different (masked) phone is 409 (L7). The operator's test intent, test payment and its reversal are not in the customer's lists (404 by id; L5). | 403 / 404 / 409 / 429 / 503 |
| B9 | Console `/api/v1/platform-admin/mobile-payments*` and `/integrations*` (`app/api/admin_platform/router.py`, appended) | M2, M3 | Platform admin only (A17). The integrations API has GET and one POST, `…/{name}/test`: audited `integration.test`, at most once per 30 s (row lock), and it returns a result code only. There is no field that could carry a value; a test asserts the placeholder key, secret and balance never appear. GEE runs in a subprocess and its output is discarded; the key file is never read. | 403 / 404 / 429 |
| B10 | `app/services/platform_admin/overview.py` lines 17, 24, 123–124, 165–166 | M2 | Adds the customers-table flag "Payment review" (unresolved review intents). Read only. | — |
| B11 | `app/core/config.py` line 12 (`SecretStr` import), lines 140–151 (seven `abliner_*` settings) | M1 | Flag defaults to `false`; secrets are `SecretStr` and empty by default. | Missing secrets: 503 on create and webhook |
| B12 | Operator CLIs `app/services/abliner/cli.py` (`reconcile`, `test-payment`), `app/services/integrations/cli.py` (`check`) | M2, M3 | Run inside the API container only. `test-payment` is a dry run unless `--apply`, needs a live platform-admin grant, takes the phone at a prompt and never prints it in full; audited `abliner.test_payment`. `check` prints names and result codes as JSON. | Refuses with a code |

Logging rule (owner): log lines carry only the intent ID and the Abliner ID. Never phone numbers, raw webhook bodies or headers.

Other shared files, one line each: `app/models/__init__.py` and `app/db/migrations/env.py` (register `abliner`).

## 3. Turn-on checklist (owner)

1. Deploy with `ABLINER_PAYMENTS_ENABLED=false`. Run the migrations (`d7f9b1c3e5a8` then `f3b5d7e9a1c4` on `c5e7a9b1d3f6`; with the decisions branch, `e8a0c2d4f6b1` follows). Install the edge files with the new webhook location (B1e) and its rate-limit zone: `production-edge/frontend-app.conf` **and** `production-edge/app.conf` (the zone `nova_release_webhook` is declared there). Then:
   - run `nginx -t` in the edge container and reload only if it passes (no restart);
   - **confirm the installed edge files are the repository's:** `sha256sum` of each installed file equals `sha256sum` of the same file at the deployed commit (`git show <commit>:deploy/nginx/production-edge/<file> | sha256sum`). Record both hashes in the deploy record.
2. **Edge check (read-only):** a `POST` with a body over 64 KB must get 413 from the edge. an empty `POST https://app.novageorisk.com/api/v1/webhooks/abliner` must return `401 {"status":"rejected","code":"invalid_signature"}`. That reply comes from the BFF route (edge → BFF directly), not the SPA and not the session proxy's "Authentication required". A `GET` (or any method but `POST`) on the same path must get **403 from the edge** (`limit_except POST`, round 4 item 5). `api.novageorisk.com` must still return 404 for everything but `/health`.
3. Over SSH, set `ABLINER_API_KEY` and `ABLINER_WEBHOOK_SECRET` in the server environment file, then `docker compose up -d api worker`. The BFF needs neither.
4. `docker compose exec api python -m app.services.integrations.cli check`: Abliner must be `"test": "connected"`. Then check the console's NOVA ARI → Integrations → Test connection.
5. In the Abliner dashboard, set the webhook URL `https://app.novageorisk.com/api/v1/webhooks/abliner`. It is also sent with each deposit.
6. Install the reconciliation cron. On the production server use exactly the tested command and line in `docs/FRRIS_PRODUCTION_DEPLOY_RECORD_R13.md` §14 step 5 (fix round r5, item 5):

   ```
   */10 * * * * flock -n /tmp/abliner-reconcile.lock sh -c 'date -u -Iseconds; c=$(docker ps -q --filter label=com.docker.compose.project=firris-release-2f1b2dc --filter label=com.docker.compose.service=firris-2f1b2dc-api --filter health=healthy); n=$(echo $c | wc -w); if [ "$n" -ne 1 ]; then echo "RECONCILE-FAILED: $n healthy api containers"; exit 1; fi; docker exec "$c" python -m app.services.abliner.cli reconcile --apply || { r=$?; echo "RECONCILE-FAILED: exit $r"; exit $r; }' >> /home/deploy/nova-ops/logs/abliner-reconcile.log 2>&1
   ```
   **Confirm both crons exist on the server** (`crontab -l` as the deploy user): the Abliner reconciliation line above, and the daily IP purge `python -m app.services.sessions.cli purge --apply` (docs/PLATFORM_SUBSCRIPTIONS_RELEASE_RECORD.md step 1b). After the first run, check `/home/deploy/nova-ops/logs/abliner-reconcile.log` has an entry.
7. **Live test (TZS 500, 0 credits):**
   - **Test organization first (fix round r5, item 6), only for this test:** `… python -m app.services.billing.cli create-test-organization` (dry run), then `… create-test-organization --reason "TZS 500 Abliner live test" --apply`. It creates `nova-payments-test` ("NOVA ARI payment test (not a customer)") with **no members, no engine access, no projects** and one Active `frris_wrris.internal` subscription (source `test-organization`), audited, and prints that `subscription_id`. Safe to repeat (same IDs); it refuses an existing organization it did not create. Code and rules: `app/services/billing/test_organization.py`. Use its `subscription_id` below, never a customer's.
   - Run `… python -m app.services.abliner.cli test-payment --subscription-id <id> --admin-email <your NOVA ARI e-mail> --operator "<name>"`. It's a dry run first; then add `--apply` and type the phone at the prompt.
   - Approve it on the phone. Expect:
     - the payment's status is `completed`;
     - a payment exists with purpose `test`, a note beginning "TEST:" and actor `system:abliner`;
     - **no** credit-ledger line;
     - the Integrations page shows the last webhook.
   - If the deposit returns 401, switch the request signing to the API key per plan decision (1) and retest.
   - Reverse the test payment in the console with a reason.
8. **Before the flag (review M2):** with `feat/subscription-client-decisions` merged, run `python -m app.services.billing.cli apply-catalogue` (read the dry run), then `apply-catalogue --apply`. Until then every offer answers `catalogue_not_applied` and nothing can be charged. The dry run lists `catalogue_version 1 → 2` for every plan.
9. Set `ABLINER_PAYMENTS_ENABLED=true` and restart `api`.
10. Make one real top-up yourself, then announce.

**Rollback:** set the flag to `false` and restart `api`. Payments already in flight still settle through webhooks and reconciliation.

**Key rotation:** set the new value(s) over SSH and restart `api` and `worker`. Run `integrations.cli check`, update the webhook secret in the Abliner dashboard at the same moment, then revoke the old key.

## 4. Independent security review (2026-11-27): findings and fixes

The reviewer worked read-only on the merged tree (main + both branches). Fixed on this branch unless marked
"decisions" (`feat/subscription-client-decisions`, release record `docs/PLATFORM_SUBSCRIPTIONS_RELEASE_RECORD.md` §6.4).

### 4.1 Must fix before merge

| Finding | Fix | Where | Tests |
|---|---|---|---|
| H1 viewing grace on by default; the sweep closed viewing/downloads with enforcement off | Decisions branch: default `None`; `BILLING_VIEW_GRACE_DAYS=2` only via the server environment at Phase B; the sweep skips the grace while enforcement is off | `app/core/config.py`, `app/services/billing/statuses.py` (`grace_days_in_force`) | `test_expiry_decisions.py::test_h1_*` (expired and cancelled, 10 days old, grace unset and set, dry run and apply) |
| M1 r10 gate `test_upload_limits.py` failed on the merged tree (64k in gateway.conf) | Rebased on main; the test allows exactly one 64k, inside `location = /api/v1/webhooks/abliner`; 20m/50m rules unchanged | `tests/unit/test_upload_limits.py` | `test_64k_only_inside_the_abliner_webhook_location[both files]` |
| M2 Mobile Money could charge v1 prices before `apply-catalogue --apply` | Decisions branch: plans carry the catalogue version; offers and intents refuse `catalogue_not_applied` for an older one; checklist step 8 | `app/services/billing/catalogue.py`, `app/services/abliner/intents.py` | `test_abliner_payments.py::test_m2_mobile_money_never_charges_v1_prices`; the offer test no longer depends on test order |
| M3 reconciliation accepted a reference-less transaction; settlement did not check the transaction id | `settlement.belongs_to`: our reference, or (no reference) our `abliner_tx_id`; anything else that reports a result goes to review with no credit; reconciliation picks our transaction first | `settlement.py`, `reconcile.py` | `test_m3_*` (reference-less completed deposit of TZS 100,000 does not credit; a foreign reference does not; our own id settles even when not first) |
| M4 reversible unsalted phone hash, never read | Column and writes dropped; migration `f3b5d7e9a1c4` with a nullable re-add on downgrade; masked phone only | `phone.py`, `intents.py`, `models/abliner.py`, migration | migration round trip; `test_phone_is_masked_and_never_hashed`; `test_l7_*` asserts no hash attribute |

### 4.2 After merge, before enabling payments: done on this branch (small)

| Finding | Fix | Tests |
|---|---|---|
| M5 reversal/refund/unknown event for a completed intent ignored | Review queue plus an `abliner.alert` audit row; credits stay until NOVA ARI reverses the payment in the console. Late `pending`/repeated `completed` stay quiet. Abliner's documentation lists no reversal, refund or chargeback event (checked 2026-11-27), so this guards undocumented or future events. The console's `SecurityAlert` table is sign-in only (`kind IN ('new_device')`, a user required), so the alert is an audit row plus the existing "Payment review" customer flag and queue, not a new table. | `test_m5_*` (4 event shapes; quiet cases) |
| L3 unauthenticated rejections wrote the Integrations status on every request | At most once a minute, and never over an authenticated error less than a day old (`integration_status.unverified_error`) | `test_l3_*`; `test_duplicates_and_signatures` updated |
| L4 `one_or_none` on a non-unique `abliner_tx_id` | Ordered lookup; a shared id sends every matching intent to review and settles none | `test_l4_*` |
| L5 the operator's test payment was visible to the customer | Hidden from `/billing/abliner/payments` (404 by id) and `/billing/payments` (with its reversal); decisions branch: the customer receipt route 404s for a TEST receipt; the console keeps all | `test_l5_*`, `test_operator_test_payment_*`, `test_receipts.py` |
| L7 replay ignored the phone | 409 `idempotency_key_reused` on a different phone. Only the masked phone exists (M4), so two numbers with the same first 4 and last 3 digits replay the first intent; its push already went to the first number. | `test_l7_*` |
| L1 phone not cross-checked at settlement | **Not applicable.** Abliner's documentation (`https://abliner.net/docs`, checked 2026-11-27) sends no payer phone or MSISDN in the webhook `data` or in transaction items (`recipient` is null for deposits and undefined). Revisit if Abliner adds one. | — |
| L8 the edge buffered webhook bodies up to 20 MB | Edge exact-match location, 64k (B1e) | `test_64k_only_inside_the_abliner_webhook_location` |

Note from the same documentation check: the main `GET /api/v1/transactions` example has no `customer_reference`. Reconciliation then matches on our stored Abliner id. A transaction that matches neither goes to review, never a credit. More reviews are possible, never a wrong credit; watch the queue after the live test.

### 4.3 Accepted as recorded low risks (owner, 2026-11-27)

- L2: `x-webhook-id` is not covered by the HMAC. A captured signed body could be replayed under a new id within ±5 minutes. Settlement is idempotent, so at most an extra event row or a repeated review audit.
- L6: the 5-per-10-minutes organisation limit is count-then-insert, so parallel requests can exceed it; the one-open-intent unique index still bounds it.
- L9: the receipt GET freezes the seller identity (a write on GET, no CSRF); the only effect is freezing it early.

### 4.5 Independent review, round 4 (2026-11-28): fixes

Each is its own commit with a test that fails before and passes after (item 6 is test-only, see its row).

| Item | Change | Files | Test |
|---|---|---|---|
| 1 Settlement error left the payment to the cron | Event kept as `error` and answered **503**; a redelivery of an `error` row is processed again (row FOR UPDATE); any other stored outcome stays a duplicate; settlement idempotent per intent | `app/services/abliner/webhooks.py`, `app/api/v1/endpoints/abliner_webhooks.py` | `test_abliner_webhooks.py::test_r4_1_a_settlement_error_is_retried_by_abliner_and_settles_exactly_once` |
| 2 Swept tasks were not refunded | Sweeper's `StaleTaskError` maps to cause `stale_task`, always refunded through `refund_failed_task` (key `refund:<task id>`), only on RUNNING/QUEUED → FAILED; a late worker discards its result; COMPLETED never refunded; OFF unchanged (nothing charged) | `app/services/billing/refunds.py`, `app/workers/celery_tasks.py`, `app/services/tasks/stale_sweeper.py` | `test_stale_task_sweeper.py::test_enforced_stale_task_is_failed_cleaned_and_refunded_once`, `::test_a_swept_task_is_never_refunded_twice`, `::test_a_completed_task_is_never_refunded`, `::test_unenforced_…_no_ledger_entries` |
| 3 `BILLING_VIEW_GRACE_DAYS` unvalidated | Unset or a whole number ≥ 1, otherwise start-up is refused with a clear message (decisions branch) | `app/core/config.py` | `tests/unit/test_billing_view_grace_setting.py` |
| 4 Missing currency taken as TZS | No currency → review "no currency reported", no credit (webhook and reconciliation). Abliner documents `"currency"` in webhook `data` and in the lookup form of `GET /transactions` that reconciliation uses | `app/services/abliner/settlement.py` | `test_abliner_webhooks.py::test_r4_4_*` (2) |
| 5 Edge webhook location | `limit_except POST { deny all; }` and its own zone `nova_release_webhook` (5 r/s, burst 20) declared in `production-edge/app.conf`; `gateway.conf` already POST-only with its own zone (unchanged, now asserted). `nginx -t` OK for both; throwaway running edge: GET/HEAD/PUT/DELETE 403, POST passed upstream, 70 KB POST 413 | `deploy/nginx/production-edge/frontend-app.conf`, `deploy/nginx/production-edge/app.conf` | `tests/unit/test_upload_limits.py::test_r4_5_*` |
| 6 Reference-less event through the webhook | Test-only. No reference and an id that is not ours → stored `ignored`, payment untouched, no credit (no intent to put in review); our id with someone else's reference → review, no credit. The webhook path already behaved so before M3 | — | `test_abliner_webhooks.py::test_r4_6_*` |
| 7 Nits | Model comment (no SHA-256); `scripts/verify_phase05_schema.py` asserts the **migrated** column is gone (fails at `d7f9b1c3e5a8`, passes at head); migration docstring: downgrade re-adds a NULLABLE column | `app/models/abliner.py`, `scripts/verify_phase05_schema.py`, `f3b5d7e9a1c4_…py` | the schema verify in every integration run and round trip |

Test counts (sequential, one suite at a time, 2026-11-28; integration through `docker-compose.test.yml up`: seed, upgrade to head, `verify_phase05_schema.py`, then pytest):

| Branch @ commit | Unit OFF | Unit ON | Integration OFF | Integration ON | Migration round trip |
|---|---|---|---|---|---|
| feat/abliner-payments @ 53730d5 | 1414 passed | 1414 passed | 376 passed | 376 passed | head f3b5d7e9a1c4 → c5e7a9b1d3f6 → head, schema verified both ways, `phone_sha256` absent at head, present at d7f9b1c3e5a8 |
| feat/subscription-client-decisions @ 0b50d03 | 1425 passed | 1425 passed | 418 passed | 418 passed | head e8a0c2d4f6b1 → c5e7a9b1d3f6 → head, schema verified both ways, single head |

No failures, no skips added, no assertion weakened. `nginx -t` (nginx:1.27-alpine, throwaway container, stub certificates) passes for `deploy/nginx/production-edge/*.conf` and for the gateway `deploy/nginx/conf.d/*.conf`. OpenAPI regeneration changes nothing on either head. The docs-only commit after these runs changes no code.

### 4.6 Fix round r6 (2026-11-28): reconcile and webhook hardening

Branch `fix/r6-abliner-hardening` off `main` `5e214cb` (r14). Each item is its own commit with tests that fail before and pass after, except where a row says a test is a guard that already passed. No assertion was weakened, and Abliner was never called.

| Item | Change | Commit | Files | Test |
|---|---|---|---|---|
| 1 Amount handling | One rule, `settlement.amount_of`, for reconciliation and the webhook. It uses `data.amount`; if that is missing, `amount_cents / 100` only when it divides evenly. If both are present and disagree, or neither is usable (missing, fractional, not a number), the intent goes to review with the reason and gets no credit | `6aa3fed` | `app/services/abliner/settlement.py`, `reconcile.py`, `webhooks.py` | `test_abliner_webhooks.py::test_r6_1_reconcile_amount_handling[*]`, `::test_r6_1_webhook_amount_handling[*]` (amount only, amount_cents only, uneven amount_cents, both equal, both different, neither), `::test_r6_1_amount_rule` |
| 2 Deposit-create 409s | `409 request_in_progress` is treated as an uncertain outcome: the intent stays `pending_unknown` and reconciliation decides. `409 idempotency_conflict` stays a definite rejection (`failed`, `payment_in_progress`) and writes the audit entry `abliner.idempotency_conflict`. HTTP 200 and 201 are both success (no code change was needed; the tests confirm it). The operator test payment follows the same rules | `6c125f9` | `app/services/abliner/client.py`, `intents.py` | `test_abliner_payments.py::test_r6_2_*` (4), `tests/unit/test_abliner_client.py::test_r6_2_*` (2). The 200/201 tests passed before too, so they only confirm existing behaviour |
| 3 Deposits only | The webhook stores `withdrawal.*` events, and any event whose `data.type` is not `"deposit"`, with outcome `ignored`; these never settle, review or alert. As a result `checkout.paid` (no `data.type`) is now always ignored | `2e20e7e` | `app/services/abliner/webhooks.py`, `docs/ABLINER_PAYMENTS_PLAN.md` | `test_abliner_webhooks.py::test_r6_3_non_deposit_events_are_stored_ignored_and_never_settle[*]` (5, including a `withdrawal.completed` carrying our reference), `::test_r6_3_a_withdrawal_never_touches_a_completed_payment` |
| 4 Lookup by Abliner id | When the reference and idempotency-key lookups return nothing and the intent has an `abliner_tx_id`, reconciliation tries `GET /transactions?id=<abliner_tx_id>`. It keeps only items whose `id` equals ours; settlement then refuses an id match that carries someone else's reference (it goes to review) | `7890b92` | `app/services/abliner/client.py`, `reconcile.py` | `test_abliner_webhooks.py::test_r6_4_reconcile_finds_our_transaction_by_abliner_id[*]`, `::test_r6_4_an_id_match_with_another_reference_never_settles`. Guard tests that already passed before: `::test_r6_4_an_ignored_id_filter_never_hands_over_someone_elses_transaction`, `::test_r6_4_no_id_query_without_an_abliner_id` |

Test counts at `7890b92` (sequential, one suite at a time, 2026-11-28; integration through `docker-compose.test.yml up`: seed, upgrade to head, `verify_phase05_schema.py`, then pytest):

| Unit OFF | Unit ON | Integration OFF | Integration ON | Migration round trip |
|---|---|---|---|---|
| 1434 passed | 1434 passed | 509 passed | 509 passed | head `e8a0c2d4f6b1` → `f3b5d7e9a1c4` → `d7f9b1c3e5a8` (`phone_sha256` present) → `c5e7a9b1d3f6` (`payment_intents` absent) → head; schema verified both ways; one head |

The two points r6 left open (reconciliation did not filter withdrawal-type items, and `reconcile._pick` fell back to `items[0]`) are closed by r6.1, item 2 below.

The docs-only commit that adds this section changes no code.

#### Fix round r6.1 (2026-11-28), on the same branches

Each item is its own commit with tests that fail before and pass after; guards that already passed are named.

| Item | Change | Commit | Files | Test |
|---|---|---|---|---|
| 1 Amount bound | The shared amount rule (`settlement.amount_of`, webhook and reconciliation) works on Decimals and refuses, before any integer is built, an amount whose absolute value is above TZS 3,000,000 (`REPORTED_MAX`, Abliner's documented maximum, equal to `intents.GATEWAY_MAX`) or `amount_cents` above 300,000,000: review with the reason "… is outside what Abliner allows (at most TZS 3,000,000)", no credit, and the event row stores no amount. A signed webhook with `"amount": 1e20`, `"1e400"`, 2^63 or a huge `amount_cents` raised a DataError on the event insert and answered 500; it now answers 200 `ok`. `"1e999999999"` cannot overflow (`copy_abs`, `ArithmeticError` caught) | `742eada` | `app/services/abliner/settlement.py` | `test_abliner_webhooks.py::test_r61_1_*` (webhook 8 cases, reconciliation 7, the rule). 30 failed before; the raw JSON number `1e400` (parsed as infinity) was already refused and is a guard |
| 2 Reconcile tightening | Only our own deposit is used: `customer_reference` equals ours, or no reference and our `abliner_tx_id`; a `type`, when present, must be `deposit`. Otherwise no transaction is handed to settlement: the intent stays open and expires normally, and the Integrations status records `reconcile_foreign_items`. The "first returned item" fallback is removed. Plan §5 updated | `c320ce1` | `app/services/abliner/reconcile.py`, `docs/ABLINER_PAYMENTS_PLAN.md` | `test_abliner_webhooks.py::test_r61_2_a_foreign_item_leaves_the_intent_open_until_it_expires[*]` (5 cases, 10 failed before); guard `::test_r61_2_our_own_deposit_still_settles[*]`. Changed, as they relied on the fallback (expected "review" → "stays pending" plus the foreign status; every no-credit assertion kept, reasons in their docstrings): `::test_m3_a_reference_less_completed_deposit_of_a_common_amount_never_credits`, `::test_r6_4_an_id_match_with_another_reference_never_settles` |
| 3 Subscription without a plan | `intents.offer()` answered `internal_plan` for `plan_key` NULL too, so the subscription page (frontend r6-5) showed "Not paid for" and hid the top-up card and the storage request. A missing plan now answers `no_plan` ("Contact NOVAREX to pay for this."); it is still never charged (POST refused with 409 `no_plan`). Response shape unchanged; no frontend code change. With no plan there is no price, so the top-up card says "Top-ups are not offered for this plan yet" (as before r6) | `55b6094`; frontend `0febba4` (test only) | `app/services/abliner/intents.py` | `test_abliner_payments.py::test_r61_3_a_subscription_without_a_plan_is_not_reported_as_the_internal_plan` (fails before); frontend `InternalPlan.test.tsx` "My subscription without a plan" (fails when fed the old `internal_plan` answer, passes with `no_plan`) |

Test counts at `55b6094` (sequential, one suite at a time, 2026-11-28, 20:49–21:57 EAT):

| Unit OFF | Unit ON | Integration OFF | Integration ON | Migration round trip |
|---|---|---|---|---|
| 1434 passed | 1434 passed | 557 passed | 557 passed | head `e8a0c2d4f6b1` → `f3b5d7e9a1c4` → `d7f9b1c3e5a8` (`phone_sha256` present) → `c5e7a9b1d3f6` (`payment_intents` absent) → head; schema verified both ways; one head |

The docs-only commit that adds this subsection changes no code.

#### Fix round r6.2 (2026-11-29), on the same branches

Each item is its own commit with tests that fail before and pass after; guards that already passed are named. The frontend is unchanged (`0febba4`).

| Item | Change | Commit | Files | Test |
|---|---|---|---|---|
| 1 Unexpected type is never silent | The type is compared case-insensitively after trimming (`settlement.unexpected_type`), so `Deposit` and ` deposit ` settle as deposits. A webhook event (`event_kind`) or a reconciliation item (`_ours`, `_pick`) that is ours (our `customer_reference`, or no reference and our `abliner_tx_id`) but whose type is present and is not `deposit` goes to review with no credit and the reason "Abliner reported a transaction of type '<type, cut to 30 characters>' for this payment, not a deposit; nothing was credited.", with an `abliner.review` audit row; the reason shows in the platform-admin review queue. On a payment already completed it raises an `abliner.alert` and keeps the credits. In reconciliation an odd-typed item of ours takes precedence over a proper deposit in the same listing. Events that are not ours stay ignored: `withdrawal.*` event names, a foreign reference (reconciliation records `reconcile_foreign_items`). A missing type is unchanged: accepted by reconciliation; the webhook still ignores an event without `data.type` (r6-3). An empty string counts as a present, unexpected type. This changes r6.1 item 2 for odd-typed items of ours (review instead of expiry). Consequence: such an intent is in review, so a later real deposit does not settle it automatically; a person decides. Plan §5 and the webhook routing line updated | `66678db` | `app/services/abliner/settlement.py`, `webhooks.py`, `reconcile.py`, `docs/ABLINER_PAYMENTS_PLAN.md` | `test_abliner_webhooks.py::test_r62_1_webhook_type_handling[*]` (8 cases: `Deposit`, ` deposit `, `mobile_deposit`, `withdrawal` type, a 48-character type, our id with no reference, `withdrawal.completed` with our reference, foreign reference with an odd type), `::test_r62_1_reconcile_type_handling[*]` (8 cases), `::test_r62_1_an_odd_type_on_a_completed_payment_raises_an_alert_and_keeps_the_credits`. 28 failed before; the `withdrawal.completed` and foreign-reference cases are guards. Moved, because they asserted the old silent outcome for an odd-typed item of ours (expected "ignored"/"expires" → "review"; every no-credit and no-settle assertion kept, a comment at each old place): the r6-3 case `("transaction.completed", "withdrawal")` and the r6.1 foreign cases our-reference-withdrawal, our-id-no-reference-withdrawal and our-reference-other-type. `R61_FOREIGN` gains the case other-reference-odd-type |
| 2 Date-dependent grant test | `test_billing_credits.py::test_monthly_grant_runs_once_per_month_and_unused_credits_expire` moved the clock by `now + 32` and `now + 64` days. On a 2–5 day window each month (from 21:00 UTC the day before, e.g. 28 Nov 21:00 UTC to 29 Nov 20:00 UTC) the second step skips a billing month, roll-over catches up two months and the test failed with `30 == 20`. It now takes noon on the first of the next two months in the billing time zone (`ledger.period_start(ledger.next_period(...))`) and asserts they are consecutive months. Test only; no assertion changed or removed | `2641995` | `tests/integration/test_billing_credits.py` | Run with the process clock moved (`time-machine` installed only in the throwaway test container, not a project dependency) at today, 2026-11-30 20:59Z and 21:30Z, 2026-12-28 12:00Z, 2026-12-31 21:30Z, 2027-01-31 20:00Z, 2027-02-26 21:30Z, 2027-02-28 21:30Z: before, it failed at today, 28 Dec and 26 Feb; after, it passes at all 8. Siblings (`test_billing_credits`, `test_billing_accounts`, `test_platform_admin`, `test_expiry_decisions`, 73 tests) pass under 2026-12-31 21:30Z, 2027-02-28 21:30Z and 2026-12-28 12:00Z. A grep of the whole suite found no other "now + N days" month assumption; the remaining day counts are about days (`covers_until` today + 30, overdue today + 37/38, session ages) |

Test counts at `2641995` (sequential, one suite at a time, 2026-11-29, 01:42–02:59 EAT):

| Unit OFF | Unit ON | Integration OFF | Integration ON | Migration round trip |
|---|---|---|---|---|
| 1434 passed | 1434 passed | 585 passed | 585 passed | head `e8a0c2d4f6b1` → `f3b5d7e9a1c4` → `d7f9b1c3e5a8` (`phone_sha256` present) → `c5e7a9b1d3f6` (`payment_intents` absent) → head; schema verified both ways; one head |

The docs-only commit that adds this subsection changes no code.

### 4.4 Rebase and tests

- First rebase on `origin/main` `3568318` (r11): no textual conflict. Semantic conflicts resolved: M1 above; `e8a0c2d4f6b1` now revises `f3b5d7e9a1c4` (one linear head).
- Second rebase on `main` `2f90ed0` (r12, 2026-11-27): no textual conflict; `git range-diff` shows every commit patch-identical. r12 adds no migration; each branch still has one Alembic head, linear from `c5e7a9b1d3f6` (`f3b5d7e9a1c4` here, `e8a0c2d4f6b1` on the decisions branch). The r12 stale-task sweeper fails tasks through the existing `persist_worker_failure` / `refund_failed_task` path, so no code change was needed. Two test-only fixes, no assertion changed:
  - r12's `tests/integration/test_stale_task_sweeper.py` was written where the suite never ran with enforcement ON; its unsubscribed tenants got 402 `subscription_required`. The "unenforced" test now pins enforcement OFF; the others subscribe exactly when enforcement is ON.
  - `test_plan_payment_reactivates_and_extends_but_never_lifts_a_suspension` (on main since 2f50c14) used `date.today()` (container UTC) while `payments._end_of` correctly uses Africa/Dar_es_Salaam: it failed from 00:00 to 03:00 EAT in both modes (reproduced at 21:17Z). It now takes today on the billing calendar. This flake is on main too.
- Earlier (first rebase): `test_submission_matrix` source-bound enforcement-ON cases inserted a second `frris_wrris` subscription (`uq_subscription_org_family`); they now reuse the tenant's subscription.
- Production `alembic current` (read-only, `docker exec` in the running API container, 2026-11-27): `c5e7a9b1d3f6 (head)`.
- `docker-compose.test.yml` passes `NOVA_TEST_BILLING_ENFORCEMENT` into the container. Engine tenants (FRRIS, source-bound, platform engines) get an Active Enterprise subscription (`tests/integration/billing_fixtures.py`), so the whole suite runs with enforcement ON as well as OFF.
- Test counts after the r12 rebase (sequential runs, 2026-11-27/28; integration through `docker-compose.test.yml up`, which seeds pre-Phase-0 data, upgrades to head and runs `verify_phase05_schema.py` first):

  | Branch head | Unit OFF | Unit ON | Integration OFF | Integration ON | Migration round trip |
  |---|---|---|---|---|---|
  | `feat/abliner-payments` | 1412 passed | 1412 passed | 362 passed | 362 passed | OK (head `f3b5d7e9a1c4`, down to `c5e7a9b1d3f6` and back, verify before and after) |
  | `feat/subscription-client-decisions` | 1412 passed | 1412 passed | 404 passed | 404 passed | OK (head `e8a0c2d4f6b1`, same) |

  Unit and round trip ran on the heads before the date-fix commit, which changes only `tests/integration/test_billing_accounts.py`; integration ran on the final heads, between 00:20 and 01:00 EAT.

