import asyncio
import sys
from types import SimpleNamespace

import pytest
from filelock import FileLock

from app.config import Settings
from app.workers import dkp_notify


def settings_for(tmp_path, **kwargs):
    return Settings(_env_file=None, data_dir=tmp_path,
                    database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.sqlite3'}",
                    telegram_bot_token="123456:TEST", telegram_admin_ids=[1], **kwargs)


async def test_disabled_notifier_does_not_create_storage(tmp_path):
    destination = tmp_path / "missing"
    counts = await dkp_notify.run_worker(settings_for(destination, dkp_notifications_enabled=False))
    assert counts == {"disabled": 1}
    assert not destination.exists()


async def test_notifier_has_own_exclusive_lock(tmp_path):
    with FileLock(str(tmp_path / "dkp-notifier.lock")):
        assert await dkp_notify.run_worker(settings_for(tmp_path)) == {"busy": 1}


@pytest.mark.parametrize("failure", [False, True])
async def test_worker_forwards_baseline_and_stop_and_closes_resources(tmp_path, monkeypatch, failure):
    settings = settings_for(tmp_path)
    closed = []
    calls = []
    stop = asyncio.Event()

    class Database:
        def __init__(self, url):
            assert url == settings.database_url

        async def dispose(self):
            closed.append("database")

    class Sheets:
        def __init__(self, *args, **kwargs):
            pass

        async def close(self):
            closed.append("sheets")

    class Bot:
        def __init__(self, token):
            self.session = self

        async def close(self):
            closed.append("bot")

    class Notifier:
        def __init__(self, database, sheets, transport):
            assert isinstance(database, Database)
            assert isinstance(sheets, Sheets)
            assert isinstance(transport, Bot)

        async def run_once(self, *, stop_event, baseline_only):
            calls.append((stop_event, baseline_only))
            if failure:
                raise RuntimeError("fake failure")
            return {"baseline": 1}

    monkeypatch.setattr(dkp_notify, "Database", Database)
    monkeypatch.setattr(dkp_notify, "GoogleSheetsService", Sheets)
    monkeypatch.setattr(dkp_notify, "Bot", Bot)
    monkeypatch.setitem(sys.modules, "app.modules.dkp.notifications", SimpleNamespace(AwardNotifier=Notifier))
    # Vision may be busy while notifications still observe and deliver awards.
    with FileLock(str(tmp_path / "krp-worker.lock")):
        if failure:
            with pytest.raises(RuntimeError, match="fake failure"):
                await dkp_notify.run_worker(settings, baseline_only=True, stop_event=stop)
        else:
            assert await dkp_notify.run_worker(settings, baseline_only=True, stop_event=stop) == {"baseline": 1}
    assert calls == [(stop, True)]
    assert closed == ["sheets", "bot", "database"]
    with FileLock(str(tmp_path / "dkp-notifier.lock"), timeout=0):
        pass
