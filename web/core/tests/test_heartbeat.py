"""Heartbeat files and the `python -m core.health worker|chat` liveness check."""

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from core import health, heartbeat

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def hb_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_HEARTBEAT_DIR", str(tmp_path / "hb"))
    return tmp_path / "hb"


def test_record_writes_timestamp(hb_dir):
    heartbeat.record("queue-worker")

    assert abs(float((hb_dir / "queue-worker").read_text()) - time.time()) < 5


def test_record_skipped_when_not_alive(hb_dir):
    heartbeat.record("queue-discord", lambda: False)

    assert not (hb_dir / "queue-discord").exists()


def test_record_never_raises(tmp_path, monkeypatch):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    monkeypatch.setenv("BOT_HEARTBEAT_DIR", str(blocker / "hb"))  # can't create a dir under a file

    heartbeat.record("queue-worker")  # must not raise


async def test_beat_advances_the_loop_bound_in_this_task(hb_dir):
    async def loop() -> None:
        heartbeat.beat_for("timer")
        heartbeat.beat()

    await asyncio.create_task(loop())

    assert (hb_dir / "timer").exists()


async def test_beat_honors_the_loops_alive_check(hb_dir):
    async def loop() -> None:
        heartbeat.beat_for("dashboard", lambda: False)
        heartbeat.beat()

    await asyncio.create_task(loop())

    assert not (hb_dir / "dashboard").exists()


def test_beat_outside_a_loop_records_nothing(hb_dir):
    """sync_roles also runs outside a loop with a heartbeat."""
    heartbeat.beat()

    assert not hb_dir.exists()


def test_worker_health_checks_worker_loops(hb_dir):
    for name in ("timer", "groups", "quotient", "sessions", "queue-worker"):
        heartbeat.record(name)
    assert health.check("worker") == []
    (hb_dir / "groups").write_text(str(time.time() - 1000))
    assert health.check("worker") == ["groups: heartbeat stale (1000s old, budget 900s)"]


def test_worker_health_reports_a_missing_loop(hb_dir):
    for name in ("timer", "groups", "sessions", "queue-worker"):
        heartbeat.record(name)

    assert health.check("worker") == [f"quotient: heartbeat missing ({hb_dir / 'quotient'})"]


def test_worker_budgets_ignore_chat_settings(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")

    assert heartbeat.budgets("worker") == {
        "timer": 300,
        "groups": 900,
        "quotient": 1800,
        "sessions": 11400,
        "queue-worker": 60,
    }


ZULIP_ENV = ("ZULIP_SITE", "ZULIP_BOT_EMAIL", "ZULIP_API_KEY")


@pytest.fixture
def no_chat_env(monkeypatch):
    for name in ("DISCORD_BOT_TOKEN", *ZULIP_ENV):
        monkeypatch.delenv(name, raising=False)


def _set_zulip_env(monkeypatch, values: tuple[str, str, str]) -> None:
    for name, value in zip(ZULIP_ENV, values, strict=True):
        monkeypatch.setenv(name, value)


def test_chat_budgets_for_discord(no_chat_env, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")

    assert heartbeat.budgets("chat") == {"queue-discord": 60, "dashboard": 120}


def test_chat_budgets_for_zulip(no_chat_env, monkeypatch):
    _set_zulip_env(monkeypatch, ("https://zulip.example.org", "bot@zulip.example.org", "k"))

    assert heartbeat.budgets("chat") == {"queue-zulip": 60, "events-zulip": 600}


def test_chat_budgets_for_both(no_chat_env, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
    _set_zulip_env(monkeypatch, ("https://zulip.example.org", "bot@zulip.example.org", "k"))

    assert heartbeat.budgets("chat").keys() == {"queue-discord", "dashboard", "queue-zulip", "events-zulip"}


@pytest.mark.parametrize("token", ["", "t"])
def test_chat_budgets_follow_the_rule_that_decides_queueing(settings, no_chat_env, monkeypatch, token):
    """The probe expects the Discord heartbeats exactly when core.task_backends queues Discord rows."""
    from core.task_backends import TaskBackend, configured_chat_backends

    monkeypatch.setenv("DISCORD_BOT_TOKEN", token)
    settings.DISCORD_BOT_TOKEN = token
    settings.ZULIP_SITE = ""

    assert bool(heartbeat.budgets("chat")) == (TaskBackend.DISCORD in configured_chat_backends()) == bool(token)


@pytest.mark.parametrize(
    "values", [("", "", ""), ("https://zulip.example.org", "bot@zulip.example.org", ""), ("s", "e", "k")]
)
def test_zulip_budgets_follow_the_rule_that_decides_queueing(settings, no_chat_env, monkeypatch, values):
    """The probe expects the Zulip heartbeats exactly when core.task_backends queues Zulip rows."""
    from core.task_backends import TaskBackend, configured_chat_backends

    _set_zulip_env(monkeypatch, values)
    settings.ZULIP_SITE, settings.ZULIP_BOT_EMAIL, settings.ZULIP_API_KEY = values
    settings.DISCORD_BOT_TOKEN = ""

    assert bool(heartbeat.budgets("chat")) == (TaskBackend.ZULIP in configured_chat_backends()) == all(values)


def test_unknown_process_is_refused():
    with pytest.raises(ValueError, match="Unknown process"):
        heartbeat.budgets("bot")


@pytest.mark.parametrize("argv", [[], ["bot"], ["worker", "chat"]])
def test_health_main_refuses_bad_arguments(argv, capsys):
    assert health.main(argv) == 2
    assert "usage" in capsys.readouterr().out


def _python(*args: str, hb_dir: Path) -> subprocess.CompletedProcess[str]:
    """This interpreter run from the repo root with web/ on the path and no Django settings, as the probe runs it."""
    env = {**os.environ, "BOT_HEARTBEAT_DIR": str(hb_dir), "PYTHONPATH": str(REPO_ROOT / "web")}
    env.pop("DJANGO_SETTINGS_MODULE", None)
    # Fixed command running this interpreter, not untrusted input
    return subprocess.run([sys.executable, *args], env=env, capture_output=True, text=True, cwd=REPO_ROOT)  # noqa: S603


def test_health_module_exit_codes(hb_dir):
    missing = _python("-m", "core.health", "worker", hb_dir=hb_dir)
    for name in heartbeat.budgets("worker"):
        heartbeat.record(name)
    fresh = _python("-m", "core.health", "worker", hb_dir=hb_dir)

    assert missing.returncode == 1 and "missing" in missing.stdout
    assert fresh.returncode == 0 and fresh.stdout.strip() == "ok", fresh.stdout + fresh.stderr


def test_health_imports_no_django(hb_dir):
    """The probe must never hang on the database it observes."""
    out = _python("-c", "import sys, core.health; print('django' in sys.modules)", hb_dir=hb_dir)

    assert out.stdout.strip() == "False", out.stdout + out.stderr


@pytest.mark.parametrize("name", [heartbeat.QUEUE_WORKER, heartbeat.QUEUE_ZULIP])
async def test_an_idle_queue_beats_after_a_successful_poll(name, monkeypatch):
    from chat.zulip.outgoing import ZulipQueueProcessor
    from core import task_queue
    from core.worker_tasks import WorkerQueueProcessor

    retrying = asyncio.Event()
    release = asyncio.Event()
    credited = asyncio.Event()
    beats: list[str] = []

    async def poll() -> list[object]:
        if not retrying.is_set():
            retrying.set()
            raise RuntimeError("db down")
        await release.wait()
        release.clear()
        return []

    def record(name, alive):
        if alive():
            beats.append(name)
            credited.set()

    monkeypatch.setattr(heartbeat, "record", record)
    processor = WorkerQueueProcessor() if name == heartbeat.QUEUE_WORKER else ZulipQueueProcessor(MagicMock())
    monkeypatch.setattr(task_queue, "recycle_db_connection", AsyncMock())
    monkeypatch.setattr(processor, "recover_stranded", AsyncMock())
    monkeypatch.setattr(task_queue, "sync_to_async", lambda func: poll)
    processor.QUEUE_POLL_INTERVAL_SECONDS = 0

    processor.start()
    try:
        await asyncio.wait_for(retrying.wait(), 5)
        assert not beats
        release.set()
        await asyncio.wait_for(credited.wait(), 5)
    finally:
        processor.stop()
        with pytest.raises(asyncio.CancelledError):
            await processor.task

    assert beats == [name]
