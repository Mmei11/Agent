"""读取附件的文字和画面信息，保留文件类型与实际识读结果。"""

from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from io import BytesIO
from pathlib import Path
from threading import Lock

from backend.app.files.store import get_readings, get_record
from backend.app.observability.redact import redact_text

MAX_PDF_TEXT_PAGES = 24
MAX_PDF_SCAN_PAGES = 3
MAX_EXTRACTED_CHARS = 12000
DOCUMENT_CONTEXT_CHARS = 4000
_MAX_IMAGE_EDGE = 1800
_MAX_IMAGE_PIXELS = 24_000_000
_PDF_RENDER_LOCK = Lock()


def vision_model() -> str:
    return os.getenv("DASHSCOPE_VL_MODEL", "qwen3.8-flash")


@dataclass(frozen=True)
class ExtractedDocument:
    file_id: str
    filename: str
    kind: str
    text: str
    confidence: float
    error: str = ""
    category: str = "unknown"
    description: str = ""
    note: str = ""
    # 仅在入口内使用。图片页码为 0，PDF 页码从 1 开始。
    visuals: dict[int, bytes] = field(default_factory=dict, repr=False)
    native_pages: dict[int, str] = field(default_factory=dict, repr=False)
    readings: dict[int, tuple[str, str]] = field(default_factory=dict, repr=False)

    def without_sources(self) -> ExtractedDocument:
        return replace(self, visuals={}, native_pages={}, readings={})

    @property
    def readable(self) -> bool:
        return bool(self.text or self.description)

    @property
    def content_category(self) -> str:
        if not self.readable:
            return "unknown"
        return self.category


def _jpeg_bytes(image) -> bytes:
    with image.convert("RGB") as rgb, BytesIO() as buffer:
        rgb.save(buffer, format="JPEG", quality=92)
        return buffer.getvalue()


def _image_from_file(path: Path) -> bytes:
    from PIL import Image, ImageOps

    with Image.open(path) as image:
        if image.format == "JPEG":
            image.draft("RGB", (_MAX_IMAGE_EDGE, _MAX_IMAGE_EDGE))
        if image.width * image.height > _MAX_IMAGE_PIXELS:
            raise ValueError("图片像素尺寸过大")
        with ImageOps.exif_transpose(image) as oriented:
            oriented.thumbnail((_MAX_IMAGE_EDGE, _MAX_IMAGE_EDGE))
            return _jpeg_bytes(oriented)


def _render_pdf_pages(path: Path, page_indexes: list[int]) -> list[bytes]:
    import pypdfium2 as pdfium

    images: list[bytes] = []
    # PDFium 对文档和渲染操作要求进程内串行。
    with _PDF_RENDER_LOCK, pdfium.PdfDocument(path) as document:
        for index in page_indexes:
            page = document[index]
            try:
                scale = min(2.0, _MAX_IMAGE_EDGE / max(page.get_size()))
                bitmap = page.render(scale=scale)
                try:
                    with bitmap.to_pil() as image:
                        images.append(_jpeg_bytes(image))
                finally:
                    bitmap.close()
            finally:
                page.close()
    return images


def _requested_pages(question: str) -> set[int]:
    numbers = {str(i): i for i in range(1, MAX_PDF_TEXT_PAGES + 1)}
    digits = "〇一二三四五六七八九"
    for i in range(1, MAX_PDF_TEXT_PAGES + 1):
        tens, units = divmod(i, 10)
        name = (("" if tens == 1 else digits[tens]) + "十" if tens else "")
        numbers[name + (digits[units] if units else "")] = i
    matches = re.findall(r"第\s*([0-9一二三四五六七八九十]+)\s*页", question)
    return {numbers[value] for value in matches if value in numbers}


def _page_window(pages: dict[int, str], requested: set[int]) -> tuple[dict[int, str], bool]:
    """先给每页留空间，再把较短页面节省的预算分给其余页面。"""
    if not pages:
        return {}, False
    labels = {i: f"【第{i}页】\n" for i in pages}
    budget = DOCUMENT_CONTEXT_CHARS - sum(map(len, labels.values())) - 2 * (len(pages) - 1)
    sizes = {i: 0 for i in pages}
    priority = requested.intersection(pages)
    if priority:
        share = budget * 3 // 4 // len(priority)
        for i in priority:
            sizes[i] = min(len(pages[i]), share)
            budget -= sizes[i]
    remaining = sorted(pages, key=lambda i: len(pages[i]) - sizes[i])
    for offset, i in enumerate(remaining):
        extra = min(len(pages[i]) - sizes[i], budget // (len(pages) - offset))
        sizes[i] += extra
        budget -= extra
    window = {i: pages[i][:sizes[i]] for i in sorted(pages)}
    return window, window != pages


def with_readings(
    doc: ExtractedDocument, readings: dict[int, tuple[str, str]], question: str,
) -> ExtractedDocument:
    """把已校验的页级识读结果按原页序合回文字层，画面描述始终独立。"""
    note = doc.note
    if doc.kind == "pdf":
        pages = dict(doc.native_pages)
        pages.update({p: text for p, (text, _) in readings.items() if text})
        window, truncated = _page_window(pages, _requested_pages(question))
        text = "\n\n".join(f"【第{page}页】\n{excerpt}" for page, excerpt in window.items())
        if not doc.text:
            # 只允许引用首次发给模型的文字层，不能从截断区域猜出原文。
            doc = replace(doc, native_pages={p: window[p] for p in doc.native_pages})
        if truncated and "较长页面" not in note:
            note = "；".join(filter(None, [note, "较长页面仅节选部分文字，可指定页码追问"]))
        description = "\n".join(
            f"第{p}页：{desc[:300]}" for p, (_, desc) in sorted(readings.items()) if desc
        )
    else:
        text, description = readings.get(0, ("", ""))
    return replace(
        doc, text=text, description=description, note=note, readings=readings,
        confidence=0.88 if text or description else 0.0,
    )


def _prepare_pdf(doc: ExtractedDocument, path: Path, question: str) -> ExtractedDocument:
    from pypdf import PdfReader

    pages: dict[int, str] = {}
    scanned: list[int] = []
    requested = _requested_pages(question)
    try:
        with path.open("rb") as pdf:
            reader = PdfReader(pdf)
            if reader.is_encrypted and not reader.decrypt(""):
                return replace(doc, error="PDF 需要密码，请上传解密后的副本。")
            page_count = len(reader.pages)
            for i, page in enumerate(reader.pages[:MAX_PDF_TEXT_PAGES], start=1):
                try:
                    text = (page.extract_text() or "").strip()
                except Exception:
                    text = ""
                if text:
                    pages[i] = redact_text(text[:MAX_EXTRACTED_CHARS])
                else:
                    scanned.append(i)
    except Exception:
        return replace(doc, error="PDF 无法打开，请检查文件是否损坏。")

    notes = []
    visuals = {}
    if page_count > MAX_PDF_TEXT_PAGES:
        notes.append(f"本次仅读取前 {MAX_PDF_TEXT_PAGES} 页")
    if scanned and os.getenv("USE_MODEL", "0") == "1":
        selected = sorted(scanned, key=lambda i: i not in requested)[:MAX_PDF_SCAN_PAGES]
        for page_number in sorted(selected):
            try:
                visuals[page_number] = _render_pdf_pages(path, [page_number - 1])[0]
            except Exception:
                notes.append(f"第 {page_number} 页渲染失败")
        if len(scanned) > len(selected):
            notes.append("扫描页仅处理第 " + "、".join(str(i) for i in sorted(selected)) + " 页")
    elif scanned:
        notes.append("仅提取了带文字层的页面")

    if not pages and not visuals:
        error = "PDF 暂未读到可用内容，请检查是否为空白或上传清晰版本。"
        if scanned and os.getenv("USE_MODEL", "0") != "1":
            error = "PDF 未找到文字层，当前未启用扫描识别。"
        return replace(doc, error=error)
    return replace(doc, native_pages=pages, visuals=visuals, note="；".join(notes))


def _extract_single(att: dict, question: str) -> ExtractedDocument:
    file_id = str(att.get("file_id") or "")
    record = get_record(file_id) if file_id else None
    if record is None:
        return ExtractedDocument(
            file_id, redact_text(str(att.get("filename") or "文件")), str(att.get("kind") or "image"),
            "", 0.0, "附件已过期或不存在。",
        )
    doc = ExtractedDocument(file_id, redact_text(record.filename), record.kind, "", 0.0)
    path = Path(record.path)
    if not path.is_file():
        return replace(doc, error="上传文件已不存在。")
    if doc.kind == "pdf":
        doc = _prepare_pdf(doc, path, question)
    elif os.getenv("USE_MODEL", "0") != "1":
        return replace(doc, error="当前未启用视觉识读，请粘贴图片文字或描述画面。")
    else:
        try:
            doc = replace(doc, visuals={0: _image_from_file(path)})
        except Exception:
            return replace(doc, error="图片无法打开或尺寸过大，请上传清晰的 JPG 或 PNG。")
    readings = get_readings(record, vision_model(), list(doc.visuals))
    return with_readings(doc, readings, question)


def extract_attachments(attachments: list[dict], *, question: str = "") -> list[ExtractedDocument]:
    """只做本地提取、渲染和缓存读取，保持原附件顺序。"""
    if len(attachments) <= 1 or os.getenv("SERIAL_ATTACHMENTS") == "1":
        return [_extract_single(att, question) for att in attachments]
    with ThreadPoolExecutor(max_workers=min(3, len(attachments))) as pool:
        return list(pool.map(lambda att: _extract_single(att, question), attachments))


def format_attachment_context(
    documents: list[ExtractedDocument], *, max_chars_per_doc: int = 2400
) -> str:
    return "\n\n".join(
        f"文件：{doc.filename}\n"
        + "\n".join(filter(None, (doc.description, doc.text[:max_chars_per_doc])))
        for doc in documents
        if doc.readable
    )
