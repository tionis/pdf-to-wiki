"""Tests for TOC extraction."""

from __future__ import annotations

from pathlib import Path

import fitz

from conftest import create_test_pdf

from pdf_to_wiki.config import WikiConfig
from pdf_to_wiki.ingest.extract_toc import extract_toc
from pdf_to_wiki.ingest.register_pdf import register_pdf


class TestExtractToc:
    def test_extract_toc_basic(self, tmp_path: Path, config: WikiConfig):
        pdf_path = tmp_path / "book.pdf"
        # PyMuPDF set_toc entries: [level, title, page_1based]
        toc = [
            [1, "Chapter 1: Introduction", 1],
            [2, "Overview", 2],
            [1, "Chapter 2: Characters", 4],
        ]
        create_test_pdf(pdf_path, toc_entries=toc)

        register_pdf(str(pdf_path), config)
        entries = extract_toc("book", config)

        assert len(entries) == 3
        assert entries[0].level == 1
        assert entries[0].title == "Chapter 1: Introduction"
        assert entries[0].pdf_page == 0  # 0-based
        assert entries[1].level == 2
        assert entries[1].title == "Overview"
        assert entries[1].pdf_page == 1  # 0-based
        assert entries[2].level == 1
        assert entries[2].pdf_page == 3  # 0-based

    def test_extract_toc_persists(self, tmp_path: Path, config: WikiConfig):
        pdf_path = tmp_path / "book.pdf"
        toc = [[1, "Chapter 1", 1]]
        create_test_pdf(pdf_path, toc_entries=toc)

        register_pdf(str(pdf_path), config)
        extract_toc("book", config)

        # Should be cached
        entries = extract_toc("book", config)
        assert len(entries) == 1

    def test_extract_toc_force(self, tmp_path: Path, config: WikiConfig):
        pdf_path = tmp_path / "book.pdf"
        toc = [[1, "Chapter 1", 1]]
        create_test_pdf(pdf_path, toc_entries=toc)

        register_pdf(str(pdf_path), config)
        extract_toc("book", config)
        entries = extract_toc("book", config, force=True)
        assert len(entries) == 1

    def test_extract_toc_unregistered(self, tmp_path: Path, config: WikiConfig):
        import pytest
        with pytest.raises(ValueError, match="No registered PDF"):
            extract_toc("nonexistent", config)

    def test_extract_toc_no_toc(self, tmp_path: Path, config: WikiConfig):
        """PDF with no bookmarks should synthesize a fallback TOC."""
        pdf_path = tmp_path / "book.pdf"
        create_test_pdf(pdf_path, toc_entries=None)

        register_pdf(str(pdf_path), config)
        entries = extract_toc("book", config)
        # When no TOC is found, we synthesize a single-section fallback
        assert len(entries) >= 1
        assert entries[0].level == 1


class TestSyntheticToc:
    def test_page_body_size_prevents_prose_fragments(self, tmp_path: Path):
        """Large body prose on one page should not become dozens of headings."""
        from pdf_to_wiki.ingest.extract_toc import _synthesize_toc_from_headings

        pdf_path = tmp_path / "synthetic.pdf"
        doc = fitz.open()

        cover = doc.new_page()
        cover.insert_text((72, 72), "Small legal text", fontsize=10)
        cover.insert_text((72, 112), "TITLE", fontsize=28)

        page = doc.new_page()
        page.insert_text((72, 72), "A REAL HEADING", fontsize=18)
        y = 110
        for line in [
            "The 24/7 convenience",
            "store was bathed in",
            "fluorescent light that gave",
            "the scene of destruction",
            "all the realism of a Lego",
        ]:
            page.insert_text((72, y), line, fontsize=14)
            y += 18

        doc.save(pdf_path)
        doc.close()

        doc = fitz.open(pdf_path)
        try:
            toc = _synthesize_toc_from_headings(doc, doc.page_count)
        finally:
            doc.close()

        titles = [entry[1] for entry in toc]
        assert "A REAL HEADING" in titles
        assert "The 24/7 convenience" not in titles
        assert "store was bathed in" not in titles

    def test_wrapped_synthetic_headings_are_merged(self):
        from pdf_to_wiki.ingest.extract_toc import _merge_wrapped_synthetic_headings

        headings = [
            (1, "CHAPTER ONE:", 4),
            (1, "PANTHEON", 4),
            (1, "EXPANDED", 4),
            (1, "ATTIS, GOD OF VEGETATION", 4),
            (1, "AND CHANGE OF SELF", 4),
            (1, "MEDIA", 5),
            (1, "AGRICULTURE, THE MOTHER", 5),
            (1, "OF HARVEST", 5),
            (1, "ATOMIC, THE NUCLEAR", 5),
            (1, "POWER", 5),
        ]

        merged = _merge_wrapped_synthetic_headings(headings)

        assert (1, "CHAPTER ONE: PANTHEON EXPANDED", 4) in merged
        assert (1, "ATTIS, GOD OF VEGETATION AND CHANGE OF SELF", 4) in merged
        assert (1, "MEDIA", 5) in merged
        assert (1, "AGRICULTURE, THE MOTHER OF HARVEST", 5) in merged
        assert (1, "ATOMIC, THE NUCLEAR POWER", 5) in merged

    def test_prose_heading_candidates_are_rejected(self):
        from pdf_to_wiki.ingest.extract_toc import _looks_like_prose_heading_candidate

        assert _looks_like_prose_heading_candidate("“There are new Gods growing in America") is True
        assert _looks_like_prose_heading_candidate("knots of belief: Gods of credit card") is True
        assert _looks_like_prose_heading_candidate("A REAL HEADING") is False

    def test_synthetic_heading_title_cleanup_collapses_repetition(self):
        from pdf_to_wiki.ingest.extract_toc import _clean_synthetic_heading_title

        assert _clean_synthetic_heading_title("THE NEW GODS THE NEW GODS") == "THE NEW GODS"
        assert _clean_synthetic_heading_title("NO HEAVEN, NO HELL HELL") == "NO HEAVEN, NO HELL"

    def test_early_toc_listing_candidates_are_rejected(self):
        from pdf_to_wiki.ingest.extract_toc import _looks_like_toc_listing_candidate

        assert _looks_like_toc_listing_candidate("INTRODUCTION 5", 3, 20) is True
        assert _looks_like_toc_listing_candidate("A BAD MARKET 3", 3, 20) is True
        assert _looks_like_toc_listing_candidate("CHAPTER 1", 3, 20) is False
        assert _looks_like_toc_listing_candidate("INTRODUCTION 5", 12, 20) is False

    def test_bottom_running_headers_are_not_synthetic_headings(self, tmp_path: Path):
        from pdf_to_wiki.ingest.extract_toc import _synthesize_toc_from_headings

        pdf_path = tmp_path / "footer.pdf"
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 72), "REAL HEADING", fontsize=18)
        for index in range(5):
            page.insert_text((72, 120 + index * 16), f"Ordinary body text {index}", fontsize=10)
        page.insert_text((240, 820), "BOOK TITLE", fontsize=12)
        doc.save(pdf_path)
        doc.close()

        doc = fitz.open(pdf_path)
        try:
            toc = _synthesize_toc_from_headings(doc, doc.page_count)
        finally:
            doc.close()

        titles = [entry[1] for entry in toc]
        assert "REAL HEADING" in titles
        assert "BOOK TITLE" not in titles


class TestTocTitleNormalization:
    def test_newlines_collapsed(self, tmp_path: Path, config: WikiConfig):
        """TOC titles with embedded newlines should have them collapsed to spaces."""
        pdf_path = tmp_path / "book.pdf"
        # PyMuPDF set_toc entries: [level, title, page_1based]
        toc = [
            [1, "Step 4: (Optional)\nConsider Complications", 1],
            [2, "Destroyed Reputation\n(Social)", 2],
        ]
        create_test_pdf(pdf_path, toc_entries=toc)

        register_pdf(str(pdf_path), config)
        entries = extract_toc("book", config)

        assert entries[0].title == "Step 4: (Optional) Consider Complications"
        assert entries[1].title == "Destroyed Reputation (Social)"

    def test_multiple_spaces_collapsed(self, tmp_path: Path, config: WikiConfig):
        """Multiple whitespace chars in titles should be collapsed to single spaces."""
        pdf_path = tmp_path / "book.pdf"
        toc = [[1, "Hello   World", 1]]
        create_test_pdf(pdf_path, toc_entries=toc)

        register_pdf(str(pdf_path), config)
        entries = extract_toc("book", config)

        assert entries[0].title == "Hello World"
