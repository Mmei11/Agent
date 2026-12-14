"""共享附件内容抽取器：支持 PDF 文本提取（pypdf）与图片视觉识别（DashScope VL）。"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
from pathlib import Path

from backend.app.files.store import get_record
from backend.app.llm.client import get_client


@dataclass(frozen=True)
class ExtractedDocument:
    """单个附件抽取结果。"""

    file_id: str
    filename: str
    kind: str  # image / pdf
    text: str
    confidence: float
    error: str = ""


def _vl_model() -> str:
    return os.getenv("DASHSCOPE_VL_MODEL", "qwen3-vl-plus")


def _extract_pdf_text(path: Path) -> tuple[str, float, str]:
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
        joined = "\n\n".join(p for p in pages if p)
        if not joined.strip():
            return "", 0.0, "PDF 未提取到可读文字（可能是纯扫描件）"
        return joined, 0.92, ""
    except Exception as exc:
        return "", 0.0, f"PDF 解析失败：{exc}"


def _extract_image_text(path: Path, mime: str, prompt: str) -> tuple[str, float, str]:
    if os.getenv("USE_MODEL", "0") != "1":
        return "", 0.0, "当前未启用多模态视觉识别（USE_MODEL=0）"

    raw = path.read_bytes()
    if len(raw) < 100:
        return "", 0.0, "图片尺寸或内容过小，无法识别文字"

    b64 = base64.b64encode(raw).decode("ascii")
    data_uri = f"data:{mime or 'image/png'};base64,{b64}"
    try:
        client = get_client()
        resp = client.chat.completions.create(
            model=_vl_model(),
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_uri}},
                    ],
                }
            ],
            max_tokens=1200,
            temperature=0.0,
            timeout=30.0,
        )
        text = (resp.choices[0].message.content or "").strip()
        if not text or "无法识别" in text[:20] or "无文字" == text:
            return "", 0.2, "图片未识别出清晰有效文字，建议重新拍摄正面清晰照片"
        return text, 0.88, ""
    except Exception:
        # 上游错误可能包含请求或凭据片段，不能回传给浏览器。
        return "", 0.0, "视觉识别调用失败，请稍后重试"


def _extract_single(att: dict, image_prompt: str) -> ExtractedDocument:
    file_id = str(att.get("file_id") or "")
    filename = str(att.get("filename") or att.get("kind") or "文件")
    kind = str(att.get("kind") or "image")

    record = get_record(file_id) if file_id else None
    if record is None:
        return ExtractedDocument(
            file_id=file_id,
            filename=filename,
            kind=kind,
            text="",
            confidence=0.0,
            error="未找到上传文件或文件已过期",
        )

    path = Path(record.path)
    if not path.exists():
        return ExtractedDocument(
            file_id=file_id,
            filename=record.filename,
            kind=record.kind,
            text="",
            confidence=0.0,
            error="上传文件已不存在",
        )

    if record.kind == "pdf":
        text, conf, err = _extract_pdf_text(path)
    else:
        text, conf, err = _extract_image_text(path, record.mime, image_prompt)

    return ExtractedDocument(
        file_id=file_id,
        filename=record.filename,
        kind=record.kind,
        text=text,
        confidence=conf,
        error=err,
    )


def extract_attachments(
    attachments: list[dict],
    *,
    image_prompt: str,
) -> list[ExtractedDocument]:
    """按附件列表抽取可读文本（多文件并发抽取，单文件异常不抛出）。"""
    items = list(attachments or [])
    if len(items) <= 1 or os.getenv("SERIAL_ATTACHMENTS") == "1":
        return [_extract_single(att, image_prompt) for att in items]
    with ThreadPoolExecutor(max_workers=min(4, len(items))) as pool:
        return list(pool.map(lambda att: _extract_single(att, image_prompt), items))


def extract_attachment_context(
    attachments: list[dict],
    *,
    image_prompt: str,
    max_chars_per_doc: int = 1800,
) -> str:
    """将附件抽取结果格式化为可供问答/检索使用的上下文文本。"""
    if not attachments:
        return ""
    docs = extract_attachments(list(attachments), image_prompt=image_prompt)
    parts: list[str] = []
    for doc in docs:
        if doc.text:
            snippet = doc.text.strip()[:max_chars_per_doc]
            parts.append(f"[附件：{doc.filename}（{doc.kind}）]\n{snippet}")
        elif doc.error:
            parts.append(f"[附件：{doc.filename}（{doc.kind}）：{doc.error}]")
    return "\n\n".join(parts)
