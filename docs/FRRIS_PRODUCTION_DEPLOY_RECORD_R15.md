# FRRIS production deploy record: r15 (Abliner hardening r6–r6.2 and the Internal-plan Subscription view, backend and frontend, all billing features OFF)

**Date:** 2026-11-29 (UTC). **Host:** `deploy@172.236.139.113`. **Owner instruction:** 2026-11-29: release r15 (backend and frontend) with all billing flags OFF; then redo the NOVAREX backfill once the deploy is fully green.

**Status of this record:** written in two parts. Sections 1–5 (code, tests, migrations, rollback plan, server checks) were committed **before** the deploy. The later sections were added afterwards.

**Not done, by instruction:** `ABLINER_PAYMENTS_ENABLED` and `BILLING_ENFORCEMENT_ENABLED` stay off and `BILLING_VIEW_GRACE_DAYS` stays unset; no Abliner key or webhook secret is entered (the owner does that after r15 with `set_abliner_secrets.py`, because the cutover rewrites `compose.active.json`); Abliner is not called; the reconcile cron is **not** installed; certbot, the r10–r14 rollback files, `nova-ops` contents and the held cleanup items (old images, `images.tar.gz`, build cache) are untouched. Session 2's test-only branch is not part of r15.

## 1. Code and tags

| | Backend | Frontend |
|---|---|---|
| Pre-checks | `main` = `origin/main` = `5bc2555` (contains r14 `e7e76d1` and the billing phase 1 docs); repo clean | `main` = `origin/main` = `0b58dce` (r13, live); repo clean |
| Given branch tip | `fix/r6-abliner-hardening` = **`274520ffea5f5a842aec13a91b6e76b41fe1287b`** (code tip `2641995`, then one docs commit), as given; based on `5e214cb` | `fix/r6-internal-subscription-view` = **`0febba4808899d90c2a1a2a716b2a8a01ea30e84`**, as given; based on `0b58dce` |
| Branch commits | `6aa3fed` r6-1 one amount rule; `6c125f9` r6-2 409 `request_in_progress` → `pending_unknown`; `2e20e7e` r6-3 webhook settles deposits only; `7890b92` r6-4 `?id=` fallback; `742eada` r6.1-1 amount limits; `c320ce1` r6.1-2 reconcile uses only our own deposit; `55b6094` r6.1-3 `no_plan`; `66678db` r6.2-1 unexpected type goes to review; `2641995` r6.2-2 billing-calendar months in the grant test; docs `974bd66`, `19b6bf7`, `274520f` | `38fd506` r6-5 nothing to buy on an Internal plan, "Not counted yet"; `0febba4` r6.1-3 test |
| Migrations | **none** (no file under `app/db/migrations/versions` changed since r14; no revision has `down_revision = e8a0c2d4f6b1`); production head stays `e8a0c2d4f6b1` | — |
| Merge (`--no-ff`) | **`96c0ed99729908b4df1f070417539229e02743c8`**, no conflicts (`docs/ABLINER_PAYMENTS_RELEASE_RECORD.md` auto-merged); differs from `274520f` only in the phase 1 docs already on `main` (`docs/ABLINER_PAYMENTS_RELEASE_RECORD.md`, `docs/ops/*`) | **`c1b28e6a479d5a486c0abbadcd5a1d3cc75c0e1d`**; tree equal to `0febba4` |
| Tag `firris-science-2-r15` | at `96c0ed9` (the deployed backend commit) | at `c1b28e6` |
| Pushed | `main` and the tag only (the branches were not pushed) | same |

The deployed images are built from `96c0ed9` and `c1b28e6` (`git archive`), so the tags are exactly the deployed code.

## 2. Suites (on the merged `96c0ed9` / `c1b28e6`, one after another, each under a 45-minute timeout)

| Suite | Result |
|---|---|
| Backend compile | clean |
| Unit, enforcement OFF | **1,434 passed** |
| Unit, enforcement ON | **1,434 passed** |
| Integration (PostGIS, upgrade from `eb3a25ef583f` + seed + `upgrade head` + schema verify), enforcement OFF | **585 passed** |
| Integration, enforcement ON | **585 passed** |
| Migration round trip | head `e8a0c2d4f6b1` (one head), verify OK → `alembic downgrade c5e7a9b1d3f6` → current `c5e7a9b1d3f6`, only the pre-existing `payments` table left → `upgrade head` → `e8a0c2d4f6b1`, verify OK |
| Packaging | PACKAGING REGRESSION PASS |
| OpenAPI (BFF) | `5d8bafb62fd85f7be847c6056125e357ffd4e85e625f879e354e6f3638f8ebc0` (**unchanged from r13/r14**) |
| Frontend | typecheck, `api:check`, build pass; **309/309** |
| Nginx config test | Phase A (section 6): edge files unchanged; the new gateway image passes `nginx -t` |

Compared with r14: +6 unit tests (1,428 → 1,434; the r14 cron-docs commit added 1 of them), +138 integration tests (447 → 585), +6 frontend tests (303 → 309). Logs: `~/frris-guide-data/r15-suites/`.

## 3. What changes in production

- **Backend image** on api, worker and bff. With `ABLINER_PAYMENTS_ENABLED` unset, payment creation stays `404 payments_unavailable`; the webhook still answers `503 webhook_not_configured` (no secret); the reconcile code only runs from the (not installed) cron. The r6 changes therefore have no live effect until the owner enters the key and secret.
- **Frontend image** on the gateway. For a subscription on an Internal plan, My subscription no longer shows price, buy, upgrade, renewal or extra storage; it shows "Not counted yet" where usage is not counted and one consistent storage figure. With NOVAREX not backfilled (production has only the test organization's subscription) the visible change appears after the backfill in step 5.
- Edge nginx (`app.conf`, `frontend-app.conf`, `default-server.conf`) and the gateway's r10 `gateway.conf` mount are **unchanged**. No schema change. No setting changes.

## 4. Rollback plan (stated before deploying)

1. **Automatic, during the cutover:** if any check inside `cutover.py` fails after activation, it restores `rollback/compose.previous.json` (= the live r14 `compose.active.json`: backend `nova-georisk-backend:rollback-before-r15` = r14 `sha256:1f7f13b55d4b…`; frontend `nova-georisk-frontend:rollback-before-r15` = r13 `sha256:565724b1cefa…`) for **api, worker, bff and gateway**, and reloads both nginx.
2. **Automatic, after the cutover:** if any post-deploy check (smoke, scoping, downloads, flags-off billing, webhook, equality) fails, `rollback.sh` is run at once in tmux: the same compose for all four services, both nginx reloaded, health waited for, `compose.active.json` written back. No schema step: there is no migration, so the schema stays `e8a0c2d4f6b1`, which r14 runs on.
3. **Data written by r15** is r14-compatible: the same tables and columns.
4. **Last resort:** restore the cutover's dump (`backup/production-<stamp>.dump`) or the off-server copy `~/nova-backups/20261129-pre-r15/production-db-20261129-pre-r15.dump`, with `pg_restore --clean` into `nova_georisk_firris_2f1b2dc`, with the services stopped.
5. **Artifacts:** base archive while running plus incremental while stopped; restore by extracting the base and then the incremental, both with `--listed-incremental=/dev/null`.
6. **Backfill (step 5)**, if NOVAREX sees anything it should not: the audited undo from billing phase 1 (`undo_backfill.sql` via `run_undo.sh`, audit `subscription.backfill_undo`), dry run then apply, in tmux.

**Fresh off-server backup before the deploy** in the workstation's `~/nova-backups/20261129-pre-r15/`:
- DB dump 4,990,109 B, 43 TABLE DATA entries, `pg_restore --list` OK;
- SHA-256 `7bcad6103553428c47a27c5820daa4f51a0b1ff27ad95d708cff9f7a6fcb6497` (the server stream equals the local copy);
- read-only CSV snapshots of `organizations` (2), `organization_subscriptions` (1), `organization_engine_entitlements` (1), `organization_memberships` (4), `billing_plans` (14), `billing_plan_prices` (19), `credit_ledger_entries` (0), `payment_intents` (0), `subscription_requests` (0); `platform_audit` 50 rows, latest 2026-11-28 15:17:27 UTC; all in `SHA256SUMS`.
- **Config backup:** the live `compose.active.json` holds the service secrets inline, so it is **not** copied off the server; its copy is `rollback/compose.previous.json` (mode 600) in the release folder, checked with `cmp`. The edge nginx files are unchanged and equal `main` (hashes in section 5).

## 5. Server checks (read-only, before the deploy)

- api, bff, worker at `e7e76d1` (r14), image `sha256:1f7f13b55d4b…`; gateway `0b58dce` (r13), `sha256:565724b1cefa…`; all healthy, 0 restarts; compose project `firris-release-2f1b2dc`.
- api `/health` 200; app 200; worker `inspect ping` 1 node online.
- Alembic `e8a0c2d4f6b1`.
- Flags: `BILLING_ENFORCEMENT_ENABLED=false` only; no `ABLINER_*`, grace or seller variable in any container.
- Reconcile cron not installed (0 lines). No tmux sessions.
- `set_abliner_secrets.py` present in `billing-phase1-20261128/`, mode 600, SHA-256 `fbeb04f530708d4d…` (unchanged).
- Disk before: 8,642,707,456 B free (83 % used). Memory: 985 MB available, swap 378 MB used of 2,543 MB.
- 0 tasks queued or running.
- **Edge nginx:** installed `app.conf` `3bbe53c16d0a…`, `default-server.conf` `216a0b8ddffd…`, `frontend-app.conf` `a8713ff2223a…`; each equals `deploy/nginx/production-edge/` on `main`, and `deploy/` is unchanged between `e7e76d1` and `96c0ed9`. Nothing on the edge is touched in r15.
