"""Tests for emitted wiki quality audit."""

from __future__ import annotations

from pathlib import Path

from pdf_to_wiki.cache.artifact_store import ArtifactStore
from pdf_to_wiki.cache.db import CacheDB
from pdf_to_wiki.config import WikiConfig
from pdf_to_wiki.emit.audit import audit_wiki
from pdf_to_wiki.models import PdfSource, SectionNode, SectionTree


def test_audit_detects_content_quality_issues(tmp_path: Path, config: WikiConfig):
    source = PdfSource(
        source_id="book",
        path=str(tmp_path / "book.pdf"),
        sha256="abc123",
        title="Book",
        page_count=1,
    )
    db = CacheDB(config.resolved_cache_db_path())
    db.upsert_pdf_source(source, registered_at="2026-01-01T00:00:00Z")
    db.close()

    tree = SectionTree(
        source_id="book",
        root_ids=["book/alpha", "book/beta"],
        nodes={
            "book/alpha": SectionNode(
                section_id="book/alpha",
                source_id="book",
                title="Alpha",
                slug="alpha",
                level=1,
                pdf_page_start=0,
                pdf_page_end=0,
                markdown_output_path="books/book/alpha.md",
            ),
            "book/beta": SectionNode(
                section_id="book/beta",
                source_id="book",
                title="Beta",
                slug="beta",
                level=1,
                pdf_page_start=0,
                pdf_page_end=0,
                markdown_output_path="books/book/beta.md",
            ),
        },
    )

    artifacts = ArtifactStore(config.resolved_artifact_dir())
    artifacts.save_json(source.sha256, "section_tree", tree.model_dump())
    manifest = {
        "book/alpha": "books/book/alpha.md",
        "book/beta": "books/book/beta.md",
    }
    artifacts.save_json(source.sha256, "emit_manifest", manifest)
    source_dir = artifacts.artifact_dir / "book"
    source_dir.mkdir(parents=True)
    (source_dir / "emit_manifest.json").write_text(
        '{\n  "book/alpha": "books/book/alpha.md",\n  "book/beta": "books/book/beta.md"\n}',
        encoding="utf-8",
    )

    output_dir = config.resolved_output_dir()
    book_dir = output_dir / "books" / "book"
    book_dir.mkdir(parents=True)
    (book_dir / "alpha.md").write_text(
        "---\nsection_id: book/alpha\n---\n\n"
        "# Alpha\n\n"
        "> Content extraction not yet populated.\n\n"
        "# Extra H1\n\n"
        "BETA\n",
        encoding="utf-8",
    )
    (book_dir / "beta.md").write_text(
        "---\nsection_id: book/beta\n---\n\n# Beta\n\nTiny.",
        encoding="utf-8",
    )
    entities_dir = book_dir / "entities"
    entities_dir.mkdir()
    (entities_dir / "bad.md").write_text(
        "---\nentity_type: glossary_term\n---\n\n"
        "# This entity heading is suspiciously long because it is really a paragraph of extracted text rather than a glossary term\n\n"
        "> Definition\n",
        encoding="utf-8",
    )

    report = audit_wiki("book", config)

    assert report.placeholders == ["books/book/alpha.md"]
    assert report.tiny_leaf_notes
    assert report.multiple_h1 == [("books/book/alpha.md", 2)]
    assert report.sibling_heading_bleed == [("books/book/alpha.md", "Beta")]
    assert report.suspicious_entities == ["books/book/entities/bad.md"]
