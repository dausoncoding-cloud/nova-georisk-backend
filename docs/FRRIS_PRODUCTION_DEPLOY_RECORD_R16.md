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
| Tag `firris-science-2-r16` | at the deployed backend commit (section 8) |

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
