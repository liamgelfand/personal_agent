"""HTTP and WebSocket routes, one module per area. server.py puts them together into the app."""

from fastapi import HTTPException


def not_found(what: str):
    raise HTTPException(404, f"{what} not found")
