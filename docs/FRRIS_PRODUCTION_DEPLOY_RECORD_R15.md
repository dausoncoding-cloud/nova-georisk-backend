# FRRIS production deploy record: r15 (Abliner hardening r6–r6.2 and the Internal-plan Subscription view, backend and frontend, all billing features OFF)

**Date:** 2026-11-29 (UTC). **Host:** `deploy@172.236.139.113`. **Owner instruction:** 2026-11-29: release r15 (backend and frontend) with all billing flags OFF; then redo the NOVAREX backfill once the deploy is fully green.

**Status of this record:** written in two parts. Sections 1–5 (code, tests, migrations, rollback plan, server checks) were committed **before** the deploy (`42ef06d`). Sections 6–13 were added afterwards.

**Outcome:** r15 is deployed and activated (backend and frontend), with **no rollback**. All billing features are OFF. The Rufiji equality check against result v10 is **EQUAL**. NOVAREX is back on the Internal plan and sees only the Internal view. A workstation power cut after the deploy was recovered with a read-only check (section 11); production was cleanly on r15 throughout.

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

## 6. Phase A (2026-11-29, UTC)

| Step | Result |
|---|---|
| Release folder | `/home/deploy/nova-releases/r15-96c0ed9-20261129`; sources are `git archive` of `96c0ed9` and `c1b28e6`; the checksums of all 14 transferred files are equal on both ends |
| Rollback tags `:rollback-before-r15` | backend = r14 `sha256:1f7f13b55d4b…`; frontend = r13 `sha256:565724b1cefa…`; both equal the live containers' images; `rollback/compose.previous.json` = the live `compose.active.json` = the r14 candidate (`cmp` equal) |
| Build (tmux `r15-build`) | backend `nova-georisk-backend:r15-96c0ed9-20261129` = **`sha256:8ae1d753663cf4bca8bbcc13107aaddb025b576ae5c738ddae70289a099ac22b`** (label `96c0ed9…`), 6 s (dependency layers cached); frontend `nova-georisk-frontend:r15-c1b28e6-20261129` = **`sha256:08e7cffdd2aceab6ae897e1565edda9ef877d0e3ee27401d1fd7339993ef350a`** (label `c1b28e6…`), 68 s; lowest available memory 615 MB |
| Backend image gates | packaging 0 findings; OpenAPI `5d8bafb6…` equals the tested hash; `pip freeze` identical to r10–r14; settings defaults: payments `False`, no Abliner API key, no webhook secret, grace days unset, enforcement `False`, no seller; migration file list identical to the r14 image |
| Secrets in images | no `.env`, `.env.*`, `*.key`, `*.p12`, `id_rsa*` or `*.pem` outside the system CA stores in either image (the frontend's only hit, `/etc/ssl1.1/cert.pem`, is the public CA bundle of the `nginx:1.27-alpine` base, also in r13); no secret-like string in the 77 built frontend files; the frontend image copies only `dist` (multi-stage), the backend packaging check guards its COPY lines |
| Nginx config test | the new gateway image with the r10 `gateway.conf` on the release network: `nginx -t` OK; edge files unchanged (section 5) |
| Candidate | only the four images differ from r14 (asserted); enforcement `false`; **no** `ABLINER_*`, `BILLING_VIEW_GRACE_DAYS` or `SELLER_*` key in any service (stricter than the template, as no key is entered yet) |
| Diag worker | healthy in 15.8 s, no version mismatch, 0 tasks received; its one Redis key `_kombu.binding.diag_noop_r15_20261129t092000z` (db 3) was shown, then deleted by name after the cutover; none left; Celery queue length 0 |

## 7. Phase B (tmux `r15-cutover`)

- Artifacts base archive (services running): 1,492,963,177 B in 263.1 s.
- Gates: broker empty, worker idle. Quiesced at 09:25:40.
- Dump `production-20261129T0921Z.dump`: 4,990,109 B, 43 TABLE DATA entries, SHA-256 `36c1f5e0870af226…`. Artifacts incremental 12,642 B.
- Alembic current == heads == `e8a0c2d4f6b1` (no migration).
- New api, bff and worker healthy; **API downtime 50.8 s** (r14: 52.9 s). **Gateway swap 7.5 s**; nginx reloaded; `compose.active.json` updated.
- **Result: activated, no rollback.** (My SSH session dropped while waiting for the cutover; it ran on in tmux. I checked read-only before following it further.)

**Post-checks:**
- api, bff, worker at `96c0ed9`, gateway `c1b28e6`; all healthy, 0 restarts.
- Memory limits (512/448/640/96 MiB) and log limits (json-file, 3 × 10 MB) unchanged.
- `compose.active.json` = the r15 candidate, mode 600.
- Environment: `BILLING_ENFORCEMENT_ENABLED=false` in api, bff and worker; no `ABLINER_*`, grace or seller variable.
- Error lines since activation: api 0, bff 0, worker 0, gateway 0, edge nginx 0.
- **Artifacts restore check:** base + incremental extracted with `--listed-incremental=/dev/null`; identical to the live volume, 4,656 files.
- `backup/SHA256SUMS` written (files only).
- **Off-server copy** in `~/nova-backups/20261129-r15-artifacts/`: the first copy failed at once (the remote brace list was not expanded; nothing copied); the second was cut by the workstation power cut at 673 MB of 1.49 GB. After the recovery check the incomplete folder was deleted on the workstation only and the copy repeated (10:24–10:31 UTC): `sha256sum -c` **all 5 files OK**. Nothing was deleted on the server.

## 8. Smoke tests

| Check | Result |
|---|---|
| Health, app, login page, `/auth/session` | 200 |
| `/auth/login` | 302 to the identity provider (login via BFF) |
| `/api/v1/results` without a session; api host `/api/v1/projects` | 401; 404 |
| Result v10, own organization / another organization | 200 / **403** |
| Tasks, own / other organization | 200 / **403** |
| Protected download `firris_pdf_report` with Range, own / other | **206** (16 B) / **403** |
| External datasets, own / other; source catalogue | 200 / **403**; 200 |
| Upload limits | 26 MB upload route 401 (reaches auth); 52.5 MB 413; 26 MB `analyses`, review sub-route, `source-datasets`, api host: 413 (**unchanged**) |
| Webhook location | GET/PUT/DELETE **403**; 70 KB POST **413**; empty POST and a POST with a made-up signature: **503 `webhook_not_configured`** (no secret set, so every request is rejected before any processing; no event row written) |
| **Payments, flag unset** (as the NOVAREX owner through the API) | `POST /billing/abliner/payments` → **404 `payments_unavailable`**; own payment list 200 (empty); `billing/summary` 200 with `enforcement_enabled: false`; customer offers without a session 401 |
| Rows | `payment_intents` 0, `payments` 0, `abliner_webhook_events` 0, `payment_receipts` 0, credit-ledger entries 0 |
| Audit logging | `access_audit` and `platform_audit` present; r15 writes audit rows (the backfill in section 10 wrote `subscription.backfill_create`) |
| Queue | the Rufiji run below went QUEUED → RUNNING → COMPLETED; the duplicate submission (same idempotency key) returned the same task |

## 9. Rufiji run, equality and memory

- Task `0c143035…`, submitted 09:30:24 UTC; result `aaa8a686…` v17; 0 worker errors.
- **EQUAL to result version 10:** whole area 57,361 / 7,461; observed 2,236 / 337; Umwe 1,046 / 142, Ikwiriri 775 / 126, Mgomba 415 / 69, Mtunda 0 / 0; `flood_exposure` identical, timings aside.

| Measure | r13 (3 runs) | r14 | **r15** |
|---|---|---|---|
| Run time | 270 / 242 / 242 s | 258 s | **234 s** |
| Worker peak, `docker stats` (includes page cache) | 572 / 588 / 560 MiB | 536 MiB | **580 MiB** |
| **Worker peak, cache-free (cgroup `memory.stat anon`)** | not sampled | 491 MiB | **504 MiB** |
| Worker cgroup peak (`memory.current`, sampled) | — | 635 MiB; swap up to 59 MiB | 637 MiB; swap up to 51 MiB |
| Limit hits during the run (`memory.events max`, after − before) | 1,248 / 985 / 1,479 | 846 | **873** |
| OOM kills | 0 | 0 | **0** |
| Worker idle before the run | 116 MiB | 116 MiB | 114 MiB |
| Host lowest MemAvailable; host swap peak | 518 MB; 249 MB | 579 MB; 222 MB | 540 MB; 168 MB |

**Reading:** the cache-free working set is 504 MiB, 13 MiB above r14 and about 136 MiB below the 640 MiB limit. r15 adds no science code (the changes are in billing, payments and the frontend), so this is read as run-to-run variance. One run. No resize proposed (owner decision: option 1 only).

## 10. NOVAREX backfill again (step 5)

Run in tmux on the server (`r15-backfill-dry`, `r15-backfill-apply`; outputs in `r15-96c0ed9-20261129/backfill/`), after sections 7–9 were green.

- **Dry run:** `create` 1 for `legacy` (NOVAREX) on `frris_wrris.internal`, active, engine `firris`; `no_engine_access` 1 for `nova-payments-test` (a skip: no change).
- **`--apply`** with the reason "r15 step 5 (2026-11-29): NOVAREX on the Internal plan again, after the Internal-view Subscription page fix was deployed; owner instruction; all billing flags OFF": exit 0; subscription **`cbda964d-3a61-448d-8644-f5fe853a7d2b`**, `frris_wrris.internal`, ACTIVE, source `backfill`; the `firris` entitlement is linked to it; a dry run straight after shows `ok` 1.
- **Database against the pre-r15 snapshots:**
  - `organization_subscriptions`: one new row (NOVAREX); the test organization's row `67cbdfac…` is **unchanged**;
  - `organization_engine_entitlements`: only NOVAREX's `firris` row changed (`subscription_id` and `updated_at`);
  - **identical:** `organizations`, `organization_memberships`, `billing_plans`, `billing_plan_prices`, `credit_ledger_entries` (0), `payment_intents` (0), `subscription_requests` (0);
  - `platform_audit`: 50 → 51; the only new row is `subscription.backfill_create` (actor "operator command: backfill-subscriptions", organization NOVAREX, with the reason above).
- **What NOVAREX sees:** the r15 frontend was built locally from `c1b28e6`; its bundle is byte-identical to the one served by production (`index-BnEDo6Q0.js`, same SHA-256). It was rendered headless at 1440 and 390 px with production's real API responses (read-only GETs through the BFF) for the NOVAREX owner (`3908bc44`) and an admin (`4262badd`); names and e-mails were placeholders; the render sent no write request.
  - The Subscription link shows. `/subscription` shows only the Internal view: "FRRIS Internal / Internal plan", Active; Authorised users "4 (no limit)"; Sessions per user "3 (not applied yet)"; analysis credits "**Not counted yet**: analyses are not counted or limited while subscription limits are switched off."; Storage "2.11 GB (no limit)", the same figure in the plan card and the storage card; sessions and sign-ins.
  - The only controls on the page are "Run new analysis" and "Free up space". **No** price, TZS amount, buy, top-up, upgrade, compare plans, renewal date, extra storage or Mobile Money, on any page (Home, Analyses, New analysis, Settings, Subscription), for either role or width.
  - Owner and admin pages are the same apart from the role label and each person's own sign-in history.
  - The offers API answers `enabled: false`, every offer unavailable with `internal_plan`.
- **NOVAREX cannot start a payment:** `POST /billing/abliner/payments` for subscription `cbda964d…` as the owner → **404 `payments_unavailable`**; `payment_intents` stays 0.
- **Verdict:** nothing NOVAREX should not see; left in place. Undo path, if ever needed: billing phase 1 `run_undo.sh` (audit `subscription.backfill_undo`).

Small visual point, not a blocker: "Internal plan" and the storage figure render in a monospace face on `/subscription`. It is a styling detail for a later frontend round.

## 11. Workstation power cut and recovery check

After the Rufiji run had finished (09:35 UTC) the workstation lost power; the off-server copy (section 7) was interrupted and the local scratch folder (test worktrees, UI harness) was lost. Nothing was re-run before a read-only check (10:20 UTC):
- no tmux session alive on the workstation or the server; all server sessions had finished (`cutover.out` EXIT 0 `activated`; `rufiji.out` `RERUN-DONE`, EQUAL);
- production cleanly r15: api, bff, worker `96c0ed9`, gateway `c1b28e6`, all healthy, 0 restarts; `/health` 200; worker answering; Alembic `e8a0c2d4f6b1`; flags OFF; `compose.active.json` intact (parses, mode 600, equal to the r15 candidate, no temporary file); `nginx -t` OK in the gateway and the edge; no rollback started;
- no leftover containers, diag keys or locks; Celery queue 0; reconcile cron not installed;
- `main` and the merges pushed, tag `firris-science-2-r15` absent; backfill not started.

The owner approved resuming from the off-server copy and step 5; steps 1–4 were not re-run. The stale worktree entry was pruned (`git worktree prune`).

## 12. Disk

| | Free on `/` |
|---|---|
| Before r15 | 8,642,707,456 B (83 % used) |
| After r15 (images, release folder, backups) | **6,980,161,536 B (86 % used)** |

The difference is mostly the artifacts base archive (1.49 GB) in `backup/`. Free disk is above the 6 GB stop line, but the margin is shrinking: the held cleanup (old images, `images.tar.gz`, build cache, older release backups) should be scheduled after a few stable days, with the owner's word.

## 13. Deviations and skipped items

- SSH dropped during Phase B (tmux kept the cutover running) and the workstation lost power afterwards (section 11). No step was repeated blindly.
- The off-server artifacts copy needed three attempts (section 7).
- Config backup: `compose.active.json` holds secrets inline, so it was kept on the server only (`rollback/compose.previous.json`, mode 600), not copied off.
- The candidate check was stricter than the template: no `ABLINER_*` name at all.
- Untouched by instruction: certbot, the r10–r14 rollback files, `nova-ops` contents, the held cleanup items, edge nginx. Not run: the reconcile cron install, `set_abliner_secrets.py`, any Abliner call.
- Template checklist (`~/frris-guide-data/r14-deploy/tpl/CHECKLIST.md`) ticked for r15; the reconcile cron item is N/A (not installed). The Abliner values item: no value present, as expected.

## 14. After the tag: test-only branch merged (not deployed)

`test/r6-billing-catchup` `3d5f321` (Session 2, based on `274520f`) adds tests only: `tests/integration/test_billing_credits.py` (roll-over writes a skipped month; catch-up stops at the 12-month cap, then grants the current month) and `tests/integration/test_abliner_webhooks.py` (today's behaviour for an empty and a missing transaction type, webhook and reconcile). This answers the reviewer's should-fix item 1 (missing roll-over test). No app code, docs or existing assertion changed. Trial merge on `784f06d`: integration **593 passed** with enforcement OFF and ON (585 before; +8 = 3 webhook tests × 2 modes, plus 2 roll-over tests; the collected test list before and after differs only by these 8). Merged with `--no-ff` as `683dfde`, **after** the tag, so `firris-science-2-r15` still marks exactly the deployed `96c0ed9`.
