"""四入口 Phase 1：上传文件的最小存储与校验。

只接受 JPEG/PNG/PDF，按 magic bytes 判断真实类型；文件绑定 owner_key
（登录用户 id，或游客会话 id），默认 24 小时过期。二进制不进 checkpoint。
"""

from __future__ import annotations

import os
import sqlite3
import uuid
from collections import OrderedDict
from threading import Lock
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend.app.config import load_env_file

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_PDF_BYTES = 20 * 1024 * 1024
DEFAULT_TTL_HOURS = 24
MAX_IMAGES = 5
MAX_PDFS = 1

PURPOSES = {"report", "drug", "health_qa", "deep_search"}

MAGIC = (
    (b"\xff\xd8\xff", "image", "image/jpeg", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", "image", "image/png", ".png"),
    (b"%PDF-", "pdf", "application/pdf", ".pdf"),
)


@dataclass(frozen=True)
class FileRecord:
    id: str
    owner_key: str
    session_id: str
    purpose: str
    kind: str  # image / pdf
    mime: str
    size: int
    filename: str
    path: str
    created_at: str
    expires_at: str

    def public(self) -> dict:
        return {
            "file_id": self.id,
            "kind": self.kind,
            "mime": self.mime,
            "size": self.size,
            "filename": self.filename,
            "purpose": self.purpose,
            "expires_at": self.expires_at,
        }


# 仅在内存中复用已脱敏的识读文字。键含所有者、文件、模型及识读参数，不缓存图片。
_READINGS: OrderedDict[tuple, tuple[str, str]] = OrderedDict()
_READING_LOCK = Lock()


def get_readings(record: FileRecord, model: str, pages: list[int]) -> dict[int, tuple[str, str]]:
    readings = {}
    with _READING_LOCK:
        for page in pages:
            key = (record.id, record.owner_key, record.expires_at, model, page)
            if key in _READINGS:
                _READINGS.move_to_end(key)
                readings[page] = _READINGS[key]
    return readings


def save_readings(file_id: str, model: str, readings: dict[int, tuple[str, str]]) -> None:
    """模型返回时重新确认文件仍然存在，缓存只接受校验过的脱敏结果。"""
    record = get_record(file_id)
    if record is None:
        return
    with _READING_LOCK:
        for page, reading in readings.items():
            if any(reading):
                key = (record.id, record.owner_key, record.expires_at, model, page)
                _READINGS[key] = reading
                _READINGS.move_to_end(key)
        while len(_READINGS) > 128:
            _READINGS.popitem(last=False)


def _forget_readings(file_ids: set[str]) -> None:
    with _READING_LOCK:
        for key in list(_READINGS):
            if key[0] in file_ids:
                del _READINGS[key]


class UploadError(ValueError):
    """文件校验失败；message 可以直接给用户看。"""


def attachment_error(kinds: list[str]) -> str | None:
    """API 与图共用每轮附件规则。图片与 PDF 的配额分别计算。"""
    if any(kind not in {"image", "pdf"} for kind in kinds):
        return "只支持图片或 PDF"
    if kinds.count("image") > MAX_IMAGES:
        return f"图片最多 {MAX_IMAGES} 张"
    if kinds.count("pdf") > MAX_PDFS:
        return f"PDF 最多 {MAX_PDFS} 份"
    return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat()


def upload_dir() -> Path:
    load_env_file()
    return Path(os.getenv("UPLOAD_DIR") or "data/uploads")


def db_path() -> Path:
    load_env_file()
    return Path(os.getenv("UPLOAD_DB_PATH") or "data/uploads.sqlite")


def _connect() -> sqlite3.Connection:
    upload_dir().mkdir(parents=True, exist_ok=True)
    db_path().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS uploads (
            id TEXT PRIMARY KEY,
            owner_key TEXT NOT NULL,
            session_id TEXT NOT NULL,
            purpose TEXT NOT NULL,
            kind TEXT NOT NULL,
            mime TEXT NOT NULL,
            size INTEGER NOT NULL,
            filename TEXT NOT NULL,
            path TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_uploads_owner ON uploads(owner_key, session_id)"
    )
    conn.commit()
    return conn


def sniff(data: bytes) -> tuple[str, str, str]:
    """返回（kind, mime, ext）；不信任客户端给的 content-type。"""
    for prefix, kind, mime, ext in MAGIC:
        if data.startswith(prefix):
            return kind, mime, ext
    raise UploadError("只支持 JPG、PNG 图片或 PDF 文件")


def save_upload(
    *,
    data: bytes,
    filename: str,
    session_id: str,
    owner_key: str,
    purpose: str,
    ttl_hours: int = DEFAULT_TTL_HOURS,
) -> FileRecord:
    if purpose not in PURPOSES:
        raise UploadError("不支持的上传用途")
    if not data:
        raise UploadError("文件为空")
    kind, mime, ext = sniff(data)
    limit = MAX_PDF_BYTES if kind == "pdf" else MAX_IMAGE_BYTES
    if len(data) > limit:
        raise UploadError(f"文件超过 {limit // (1024 * 1024)}MB 限制")

    file_id = uuid.uuid4().hex
    target = upload_dir() / f"{file_id}{ext}"
    target.write_bytes(data)

    now = _now()
    record = FileRecord(
        id=file_id,
        owner_key=owner_key,
        session_id=session_id,
        purpose=purpose,
        kind=kind,
        mime=mime,
        size=len(data),
        filename=(filename or f"upload{ext}")[:120],
        path=str(target),
        created_at=_iso(now),
        expires_at=_iso(now + timedelta(hours=ttl_hours)),
    )
    conn = _connect()
    try:
        conn.execute(
            """
            INSERT INTO uploads
            (id, owner_key, session_id, purpose, kind, mime, size, filename, path, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record.id,
                record.owner_key,
                record.session_id,
                record.purpose,
                record.kind,
                record.mime,
                record.size,
                record.filename,
                record.path,
                record.created_at,
                record.expires_at,
            ),
        )
        conn.commit()
    except Exception:
        target.unlink(missing_ok=True)
        raise
    finally:
        conn.close()
    return record


def _row(row: sqlite3.Row) -> FileRecord:
    return FileRecord(
        id=row["id"],
        owner_key=row["owner_key"],
        session_id=row["session_id"],
        purpose=row["purpose"],
        kind=row["kind"],
        mime=row["mime"],
        size=row["size"],
        filename=row["filename"],
        path=row["path"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
    )


def get_record(file_id: str) -> FileRecord | None:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM uploads WHERE id = ?", (file_id,)).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    record = _row(row)
    if datetime.fromisoformat(record.expires_at) <= _now():
        delete_record(file_id)
        return None
    return record


def delete_record(file_id: str) -> None:
    conn = _connect()
    try:
        row = conn.execute("SELECT path FROM uploads WHERE id = ?", (file_id,)).fetchone()
        conn.execute("DELETE FROM uploads WHERE id = ?", (file_id,))
        conn.commit()
    finally:
        conn.close()
    _forget_readings({file_id})
    if row is not None:
        Path(row["path"]).unlink(missing_ok=True)


def delete_for_owner(owner_key: str) -> None:
    """注销工作区时清除其所有附件，包括上传后尚未发送的文件。"""
    if not db_path().is_file():
        return
    conn = _connect()
    try:
        rows = conn.execute("SELECT id, path FROM uploads WHERE owner_key = ?", (owner_key,)).fetchall()
        conn.execute("DELETE FROM uploads WHERE owner_key = ?", (owner_key,))
        conn.commit()
    finally:
        conn.close()
    _forget_readings({row["id"] for row in rows})
    for row in rows:
        Path(row["path"]).unlink(missing_ok=True)


def cleanup_expired() -> int:
    """删除过期文件；上传时顺手调用，避免本地目录无限增长。"""
    conn = _connect()
    try:
        rows = conn.execute(
            "SELECT id, path FROM uploads WHERE expires_at <= ?", (_iso(_now()),)
        ).fetchall()
        for row in rows:
            conn.execute("DELETE FROM uploads WHERE id = ?", (row["id"],))
            Path(row["path"]).unlink(missing_ok=True)
        conn.commit()
        _forget_readings({row["id"] for row in rows})
        return len(rows)
    finally:
        conn.close()


def reset_store() -> None:
    """测试用：清空表与目录。"""
    conn = _connect()
    try:
        conn.execute("DELETE FROM uploads")
        conn.commit()
    finally:
        conn.close()
    with _READING_LOCK:
        _READINGS.clear()
    for path in upload_dir().glob("*"):
        if path.is_file():
            path.unlink(missing_ok=True)
