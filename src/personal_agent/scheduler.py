"""Scheduled tasks: config.yaml's `schedules` start ordinary tasks at their cron times.

Schedules run while the server runs. A run that came due while it was stopped (idle shutdown, or
the computer off) happens once at the next start, if it is less than CATCH_UP old; a run is never
repeated for the same due time.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from .bus import Bus
from .config import Config, Schedule
from .cron import Cron
from .store import Store
from .tasks import TaskManager

log = logging.getLogger(__name__)

CATCH_UP = timedelta(days=7)


class Scheduler:
    def __init__(self, config: Config, store: Store, bus: Bus, tasks: TaskManager):
        self.config, self.store, self.bus, self.tasks = config, store, bus, tasks
        self.crons = {s.name: Cron.parse(s.cron) for s in config.schedules}

    async def run(self) -> None:
        """Check the schedules at the start of every minute, until cancelled."""
        while True:
            await self.tick(datetime.now())
            now = datetime.now()
            await asyncio.sleep(60 - now.second - now.microsecond / 1_000_000)

    async def tick(self, now: datetime) -> None:
        for schedule in self.config.schedules:
            last = self.store.schedule_last_run(schedule.name)
            if last is None:
                # A new schedule starts counting now, rather than running at once for a time already past.
                self.store.set_schedule_last_run(schedule.name, now.timestamp())
                continue
            due = self.crons[schedule.name].last_due(now, CATCH_UP)
            if due and due.timestamp() > last:
                try:
                    await self.start(schedule, due)
                except Exception:
                    pass  # logged and notified in start(); the other schedules still run

    async def start(self, schedule: Schedule, due: datetime | None = None) -> list[dict[str, Any]]:
        """Start the schedule's task now; `due` is the cron time this run is for (None: run by hand)."""
        self.store.set_schedule_last_run(schedule.name, (due or datetime.now()).timestamp())
        try:
            created = await self.tasks.create_attempts(
                schedule.repo, schedule.title or schedule.name, schedule.spec, None, schedule.attempts,
            )
        except Exception as exc:  # e.g. the repo has no commits; try again at the next due time
            log.warning("Scheduled task %r could not start: %s", schedule.name, exc)
            if self.bus.notifier:
                await self.bus.notifier.send("Scheduled task failed to start", f"{schedule.name}: {exc}")
            raise
        log.info("Started scheduled task %r", schedule.name)
        return created

    def status(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Each schedule with its last run and next due time, for the UI."""
        now = now or datetime.now()
        result = []
        for schedule in self.config.schedules:
            next_due = self.crons[schedule.name].next_due(now)
            result.append({
                "name": schedule.name, "cron": schedule.cron, "repo": schedule.repo,
                "last_run": self.store.schedule_last_run(schedule.name),
                "next_run": next_due.timestamp() if next_due else None,
            })
        return result
