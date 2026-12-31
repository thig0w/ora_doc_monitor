import pymupdf
import pytest
import rag_indexer
from rag_indexer import (
    MAX_CHUNK_TOKENS,
    _extract_page_blocks_text,
    chunk_page,
    count_tokens,
    rows_to_markdown,
    table_to_rows,
)


def _draw_table(page, x0, y0, col_widths, rows, row_h=22):
    x_edges = [x0]
    for w in col_widths:
        x_edges.append(x_edges[-1] + w)
    for i, row in enumerate(rows):
        y = y0 + i * row_h
        for j, cell in enumerate(row):
            rect = pymupdf.Rect(x_edges[j], y, x_edges[j + 1], y + row_h)
            page.draw_rect(rect, color=(0, 0, 0), width=0.7)
            page.insert_textbox(rect + (3, 3, -3, -3), cell, fontsize=9)
    return y0 + len(rows) * row_h


@pytest.fixture
def table_pdf(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((50, 60), "Transfer status reference", fontsize=14)
    page.insert_textbox(
        pymupdf.Rect(50, 75, 550, 120),
        "The table below lists transfer statuses and what each status means "
        "for store inventory processing.",
        fontsize=10,
    )
    rows = [["Status", "Meaning"]] + [
        [f"Status {i}", f"Meaning of transfer status number {i} in the workflow"]
        for i in range(1, 29)
    ]
    _draw_table(page, 50, 130, [120, 380], rows)
    path = tmp_path / "tables.pdf"
    doc.save(path)
    doc.close()
    return path


def test_find_tables_extracts_rows(table_pdf):
    doc = pymupdf.open(table_pdf)
    tables = doc[0].find_tables().tables
    assert tables
    rows = table_to_rows(tables[0])
    assert rows[0] == ["Status", "Meaning"]
    assert ["Status 1", "Meaning of transfer status number 1 in the workflow"] in rows
    header, body = rows_to_markdown(rows)
    assert header == "| Status | Meaning |\n|---|---|"
    assert body[0].startswith("| Status 1 |")
    doc.close()


def test_table_page_uses_markdown_table_without_duplicate_text(table_pdf):
    doc = pymupdf.open(table_pdf)
    blocks, has_table = _extract_page_blocks_text(doc[0])
    doc.close()
    assert has_table
    table_blocks = [b for b in blocks if b["type"] == "table"]
    assert len(table_blocks) == 1
    text_blocks = " ".join(b["text"] for b in blocks if b["type"] == "text")
    assert "Transfer status reference" in text_blocks
    # Table cell text is not repeated in the plain text blocks.
    assert "Meaning of transfer status number 1" not in text_blocks


def test_split_table_repeats_header(table_pdf):
    doc = pymupdf.open(table_pdf)
    blocks, _ = _extract_page_blocks_text(doc[0])
    doc.close()
    chunks = chunk_page(blocks)
    table_chunks = [c for c in chunks if "| Status" in c]
    assert len(table_chunks) >= 2, "expected the long table to span chunks"
    for chunk in table_chunks:
        assert "| Status | Meaning |" in chunk
        assert "|---|---|" in chunk
    # Every body row appears exactly once across chunks.
    joined = "\n".join(chunks)
    for i in range(1, 29):
        assert joined.count(f"| Status {i} |") == 1


def test_chunks_respect_token_limit():
    text = " ".join(f"word{i}" for i in range(3000))
    chunks = chunk_page([{"type": "text", "text": text}])
    assert len(chunks) > 1
    for chunk in chunks:
        assert count_tokens(chunk) <= MAX_CHUNK_TOKENS + 2


def test_plain_page_has_no_table(tmp_path):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(
        pymupdf.Rect(50, 50, 550, 400),
        "Allocations distribute merchandise to stores. " * 10,
        fontsize=11,
    )
    blocks, has_table = _extract_page_blocks_text(page)
    doc.close()
    assert not has_table
    assert blocks and blocks[0]["type"] == "text"


def test_relative_source_path(tmp_path, monkeypatch):
    func = tmp_path / "func_docs"
    func.mkdir()
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(
        pymupdf.Rect(50, 50, 550, 400),
        "Inventory transfers move stock between locations. " * 8,
        fontsize=11,
    )
    doc.save(func / "guide.pdf")
    doc.close()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        rag_indexer,
        "_embed_texts",
        lambda texts: __import__("numpy").ones((len(texts), 384), dtype="float32"),
    )
    monkeypatch.setenv("RAG_EXTRACT_WORKERS", "1")
    rag_indexer.index_docs([], [])
    conn = rag_indexer.open_index(tmp_path / rag_indexer.DB_PATH)
    paths = [
        r[0] for r in conn.execute("SELECT DISTINCT source_path FROM chunks").fetchall()
    ]
    conn.close()
    assert paths == ["func_docs/guide.pdf"]
