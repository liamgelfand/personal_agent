"""Images attached to chat messages: validated, kept in data/attachments, sent to Claude inline."""

from __future__ import annotations

import base64
import binascii
import json
import re
import uuid
from pathlib import Path
from typing import Any

from .config import DATA_DIR
from .store import Store

ATTACHMENTS_DIR = DATA_DIR / "attachments"
MAX_IMAGES = 5  # per message
MAX_IMAGE_BYTES = 5_000_000  # the API's limit for one image
# The image types Claude reads, by the bytes each file must start with.
IMAGE_TYPES = {
    "image/png": ("png", (b"\x89PNG\r\n\x1a\n",)),
    "image/jpeg": ("jpg", (b"\xff\xd8\xff",)),
    "image/gif": ("gif", (b"GIF87a", b"GIF89a")),
    "image/webp": ("webp", (b"RIFF",)),
}
MEDIA_TYPES = {ext: media_type for media_type, (ext, _) in IMAGE_TYPES.items()}
_ID = re.compile(r"^[0-9a-f]{32}\.(png|jpg|gif|webp)$")


class AttachmentError(ValueError):
    pass


def save(images: list[dict[str, Any]]) -> list[str]:
    """Store images sent from the browser ({media_type, data: base64}); returns their ids.

    Everything is checked before anything is written, so a bad image stores none of them.
    """
    if len(images) > MAX_IMAGES:
        raise AttachmentError(f"at most {MAX_IMAGES} images per message")
    decoded = []
    for image in images:
        media_type = str(image.get("media_type", ""))
        if media_type not in IMAGE_TYPES:
            raise AttachmentError(f"unsupported image type {media_type!r}: use PNG, JPEG, GIF or WebP")
        try:
            data = base64.b64decode(str(image.get("data", "")), validate=True)
        except (binascii.Error, ValueError):
            raise AttachmentError("an image is not valid base64") from None
        ext, signatures = IMAGE_TYPES[media_type]
        if not data.startswith(signatures):
            raise AttachmentError(f"an image is not a real {ext.upper()} file")
        if len(data) > MAX_IMAGE_BYTES:
            raise AttachmentError(f"an image is over {MAX_IMAGE_BYTES // 1_000_000} MB")
        decoded.append((ext, data))
    ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
    ids = []
    for ext, data in decoded:
        attachment_id = f"{uuid.uuid4().hex}.{ext}"
        (ATTACHMENTS_DIR / attachment_id).write_bytes(data)
        ids.append(attachment_id)
    return ids


def path(attachment_id: str) -> Path:
    """The stored file for an id; ids are checked strictly, so one can never name another path."""
    if not _ID.match(attachment_id):
        raise AttachmentError("not an attachment id")
    return ATTACHMENTS_DIR / attachment_id


def content_block(attachment_id: str) -> dict[str, Any]:
    """The image as a Messages API content block."""
    data = base64.b64encode(path(attachment_id).read_bytes()).decode()
    media_type = MEDIA_TYPES[attachment_id.rsplit(".", 1)[1]]
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}


def delete(attachment_ids: list[str]) -> None:
    for attachment_id in attachment_ids:
        path(attachment_id).unlink(missing_ok=True)


def prune(store: Store) -> None:
    """Delete stored images no message refers to any more (deleted chats, edited messages)."""
    if not ATTACHMENTS_DIR.is_dir():
        return
    rows = store.db.execute("SELECT payload FROM events WHERE payload LIKE '%\"images\"%'")
    used = {i for row in rows for i in json.loads(row["payload"]).get("images") or []}
    for file in ATTACHMENTS_DIR.iterdir():
        if file.name not in used:
            file.unlink(missing_ok=True)
