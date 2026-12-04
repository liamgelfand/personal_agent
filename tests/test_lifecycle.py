import asyncio

from personal_agent import lifecycle
from personal_agent.lifecycle import IdleTracker


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def test_idle_tracker_waits_the_full_timeout_after_last_use():
    clock = Clock()
    tracker = IdleTracker(300, now=clock)
    clock.t += 299
    assert not tracker.check(in_use=False)
    clock.t += 1
    assert tracker.check(in_use=False)


def test_idle_tracker_restarts_the_timeout_on_use():
    clock = Clock()
    tracker = IdleTracker(300, now=clock)
    clock.t += 250
    assert not tracker.check(in_use=True)  # a window or agent work counts as use
    clock.t += 250
    assert not tracker.check(in_use=False)
    tracker.touch()  # a request counts too
    clock.t += 299
    assert not tracker.check(in_use=False)
    clock.t += 1
    assert tracker.check(in_use=False)


def test_idle_tracker_zero_timeout_never_stops():
    clock = Clock()
    tracker = IdleTracker(0, now=clock)
    clock.t += 10**6
    assert not tracker.check(in_use=False)


class FakeKeepAwake:
    def __init__(self) -> None:
        self.history: list[bool] = []

    def set(self, active: bool) -> None:
        self.history.append(active)


def test_run_keeps_awake_while_working_then_stops_when_idle(monkeypatch):
    monkeypatch.setattr(lifecycle, "CHECK_INTERVAL_S", 0)
    clock = Clock()
    tracker = IdleTracker(60, now=clock)
    awake = FakeKeepAwake()
    states = iter([True, True, False, False, False])  # working, working, then idle
    stopped = []

    def working() -> bool:
        clock.t += 30
        return next(states)

    async def stop() -> None:
        stopped.append(True)

    asyncio.run(lifecycle.run(tracker, awake, working, connected=lambda: False, stop=stop))
    assert stopped == [True]
    assert awake.history[:2] == [True, True]
    assert awake.history[-1] is False


def test_run_does_not_stop_while_a_window_is_connected(monkeypatch):
    monkeypatch.setattr(lifecycle, "CHECK_INTERVAL_S", 0)
    clock = Clock()
    tracker = IdleTracker(60, now=clock)
    checks = 0
    stopped = []

    def working() -> bool:
        nonlocal checks
        checks += 1
        clock.t += 30
        return False

    async def stop() -> None:
        stopped.append(True)

    async def main() -> None:
        job = asyncio.create_task(lifecycle.run(tracker, None, working, connected=lambda: True, stop=stop))
        while checks < 10:
            await asyncio.sleep(0)
        job.cancel()

    asyncio.run(main())
    assert stopped == []


def test_rotate_log_keeps_one_old_copy(tmp_path):
    from personal_agent.launcher import rotate_log

    log = tmp_path / "server.log"
    rotate_log(log, 10)  # no log yet: nothing to do
    log.write_text("short")
    rotate_log(log, 10)
    assert log.read_text() == "short"
    log.write_text("x" * 20)
    (tmp_path / "server.log.1").write_text("older")
    rotate_log(log, 10)
    assert not log.exists() and (tmp_path / "server.log.1").read_text() == "x" * 20
