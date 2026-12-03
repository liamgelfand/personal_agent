"""Running external programs (git, gh, claude) with a deadline, so a stuck one never blocks the server."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from pathlib import Path


class CommandTimeout(RuntimeError):
    """The program did not finish in time and was killed."""


@dataclass
class Completed:
    returncode: int
    stdout: bytes
    stderr: bytes

    @property
    def out(self) -> str:
        return self.stdout.decode(errors="replace")

    @property
    def err(self) -> str:
        return self.stderr.decode(errors="replace")


async def run(
    *argv: str, cwd: Path | None = None, env: dict[str, str] | None = None, timeout: float | None = None,
) -> Completed:
    """Run `argv` to completion and capture its output. `env` is added to this process's environment.

    Raises CommandTimeout (after killing the program) when it runs past `timeout` seconds, and
    FileNotFoundError when the program is not installed.
    """
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={**os.environ, **env} if env else None,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise CommandTimeout(f"{Path(argv[0]).name} {' '.join(argv[1:3])} timed out after {timeout:g}s") from None
    return Completed(proc.returncode, stdout, stderr)
