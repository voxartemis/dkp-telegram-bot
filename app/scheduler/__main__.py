import asyncio
import json
import logging
import signal
import sys
from datetime import UTC, datetime, timedelta

from app.config import get_settings
from app.logging_setup import configure_logging

logger = logging.getLogger(__name__)


def load_next_run(checkpoint, interval_seconds: int, now: datetime) -> datetime:
    """Persist restarts, but apply a changed/legacy interval with one fresh batch.

    Old checkpoints contain only a date based on the former three-day interval.
    A one-time immediate batch is safer than retaining that obsolete deadline.
    Daily reports and completed submissions have their own durable deduplication.
    """
    if not checkpoint.exists():
        return now
    try:
        state = json.loads(checkpoint.read_text(encoding="utf-8"))
        next_run = datetime.fromisoformat(state["krp_next_run"])
        if next_run.tzinfo is None or next_run.utcoffset() is None:
            raise ValueError("Scheduler date must include a timezone")
        if state.get("krp_interval_seconds") != interval_seconds:
            logger.info("KRP interval changed or legacy checkpoint found; scheduling a fresh batch")
            return now
        return next_run.astimezone(UTC)
    except (ValueError, KeyError, TypeError):
        logger.warning("Invalid scheduler checkpoint; scheduling a recovery run")
        return now


def save_next_run(checkpoint, next_run: datetime, interval_seconds: int,
                  completed_at: datetime) -> None:
    temporary = checkpoint.with_suffix(".json.tmp")
    temporary.write_text(json.dumps({
        "krp_next_run": next_run.isoformat(),
        "krp_interval_seconds": interval_seconds,
        "krp_last_batch_at": completed_at.isoformat(),
    }), encoding="utf-8")
    temporary.replace(checkpoint)


async def main():
    settings = get_settings()
    settings.prepare_directories()
    configure_logging(settings.log_level)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, name)
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))

    await run_schedule(settings, stop)


async def run_schedule(settings, stop: asyncio.Event):
    tasks = [asyncio.create_task(_supervise(run_krp_schedule, settings, stop))]
    if settings.dkp_notifications_enabled:
        tasks.append(asyncio.create_task(_supervise(run_notification_schedule, settings, stop)))
    try:
        await asyncio.gather(*tasks)
    finally:
        stop.set()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _supervise(schedule, settings, stop: asyncio.Event):
    """A broken schedule must not terminate or stall its independent sibling."""
    while not stop.is_set():
        try:
            await schedule(settings, stop)
        except Exception as exc:
            logger.error("Schedule failed task=%s error=%s", schedule.__name__, type(exc).__name__)
        if not stop.is_set():
            await _pause(stop, 60)


async def _pause(stop: asyncio.Event, seconds: float):
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass


async def _stop_child(process, waiter):
    if process.returncode is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
    try:
        # Leave five seconds of the 150-second budget for a forced exit.
        await asyncio.wait_for(asyncio.shield(waiter), timeout=145)
    except TimeoutError:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(asyncio.shield(waiter), timeout=5)
        except TimeoutError:
            logger.error("Worker did not exit after termination")


async def run_child(module: str, args: list[str], stop: asyncio.Event) -> int | None:
    if stop.is_set():
        return None
    try:
        process = await asyncio.create_subprocess_exec(sys.executable, "-m", module, *args)
    except OSError as exc:
        logger.error("Worker start failed module=%s error=%s", module, type(exc).__name__)
        return 1
    waiter = asyncio.create_task(process.wait())
    stopped = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait({waiter, stopped}, return_when=asyncio.FIRST_COMPLETED)
        if stopped in done:
            await _stop_child(process, waiter)
            return None
        return waiter.result()
    except asyncio.CancelledError:
        await _stop_child(process, waiter)
        raise
    finally:
        stopped.cancel()
        if not waiter.done():
            waiter.cancel()
        await asyncio.gather(stopped, waiter, return_exceptions=True)


async def run_notification_schedule(settings, stop: asyncio.Event):
    logger.info("Player DKP notifications enabled; interval=%ss", settings.notification_interval_seconds)
    while not stop.is_set():
        code = await run_child("app.workers.dkp_notify", [], stop)
        if code is None:
            return
        logger.info("Notification worker exited code=%s", code)
        await _pause(stop, settings.notification_interval_seconds)


async def run_krp_schedule(settings, stop: asyncio.Event):
    checkpoint = settings.data_dir / "scheduler.json"
    external_agent = settings.agent_provider == "agent"
    # Agent mode is orchestrated by the scheduled agent, not a second daily
    # background batch. Ignoring its old deadline also avoids a past-due spin.
    next_run = None if external_agent else load_next_run(checkpoint, settings.worker_interval_seconds, datetime.now(UTC))
    if external_agent:
        logger.info("Agent mode: scheduler performs maintenance only; daily verification is external")
    next_maintenance = datetime.now(UTC)
    while not stop.is_set():
        now = datetime.now(UTC)
        full_batch = next_run is not None and now >= next_run
        if full_batch or now >= next_maintenance:
            args = ["--daily-report"] if full_batch else ["--maintenance-only"]
            code = await run_child("app.workers.krp_verify", args, stop)
            if code is None:
                return
            # Infrastructure failures retry sooner; successful collection runs daily.
            # Explicit /retry runs independently in a child worker.
            now = datetime.now(UTC)
            next_maintenance = now + timedelta(seconds=60)
            if full_batch:
                delay = settings.worker_interval_seconds if code == 0 else 300
                next_run = now + timedelta(seconds=delay)
                save_next_run(checkpoint, next_run, settings.worker_interval_seconds, now)
                logger.info("KRP worker exited code=%s; next run=%s", code, next_run.isoformat())
        due = next_maintenance if next_run is None else min(next_run, next_maintenance)
        await _pause(stop, min(30, max(0.1, (due - datetime.now(UTC)).total_seconds())))


if __name__ == "__main__":
    asyncio.run(main())
