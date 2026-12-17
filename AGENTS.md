# py_app_runner

Async Python service framework: Tornado HTTP/WS bridge, dynamic service loader (PyBridge),
Redis-backed WebSocket connection manager. Used as a library by 4Apps backend projects.

## Build & Run

```bash
docker compose up develop          # Postgres (main_db) + Redis (cache_db) + dev container
docker compose exec develop bash

pip install py_app_runner          # as a dependency elsewhere
pip install 'py_app_runner[crypto,cron]'  # extras: field encryption, scheduler
pip install --pre py_app_runner    # include develop-branch pre-releases

/srv/meta/scripts/code_tests.bash  # tests, inside the container
ruff check src/ && ruff format src/
pyrefly check ./src/
```

Postgres and Redis are test dependencies, not runtime ones. An unreachable server is a test
**failure**, not a skip; `ALLOW_PG_SKIP` / `ALLOW_REDIS_SKIP` opt into skipping on a bare checkout.

`pyproject.toml` holds a floor and a cap below the next major for each runtime dependency, and
minor pins for dev tools. A published release keeps its requirements for good, so the cap is
what keeps a project pinned to an old release installable once a dependency ships a breaking
major (`sentry-sdk` 3 dropped `sentry_sdk.scrubber`; every release before 0.7.0 fails to import
on it). Raise a cap when the new major passes the suite. `cryptography` stays uncapped, and a
0.x dependency (`uvloop`, `msgspec`) can still break in a minor. Within the caps CI and a fresh
image test the newest releases; rebuild the image to match CI.

## Changelog

Every user-visible change adds one line under `## Unreleased` in `CHANGELOG.md`, in the same
change. One line each - no paragraphs, no file lists, no rationale; that belongs in the commit
message. Prefix `**Breaking:**` when a downstream project must act. Refactors and tests get none.

## Versioning & Release

`major.minor` is manual in `.version` (read by `pyproject.toml` via
`[tool.setuptools.dynamic]`). The patch counts releases within that minor (`0.7.0`, `0.7.1`, ...)
and is read off the `v<major.minor>.<patch>` tags - never stored, never bumped by hand.

- `scripts/version.bash` — a commit carrying a release tag of the current minor prints that
  version, any other commit the next patch. `--dev` prints `<next patch>.dev<N>`, N = commits
  since the newest release tag. Publish workflows write it into `.version` before building,
  workspace-only. Needs tags and full history (`fetch-depth: 0`); refuses a shallow clone.
- `scripts/bump_version.bash [major|minor]` — bumps and stages `.version`; the new minor's first
  release is `.0`.
- `scripts/changelog.bash prepare` — renames `## Unreleased` to the next version, dated; commit
  it before tagging. `notes TAG` prints that section, which becomes the GitHub release body.
- `scripts/release_tag.bash` — creates `v<version>`, publishes nothing; refuses a commit already
  released, a version without a changelog section, and a tag sorting below the newest existing
  one (remedy: bump the minor).
- `py_app_runner.__version__` comes from installed package metadata.

**A PyPI version can never be replaced or re-uploaded.** Release numbers come from tags, so a
rebase, squash or merge commit cannot shift them. A dev number can repeat after develop is reset;
`skip-existing` then skips that upload.

| Trigger | Version | pip resolves it |
| --- | --- | --- |
| push to `develop` | `0.7.1.dev4` | only with `--pre`, or an exact pin |
| GitHub release on `v0.7.1` | `0.7.1` | as "latest" |

The old `4apps.lv` wheel server is retired - move pins to `py_app_runner==<version>`.

### CI

- `test.yml` — pushes to `master`, all PRs, `workflow_call`. Both publish workflows call it;
  `workflow_call` reuses the definition, not the result, so a release re-runs the suite
  against the tagged tree. Not `develop` - `publish-dev.yml` already calls it there.
- `publish-dev.yml` — every push to `develop` except markdown and `specs/`. `skip-existing` on,
  concurrency queues rather than cancels.
- `publish.yml` — **`release: published` only**, no `skip-existing`. Refuses a tag that
  disagrees with the derived version, and refuses a GitHub pre-release.

```bash
scripts/changelog.bash prepare    # Unreleased -> v0.7.1; commit CHANGELOG.md
scripts/release_tag.bash          # creates v0.7.1 locally
git push origin v0.7.1            # publishes nothing
scripts/changelog.bash notes v0.7.1 | gh release create v0.7.1 --title v0.7.1 --notes-file -   # point of no return
```

All three run on `ubuntu-latest`. The repository is public, and GitHub's org runner groups
refuse public repositories by default - a bare `pull_request` trigger on a self-hosted
runner lets a fork's PR execute code on an internal machine. Hosted runners are free for
public repositories and each job gets a disposable VM, at the cost of no layer cache.
`test.yml` derives `LOCAL_USER_ID`/`LOCAL_GROUP_ID` from the runner user. `.env` supplies
them locally and is gitignored, so CI would otherwise fall back to the Dockerfile's default
of 1000 while the runner user is 1001, leaving `appuser` unable to write into the
bind-mounted workspace.

Both publish jobs use trusted publishing (OIDC, `id-token: write`); no PyPI token is stored.
Publisher identity is owner + repo + workflow *filename* + environment - `publish.yml` in
`release`, `publish-dev.yml` in `release-dev`. **Renaming either file breaks publishing.**

## Architecture

```
Client (HTTP or WS)
  → bridge (api.py or websocket.py)
  → find_service(service_name) via PyBridge cache
  → service._service_pybridge.bridge_request(action, request_data, bridge_handler)
  → RequestHandlerHelper.handle_request() dispatches to @action method
  → response dict → write_custom_message() wraps in {"data": ...} → encoded → sent
```

- **`runner.py`** — CLI entrypoint (`main()`): args, logging/Sentry, service loading, event loop (uvloop in prod).
- **`pybridge.py`** — Dynamic loader. `services.<name>._service` / `_service_args` /
  `_service_pybridge`, falling back to `py_app_runner.<name>.<module>` for built-ins (`bridge`,
  `migrations`). A project package with any of
  `_service`/`_service_args`/`_service_pybridge` owns the name and the built-in is never imported;
  one without (`services/bridge` holding only routes) extends the built-in.
- **`registry.py`** — `AppRegistry` singleton (config, models, Redis channel, web app class). Configure before start.
- **`config.py`** — `load_config()` maps `ENV_VAR` names into nested dict keys by splitting on
  `_`; only vars whose first key exists in defaults are processed. `is_env_dev/test/prod`.
- **`db_pools.py`** — main pool (Postgres or SQLite, by `driver`) + optional Redis pool;
  `db_driver()`, `redis_configured()`, `make_db_wrapper()`.
- **`file_lock.py`** — `flock` helpers for migrations and cron on SQLite.
- **`bridge/`** — `web_app.py` (Tornado app), `api.py` (`ApiHandler`), `websocket.py`
  (`BaseWebSocketHandler`: lifecycle, token cache, heartbeat), `encoders/` (msgspec JSON /
  MessagePack, chosen by a class attribute), `_service.py` (startup; forks workers in prod,
  single-process autoreload in dev).
- **`request_handler/`** — `handlers.py` has two distinct bases: `RequestHandlerBase` /
  `WebHandlerBase` are the real Tornado handlers carrying request context (the `bridge_handler`);
  `RequestHandlerHelper` is a plain class for action dispatch and is what services extend. Also
  `decorators.py`, `auth_service.py` (JWT: user, device, impersonation), `pagination.py`
  (`parse_pagination()`).
- **`wbcm/`** — Redis pub/sub relay across instances. `wb_connection_manager.py` (background
  thread, routes via `call_soon_threadsafe`), `factory.py` (`UserConnections`),
  `device_connections.py` (`DeviceConnections`), `ws_interface.py` (`WebSocketHandlerInterface` ABC).
- **`http_exception.py`** (`HTTPException.to_dict()`), **`return_model.py`**
  (`StatusModel`/`MessageModel`/`ReturnModel`),
  **`tick_service.py`** (periodic base with graceful shutdown), **`timer.py`**, **`utils.py`**
  (`json_encode/decode`, `sha256_hash`, `generate_random_string`).

## Main Database & Redis

`config["db"]["main"]["driver"]` is `pgsql` (default, absent key) or `sqlite`
(`{"driver": "sqlite", "database": path, "timeout": 5}`; a relative path resolves against the
cwd, which is usually `src/`, so use an absolute one). Unknown driver: the bridge refuses to start.

- The SQLite classes are `database_wrapper_sqlite`'s (`SqliteWithPoolingAsync`, `SqliteAsync`,
  `SqliteConnectionAsync`, `DBWrapperSqliteAsync`; repo `py_database_wrapper`), so a change there
  needs a database_wrapper release before py_app_runner can pin it.
- SQLite connections are aiosqlite, opened per `async with pool` (nothing pooled), in autocommit
  like the Postgres pool's, with `PRAGMA foreign_keys = ON` and WAL. `transaction()` is
  `BEGIN IMMEDIATE`, nested calls savepoints - a deferred transaction that reads first gets
  SQLITE_BUSY at its first write without waiting out `busy_timeout`.
- `@with_db` sets `db_conn`/`db_cur` on either driver, `pg_conn`/`pg_cur` **only on Postgres**,
  and `db_wrapper` (`DBWrapperSqliteAsync`: `?` placeholders, id from `lastrowid`).
- `DbPools.main_db_pool` stays annotated as `PgsqlWithPoolingAsync` so existing consumers keep
  their types; on SQLite it holds a `SqliteWithPoolingAsync`. `cache_db_pool` is `None` without Redis.
- The JWT user lookup passes the cursor to the project's `UsersModel.get_by_public_id()`, so it
  works on either driver as long as the model's SQL does.
- **Postgres-only**, refused on SQLite: `api_key_use_db` (bridge refuses to start), the queue's
  database driver, audit, and the `api_keys`/`crypto` CLIs - all connect through
  `migrations._service.connect_kwargs()`, which raises for a non-Postgres config.
- A table rebuild on SQLite: `-- migrations:foreign-keys-off` on line 1. `defer_foreign_keys`
  is not enough - `DROP TABLE` still fires `ON DELETE CASCADE`/`SET NULL` on the children.

Redis is needed only by WebSocket routes, `@with_cache`/`@with_cache_and_db` and `@rate_limit`.
"Configured" means `config["db"]["redis"]["hostname"]` is set. Without it there is no cache pool,
and the cache decorators raise `5000 Cache is not configured`. `WbConnectionManager` (and its
thread) starts only when a route handler subclasses tornado's `WebSocketHandler`; WebSocket routes
without Redis refuse startup. `bridge_handler.wb_connection_manager` raises when none was started.

## Migrations (`migrations/`)

Applies tracked SQL files to one or more databases. Add `migrations` to `SERVICES` to enable.

```
python3 src/app.py migrations status   [--check] [--target NAME]
python3 src/app.py migrations apply    [--dry-run] [--to PREFIX] [--target NAME]
python3 src/app.py migrations baseline [--to PREFIX] [--yes] [--target NAME]
python3 src/app.py migrations new      <name> [--target NAME]
python3 src/app.py migrations repair   <filename> [--target NAME]
```

Default is one target `main` on `config["db"]["main"]`, files `YYYY-MM-DD-HHMMSS-kebab-name.sql`
in `config["migrations"]["dir"]` (`data/migrations`, relative to `current_path`), tracked in
`config["migrations"]["table"]` (`migrations`). An absent key, an empty one, and the flat
`{"dir", "table"}` shape all mean that single target - **no project needs a config change.**

A second database opts in with `targets`; `db` defaults to the target name, `dir`/`table` as above.
Mixing `targets` with a top-level `dir`/`table` is rejected.

```python
"migrations": {"targets": {
    "main": {"db": "main", "dir": "data/migrations", "table": "migrations"},
    "gis":  {"db": "gis", "dir": "data/migrations_gis", "table": "gis_migrations"},
}}
```

- No `--target`: `status`/`apply` run every target in order; `apply` stops at the first failure,
  `status --check` reports all and exits 1 if any is pending/blocked. Output is `[name] `-prefixed
  only when processing more than one.
- `new`/`repair`/`baseline` require `--target` once more than one exists. Unknown target exits 1.
- Targets run strictly in sequence, each taking the same advisory lock on its own connection.
  On SQLite the lock is a `flock` on `<database>.migrations.lock`.
- SQLite: `config["db"][target.db]["driver"] = "sqlite"`, same commands, same per-file transaction.
  Files are split with `discovery.split_statements()` (`sqlite3.complete_statement`, so `;` in strings and
  trigger bodies survive) and run one statement at a time - `executescript()` would COMMIT first.
- Two targets on one physical database **must not share a tracking table** - refused by
  `resolve_targets`, since each would see the other's rows as `MISSING`.
- Each file runs in its own transaction, tracking row written inside it. Migrations need not be idempotent.
- `-- migrations:no-transaction` on line 1 (for `CREATE INDEX CONCURRENTLY`) requires **exactly
  one statement** - Postgres wraps multi-statement sends in an implicit transaction. `apply`
  refuses at pre-flight (crude count: strip `--`, split on `;`). A failed one is not recorded and
  may have partially applied.
- `-- migrations:foreign-keys-off` on line 1 (SQLite only, refused on Postgres at pre-flight):
  `PRAGMA foreign_keys = OFF` before BEGIN, `PRAGMA foreign_key_check` before COMMIT - any
  violation rolls the file back unrecorded - and back ON in every case. Cannot be combined
  with `no-transaction`.
- `DRIFT` (sha256 mismatch) and `MISSING` (tracked file deleted) block `apply`. `repair` fixes
  DRIFT only; MISSING needs the file restored, or `DELETE FROM migrations WHERE name = '<name>';`
  which `apply` prints.
- Refused up front: psql meta-commands (`pg_dump`'s `\restrict`), and an unrelated pre-existing
  `migrations` table (created `IF NOT EXISTS`, then column-checked).
- `baseline` writes tracking rows without executing anything.
- Every subcommand exits non-zero on failure. `runner.py` would exit 0, so `_service.py` converts
  non-`SystemExit` failures to `SystemExit(1)` and catches `KeyboardInterrupt` /
  `CancelledError` separately ahead of it. **Do not simplify either clause away.**
- `commands.py` is importable; `cmd_apply`/`cmd_baseline`/`cmd_repair` require autocommit.

## Field Encryption (`crypto/`)

Explicit encryption of columns the app reads back, plus the E2EE binary envelope. Needs the
`crypto` extra (`cryptography`, `bcrypt`); the import raises naming it otherwise. Add `crypto`
to `SERVICES` for the CLI; the library imports without it.

```bash
python3 src/app.py crypto key
python3 src/app.py crypto rotate --table T --column C [--id id] [--batch N] [--dry-run]
```

`config["crypto"]` = `{"key": "k1", "keys": {"k1": "APP_CRYPTO_K1"}, "index_key": "APP_CRYPTO_INDEX"}`

- `FieldCrypto.encrypt()` / `decrypt()` / `blind_index()`. Nothing is hooked into the database layer.
- Format `pa1:<key_id>:<base64 of nonce(12) || ct || tag(16)>`, AES-256-GCM. **Version and key id
  are bound as AAD.** The estate's other format, `sp1:`, is a different cipher and is refused, never misparsed.
- Config holds only env var *names*. `decrypt` reads the key id off the value, so a retired key
  keeps working while listed in `keys` - that is the rotation mechanism, and removing an id is permanent.
- `decrypt(None)`→`None`, `decrypt("")`→`""`, non-`pa1:` returned verbatim (so a column can hold
  both mid-backfill). A `pa1:` value that will not parse or open always raises; `is_encrypted()`
  means "carries the `pa1:` prefix".
- `rotate` writes a row only while it still holds the value read (`AND col = old`); rows changed
  meanwhile are left alone and counted. A malformed value aborts the run with exit 1.
- `blind_index()` gives back equality lookups via a second, separately keyed column - not ranges
  or `LIKE`, and it deliberately does not normalise case or whitespace.
- `envelope.py` — Python side of `magic(3) | version(1) | nonce(12) | ct | tag(16)`, the format
  `copasty-server` clients write. `validate()` is the check a keyless server can still make.
- `PasswordHasher` wraps bcrypt with `needs_rehash()`. No salt column - bcrypt embeds it.
  `hash()` refuses passwords over 72 bytes; `verify()` answers False for them, never raises.

## Audit Trail (`audit/`)

One row per recorded change, written explicitly. No ORM hook, no middleware, no trigger.

```bash
python3 src/app.py audit install [--dir PATH] [--table NAME]
python3 src/app.py audit prune --before YYYY-MM-DD [--batch N] [--dry-run]
```

`config["audit"]` = `{"db": "main", "table": "audit_log", "strict": True, "max_rows": 1000,
"id_key": "id", "exclude": {"users": ["password"]}}`

- **The audit row is written on the caller's cursor, inside the caller's transaction** - a
  rolled-back change takes its row with it. No buffering, no batching, no shutdown flush.
  **A refactor must not defer the write.**
- `update()`/`delete()` read affected rows (`SELECT ... FOR UPDATE`, so UPDATE privilege is
  needed even for `delete()`) before writing, so old values need no hand-written before-fetch.
  `max_rows` is checked on that read, before anything is written.
- `insert()` always uses `RETURNING`; any other way of getting the id means guessing at a sequence,
  and the failure mode is an empty `entity_id`.
- Comparison is neither `==` nor `str()` - `diff.same()` normalises per type, since psycopg
  returns real types. The boolean truthy table applies **only when one side is a real bool**,
  which stops a text `"true"` equalling `"1"`.
- Request context is a per-request `ContextVar` (`request_context(...)`), never process-wide.
- `strict` (default on) raises on a failed write. With it off, note a failed INSERT still aborts
  the surrounding Postgres transaction - use a savepoint.
- A malformed `exclude` block is refused at construction; redaction fails open by nature, so
  matching is forgiving: case-insensitive, a bare `users` key matches the table in any schema,
  `schema.table` only that schema. `record()` is the one place redaction happens, so a
  hand-built event is covered too.
- Columns are cut to fit rather than rejected.
- `audit install` writes the schema into the *project's* migrations directory - the framework
  ships no migration of its own.

## Job Queue (`queue/`)

```bash
python3 src/app.py queue install [--dir PATH]
python3 src/app.py queue work [--queue a,b] [--once] [--stop-when-empty]
                              [--max-jobs N] [--max-time N] [--timeout N] [--sleep N]
python3 src/app.py queue status | failed [--limit N] | retry (--id N|--all) | forget (...)
```

`config["queue"]` = `{"driver": "database", "db": "main", "table": "queue_jobs",
"failed_table": "queue_failed_jobs", "queue": "default", "tries": 3, "backoff": [10, 60, 300],
"timeout": 300, "sleep": 1.0, "handlers": {}}`

- **A push is an `INSERT`, so it joins the transaction that caused it** - the whole argument for
  keeping jobs in the application's own database.
- Reserving is a candidate `SELECT ... FOR UPDATE SKIP LOCKED` then a guarded `UPDATE` in one
  transaction, retried five times. **The guard in the `WHERE` - not `SKIP LOCKED` - is what makes
  the claim safe.** Do not simplify it away.
- A claim is a **deadline, not a flag**: `reserved_until` in the past means the worker died, so
  the job is claimable with its attempt already spent. No heartbeat, no lease renewal.
- The handler runs with **no queue transaction open**.
- **Reserving is the attempt** - `attempts` increments on claim, first `handle()` sees 1, and
  `release()` never touches it.
- Queue precedence is sequential, not a merged sort: `["high", "default"]` drains `high` first.
- Every time comparison binds an application-computed UTC value, never `now()`.
- Uniqueness is scoped to pending, released on completion and failure - finished jobs are
  deleted and failed ones move tables, so one plain unique index covers it.
- Payloads are JSON, never pickle - an unpickle here would be RCE in a table. An undecodable
  payload goes straight to failed.
- Per-job timeout is `asyncio.timeout()`, which cancels a task blocked in a query; the visibility
  timeout backstops a worker that dies outright.
- Handler names resolve as a configured alias, alias first - a renamed class keeps working
  without touching the rows naming it. **A non-empty `handlers` map is an allow-list**: only its
  aliases and the import paths it names resolve. With no map any `module:attr` is imported, so
  whoever can write a row picks the callable - configure `handlers` in every project.
- A job claimed with `attempts >= max_attempts` (its worker died, or it released itself on the
  last attempt) goes to failed at claim, never to a handler. Both drivers.
- `delete`/`release`/`fail` act only for the claim the worker holds (`reserved_by` + `attempts`);
  a worker whose expired claim was taken over is a no-op with a warning.
- Exit contract: `0` for every ordinary end, `1` only for repeated reserve failures. A failed
  *job* never changes the exit code.

### The Redis driver

`config["queue"]["driver"] = "redis"` and nothing else moves. Both drivers satisfy `QueueDriver`
in `interface.py`; `tests/test_queue_contract.py` runs one suite against both. Add
`{"hostname":..., "port": 6379, "database": 0, "password":..., "prefix": "queue:", "group":
"workers"}` - deliberately **not** the cache connection, which is one `FLUSHDB` from an empty backlog.

- **Streams, not lists**: a consumer group keeps every delivered entry until acknowledged, and
  `XAUTOCLAIM` returns one after the visibility timeout.
- One stream per priority (`q:{queue}:s:{n}`), a sorted set for scheduled, a hash per job. Stream
  entries are immutable, so the stream indexes what is *ready* and carries only the id; the hash is the job.
- `XAUTOCLAIM` runs **before** `XREADGROUP` per level, so a dead worker's job beats new work.
  Each level is tried up to `CLAIM_ROUNDS` entries, so failing an exhausted job or parking one
  does not drop the search to a lower priority.
- The group is created at `0`, not `$` - jobs are pushed before any worker starts.
- `XAUTOCLAIM` knows idle time, not liveness. `reserved_until` is authoritative, so an entry
  reclaimed while its claim is valid is **parked** back into the delayed set, costing no attempt.
- Min-idle-time comes from the reclaiming worker, so `timeout` must be one value fleet-wide.
- One shared consumer name for the whole fleet; who holds a job is in `reserved_by`.
- A failed job **keeps its id** (unlike the database driver), so `queue retry` restores the job
  that failed. `retry --id` on a job that is not failed does nothing.
- `queue install` prints "nothing to install" and exits 0, so a playbook can run it either way.
- Needs Redis 6.2+ (`XAUTOCLAIM`), **not cluster aware**.
- **Cannot** join the transaction that caused the push - it is a second system. Use it when
  volume warrants it or losing a job is survivable.

## Scheduled Jobs (`cron/`)

Laravel's scheduler shape: the system crontab calls `cron run` once a minute, and it starts
whatever is due. Needs the `cron` extra (`cronsim`); add `cron` to `SERVICES` to enable.

```bash
python3 src/app.py cron list
python3 src/app.py cron run  [--job NAME] [--dry-run]
python3 src/app.py cron work
```

```python
"cron": {
    "db": "main",                # advisory-lock connection; defaults to main
    "timezone": "Europe/Riga",   # default for every job; UTC when absent
    "jobs": {
        "lad-sync": {"schedule": "0 4 * * 0", "command": "parcel lad sync"},
        "cleanup":  {"schedule": "15 4 * * *", "command": "cron cleanup", "timeout": 1800},
    },
}
```

- **A job is an `app.py` subcommand**, run as a child of the scheduler with the same
  interpreter, script, cwd, `.env` and `-v` level. No handler import, no callable form: a
  project that wants a callable writes a subcommand. `command` is split with `shlex`.
- **Due means "matches this minute"**, evaluated by `cronsim` in the job's zone. There is no
  run history and no catch-up: a minute that was missed is simply missed, exactly as with
  the crontab that calls it. `--job NAME` runs a job now regardless of its schedule.
- **Two locks per job on Postgres, taken host first:** a `flock` under
  `<tmp>/py_app_runner-<uid>/`, named after the database and job, and an advisory lock on
  `hashtextextended(name, 0x4A0B)` (64-bit, so two names cannot share one). The advisory lock
  reaches schedulers on other hosts but is dropped by a Postgres restart; the flock survives
  that but stops at the host or container. **Do not drop either as redundant.** Only schedulers
  in different containers or under different users can still overlap, after a restart.
- On a SQLite `db` there is only the `flock`, on `<database>.cron-<job>.lock`. Lock files are
  0600 and never followed through a symlink.
- The job's process inherits the flock, so a job orphaned by a dead scheduler still holds it.
- A tick that finds the lock taken logs a warning and skips, exit 0 - that is the lock
  working, not a failure. A lock lost during the run is a warning and leaves the outcome as it
  was. An unreachable Postgres is retried for 45s, then the minute is missed. `dry-run` and a
  tick with nothing due open no database connection.
- Every due job starts at once; `run` returns when the last has ended. Exit `1` if any job
  exited non-zero or was killed for its `timeout` (SIGTERM, then SIGKILL after 10s), `2`
  for a config error or an unknown `--job`. SIGTERM to the scheduler is forwarded to the
  children and reported as exit `1`.
- `work` spawns one `cron run` child per minute boundary and never waits on it, so a slow
  job cannot delay the next tick. Stopping it terminates the ticks still running.
- Every job is validated at load: unknown keys, a bad expression, an unknown zone or a
  non-positive `timeout` refuse the whole service, found by the first `cron list` rather
  than by a job that silently never fires.
- Children inherit stdout/stderr, so output goes wherever the scheduler's does (the
  crontab's `| logger -t`, or the container log under `work`).

## API Keys (`api_keys/`)

Scoped keys for `api_key_use_db=True`. Add `api_keys` to `SERVICES` for the CLI; the bridge
enforces keys without it.

```bash
python3 src/app.py api_keys install [--dir PATH]
python3 src/app.py api_keys create --name N --ability A [--ability ...] [--allowed-ip CIDR ...]
                                   [--expires DATE] [--user-id N]
python3 src/app.py api_keys list
python3 src/app.py api_keys revoke <id|prefix>
python3 src/app.py api_keys update <id|prefix> [--name N] [--ability A ...] [--add-ability A ...]
       [--remove-ability A ...] [--allowed-ip CIDR ... | --any-ip] [--expires DATE | --no-expiry]
       [--user-id N | --no-user]
```

Config: `api_key_pepper` (flat key), `trusted_proxies` (list or CSV of IPs/CIDRs, env fallback
`TRUSTED_PROXIES`). `AppRegistry.configure(api_keys_model=...)` is optional and defaults to
`ApiKeysModel`; subclass it to add columns or rename the table.

- Table `api_keys`: `name, key_prefix (unique), secret_hash, abilities text[], allowed_ips cidr[]
  (NULL = any), expires_at, user_id, last_used_at, total_uses, created_at, updated_at,
  disabled_at`. The key is `<prefix>.<secret>`, stored as `sha256(pepper || secret)`; `create`
  prints it once. The app adds the `user_id` foreign key itself.
- Abilities are `service:action`, `service:*`, `*`, matched against the normalised service name
  and the top-level action (URL/body action over HTTP, `data.action` over WS). **Deny by
  default**: an empty list allows nothing. Finer checks inside a service use
  `bridge_handler.key_can("service:thing")`.
- **Unscoped, on purpose:** a static `api.key`, a `has_valid_key_db` override returning `True`,
  and a record whose model has no `abilities` attribute. Projects on their own key model keep
  today's behaviour until they move to `ApiKeysModel`.
- `has_valid_key_db` returns the record (or the refusal string); `has_valid_api_key` still
  returns `True` and stores it as `bridge_handler.current_api_key`.
- Refusals: bad secret, disabled, expired, IP not allowed, inactive acting-as user → 401 /
  `1401` (WS handshake: close 4401). Missing ability → 403 / `1403`. The secret is checked
  before key state, so an unknown caller learns nothing about a prefix.
- `enforce_api_key(service, action)` runs in both bridges once the action is resolved, only for
  services whose `requires_api_key` is not `False`.
- **Client IP is the socket peer**, not `request.remote_ip` - the server runs `xheaders=True`,
  which believes forwarding headers from anyone. `X-Forwarded-For` (rightmost untrusted hop)
  and `X-Real-IP` count only when the peer is in `trusted_proxies`. Empty = never.
- `user_id` makes the key act as that user when **no token was presented** - an invalid or
  expired JWT does not fall back to it. Loaded through the overridable
  `load_user_by_id(user_id) -> user | None` (default: `users_model` by `id`, refusing
  `disabled_at`/`deleted_at`); None refuses the request.
- WebSocket: the key is validated once per connection; abilities and expiry per message; the
  record and the key's user are re-read every `api_key_recheck_seconds` (30), so a revoke or
  disabled user lands within that window. The re-read runs on every message, so `key_can()` stays
  current in services not requiring a key; only key-requiring services answer a refusal with 1401.
  The key's user is applied only to messages for key-requiring services, and the connection is
  assigned to that user's fan-out.
- The socket's JWT is re-verified on every message, including ones that do not resend it: `exp`
  is enforced and the user re-loaded every `api_key_recheck_seconds`. An impersonation token is
  refused when the impersonator is missing, disabled or deleted.

## Rate Limiting (`throttle/`)

Fixed-window counting on Redis. `@rate_limit` is built on it (`Throttle.from_config`, so `prefix`
and `fail_open` apply) and keeps its signature.

```python
attempt = await Throttle(redis_con).hit(f"login:{email}", 5, 900)
if not attempt.allowed:
    raise HTTPException("Too many attempts", code=4029, http_status=429)

await throttle.clear(f"login:{email}")   # the moment the protected thing succeeds
```

`config["throttle"]` = `{"prefix": "throttle:", "fail_open": True}`

- The window opens on the first hit and closes `window` seconds later; the known cost is the
  boundary - 5 per 15 min has a worst case of 10 in quick succession.
- `hit()` counts allowed or not, so hammering neither resets nor extends the window. `check()`
  peeks without counting. `clear()` on success is what stops a near-lockout after a typo.
- `Attempt` carries `allowed/limit/hits/remaining/retry_after/reset_at` and `headers()`
  (`X-RateLimit-*`, plus `Retry-After` only when denied).
- Counting is a single Lua script, so it is **exact** at the same one round trip.
- Stored state is `{hits, reset}`; the **reset timestamp is authoritative**, not the key's TTL.
- Keys are stored as `sha256(caller_key)` - it is routinely an email or IP.
- `fail_open` defaults to true; the line is always logged.

## Decorator Stack

**Order matters — outermost first, applied bottom-up:**

```python
@action("verb")           # Register as routable action (MUST be outermost)
@authenticated            # Require bridge_handler.current_user is not None
@with_db                  # Inject self.db_conn, self.db_cur, self.db_wrapper (+ pg_conn/pg_cur on Postgres)
@with_tx                  # Transaction on db_conn (MUST come after @with_db)
async def method(self, input_data: dict) -> dict:
```

- `@with_cache` — inject `self.redis_con`; `@with_cache_and_db` — both
- `@rate_limit(max_requests, window_seconds)` — MUST come after `@with_cache`; raises
  `RuntimeError` without `redis_con`. Anonymous callers are keyed on `client_ip()`, as is
  `@audited`'s IP - never `request.remote_ip`, which `xheaders=True` lets any client set
- `@require_auth_for_actions` — class decorator applying `@authenticated` to all `@action`
  methods, inherited ones included (dispatch resolves across the MRO, so guarding only the
  class's own methods would leave base-class actions open), and via `__init_subclass__` to
  actions a subclass adds or overrides

## Error Handling & Protocol

`raise HTTPException("message", code=-404, http_status=404)`

The `data` field is the sole payload container; `msg_id`, `service`, `auth_token` and
`device_session_token` are protocol envelope only. Errors are wrapped in `data` like everything else.

```json
// Client → Server
{"msg_id": 1, "service": "name", "auth_token": "jwt...",
 "data": {"action": "action_name", "data": {"...payload..."}}}

// Server → Client, success then error
{"msg_id": 1, "service": "name", "data": {"status": "ok"}}
{"msg_id": 1, "service": "name", "data": {"error": {"code": -404, "msg": "Not found"}}}
```

This holds for HTTP too - `WebHandlerBase.error()` wraps both `HTTPException` and plain string
errors in `data`. `msg_id` 0 is valid; a missing `msg_id`/`service` is `1001 Missing input data:
<names>`, never echoing the message. An unparseable or non-object WS frame is `1000`, logged at
WARNING as its length and a 64-char prefix - never the frame, never to Sentry.

Status codes from `ApiHandler`: `HTTPException` → its own `http_status`; any other exception →
`500`, never a 4xx; an action returning `None` → `204` with no body, mirroring the WebSocket path.

Over HTTP the JSON body *is* the request; the query string may only name the `action` (the URL
path wins). Nothing else from the URL reaches a service - it would sit in access logs and caches
as input. The API key is read from `X-API-Key` only, never `?api_key=`; a browser WebSocket
client, which cannot set headers, sends `api_key` in its first message instead.

`log_request()` writes headers and the body at WARNING on every `HTTPException`, so both go
through key-based redaction: any header name or JSON key containing a marker from
`utils.SENSITIVE_KEY_MARKERS` (`pass`, `secret`, `token`, `dsn`, `session`, `username`, ...) is
logged as `<redacted>` (`utils.is_sensitive_key`). Substring on purpose - a project's
`X-Auth-Token` or `db_password` is covered without the framework knowing the name. Over-redaction
in a log is the cheap failure; extend the marker list rather than special-casing a call site.
Bare `auth`, `user` and `sas` stay out - they would hit `author`, `user_id` and `sass_file` -
as do bare `otp`, `pin` and `refresh` (`footprint`, `mapping`, `refresh_interval`). Form-encoded
bodies are redacted by key like JSON; the body is parsed once, `json_args` reused for logging.

Sentry uses the same list. `InitSentry` turns off frame locals (the resolved config is a local in
`runner.main`, so every stack trace would ship it) and installs `SensitiveKeyScrubber`, which masks
matching keys at any depth in extras, breadcrumbs and request data (a top-level JSON array body
included) - copying nested containers, never mutating the application's own objects. Keys only: a password inside a URL value still passes.

## Downstream Integration

1. **`app.py`** — configure `AppRegistry` (config, models, Redis channel), call `main()`.
2. **`config.py`** — `load_config(defaults=..., split_value_keys=[...])`.
3. **`src/services/<name>/_service_pybridge.py`** — export `bridge_request(action, request_data, bridge_handler)`.
4. **Handlers** — extend `RequestHandlerHelper`, use `@action` + the decorator stack.
5. Optional: custom `WebSocketHandler` (extends `BaseWebSocketHandler`), custom `WebApplication`.

**`RequestHandlerHelper` instances are per-request.** `handle_request()` stores `bridge_handler`
on `self`, and `@with_db`/`@with_cache` attach then delete `pg_conn`/`pg_cur`/`db_wrapper`/
`redis_con` on `self`. Construct a fresh handler inside `bridge_request()` - a module-level
singleton would let concurrent requests overwrite each other's connections and `current_user`.

Config keys the framework reads:

- `api.key` (str or list) — static API key(s) when `api_key_use_db=False`
- `api_key_pepper` — pepper for hashed API keys when `api_key_use_db=True`
- `trusted_proxies` (str or list) — proxies whose `X-Forwarded-For`/`X-Real-IP` the key IP check
  believes; falls back to the `TRUSTED_PROXIES` env var. Empty believes none.
- `jwt.secret` — HS256 signing secret
- `ws_allowed_origins` (str or list) — accepted WebSocket `Origin`s; falls back to the
  `WS_ALLOWED_ORIGINS` env var. Empty accepts any origin and logs a warning in prod.
- `sentry.dsn`, `sentry.rate.performance`, `sentry.rate.profiles`
- `max_body_size` (tornado app setting) — 10 MiB unless the project sets it; tornado's own
  default is 100 MB, parsed before any auth check

The env-var mapping splits on `_`, so a nested path must not run through a key already holding a
scalar (`API_KEY_PEPPER` cannot coexist with `api.key`). Such a variable is logged and skipped.

## Key Paths & Style

```
src/py_app_runner/          # Package source
docker/app/Dockerfile       # Multi-stage (base -> builder -> development)
scripts/                    # version, release_tag, bump_version, pre-commit
docker-compose.yml          # Development service
pyproject.toml              # Metadata, dependencies, ruff config
.version                    # Manual major.minor; the patch comes from release tags
CHANGELOG.md                # One line per change under "## Unreleased"
LICENSE                     # MIT, shipped in the distributions
```

- Python 3.11+, async/await with Tornado and uvloop
- Ruff: line-length 120, rules E/F/I/B/UP. Double quotes, space indentation
- Type hints on all function signatures
- Always use braces/blocks for conditionals (no single-line ifs)
- File-scoped imports only — never inside functions
