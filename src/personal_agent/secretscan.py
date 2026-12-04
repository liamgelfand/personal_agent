"""Looks for credentials in the lines a task adds, before the finish step pushes them anywhere.

Only well-known token formats and private keys: specific enough that a hit is almost always real,
so a finding stops the push rather than being one more warning to skim past.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from . import gitops

PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP |ENCRYPTED )?PRIVATE KEY(?: BLOCK)?-----")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})\b")),
    ("Anthropic API key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("OpenAI API key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{40,}")),
    ("Slack token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Stripe secret key", re.compile(r"\b[sr]k_live_[0-9A-Za-z]{24,}\b")),
]
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class Leak:
    path: str
    line: int
    kind: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line} ({self.kind})"


def find_leaks(diff: str) -> list[Leak]:
    """Credentials on the added lines of a unified diff, with the file and line they would land on."""
    leaks: list[Leak] = []
    path, line = "", 0
    for text in diff.splitlines():
        if text.startswith("+++ "):
            path = text[6:] if text.startswith("+++ b/") else text[4:]
        elif match := _HUNK.match(text):
            line = int(match[1])
        elif text.startswith("+"):
            leaks += [Leak(path, line, kind) for kind, pattern in PATTERNS if pattern.search(text)]
            line += 1
        elif text.startswith(" "):
            line += 1
    return leaks


async def staged_leaks(root: Path, base: str) -> list[Leak]:
    """Credentials the index adds since `base`: the task's commits and its staged changes together."""
    diff = await gitops.git(root, "diff", "--cached", "--no-color", "--no-ext-diff", "--unified=0", base)
    return find_leaks(diff)
