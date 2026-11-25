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
    assert Settings(_env_file=None).dkp_notifications_enabled
    assert Settings(_env_file=None).notification_interval_seconds == 60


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
    settings = Settings(_env_file=None, data_dir=tmp_path, agent_provider=provider,
                        dkp_notifications_enabled=False)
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


@pytest.mark.parametrize("krp_failure", ["blocked", "exit_error", "spawn_error"])
async def test_notifications_keep_running_independently_of_krp(tmp_path, monkeypatch, krp_failure):
    settings = Settings(_env_file=None, data_dir=tmp_path, notification_interval_seconds=45)
    stop = asyncio.Event()
    commands = []
    notifications = 0
    terminated = []

    class Process:
        def __init__(self, module):
            self.module = module
            self.returncode = None
            self.finished = asyncio.Event()

        async def wait(self):
            nonlocal notifications
            if self.module.endswith("dkp_notify"):
                notifications += 1
                self.returncode = 0
                if notifications == 2:
                    stop.set()
            elif krp_failure == "exit_error":
                self.returncode = 1
            else:
                await self.finished.wait()
            return self.returncode

        def terminate(self):
            terminated.append(self.module)
            self.returncode = -15
            self.finished.set()

    async def start(*args):
        module = args[2]
        commands.append(module)
        if module.endswith("krp_verify") and krp_failure == "spawn_error":
            raise OSError("cannot spawn worker")
        return Process(module)

    async def pause(event, seconds):
        if seconds == settings.notification_interval_seconds:
            await asyncio.sleep(0)
        else:
            await event.wait()

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(scheduler, "_pause", pause)
    await asyncio.wait_for(scheduler.run_schedule(settings, stop), timeout=2)
    assert notifications == 2
    assert commands.count("app.workers.krp_verify") == 1
    assert commands.count("app.workers.dkp_notify") == 2
    if krp_failure == "blocked":
        assert terminated == ["app.workers.krp_verify"]


async def test_scheduler_stops_both_running_children(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    stop = asyncio.Event()
    both_started = asyncio.Event()
    processes = []

    class Process:
        returncode = None

        def __init__(self):
            self.finished = asyncio.Event()
            self.terminated = False

        async def wait(self):
            await self.finished.wait()
            return self.returncode

        def terminate(self):
            self.terminated = True
            self.returncode = -15
            self.finished.set()

    async def start(*args):
        process = Process()
        processes.append(process)
        if len(processes) == 2:
            both_started.set()
        return process

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_exec", start)
    task = asyncio.create_task(scheduler.run_schedule(settings, stop))
    await asyncio.wait_for(both_started.wait(), 2)
    stop.set()
    await asyncio.wait_for(task, 2)
    assert len(processes) == 2
    assert all(p.terminated for p in processes)


async def test_cancelled_scheduler_child_is_terminated(monkeypatch):
    started = asyncio.Event()

    class Process:
        returncode = None

        def __init__(self):
            self.finished = asyncio.Event()
            self.terminated = False

        async def wait(self):
            started.set()
            await self.finished.wait()
            return self.returncode

        def terminate(self):
            self.terminated = True
            self.returncode = -15
            self.finished.set()

    process = Process()

    async def start(*args):
        return process

    monkeypatch.setattr(scheduler.asyncio, "create_subprocess_exec", start)
    task = asyncio.create_task(scheduler.run_child("app.workers.dkp_notify", [], asyncio.Event()))
    await asyncio.wait_for(started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert process.terminated
