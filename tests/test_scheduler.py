import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from app.config import Settings
from app.scheduler import __main__ as scheduler
from app.scheduler.__main__ import load_next_run, save_next_run


def test_default_interval_is_daily():
    assert Settings(_env_file=None).worker_interval_seconds == 86400
    assert Settings(_env_file=None).agent_provider == "agent"


def test_old_three_day_checkpoint_is_migrated_once_then_survives_restarts(tmp_path):
    checkpoint = tmp_path / "scheduler.json"
    now = datetime(2026, 11, 21, 7, 0, tzinfo=UTC)
    checkpoint.write_text(json.dumps({"krp_next_run": (now + timedelta(days=2)).isoformat()}))
    assert load_next_run(checkpoint, 86400, now) == now
    next_run = now + timedelta(days=1)
    save_next_run(checkpoint, next_run, 86400, now)
    assert load_next_run(checkpoint, 86400, now + timedelta(minutes=1)) == next_run
    assert not checkpoint.with_suffix(".json.tmp").exists()
    assert json.loads(checkpoint.read_text())["krp_interval_seconds"] == 86400


def test_changed_interval_reschedules_but_failure_retry_checkpoint_is_preserved(tmp_path):
    checkpoint = tmp_path / "scheduler.json"
    now = datetime(2026, 11, 21, 7, 0, tzinfo=UTC)
    save_next_run(checkpoint, now + timedelta(days=3), 259200, now)
    assert load_next_run(checkpoint, 86400, now) == now
    retry_at = now + timedelta(minutes=5)
    save_next_run(checkpoint, retry_at, 86400, now)
    assert load_next_run(checkpoint, 86400, now + timedelta(seconds=30)) == retry_at


@pytest.mark.parametrize("content", ["not-json", "null", "[]", "{}", '{"krp_next_run":"2026-11-21T07:00:00"}'])
def test_invalid_or_timezone_naive_checkpoint_recovers_without_crashing(tmp_path, content):
    checkpoint = tmp_path / "scheduler.json"
    checkpoint.write_text(content)
    now = datetime(2026, 11, 21, 7, 0, tzinfo=UTC)
    assert load_next_run(checkpoint, 86400, now) == now


@pytest.mark.parametrize("provider,expected_flag", [("agent", "--maintenance-only"), ("files", "--daily-report")])
async def test_scheduler_agent_mode_ignores_legacy_batch_without_busy_loop(tmp_path, monkeypatch, provider, expected_flag):
    settings = Settings(_env_file=None, data_dir=tmp_path, agent_provider=provider)
    checkpoint = tmp_path / "scheduler.json"
    legacy = {"krp_next_run": "2020-01-01T00:00:00+00:00"}
    checkpoint.write_text(json.dumps(legacy))
    stop = asyncio.Event()
    commands = []
    waits = []

    class Process:
        returncode = 0

        async def wait(self):
            return 0

    async def start(*args):
        commands.append(args)
        return Process()

    async def finish_after_first_wait(awaitable, timeout):
        waits.append(timeout)
        stop.set()
        return await awaitable

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(scheduler.asyncio, "wait_for", finish_after_first_wait)
    await scheduler.run_schedule(settings, stop)
    assert len(commands) == 1
    assert commands[0][-1] == expected_flag
    assert waits == [30]  # An ignored legacy deadline must not produce a 0.1-second spin.
    if provider == "agent":
        assert json.loads(checkpoint.read_text()) == legacy
    else:
        assert json.loads(checkpoint.read_text())["krp_interval_seconds"] == 86400
