# FRRIS production deploy record: r16 (Abliner deposit timeout and race fix, backend only, all billing flags OFF)

**Date:** 2026-11-29/30 (UTC). **Host:** `deploy@172.236.139.113`. **Owner instruction:** 2026-11-30: release r16, backend only, Phase A/B with automatic rollback, flags OFF; carry the Abliner key and webhook secret over unchanged.

**Status of this record:** written in two parts. Sections 1–5 (code, tests, rollback plan, server checks, how the Abliner values are carried) were committed **before** the deploy. The later sections were added afterwards.

**Not done, by instruction:** `ABLINER_PAYMENTS_ENABLED` and `BILLING_ENFORCEMENT_ENABLED` stay off and `BILLING_VIEW_GRACE_DAYS` stays unset; no payment is started and Abliner is called only by the read-only connection test (`integrations.cli check --name abliner`); the frontend is not rebuilt or redeployed; certbot, the r10–r15 rollback files, `nova-ops` contents and the held cleanup items (old images, `images.tar.gz`, build cache) are untouched.

## 1. Code and tags

| | Backend |
|---|---|
| Pre-checks | `main` = `origin/main` = `c904b6f` (r15 `96c0ed9` + test merge `683dfde` + docs); repo clean; no later docs commit |
| Given branch tip | `fix/r6-abliner-timeout` = **`1150e1698ddc5980b1a92f87287c7c25c4dea176`**, as given: `2196c8e` (POST /deposits waits up to 60 s: connect 10, read 45, total 60, new settings with bounds; one log line per Abliner call; httpx/httpcore at WARNING) and `1150e16` (never overwrite an intent settled during the deposit call; the operator CLI logs the timed line to stderr) |
| Merge | **fast-forward** of `main` to `1150e16` (no merge commit) |
| Migrations | **none**: no file under `app/db/migrations/versions` changed; production head stays `e8a0c2d4f6b1` |
| Frontend | unchanged; production gateway stays `c1b28e6` (r15) |
| Tag `firris-science-2-r16` | at **`1150e16`**, the deployed backend commit (this record and the payments-record update are later docs commits on `main`) |

The deployed image is built from `git archive 1150e16`, so the tag is exactly the deployed code. `deploy/`, `Dockerfile`, `.dockerignore` and the requirements are unchanged since r15.

## 2. Suites (on `1150e16`, one after another, each under a 45-minute timeout)

| Suite | Result |
|---|---|
| Backend compile | clean |
| Unit, enforcement OFF | **1,473 passed** |
| Unit, enforcement ON | **1,473 passed** |
| Integration (PostGIS, upgrade from `eb3a25ef583f` + seed + `upgrade head` + schema verify), enforcement OFF | **619 passed** |
| Integration, enforcement ON | **619 passed** |
| Migration round trip | head `e8a0c2d4f6b1` (one head), verify OK → `alembic downgrade c5e7a9b1d3f6` → only the pre-existing `payments` table left → `upgrade head` → `e8a0c2d4f6b1`, verify OK. **No new migration** |
| Packaging | PACKAGING REGRESSION PASS |
| OpenAPI (BFF) | `5d8bafb62fd85f7be847c6056125e357ffd4e85e625f879e354e6f3638f8ebc0` (**unchanged** from r13–r15) |
| Nginx config test | edge and gateway `nginx -t` OK on the server; edge files unchanged (section 5) |

Compared with r15: +39 unit tests (1,434 → 1,473), +34 integration tests (585 → 619; r15's later test-only merge brought it to 593 on `main`, r16 adds 26). Equal to the author's counts. Frontend suites not run (frontend unchanged, not deployed). Logs: `~/frris-guide-data/r16-suites/`.

**Harness deviation (not a test failure):** the first integration run was started in tmux, so `docker compose run` had a terminal. After the tests passed (OFF 619 passed, ON 619 passed) and the test container was removed, the compose client was stopped by the terminal (process state `T`, SIGTTOU while restoring the terminal) and the OFF step hit the 45-minute timeout (exit 124). No test failed; the test database showed no lock waits. The integration, round-trip and packaging steps were rerun with `run -T` and stdin from `/dev/null`; the table shows the rerun (all exit 0). Run-1 logs are kept as `*-tty-run1.log`.

## 3. What changes in production

- **Backend image** on api, worker and bff. With `ABLINER_PAYMENTS_ENABLED` unset, payment creation stays `404 payments_unavailable`, so the new deposit timeouts (connect 10 s, read 45 s, total 60 s) and the race fix only take effect for the operator's `test-payment` and, later, for customers once the owner turns payments on. Every other Abliner call (connection test, `GET /transactions` in reconcile) keeps connect 5 s / read 15 s.
- **Logs:** one line per Abliner HTTP call (`Abliner HTTP <method> <path template> -> <status or exception class> in <ms> ms`); no id, reference, phone, key or body. httpx and httpcore are at WARNING (their INFO lines carried query strings). The reconcile cron's log gets the same line on stderr when reconcile makes a call.
- No setting is added to the compose: the `ABLINER_DEPOSIT_*_TIMEOUT_SECONDS` defaults apply. No schema change. Gateway, edge nginx and the reconcile cron line are unchanged.

## 4. Rollback plan (stated before deploying)

1. **Automatic, during the cutover:** if any check in `cutover.py` fails after activation (health, images, the Abliner carry check), it restores `rollback/compose.previous.json` (a byte copy of the live r15 `compose.active.json`, **including the Abliner key and secret**; backend `nova-georisk-backend:rollback-before-r16` = r15 `sha256:8ae1d753663c…`) for **api, worker and bff**, and reloads both nginx. The gateway is never touched.
2. **Automatic, after the cutover:** if a post-deploy check fails, `rollback.sh` is run at once in tmux: the same compose for the three services, both nginx reloaded, health waited for, `compose.active.json` written back.
3. No schema step: no migration, so r15 runs on the same `e8a0c2d4f6b1`. Data written by r16 is r15-compatible (same tables and columns).
4. **Last resort:** the cutover's dump, or the off-server dump `~/nova-backups/20261130-pre-r16/production-db-20261130-pre-r16.dump`, with `pg_restore --clean` with the services stopped. Artifacts: extract the off-server base archive, then the cutover's incremental, both with `--listed-incremental=/dev/null`.

**Fresh off-server backup** in the workstation's `~/nova-backups/20261130-pre-r16/` (22:52–22:59 UTC):
- DB dump 5,194,292 B, 43 TABLE DATA entries, `pg_restore --list` OK, SHA-256 `2f0f8a61210951c8…` (server stream equals local copy);
- read-only CSV snapshots of `organizations` (2), `organization_subscriptions` (2), `organization_engine_entitlements` (1), `organization_memberships` (4), `billing_plans` (14), `billing_plan_prices` (19), `credit_ledger_entries` (0), `payment_intents` (1), `payments` (1), `abliner_webhook_events` (1), `subscription_requests` (0); `platform_audit` 53 rows, latest 2026-11-29 19:05:53 UTC (the TZS 500 test);
- **artifacts base archive streamed straight to the workstation** (`artifacts-20261129T2253Z-base.tar.gz`, 1,544,956,865 B, 4,825 files, server stream hash = local hash). Its GNU tar snapshot file (226 KB) stays in the release folder's `backup/` for the cutover's incremental. Deviation from r15, where the base archive was written on the server first: another 1.5 GB there would have taken free disk from 6.9 GB to about 5.4 GB;
- `sha256sum -c SHA256SUMS`: all 13 files OK.
- **Config backup:** `compose.active.json` holds the service secrets inline, so it is **not** copied off the server. Two byte-equal copies on the server, both mode 600: `rollback/compose.previous.json` in the release folder, and `firris-2f1b2dc/compose.active.json.before-r16-20261129T225139Z`. Neither is part of any off-server copy.

## 5. Server checks (read-only, before the deploy, 22:48 UTC)

- api, bff, worker at `96c0ed9` (r15), image `sha256:8ae1d753663c…`; gateway `c1b28e6`, `sha256:08e7cffdd2ac…`; all healthy; compose project `firris-release-2f1b2dc`. Rollback tag `nova-georisk-backend:rollback-before-r16` = the running image.
- Alembic `e8a0c2d4f6b1`. 0 tasks queued or running; Celery broker (db 3) 0. No tmux sessions.
- Disk 6,922,297,344 B free (87 % used): above the 6 GB stop line. Memory: 999 MB available.
- Edge nginx: installed `app.conf` `3bbe53c16d0a…`, `default-server.conf` `216a0b8ddffd…`, `frontend-app.conf` `a8713ff2223a…`, each equal to `deploy/nginx/production-edge/` at `1150e16`; `nginx -t` OK in the edge and the gateway.
- Reconcile cron: 1 line, unchanged; last runs `{"mode": "apply", "checked": 0, "outcomes": {}}`, 0 `FAILED` lines.
- **Postgres settings** (as production has them, `pg_settings`; asked by the reviewer):

  | Setting | Value | Source |
  |---|---|---|
  | `idle_in_transaction_session_timeout` | 0 (off) | default |
  | `lock_timeout` | 0 (off: waits for a lock indefinitely) | default |
  | `statement_timeout` | 0 (off) | default |
  | `idle_session_timeout` | 0 (off) | default |
  | `max_connections` | 100 | configuration file |

  No role- or database-level override other than `search_path`. 7 connections open at the time. Note for the race fix: `_still_created` takes `SELECT … FOR UPDATE` on one intent row; with `lock_timeout` 0 it waits for a concurrent settlement to commit (milliseconds, the same single-row lock settlement takes first), not indefinitely in practice.
- **Abliner values (names and lengths only):** in the live compose and in the running containers, api and worker each have `ABLINER_API_KEY` (73) and `ABLINER_WEBHOOK_SECRET` (70) and `BILLING_ENFORCEMENT_ENABLED` (`false`); bff only `BILLING_ENFORCEMENT_ENABLED`; gateway none. No `ABLINER_PAYMENTS_ENABLED`, `ABLINER_DEPOSIT_*`, grace or seller name anywhere. The live compose equals the r15 candidate except for exactly those two names added to api and worker (2026-11-29 12:52 UTC).

### 5.1 How the Abliner key and webhook secret are carried

The cutover writes `compose.active.json` from `compose.candidate.json`. In r16:
1. `rollback/compose.previous.json` is a byte copy of the live `compose.active.json` (`cmp` equal), so it holds both values.
2. `make_candidate.py` loads that copy and changes **only** the `image` of api, worker and bff; it asserts that everything else is identical (every environment entry included). It allows exactly `ABLINER_API_KEY` and `ABLINER_WEBHOOK_SECRET` in api and worker and no other `ABLINER_*` name anywhere (so no payments flag), enforcement `false`, no grace or seller name. For each of the two names in api and worker it compares candidate, previous compose and the **running r15 container** in memory (`hmac.compare_digest`) and prints only the name, the length and `True/False`.
3. After activation, `cutover.py` reads the new api and worker environment in memory only (`docker inspect --format '{{json .Config.Env}}'`, never logged) and compares both values with the previous compose; any difference, a missing name, an extra `ABLINER_*` name or enforcement not `false` triggers the automatic rollback (which restores the r15 compose, values included).
4. The r15 scripts wrote full `docker inspect` output to private log files; with the values now in the environment, r16's cutover inspects only `State` and `Image`, so no value is written to any new file.
5. Rollback is safe for the values: the r15 compose it restores holds them.

## 6. Phase A (2026-11-30, UTC)

| Step | Result |
|---|---|
| Release folder | `/home/deploy/nova-releases/r16-1150e16-20261130`; source is `git archive 1150e16` (the only `.env*` in it is `.env.example`, a template); the checksums of all 13 transferred files are equal on both ends |
| Rollback tag | `nova-georisk-backend:rollback-before-r16` = r15 `sha256:8ae1d753663c…` = the running api, worker and bff |
| Build (tmux `r16-build`) | `nova-georisk-backend:r16-1150e16-20261130` = **`sha256:5967ed6fc65b3e5f57b4aabb3065ba7f9c2964758459d360cdd4e3bebcb39edd`** (label `1150e1698ddc…`), 6 s (dependency layers cached); lowest available memory 1,100 MB; disk free after 6,914,904,064 B |
| Image gates (throwaway containers, `--network none`, no production env) | OpenAPI `5d8bafb6…` = the tested hash; `pip freeze` identical to r15; migration file list identical to r15; defaults: payments `False`, no key, no secret, grace unset, enforcement `False`, deposit timeouts connect 10 / read 45 / total 60, other calls 5 / 15; httpx and httpcore in the quiet loggers |
| Secrets in the image | no `.env`, `.env.*`, `*.key`, `*.p12`, `id_rsa*` or `*.pem` except `/usr/lib/ssl/cert.pem`, a symlink to the system CA bundle; `/app` holds only `alembic.ini`, `app`, `outputs`, `requirements.txt`, `scripts` (the packaging check guards the COPY lines) |
| Nginx | edge and gateway `nginx -t` OK; edge files unchanged (section 5); gateway not touched |
| Candidate | only the three backend images differ from the live r15 compose (asserted); carry proof: `ABLINER_API_KEY` (73) and `ABLINER_WEBHOOK_SECRET` (70) in api and worker, candidate == previous compose == running r15 container: **True** for all four (section 5.1) |
| Diag worker | healthy in 13.9 s, no version mismatch, 0 tasks received; its Redis key `_kombu.binding.diag_noop_r16_20261130t011642z` (db 3) deleted by name after the cutover; none left; Celery queue 0 |

## 7. Phase B (tmux `r16-cutover`, 01:17:24 UTC)

- 0 tasks queued or running before. Gates: broker empty, worker idle. Quiesced at 01:17:38.
- Dump `production-20261130T0117Z.dump`: 5,194,292 B, 43 TABLE DATA entries, SHA-256 `a17cb9d37c328cbf…`. Artifacts incremental (against the step 2 base snapshot) 12,857 B in 0.9 s.
- Alembic current == heads == `e8a0c2d4f6b1` (no migration).
- New api, bff and worker healthy at 01:18:08; **API downtime 37.3 s** (r15: 50.8 s; shorter because the base archive was taken in step 2).
- **Abliner carry check after activation:** api and worker `ABLINER_API_KEY` len 73 unchanged, `ABLINER_WEBHOOK_SECRET` len 70 unchanged (in-memory compare with the previous compose); no other `ABLINER_*` name; enforcement `false`.
- `compose.active.json` = the r16 candidate (`cmp`), mode 600. **Result: activated, no rollback.**
- **Off-server copy** of the cutover's dump, incremental and both snapshot files in `~/nova-backups/20261130-r16-cutover/`: `sha256sum -c` all 4 OK. No compose file copied.

## 8. Post-deploy checks

| Check | Result |
|---|---|
| Containers | api, bff, worker `sha256:5967ed6fc65b…` (r16); gateway `sha256:08e7cffdd2ac…` (r15, untouched); all healthy, 0 restarts; memory limits 512 / 448 / 640 / 96 MiB and log limits (json-file, 3 × 10 MB) unchanged |
| Environment (names) | api and worker: `ABLINER_API_KEY`, `ABLINER_WEBHOOK_SECRET`, `BILLING_ENFORCEMENT_ENABLED=false`; bff: `BILLING_ENFORCEMENT_ENABLED=false` only; gateway: none. No payments flag, grace, seller or `ABLINER_DEPOSIT_*` name |
| Error lines since activation | api 0, bff 0, worker 0, edge 0; gateway 1: its own healthcheck to the BFF at 01:17:53, inside the quiesce window (connection refused), expected |
| Health, app, `/auth/session`; api host `/health` | 200 |
| `/auth/login` | 302 to the identity provider (login via BFF) |
| `/api/v1/results` without a session; api host `/api/v1/projects` | 401; 404 |
| Worker | `inspect ping` 1 pong |
| Result v10 own / other organization | 200 / **403** |
| Tasks own / other | 200 / **403** |
| Protected download `firris_pdf_report` (Range) own / other | **206** (16 B) / **403** |
| External datasets own / other; source catalogue | 200 / **403**; 200 |
| **Payments, flag unset** (NOVAREX owner through the API) | `POST /billing/abliner/payments` → **404 `payments_unavailable`**; offers 200, `enabled: false`, 2 offers, both `internal_plan`, **0 purchasable**; own payment list 200; `billing/summary` 200, `enforcement_enabled: false`, plan `frris_wrris.internal` only; customer offers without a session 401 |
| Webhook | GET/PUT/DELETE **403** (edge); 70 KB POST **413**; empty POST **401 `invalid_timestamp`**; a POST with a current timestamp and a made-up signature **401 `invalid_signature`** (so unsigned or wrongly signed requests are rejected; no event row written) |
| Rows (`nova-payments-test` and everything billing) | `organizations`, `organization_subscriptions`, entitlements, memberships, plans, prices, credit ledger, `payment_intents`, `payments`, `abliner_webhook_events`, `subscription_requests`: **byte-identical** to the pre-r16 snapshots (`after-r16/`) |
| Audit logging | `access_audit` (17 rows; management actions only, none in this release) and `platform_audit` (53) present; the immutability triggers on `access_audit`, `platform_audit`, `payments`, `credit_ledger_entries` and `billing_plan_prices` present; no audit code changed in r16 |
| Queue | the Rufiji run went QUEUED → RUNNING → COMPLETED; the duplicate submission (same idempotency key) returned the same task |

## 9. Abliner readiness (no payment)

- **Settings as resolved in the api** (stdin probe, numbers and lengths only): deposit timeout connect **10.0**, read **45.0**, write 10.0, pool 10.0, total **60.0**; other calls connect 5.0, read 15.0; `abliner_payments_enabled` **False**; enforcement False; grace days None; key length 73, webhook secret length 70.
- **Connection test** (the existing `integrations.cli check --name abliner`, run once from stdin with the app's logging configured, because the CLI itself sets up no logging and the client's INFO line would otherwise be dropped): `configured: true`, `missing: []`, `enabled: false`, **`test: connected`**. One read-only `GET /balance`.
- **Timed log line:** `Abliner HTTP GET /balance -> 200 in 5287 ms`: method, path template, status, milliseconds; no id, reference, phone or key. No httpx or httpcore line. The api's own log has had no Abliner call since activation (no payment, no reconcile lookup).
- Note: 5.3 s for a balance call (TLS setup from Singapore included) is close to the 5 s connect limit that other calls keep; it passed, and connect is only the TCP/TLS phase. Worth watching in the cron log once reconcile makes lookups.
- **Reconcile:** dry run as cron runs it: 1 healthy api container, `{"mode": "dry-run", "checked": 0, "outcomes": {}}`, exit 0. Cron runs at 01:20 and 01:30 on r16: `{"mode": "apply", "checked": 0, "outcomes": {}}`; freshness check **RECONCILE-OK**. Both crons present (reconcile and the IP purge).

## 10. Rufiji run, equality and memory

- Task `a12bc9e0…`, submitted 01:22:46 UTC; result `d9cab1c9…` v18; 258 s; 0 worker errors; 0 queued or running after.
- **EQUAL to result version 10:** whole area 57,361 / 7,461; observed 2,236 / 337; Umwe 1,046 / 142, Ikwiriri 775 / 126, Mgomba 415 / 69, Mtunda 0 / 0; `flood_exposure` identical, timings aside.

| Measure | r14 | r15 | **r16** |
|---|---|---|---|
| Run time | 258 s | 234 s | **258 s** |
| Worker peak, `docker stats` (includes page cache) | 536 MiB | 580 MiB | **608 MiB** |
| **Worker peak, cache-free (cgroup `memory.stat anon`)** | 491 MiB | 504 MiB | **472 MiB** |
| Worker cgroup peak (`memory.current`, sampled); swap | 635 MiB; 59 MiB | 637 MiB; 51 MiB | 639 MiB; 89 MiB |
| Limit hits during the run (`memory.events max`) | 846 | 873 | **496** |
| OOM kills | 0 | 0 | **0** |
| Worker idle before | 116 MiB | 114 MiB | 115 MiB |
| Host lowest MemAvailable; host swap peak | 579 MB; 222 MB | 540 MB; 168 MB | 727 MB; 404 MB |

The cache-free peak is within the r13–r15 range; no resize (only option 1 approved).

## 11. Disk and cleanup

- Free disk: 6,922,297,344 B before (22:48 UTC) → 6,914,904,064 B after the build → **6,818,516,992 B** (87 % used) after the cutover and the run. The artifacts base archive went to the workstation, not the server.
- Nothing deleted on the server except the diag worker's one Redis key (by name). Held cleanup items untouched. No tmux sessions left.

## 12. Deviations

1. **Suites, first integration run:** started in tmux, so the compose client had a terminal and was stopped by SIGTTOU after the tests passed; OFF hit the 45-minute timeout (exit 124). Rerun with `run -T` and stdin `/dev/null`: all exit 0 (section 2). No code was changed.
2. **Artifacts base archive** streamed to the workstation in step 2 instead of being written on the server (disk); the cutover took the incremental against its snapshot file.
3. **r16 scripts never write `docker inspect` output with the environment** (State and Image only), because the environment now holds the Abliner values.
4. **Connection test with logging:** `integrations.cli check` was run from stdin after `configure_logging()`, so the timed line could be checked (section 9). Backlog: let `integrations.cli` attach the client's line on stderr like `abliner.cli` does.
5. **Smoke:** a first smoke attempt passed no arguments (a shell variable clash on the workstation); the scripts exited on argument parsing without calling the API. Rerun correctly.
6. The webhook made-up-signature probe (section 8) is new in r16; it is rejected before any processing and writes no event row.

## 13. Payments: what is waiting for the owner

Payments stay **OFF**. Keys are loaded. The exact steps to turn customer payments on are in `docs/ABLINER_PAYMENTS_RELEASE_RECORD.md` §5.9 (prepared, not run). The open owner steps from §5.7 (reverse the TZS 500 test payment, delete the old "NOVAPAY" key, cancel the test organization's subscription) come first.
