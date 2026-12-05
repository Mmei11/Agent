"""外部文档解析切片与知识库扩充测试。"""

import json
import zlib
from pathlib import Path

import pytest
from docx import Document

from backend.app.knowledge.ingest import (
    extract_sections,
    ingest_paths,
    parse_markdown_text,
)
from backend.app.knowledge.schema import load_entries, load_sources, validate_store


def _build_minimal_pdf(text: str) -> bytes:
    """构造一个只包含单页 ASCII 文本的最小合法 PDF 字节流，供单元测试使用。"""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    compressed = zlib.compress(stream)
    objects = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n",
        (
            f"4 0 obj\n<< /Length {len(compressed)} /Filter /FlateDecode >>\nstream\n".encode(
                "latin-1"
            )
            + compressed
            + b"\nendstream\nendobj\n"
        ),
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    header = b"%PDF-1.4\n"
    body = b""
    offsets = [0]
    pos = len(header)
    for obj in objects:
        offsets.append(pos)
        body += obj
        pos += len(obj)

    xref_pos = pos
    xref = f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("latin-1")
    for off in offsets[1:]:
        xref += f"{off:010d} 00000 n \n".encode("latin-1")
    trailer = (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n"
    ).encode("latin-1")
    return header + body + xref + trailer


def test_parse_markdown_text_splits_by_heading_and_length():
    md = (
        "# 总标题\n\n"
        "## 第一节 发热护理\n"
        "儿童发热时优先观察精神状态与呼吸频率，多喝温水或口服补液盐预防脱水，切勿酒精擦浴。\n\n"
        "## 第二节 超长章节\n"
        + ("这是一段用于测试超长段落自动切分逻辑的医学科普示例句子。" * 20)
    )
    sections = parse_markdown_text(
        md,
        source_name="test.md",
        default_title="默认标题",
        max_chars=120,
        min_chars=20,
    )
    assert len(sections) >= 3
    assert sections[0].title == "总标题 - 第一节 发热护理"
    assert all(len(sec.content) <= 120 for sec in sections)


def test_extract_sections_docx(tmp_path: Path):
    docx_path = tmp_path / "guide.docx"
    doc = Document()
    doc.add_heading("头晕居家护理", level=1)
    doc.add_paragraph("发作时立即原地坐下或平卧，避免突然起身造成二次跌倒外伤。")
    doc.add_heading("脑卒中识别", level=2)
    doc.add_paragraph("若伴随言语不清、口角歪斜或单侧肢体无力，需立即前往急诊科排查。")
    doc.save(docx_path)

    sections = extract_sections(docx_path, min_chars=15)
    assert len(sections) == 2
    assert sections[0].title == "头晕居家护理"
    assert "头晕居家护理 - 脑卒中识别" == sections[1].title


def test_extract_sections_pdf(tmp_path: Path):
    pdf_path = tmp_path / "sample.pdf"
    pdf_path.write_bytes(
        _build_minimal_pdf("Patient guidance for fever hydration and emergency evaluation.")
    )

    sections = extract_sections(pdf_path, min_chars=15)
    assert len(sections) == 1
    assert "hydration" in sections[0].content


def test_ingest_paths_idempotent_merge(tmp_path: Path):
    sources_path = tmp_path / "sources.json"
    sources_path.write_text(
        json.dumps(
            [
                {
                    "id": "src-test",
                    "title": "测试权威指南",
                    "issuer": "测试机构",
                    "year": 2025,
                    "verified": True,
                    "review_status": "source_mapped",
                    "url": "https://example.com/guide",
                    "retrieved_at": "2026-12-05",
                    "verified_by": "测试",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    entries_path = tmp_path / "entries.jsonl"
    guide_md = tmp_path / "cough.md"
    guide_md.write_text(
        "# 咳嗽护理\n保持空气湿润，多喝温水，若伴呼吸困难或咯血需立即急诊。\n",
        encoding="utf-8",
    )

    first = ingest_paths(
        [guide_md],
        source_id="src-test",
        entries_path=entries_path,
        sources_path=sources_path,
        sync_vector=False,
    )
    assert first["added"] == 1
    assert first["updated"] == 0

    second = ingest_paths(
        [guide_md],
        source_id="src-test",
        entries_path=entries_path,
        sources_path=sources_path,
        sync_vector=False,
    )
    assert second["added"] == 0
    assert second["updated"] == 1

    loaded = load_entries(entries_path)
    assert len(loaded) == 1
    assert validate_store(entries=loaded, sources=load_sources(sources_path)) == []


def test_repository_knowledge_store_valid_and_covers_ten_protocols():
    assert validate_store() == []
    visit_preps = [e for e in load_entries() if e.category == "visit_prep"]
    assert len(visit_preps) >= 35

    joined_titles = " ".join(e.title + " " + e.content for e in visit_preps)
    for keyword in ("儿童发热", "咳嗽", "腹泻", "皮疹", "胸闷", "腹痛", "头痛", "头晕", "尿频", "成人"):
        assert keyword in joined_titles, f"visit_prep 缺少主诉覆盖：{keyword}"


def test_extract_sections_rejects_unsupported_extension(tmp_path: Path):
    bad = tmp_path / "note.xyz"
    bad.write_text("hello", encoding="utf-8")
    with pytest.raises(ValueError, match="不支持的文档格式"):
        extract_sections(bad)
