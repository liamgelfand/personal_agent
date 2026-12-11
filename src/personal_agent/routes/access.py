"""Sign-in, account and usage, links and notifications, and the agents' approval rules."""

from __future__ import annotations

import json
import os
import shutil
import time
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from .. import launcher, procs, remote, services
from ..runner import LIMIT_ESTIMATE_DAYS
from ..security import from_this_computer

AUTH_STATUS_TIMEOUT_S = 15

router = APIRouter()


# sign-in (remote access)

class Login(BaseModel):
    token: str


@router.get("/login", response_class=HTMLResponse)
def login_page() -> str:
    return remote.LOGIN_PAGE


@router.post("/api/login")
def login(body: Login, request: Request) -> JSONResponse:
    enabled = services.config.remote.enabled
    if enabled and not remote.valid(body.token):
        raise HTTPException(401, "invalid token")
    response = JSONResponse({"ok": True})
    if enabled:
        response.set_cookie(
            remote.COOKIE, body.token, max_age=30 * 86400, httponly=True, samesite="strict",
            secure=request.url.scheme == "https",
        )
    return response


@router.get("/api/remote")
def remote_info(request: Request) -> dict:
    config = services.config
    info = {
        "enabled": config.remote.enabled,
        "port": config.port,
        "urls": [f"http://{ip}:{config.port}" for ip in remote.addresses()] if config.remote.enabled else [],
        "ntfy": services.notifier.enabled,
    }
    if config.remote.enabled and from_this_computer(request.client.host if request.client else None, request.headers):
        info["token"] = remote.token()  # only shown on this computer
    return info


# links and notifications

class OpenUrl(BaseModel):
    url: str


def web_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)


@router.post("/api/open-url")
def open_url(body: OpenUrl, request: Request) -> dict:
    """Open a link from the app in the default browser, so the app window itself never navigates away."""
    if not web_url(body.url):
        raise HTTPException(400, "only http and https links can be opened")
    if not from_this_computer(request.client.host if request.client else None, request.headers):
        raise HTTPException(403, "links open on this computer only; open it on your device instead")
    launcher.open_in_browser(body.url)
    return {"ok": True}


@router.post("/api/notify/test")
async def test_notification() -> dict:
    if not services.notifier.enabled:
        raise HTTPException(400, "set notifications.ntfy_topic in config.yaml first")
    await services.notifier.send("Personal Agent", "Test notification. Phone alerts are working.")
    return {"ok": True}


# repos, account & usage

@router.get("/api/repos")
def list_repos() -> list[dict]:
    return [{"name": r.name, "path": str(r.path), "github": r.github} for r in services.config.repos]


@router.get("/api/auth")
async def auth_status() -> dict:
    """Which account agent runs bill to, as reported by Claude Code itself."""
    status: dict = {"billing": services.config.billing}
    claude = shutil.which("claude")
    if not claude:
        return {**status, "error": "claude CLI not found on PATH"}
    try:
        result = await procs.run(claude, "auth", "status", timeout=AUTH_STATUS_TIMEOUT_S)
    except procs.CommandTimeout as exc:
        return {**status, "error": str(exc)}
    try:
        info = json.loads(result.stdout)
    except ValueError:
        return {**status, "error": result.out.strip()[:200]}
    keep = ("loggedIn", "authMethod", "subscriptionType", "email", "orgName")
    return {**status, **{k: info.get(k) for k in keep},
            "api_key_in_env": any(os.environ.get(v) for v in services.API_CREDENTIAL_VARS)}


USAGE_PERIODS = {"5h": 5 * 3600, "24h": 86400, "7d": 7 * 86400}


def _run_label(kind: str, ref: str | None) -> tuple[str, str | None]:
    """A readable name for what a run belonged to, and the task it belongs to if any."""
    store = services.store
    if kind == "review" and ref and "@" in ref:
        task = store.task(ref.split("@", 1)[1])
        return (f"Review: {task['title']}" if task else f"Review of {ref}"), task["id"] if task else None
    if kind == "review":
        return f"Review of {ref}", None
    if kind in ("task", "judge") and ref and (task := store.task(ref)):
        return task["title"], task["id"]
    if ref and (conv := store.conversation(ref)):
        return conv["title"], None
    return f"{kind} {ref or ''}".strip(), None


@router.get("/api/usage")
def usage() -> dict:
    """What the agent's runs used: totals, by kind, by model and the biggest users, per period.

    Costs are API-equivalent dollars (what the same tokens would cost on the API); on a plan they
    are a measure of how much of its limits a run used, not a bill.
    """
    now = time.time()
    store = services.store
    periods = {}
    for name, seconds in USAGE_PERIODS.items():
        since = now - seconds
        top = []
        for row in store.usage_groups(since, "ref")[:12]:
            label, task_id = _run_label(row["kind"], row["key"])
            top.append({**row, "label": label, "task_id": task_id})
        periods[name] = {
            "total": store.usage_total(since),
            "by_kind": store.usage_groups(since, "kind"),
            "by_model": store.usage_groups(since, "model"),
            "top": top,
        }
    history = store.db.execute(
        "SELECT ts, utilization, resets_at FROM limit_readings WHERE window = 'five_hour' AND ts >= ? ORDER BY ts",
        (now - 86400,),
    ).fetchall()
    return {
        "windows": services.bus.rate_limits,
        "limit_per_dollar": store.limit_per_dollar(now - LIMIT_ESTIMATE_DAYS * 86400),
        "periods": periods,
        "history": [dict(r) for r in history],
    }


@router.get("/api/usage/tasks")
def task_usage() -> dict:
    """Usage per task (its implementer runs and its reviews), with an estimate of its share of the
    5-hour limit from how much of the limit a dollar of usage has used up lately."""
    per_dollar = services.store.limit_per_dollar(time.time() - LIMIT_ESTIMATE_DAYS * 86400)
    return {
        task_id: {**u, "limit_share": u["cost_usd"] * per_dollar if per_dollar else None}
        for task_id, u in services.store.task_usage().items()
    }


# approval rules: kinds of calls the user chose to always allow

def approval_rules_info() -> dict:
    return {"auto_approve": services.config.auto_approve, "rules": services.store.approval_rules()}


async def remember_approval(reason: str) -> None:
    services.store.add_approval_rule(reason)
    services.bus.allow_waiting(reason)  # other agents already waiting on the same kind of call go ahead too
    await services.bus.publish({"type": "approval_rules", **approval_rules_info()})


@router.get("/api/approval-rules")
def list_approval_rules() -> dict:
    return approval_rules_info()


@router.delete("/api/approval-rules")
async def delete_approval_rule(reason: str) -> dict:
    services.store.remove_approval_rule(reason)
    info = approval_rules_info()
    await services.bus.publish({"type": "approval_rules", **info})
    return info
