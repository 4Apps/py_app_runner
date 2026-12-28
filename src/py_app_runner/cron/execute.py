"""Running due jobs as child processes.

Each job is a fresh `app.py <command>` process, so a job that leaks, wedges or crashes
takes nothing but itself down, and `timeout` can be enforced by killing it. The scheduler
holds an overlap lock per job for as long as the child runs; the next tick sees the lock
and skips instead of starting a second copy.
"""

import asyncio
import hashlib
import logging
import re
import signal
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Protocol

import psycopg

from py_app_runner import file_lock
from py_app_runner.cron.schedule import Job

# Seed for hashtextextended(), which keys each job's lock on a 64-bit hash of its name: two
# names sharing a key would make one of them silently never run.
ADVISORY_NAMESPACE = 0x4A0B
KILL_GRACE = 10.0

Launch = Callable[[Job], list[str]]


class Lock(Protocol):
    async def acquire(self, name: str) -> bool: ...

    async def release(self, name: str) -> None: ...

    def inheritable(self, name: str) -> tuple[int, ...]:
        """File descriptors the job's process must inherit to keep holding the lock itself."""
        ...


class PgLock:
    """Session-level advisory lock. It reaches every scheduler on the database, but lasts only
    as long as the connection: a Postgres restart drops it while the job is still running."""

    def __init__(self, conn: psycopg.AsyncConnection) -> None:
        self._conn = conn

    async def acquire(self, name: str) -> bool:
        async with self._conn.cursor() as cur:
            await cur.execute("SELECT pg_try_advisory_lock(hashtextextended(%s, %s))", (name, ADVISORY_NAMESPACE))
            row = await cur.fetchone()

        return bool(row and row[0])

    async def release(self, name: str) -> None:
        async with self._conn.cursor() as cur:
            await cur.execute("SELECT pg_advisory_unlock(hashtextextended(%s, %s))", (name, ADVISORY_NAMESPACE))

    def inheritable(self, name: str) -> tuple[int, ...]:
        return ()


class FileLock:
    """A flock per job, on files named after `base`. The job's process inherits it, so a job
    that outlives its scheduler still holds the lock."""

    def __init__(self, base: str) -> None:
        self._base = base
        self._held: dict[str, int] = {}

    def path(self, name: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
        if safe != name:
            # Two names that differ only in replaced characters must not share a lock.
            safe += "-" + hashlib.sha256(name.encode()).hexdigest()[:8]
        return f"{self._base}.cron-{safe}.lock"

    async def acquire(self, name: str) -> bool:
        fd = file_lock.try_lock(self.path(name))
        if fd is None:
            return False

        self._held[name] = fd
        return True

    async def release(self, name: str) -> None:
        fd = self._held.pop(name, None)
        if fd is not None:
            file_lock.unlock(fd)

    def inheritable(self, name: str) -> tuple[int, ...]:
        fd = self._held.get(name)
        return () if fd is None else (fd,)


class HostAndPgLock:
    """Both locks at once: the flock survives a Postgres restart but stops at the host (or
    container), the advisory lock reaches other hosts but not past a restart."""

    def __init__(self, host: FileLock, pg: PgLock) -> None:
        self._host = host
        self._pg = pg

    async def acquire(self, name: str) -> bool:
        if not await self._host.acquire(name):
            return False

        acquired = False
        try:
            acquired = await self._pg.acquire(name)
        finally:
            if not acquired:
                await self._host.release(name)

        return acquired

    async def release(self, name: str) -> None:
        try:
            await self._pg.release(name)
        finally:
            await self._host.release(name)

    def inheritable(self, name: str) -> tuple[int, ...]:
        return self._host.inheritable(name)


class LocalLock:
    """In-process lock for a scheduler that is the only one by construction."""

    def __init__(self) -> None:
        self._held: set[str] = set()

    async def acquire(self, name: str) -> bool:
        if name in self._held:
            return False

        self._held.add(name)
        return True

    async def release(self, name: str) -> None:
        self._held.discard(name)

    def inheritable(self, name: str) -> tuple[int, ...]:
        return ()


@dataclass
class Outcome:
    job: Job
    status: str  # "ok", "failed", "timeout", "skipped"
    returncode: int | None = None
    seconds: float = 0.0


Alert = Callable[[Outcome], Awaitable[None]]


class Executor:
    def __init__(self, launch: Launch, lock: Lock, logger: logging.Logger, alert: Alert | None = None) -> None:
        self._launch = launch
        self._lock = lock
        self._logger = logger
        self._alert = alert
        self._children: dict[str, asyncio.subprocess.Process] = {}
        self._stopping = False

    def stop(self) -> None:
        """Forward the scheduler's own shutdown to whatever is still running. Called from a
        signal handler, so it only flags and signals; the awaiting run() sees the exit."""

        self._stopping = True
        for name, proc in self._children.items():
            if proc.returncode is None:
                self._logger.warning(f"cron: {name} interrupted")
                proc.terminate()

    async def run(self, jobs: Iterable[Job]) -> list[Outcome]:
        """Every job starts at once; the scheduler returns when the last one has ended."""

        return list(await asyncio.gather(*(self._run_one(job) for job in jobs)))

    async def _run_one(self, job: Job) -> Outcome:
        outcome = await self._locked_run(job)
        # A job stopped along with its scheduler (a deploy, a restart) has not failed on its own.
        if self._alert is not None and outcome.status in ("failed", "timeout") and not self._stopping:
            try:
                await self._alert(outcome)
            except Exception as e:
                self._logger.warning(f"cron: failure alert for {job.name} raised: {e}")

        return outcome

    async def _locked_run(self, job: Job) -> Outcome:
        # run() gathers the jobs, so an exception escaping here would abandon the other ones.
        try:
            acquired = await self._lock.acquire(job.name)
        except Exception as e:
            self._logger.error(f"cron: {job.name} not started, its lock could not be taken: {e}")
            return Outcome(job, "failed")

        if not acquired:
            self._logger.warning(f"cron: {job.name} skipped, the previous run is still active")
            return Outcome(job, "skipped")

        try:
            return await self._spawn(job)
        finally:
            try:
                await self._lock.release(job.name)
            except Exception as e:
                self._logger.warning(f"cron: {job.name} lost its lock during the run: {e}")

    async def _spawn(self, job: Job) -> Outcome:
        argv = self._launch(job)
        started = time.monotonic()
        self._logger.info(f"cron: {job.name} started")

        try:
            proc = await asyncio.create_subprocess_exec(*argv, pass_fds=self._lock.inheritable(job.name))
        except OSError as e:
            self._logger.error(f"cron: {job.name} could not start: {e}")
            return Outcome(job, "failed")

        self._children[job.name] = proc
        try:
            try:
                await asyncio.wait_for(proc.wait(), job.timeout)
            except TimeoutError:
                await _kill(proc)
                seconds = time.monotonic() - started
                self._logger.error(f"cron: {job.name} killed after {seconds:.0f}s, over its {job.timeout}s timeout")
                return Outcome(job, "timeout", proc.returncode, seconds)
        finally:
            self._children.pop(job.name, None)

        seconds = time.monotonic() - started
        if proc.returncode == 0:
            self._logger.info(f"cron: {job.name} finished in {seconds:.1f}s")
            return Outcome(job, "ok", 0, seconds)

        # Being stopped is not the job's failure, but the run cannot be reported clean either.
        level = logging.WARNING if self._stopping else logging.ERROR
        self._logger.log(level, f"cron: {job.name} exited with {proc.returncode} after {seconds:.1f}s")
        return Outcome(job, "failed", proc.returncode, seconds)


async def _kill(proc: asyncio.subprocess.Process) -> None:
    proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), KILL_GRACE)
    except TimeoutError:
        proc.kill()
        await proc.wait()


def install_shutdown_handlers(executor: Executor, logger: logging.Logger) -> None:
    loop = asyncio.get_running_loop()
    for name in ("SIGTERM", "SIGINT"):
        try:
            loop.add_signal_handler(getattr(signal, name), executor.stop)
        except (NotImplementedError, AttributeError, RuntimeError):
            logger.debug(f"cron: could not install a {name} handler; children will outlive a stop")
