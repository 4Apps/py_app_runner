"""Failure alerts: which outcomes raise one, and what reaches the webhook."""

import datetime
import json
import logging
import sys

from tornado.httpserver import HTTPServer
from tornado.testing import bind_unused_port
from tornado.web import Application, RequestHandler

from py_app_runner.cron.alert import webhook_alert
from py_app_runner.cron.execute import Executor, LocalLock, Outcome
from py_app_runner.cron.schedule import Job


def job(name: str, code: str, timeout: int | None = None) -> Job:
    return Job(name=name, schedule="* * * * *", command=(code,), timezone=datetime.UTC, timeout=timeout)


def launch(j: Job) -> list[str]:
    return [sys.executable, "-c", j.command[0]]


async def test_only_failed_and_timed_out_jobs_alert():
    alerted: list[str] = []

    async def alert(outcome: Outcome) -> None:
        alerted.append(outcome.job.name)

    busy = LocalLock()
    assert await busy.acquire("skipped")
    executor = Executor(launch, busy, logging.getLogger("test"), alert)

    await executor.run(
        [
            job("ok", "pass"),
            job("failed", "raise SystemExit(3)"),
            job("slow", "import time; time.sleep(30)", timeout=1),
            job("skipped", "raise SystemExit(1)"),
        ]
    )

    assert sorted(alerted) == ["failed", "slow"]


async def test_a_raising_alert_does_not_change_the_outcome():
    async def alert(outcome: Outcome) -> None:
        raise RuntimeError("webhook down")

    executor = Executor(launch, LocalLock(), logging.getLogger("test"), alert)

    [outcome] = await executor.run([job("failed", "raise SystemExit(2)")])

    assert (outcome.status, outcome.returncode) == ("failed", 2)


async def test_webhook_gets_a_discord_message_and_a_dead_one_is_only_logged(caplog):
    assert webhook_alert({}, logging.getLogger("test")) is None
    assert webhook_alert({"alert": {"webhook": ""}}, logging.getLogger("test")) is None

    received: list[dict] = []

    class Hook(RequestHandler):
        def post(self) -> None:
            received.append(json.loads(self.request.body))
            self.set_status(204)

    sock, port = bind_unused_port()
    server = HTTPServer(Application([("/hook", Hook)]))
    server.add_sockets([sock])
    try:
        failed = Outcome(job("lad-sync", "pass"), "failed", 1, 33.4)
        conf = {"alert": {"webhook": f"http://127.0.0.1:{port}/hook", "name": "appong bg"}}
        send = webhook_alert(conf, logging.getLogger("test"))
        assert send is not None
        await send(failed)

        dead = webhook_alert({"alert": {"webhook": f"http://127.0.0.1:{port}/gone"}}, logging.getLogger("test"))
        assert dead is not None
        await dead(failed)
    finally:
        server.stop()

    assert received == [{"content": "cron job **lad-sync** on appong bg exited with 1 after 33s"}]
    # tornado's own access log names the path; the alert's warning must not.
    warnings = [r.getMessage() for r in caplog.records if r.name == "test"]
    assert warnings == ["cron: could not send the failure alert for lad-sync: HTTPClientError 404"]
