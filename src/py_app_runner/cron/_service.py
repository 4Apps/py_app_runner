import asyncio
import contextlib
import datetime
import hashlib
import logging
import os
import signal
import stat
import sys
import tempfile
import time
from argparse import Namespace
from collections.abc import AsyncIterator
from typing import Any

import psycopg

from py_app_runner.cron.alert import webhook_alert
from py_app_runner.cron.commands import Out, cmd_list, cmd_run, cmd_work, select_due
from py_app_runner.cron.execute import (
    Alert,
    Executor,
    FileLock,
    HostAndPgLock,
    LocalLock,
    Lock,
    PgLock,
    install_shutdown_handlers,
)
from py_app_runner.cron.schedule import CronError, Job, current_minute, load_jobs, settings
from py_app_runner.db_pools import SQLITE, db_driver
from py_app_runner.migrations._service import connect_kwargs
from py_app_runner.pybridge import PyBridge
from py_app_runner.registry import AppRegistry

# Under a minute, so a tick waiting for Postgres gives up before the next one starts.
CONNECT_PATIENCE = 45.0
CONNECT_RETRY_DELAY = 2.0


def app_argv(args: Namespace) -> list[str]:
    """The interpreter and script this scheduler itself was started with, so a child is the
    same app.py from the same cwd with the same .env, at the scheduler's log level."""

    return [sys.executable, os.path.abspath(sys.argv[0]), "-v", getattr(args, "v", None) or "info"]


async def init_service(args: Namespace, _pybridge: PyBridge, logger: logging.Logger) -> None:
    out: Out = print

    # runner.py catches Exception around init_service and returns normally, which exits 0.
    # A tick that could not even read its config must not look like a quiet minute.
    code = 1
    try:
        config = AppRegistry.config()
        conf = settings(config)
        jobs = load_jobs(config)

        if args.step == "list":
            raise SystemExit(cmd_list(jobs, datetime.datetime.now(datetime.UTC), out))

        if args.step == "work":
            raise SystemExit(await _work(args, logger))

        if args.step != "run":
            out(f"error: unknown cron command {args.step!r}")
            raise SystemExit(1)

        due = select_due(jobs, current_minute(), args.job)
        if args.job is not None and not due:
            out(f"error: no job {args.job!r}; configured are: {', '.join(job.name for job in jobs) or 'none'}.")
            raise SystemExit(2)

        if getattr(args, "dry_run", False) or not due:
            # Neither path starts a process, so no lock and no database connection.
            raise SystemExit(await cmd_run(due, _executor(args, LocalLock(), logger), True, logger, out))

        async with _job_lock(_db_config(conf, config, out), logger) as lock:
            executor = _executor(args, lock, logger, webhook_alert(conf, logger))
            install_shutdown_handlers(executor, logger)
            code = await cmd_run(due, executor, False, logger, out)

    except CronError as e:
        out(f"error: {e}")
        raise SystemExit(2) from None
    except (KeyboardInterrupt, asyncio.CancelledError):
        # Above `except Exception` because both derive from BaseException.
        logger.error("cron: interrupted")
        raise SystemExit(1) from None
    except Exception:
        logger.exception("cron: unhandled failure")
        raise SystemExit(1) from None

    raise SystemExit(code)


def _db_config(conf: dict[str, Any], config: dict[str, Any], out: Out) -> dict[str, Any]:
    db_name = conf["db"]
    db_config = config.get("db") or {}
    if db_name not in db_config:
        out(
            f'error: no database {db_name!r} in config["db"]; configured are: {", ".join(sorted(db_config)) or "none"}.'
        )
        raise SystemExit(2)

    try:
        db_driver(db_config[db_name])
    except ValueError as e:
        out(f"error: {e}")
        raise SystemExit(2) from None

    return db_config[db_name]


@contextlib.asynccontextmanager
async def _job_lock(db_config: dict[str, Any], logger: logging.Logger) -> AsyncIterator[Lock]:
    if db_driver(db_config) == SQLITE:
        yield FileLock(str(db_config["database"]))
        return

    async with await _connect(db_config, logger) as conn:
        pg_lock = PgLock(conn)
        try:
            host_lock = FileLock(_host_lock_base(db_config))
        except OSError as e:
            logger.warning(f"cron: no host lock, a Postgres restart can let a running job start twice: {e}")
            yield pg_lock
            return

        yield HostAndPgLock(host_lock, pg_lock)


async def _connect(db_config: dict[str, Any], logger: logging.Logger) -> psycopg.AsyncConnection:
    """A missed minute is never caught up, so a restarting Postgres is waited for."""

    deadline = time.monotonic() + CONNECT_PATIENCE
    warned = False
    while True:
        try:
            return await psycopg.AsyncConnection.connect(**await connect_kwargs(db_config))
        except psycopg.OperationalError as e:
            if time.monotonic() + CONNECT_RETRY_DELAY > deadline:
                raise

            if not warned:
                logger.warning(f"cron: database unreachable, retrying for up to {CONNECT_PATIENCE:.0f}s: {e}")
                warned = True

        await asyncio.sleep(CONNECT_RETRY_DELAY)


def _host_lock_base(db_config: dict[str, Any]) -> str:
    """One directory per user, because lock files are private to their owner: a root
    `cron run` would otherwise leave files the app's own user cannot open."""

    uid = os.getuid()
    directory = os.path.join(tempfile.gettempdir(), f"py_app_runner-{uid}")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid:
        raise PermissionError(f"{directory} is not a directory owned by uid {uid}")

    database = f"{db_config['hostname']}:{db_config.get('port') or 5432}/{db_config['database']}"
    return os.path.join(directory, hashlib.sha256(database.encode()).hexdigest()[:16])


def _executor(args: Namespace, lock: Lock, logger: logging.Logger, alert: Alert | None = None) -> Executor:
    base = app_argv(args)

    def launch(job: Job) -> list[str]:
        return [*base, *job.command]

    return Executor(launch, lock, logger, alert)


async def _work(args: Namespace, logger: logging.Logger) -> int:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in ("SIGTERM", "SIGINT"):
        try:
            loop.add_signal_handler(getattr(signal, name), stop.set)
        except (NotImplementedError, AttributeError, RuntimeError):
            logger.debug(f"cron: could not install a {name} handler; shutdown will not be graceful")

    logger.info("cron: worker started, ticking every minute")
    return await cmd_work([*app_argv(args), "cron", "run"], stop, logger)
