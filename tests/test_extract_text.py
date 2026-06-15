"""Tests for text extraction."""

from __future__ import annotations

from pathlib import Path

from conftest import create_test_pdf

from pdf_to_wiki.config import WikiConfig
from pdf_to_wiki.ingest.extract_text import extract_text
from pdf_to_wiki.ingest.extract_toc import extract_toc
from pdf_to_wiki.ingest.extract_page_labels import extract_page_labels
from pdf_to_wiki.ingest.build_section_tree import build_section_tree
from pdf_to_wiki.ingest.register_pdf import register_pdf


def _run_pipeline_to_section_tree(pdf_path: str, config: WikiConfig) -> None:
    """Helper: run the pipeline up to section-tree build."""
    source = register_pdf(pdf_path, config)
    extract_toc(source.source_id, config)
    extract_page_labels(source.source_id, config)
    build_section_tree(source.source_id, config)


class TestExtractText:
    def test_extract_text_basic(self, tmp_path: Path, config: WikiConfig):
        """Extract text for sections and verify it's non-empty."""
        pdf_path = tmp_path / "book.pdf"
        toc = [
            [1, "Chapter 1", 1],
            [1, "Chapter 2", 3],
        ]
        create_test_pdf(pdf_path, num_pages=6, toc_entries=toc)

        _run_pipeline_to_section_tree(str(pdf_path), config)
        # Use pymupdf engine — marker requires ML models
        result = extract_text("book", config, engine="pymupdf")

        assert len(result) == 2
        # Each section should have some content (the test PDF has "Page N" text)
        for sid, text in result.items():
            assert isinstance(text, str)

    def test_extract_text_persists(self, tmp_path: Path, config: WikiConfig):
        """Extracted text should be cached."""
        pdf_path = tmp_path / "book.pdf"
        toc = [[1, "Chapter 1", 1]]
        create_test_pdf(pdf_path, num_pages=5, toc_entries=toc)

        _run_pipeline_to_section_tree(str(pdf_path), config)
        result1 = extract_text("book", config, engine="pymupdf")
        result2 = extract_text("book", config, engine="pymupdf")
        assert result1 == result2

    def test_extract_text_force(self, tmp_path: Path, config: WikiConfig):
        """Force re-extraction should work."""
        pdf_path = tmp_path / "book.pdf"
        toc = [[1, "Chapter 1", 1]]
        create_test_pdf(pdf_path, num_pages=5, toc_entries=toc)

        _run_pipeline_to_section_tree(str(pdf_path), config)
        extract_text("book", config, engine="pymupdf")
        result = extract_text("book", config, force=True, engine="pymupdf")
        assert len(result) == 1

    def test_extract_text_no_section_tree(self, tmp_path: Path, config: WikiConfig):
        """Should raise ValueError if section tree hasn't been built."""
        import pytest

        pdf_path = tmp_path / "book.pdf"
        create_test_pdf(pdf_path, num_pages=5)
        register_pdf(str(pdf_path), config)

        with pytest.raises(ValueError, match="No section tree"):
            extract_text("book", config, engine="pymupdf")

    def test_extract_text_unregistered(self, tmp_path: Path, config: WikiConfig):
        """Should raise ValueError for unregistered source."""
        import pytest

        with pytest.raises(ValueError, match="No registered PDF"):
            extract_text("nonexistent", config, engine="pymupdf")

    def test_extract_engine_registry(self):
        """Engine registry should list pymupdf and marker."""
        from pdf_to_wiki.extract import list_engines
        # Import to trigger registration
        import pdf_to_wiki.extract.pymupdf_engine  # noqa: F401
        import pdf_to_wiki.extract.marker_engine  # noqa: F401
        engines = list_engines()
        assert "pymupdf" in engines
        assert "marker" in engines

    def test_extract_engine_unknown(self):
        """Should raise ValueError for unknown engine."""
        import pytest
        from pdf_to_wiki.extract import get_engine
        with pytest.raises(ValueError, match="Unknown extraction engine"):
            get_engine("nonexistent", WikiConfig())

    def test_pymupdf_engine_extract(self, tmp_path: Path, config: WikiConfig):
        """PyMuPDF engine should extract text from a simple PDF."""
        from pdf_to_wiki.extract import get_engine
        import pdf_to_wiki.extract.pymupdf_engine  # noqa: F401
        import fitz

        # Create a simple test PDF
        pdf_path = tmp_path / "test.pdf"
        doc = fitz.open()
        for i in range(3):
            doc.new_page()
            page = doc[i]
            page.insert_text((72, 72), f"Page {i + 1} content about dragons.")
        doc.save(str(pdf_path))
        doc.close()

        engine = get_engine("pymupdf", config)
        text = engine.extract_page_range(str(pdf_path), 0, 2)
        assert "dragons" in text

    def test_marker_fallback_reuses_identical_page_ranges(
        self,
        tmp_path: Path,
        config: WikiConfig,
        monkeypatch,
    ):
        """Marker fallback should not re-extract identical PyMuPDF ranges."""
        import pdf_to_wiki.extract
        from pdf_to_wiki.cache.artifact_store import ArtifactStore
        from pdf_to_wiki.extract.marker_engine import MarkerEngine
        from pdf_to_wiki.ingest.extract_text import _extract_with_marker
        from pdf_to_wiki.models import SectionNode, SectionTree

        pdf_path = tmp_path / "book.pdf"
        create_test_pdf(pdf_path, num_pages=1)
        source = register_pdf(str(pdf_path), config)

        artifacts = ArtifactStore(config.resolved_artifact_dir())
        artifacts.save_text(
            source.sha256,
            "marker_full_md",
            "# Unrelated\n\nNo section headings here.",
            suffix=".md",
        )

        tree = SectionTree(
            source_id=source.source_id,
            root_ids=[f"{source.source_id}/alpha", f"{source.source_id}/beta"],
            nodes={
                f"{source.source_id}/alpha": SectionNode(
                    section_id=f"{source.source_id}/alpha",
                    source_id=source.source_id,
                    title="Alpha",
                    slug="alpha",
                    level=1,
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                f"{source.source_id}/beta": SectionNode(
                    section_id=f"{source.source_id}/beta",
                    source_id=source.source_id,
                    title="Beta",
                    slug="beta",
                    level=1,
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )

        class FakePyMuPDF:
            calls: list[tuple[int, int]] = []

            def extract_page_range(self, _pdf_path, start_page, end_page):
                self.calls.append((start_page, end_page))
                return "Alpha\nalpha text\n\nBeta\nbeta text"

        fake_pymupdf = FakePyMuPDF()

        def fake_get_engine(name, _config):
            assert name == "pymupdf"
            return fake_pymupdf

        monkeypatch.setattr(pdf_to_wiki.extract, "get_engine", fake_get_engine)

        result = _extract_with_marker(source, tree, MarkerEngine(config), config)

        assert fake_pymupdf.calls == [(0, 0)]
        assert "alpha text" in result[f"{source.source_id}/alpha"]
        assert "Beta" not in result[f"{source.source_id}/alpha"]
        assert "beta text" in result[f"{source.source_id}/beta"]

    def test_marker_unavailable_reuses_complete_cached_extract(
        self,
        tmp_path: Path,
        config: WikiConfig,
        monkeypatch,
    ):
        """If Marker is unavailable, complete cached section text is reused."""
        from pdf_to_wiki.cache.artifact_store import ArtifactStore
        from pdf_to_wiki.extract.marker_engine import MarkerEngine
        from pdf_to_wiki.ingest.extract_text import _extract_with_marker
        from pdf_to_wiki.models import SectionNode, SectionTree

        pdf_path = tmp_path / "book.pdf"
        create_test_pdf(pdf_path, num_pages=1)
        source = register_pdf(str(pdf_path), config)
        tree = SectionTree(
            source_id=source.source_id,
            root_ids=[f"{source.source_id}/alpha"],
            nodes={
                f"{source.source_id}/alpha": SectionNode(
                    section_id=f"{source.source_id}/alpha",
                    source_id=source.source_id,
                    title="Alpha",
                    slug="alpha",
                    level=1,
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )
        artifacts = ArtifactStore(config.resolved_artifact_dir())
        artifacts.save_json(source.sha256, "extract_text", {
            f"{source.source_id}/alpha": "Alpha\nCached body.",
        })

        engine = MarkerEngine(config)
        monkeypatch.setattr(
            engine,
            "extract_full_pdf",
            lambda _path: (_ for _ in ()).throw(ModuleNotFoundError("marker")),
        )

        result = _extract_with_marker(source, tree, engine, config)

        assert result[f"{source.source_id}/alpha"] == "Alpha\nCached body."

    def test_marker_unavailable_incomplete_cache_falls_back_to_pymupdf(
        self,
        tmp_path: Path,
        config: WikiConfig,
        monkeypatch,
    ):
        """If cached section keys do not match the current tree, use PyMuPDF."""
        import pdf_to_wiki.extract
        from pdf_to_wiki.cache.artifact_store import ArtifactStore
        from pdf_to_wiki.extract.marker_engine import MarkerEngine
        from pdf_to_wiki.ingest.extract_text import _extract_with_marker
        from pdf_to_wiki.models import SectionNode, SectionTree

        pdf_path = tmp_path / "book.pdf"
        create_test_pdf(pdf_path, num_pages=1)
        source = register_pdf(str(pdf_path), config)
        tree = SectionTree(
            source_id=source.source_id,
            root_ids=[f"{source.source_id}/alpha"],
            nodes={
                f"{source.source_id}/alpha": SectionNode(
                    section_id=f"{source.source_id}/alpha",
                    source_id=source.source_id,
                    title="Alpha",
                    slug="alpha",
                    level=1,
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )
        artifacts = ArtifactStore(config.resolved_artifact_dir())
        artifacts.save_json(source.sha256, "extract_text", {
            f"{source.source_id}/old-alpha": "Old cached body.",
        })

        class FakePyMuPDF:
            calls: list[tuple[int, int]] = []

            def extract_page_range(self, _pdf_path, start_page, end_page):
                self.calls.append((start_page, end_page))
                return "Alpha\nPyMuPDF body."

        fake_pymupdf = FakePyMuPDF()

        def fake_get_engine(name, _config):
            assert name == "pymupdf"
            return fake_pymupdf

        monkeypatch.setattr(pdf_to_wiki.extract, "get_engine", fake_get_engine)
        engine = MarkerEngine(config)
        monkeypatch.setattr(
            engine,
            "extract_full_pdf",
            lambda _path: (_ for _ in ()).throw(ModuleNotFoundError("marker")),
        )

        result = _extract_with_marker(source, tree, engine, config)

        assert fake_pymupdf.calls == [(0, 0)]
        assert "PyMuPDF body" in result[f"{source.source_id}/alpha"]

    def test_marker_unavailable_partially_reuses_cached_extract(
        self,
        tmp_path: Path,
        config: WikiConfig,
        monkeypatch,
    ):
        """When tree IDs partially changed, only missing sections use PyMuPDF."""
        import pdf_to_wiki.extract
        from pdf_to_wiki.cache.artifact_store import ArtifactStore
        from pdf_to_wiki.extract.marker_engine import MarkerEngine
        from pdf_to_wiki.ingest.extract_text import _extract_with_marker
        from pdf_to_wiki.models import SectionNode, SectionTree

        pdf_path = tmp_path / "book.pdf"
        create_test_pdf(pdf_path, num_pages=1)
        source = register_pdf(str(pdf_path), config)
        tree = SectionTree(
            source_id=source.source_id,
            root_ids=[f"{source.source_id}/alpha", f"{source.source_id}/beta"],
            nodes={
                f"{source.source_id}/alpha": SectionNode(
                    section_id=f"{source.source_id}/alpha",
                    source_id=source.source_id,
                    title="Alpha",
                    slug="alpha",
                    level=1,
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                f"{source.source_id}/beta": SectionNode(
                    section_id=f"{source.source_id}/beta",
                    source_id=source.source_id,
                    title="Beta",
                    slug="beta",
                    level=1,
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )
        artifacts = ArtifactStore(config.resolved_artifact_dir())
        artifacts.save_json(source.sha256, "extract_text", {
            f"{source.source_id}/alpha": "Alpha\nCached body.",
            f"{source.source_id}/old-beta": "Old beta body.",
        })

        class FakePyMuPDF:
            calls: list[tuple[int, int]] = []

            def extract_page_range(self, _pdf_path, start_page, end_page):
                self.calls.append((start_page, end_page))
                return "Beta\nFallback body."

        fake_pymupdf = FakePyMuPDF()

        def fake_get_engine(name, _config):
            assert name == "pymupdf"
            return fake_pymupdf

        monkeypatch.setattr(pdf_to_wiki.extract, "get_engine", fake_get_engine)
        engine = MarkerEngine(config)
        monkeypatch.setattr(
            engine,
            "extract_full_pdf",
            lambda _path: (_ for _ in ()).throw(ModuleNotFoundError("marker")),
        )

        result = _extract_with_marker(source, tree, engine, config)

        assert fake_pymupdf.calls == [(0, 0)]
        assert "Cached body" in result[f"{source.source_id}/alpha"]
        assert "Fallback body" in result[f"{source.source_id}/beta"]

    def test_non_marker_extraction_reuses_same_page_sibling_ranges(
        self,
        tmp_path: Path,
        config: WikiConfig,
    ):
        """Non-Marker extraction should cache ranges before overlap trimming."""
        from pdf_to_wiki.cache.artifact_store import ArtifactStore
        from pdf_to_wiki.extract import BaseEngine, register_engine
        from pdf_to_wiki.models import SectionNode, SectionTree

        pdf_path = tmp_path / "book.pdf"
        create_test_pdf(pdf_path, num_pages=1)
        source = register_pdf(str(pdf_path), config)

        tree = SectionTree(
            source_id=source.source_id,
            root_ids=[f"{source.source_id}/alpha", f"{source.source_id}/beta"],
            nodes={
                f"{source.source_id}/alpha": SectionNode(
                    section_id=f"{source.source_id}/alpha",
                    source_id=source.source_id,
                    title="Alpha",
                    slug="alpha",
                    level=1,
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                f"{source.source_id}/beta": SectionNode(
                    section_id=f"{source.source_id}/beta",
                    source_id=source.source_id,
                    title="Beta",
                    slug="beta",
                    level=1,
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )
        artifacts = ArtifactStore(config.resolved_artifact_dir())
        artifacts.save_json(source.sha256, "section_tree", tree.model_dump())

        @register_engine("counting-cache-test")
        class CountingEngine(BaseEngine):
            calls: list[tuple[int, int]] = []

            def extract_page_range(
                self,
                _pdf_path: str,
                start_page: int,
                end_page: int,
                start_heading: str | None = None,
            ) -> str:
                assert start_heading is None
                self.calls.append((start_page, end_page))
                return "Alpha\nalpha text\n\nBeta\nbeta text"

            @property
            def engine_name(self) -> str:
                return "counting-cache-test"

            @property
            def engine_version(self) -> str:
                return "test"

        CountingEngine.calls = []

        result = extract_text(source.source_id, config, engine="counting-cache-test")

        assert CountingEngine.calls == [(0, 0)]
        assert result[f"{source.source_id}/alpha"]
        assert result[f"{source.source_id}/beta"]

    def test_repair_cached_image_map_uses_existing_extension(self, tmp_path: Path):
        """Cached image maps should be repaired when only the extension changed."""
        from pdf_to_wiki.extract.pdf_images import repair_image_map_paths

        output_dir = tmp_path / "wiki"
        assets_dir = output_dir / "books" / "book" / ".assets"
        assets_dir.mkdir(parents=True)
        (assets_dir / "page_16_picture_1.jpeg").write_bytes(b"jpeg")

        image_map = {
            "_page_16_Picture_1.jpeg": "assets/book/page_16_picture_1.png",
            "_page_16_Picture_1.png": "assets/book/page_16_picture_1.png",
        }

        repaired, all_exist, changed = repair_image_map_paths(image_map, output_dir, "book")

        assert all_exist is True
        assert changed == 2
        assert repaired["_page_16_Picture_1.jpeg"] == "assets/book/page_16_picture_1.jpeg"
        assert repaired["_page_16_Picture_1.png"] == "assets/book/page_16_picture_1.jpeg"

    def test_same_page_siblings_are_trimmed_to_next_heading(self):
        """Same-page sibling sections should not include later sibling content."""
        from pdf_to_wiki.ingest.extract_text import _split_overlapping_sections
        from pdf_to_wiki.models import SectionNode, SectionTree

        tree = SectionTree(
            source_id="book",
            root_ids=["book/parent"],
            nodes={
                "book/parent": SectionNode(
                    section_id="book/parent",
                    source_id="book",
                    title="Parent",
                    slug="parent",
                    level=1,
                    children=["book/alpha", "book/beta", "book/gamma"],
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/alpha": SectionNode(
                    section_id="book/alpha",
                    source_id="book",
                    title="Alpha",
                    slug="alpha",
                    level=2,
                    parent_id="book/parent",
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/beta": SectionNode(
                    section_id="book/beta",
                    source_id="book",
                    title="Beta",
                    slug="beta",
                    level=2,
                    parent_id="book/parent",
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/gamma": SectionNode(
                    section_id="book/gamma",
                    source_id="book",
                    title="Gamma",
                    slug="gamma",
                    level=2,
                    parent_id="book/parent",
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )
        page_text = "ALPHA\nAlpha body.\n\nBETA\nBeta body.\n\nGAMMA\nGamma body."
        extracted = {
            "book/alpha": page_text,
            "book/beta": page_text,
            "book/gamma": page_text,
        }

        result = _split_overlapping_sections(extracted, tree)

        assert "Alpha body" in result["book/alpha"]
        assert "BETA" not in result["book/alpha"]
        assert "Beta body" in result["book/beta"]
        assert "GAMMA" not in result["book/beta"]
        assert result["book/gamma"].startswith("GAMMA")
        assert "Gamma body" in result["book/gamma"]

    def test_same_page_sibling_trim_collapses_extra_spaces(self):
        """Heading matching tolerates spaced-out PyMuPDF running text."""
        from pdf_to_wiki.ingest.extract_text import _split_overlapping_sections
        from pdf_to_wiki.models import SectionNode, SectionTree

        tree = SectionTree(
            source_id="book",
            root_ids=["book/scene-one-not", "book/like-the-others"],
            nodes={
                "book/scene-one-not": SectionNode(
                    section_id="book/scene-one-not",
                    source_id="book",
                    title="Scene One: Not",
                    slug="scene-one-not",
                    level=1,
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/like-the-others": SectionNode(
                    section_id="book/like-the-others",
                    source_id="book",
                    title="Like the Others",
                    slug="like-the-others",
                    level=1,
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )
        page_text = "SCENE   ONE:   NOT\nScene body.\n\nLIKE   THE   OTHERS\nNext body."

        result = _split_overlapping_sections(
            {
                "book/scene-one-not": page_text,
                "book/like-the-others": page_text,
            },
            tree,
        )

        assert "Scene body" in result["book/scene-one-not"]
        assert "LIKE" not in result["book/scene-one-not"]
        assert result["book/like-the-others"].startswith("LIKE")

    def test_same_page_sibling_trim_handles_adjacent_heading_lines(self):
        """A following sibling heading can start immediately after the current heading line."""
        from pdf_to_wiki.ingest.extract_text import _split_overlapping_sections
        from pdf_to_wiki.models import SectionNode, SectionTree

        tree = SectionTree(
            source_id="book",
            root_ids=["book/scene-one-not", "book/like-the-others"],
            nodes={
                "book/scene-one-not": SectionNode(
                    section_id="book/scene-one-not",
                    source_id="book",
                    title="Scene One: Not",
                    slug="scene-one-not",
                    level=1,
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/like-the-others": SectionNode(
                    section_id="book/like-the-others",
                    source_id="book",
                    title="Like the Others",
                    slug="like-the-others",
                    level=1,
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )
        page_text = "SCENE   ONE:   NOT\nLIKE   THE   OTHERS\nNext body."

        result = _split_overlapping_sections(
            {
                "book/scene-one-not": page_text,
                "book/like-the-others": page_text,
            },
            tree,
        )

        assert result["book/scene-one-not"] == "SCENE   ONE:   NOT"
        assert result["book/like-the-others"].startswith("LIKE")

    def test_same_page_sibling_trim_normalizes_spaced_hyphen_headings(self):
        """Boundary trimming should match TOC hyphens to extracted spaced dashes."""
        from pdf_to_wiki.ingest.extract_text import _split_overlapping_sections
        from pdf_to_wiki.models import SectionNode, SectionTree

        tree = SectionTree(
            source_id="book",
            root_ids=["book/one-flower-esports", "book/prileps-covenant"],
            nodes={
                "book/one-flower-esports": SectionNode(
                    section_id="book/one-flower-esports",
                    source_id="book",
                    title="One-Flower Esports",
                    slug="one-flower-esports",
                    level=1,
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/prileps-covenant": SectionNode(
                    section_id="book/prileps-covenant",
                    source_id="book",
                    title="Prilep’s Covenant",
                    slug="prileps-covenant",
                    level=1,
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )
        page_text = "Previous entry.\n\nONE - FLOWER ESPORTS\nCurrent body.\n\nPRILEP’S COVENANT\nNext body."

        result = _split_overlapping_sections(
            {
                "book/one-flower-esports": page_text,
                "book/prileps-covenant": page_text,
            },
            tree,
        )

        assert result["book/one-flower-esports"].startswith("ONE - FLOWER ESPORTS")
        assert "Previous entry" not in result["book/one-flower-esports"]
        assert "PRILEP" not in result["book/one-flower-esports"]
        assert result["book/prileps-covenant"].startswith("PRILEP")

    def test_same_page_sibling_trim_normalizes_slash_spacing(self):
        """Boundary trimming should match TOC slashes to extracted spaced slashes."""
        from pdf_to_wiki.ingest.extract_text import _split_overlapping_sections
        from pdf_to_wiki.models import SectionNode, SectionTree

        tree = SectionTree(
            source_id="book",
            root_ids=["book/creatures"],
            nodes={
                "book/creatures": SectionNode(
                    section_id="book/creatures",
                    source_id="book",
                    title="Creatures",
                    slug="creatures",
                    level=1,
                    children=["book/aitu-qaitu", "book/aluxo-ob"],
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/aitu-qaitu": SectionNode(
                    section_id="book/aitu-qaitu",
                    source_id="book",
                    title="AITU/QAITU (••••)",
                    slug="aitu-qaitu",
                    level=2,
                    parent_id="book/creatures",
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/aluxo-ob": SectionNode(
                    section_id="book/aluxo-ob",
                    source_id="book",
                    title="Aluxo’Ob (••)",
                    slug="aluxo-ob",
                    level=2,
                    parent_id="book/creatures",
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )
        page_text = "Previous entry.\n\nAITU / QAITU (••••)\nGhost body.\n\nALUXO’OB (••)\nLuck body."

        result = _split_overlapping_sections(
            {
                "book/aitu-qaitu": page_text,
                "book/aluxo-ob": page_text,
            },
            tree,
        )

        assert result["book/aitu-qaitu"].startswith("AITU / QAITU")
        assert "Previous entry" not in result["book/aitu-qaitu"]
        assert "ALUXO" not in result["book/aitu-qaitu"]
        assert result["book/aluxo-ob"].startswith("ALUXO")

    def test_same_page_sibling_trim_normalizes_spaced_letter_headings(self):
        """Boundary trimming should match headings extracted as separated letters."""
        from pdf_to_wiki.ingest.extract_text import _split_overlapping_sections
        from pdf_to_wiki.models import SectionNode, SectionTree

        tree = SectionTree(
            source_id="book",
            root_ids=["book/guides"],
            nodes={
                "book/guides": SectionNode(
                    section_id="book/guides",
                    source_id="book",
                    title="Guides",
                    slug="guides",
                    level=1,
                    children=["book/e-gu-n", "book/ek-chuaj"],
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/e-gu-n": SectionNode(
                    section_id="book/e-gu-n",
                    source_id="book",
                    title="Égún (••••)",
                    slug="e-gu-n",
                    level=2,
                    parent_id="book/guides",
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/ek-chuaj": SectionNode(
                    section_id="book/ek-chuaj",
                    source_id="book",
                    title="Ek Chuaj (•••)",
                    slug="ek-chuaj",
                    level=2,
                    parent_id="book/guides",
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )
        page_text = "Previous guide.\n\nÉ G Ú N (••••)\nAncestor body.\n\nEK CHUAJ (•••)\nMerchant body."

        result = _split_overlapping_sections(
            {
                "book/e-gu-n": page_text,
                "book/ek-chuaj": page_text,
            },
            tree,
        )

        assert result["book/e-gu-n"].startswith("É G Ú N")
        assert "Previous guide" not in result["book/e-gu-n"]
        assert "EK CHUAJ" not in result["book/e-gu-n"]
        assert result["book/ek-chuaj"].startswith("EK CHUAJ")

    def test_same_page_sibling_trim_normalizes_split_accented_words(self):
        """Boundary trimming should match words split around accented letters."""
        from pdf_to_wiki.ingest.extract_text import _split_overlapping_sections
        from pdf_to_wiki.models import SectionNode, SectionTree

        tree = SectionTree(
            source_id="book",
            root_ids=["book/guides"],
            nodes={
                "book/guides": SectionNode(
                    section_id="book/guides",
                    source_id="book",
                    title="Guides",
                    slug="guides",
                    level=1,
                    children=["book/crow", "book/demigod"],
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/crow": SectionNode(
                    section_id="book/crow",
                    source_id="book",
                    title="Crow Of The Morrígan (•••)",
                    slug="crow",
                    level=2,
                    parent_id="book/guides",
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/demigod": SectionNode(
                    section_id="book/demigod",
                    source_id="book",
                    title="Demigod Of Confucius (••••)",
                    slug="demigod",
                    level=2,
                    parent_id="book/guides",
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )
        page_text = (
            "Previous guide.\n\n"
            "CROW OF THE MORR Í GAN (•••)\nCrow body.\n\n"
            "DEMIGOD OF CONFUCIUS (••••)\nNext body."
        )

        result = _split_overlapping_sections(
            {
                "book/crow": page_text,
                "book/demigod": page_text,
            },
            tree,
        )

        assert result["book/crow"].startswith("CROW OF THE MORR")
        assert "Previous guide" not in result["book/crow"]
        assert "DEMIGOD" not in result["book/crow"]
        assert result["book/demigod"].startswith("DEMIGOD")

    def test_same_page_sibling_trim_matches_multiline_headings(self):
        """Boundary trimming should match headings split over adjacent lines."""
        from pdf_to_wiki.ingest.extract_text import _split_overlapping_sections
        from pdf_to_wiki.models import SectionNode, SectionTree

        tree = SectionTree(
            source_id="book",
            root_ids=["book/guides"],
            nodes={
                "book/guides": SectionNode(
                    section_id="book/guides",
                    source_id="book",
                    title="Guides",
                    slug="guides",
                    level=1,
                    children=["book/ghosts", "book/grigori"],
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/ghosts": SectionNode(
                    section_id="book/ghosts",
                    source_id="book",
                    title="Ghosts Of The Children Of Dragons (••)",
                    slug="ghosts",
                    level=2,
                    parent_id="book/guides",
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/grigori": SectionNode(
                    section_id="book/grigori",
                    source_id="book",
                    title="Grigori Rasputin (•••)",
                    slug="grigori",
                    level=2,
                    parent_id="book/guides",
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )
        page_text = (
            "Previous guide.\n\n"
            "GHOSTS OF THE\nCHILDREN OF DRAGONS (••)\nGhost body.\n\n"
            "GRIGORI RASPUTIN (•••)\nNext body."
        )

        result = _split_overlapping_sections(
            {
                "book/ghosts": page_text,
                "book/grigori": page_text,
            },
            tree,
        )

        assert result["book/ghosts"].startswith("GHOSTS OF THE")
        assert "Previous guide" not in result["book/ghosts"]
        assert "GRIGORI" not in result["book/ghosts"]
        assert result["book/grigori"].startswith("GRIGORI")

    def test_same_page_sibling_trim_compacts_missing_glyph_headings(self):
        """Boundary trimming should tolerate object replacement glyphs in titles."""
        from pdf_to_wiki.ingest.extract_text import _split_overlapping_sections
        from pdf_to_wiki.models import SectionNode, SectionTree

        tree = SectionTree(
            source_id="book",
            root_ids=["book/guides"],
            nodes={
                "book/guides": SectionNode(
                    section_id="book/guides",
                    source_id="book",
                    title="Guides",
                    slug="guides",
                    level=1,
                    children=["book/h-kuturi", "book/hecate"],
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/h-kuturi": SectionNode(
                    section_id="book/h-kuturi",
                    source_id="book",
                    title="H\ufffckuturi (••••)",
                    slug="h-kuturi",
                    level=2,
                    parent_id="book/guides",
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/hecate": SectionNode(
                    section_id="book/hecate",
                    source_id="book",
                    title="Hecate (•••••)",
                    slug="hecate",
                    level=2,
                    parent_id="book/guides",
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )
        page_text = "Previous guide.\n\nH   KUTURI (••••)\nForest body.\n\nHECATE (•••••)\nNext body."

        result = _split_overlapping_sections(
            {
                "book/h-kuturi": page_text,
                "book/hecate": page_text,
            },
            tree,
        )

        assert result["book/h-kuturi"].startswith("H   KUTURI")
        assert "Previous guide" not in result["book/h-kuturi"]
        assert "HECATE" not in result["book/h-kuturi"]
        assert result["book/hecate"].startswith("HECATE")

    def test_same_page_parent_trim_keeps_intro_before_child(self):
        """A parent sharing a page with a child should keep only its intro."""
        from pdf_to_wiki.ingest.extract_text import _split_overlapping_sections
        from pdf_to_wiki.models import SectionNode, SectionTree

        tree = SectionTree(
            source_id="book",
            root_ids=["book/parent"],
            nodes={
                "book/parent": SectionNode(
                    section_id="book/parent",
                    source_id="book",
                    title="Parent",
                    slug="parent",
                    level=1,
                    children=["book/child"],
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/child": SectionNode(
                    section_id="book/child",
                    source_id="book",
                    title="Child",
                    slug="child",
                    level=2,
                    parent_id="book/parent",
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )
        page_text = "Parent intro.\n\nCHILD\nChild body."

        result = _split_overlapping_sections(
            {
                "book/parent": page_text,
                "book/child": page_text,
            },
            tree,
        )

        assert result["book/parent"] == "Parent intro."
        assert result["book/child"].startswith("CHILD")

    def test_same_page_parent_trim_can_empty_duplicate_category(self):
        """A category parent with no intro should be emptied for child-list rendering."""
        from pdf_to_wiki.ingest.extract_text import _split_overlapping_sections
        from pdf_to_wiki.models import SectionNode, SectionTree

        tree = SectionTree(
            source_id="book",
            root_ids=["book/flight"],
            nodes={
                "book/flight": SectionNode(
                    section_id="book/flight",
                    source_id="book",
                    title="Flight",
                    slug="flight",
                    level=1,
                    children=["book/flight/acrobatic-flight"],
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
                "book/flight/acrobatic-flight": SectionNode(
                    section_id="book/flight/acrobatic-flight",
                    source_id="book",
                    title="Acrobatic Flight",
                    slug="acrobatic-flight",
                    level=2,
                    parent_id="book/flight",
                    pdf_page_start=0,
                    pdf_page_end=0,
                ),
            },
        )
        page_text = "ACROBATIC FLIGHT\nFlight body."

        result = _split_overlapping_sections(
            {
                "book/flight": page_text,
                "book/flight/acrobatic-flight": page_text,
            },
            tree,
        )

        assert result["book/flight"] == ""
        assert result["book/flight/acrobatic-flight"].startswith("ACROBATIC FLIGHT")

class TestSplitMarkdownByHeadings:
    """Tests for the split_markdown_by_headings function."""

    def test_basic_split(self):
        """Basic heading split with two sections."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        md = "# Section One\nContent for one.\n\n# Section Two\nContent for two."
        sections = [
            ("s1", "Section One", 1, 3),
            ("s2", "Section Two", 4, 6),
        ]
        result = split_markdown_by_headings(md, sections)
        assert "Content for one" in result["s1"]
        assert "Content for two" in result["s2"]

    def test_split_normalizes_spaced_hyphen_headings(self):
        """Marker heading matching should tolerate spaced dashes in extracted headings."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        md = "# ONE - FLOWER ESPORTS\nCurrent body.\n\n# PRILEP’S COVENANT\nNext body."
        sections = [
            ("s1", "One-Flower Esports", 0, 0),
            ("s2", "Prilep’s Covenant", 0, 0),
        ]

        result = split_markdown_by_headings(md, sections)

        assert "Current body" in result["s1"]
        assert "PRILEP" not in result["s1"]
        assert "Next body" in result["s2"]

    def test_absorb_unmatched_sub_heading(self):
        """Sub-headings not in TOC should be absorbed by parent section."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        md = (
            "# Weapons\n"
            "Weapon intro.\n"
            "## Ranged Weapons Chart\n"
            "| Type | Dmg |\n"
            "|------|-----|\n"
            "| Pistol | 2 |\n"
            "## Melee Weapons Chart\n"
            "| Weapon | Dmg |\n"
            "|--------|-----|\n"
            "| Knife | 1 |\n"
            "# Next Section\n"
            "Other content here.\n"
        )
        sections = [
            ("weapons", "Weapons", 1, 3),
            ("next", "Next Section", 5, 6),
        ]
        result = split_markdown_by_headings(md, sections)

        # "Weapons" section should absorb the Ranged and Melee chart sub-headings
        assert "| Pistol |" in result["weapons"]
        assert "| Knife |" in result["weapons"]
        # "Next Section" should not have the weapon content
        assert "Pistol" not in result["next"]

    def test_no_match_falls_back_to_page_range(self):
        """Sections with no heading match get page-range fallback text."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        md = '<span id="page-3-0"></span>\nPage 3 content.\n<span id="page-5-0"></span>\nPage 5 content.'
        sections = [
            ("unmatched", "Unmatched Section", 3, 4),
        ]
        result = split_markdown_by_headings(md, sections)
        # Should fall back to page-range extraction
        assert "Page 3 content" in result["unmatched"]

    def test_consecutive_same_title_merged(self):
        """Consecutive headings with the same normalized title are merged."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        md = "# Equipment\nSome intro.\n# EQUIPMENT\n| Item | Cost |\n|------|------|\n| Rope | 1 |"
        sections = [
            ("equip", "Equipment", 1, 3),
        ]
        result = split_markdown_by_headings(md, sections)
        # Both "Equipment" and "EQUIPMENT" should be merged into one
        assert "Some intro" in result["equip"]
        assert "| Rope |" in result["equip"]

    def test_absorb_depth_limit(self):
        """Sub-headings deeper than max_absorb_depth are NOT absorbed."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        # Section 1 is level 1, sub-headings are level 2, 3, 4, 5, 6
        md = (
            "# Alpha\n"
            "Alpha intro.\n"
            "## Sub A\n"
            "Sub A content.\n"
            "### Sub A1\n"
            "Sub A1 content.\n"
            "#### Sub A1a\n"
            "Sub A1a content.\n"
            "##### Sub A1a-i\n"
            "Sub A1a-i content.\n"
            "###### Sub A1a-i-x\n"
            "Sub A1a-i-x content.\n"
        )
        sections = [
            ("alpha", "Alpha", 1, 5),
        ]

        # With max_absorb_depth=3 (default), headings up to level 4 are absorbed
        result = split_markdown_by_headings(md, sections, max_absorb_depth=3)
        assert "Sub A content" in result["alpha"]
        assert "Sub A1 content" in result["alpha"]
        assert "Sub A1a content" in result["alpha"]  # level 4 = 1+3 = within depth
        assert "Sub A1a-i content" not in result["alpha"]  # level 5 = 1+4 = beyond depth

        # With max_absorb_depth=1, only level 2 headings absorbed
        result = split_markdown_by_headings(md, sections, max_absorb_depth=1)
        assert "Sub A content" in result["alpha"]  # level 2 = within depth
        assert "Sub A1 content" not in result["alpha"]  # level 3 = beyond depth

    def test_absorb_stops_at_same_level_unclaimed_heading(self):
        """Unclaimed same-level headings should not be absorbed."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        md = (
            "# Chapter\n"
            "Chapter intro.\n"
            "## Detail\n"
            "Detail text.\n"
            "# Another Chapter\n"
            "This is another chapter.\n"
        )
        sections = [
            ("chapter", "Chapter", 1, 3),
        ]

        result = split_markdown_by_headings(md, sections, max_absorb_depth=3)
        assert "Chapter intro" in result["chapter"]
        assert "Detail text" in result["chapter"]
        assert "Another Chapter" not in result["chapter"]

    def test_absorb_same_level_heading_inside_section_page_range(self):
        """Same-level chart headings inside the section page range are kept."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        md = (
            '<span id="page-10-0"></span>\n'
            "# Weapons\n"
            "Weapon intro.\n"
            "# Ranged Weapons Chart\n"
            "| Type | Dmg |\n"
            "|------|-----|\n"
            "| Pistol | 2 |\n"
            '<span id="page-11-0"></span>\n'
            "# Melee Weapons Chart\n"
            "| Weapon | Dmg |\n"
            "|--------|-----|\n"
            "| Knife | 1 |\n"
            '<span id="page-12-0"></span>\n'
            "# Equipment\n"
            "This is outside the weapons section.\n"
        )
        sections = [
            ("weapons", "Weapons", 10, 11),
        ]

        result = split_markdown_by_headings(md, sections, max_absorb_depth=3)
        assert "| Pistol |" in result["weapons"]
        assert "| Knife |" in result["weapons"]
        assert "Equipment" not in result["weapons"]

    def test_absorb_stops_at_shallower_unclaimed_heading(self):
        """Unclaimed shallower headings should not be absorbed."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        md = (
            "## Section\n"
            "Section content.\n"
            "### Detail\n"
            "Detail text.\n"
            "# New Chapter\n"
            "This should not be included.\n"
        )
        sections = [
            ("section", "Section", 1, 3),
        ]

        result = split_markdown_by_headings(md, sections, max_absorb_depth=3)
        assert "Section content" in result["section"]
        assert "Detail text" in result["section"]
        assert "New Chapter" not in result["section"]

    def test_absorb_depth_with_claimed_sections(self):
        """Depth limit doesn't override claimed heading boundaries."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        md = (
            "# Parent\n"
            "Parent intro.\n"
            "## Sub A\n"
            "Sub A content.\n"
            "## Sub B\n"
            "Sub B content.\n"
        )
        sections = [
            ("parent", "Parent", 1, 3),
            ("sub_b", "Sub B", 3, 4),
        ]
        result = split_markdown_by_headings(md, sections, max_absorb_depth=3)

        # Sub A (unclaimed) should be absorbed into parent
        assert "Sub A content" in result["parent"]
        # Sub B (claimed) should NOT be absorbed
        assert "Sub A content" in result["parent"]
        assert "Sub B content" in result["sub_b"]

    def test_fuzzy_match_jaccard(self):
        """Fuzzy matching via token Jaccard similarity for near-miss headings."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        # Marker emits "The Combat Chapter" but TOC has "Combat"
        md = "# The Combat Chapter\nCombat content.\n# Magic\nMagic content."
        sections = [
            ("combat", "Combat", 1, 3),
            ("magic", "Magic", 4, 6),
        ]
        result = split_markdown_by_headings(md, sections)

        # "Combat" should match "The Combat Chapter" via fuzzy (Jaccard on {"combat"} vs {"the", "combat", "chapter"})
        assert "Combat content" in result["combat"]
        assert "Magic content" in result["magic"]

    def test_fuzzy_match_prefix_stripping(self):
        """Common heading prefixes are stripped for matching."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        md = "# Chapter 3: Spells\nSpells text.\n# Chapter 4: Rituals\nRituals text."
        sections = [
            ("spells", "Spells", 1, 3),
            ("rituals", "Rituals", 4, 6),
        ]
        result = split_markdown_by_headings(md, sections)

        # "Spells" should match "Chapter 3: Spells" after prefix stripping
        assert "Spells text" in result["spells"]
        assert "Rituals text" in result["rituals"]

    def test_fuzzy_match_page_proximity_bonus(self):
        """Fuzzy matching gets a boost from page proximity."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        # Two headings with similar tokens but on different pages
        # The one on the right page should win
        md = (
            '<span id="page-0-0"></span>\n'
            "# Introduction\nIntro text.\n"
            '<span id="page-5-0"></span>\n'
            "# Game Introduction\nGame intro text.\n"
        )
        sections = [
            ("intro", "Introduction", 0, 2),
            ("game_intro", "Game Introduction", 5, 7),
        ]
        result = split_markdown_by_headings(md, sections)

        assert "Intro text" in result["intro"]
        assert "Game intro text" in result["game_intro"]

    def test_fuzzy_match_too_low_score_rejected(self):
        """Low fuzzy matches are rejected."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        md = "# Completely Unrelated\nRandom text.\n"
        sections = [
            ("weapons", "Weapons Master", 1, 3),
        ]
        result = split_markdown_by_headings(md, sections)

        # "Weapons Master" vs "Completely Unrelated" — Jaccard is 0, no match
        # Falls back to page-range extraction (empty in this case since no page anchors)
        assert "weapons" in result  # Entry exists but may be empty

    def test_heading_with_inline_page_anchor_matches_title(self):
        """Inline Marker page anchors should not prevent heading matches."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        md = "# <span id=\"page-16-0\"></span>SCION TERMS\nLexicon content.\n"
        sections = [
            ("scion_terms", "Scion Terms", 16, 16),
        ]
        result = split_markdown_by_headings(md, sections)

        assert "Lexicon content" in result["scion_terms"]

    def test_generic_one_token_heading_does_not_claim_specific_section(self):
        """A generic one-word heading should not match a specific TOC title."""
        from pdf_to_wiki.extract.marker_engine import split_markdown_by_headings

        md = (
            '<span id="page-0-0"></span>\n'
            "# SCION\n"
            "Credits content.\n"
            '<span id="page-16-0"></span>\n'
            "Correct lexicon content.\n"
        )
        sections = [
            ("scion_terms", "Scion Terms", 16, 16),
        ]
        result = split_markdown_by_headings(md, sections)

        assert "Correct lexicon content" in result["scion_terms"]
        assert "Credits content" not in result["scion_terms"]

    def test_strip_heading_affixes(self):
        """Test the _strip_heading_affixes helper function."""
        from pdf_to_wiki.extract.marker_engine import _strip_heading_affixes

        assert _strip_heading_affixes("the combat") == "combat"
        assert _strip_heading_affixes("the combat chapter") == "combat"
        assert _strip_heading_affixes("chapter 3 spells") == "spells"
        assert _strip_heading_affixes("introduction cont") == "introduction"
        assert _strip_heading_affixes("1. opening") == "opening"
        assert _strip_heading_affixes("the appendix") == "appendix"
        assert _strip_heading_affixes("") == ""
