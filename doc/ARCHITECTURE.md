# Architecture — Duino-Coin Master Server

Design of the new Duino-Coin Master Server: Python 3.12+ with `asyncio`, PostgreSQL 18,
Redis 7, Caddy as edge proxy and Docker for the infrastructure.

- **Scope**: the master server (protocol gateway, domain logic, workers, data layer) and
  the infrastructure it runs on.
- **Separate service**: `app.py` (REST API, Flask/gunicorn) is not part of this server and
  is not modified. The master server exposes compatible read-models for it.

---

## 1. Design principles

1. **Separate planes**: stateless protocol gateway (N replicas) ↔ domain ↔ storage
   (PostgreSQL + Redis).
2. **PostgreSQL 18 is the source of truth** for users, balances, transactions, blocks,
   pools, alt-accounts, prices and audit data. Redis holds hot state, caches and queues.
3. **Transactional, idempotent balance changes**: every balance change is an atomic SQL
   transaction with an idempotency key.
4. **Async I/O end to end**: `asyncio` + `uvloop`, `asyncpg`, `redis.asyncio`,
   `httpx.AsyncClient`; bcrypt and CPU-bound work run in a threadpool.
5. **No mutable global state** in processes: sessions, active miners and caches live in
   Redis/PostgreSQL.
6. **Untrusted input by default**: strict parser, Pydantic validation, size limits, atomic
   Redis rate limit, HMAC/mTLS for pools.
7. **Explicit operations**: `arq` workers, healthchecks, Prometheus metrics, structured JSON
   logs, PITR backups and graceful shutdown.
8. **Single validated configuration** loaded from the environment (`pydantic-settings`),
   with no secrets in code.

---

## 2. System overview

```
                        ┌──────────────────────────────┐
  miners / pools ──────▶│ Caddy (Docker, edge proxy)   │
                        │ TCP :2806-2815 (caddy-l4)    │
                        └──────────────┬───────────────┘
                                       ▼
                 ┌────────────────────────────────────────┐
                 │ Gateway (asyncio, N replicas)          │
                 │ strict parser · handlers · rate limit  │
                 └───────┬─────────────────────┬──────────┘
                         ▼                     ▼
               ┌──────────────────┐  ┌──────────────────┐
               │ Domain + repos   │  │ Redis 7 (Docker) │
               │ accounts · txs   │  │ sessions · rl ·  │
               │ mining · pools   │  │ miners TTL · arq │
               └────────┬─────────┘  └────────▲─────────┘
                        ▼                     │
               ┌──────────────────┐           │
               │ PostgreSQL 18    │◀──────────┘
               │ (Docker)         │
               └────────▲─────────┘
                        │
        ┌───────────────┴───────────────┐
        │ Workers (arq)                 │
        │ prices · miner_registry ·     │
        │ backups · promo · alts        │
        │ exporter → read-models        │
        └───────────────┬───────────────┘
                        ▼
        ┌──────────────────────────────┐
        │ app.py (REST API, untouched) │
        └──────────────────────────────┘
```

---

## 3. Components

### 3.1 Protocol gateway (`gateway/`)

- Stateless `asyncio` process(es), horizontally scalable behind Caddy or `SO_REUSEPORT`.
- `server.py`: `GatewayServer` uses `asyncio.start_server` with a `2048 + 2` byte stream
  limit, 60 s idle timeout, 10 s per-command timeout, one unterminated response
  per command (matching legacy `Server.send_data`; `duco-pools-rs` compares replies
  byte-for-byte), and graceful listener/client shutdown. Unterminated commands are also
  accepted after a short 50 ms grace period (needed by `duco-pools-rs`, which sends
  `PoolLogin`/`PoolLogout` without a trailing newline). Each accepted socket requires a
  slot from `ConnectionLimiter` (released on disconnect). The handler tracks the
  connection's session token: successful `LOGI` updates it, re-login revokes the previous
  token, and connection close revokes the current token. It also tracks the pool
  identifier bound by a successful `PoolLogin` so `PoolSync` applies to that pool without
  trusting a client-supplied identifier. Internal errors and timeouts return a generic
  `NO,Internal server error` while details stay in logs. Native TLS remains optional at
  the gateway when not terminated by Caddy.
- Strict line parser (`protocol.py`): UTF-8 only, maximum 2048 bytes, maximum 8 fields,
  control characters rejected, typed command dataclasses and `ProtocolErrorCode` errors.
  Structured `Pool*` payloads are JSON validated with frozen Pydantic models that forbid
  unknown fields; `GTXL` limits are capped at 15 transactions for legacy compatibility.
- Handlers:
  - `VER`, `PING`, `MOTD` (`MiscHandler`): version string, `Pong!` and configurable
    single-line message with validation against newline/control-character injection.
  - `LOGI`: Argon2id/bcrypt verification in threadpool + atomic Redis rate limit +
    session token creation (`AuthHandler` in `handlers/auth.py`). Successful logins
    against legacy bcrypt hashes rehash the password to Argon2id and persist it through
    `UserRepository.replace_password_hash`, a conditional update on the previously read
    hash so concurrent logins cannot overwrite each other and a concurrent password
    change is never clobbered. Banned accounts are rejected after password verification
    without updating the hash or creating a session.
  - `BALA`: `BalanceHandler` validates the session token in Redis; the response format is
    the legacy numeric string. Reads `balance:{user}` (TTL 5 s) and on a miss loads
    `users.balance` from PostgreSQL and populates the cache. Malformed cache entries are
    deleted and reloaded; writes in other handlers must call `BalanceCache.invalidate`.
  - `SEND`: `SendHandler` requires a valid session, validates amount precision/scale,
    username and memo, and rejects self-transfers. It executes the atomic debit/credit in
    `TransactionRepository.transfer`, returns `OK,Successfully transferred funds,<tx_hash>`,
    and then invalidates `balance:{sender}` and `balance:{recipient}`. Cache invalidation
    failures are logged but never fail a committed transfer (the 5 s TTL bounds staleness).
    Legacy error responses (`NO,Incorrect amount`, `NO,Recipient doesn't exist`,
    `NO,Sender doesn't exist`, `NO,You're sending funds to yourself`, `NO,Not logged in`)
    are preserved.
  - `UEXI`: `HistoryHandler` checks `users.username` via `UserRepository.user_exists` and
    returns the legacy `OK,User is registered` / `NO,User is not registered` responses.
  - `GTXL`: `HistoryHandler` loads the newest rows where the username is sender or
    recipient (`ORDER BY id DESC`, limit already capped at 15 by the parser), maps the
    signed `delta` to the legacy non-negative `Amount`, formats `ts` in UTC as
    `dd/mm/YYYY` `Date` and `HH:MM:SS` `Time`, sanitizes memo characters and returns the
    legacy Python-dict string keyed `"0"`, `"1"`, ... newest first. It requires no session,
    matching legacy behavior; unknown users return `{}`.
  - `REGI`: `AccountHandler` rate-limits registration attempts per IP, validates the
    username, password and normalized email, hashes the password with Argon2id in the
    threadpool and inserts the account through `UserRepository.create_user`. Duplicate
    usernames/emails are classified from PostgreSQL and mapped to the legacy responses
    (`NO,This username is already registered`,
    `NO,This e-mail address was already used`); success returns `OK`. No confirmation
    email is sent before the insert: the account is created immediately, unlike the
    disabled legacy email-verification path.
  - `CHGP`: `AccountHandler` requires a valid Redis session, consumes the per-user rate
    limit, verifies the old password in the threadpool, validates the new password and
    hashes it with Argon2id. The replacement is persisted with the conditional
    `replace_password_hash` update (`expected_password_hash` set to the verified hash),
    returning `OK,Your password has been changed`. Wrong old passwords return
    `NO,Your old password doesn't match!`; missing sessions return `NO,Not logged in`.
    If the conditional update loses a race, the handler reloads the credential and
    retries up to three times: a concurrent bcrypt-to-Argon2 migration with the same
    password still succeeds, while a concurrent password change makes the old password
    fail verification and returns the legacy mismatch response. After three lost races
    it returns mismatch without modifying the stored hash. Banned accounts are rejected
    after verification, and invalid new passwords return `NO,Invalid password`.
  - `DISC`: `AuthHandler` requires the optional `ADMIN_PASSWORD` shared secret
    (constant-time compare) and is disabled when unset. Requests are rate-limited per
    IP; after authentication it atomically deletes every session token indexed for the
    target username in Redis and returns the legacy
    `OK,Added <user> to disconnect list` response. Wrong secrets return
    `NO,Incorrect password` without touching sessions.
  - `PoolLogin`: `PoolHandler` rejects protocol versions below `0.3` with `LoginFailed`,
    refreshes an existing pool's `host`/`ip`/`port`, sets `status = 'True'` and resets
    `connections = 0` through `PoolsRepository.login_pool`, and returns legacy `LoginOK`
    or `NO,Identifier not found`. When `HMAC_SECRET` is configured, `PoolLogin`,
    `PoolSync` and `PoolLoginAdd` payloads require a hex HMAC-SHA256 `signature` computed
    over canonical compact JSON of the payload fields excluding `signature`; invalid or
    missing signatures return `NO,Invalid signature` before any state change when
    `POOL_REQUIRE_HMAC=true` (the HMAC comparison is constant-time). The gateway sends
    `SERVER_VER` as the connection greeting (legacy/pool clients expect it first).
  - `PoolLogout`: marks a pool offline (`status='False'`) and returns `LogoutOK` or
    `NO,Identifier not found`.
  - `WRAP`/`UNWRAP`: return the legacy web-wallet/disabled responses; `Queue`/`TxQueue`
    raw-SQL queue commands are permanently refused with `Not allowed`.
  - HTTP compatibility API on the health port (for `duco-pools-rs`): `POST/GET
    /pool_sync/` accepts query params (`identifier`, `name`, `host`, `port`, `version`,
    `blockIncrease`, `cpu`, `ram`, `connections`) and multipart files `rewards` and
    `workers` (legacy `username -> float` map and short-key worker map `u/h/a/r/d/sft/...`
    are converted to `PoolRewardBatch`/`MinerHeartbeat`), updates pool telemetry and
    settles credits; returns `{"success": true, "message": "SyncOK", ...}`.
    `GET /poolsyncdata/curve.json` serves `POOL_CURVE_FILE` and `GET
    /poolsyncdata/bans.json` serves banned usernames.
  - `PoolLoginAdd`, `PoolLoginRemove`: shared-secret-protected pool list management.
    `POOL_PASSWORD` is compared with `hmac.compare_digest`; when unset these commands
    return `NO,Pool management disabled`. Add inserts a pool and returns `LoginOK` or
    `NO,Identifier already exists`; remove deletes it and returns `DeletedOK` or
    `NO,Identifier not found`. Wrong secrets return `NO,Password Incorrect`.
  - `PoolSync`: requires a pool identifier bound to the connection by a successful
    `PoolLogin` (otherwise `No PoolID provided`). `PoolsRepository.record_sync` updates
    the pool's `cpu`, `ram`, `connections` and `lastsync` and, when
    `blocks.blockIncrease > 0`, increments `chain_state.blocks` in the same PostgreSQL
    transaction; success returns `SyncOK`. When the payload has `post=true` and the
    handler has a `PoolSettlementService`, it settles the pool's reward/worker JSON
    endpoints after the telemetry transaction; settlement errors are logged and still
    return `SyncOK` (telemetry stays committed).
  - `JOB`: keeps the protocol-compatible `BAD,Update your miner` response so legacy
    miners are redirected to current software. Unknown command names and malformed lines
    return the generic protocol error and never silently drop the connection.
- The gateway never touches storage directly; it calls the domain/repositories.
- `sessions.py`: random token (`secrets.token_urlsafe(32)`), 24 h default TTL, stored in
  Redis (`session:{token}`) with `SET NX EX`, plus a `session:user:{username}` set
  indexing every active token for that user. Create, single-token revoke and
  per-user revocation run as Lua scripts so token/index updates and mass invalidation
  are atomic across gateway replicas; collisions are retried up to 3 times.
- `ratelimit.py`: atomic Lua token bucket per IP (60 burst, 1 token/s) and per user
  (30 burst, 0.5 token/s), plus an atomic per-IP concurrent connection limit (20 default,
  24 h crash-cleanup TTL). Results expose `allowed`, `remaining` and `retry_after_seconds`.
  - **Why Lua**: both limits are read-modify-write operations (`HMGET` tokens/timestamp,
    refill calculation, compare/subtract, `HSET`/`EXPIRE`; and `INCR`, compare with max,
    `DECR` on rejection). With multiple gateway replicas, doing these steps from Python
    would allow two clients to read the same state before either writes, so both could
    pass an exhausted bucket or exceed the concurrent connection limit.
  - Redis executes a Lua script atomically in its single-threaded command loop: no other
    client command can interleave between the read, the decision and the write. This
    also performs each check in one round trip, without optimistic `WATCH`/`MULTI`
    retry loops. The scripts are short, deterministic and touch only the single key
    passed through `KEYS[1]`; they perform no external I/O.

### 3.2 Domain (`domain/`)

Pure, testable logic with no network, Redis or SQL dependencies:

| Module | Responsibility |
|---|---|
| `accounts.py` | Users, verification, password hashing, bans, trustscore. New passwords use Argon2id for both registration and password changes; legacy bcrypt hashes remain verifiable and are transparently rehashed to Argon2id on successful login. Usernames follow `^[A-Za-z0-9_-]{1,64}$`; emails are trimmed/lowercased; new passwords are limited to 1024 bytes |
| `transactions.py` | Rewards, transfers, balances, history, idempotency. Transfer validation requires a positive finite amount representable as `NUMERIC(30,10)` (at most 20 integer digits and 10 fractional digits after trimming trailing fractional zeros), a valid recipient distinct from the sender and a single-line memo of at most 256 characters; `-` maps to `None` for legacy clients |
| `mining.py` | Validated `MinerHeartbeat` active-miner records (thread id, username, telemetry, IP); DUCO-S1 `MiningJob` creation (`create_mining_job`: nonce in `[0, 100*difficulty]`, `expected_hash = sha1(last_block_hash + nonce)` for protocol compatibility, injectable nonce); `validate_share`/`is_valid_share` accepting decimal, binary (`0b...`) or integer nonces and returning rejection reasons; block rolls (`should_generate_block` on roll `1`, `draw_block_roll`, legacy `BLOCK_PROBABILITY = 500000`); `generate_block` producing `MiningBlock(hash, "username (algorithm)", reward)` with default `BLOCK_REWARD = 28.11` and SHA-1 hash when omitted (when `JOB` is enabled) |
| `pools.py` | Pool field validation (`validate_pool_identifier`, `build_pool_registration_request`), reward batch models/idempotency keys, and HMAC helpers (`canonical_pool_payload`, `sign_pool_payload`, `verify_pool_signature`) |

### 3.3 Infrastructure (`infra/`)

- `db.py`: `asyncpg` pool (min 5 / max 20 connections per replica), transaction helpers
  and timeouts.
- `redis.py`: `redis.asyncio` client with namespaces `session:`, `rl:`, `balance:`,
  `miner:`, `job:`, plus `promo:queue` (pending promotional emails) and `promo:failed`
  (dead-lettered payloads).
- `gateway/balance_cache.py`: `balance:{user}` cache with 5 s TTL, decimal formatting
  without scientific notation or trailing zeros, and invalidation for balance writes.
- `repos/`: SQL always parameterized (`$1`, `$2`...), no concatenation, no `SELECT *`;
  one module per aggregate (`users`, `transactions`, `blocks`, `pools`, `alts`, `prices`).
  `users.py` provides `get_auth_record` (`SELECT password_hash, ban`),
  `create_user`, which runs a parameterized
  `INSERT ... ON CONFLICT DO NOTHING RETURNING username` and classifies conflicting
  usernames/emails into `CreateUserOutcome`, `replace_password_hash`, which runs
  `UPDATE users SET password_hash = $1, version = version + 1 WHERE username = $2 AND password_hash = $3 RETURNING username`
  only after a successful password check, plus `get_balance`, `user_exists` and
  `set_ban` (updates `ban`/`ban_reason`/`version` and appends `audit_log` atomically).
  `transactions.py` provides `transfer`, which locks both accounts inside one transaction,
  checks existence and funds, updates both balances with `version = version + 1`, and
  inserts the signed transfer movement with a generated 20-byte hex `tx_hash`. The peer IP
  is stored as `INET` when parseable and `NULL` otherwise. `credit_pool_rewards` credits a
  validated `PoolRewardBatch` idempotently per `pool_id:batch_id:entry_id` key in one
  transaction, returning credited/skipped counts. It also provides
  `get_recent_for_user(username, limit)`, selecting explicit history columns
  (`ts, username, delta, recipient, memo, tx_hash`) ordered by `id DESC`.
  `pools.py` provides `add_pool` (`INSERT ... ON CONFLICT (identifier) DO NOTHING
  RETURNING identifier`), `login_pool` (updates host/IP/port, marks the pool online and
  clears connections), `record_sync` (updates CPU/RAM/connections/lastsync and increments
  `chain_state.blocks` in one transaction), `get_settlement_target` (pool name and
  host/ip for settlement fetches), `remove_pool`
  (`DELETE ... RETURNING identifier`) and `list_pools` (explicit columns for admin
  inspection). Pool hosts are stored verbatim in `pools.host`; `pools.ip` is populated
  only when the host parses as an IP address.
  `prices.py` provides `upsert_prices` for `price_history`: one transaction per fetch
  cycle, `INSERT ... ON CONFLICT (asset, day) DO UPDATE`, with finite non-negative
  `NUMERIC(30,10)` prices and explicit asset/day validation.
  `miner_sessions.py` provides `upsert_session` (`INSERT ... ON CONFLICT (threadid) DO
  UPDATE`, preserving `session_id` and refreshing `last_seen`/`expires_at`),
  `delete_expired`, which deletes rows whose `expires_at <= now` and returns their
  `threadid` values for Redis cleanup, and `list_active`, which selects unexpired
  sessions as legacy `Miners` snapshot rows. Timestamp parameters are timezone-aware.
  `transactions.list_for_export` selects every movement in legacy `Transactions` columns
  (identity `id`, UTC epoch `timestamp`, positive `amount`, `hash`, `memo`, text
  `ip_addr`), and `pools.list_for_export` selects pools in legacy `PoolList` columns
  (`ip` falls back from `host` to the normalized `inet`, `lastsync` is UTC epoch seconds).
  `blocks.list_for_export` returns `(hash, ts, finder, amount)` ordered by time for the
  public `foundBlocks.json` feed, and `blocks.get_chain_state` returns the `chain_state`
  block count/last hash for `api.json`. `users.list_balances_for_export` selects positive
  balances richest-first for `balances.json`, `users.list_banned_usernames` returns banned
  usernames sorted for `banned.txt`, and `users.get_api_stats` returns registered count,
  total balance and the richest accounts. `prices.latest_prices` selects the newest
  `price_history` row per asset with `DISTINCT ON (asset) ... ORDER BY asset, day DESC`.
  `alts.py` provides `list_usernames_for_ip` (normalized `alt_accounts` ordered by
  `position`), `add_alt_username` (`INSERT ... ON CONFLICT (ip_addr, username) DO NOTHING`
  assigning `MAX(position) + 1`), `get_chain_account` and `add_chain_account`
  (`ON CONFLICT (address) DO NOTHING`).
- `pool_settlement.py`: fetch/validate pool reward and worker JSON endpoints and settle
  them through the repositories and miner registry (used by `PoolSync` when `post=true`;
  the gateway owns and closes the shared `httpx.AsyncClient`).
- `firewall.py`: csf-compatible IPv4/IPv6 ban backend used by the legacy facade.
  Validates targets with `ipaddress`, honours the optional `config/whitelisted.txt`
  whitelist, and executes `csf -td <ip>` / `csf -d <ip>` through `subprocess.run` with an
  argv list, `shell=False` and a timeout; no raw shell interpolation.
- `mailer.py`: direct authenticated SMTP delivery with reusable buy-confirmation
  templates (`MailMessage`, `Mailer.from_settings`, STARTTLS on port 587 or SMTP_SSL on
  port 465). Credentials come from `SMTP_*` or legacy `DUCO_EMAIL`/`DUCO_EMAIL_PASS`;
  header values are validated against injection and template values are HTML-escaped.

### 3.4 Workers (`workers/`)

`arq` processes independent from the gateway:

`tasks.py` defines the arq entrypoint (`arq duco_server.workers.tasks.WorkerSettings`
or `python -m duco_server.workers.tasks`). `startup` opens shared PostgreSQL, Redis and
`httpx` clients in `ctx` (closing partial resources on failure); `shutdown` closes them.
`WorkerSettings` registers task functions and unique cron jobs: prices every 5 minutes,
miner registry every minute, exporter every 10 seconds, promo drain every 30 seconds,
backups daily at 03:00 UTC, and a restore verification every Sunday at 05:00 UTC (2 h
timeout). `run_alt_ip_check_task` and `run_alt_chain_check_task` are exposed as
on-demand jobs for queued alt checks; Redis connection settings come from `REDIS_URL`.
`main()` runs arq's async worker on `uvloop` when available.

| Worker | Purpose |
|---|---|
| `tasks.py` | arq `WorkerSettings`, shared startup/shutdown context and cron/job entrypoints for prices, miner registry, exporter, promo, backups and alt checks |
| `prices.py` | `DucoPriceFetcher` fetches DUCO exchange rates + CoinGecko prices concurrently with `httpx` (timeout 15 s), optionally Magi statistics and TronScan SunSwap balances (`TRONSCAN_API_KEY` header), and an optional legacy `chain_prices.json`; `PriceWorker.run_once` upserts the UTC day into `price_history`, and `run_forever` repeats every 5 min. CLI: `python -m duco_server.workers.prices [--once] [--interval SECONDS] [--chain-prices PATH]` |
| `miner_registry.py` | `MinerRegistryWorker.touch` validates a `MinerHeartbeat` through the domain and upserts `miner_sessions` with `last_seen`/`expires_at = now + TTL` (default 120 s), then caches the JSON snapshot at `miner:{threadid}` with the same TTL; Redis cache failures are logged without failing the heartbeat. `run_once` deletes expired `miner_sessions` rows and their Redis keys, `run_forever` sweeps every `--interval` seconds (default 60 s) and logs sweep errors without exiting. CLI: `python -m duco_server.workers.miner_registry [--once] [--interval SECONDS]` |
| `exporter.py` | `ExporterWorker` materializes SQLite read-models under `--output-dir` (default `config/`): `minerapi.db :: Miners` from unexpired `miner_sessions`, `transactions.db :: Transactions` from all movements (absolute `delta` as legacy positive `amount`), and `pools_database.db :: PoolList`. Each table lives in a WAL-mode SQLite file and is replaced inside one `BEGIN IMMEDIATE` transaction, so REST readers see either the previous or the new snapshot. Under `--output-dir` it also writes `prices.json` (latest asset prices rounded to 6 decimals, legacy default keys filled with `0.0`, `max` derived when absent). Under `--public-dir` (default `.`) it atomically writes legacy public feeds (`tmp` + `os.replace`): `api.json` (server version from `SERVER_VER`, active miners/threads, hashrates, energy estimate, miner distribution, prices, registered/total DUCO, chain state, real CPU/RAM usage from `psutil`, `Current difficulty` from `--pool-rewards-file`/`POOL_REWARDS_FILE`, Kolka jailed/banned count and top-10 richest), `foundBlocks.json` (hash-keyed `Date`/`Time`/`Finder`/`Amount generated`), `balances.json` (username → `"<rounded> DUCO"` for positive balances, richest first), `transactions.json` (hash-keyed `Date`/`Time`/`Sender`/`Recipient`/`Amount`), `banned.txt` (one banned username per line) and `jailed.json` (JSON array read from `--jailed-file`, default `config/jailed.txt`, with comments/blank/duplicates removed). With `--notices-dir`, valid `*.json` notices are copied atomically to `<output-dir>/notices/` and invalid JSON is skipped with a warning. `api.json` `Kolka.Jailed` counts jailed usernames; `Fast miners hashrate` sums hashrates > 30 MH/s. The exporter also materializes legacy `app.py` read-models: `config/crypto_database.db :: Users`, `config/gift_cards.db :: Cards`, `config/limits.db :: Limits`, `config/alt_accounts.db :: alt_accounts/chain_accounts`, `charts/prices.db :: prices_<asset>` and `charts/active_users.db :: data` (under `--public-dir`). `run_once` returns row counts or `None` on failure (logging the error); `run_forever` repeats every `--interval` seconds (default 10 s). CLI: `python -m duco_server.workers.exporter [--once] [--interval SECONDS] [--output-dir PATH] [--public-dir PATH] [--jailed-file PATH] [--notices-dir PATH] [--pool-rewards-file PATH]` |
| `backups.py` | `BackupWorker` plans a weekly full backup on Sunday (`weekday() == 6`) and daily incremental backups otherwise, building argv tuples for `pgbackrest --stanza=... --type=full|incr backup` or `wal-g backup-push <PGDATA>` (WAL-G ignores `--kind` and derives deltas from its env configuration; `BACKUP_PGDATA` is required). Commands run through `asyncio.create_subprocess_exec` without a shell and capture stdout/stderr with a 1 h timeout (`SubprocessBackupRunner`). `verify_restore` restores the latest backup into an empty or temporary directory (`pgbackrest --stanza=... --pg1-path=<dir> restore` or `wal-g backup-fetch <dir> LATEST`), verifies `PG_VERSION`, removes temporary dirs, and returns `RestoreCheckOutcome` (`--restore-check [--restore-target PATH]`). `run_once` returns a `BackupOutcome` (or `None` if execution could not start); `run_forever` repeats every `--interval` seconds (default 24 h). CLI: `python -m duco_server.workers.backups [--once] [--restore-check] [--restore-target PATH] [--kind auto|full|incr] [--interval SECONDS] [--tool pgbackrest|wal-g] [--stanza STANZA] [--pgdata PATH] [--binary PATH]` |
| `etl.py` | `LegacyEtl` imports legacy SQLite tables into PostgreSQL (`python -m duco_server.workers.etl --legacy-dir PATH [--tables a,b] [--files-dir PATH] [--batch-size N]`); `--files-dir` validates and atomically publishes `banned.txt`, `jailed.txt`, `whitelisted*.txt`, `bans.json` and `config/notices/*.json`: Users → users (bcrypt/Argon2 hashes, email lowercase/dedupe, created/rig verification metadata, clamped negative balances), Transactions → signed transfer/reward movements with `legacy_tx_id`, blocks, chain_state, pools, normalized alt_accounts/chain_accounts, gift_cards, limits, `prices_<asset>` → price_history, network_stats, balance_history, iot_readings, ducocube tables, temporary_tokens and alt_addresses. Batched parameterized INSERTs are idempotent via conflict clauses; per-table read/written/skipped counts and skip reasons are reported. |
| `promo.py` | `PromoQueue` stores validated `PromoEmail` JSON payloads in the Redis FIFO `promo:queue` and dead-letters malformed/exhausted entries to `promo:failed`. `PromoWorker` drains the queue through `RateLimiter.check("promo", "emails", policy=...)` (default burst 10, 1 token/s) before each send, leaves entries queued when rate-limited, sends via `Mailer` in a threadpool, increments `attempts` on failure, requeues transient failures and dead-letters after `--max-attempts` (default 3). `run_once` drains until empty/rate-limited/transient failure; `run_forever` repeats every `--interval` seconds (default 30 s). CLI: `python -m duco_server.workers.promo [--once] [--interval SECONDS] [--capacity N] [--refill RATE] [--max-attempts N]` |
| `alts.py` | `AltAccountChecker` validates IPs/usernames/addresses asynchronously and persists checks. `check_ip` records the first username seen for an IP, reports the ordered cluster for additional usernames, and flags `is_alt` once 3+ distinct usernames share the IP (the first username remains primary and is never flagged/re-inserted); optional whitelisted IPs/usernames skip all writes. `check_chain_account` binds an address to the first username and reports `is_mismatch` with the existing username for later different users (whitelisted usernames skip). CLI: `python -m duco_server.workers.alts check-ip IP USERNAME` or `check-chain ADDRESS USERNAME` (prints `OK`/`OBSERVED`/`ALT`/`LINKED`/`MISMATCH`) |
| `admin.py` | Admin CLI (`python -m duco_server.workers.admin`, stdlib `argparse`) separated from the server process and authenticated by OS/env access: `balance`, `ban --reason`, `unban`, `verify`, `unverify`, `jail`, `unjail`, `whitelist-user`, `unwhitelist-user`, `whitelist-ip`, `unwhitelist-ip` and `pools`. Ban/unban and verify/unverify update `users` (`ban`/`rig_verified` metadata/`version`) and insert `audit_log` rows in one PostgreSQL transaction; jail/whitelist commands atomically maintain the legacy text lists via `infra/moderation_lists.py` |
| `admin_tui.py` | Textual admin TUI (`python -m duco_server.workers.admin_tui`) sharing `admin_service.py` with the CLI. Connects to the same PostgreSQL and Redis instances as the gateway: account lookup with live balance/ban/indexed-session count, ban/unban with immediate Redis session revocation, disconnect, pool table refreshed periodically from `pools` (shows `PoolSync` telemetry) and an activity log |

### 3.5 Configuration (`config.py`)

`pydantic-settings` model loaded once at startup from environment variables:

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | `postgresql://duco:...@postgres:5432/duco` |
| `REDIS_URL` | `redis://redis:6379/0` |
| `SERVER_VER` | Version announced to clients |
| `PORTS` | Protocol ports (`2806-2815`); comma-separated ports and inclusive ranges are validated and parsed by `parse_ports` |
| `HMAC_SECRET` | Pool payload signing key |
| `POOL_PASSWORD` | Optional shared secret for `PoolLoginAdd`/`PoolLoginRemove`; pool list management is disabled when unset |
| `ADMIN_PASSWORD` | Optional shared secret for `DISC`; admin disconnects are disabled when unset |
| `TRONSCAN_API_KEY` | Optional TronScan pro API header for the price worker |
| `SMTP_*`, `DUCO_EMAIL`, `DUCO_EMAIL_PASS` | Outgoing mail |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | OAuth if needed |
| `LOG_LEVEL` | Log level |
| `HEALTH_HOST` | Health HTTP bind address (default `127.0.0.1`) |
| `HEALTH_PORT` | Optional health HTTP port; probes and `/metrics` are disabled when unset |
| `TLS_CERTFILE` / `TLS_KEYFILE` | Optional gateway TLS certificate/key (both required together) |
| `TLS_CLIENT_CA` | Optional CA bundle enabling client certificates; `TLS_REQUIRE_CLIENT_CERT=true` enforces mTLS |
| `POOL_TLS_CERTFILE` / `POOL_TLS_KEYFILE` / `POOL_TLS_CAFILE` | Optional client certificate/CA for outbound pool settlement HTTPS/mTLS |
| `POOL_REQUIRE_HMAC` | Require HMAC signatures on pool payloads (default `false`; unsigned `duco-pools-rs` payloads are accepted unless enabled) |
| `POOL_CURVE_FILE` | Curve JSON served at `/poolsyncdata/curve.json` (default `config/curve.json`) |
| `POOL_REWARDS_FILE` | Legacy `poolrewards.json` path used for `api.json` `Current difficulty` |
| `EXPORTER_OUTPUT_DIR` / `EXPORTER_PUBLIC_DIR` | Exporter output roots used by arq (defaults `config` and `.`) |
| `EXPORTER_JAILED_FILE` / `EXPORTER_NOTICES_DIR` | Jail text source and optional notices source directory for the exporter |
| `BACKUP_TOOL` | `pgbackrest` (default) or `wal-g` |
| `BACKUP_STANZA` | pgBackRest stanza name (default `duco`) |
| `BACKUP_PGDATA` | PostgreSQL data directory, required for `wal-g` |
| `BACKUP_BINARY` | Optional path overriding the tool executable |
| `FIREWALL_BINARY` | csf-compatible firewall executable (default `csf`) |
| `FIREWALL_TIMEOUT_SECONDS` | Firewall command timeout (default 10 s) |
| `FIREWALL_WHITELIST_PATH` | IP whitelist file (default `config/whitelisted.txt`) |
| `SMTP_TIMEOUT_SECONDS` | SMTP connection timeout (default 15 s) |

No secret has a default value; `.env` is local only, ignored by git and `600` permissions.
`POOL_PASSWORD` and `ADMIN_PASSWORD` are optional, but if present they must be non-empty;
leaving them unset disables the corresponding password-protected management commands.
`DATABASE_URL` must contain a non-empty password: settings loading and migrations fail fast
otherwise, and Docker Compose refuses to start PostgreSQL when `POSTGRES_PASSWORD` is unset
or empty. Invalid `PORTS` specs fail during settings validation.

`AdminSettings`/`get_admin_settings` load only `DATABASE_URL` and `REDIS_URL` (plus
optional `TRONSCAN_API_KEY`/`SERVER_VER`) for the admin CLI/TUI and exporter, so local
tooling does not require gateway-only secrets such as `HMAC_SECRET`.
`BackupSettings`/`get_backup_settings` load only the `BACKUP_*` variables for the backup
worker. `FirewallSettings`/`get_firewall_settings` load `FIREWALL_*`, and
`MailSettings`/`get_mail_settings` load `SMTP_*` plus `DUCO_EMAIL`/`DUCO_EMAIL_PASS`.

`main.py` is the gateway process entrypoint (`python -m duco_server.main`):
`GatewayApplication.create` connects PostgreSQL and Redis, builds the repository, session,
rate-limit, cache and handlers graph once, and creates one `GatewayServer` per configured
port sharing the same handlers and Redis limiters. `start` rolls back already-started
listeners on failure; `serve` waits for `SIGINT`/`SIGTERM` and then closes listeners,
drains active connections, and closes the database pool and Redis client.

---

## 4. Flows

### 4.1 Login (`LOGI`)

```
client ──LOGI,user,pass──▶ gateway
  gateway ──rate-limit(ip,user) Redis──▶ allow?
  gateway ──SELECT password_hash,ban FROM users──▶ PostgreSQL
  gateway ──Argon2id/bcrypt in threadpool──▶ verify
  gateway ──UPDATE users SET password_hash (if rehash needed)──▶ PostgreSQL
  gateway ──SET session:{token} TTL──▶ Redis
  gateway ──OK (token kept in connection state)──▶ client
```

- No master passwords; authentication only against the user's Argon2id or legacy bcrypt
  hash. `AuthHandler.handle_login` runs `verify_and_upgrade_password` in
  `asyncio.to_thread`; on success, `needs_rehash` detects legacy bcrypt (or outdated
  Argon2 parameters) and the handler calls `UserRepository.replace_password_hash` to
  persist the fresh Argon2id hash before creating the Redis session. Failed logins,
  unknown users and banned accounts never modify the stored hash. The legacy `LOGI`
  response remains `OK`; the session token is returned in `LoginResult.token` only to
  the server connection loop, which keeps it in connection state, revokes any previous
  token on re-login, and revokes the active token when the TCP connection closes.
- Failed attempts are counted atomically in Redis with a time window.
- Internal errors are logged with a correlation id; the client gets a generic message.

### 4.2 Balance (`BALA`)

1. Validate session in Redis; missing/invalid token returns `NO,Not logged in`.
2. Read `balance:{user}` from Redis (TTL 5 s) or `SELECT balance FROM users`.
3. Every balance write invalidates the Redis key.
4. `BALA` without a username returns the session user's balance; an explicit username
   requests that account's public balance while still requiring a valid session.
5. Unknown accounts return `NO,This account doesn't exist` and are not cached.

### 4.3 Pool sync (`PoolSync`)

```
PoolLogin ─▶ bind pool identifier to connection
PoolSync (JSON) ─▶ Pydantic validation
  BEGIN
    UPDATE pools SET cpu, ram, connections, lastsync = now()
      WHERE identifier = bound_pool_id RETURNING identifier
    UPDATE chain_state SET blocks = blocks + blockIncrease
  COMMIT
  SyncOK
```

- `PoolSync` without a successful `PoolLogin` on the same connection returns
  `No PoolID provided`; a pool removed during the session returns
  `NO,Identifier not found`.
- Pool telemetry and the block counter change atomically; a missing pool rolls back
  without incrementing blocks.
- Reward/worker settlement (`post=true`) runs `PoolSettlementService.settle(pool_id)`:
  it resolves the pool host/name (`PoolsRepository.get_settlement_target`), fetches
  `http://<host>/rewards_<urlencoded name>.json` (required) and
  `http://<host>/workers_<urlencoded name>.json` (optional; failures are logged without
  blocking rewards) through `httpx.AsyncClient` (15 s timeout, 1 MiB payload cap).
- `rewards_*.json` supports both the batch schema `{"batch_id": "...", "entries":
  [{"id": "...", "username": "...", "amount": "1.5"}]}` and the real `duco-pools-rs`
  map `{"username": 1.5}` (entry id = username, batch id derived from payload hash). Entries are validated into `PoolRewardBatch` (positive
  finite `Decimal` amounts, unique entry ids, identifier-safe batch/entry components).
  `TransactionRepository.credit_pool_rewards` inserts a `kind='reward'` transaction with
  idempotency key `pool_id:batch_id:entry_id` (`INSERT ... SELECT ... WHERE EXISTS user
  ... ON CONFLICT (idempotency_key) DO NOTHING RETURNING id`) and only then increments the
  user's balance/version in the same transaction; retries and unknown users are skipped
  without double-crediting.
- `workers_*.json` accepts a `threadid -> worker` mapping or a list of worker objects
  with `MinerHeartbeat` fields; valid entries are persisted through
  `MinerRegistryWorker.touch` (PostgreSQL + Redis TTL) and malformed entries are skipped.

### 4.4 Transfer

`SEND` runs in a single PostgreSQL transaction:

1. Validate the authenticated session and transfer fields in the domain/handler.
2. Lock both user rows in one query:
   `SELECT username, balance FROM users WHERE username = ANY($1::text[]) ORDER BY username FOR UPDATE`.
   Sorting usernames before locking prevents deadlocks between opposite-direction transfers.
3. Return a typed failure if sender or recipient is missing or the sender balance is lower
   than the amount; otherwise update both balances atomically and increment both `version`
   values.
4. Insert one `transactions` row (`username=sender`, negative `delta`, `kind='transfer'`,
   `recipient`, `memo`, generated `tx_hash`, `ip_addr`) in the same transaction and return
   the hash to the client.
5. After commit, best-effort invalidate both Redis balance cache entries.

The legacy `SEND` command has no client idempotency key; `idempotency_key` remains `NULL`
for these movements, so a client retry after an ambiguous disconnect can create a second
transfer. Idempotency keys are reserved for operations with a stable external identifier
(such as pool rewards). The generated `tx_hash` is an immutable transaction reference and
is not a blockchain hash.

### 4.5 Registration (`REGI`)

```
client ──REGI,user,pass,email──▶ gateway
  gateway ──rate-limit(ip) Redis──▶ allow?
  gateway ──validate username/password/email (domain)──▶ ok?
  gateway ──Argon2id hash in threadpool──▶ insert users row──▶ PostgreSQL
  gateway ──OK or legacy duplicate/invalid response──▶ client
```

1. Registration is rate-limited per IP before any hashing or database work.
2. `validate_username`, `validate_new_password` and `normalize_email` enforce the
   database constraints; the email is trimmed and lowercased before insertion.
3. `UserRepository.create_user` inserts username, Argon2id hash and email in one
   statement with `ON CONFLICT DO NOTHING`. If no row is inserted, a follow-up query
   distinguishes a taken username from a taken email and returns the corresponding
   legacy error. The account starts with the schema default balance `0`.
4. This implementation creates the account immediately and returns `OK`; the legacy
   pre-registration confirmation email is intentionally not sent.

### 4.6 Password change (`CHGP`)

```
client ──CHGP,old,new (session)──▶ gateway
  gateway ──resolve session token──▶ Redis
  gateway ──rate-limit(user) Redis──▶ allow?
  gateway ──SELECT password_hash,ban FROM users──▶ PostgreSQL
  gateway ──verify old password in threadpool──▶ valid?
  gateway ──Argon2id hash new password in threadpool──▶ new hash
  gateway ──conditional UPDATE password_hash (CAS)──▶ PostgreSQL
  gateway ──OK,Your password has been changed──▶ client
```

- A missing/expired session returns `NO,Not logged in`; no user lookup occurs.
- The old password is verified against the stored Argon2id or legacy bcrypt hash before
  any write. Wrong old passwords never modify the hash.
- The update uses the verified hash as `expected_password_hash`; it increments
  `users.version` and succeeds only if the stored hash is still unchanged. Lost races are
  retried up to three times so a concurrent login that migrated bcrypt to Argon2id does
  not block the password change. If another password change won, the new stored hash no
  longer matches the old password and the legacy mismatch response is returned. The
  handler never overwrites an unverified hash.
- Sessions are not revoked by a password change in this protocol slice; the connection's
  existing token remains valid until normal expiry/revocation.

### 4.7 Active miners

- Every share/session updates a TTL entry in Redis and/or `miner_sessions` in PostgreSQL
  (`expires_at`). `MinerRegistryWorker.touch(heartbeat)` persists the session through
  `MinerSessionRepository.upsert_session` and writes the JSON snapshot to
  `miner:{threadid}` with the configured TTL. Heartbeats refresh `last_seen` and extend
  `expires_at`; thread ids, usernames, telemetry, text fields and IP addresses are
  validated in the domain before any write.
- `miner_registry.py` removes entries by expiry: `run_once` deletes `miner_sessions` rows
  with `expires_at <= now` and removes the matching `miner:{threadid}` Redis keys (Redis
  TTLs normally expire them first; the sweep also clears entries whose cache TTL was
  lost). Redis cleanup failures are logged without restoring deleted database rows.
- `exporter.py` dumps the current snapshot to `minerapi.db` (`Miners`), plus
  `transactions.db` (`Transactions`) and `pools_database.db` (`PoolList`), and the public
  feeds `api.json`, `jailed.json`, `foundBlocks.json`, `balances.json`,
  `transactions.json` and `banned.txt`, plus `config/prices.json` (and optional
  `config/notices/*.json`), each cycle. CPU/RAM are sampled with `psutil`; difficulty
  comes from the legacy poolrewards file (or `0` when unavailable).

### 4.8 Prices

- `prices.py` worker fetches exchange rates and CoinGecko USD prices concurrently with
  `httpx.AsyncClient` (15 s timeout). Required-source failures skip the cycle without
  writing; optional Magi/TronScan failures simply omit `xmg`/`sunswap`.
- Prices are computed in `Decimal` and rounded to 8 decimals: `bch`, `trx`, `nano`,
  `xmg`, optional `sunswap` from the TronScan pool ratio, optional `pancake`/`sushi`/
  `ubeswap` from a legacy chain-prices JSON file, and `max` when above `0.001`.
- `PriceRepository.upsert_prices` writes all assets for the current UTC day in one
  transaction using `ON CONFLICT (asset, day) DO UPDATE` (idempotent re-runs).
- `--once` performs one cycle; continuous mode repeats with `--interval` (default 300 s).
  Redis refresh of derived read-models is handled by the exporter once implemented.

### 4.9 Admin disconnect (`DISC`)

```
client ──DISC,user,secret──▶ gateway
  gateway ──ADMIN_PASSWORD configured?──▶ disabled response if unset
  gateway ──rate-limit(ip) Redis──▶ allow?
  gateway ──constant-time secret compare──▶ valid?
  gateway ──Lua: SMEMBERS session:user:user + DEL tokens──▶ Redis
  gateway ──OK,Added user to disconnect list──▶ client
```

1. If `ADMIN_PASSWORD` is unset, `DISC` returns `NO,Admin commands disabled`.
2. Requests consume the per-IP token bucket before the secret comparison.
3. A wrong secret returns `NO,Incorrect password` and leaves sessions untouched.
4. A valid secret runs `SessionStore.revoke_user_sessions`, which atomically deletes
   every token listed in `session:user:{username}` and the index itself. Existing
   connections keep their socket open, but session-authenticated commands (`BALA`,
   `SEND`, `CHGP`) fail because their token no longer resolves.

### 4.10 Admin CLI

`python -m duco_server.workers.admin` connects directly to PostgreSQL using the same
`DATABASE_URL` setting and never opens protocol listeners:

- `balance USERNAME`: prints the normalized `NUMERIC(30,10)` balance or exits `1` when
  the account does not exist.
- `ban USERNAME --reason TEXT [--actor ACTOR]`: sets `ban = 1`, stores the single-line
  reason, increments `version` and inserts a `ban` row in `audit_log` within the same
  transaction.
- `unban USERNAME [--actor ACTOR]`: resets `ban = 0`, `ban_reason = 'None'`, increments
  `version` and inserts an `unban` audit row.
- `pools`: lists registered pools with host/IP/port/status/connections/flags.

### 4.11 Admin TUI

`python -m duco_server.workers.admin_tui [--refresh-interval SECONDS]` opens a
Textual dashboard connected to the same PostgreSQL and Redis used by the gateway:

- **Accounts**: load a username to display normalized balance, ban status/reason,
  version and the current Redis-indexed session count. Banning first commits the user
  update and `audit_log` entry, then revokes all indexed Redis sessions so live gateway
  connections lose session-authenticated access immediately. Unban clears the flag;
  Disconnect revokes indexed sessions without changing the ban flag.
- **Pools**: `PoolsRepository.list_pools` reloads the pool table on demand and every
  `--refresh-interval` seconds, showing `PoolLogin`/`PoolSync` status, host, port,
  connections, flags and last sync time. The form validates fields with `domain/pools.py`
  and inserts via `PoolsRepository.add_pool`; removing the selected row calls
  `remove_pool`, so the next `PoolSync` from that pool returns `NO,Identifier not found`.
- **Activity**: timestamped local log of loaded accounts, moderation actions, session
  revocations and errors.
- `--refresh-interval 0` disables periodic pool refresh. The TUI uses the same
  `DATABASE_URL`/`REDIS_URL` settings as the gateway and requires Textual as a runtime
  dependency.

---

## 5. Data model (PostgreSQL 18)

Every table from the SQLite files is mapped to PostgreSQL. The legacy layout is
normalized where it stored multiple values or one table per asset; no domain data is
dropped.

### 5.1 SQLite → PostgreSQL mapping

| SQLite database / table | Legacy columns | PostgreSQL table | Notes |
|---|---|---|---|
| `crypto_database.db :: Users` | `username, password, email, balance, created, rig_verified, last_seen, stake, warnings, ban_reason, ban, max_miners, reg_country, trustscore, miner_password` | `users` | `password` → `password_hash`; `created` → `created_at`; `last_seen` preserved as nullable `TIMESTAMPTZ`; adds `version` |
| `transactions.db :: Transactions` | `id, timestamp, username, recipient, amount, hash, memo, ip_addr` | `transactions` | `timestamp` → `ts`; `hash` → `tx_hash`; `ip_addr` preserved as `INET`; `id` → `legacy_tx_id`; adds `kind`, signed `delta` and `idempotency_key` |
| `foundBlocks.db :: Blocks` | `timestamp, finder, amount, hash` | `blocks` | `hash` is the primary key; `timestamp` → `ts` |
| `duino_blockchain.db :: Server` | `blocks, lastBlockHash` | `chain_state` | Single-row table enforced by the `one_row` check; seeded with the initial block |
| `pools_database.db :: PoolList` (and legacy `Pools`) | `identifier, name, ip, port, Status, hidden, cpu, ram, connections, icon, lastsync, region, type, disabled, url` | `pools` | `ip` → `INET`; `port` → `INTEGER`; `Status` → `status`; `url` kept for the newer pool records |
| `minerapi.db :: Miners` | `threadid, username, hashrate, sharetime, accepted, rejected, diff, software, identifier, algorithm, pool, walletid, threads, kolkaid, ping, iot, sharerate` | `miner_sessions` | Live snapshot, not copied by the ETL; TTL columns `last_seen`/`expires_at` and `ip` added; legacy `threadid` preserved |
| `alt_accounts.db :: alt_accounts` | `ip_addr, usernames, change` | `alt_accounts` | CSV `usernames` normalized to one row per `(ip_addr, username)`; `change` → `changed_at`; `position` keeps CSV order |
| `alt_accounts.db :: chain_accounts` | `address, username` | `chain_accounts` | One row per chain address |
| `gift_cards.db :: Cards` | `timestamp, username, value, key` | `gift_cards` | `timestamp` → `ts`; `key` is the primary key |
| `limits.db :: Limits` | `username, exlimit, last` | `limits` | `last` → `TIMESTAMPTZ` |
| `charts/prices.db :: prices_<asset>` (one table per asset: 13 price tables) | `day_unix, day, price` | `price_history` | Normalized to `(asset, day, day_unix, price)`; `asset` is the table suffix (e.g. `xmg`, `bch`, `trx`, `nano`, `max`, `sunswap`, `ubeswap`, `pancake`, `sushi`, `nodes`, `fluffy`, `justswap`, `bitstorage`) |
| — | — | `audit_log` | New table for admin actions and sensitive changes |

Tables excluded from the ETL: `sqlite_sequence` (SQLite internal) and `minerapi.db ::
Miners` (ephemeral snapshot, recreated by `workers/exporter.py` from `miner_sessions`).

### 5.2 Schema rules

| Table | Purpose |
|---|---|
| `users` | Account, password hash, email, `balance NUMERIC(30,10)` with `CHECK (balance >= 0)`, flags, `version` |
| `transactions` | Immutable movements: `delta NUMERIC(30,10)`, `kind`, `recipient`, `memo`, `tx_hash`, `ip_addr`, `legacy_tx_id`, unique `idempotency_key` |
| `blocks` | Found blocks (unique hash) |
| `chain_state` | Single row with `blocks` and `last_block_hash` |
| `pools` | Registered pools and their state |
| `miner_sessions` | Active miners with `threadid`, `expires_at` TTL and `last_seen` |
| `alt_accounts` | Normalized `(ip_addr, username, changed_at, position)` |
| `chain_accounts` | Chain address ↔ username |
| `gift_cards` | Gift card keys and values |
| `limits` | Per-user limits and last update |
| `price_history` | Daily `(asset, day, day_unix, price)` price |
| `audit_log` | Admin actions and sensitive changes |

- `Decimal` in Python, `NUMERIC(30,10)` in SQL; `float` is never used for balances.
- `TIMESTAMPTZ` for all dates; legacy epoch integers and `dd/mm/YYYY HH:MM:SS` strings are
  converted during ETL and invalid values are reported.
- Indexes on `(username, id DESC)` and `(recipient, id DESC)` for transaction history,
  `(balance DESC)` for leaderboards and `(expires_at)` for miner expiry.
- Parameterized SQL only; never `SELECT *`.
- Schema versioned with Alembic under `migrations/` (`0001_initial_schema`).
- PostgreSQL configuration: `synchronous_commit=on`, `wal_compression=on`,
  `pg_stat_statements`, `auto_explain`, slow query logging (`250ms`), `scram-sha-256`
  authentication, PgBouncer in transaction mode when multiple gateway replicas connect.
- Backups: continuous PITR with `pgbackrest` or `wal-g` (weekly full, daily incremental,
  WAL archiving) orchestrated by `workers/backups.py`; test restores are mandatory.

### 5.3 Key DDL

The complete DDL is in `migrations/versions/0001_initial_schema.py`. Core tables:

```sql
CREATE EXTENSION IF NOT EXISTS citext;

CREATE TABLE users (
    username        TEXT PRIMARY KEY CHECK (username ~ '^[A-Za-z0-9_-]{1,64}$'),
    password_hash   TEXT NOT NULL,
    email           CITEXT UNIQUE,
    balance         NUMERIC(30,10) NOT NULL DEFAULT 0 CHECK (balance >= 0),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    rig_verified    BOOLEAN NOT NULL DEFAULT FALSE,
    last_seen       TIMESTAMPTZ,
    stake           INTEGER NOT NULL DEFAULT 0,
    warnings        INTEGER NOT NULL DEFAULT 0,
    ban_reason      TEXT NOT NULL DEFAULT 'None',
    ban             INTEGER NOT NULL DEFAULT 0,
    max_miners      INTEGER NOT NULL DEFAULT 2,
    reg_country     TEXT NOT NULL DEFAULT 'None',
    trustscore      INTEGER NOT NULL DEFAULT 0,
    miner_password  INTEGER,
    version         BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE transactions (
    id               BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    ts               TIMESTAMPTZ NOT NULL DEFAULT now(),
    username         TEXT NOT NULL REFERENCES users(username),
    delta            NUMERIC(30,10) NOT NULL,
    kind             TEXT NOT NULL CHECK (kind IN ('reward', 'transfer', 'block', 'adjust')),
    recipient        TEXT REFERENCES users(username),
    memo             TEXT,
    tx_hash          TEXT,
    ip_addr          INET,
    legacy_tx_id     BIGINT UNIQUE,
    idempotency_key  TEXT UNIQUE
);
CREATE INDEX transactions_username_id_idx ON transactions (username, id DESC);
CREATE INDEX transactions_recipient_id_idx ON transactions (recipient, id DESC);
CREATE INDEX transactions_ts_idx ON transactions (ts);
CREATE INDEX transactions_tx_hash_idx ON transactions (tx_hash);
```

### 5.4 Additional SQLite tables (migration `0002_missing_sqlite_tables`)

These tables exist in the live SQLite files but were missing from revision `0001`:

| SQLite database / table | Legacy columns | PostgreSQL table | Notes |
|---|---|---|---|
| `charts/active_users.db :: data` | `day_unix, day, registeredusers, activeminers, hashrate` | `network_stats` | `day` primary key; `day_unix` unique; `hashrate` kept as `TEXT` |
| `historic_data.db :: balance_data` | `id, username, timestamp, balance` | `balance_history` | `timestamp` (epoch) → `ts`; indexes `(username, ts DESC)` and `(ts DESC)` |
| `iot_data.db :: iot_data` | `id, username, timestamp, threadid, name, value` | `iot_readings` | `timestamp` (epoch) → `ts`; indexes `(username, ts DESC)` and `(threadid, ts DESC)` |
| `ducocube_earnings.db :: dailyprofits` | `username, balance, last_update` | `ducocube_daily_profits` | `last_update` (epoch) → `TIMESTAMPTZ` |
| `ducocube_earnings.db :: users` | `username, balance, last_update` | `ducocube_users` | Separate legacy dataset |
| `tempTokens.db :: tmpTokens` | `username, email, token, time` | `temporary_tokens` | `token` primary key; `time` → `created_at` |
| `alt_addresses.sqlite :: unnamed` | `key, value` | `alt_addresses` | Key/value cache; `value` as `BYTEA` |

### 5.5 Rig verification metadata (migration `0003_rig_verified_metadata`)

Legacy `Users.rig_verified` is not a boolean. It stores the verification verdict plus an
audit trail: `No` and `no` mean unverified (default), while admin actions write
`yes@<unix_ts>@<admin>` or `no@<unix_ts>@<admin>`. Five rows use the older comma format
`yes,<timestamp>,<admin>`. `Server.py` and `app.py` detect verification with
`"yes" in rig_verified.lower()`, which is why the column remained `TEXT`.

PostgreSQL keeps `rig_verified BOOLEAN` as the parsed state and adds:

| Column | Type | Meaning |
|---|---|---|
| `rig_verified_at` | `TIMESTAMPTZ` | Timestamp embedded in the legacy value, if any |
| `rig_verified_by` | `TEXT` | Admin/actor that verified or unverified the account |

The ETL maps `yes...` → `TRUE`, `no...`/`No`/`NULL` → `FALSE`, and extracts the timestamp
and actor from both `@` and comma formats.

### 5.6 Pool host metadata (migration `0004_pool_host`)

Legacy `PoolList.ip` is a text field that may contain either an IP address or a hostname.
PostgreSQL keeps the normalized `pools.ip INET` column for parseable addresses and adds
`pools.host TEXT` to preserve the exact value reported by `PoolLogin`/`PoolLoginAdd`.
`host` remains nullable so existing ETL rows are untouched until the next pool login.

---

## 6. REST API compatibility (`app.py`)

`app.py` is a separate service that consumes data produced by the master server. While it
remains unchanged, the master server provides two interfaces:

1. **Read-models** generated by `workers/exporter.py` from PostgreSQL/Redis with fixed
   schemas and atomic writes (`tmp` + `os.replace` for JSON, WAL mode for SQLite):

   | File | Content |
   |---|---|
   | `config/minerapi.db` | `Miners` snapshot (~10 s or on change) |
   | `config/transactions.db` | `Transactions` history (incremental) |
   | `config/pools_database.db` | `PoolList` |
   | `api.json`, `config/prices.json` | Server status/prices JSON |
   | `foundBlocks.json`, `balances.json`, `transactions.json` | Public feeds |
   | `config/notices/*.json`, `banned.txt`, `jailed.json` | Notice and moderation lists |

   Implemented: `config/minerapi.db`, `config/transactions.db`,
   `config/pools_database.db` (WAL-mode SQLite snapshots), plus `api.json`,
   `config/prices.json`, `config/notices/*.json` (published from `--notices-dir`),
   `foundBlocks.json`, `balances.json`, `transactions.json`, `banned.txt` and
   `jailed.json` (atomic `tmp` + `os.replace` writes), produced by
   `python -m duco_server.workers.exporter`. `tests/contract/test_app_compat.py`
   verifies that `compat/Server.py` exports every symbol imported by the production
   `app.py` and that path/version constants match the production `Server.py` literals
   (skipped when the production checkout is not available; override with
   `DUCO_PROD_APP`).

2. **Compatibility facade** (`compat/Server.py`): re-exports the symbols the REST service
   imports (`DB_TIMEOUT`, `CONFIG_MINERAPI`, `SERVER_VER`, `buy_finished_mail`,
   `CONFIG_PRICES_DB`, `CONFIG_TRANSACTIONS`, `API_JSON_URI`, `temporary_ban`,
   `CONFIG_LIMITS`, `CONFIG_ALTS`, plus database/jail/whitelist path constants) with no
   heavy side effects on import: no database, Redis, network or subprocess connection is
   opened. Legacy hooks delegate to real backends lazily on call:
   `temporary_ban`/`perm_ban` use `infra/firewall.py` (`csf -td`/`csf -d` via validated
   argv, honouring the whitelist), and `buy_finished_mail` looks up the user's email in
   PostgreSQL and sends the rendered purchase-finished message through
   `infra/mailer.py` SMTP delivery. Errors/configuration gaps log a warning and return
   `False`; successful delivery/ban returns `True`; whitelisted IPs return `False`.

The contract is verified by `tests/contract/test_app_compat.py`, which starts an unmodified
copy of `app.py` against generated files and checks its main endpoints.

---

## 7. Security

| Control | Implementation |
|---|---|
| Credentials | Environment variables/secret manager; zero credentials in code; `gitleaks` in pre-commit |
| Authentication | Argon2id in threadpool with transparent migration from legacy bcrypt on successful login; atomic Redis rate limit; no master passwords; random-token TTL sessions |
| SQL | Parameterized queries only; no raw-SQL command interface |
| Network input | Strict parser, size/field limits, JSON + Pydantic; `ast.literal_eval`, `eval`, `exec`, `pickle` forbidden |
| Pools | HMAC-SHA256 payload signatures with constant-time verify, optional TLS/mTLS gateway listeners and outbound pool HTTPS/mTLS client certificates, validated payloads, idempotent rewards |
| Transport | TLS at Caddy or native TLS/mTLS in the gateway (`TLS_CERTFILE`/`TLS_KEYFILE`/`TLS_CLIENT_CA`); only protocol ports exposed |
| Isolation | Dedicated `duco` system/container user, `640` file permissions, no shell commands from the server |
| Errors | Generic messages to clients; details only in structured logs with correlation id |
| Audit | `audit_log` table for admin actions and sensitive changes |

---

## 8. Scalability, performance and observability

- **Horizontal gateway**: N stateless replicas behind Caddy/L4; sessions in Redis;
  `SO_REUSEPORT` where applicable.
- **Transactions**: PostgreSQL with idempotency; read replica for workers/internal
  queries; partitioning by user if needed.
- **Bounded concurrency**: `arq` workers, `asyncpg` pool, per-IP connection limits and
  timeouts on all I/O.
- **TTL-driven state**: active miners/sessions expire automatically in Redis/PostgreSQL.
- **Caching**: Redis for balances (short TTL + invalidation) and public snapshots.
- **Atomic file writes** for all generated JSON.
- **Async runtime**: `infra/runtime.py` runs the gateway and arq worker on `uvloop`
  (`uvloop>=0.24` on non-Windows platforms, marker-gated in dependencies) and falls back
  to `asyncio.run` where unavailable.
- **Observability**:
  - Structured JSON logs (`infra/logging_config.py`: `timestamp`, `level`, `component`,
    `logger`, `message`, `correlation_id`, extra fields and formatted exceptions) wired
    in the gateway and arq worker; each gateway connection binds a correlation id.
  - Prometheus metrics (`infra/metrics.py`, `prometheus-client`): active/total
    connections, commands by name/outcome, command duration histogram (p95), shares by
    outcome, errors by component/kind, last PoolSync timestamp per pool and readiness
    gauge, exposed at `GET /metrics` on the health port.
  - Prometheus metrics: active connections, commands/s, shares/s, p95 latency, errors, age
    of last `PoolSync`, queue sizes, DB/Redis connections.
  - Alerts: gateway down, slow DB, Redis down, failed backup, exporter lag, queue above
    threshold, anomalous total balance.
  - `/healthz` (liveness: always `200 ok`) and `/readyz` (readiness: checks
    `SELECT 1` in PostgreSQL and Redis `PING`, returning `200 ok` or `503 not ready`)
    served by `gateway/health.py` on `HEALTH_HOST:HEALTH_PORT` when `HEALTH_PORT` is
    configured; other paths return `404`, non-GET/HEAD return `405`, and the server
    starts/stops with the gateway lifecycle.
  - Optional OpenTelemetry traces on login, reward and transfer.

---

## 9. Infrastructure: Docker + Caddy

All infrastructure runs with Docker Compose:

| Service | Image | Role |
|---|---|---|
| `postgres` | `postgres:18-alpine` | Source of truth. Named volume `postgres_data` → `/var/lib/postgresql` (PostgreSQL 18 layout), healthcheck `pg_isready`, port bound to `127.0.0.1:5432` |
| `redis` | `redis:7-alpine` | Sessions, rate limit, miner TTLs, `arq` queues. AOF persistence, volume `redis_data`, healthcheck `redis-cli ping`, port bound to `127.0.0.1:6379` |
| `caddy` | built from `infra/caddy/Dockerfile` | Edge proxy. HTTP reverse proxy and raw TCP stream proxy for protocol ports `2806-2815` using `caddy-l4` |

### Caddy details

- `infra/caddy/Dockerfile` builds Caddy 2 with `xcaddy` adding
  `github.com/mholt/caddy-l4` (layer 4 support is not in the official image).
- `infra/caddy/Caddyfile` defines layer 4 servers on ports `2806-2815`, each forwarding TCP
  to `$DUCO_GATEWAY_HOST:<port>` (default `host.docker.internal`, resolved to the host
  gateway via `extra_hosts: host.docker.internal:host-gateway`).
- When the gateway runs as a container on the same Compose network, set
  `DUCO_GATEWAY_HOST` to the gateway service name instead.
- Caddy also serves HTTP on port 80 (`DUCO_DOMAIN`, default `:80`; host binding
  `DUCO_HTTP_BIND`, default `127.0.0.1`; ports 80 and 443 are published for optional
  automatic HTTPS when `DUCO_DOMAIN` is a public hostname) and reverse-proxies
  `/pool_sync/*` and `/poolsyncdata/*` to `$DUCO_GATEWAY_HOST:8080` (the gateway
  health/HTTP API port).
- Caddy admin API stays internal to the container network; only `2806-2815` and the
  optional HTTP port are published.
- TLS: Caddy terminates HTTP; raw protocol keeps passthrough to a TLS-enabled gateway or is
  terminated at the layer 4 proxy as clients are upgraded.
- Compose volumes: `postgres_data`, `redis_data`, `caddy_data`, `caddy_config`.

### Deployment

- `docker compose up -d --build` builds the multi-stage `Dockerfile` (uv
  `--frozen --no-dev --no-editable`, non-root `duco` user) and starts `postgres`,
  `redis`, `gateway`, `worker` and `caddy`. `gateway` runs `python -m duco_server.main`
  with `HEALTH_PORT=8080` (published on `127.0.0.1:8080`), `worker` runs
  `arq duco_server.workers.tasks.WorkerSettings` with a persistent `worker_data:/data`
  volume for exporter outputs (`EXPORTER_*` env), and Caddy proxies to `gateway:2806-2815`.
- Application can also run as `systemd` units (`duco-gateway@.service`,
  `duco-worker.service`) with `SIGTERM` graceful shutdown and connection draining.
- Protocol ports and the HTTP pool-sync endpoint are published by Caddy; PostgreSQL and
  Redis stay on the internal network/localhost.

---

## 10. Folder organization

```
.
├── docker-compose.yml          # PostgreSQL 18, Redis 7, Caddy
├── infra/
│   └── caddy/
│       ├── Dockerfile          # Caddy 2 + caddy-l4
│       └── Caddyfile           # TCP stream proxy :2806-2815
├── pyproject.toml              # project metadata, ruff, mypy, pytest, coverage
├── uv.lock                     # locked dependencies
├── alembic.ini                 # Alembic configuration
├── migrations/
│   ├── env.py                  # async migration environment
│   ├── script.py.mako
│   └── versions/
│       └── 0001_initial_schema.py  # full PostgreSQL 18 schema
├── lefthook.yml                # pre-commit / pre-push / commit-msg hooks
├── .github/
│   ├── workflows/ci.yml        # lock check, ruff, mypy, pytest, pip-audit
│   └── dependabot.yml          # weekly updates (uv, actions, docker)
├── doc/
│   └── ARCHITECTURE.md         # this document
├── scripts/
│   └── validate-commit-msg.sh  # Conventional Commits validation
├── src/
│   └── duco_server/
│       ├── __init__.py
│       ├── config.py           # pydantic-settings
│       ├── main.py             # gateway / worker entrypoints
│       ├── gateway/
│       │   ├── server.py       # asyncio server, TLS, lifecycle
│       │   ├── protocol.py     # strict line parser
│       │   ├── ratelimit.py    # Redis token bucket
│       │   ├── sessions.py     # Redis sessions
│       │   ├── health.py       # /healthz and /readyz HTTP probes
│       │   └── handlers/       # auth, accounts, balance, transfers, history, pool_sync, misc
│       ├── domain/
│       │   ├── accounts.py
│       │   ├── transactions.py
│       │   ├── mining.py
│       │   └── pools.py
│       ├── infra/
│       │   ├── db.py
│       │   ├── redis.py
│       │   ├── mailer.py
│       │   └── repos/          # users, transactions, blocks, pools, alts, prices, miner_sessions
│       ├── workers/
│       │   ├── tasks.py
│       │   ├── etl.py
│       │   ├── prices.py
│       │   ├── miner_registry.py
│       │   ├── exporter.py
│       │   ├── backups.py
│       │   ├── promo.py
│       │   ├── alts.py
│       │   └── admin.py
│       └── compat/
│           └── Server.py       # facade for app.py
└── tests/
    ├── unit/
    ├── integration/
    ├── contract/
    └── test_package.py
```

Module boundaries:

- `gateway/` only parses protocol, manages connections/sessions and calls `domain/`.
- `domain/` contains business rules and depends on repository interfaces, not on network
  or concrete database drivers.
- `infra/` implements PostgreSQL, Redis, repositories and mail delivery.
- `workers/` are separate entrypoints sharing `domain/` and `infra/`.
- `compat/` and `exporter.py` are the only bridges to the external REST service.

---

## 11. Quality tooling

- **Environment**: `uv` with `uv.lock`; Python 3.12+; `lefthook install` for git hooks.
- **Lint/format**: `ruff check`, `ruff format --check`.
- **Types**: `mypy --strict` on `src/`.
- **Tests**: `pytest` + `pytest-asyncio` + `pytest-cov`, minimum 80% coverage; unit,
  integration (PostgreSQL/Redis testcontainers) and contract tests.
- **Security**: `pip-audit`, `gitleaks`.
- **Hooks**:
  - pre-commit: `uv lock --check`, ruff lint/format, mypy.
  - pre-push: pytest with coverage threshold, `pip-audit`.
  - commit-msg: Conventional Commits validation.
- **CI**: GitHub Actions runs lock check, sync, ruff, mypy, pytest+coverage and pip-audit.
- **Dependencies**: Dependabot weekly PRs for `uv`, GitHub Actions and Docker.
- **Commands**:

```bash
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest --cov=duco_server --cov-report=term-missing --cov-fail-under=80
uv run pip-audit
uv lock --check
```
