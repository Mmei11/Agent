"""外部文档（Markdown / PDF / Word .docx）解析、切片与知识库入库工具。

支持将本地权威科普或医学指南文档切分为符合 KnowledgeEntry 规范的条目，
幂等写入 entries.jsonl，并可选同步写入 pgvector 向量库。

命令行用法示例：
    uv run python -m backend.app.knowledge.ingest docs/guides/ --source-id src-nhc-guide-2025
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Literal

from backend.app.knowledge.indexer import build_index
from backend.app.knowledge.keywords import extract_keywords
from backend.app.knowledge.schema import (
    DATA_DIR,
    KnowledgeEntry,
    ScopePayload,
    load_entries,
    load_sources,
    validate_store,
)

SUPPORTED_EXTENSIONS = {".md", ".markdown", ".txt", ".pdf", ".docx"}
DEFAULT_MAX_CHARS = 450
DEFAULT_MIN_CHARS = 25

_HEADING_RE = re.compile(r"^(#{1,6})\s*(.+?)\s*$")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")


@dataclass(frozen=True)
class DocumentSection:
    """从外部文档中提取出的单个语义片段。"""

    title: str
    content: str
    source_file: str
    section_index: int


def _clean_text(text: str) -> str:
    """规范化换行与空白，去除零宽字符。"""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u200b", "")
    lines = [_MULTI_SPACE_RE.sub(" ", line).strip() for line in cleaned.splitlines()]
    joined = "\n".join(lines)
    return _MULTI_NEWLINE_RE.sub("\n\n", joined).strip()


def _split_long_paragraph(text: str, max_chars: int) -> list[str]:
    """按句号/换行将超长段落切分到 max_chars 以内。"""
    text = text.strip()
    if len(text) <= max_chars:
        return [text] if text else []

    sentences = re.split(r"(?<=[。！？；\.\!\?;])\s*|\n+", text)
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        sentence = sentence.strip()
        if not sentence:
            continue
        if not current:
            current = sentence
        elif len(current) + 1 + len(sentence) <= max_chars:
            current = f"{current} {sentence}" if sentence[0].isascii() else f"{current}{sentence}"
        else:
            chunks.append(current)
            current = sentence
    if current:
        chunks.append(current)

    # 兜底：若单个句子仍超过 max_chars，按字符硬切
    final_chunks: list[str] = []
    for chunk in chunks:
        if len(chunk) <= max_chars:
            final_chunks.append(chunk)
        else:
            for start in range(0, len(chunk), max_chars):
                part = chunk[start : start + max_chars].strip()
                if part:
                    final_chunks.append(part)
    return final_chunks


def _chunk_blocks(
    title: str,
    body: str,
    *,
    source_file: str,
    start_index: int,
    max_chars: int,
    min_chars: int,
) -> list[DocumentSection]:
    """将单个章节正文按自然段组合为长度受控的 DocumentSection 列表。"""
    cleaned_body = _clean_text(body)
    if len(cleaned_body) < min_chars:
        return []

    paragraphs = [p.strip() for p in cleaned_body.split("\n\n") if p.strip()]
    buckets: list[str] = []
    current = ""
    for para in paragraphs:
        for piece in _split_long_paragraph(para, max_chars):
            if not current:
                current = piece
            elif len(current) + 1 + len(piece) <= max_chars:
                current = f"{current}\n{piece}"
            else:
                buckets.append(current)
                current = piece
    if current:
        buckets.append(current)

    sections: list[DocumentSection] = []
    for offset, chunk in enumerate(buckets):
        if len(chunk) < min_chars:
            continue
        sec_title = title if len(buckets) == 1 else f"{title}（{offset + 1}）"
        sections.append(
            DocumentSection(
                title=sec_title,
                content=chunk,
                source_file=source_file,
                section_index=start_index + len(sections),
            )
        )
    return sections


def parse_markdown_text(
    text: str,
    *,
    source_name: str,
    default_title: str,
    max_chars: int = DEFAULT_MAX_CHARS,
    min_chars: int = DEFAULT_MIN_CHARS,
) -> list[DocumentSection]:
    """按 Markdown 标题层级切分文本，保留最具体的当前章节标题。"""
    heading_stack: list[tuple[int, str]] = []
    current_lines: list[str] = []
    raw_sections: list[tuple[str, str]] = []

    def flush() -> None:
        body = "\n".join(current_lines).strip()
        if body:
            title = " - ".join(h[1] for h in heading_stack[-2:]) if heading_stack else default_title
            raw_sections.append((title, body))
        current_lines.clear()

    for line in _clean_text(text).splitlines():
        match = _HEADING_RE.match(line)
        if match:
            flush()
            level = len(match.group(1))
            heading_text = match.group(2).strip()
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, heading_text))
        else:
            current_lines.append(line)
    flush()

    sections: list[DocumentSection] = []
    for sec_title, body in raw_sections:
        created = _chunk_blocks(
            sec_title,
            body,
            source_file=source_name,
            start_index=len(sections),
            max_chars=max_chars,
            min_chars=min_chars,
        )
        sections.extend(created)
    return sections


def parse_pdf_file(
    path: Path,
    *,
    default_title: str | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    min_chars: int = DEFAULT_MIN_CHARS,
) -> list[DocumentSection]:
    """从 PDF 文件提取正文并切片。优先使用 pypdf，若安装 PyMuPDF 则自动兜底。"""
    pages_text: list[str] = []
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        for page in reader.pages:
            extracted = page.extract_text() or ""
            if extracted.strip():
                pages_text.append(extracted)
    except ImportError:
        try:
            import fitz  # PyMuPDF

            with fitz.open(str(path)) as doc:
                for page in doc:
                    extracted = page.get_text("text") or ""
                    if extracted.strip():
                        pages_text.append(extracted)
        except ImportError as exc:
            raise RuntimeError(
                "解析 PDF 需要安装 pypdf 或 pymupdf（可运行 uv add pypdf）"
            ) from exc

    full_text = "\n\n".join(pages_text)
    return parse_markdown_text(
        full_text,
        source_name=path.name,
        default_title=default_title or path.stem,
        max_chars=max_chars,
        min_chars=min_chars,
    )


def parse_docx_file(
    path: Path,
    *,
    default_title: str | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    min_chars: int = DEFAULT_MIN_CHARS,
) -> list[DocumentSection]:
    """从 Word (.docx) 文件按标题样式提取段落并切片。"""
    try:
        from docx import Document
    except ImportError as exc:
        raise RuntimeError(
            "解析 .docx 需要安装 python-docx（可运行 uv add python-docx）"
        ) from exc

    doc = Document(str(path))
    md_lines: list[str] = []
    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            md_lines.append("")
            continue
        style_name = (para.style.name if para.style else "") or ""
        heading_match = re.search(r"Heading\s+(\d)", style_name, re.IGNORECASE)
        if heading_match:
            level = min(int(heading_match.group(1)), 6)
            md_lines.append(f"{'#' * level} {text}")
        else:
            md_lines.append(text)

    # 补充提取表格文本，避免指南中的检查/警示对照表被遗漏
    for table in doc.tables:
        for row in table.rows:
            cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
            non_empty = [c for c in cells if c]
            if non_empty:
                md_lines.append(" | ".join(non_empty))

    return parse_markdown_text(
        "\n".join(md_lines),
        source_name=path.name,
        default_title=default_title or path.stem,
        max_chars=max_chars,
        min_chars=min_chars,
    )


def extract_sections(
    path: Path,
    *,
    default_title: str | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    min_chars: int = DEFAULT_MIN_CHARS,
) -> list[DocumentSection]:
    """统一入口：按扩展名解析 .md/.txt/.pdf/.docx 文档并返回切片列表。"""
    ext = path.suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ValueError(f"不支持的文档格式 {ext}，仅支持 {sorted(SUPPORTED_EXTENSIONS)}")

    if ext in {".md", ".markdown", ".txt"}:
        text = path.read_text(encoding="utf-8")
        return parse_markdown_text(
            text,
            source_name=path.name,
            default_title=default_title or path.stem,
            max_chars=max_chars,
            min_chars=min_chars,
        )
    if ext == ".pdf":
        return parse_pdf_file(
            path,
            default_title=default_title,
            max_chars=max_chars,
            min_chars=min_chars,
        )
    return parse_docx_file(
        path,
        default_title=default_title,
        max_chars=max_chars,
        min_chars=min_chars,
    )


def _stable_entry_id(prefix: str, section: DocumentSection) -> str:
    """基于文件与章节位置生成确定性 ID，确保重复导入同一文档时幂等覆盖。"""
    digest = hashlib.sha1(
        f"{section.source_file}:{section.section_index}:{section.title}".encode("utf-8")
    ).hexdigest()[:8]
    safe_prefix = re.sub(r"[^a-zA-Z0-9_-]+", "-", prefix).strip("-").lower() or "doc"
    return f"{safe_prefix}-{section.section_index + 1:03d}-{digest}"


def sections_to_entries(
    sections: Iterable[DocumentSection],
    *,
    source_id: str,
    category: Literal["department_route", "red_flag", "visit_prep"] = "visit_prep",
    id_prefix: str = "prep-doc",
    review_status: Literal["pending", "source_mapped", "clinically_reviewed"] = "source_mapped",
    department: str | None = None,
    risk_level: Literal["low", "medium", "high"] | None = "low",
    age_min: int | None = None,
    age_max: int | None = None,
    extra_keywords: list[str] | None = None,
    scope_text: str | None = None,
    version: str = "v1",
) -> list[KnowledgeEntry]:
    """将解析出的文档切片转换为严格校验通过的 KnowledgeEntry 列表。"""
    entries: list[KnowledgeEntry] = []
    extra = [kw.strip() for kw in (extra_keywords or []) if kw.strip()]

    for section in sections:
        extracted = extract_keywords(f"{section.title} {section.content}")
        merged_cluster: list[str] = []
        seen: set[str] = set()
        for kw in [*extra, *extracted]:
            if kw not in seen:
                seen.add(kw)
                merged_cluster.append(kw)
            if len(merged_cluster) >= 16:
                break
        if not merged_cluster:
            merged_cluster = [section.title]

        entry = KnowledgeEntry(
            id=_stable_entry_id(id_prefix, section),
            category=category,
            title=section.title,
            content=section.content,
            source_id=source_id,
            review_status=review_status,
            department=department,
            scope_payload=ScopePayload(
                symptom_cluster=merged_cluster,
                risk_level=risk_level,
                age_min=age_min,
                age_max=age_max,
            ),
            scope_text=scope_text or f"来源于《{section.source_file}》的权威科普与就诊参考，不替代线下医生诊断。",
            version=version,
        )
        entries.append(entry)
    return entries


def merge_entries_to_jsonl(
    new_entries: list[KnowledgeEntry],
    *,
    entries_path: Path | None = None,
    sources_path: Path | None = None,
) -> tuple[int, int]:
    """将新条目幂等合并到 entries.jsonl，并在写入前运行 validate_store 校验。

    返回 (新增条数, 更新条数)。
    """
    target_entries_path = entries_path or DATA_DIR / "entries.jsonl"
    sources = load_sources(sources_path)
    existing = load_entries(target_entries_path) if target_entries_path.exists() else []

    by_id: dict[str, KnowledgeEntry] = {entry.id: entry for entry in existing}
    ordered_ids: list[str] = [entry.id for entry in existing]

    added = 0
    updated = 0
    for entry in new_entries:
        if entry.id in by_id:
            updated += 1
        else:
            added += 1
            ordered_ids.append(entry.id)
        by_id[entry.id] = entry

    merged = [by_id[entry_id] for entry_id in ordered_ids]
    problems = validate_store(entries=merged, sources=sources)
    if problems:
        raise ValueError("知识库校验失败，已中止写入：\n" + "\n".join(problems))

    lines = [
        json.dumps(entry.model_dump(exclude_none=True), ensure_ascii=False)
        for entry in merged
    ]
    target_entries_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return added, updated


def ingest_paths(
    paths: list[Path],
    *,
    source_id: str,
    category: Literal["department_route", "red_flag", "visit_prep"] = "visit_prep",
    id_prefix: str = "prep-doc",
    review_status: Literal["pending", "source_mapped", "clinically_reviewed"] = "source_mapped",
    department: str | None = None,
    risk_level: Literal["low", "medium", "high"] | None = "low",
    extra_keywords: list[str] | None = None,
    scope_text: str | None = None,
    default_title: str | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    entries_path: Path | None = None,
    sources_path: Path | None = None,
    sync_vector: bool = True,
    conn=None,
    client=None,
) -> dict:
    """批量导入文件或目录中的 .md/.pdf/.docx 文档，并可选同步到 pgvector。"""
    resolved_files: list[Path] = []
    for p in paths:
        if p.is_dir():
            for child in sorted(p.rglob("*")):
                if child.is_file() and child.suffix.lower() in SUPPORTED_EXTENSIONS:
                    resolved_files.append(child)
        elif p.is_file():
            resolved_files.append(p)
        else:
            raise FileNotFoundError(f"路径不存在：{p}")

    all_entries: list[KnowledgeEntry] = []
    for file_path in resolved_files:
        sections = extract_sections(
            file_path,
            default_title=default_title,
            max_chars=max_chars,
        )
        file_prefix = f"{id_prefix}-{file_path.stem}"
        entries = sections_to_entries(
            sections,
            source_id=source_id,
            category=category,
            id_prefix=file_prefix,
            review_status=review_status,
            department=department,
            risk_level=risk_level,
            extra_keywords=extra_keywords,
            scope_text=scope_text,
        )
        all_entries.extend(entries)

    added, updated = merge_entries_to_jsonl(
        all_entries,
        entries_path=entries_path,
        sources_path=sources_path,
    )

    vector_summary = None
    if sync_vector and all_entries:
        vector_summary = build_index(all_entries, conn=conn, client=client)

    return {
        "files": len(resolved_files),
        "extracted": len(all_entries),
        "added": added,
        "updated": updated,
        "vector_sync": vector_summary,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="导入外部医学文档（MD/PDF/DOCX）到知识库")
    parser.add_argument("paths", nargs="+", type=Path, help="文件或目录路径")
    parser.add_argument("--source-id", required=True, help="sources.json 中已登记的 source_id")
    parser.add_argument(
        "--category",
        default="visit_prep",
        choices=["visit_prep", "department_route", "red_flag"],
        help="知识条目类别（默认 visit_prep）",
    )
    parser.add_argument("--id-prefix", default="prep-doc", help="生成条目的 ID 前缀")
    parser.add_argument("--department", default=None, help="科室名（仅 department_route 需要）")
    parser.add_argument(
        "--risk-level",
        default="low",
        choices=["low", "medium", "high"],
        help="风险等级标签",
    )
    parser.add_argument("--keywords", nargs="*", default=None, help="追加的核心检索关键词")
    parser.add_argument("--scope-text", default=None, help="适用边界说明")
    parser.add_argument("--title", default=None, help="文档无标题时使用的默认资料名称")
    parser.add_argument("--max-chars", type=int, default=DEFAULT_MAX_CHARS, help="切片最大字数")
    parser.add_argument("--no-sync", action="store_true", help="只更新 entries.jsonl，不同步向量库")
    args = parser.parse_args()

    summary = ingest_paths(
        args.paths,
        source_id=args.source_id,
        category=args.category,
        id_prefix=args.id_prefix,
        department=args.department,
        risk_level=args.risk_level,
        extra_keywords=args.keywords,
        scope_text=args.scope_text,
        default_title=args.title,
        max_chars=args.max_chars,
        sync_vector=not args.no_sync,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
