"""Files attached to chat messages: validated, kept in data/attachments, sent to Claude inline.

Images go as image blocks; PDFs and text files (code, markdown, CSV, logs...) go as document blocks.
"""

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
MEDIA_TYPES = {ext: media_type for media_type, (ext, _) in IMAGE_TYPES.items()} | {
    "pdf": "application/pdf", "txt": "text/plain; charset=utf-8",
}
MAX_FILES = 10  # PDFs and text files per message
MAX_PDF_BYTES = 20_000_000  # base64 makes it ~27 MB, under the API's 32 MB request limit
MAX_TEXT_BYTES = 2_000_000
_ID = re.compile(r"^[0-9a-f]{32}\.(png|jpg|gif|webp|pdf|txt)$")


class AttachmentError(ValueError):
    pass


def ids_of(event: dict[str, Any]) -> list[str]:
    """Every attachment id a stored user event refers to."""
    return [*(event.get("images") or []), *(f["id"] for f in event.get("files") or [])]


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


def _decode(upload: dict[str, Any], what: str) -> bytes:
    try:
        return base64.b64decode(str(upload.get("data", "")), validate=True)
    except (binascii.Error, ValueError):
        raise AttachmentError(f"{what} is not valid base64") from None


def _clean_name(name: Any) -> str:
    """A display name only: never used as a path."""
    name = re.sub(r"[\x00-\x1f]", "", str(name or "")).strip().replace("\\", "/").rsplit("/", 1)[-1]
    return name[:200] or "file"


def save_files(files: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Store PDFs and text files sent from the browser ({name, media_type, data: base64}).

    Returns [{id, name}]. As with images, a bad file in the batch stores none of them.
    """
    if len(files) > MAX_FILES:
        raise AttachmentError(f"at most {MAX_FILES} files per message")
    decoded = []
    for file in files:
        name = _clean_name(file.get("name"))
        data = _decode(file, repr(name))
        if str(file.get("media_type")) == "application/pdf" or data.startswith(b"%PDF-"):
            if not data.startswith(b"%PDF-"):
                raise AttachmentError(f"{name!r} is not a real PDF")
            if len(data) > MAX_PDF_BYTES:
                raise AttachmentError(f"{name!r} is over {MAX_PDF_BYTES // 1_000_000} MB")
            decoded.append(("pdf", name, data))
            continue
        if len(data) > MAX_TEXT_BYTES:
            raise AttachmentError(f"{name!r} is over {MAX_TEXT_BYTES // 1_000_000} MB")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = None
        if text is None or "\x00" in text:
            raise AttachmentError(f"{name!r} is not a text file: attach images, PDFs or text files")
        decoded.append(("txt", name, text.encode()))
    ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
    saved = []
    for ext, name, data in decoded:
        attachment_id = f"{uuid.uuid4().hex}.{ext}"
        (ATTACHMENTS_DIR / attachment_id).write_bytes(data)
        saved.append({"id": attachment_id, "name": name})
    return saved


def path(attachment_id: str) -> Path:
    """The stored file for an id; ids are checked strictly, so one can never name another path."""
    if not _ID.match(attachment_id):
        raise AttachmentError("not an attachment id")
    return ATTACHMENTS_DIR / attachment_id


def content_block(attachment_id: str, name: str | None = None) -> dict[str, Any]:
    """The attachment as a Messages API content block: an image, or a document for PDFs and text."""
    ext = attachment_id.rsplit(".", 1)[1]
    if ext == "txt":
        text = path(attachment_id).read_text(encoding="utf-8")
        return {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": text},
                "title": name or "file"}
    data = base64.b64encode(path(attachment_id).read_bytes()).decode()
    if ext == "pdf":
        return {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": data},
                "title": name or "file.pdf"}
    media_type = MEDIA_TYPES[attachment_id.rsplit(".", 1)[1]]
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}


def delete(attachment_ids: list[str]) -> None:
    for attachment_id in attachment_ids:
        path(attachment_id).unlink(missing_ok=True)


def prune(store: Store) -> None:
    """Delete stored attachments no message refers to any more (deleted chats, edited messages)."""
    if not ATTACHMENTS_DIR.is_dir():
        return
    rows = store.db.execute(
        "SELECT payload FROM events WHERE payload LIKE '%\"images\"%' OR payload LIKE '%\"files\"%'"
    )
    used = set()
    for row in rows:
        payload = json.loads(row["payload"])
        used.update(payload.get("images") or [])
        used.update(f["id"] for f in payload.get("files") or [] if isinstance(f, dict) and "id" in f)
    for file in ATTACHMENTS_DIR.iterdir():
        if file.name not in used:
            file.unlink(missing_ok=True)
