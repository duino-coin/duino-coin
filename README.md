##

<img src="assets/Banner.jpg" />

##

<h1>Duino-Coin Master Server</h1>

This branch of the Duino-Coin repository contains the source code of the master-server and documentation for it.

## Documentation
Architecture and improvements are documented in [doc/ARCHITECTURE.md](doc/ARCHITECTURE.md).

## Administration

The admin CLI and Textual TUI use the same `DATABASE_URL` and `REDIS_URL` as the gateway
(they do not require `HMAC_SECRET`). Put them in `.env` or export them:

```bash
export DATABASE_URL="postgresql://duco:duco@localhost:5432/duco"
export REDIS_URL="redis://localhost:6379/0"

python -m duco_server.workers.admin balance alice
python -m duco_server.workers.admin ban alice --reason "multi-account" --actor mod
python -m duco_server.workers.admin unban alice --actor mod
python -m duco_server.workers.admin pools
python -m duco_server.workers.admin_tui --refresh-interval 5
python -m duco_server.workers.admin_tui --log-file logs/duco.log
```

The TUI is a 2x2 command console: Console (`DUCO Server $`), live Logs, Connections
(pools + active miners) and Metrics (CPU/RAM bars + sparklines, connections, sessions,
miners, hashrate, blocks, users, balance, transactions). Type `help` for all commands:
`account`, `balance`, `top`, `audit`, `ban`, `unban`, `disconnect`, `verify`,
`unverify`, `jail`, `unjail`, `whitelist-user`, `unwhitelist-user`, `whitelist-ip`,
`unwhitelist-ip`, `moderation`, `set-balance`, `pools`, `pool-add`, `pool-remove`,
`pool-logout`, `firewall`, `fw-unban`, `fw-tempban`, `fw-ban`, `logs`, `loglevel`,
`clearlogs`, `metrics`, `connections`, `refresh`, `clear`, `exit`.
Gateway and worker logs stream straight from `configure_logging` into the capped Redis
stream `duco:logs` (`REDIS_URL`); the Logs pane reads it live and shows the same records
the processes print to stdout. Restart gateway/worker after upgrading so they publish to
the stream. `LOG_FILE` is still optional for JSON files, and `--log-file PATH` is only a
fallback when Redis streaming is unavailable. Firewall commands read `csf.deny` +
`csf.tempban`; configure `FIREWALL_BINARY`, `FIREWALL_DENY_PATH` and
`FIREWALL_TEMPBAN_PATH` if needed.

Run the TUI tests without PostgreSQL/Redis using fakes:

```bash
uv run pytest tests/unit/test_admin_tui.py -q
```

## Price worker

Fetch current DUCO prices once or continuously using the same `DATABASE_URL`/`REDIS_URL`:

```bash
python -m duco_server.workers.prices --once
python -m duco_server.workers.prices --interval 300
```

The TUI shows live account/balance/ban/session data and pool sync telemetry, and can add
or remove pools from the live pool list. Banning or disconnecting a user revokes its
indexed Redis sessions so the running gateway enforces the change immediately.

## Miner registry worker

Expire stale active-miner sessions in PostgreSQL and Redis once or continuously:

```bash
python -m duco_server.workers.miner_registry --once
python -m duco_server.workers.miner_registry --interval 60
```

`MinerRegistryWorker.touch(heartbeat)` persists a validated `MinerHeartbeat` with a
120-second TTL in `miner_sessions` and caches it at `miner:{threadid}` in Redis. The
worker's sweep deletes expired database rows and their Redis cache entries.

## Exporter worker

Materialize legacy SQLite read-models (`config/minerapi.db`, `config/transactions.db`,
`config/pools_database.db`), price snapshot (`config/prices.json`) and public feeds
(`api.json`, `foundBlocks.json`, `balances.json`, `transactions.json`, `banned.txt`,
`jailed.json`) once or continuously:

```bash
python -m duco_server.workers.exporter --once
python -m duco_server.workers.exporter --interval 10 --output-dir config --public-dir .
python -m duco_server.workers.exporter --once --jailed-file config/jailed.txt --notices-dir notices
```

Each SQLite table is replaced atomically inside a WAL-mode transaction, and each JSON or
text feed is written through a temporary file and `os.replace`.

## Backup worker

Run weekly full (Sunday) and daily incremental PostgreSQL PITR backups with pgBackRest or
WAL-G:

```bash
BACKUP_TOOL=pgbackrest BACKUP_STANZA=duco python -m duco_server.workers.backups --once
BACKUP_TOOL=wal-g BACKUP_PGDATA=/var/lib/postgresql/data python -m duco_server.workers.backups --once
python -m duco_server.workers.backups --interval 86400
```

Commands are executed directly (no shell) with a one-hour timeout and captured output;
`--kind full|incr|auto` overrides the weekday schedule for a single run. Verify a restore
into a scratch directory (checks `PG_VERSION`, then cleans up):

```bash
python -m duco_server.workers.backups --restore-check
python -m duco_server.workers.backups --restore-check --restore-target /tmp/restore-test
```

The arq worker also runs `run_backup_restore_check_task` every Sunday at 05:00 UTC.

## REST compatibility facade

`duco_server.compat.Server` re-exports the legacy path/version constants (`CONFIG_MINERAPI`,
`CONFIG_TRANSACTIONS`, `API_JSON_URI`, `SERVER_VER`, ...) imported by `app.py` without
opening database/Redis connections on import. Legacy hooks delegate lazily to real
backends: `temporary_ban`/`perm_ban` run `csf -td`/`csf -d` with validated argv (no shell,
whitelist honoured; configure `FIREWALL_BINARY`), and `buy_finished_mail` looks up the
user email in PostgreSQL and sends via SMTP (`SMTP_HOST`/`SMTP_PORT`/`SMTP_USER`/
`SMTP_PASSWORD` or `DUCO_EMAIL`/`DUCO_EMAIL_PASS`). Failures log a warning and return
`False`.

## Alt-account checker

Run asynchronous alt-account/chain-account checks manually:

```bash
python -m duco_server.workers.alts check-ip 192.0.2.10 alice
python -m duco_server.workers.alts check-chain addr-1 alice
```

`AltAccountChecker` records `(ip, username)` pairs in `alt_accounts`, flags clusters of
3+ distinct usernames sharing an IP, and binds `chain_accounts` addresses to usernames.

## Promotional email worker

Drain the rate-limited Redis promotional email queue (`promo:queue`) with SMTP delivery:

```bash
python -m duco_server.workers.promo --once
python -m duco_server.workers.promo --interval 30 --capacity 10 --refill 1 --max-attempts 3
```

Queue rendered `PromoEmail` items with `PromoQueue(redis).enqueue(...)` in Python; failed
sends are requeued with an incremented `attempts` counter and dead-lettered to
`promo:failed` after `--max-attempts` (or immediately when the payload is malformed).

## Mining domain

`duco_server.domain.mining` provides pure DUCO-S1 helpers used when `JOB` mining is
enabled: `create_mining_job` (nonce + expected SHA-1 hash), `validate_share`/
`is_valid_share` (decimal, binary or integer nonce results), and `generate_block`
(with legacy `BLOCK_REWARD`/finder format).

## Pool settlement

`PoolSync` with `post: true` runs `PoolSettlementService.settle(pool_id)`: it fetches
`rewards_<pool name>.json` (and optionally `workers_<pool name>.json`) from the pool
host, credits reward entries idempotently with key `pool_id:batch_id:entry_id` in
`transactions`, and touches validated workers through the miner registry. Reward JSON:
`{"batch_id": "...", "entries": [{"id": "...", "username": "...", "amount": "1.5"}]}`.

## arq worker

Run all background workers through arq (`arq>=0.25`) with a single process:

```bash
arq duco_server.workers.tasks.WorkerSettings
# or
python -m duco_server.workers.tasks
```

Cron jobs: prices every 5 min, miner registry every minute, exporter every 10 s, promo
drain every 30 s, backups daily at 03:00 UTC. Queued jobs: `run_alt_ip_check_task`,
`run_alt_chain_check_task`. The module-level CLI workers (`python -m duco_server.workers.*
--once`) remain available for one-off runs.

## duco-pools-rs compatibility

The gateway greets each connection with `SERVER_VER` (default `4.0`), sends replies
without a trailing newline like legacy `send_data`, accepts commands without a trailing
newline after a short grace period (`duco-pools-rs` sends `PoolLogin`/`PoolLogout` that
way), supports `PoolLogin`, `PoolLogout`, `PoolSync` and serves the pool HTTP API on the
health port (also exposed through Caddy on port 80/443 at `/pool_sync/` and
`/poolsyncdata/`):
`POST /pool_sync/` (multipart `rewards`/`workers` files + query telemetry),
`GET /poolsyncdata/curve.json` (`POOL_CURVE_FILE`) and `GET /poolsyncdata/bans.json`.
Legacy reward maps `{"user": 1.23}` and short-key worker JSON (`u/h/a/r/d/sft/...`) are
accepted; HMAC signatures are verified when present and become mandatory with
`POOL_REQUIRE_HMAC=true`.

The exporter also generates the legacy SQLite files expected by the prod `app.py`:
`config/crypto_database.db`, `config/gift_cards.db`, `config/limits.db`,
`config/alt_accounts.db`, `charts/prices.db`, `charts/active_users.db`.

Additional admin CLI commands: `verify`, `unverify`, `jail`, `unjail`, `whitelist-user`,
`unwhitelist-user`, `whitelist-ip`, `unwhitelist-ip`. ETL `--files-dir PATH` publishes
legacy moderation/notice files.

## Health endpoints, metrics and logs

Set `HEALTH_PORT` (and optionally `HEALTH_HOST`, default `127.0.0.1`) to expose tiny
HTTP probes alongside the gateway:

- `GET /healthz` → `200 ok` (liveness).
- `GET /readyz` → `200 ok` when PostgreSQL `SELECT 1` and Redis `PING` succeed, else `503 not ready`.
- `GET /metrics` → Prometheus exposition (connections, commands by name/outcome, latency
  histogram, shares, errors, last PoolSync timestamp, readiness).

Gateway and arq worker log structured JSON (`timestamp`, `level`, `component`,
`correlation_id`, ...); each connection gets a correlation id. The gateway and arq worker
use `uvloop` on non-Windows platforms when installed (`uvloop>=0.24`).

## Pool HMAC and TLS/mTLS

When `HMAC_SECRET` is set, `PoolLogin`, `PoolSync` and `PoolLoginAdd` payloads must include
a hex HMAC-SHA256 `signature` over canonical compact JSON of the payload excluding
`signature` (`sign_pool_payload` in `domain/pools.py`). Invalid/missing signatures return
`NO,Invalid signature`. Optional gateway TLS/mTLS: `TLS_CERTFILE`, `TLS_KEYFILE`,
`TLS_CLIENT_CA`, `TLS_REQUIRE_CLIENT_CERT=true`; outbound pool settlement HTTPS client
certs: `POOL_TLS_CERTFILE`, `POOL_TLS_KEYFILE`, `POOL_TLS_CAFILE`.

## Legacy ETL

Import legacy production SQLite data into PostgreSQL (idempotent, batched, with per-table
read/written/skipped report):

```bash
python -m duco_server.workers.etl --legacy-dir /path/to/duino-coin-master-server --batch-size 1000
python -m duco_server.workers.etl --legacy-dir /path/to/master-server --tables users,transactions
```

## Docker deployment

Required `.env` values: `DATABASE_URL`, `REDIS_URL` (must include `REDIS_PASSWORD`),
`HMAC_SECRET`, `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, and optionally `DUCO_DOMAIN`
(without it Caddy only serves HTTP on `:80`). Do not push a `.env` file to git.

```bash
docker compose up -d --build
```

Compose builds the multi-stage `Dockerfile` and runs `migrate` (`alembic upgrade head`
before the gateway/worker start), `postgres`, `redis` (password-protected), `gateway`
(health port `127.0.0.1:8080`, trusting PROXY protocol only from Caddy's fixed address
`172.30.0.10`), `worker` (`arq duco_server.workers.tasks.WorkerSettings`) and `caddy`
(TCP `2806-2815` with optional TLS termination for clients when `DUCO_DOMAIN` is set
and PROXY protocol v1 to the gateway, plus HTTP/HTTPS `80`/`443` for `/pool_sync/`
and `/poolsyncdata/`). Do not set `TLS_CERTFILE`/`TLS_KEYFILE` on the gateway when
Caddy is sending PROXY protocol; terminate TLS in Caddy (or expose the gateway
directly without PROXY) before sending real user passwords. The worker stores exporter read-models in the
`worker_data:/data` volume (`EXPORTER_OUTPUT_DIR`, `EXPORTER_PUBLIC_DIR`); exported
legacy user rows intentionally omit password hashes and miner PINs.

Pool secrets and settlement changes:

- Existing pools keep working with identifier authentication. Rotate a pool to a
  per-pool secret with `python -m duco_server.workers.admin pool-secret <identifier>`
  (the secret is printed once; only a salted hash is stored; generate secrets with
  this command rather than choosing one by hand). Migrated pools send `secret` and a
  payload `signature` in `PoolLogin` and `PoolSync`; `/pool_sync/` requests send
  `X-Pool-Secret`. New pools registered with `PoolLoginAdd` must include `secret`
  (32-256 characters).
- Migrated `POST /pool_sync/` uploads must also send `batch_id` plus `X-Pool-Nonce`
  and `X-Pool-Signature` = HMAC-SHA256(pool secret, `POST\nidentifier\nbatch_id\nnonce\n`
  + newline-separated query values `name\nport\nblockIncrease\ncpu\nram\nconnections\n`
  + rewards bytes + `\n` + workers bytes); each nonce is accepted once and released if
  settlement fails. Migrated `GET /pool_sync/` requires the same nonce/signature with
  `GET`, empty `batch_id`, rewards and workers.
- TUI `pool-add` creates the pool with a generated secret and prints it once; new pools
  never use legacy identifier authentication.
- Migrated pools use HTTPS for server-initiated settlement (a host without scheme
  defaults to `https://`; explicit `http://` is rejected).
- Legacy `{"username": amount}` reward uploads require an explicit `batch_id`
  (multipart field or query parameter); use the batch schema for automatic IDs.
- Malformed reward entries are skipped and reported instead of rejecting the batch.
- Reward amounts are capped per entry, per batch and per pool per UTC day; disabled
  pools stop accepting login, sync and settlement.
- `PoolLogin` no longer changes a pool's registered host/port; `PoolLogout` only works
  on the connection that logged in as that pool.
- `SEND`, pool login/sync/logout/management, `/pool_sync/`, `UEXI`, `GTXL`, `/healthz`
  and `/readyz` are rate-limited; IPv6 addresses share per-/64 buckets; new/changed
  passwords require at least 8 bytes.
- `/metrics` is disabled unless `METRICS_TOKEN` is set; send
  `Authorization: Bearer <token>` to read it.

Backups: `BACKUP_TOOL=pg_dump` runs `pg_dump --format=custom` into `BACKUP_DIR`
with the database password passed via `PGPASSWORD` (never in argv or job results);
old dumps are pruned after `BACKUP_RETENTION_DAYS` (default 14). Compose mounts
`backup_data:/backups` and installs `postgresql-client`; the image prepares `/backups`
owned by the worker user, and the restore-check task raises on failure. Restore
verification runs `pg_restore --list` on the newest dump. `pgbackrest` and `wal-g`
remain supported when configured with their normal repository settings.

Legacy ETL refuses to import into a non-empty `users` table unless `--overwrite` is
passed; use `--overwrite` only for an intentional re-import, then compare the reported
balance total; overwrite preserves an existing email if another target user already
uses it. ETL also rewrites legacy `pool reward <identifier> batch ...` memos to pool
names before insertion. Exported SQLite read-models redact password hashes
(unmatchable `!locked!` placeholder), miner PINs, gift-card keys, transaction IPs and
alt-account IPs using the keyed pseudonym derived from the database password, and write
sensitive files with mode 0600 while public feeds/charts remain world-readable. Existing
old `transactions.db` files without the `redacted_v2` schema marker are rebuilt once;
the public `transactions.json` watermark is only advanced after both the SQLite and JSON
writes succeed. Set `EXPORTER_LEGACY_COMPAT=true` only if the legacy app still needs raw
gift-card keys or alt-account IPs. `admin pools` masks identifiers of legacy-auth pools
unless `--show-legacy-identifiers` is passed. Miner session upserts are scoped by
reporting pool (`miner_sessions.pool_id`) with a per-pool active quota, and the reward
daily total uses an indexed `transactions.pool_id` column (migration `0007`).

## REST API contract test

`tests/contract/test_app_compat.py` checks `compat/Server.py` against the production
`app.py`/`Server.py` checkout (default sibling `../duino-coin-master-server`, override with
`DUCO_PROD_APP`): every imported symbol must exist and path/version constants must match.
`api.json` now reports real CPU/RAM via `psutil` and difficulty from
`POOL_REWARDS_FILE` (`poolrewards.json` `NET.difficulty`, `0` when absent).

## Contributing
Contributions are welcome! If you'd like to help improve Duino-Coin, please check out our [Contribution Guide](CONTRIBUTING.md).

## License
This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## Branding

We suggest using these colors in creating DUCO-Related apps:

### Branding colors

* White accent: `#fafafa` ![#fafafa](https://dummyimage.com/16x16/fafafa/000&text=+)
* Orange accent: `#ff4112` ![#ff4112](https://dummyimage.com/16x16/ff4112/fff&text=+)
* Sun yellow accent: `#ffb412` ![#ffb412](https://dummyimage.com/16x16/ffb412/000&text=+)
* Magenta accent: `#f31291` ![#f31291](https://dummyimage.com/16x16/f31291/fff&text=+)
* Dark accent: `#121212` ![#121212](https://dummyimage.com/16x16/121212/fff&text=+)

Gradient variations of the colors above are a welcome touch.

#### GUI colors
* Background: `#121212` (Dark) ![#121212](https://dummyimage.com/16x16/121212/fff&text=+) or `#fffdee` (Light) ![#fffdee](https://dummyimage.com/16x16/fffdee/000&text=+)
* Font color: `#fffdee` (Dark) ![#fffdee](https://dummyimage.com/16x16/fffdee/000&text=+) or `#0f0f0f` (Light) ![#0f0f0f](https://dummyimage.com/16x16/0f0f0f/fff&text=+)

### Icons

| | | |
|:---:|:---:|:---:|
| <img src="https://github.com/revoxhere/duino-coin/blob/master/Resources/duco.png?raw=true" width="128px"> | <img src="https://github.com/revoxhere/duino-coin/blob/master/Resources/duco-alt.png?raw=true" width="128px"> | <img src="https://github.com/revoxhere/duino-coin/blob/master/Resources/duco_square.png?raw=true" width="128px"> |
| <img src="https://github.com/revoxhere/duino-coin/blob/master/Resources/WebMiner.png?raw=true" width="128px"> | <img src="https://github.com/revoxhere/duino-coin/blob/master/Resources/PCMiner.png?raw=true" width="128px"> | <img src="https://github.com/revoxhere/duino-coin/blob/master/Resources/AVRMiner.png?raw=true" width="128px"> |

<p align="center">
  <img src="https://github.com/revoxhere/duino-coin/blob/master/Resources/ducobanner.png?raw=true" width="512px">
</p>

More resources available in the [Resources folder](https://github.com/revoxhere/duino-coin/tree/master/Resources)