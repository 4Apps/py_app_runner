"""Telling someone that a job failed.

A failed or timed-out job posts one message to a webhook in the Discord format
(`{"content": ...}`), configured as `config["cron"]["alert"]["webhook"]` - `CRON_ALERT_WEBHOOK`
in `.env`. The run itself never depends on it: a webhook that is down or slow is logged and
the tick goes on.
"""

import json
import logging
import socket
from typing import Any

from tornado.httpclient import AsyncHTTPClient, HTTPClientError, HTTPRequest

from py_app_runner.cron.execute import Alert, Outcome

TIMEOUT = 10.0


def describe(outcome: Outcome, source: str) -> str:
    job = outcome.job
    if outcome.status == "timeout":
        what = f"killed after {outcome.seconds:.0f}s, over its {job.timeout}s timeout"
    elif outcome.returncode is None:
        what = "did not start"
    else:
        what = f"exited with {outcome.returncode} after {outcome.seconds:.0f}s"

    return f"cron job **{job.name}** on {source} {what}"


def webhook_alert(conf: dict[str, Any], logger: logging.Logger) -> Alert | None:
    """The alert configured under `conf["alert"]`, or None when no webhook is set."""

    alert_conf = conf.get("alert") or {}
    url = alert_conf.get("webhook") if isinstance(alert_conf, dict) else None
    if not url:
        return None

    source = str(alert_conf.get("name") or socket.gethostname())

    async def send(outcome: Outcome) -> None:
        request = HTTPRequest(
            str(url),
            method="POST",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"content": describe(outcome, source)}),
            request_timeout=TIMEOUT,
            connect_timeout=TIMEOUT,
        )
        try:
            await AsyncHTTPClient().fetch(request)
        except Exception as e:
            # The URL carries the webhook's token and an exception's text can quote it, so
            # only the error's type and HTTP status are logged.
            status = f" {e.code}" if isinstance(e, HTTPClientError) else ""
            logger.warning(f"cron: could not send the failure alert for {outcome.job.name}: {type(e).__name__}{status}")

    return send
