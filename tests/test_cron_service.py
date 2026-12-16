import argparse
import asyncio
import datetime
import logging
import os
import sys
from argparse import Namespace

import psycopg
import pytest

from py_app_runner import file_lock
from py_app_runner.cron import _service
from py_app_runner.cron._service import app_argv, init_service
from py_app_runner.cron._service_args import reg_subparsers
from py_app_runner.cron.execute import Executor, FileLock, HostAndPgLock, PgLock
from py_app_runner.cron.schedule import Job
from py_app_runner.registry import AppRegistry
from tests.migrations_pg import PG_HOST, PG_PASSWORD, PG_PORT, PG_USER, pg_dsn_for


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    subparsers = parser.add_subparsers(dest="service")
    reg_subparsers(subparsers, _pybridge=None, _base_logger=logging.getLogger("test"))
    return parser


class TestRegSubparsers:
    def test_subcommands_and_flags(self):
        parser = build_parser()

        assert parser.parse_args(["cron", "list"]).step == "list"
        assert parser.parse_args(["cron", "work"]).step == "work"

        args = parser.parse_args(["cron", "run", "--job", "sync"])
        assert args.step == "run"
        assert args.job == "sync"
        assert args.dry_run is False

    def test_dry_run_survives_either_position(self):
        parser = build_parser()

        assert parser.parse_args(["--dry-run", "cron", "run"]).dry_run is True
        assert parser.parse_args(["cron", "run", "--dry-run"]).dry_run is True


class TestAppArgv:
    def test_child_gets_the_scheduler_log_level(self):
        assert app_argv(Namespace(v="debug"))[2:] == ["-v", "debug"]
        assert app_argv(Namespace())[2:] == ["-v", "info"]


@pytest.fixture
def saved_registry():
    original = AppRegistry.config()
    yield
    AppRegistry.configure(config=original, users_model=object, api_keys_model=object)


class TestPgLock:
    async def test_second_session_cannot_take_a_held_lock(self):
        async with pg_dsn_for("par_test_cron_lock") as dsn:
            async with (
                await psycopg.AsyncConnection.connect(dsn, autocommit=True) as a,
                await psycopg.AsyncConnection.connect(dsn, autocommit=True) as b,
            ):
                first, second = PgLock(a), PgLock(b)

                assert await first.acquire("sync")
                assert not await second.acquire("sync")
                assert await second.acquire("other")

                await first.release("sync")
                assert await second.acquire("sync")

    async def test_names_whose_32_bit_hashes_collide_get_their_own_lock(self):
        async with pg_dsn_for("par_test_cron_lock") as dsn:
            async with (
                await psycopg.AsyncConnection.connect(dsn, autocommit=True) as a,
                await psycopg.AsyncConnection.connect(dsn, autocommit=True) as b,
            ):
                hashes = await (await a.execute("SELECT hashtext('job-42049'), hashtext('job-89041')")).fetchone()
                assert hashes[0] == hashes[1]

                assert await PgLock(a).acquire("job-42049")
                assert await PgLock(b).acquire("job-89041")


class TestHostAndPgLock:
    async def test_lost_connection_keeps_the_lock_and_every_outcome(self, tmp_path):
        def job(name: str, seconds: float) -> Job:
            code = f"import time; time.sleep({seconds})"
            return Job(name=name, schedule="* * * * *", command=(code,), timezone=datetime.UTC, timeout=None)

        base = str(tmp_path / "db")
        async with pg_dsn_for("par_test_cron_lock") as dsn:
            async with (
                await psycopg.AsyncConnection.connect(dsn, autocommit=True) as a,
                await psycopg.AsyncConnection.connect(dsn, autocommit=True) as b,
            ):
                executor = Executor(
                    lambda j: [sys.executable, "-c", j.command[0]],
                    HostAndPgLock(FileLock(base), PgLock(a)),
                    logging.getLogger("test"),
                )
                run = asyncio.create_task(executor.run([job("short", 1), job("long", 2)]))
                await asyncio.sleep(0.5)
                await b.execute("SELECT pg_terminate_backend(%s)", (a.info.backend_pid,))

                second = HostAndPgLock(FileLock(base), PgLock(b))
                assert not await second.acquire("long")
                assert [o.status for o in await run] == ["ok", "ok"]
                assert await second.acquire("long")


class TestConnect:
    async def test_a_restarting_postgres_is_waited_for(self, monkeypatch):
        attempts = []

        async def connect(**kwargs):
            attempts.append(kwargs)
            if len(attempts) < 3:
                raise psycopg.OperationalError("the database system is starting up")
            return "connection"

        monkeypatch.setattr(psycopg.AsyncConnection, "connect", connect)
        monkeypatch.setattr(_service, "CONNECT_RETRY_DELAY", 0.01)
        config = {"hostname": "h", "username": "u", "password": "p", "database": "d"}

        assert await _service._connect(config, logging.getLogger("test")) == "connection"

        monkeypatch.setattr(_service, "CONNECT_PATIENCE", 0)
        attempts.clear()
        with pytest.raises(psycopg.OperationalError):
            await _service._connect(config, logging.getLogger("test"))


class TestFileLock:
    async def test_a_job_outliving_its_scheduler_keeps_the_lock(self, tmp_path):
        base = str(tmp_path / "db")
        dead, following = FileLock(base), FileLock(base)
        assert await dead.acquire("sync")
        [fd] = dead.inheritable("sync")
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(30)", pass_fds=(fd,)
        )
        os.close(fd)  # what the kernel does for a killed scheduler

        assert not await following.acquire("sync")
        child.kill()
        await child.wait()
        assert await following.acquire("sync")

    async def test_second_holder_cannot_take_a_held_lock(self, tmp_path):
        database = str(tmp_path / "app.sqlite3")
        first, second = FileLock(database), FileLock(database)

        assert await first.acquire("sync")
        assert not await second.acquire("sync")
        assert await second.acquire("other")

        await first.release("sync")
        assert await second.acquire("sync")

    def test_lock_file_is_private_and_never_followed_through_a_symlink(self, tmp_path):
        target = tmp_path / "elsewhere"
        target.write_text("")
        (tmp_path / "planted.lock").symlink_to(target)

        file_lock.unlock(file_lock.lock(str(tmp_path / "fresh.lock")))

        assert (tmp_path / "fresh.lock").stat().st_mode & 0o777 == 0o600
        with pytest.raises(OSError):
            file_lock.lock(str(tmp_path / "planted.lock"))

    def test_names_differing_only_in_unsafe_characters_get_their_own_file(self, tmp_path):
        lock = FileLock(str(tmp_path / "app.sqlite3"))

        assert lock.path("a/b") != lock.path("a_b")
        assert lock.path("a/b").startswith(str(tmp_path))


class TestInitService:
    async def test_config_error_exits_2_and_list_exits_0(self, saved_registry, capsys):
        AppRegistry.configure(
            config={"cron": {"jobs": {"x": {"schedule": "bad", "command": "y"}}}},
            users_model=object,
            api_keys_model=object,
        )
        with pytest.raises(SystemExit) as excinfo:
            await init_service(Namespace(step="list"), None, logging.getLogger("test"))
        assert excinfo.value.code == 2
        assert "Job 'x'" in capsys.readouterr().out

        AppRegistry.configure(
            config={"cron": {"jobs": {"x": {"schedule": "0 4 * * *", "command": "ping"}}}},
            users_model=object,
            api_keys_model=object,
        )
        with pytest.raises(SystemExit) as excinfo:
            await init_service(Namespace(step="list"), None, logging.getLogger("test"))
        assert excinfo.value.code == 0
        assert "0 4 * * *" in capsys.readouterr().out

    async def test_unknown_job_exits_2_and_dry_run_needs_no_database(self, saved_registry, capsys):
        AppRegistry.configure(
            config={"cron": {"jobs": {"x": {"schedule": "0 4 * * *", "command": "ping"}}}},
            users_model=object,
            api_keys_model=object,
        )
        with pytest.raises(SystemExit) as excinfo:
            await init_service(Namespace(step="run", job="nope"), None, logging.getLogger("test"))
        assert excinfo.value.code == 2

        with pytest.raises(SystemExit) as excinfo:
            await init_service(Namespace(step="run", job="x", dry_run=True), None, logging.getLogger("test"))
        assert excinfo.value.code == 0
        assert "would run x: ping" in capsys.readouterr().out

    async def test_run_takes_the_lock_on_the_configured_database(self, saved_registry):
        db_name = "par_test_cron_service"
        async with pg_dsn_for(db_name) as dsn:
            AppRegistry.configure(
                config={
                    "db": {
                        "main": {
                            "hostname": PG_HOST,
                            "port": PG_PORT,
                            "username": PG_USER,
                            "password": PG_PASSWORD,
                            "database": db_name,
                        }
                    },
                    "cron": {"jobs": {"x": {"schedule": "0 4 * * *", "command": "--version"}}},
                },
                users_model=object,
                api_keys_model=object,
            )

            # The child is `python3 <this argv[0]> -v info --version`; pytest's argv[0] is
            # not app.py, so the exit code is whatever that does - only that a run happened
            # and the lock was held and released is asserted.
            async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as other:
                assert await PgLock(other).acquire("x")
                with pytest.raises(SystemExit) as excinfo:
                    await init_service(Namespace(step="run", job="x"), None, logging.getLogger("test"))
                assert excinfo.value.code == 0  # skipped, not failed
                await PgLock(other).release("x")

                with pytest.raises(SystemExit):
                    await init_service(Namespace(step="run", job="x"), None, logging.getLogger("test"))
                assert await PgLock(other).acquire("x")

    async def test_run_on_sqlite_takes_a_file_lock(self, saved_registry, tmp_path):
        database = str(tmp_path / "app.sqlite3")
        AppRegistry.configure(
            config={
                "db": {"main": {"driver": "sqlite", "database": database}},
                "cron": {"jobs": {"x": {"schedule": "0 4 * * *", "command": "--version"}}},
            },
            users_model=object,
            api_keys_model=object,
        )

        other = FileLock(database)
        assert await other.acquire("x")
        with pytest.raises(SystemExit) as excinfo:
            await init_service(Namespace(step="run", job="x"), None, logging.getLogger("test"))
        assert excinfo.value.code == 0  # skipped, not failed
        await other.release("x")

        with pytest.raises(SystemExit):
            await init_service(Namespace(step="run", job="x"), None, logging.getLogger("test"))
        assert await other.acquire("x")
