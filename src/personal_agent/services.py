"""The server's long-lived parts, created once when the server starts and shared by every route.

Routes read them as attributes of this module (`services.store`, never `from .services import store`),
so a test can swap one out with monkeypatch.
"""

from __future__ import annotations

import os

from . import lifecycle
from .admin import Admin
from .bus import Bus
from .chat import ChatManager
from .checkpoints import Checkpoints
from .config import load_config
from .notify import Notifier
from .prsync import PrSync
from .scheduler import Scheduler
from .store import Store
from .tasks import TaskManager
from .terminal import Terminals
from .updater import Updater

config = load_config()

# Billing: with billing "subscription" (the default), strip API credentials from the environment
# so the Claude Code process the SDK spawns can only use your claude.ai plan login.
API_CREDENTIAL_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
if config.billing == "subscription":
    for var in API_CREDENTIAL_VARS:
        os.environ.pop(var, None)

store = Store()
notifier = Notifier(config.notifications)
bus = Bus(notifier)
# The plan limits from before a restart: new tasks must not start as if none were used.
bus.rate_limits = store.latest_limits()
admin = Admin(bus)
checkpoints = Checkpoints(store)
tasks = TaskManager(config, store, bus)
chats = ChatManager(config, store, bus, tasks, checkpoints)
pr_sync = PrSync(config, store, bus, tasks)
tasks.watchers += [chats.on_task_event, pr_sync.on_task_event]
scheduler = Scheduler(config, store, bus, tasks)
updater = Updater(config, admin, lambda: any(busy().values()))
terminals = Terminals()
reviews_running: set[str] = set()  # workspace keys with a review in progress
# Remote access means devices may connect at any time, so the server stays up for them.
idle = (lifecycle.IdleTracker(config.idle_shutdown_minutes * 60)
        if config.idle_shutdown_minutes and not config.remote.enabled else None)


def busy() -> dict[str, int]:
    """Agent work in progress, by kind. The server keeps running (and restarts ask first) while any is."""
    return {"chats": len(chats.busy()), "tasks": len(tasks.running), "reviews": len(reviews_running),
            "builds": int(admin.building)}


async def stop_server() -> None:
    """Stop for good (the supervisor doesn't restart it). Tasks keep their status and resume next start."""
    await terminals.close_all()
    await tasks.shutdown()  # os._exit skips the lifespan, so end the pipelines here
    await admin.shutdown()
