"""Text extraction from PDF — dispatches to pluggable extraction engines.

The extraction step pulls text content from the PDF for each section's
page range. The engine used is determined by the ``extract_engine``
config setting (default: "marker").

Available engines:
  - "marker": ML-powered extraction via marker-pdf (high quality,
    handles columns/tables/images, requires ~2GB model download)
  - "pymupdf": Deterministic extraction via PyMuPDF dict mode
    (no models, decent quality, may have column issues)

Results are cached as JSON artifacts. The step is resumable.
"""

from __future__ import annotations

from datetime import datetime, timezone

from pdf_to_wiki.cache.artifact_store import ArtifactStore
from pdf_to_wiki.cache.db import CacheDB
from pdf_to_wiki.cache.manifests import StepManifestStore
from pdf_to_wiki.config import WikiConfig
from pdf_to_wiki.extract import get_engine, list_engines
# Import engines to trigger registration
import pdf_to_wiki.extract.pymupdf_engine  # noqa: F401
import pdf_to_wiki.extract.marker_engine  # noqa: F401
try:
    import pdf_to_wiki.extract.docling_engine  # noqa: F401
except ImportError:
    pass  # docling extra not installed; engine not registered
from pdf_to_wiki.logging import get_logger
from pdf_to_wiki.models import ProvenanceRecord, SectionTree

import click

logger = get_logger(__name__)


def extract_text(
    source_id: str,
    config: WikiConfig,
    force: bool = False,
    engine: str | None = None,
) -> dict[str, str]:
    """Extract text content from the PDF for each section's page range.

    Uses the configured extraction engine (default: marker).
    Results are cached as JSON artifacts.

    Args:
        source_id: The registered PDF source ID.
        config: Pipeline configuration.
        force: Force re-extraction even if cached.
        engine: Override the configured extraction engine.

    Returns:
        Dict mapping section_id → extracted text content.
    """
    db = CacheDB(config.resolved_cache_db_path())
    artifacts = ArtifactStore(config.resolved_artifact_dir())
    manifests = StepManifestStore(db)

    source = db.get_pdf_source(source_id)
    if source is None:
        raise ValueError(f"No registered PDF with source_id={source_id!r}. Run 'register' first.")

    # Check cache
    if not force and manifests.is_completed(source_id, "extract_text"):
        cached = artifacts.load_json(source.sha256, "extract_text")
        if cached is not None:
            logger.info(f"Text extraction for {source_id} already cached. Use --force to re-extract.")
            db.close()
            return cached

    # Dry-run: report what would be done without running extraction
    if config.dry_run:
        tree_data = artifacts.load_json(source.sha256, "section_tree")
        if tree_data is None:
            raise ValueError(f"No section tree for {source_id}. Run 'build-section-tree' first.")
        tree = SectionTree(**tree_data)
        non_empty = sum(1 for n in tree.nodes.values())
        db.close()
        engine_name = engine or config.extract_engine
        click.echo(f"[DRY RUN] Would extract text for {len(tree.nodes)} sections from {source_id}")
        click.echo(f"[DRY RUN]   Engine: {engine_name}")
        return {section_id: "" for section_id in tree.nodes}

    # Resolve engine
    engine_name = engine or config.extract_engine
    available = list_engines()
    if engine_name not in available:
        logger.warning(
            f"Engine {engine_name!r} not available (available: {', '.join(available)}). "
            f"Falling back to 'pymupdf'."
        )
        engine_name = "pymupdf"

    engine_instance = get_engine(engine_name, config)
    logger.info(f"Using extraction engine: {engine_instance.engine_name} v{engine_instance.engine_version}")

    manifests.mark_running(source_id, "extract_text")

    # Load section tree
    tree_data = artifacts.load_json(source.sha256, "section_tree")
    if tree_data is None:
        raise ValueError(f"No section tree for {source_id}. Run 'build-section-tree' first.")
    tree = SectionTree(**tree_data)

    # Extract text per section —
    # strategy varies by engine
    if engine_name == "marker":
        extracted = _extract_with_marker(source, tree, engine_instance, config)
    else:
        extracted = _extract_with_page_engine(source, tree, engine_instance)

    # Extract images from PDF and rewrite references
    image_map = _extract_images(source, config)
    if image_map:
        from pdf_to_wiki.extract.pdf_images import rewrite_image_refs_in_sections
        extracted = rewrite_image_refs_in_sections(extracted, image_map)

    # Extract dingbat font manifest for repair pipeline
    _extract_dingbats(source, config)

    # Persist
    artifacts.save_json(source.sha256, "extract_text", extracted)

    now = datetime.now(timezone.utc).isoformat()
    prov = ProvenanceRecord(
        artifact_id=f"{source_id}/extract_text",
        source_id=source_id,
        step="extract_text",
        tool=engine_instance.engine_name,
        tool_version=engine_instance.engine_version,
        config_hash="",
        created_at=now,
    )
    db.insert_provenance(prov)
    manifests.mark_completed(source_id, "extract_text", artifact_path=f"{source_id}/extract_text.json")

    total_chars = sum(len(t) for t in extracted.values())
    non_empty = sum(1 for t in extracted.values() if t.strip())
    logger.info(
        f"Extracted text for {source_id}: {non_empty}/{len(extracted)} sections have content, "
        f"{total_chars:,} total characters"
    )
    db.close()
    return extracted


def _extract_with_page_engine(
    source,
    tree: SectionTree,
    engine_instance,
    section_ids: list[str] | None = None,
) -> dict[str, str]:
    """Extract text by page range with a deterministic page engine."""
    page_range_cache: dict[tuple[int, int], str] = {}
    section_ids = section_ids or list(tree.nodes)

    extracted = {}
    for section_id in section_ids:
        node = tree.nodes[section_id]
        # Clip parent sections to only include pages before first child
        end_page = node.pdf_page_end
        if node.children:
            first_child_start = min(
                tree.nodes[cid].pdf_page_start for cid in node.children
            )
            end_page = min(end_page, max(first_child_start - 1, node.pdf_page_start))

        cache_key = (node.pdf_page_start, end_page)
        if cache_key not in page_range_cache:
            page_range_cache[cache_key] = engine_instance.extract_page_range(
                source.path, node.pdf_page_start, end_page
            )
        text = page_range_cache[cache_key]
        extracted[section_id] = text

    # Trim same-page sibling sections after extraction rather than
    # re-extracting the same page range once per sibling heading.
    return _split_overlapping_sections(extracted, tree)


def _extract_with_marker(source, tree: SectionTree, engine, config: WikiConfig) -> dict[str, str]:
    """Extract text using Marker with a full-PDF-then-split strategy.

    Marker's per-call overhead is high (model inference per page), so we:

    1. Convert the entire PDF in a single Marker call
    2. Cache the raw full-PDF Markdown
    3. Cache the extracted images as PNG files in the artifact store
    4. Split the Markdown into per-section content by matching
       section titles to heading anchors
    5. Save images to the wiki output directory and rewrite refs

    This approach is O(N_pages) total rather than O(N_pages * N_sections).
    """
    from pathlib import Path
    from pdf_to_wiki.cache.artifact_store import ArtifactStore
    from pdf_to_wiki.extract.marker_engine import MarkerEngine, split_markdown_by_headings

    assert isinstance(engine, MarkerEngine)

    artifacts = ArtifactStore(config.resolved_artifact_dir())

    # Check for cached full-PDF Marker output
    full_md = artifacts.load_text(source.sha256, "marker_full_md", suffix=".md")

    if full_md is None:
        logger.info("Running Marker full-PDF conversion (one-time, cached after)...")
        try:
            full_md = engine.extract_full_pdf(source.path)
        except (ImportError, ModuleNotFoundError) as exc:
            cached_extracted = artifacts.load_json(source.sha256, "extract_text")
            from pdf_to_wiki.extract import get_engine

            pymupdf = get_engine("pymupdf", config)
            if cached_extracted:
                extracted = {
                    section_id: cached_extracted[section_id]
                    for section_id in tree.nodes
                    if section_id in cached_extracted
                }
                missing = [
                    section_id
                    for section_id in tree.nodes
                    if section_id not in extracted
                ]
                if extracted:
                    logger.warning(
                        "Marker is unavailable; reusing cached extract_text for "
                        f"{len(extracted)}/{len(tree.nodes)} sections in {source.source_id} "
                        f"and filling {len(missing)} missing section(s) with PyMuPDF: {exc}"
                    )
                    if missing:
                        extracted.update(_extract_with_page_engine(source, tree, pymupdf, missing))
                    return _split_overlapping_sections(extracted, tree)

            logger.warning(
                "Marker is unavailable and no cached extract_text sections match "
                f"{source.source_id}; falling back to PyMuPDF: {exc}"
            )
            return _extract_with_page_engine(source, tree, pymupdf)

        # Cache the raw markdown for reuse
        artifacts.save_text(source.sha256, "marker_full_md", full_md, suffix=".md")
        logger.info(f"Marker full-PDF conversion complete: {len(full_md):,} chars cached")
    else:
        logger.info(f"Using cached Marker output: {len(full_md):,} chars")

    # Build section list for heading matching
    # For parent sections (with children), clip the end page to just
    # before the first child's start page. This prevents parents from
    # duplicating all their children's content.
    sections: list[tuple[str, str, int, int]] = []
    for section_id, node in tree.nodes.items():
        end_page = node.pdf_page_end
        if node.children:
            first_child_start = min(
                tree.nodes[cid].pdf_page_start for cid in node.children
            )
            end_page = min(end_page, max(first_child_start - 1, node.pdf_page_start))
        sections.append((section_id, node.title, node.pdf_page_start, end_page))

    # Split the markdown by headings
    logger.info(f"Splitting Marker output into {len(sections)} sections by headings...")
    extracted = split_markdown_by_headings(
        full_md, sections, max_absorb_depth=config.sub_heading_absorb_depth
    )

    # For sections that didn't get heading-matched text, fall back to
    # per-page extraction using PyMuPDF (fast, no ML needed)
    missing = [sid for sid, text in extracted.items() if not text.strip()]
    if missing:
        logger.info(
            f"Sections without heading matches: {len(missing)}, "
            f"falling back to PyMuPDF for those"
        )
        from pdf_to_wiki.extract import get_engine
        pymupdf = get_engine("pymupdf", config)
        page_range_cache: dict[tuple[int, int], str] = {}
        for section_id in missing:
            node = tree.nodes[section_id]
            # Clip parent sections to only include pages before first child
            end_page = node.pdf_page_end
            if node.children:
                first_child_start = min(
                    tree.nodes[cid].pdf_page_start for cid in node.children
                )
                end_page = min(end_page, max(first_child_start - 1, node.pdf_page_start))
            cache_key = (node.pdf_page_start, end_page)
            if cache_key not in page_range_cache:
                page_range_cache[cache_key] = pymupdf.extract_page_range(
                    source.path, node.pdf_page_start, end_page
                )
            text = page_range_cache[cache_key]
            extracted[section_id] = text

    extracted = _split_overlapping_sections(extracted, tree)
    return extracted


def _find_overlapping_siblings(tree: SectionTree) -> set[str]:
    """Find section IDs that share a start page with a sibling.

    These sections may start mid-page, so their text extraction
    should include a start_heading to skip content before the heading.
    """
    # Group siblings by parent
    parent_children: dict[str | None, list[str]] = {}
    for section_id, node in tree.nodes.items():
        if node.parent_id not in parent_children:
            parent_children[node.parent_id] = []
        parent_children[node.parent_id].append(section_id)

    overlap = set()
    for parent_id, child_ids in parent_children.items():
        if len(child_ids) < 2:
            continue
        for i in range(len(child_ids) - 1):
            node_i = tree.nodes[child_ids[i]]
            node_j = tree.nodes[child_ids[i + 1]]
            if node_i.pdf_page_start == node_j.pdf_page_start:
                overlap.add(child_ids[i])
                overlap.add(child_ids[i + 1])

    return overlap


def _split_overlapping_sections(
    extracted: dict[str, str], tree: SectionTree,
) -> dict[str, str]:
    """Trim boundary pollution from sections that share a start page.

    When two sibling sections start on the same page, PyMuPDF gives
    both of them the entire page — including content from previous
    sections before the heading and content from following sibling
    sections after it.

    We fix this by trimming each affected section's text to start at
    its own heading and, when the next sibling starts on the same page,
    to end before that next sibling's heading. Multi-page sections are
    never truncated at a later-page sibling.

    This only applies to sections that share a start page with a
    sibling — it does NOT aggressively trim all sections.
    """
    import re

    def collapse_spaced_letter_runs(line: str) -> str:
        words = line.split()
        collapsed: list[str] = []
        run: list[str] = []
        for word in words:
            if len(word) == 1 and word.isalpha():
                run.append(word)
                continue
            if run:
                collapsed.append("".join(run) if len(run) >= 2 else run[0])
                run = []
            collapsed.append(word)
        if run:
            collapsed.append("".join(run) if len(run) >= 2 else run[0])
        return " ".join(collapsed)

    def merge_split_word_letter_fragments(line: str) -> str:
        words = line.split()
        merged: list[str] = []
        i = 0
        while i < len(words):
            if i + 2 < len(words) and looks_like_split_word_triplet(
                words[i], words[i + 1], words[i + 2]
            ):
                merged.append(f"{words[i]}{words[i + 1]}{words[i + 2]}")
                i += 3
                continue
            merged.append(words[i])
            i += 1
        return " ".join(merged)

    def letters(word: str) -> str:
        return "".join(char for char in word if char.isalpha())

    def looks_like_split_word_triplet(left: str, middle: str, right: str) -> bool:
        left_letters = letters(left)
        middle_letters = letters(middle)
        right_letters = letters(right)
        if not left_letters or not right_letters or len(middle_letters) != 1:
            return False
        if middle_letters.casefold() in {"i", "v", "x"}:
            return False
        return len(left_letters) <= 5 and len(right_letters) <= 5

    def normalize_heading(line: str) -> str:
        line = line.strip()
        line = re.sub(r"<[^>]+>", "", line)
        line = re.sub(r"^#{1,6}\s*", "", line)
        line = collapse_spaced_letter_runs(line)
        line = merge_split_word_letter_fragments(line)
        line = re.sub(r"\s*/\s*", "/", line)
        line = line.replace("\ufffc", "")
        line = re.sub(r"[*_`\[\]():]", "", line)
        line = line.replace("\u00ad", "")
        if any(dash in line for dash in "-‐‑‒–—"):
            line = re.sub(r"\s*[-‐‑‒–—]\s*", "-", line)
        line = line.replace("‘", "'").replace("’", "'")
        line = re.sub(r"\s+", " ", line)
        line = line.strip().rstrip(".,;:!?")
        return line.casefold()

    def compact_heading(line: str) -> str:
        return re.sub(r"\s+", "", line)

    def headings_match(candidate: str, target: str, compact_target: str) -> bool:
        normalized = normalize_heading(candidate)
        return normalized == target or compact_heading(normalized) == compact_target

    def find_heading_matches(text: str, title: str) -> list[tuple[int, int]]:
        target = normalize_heading(title)
        if not target:
            return []
        compact_target = compact_heading(target)

        matches: list[tuple[int, int]] = []
        offset = 0
        lines: list[tuple[str, int, int]] = []
        for line in text.splitlines(keepends=True):
            lines.append((line.rstrip("\r\n"), offset, offset + len(line)))
            offset += len(line)
        for index, (line_text, line_start, _) in enumerate(lines):
            for window_size in range(1, 4):
                window = lines[index : index + window_size]
                if len(window) != window_size:
                    continue
                candidate = " ".join(item[0] for item in window)
                if headings_match(candidate, target, compact_target):
                    matches.append((line_start, window[-1][2]))
                    break
        return matches

    # Group siblings by canonical tree order.
    parent_children: dict[str | None, list[str]] = {None: list(tree.root_ids)}
    for section_id, node in tree.nodes.items():
        if node.children:
            parent_children[section_id] = list(node.children)

    # Collect section IDs that share a start page with a sibling, and the
    # later same-page siblings that can terminate their text.
    needs_trim: set[str] = set()
    following_same_page: dict[str, list[str]] = {}
    for child_ids in parent_children.values():
        if len(child_ids) < 2:
            continue
        for i, section_id in enumerate(child_ids):
            node = tree.nodes[section_id]
            prev_same_page = any(
                tree.nodes[prev_id].pdf_page_start == node.pdf_page_start
                for prev_id in child_ids[:i]
            )
            later_same_page = [
                later_id
                for later_id in child_ids[i + 1:]
                if tree.nodes[later_id].pdf_page_start == node.pdf_page_start
            ]
            if prev_same_page or later_same_page:
                needs_trim.add(section_id)
            if later_same_page:
                following_same_page[section_id] = later_same_page

    # Parent sections that share a page with their first child often contain
    # the whole child list when the extractor cannot isolate an introduction.
    # Trim those parents to the text before the first same-page child.
    for section_id, node in tree.nodes.items():
        same_page_children = [
            child_id
            for child_id in node.children
            if tree.nodes[child_id].pdf_page_start == node.pdf_page_start
        ]
        if not same_page_children:
            continue
        needs_trim.add(section_id)
        existing = following_same_page.setdefault(section_id, [])
        for child_id in same_page_children:
            needs_trim.add(child_id)
            if child_id not in existing:
                existing.append(child_id)

    if not needs_trim:
        return extracted

    trimmed = 0
    for section_id in needs_trim:
        text = extracted.get(section_id, "")
        if not text:
            continue
        node = tree.nodes[section_id]

        matches = find_heading_matches(text, node.title)
        if matches:
            start, start_line_end = matches[0]
        elif node.children:
            start, start_line_end = 0, 0
        else:
            continue

        end = len(text)

        for later_id in following_same_page.get(section_id, []):
            later_node = tree.nodes[later_id]
            later_matches = [
                match
                for match in find_heading_matches(text, later_node.title)
                if match[0] >= start_line_end
            ]
            if later_matches:
                end = min(end, later_matches[0][0])

        trimmed_text = text[start:end].strip()
        if trimmed_text != text.strip() and (trimmed_text or node.children):
            extracted[section_id] = trimmed_text
            trimmed += 1
            logger.debug(
                f"Trimmed overlapping section '{node.title}' "
                f"from {len(text)} to {len(trimmed_text)} chars"
            )

    if trimmed:
        logger.info(f"Trimmed {trimmed} overlapping sections to same-page heading boundaries")

    return extracted


def _extract_images(source, config: WikiConfig) -> dict[str, str]:
    """Extract images from the PDF and save them to the wiki assets dir.

    Uses PyMuPDF to extract images from each page (fast, no ML needed).
    Returns a dict mapping Marker-style filenames to wiki-root-relative paths.
    Caches the image map for reuse.
    """
    from pdf_to_wiki.cache.artifact_store import ArtifactStore
    from pdf_to_wiki.extract.pdf_images import extract_pdf_images, repair_image_map_paths

    artifacts = ArtifactStore(config.resolved_artifact_dir())
    output_dir = config.resolved_output_dir()

    # Check for cached image map
    cached_images = artifacts.load_json(source.sha256, "pdf_images")
    if cached_images:
        repaired_images, all_exist, changed = repair_image_map_paths(
            cached_images,
            output_dir,
            source.source_id,
            books_dir=config.books_dir,
        )
        if changed:
            artifacts.save_json(source.sha256, "pdf_images", repaired_images)
            logger.info(f"Repaired {changed} cached image-map path(s)")
        if all_exist:
            logger.info(f"Using cached image map: {len(repaired_images)} images")
            return repaired_images
        logger.info("Cached image map has missing targets; re-extracting PDF images")

    # Extract images from PDF
    image_map = extract_pdf_images(source.path, source.source_id, output_dir, books_dir=config.books_dir)

    # Cache the mapping
    if image_map:
        artifacts.save_json(source.sha256, "pdf_images", image_map)

    return image_map


def _extract_dingbats(source, config: WikiConfig) -> dict[str, list[str]]:
    """Extract dingbat font manifest from the PDF.

    Scans the PDF with PyMuPDF to find characters from dingbat/symbol fonts
    and builds a replacement mapping. Caches the manifest for reuse.

    Returns:
        Dict mapping dingbat characters to their replacement character list.
        E.g., {"Y": ["\u2022"]}
    """
    from pdf_to_wiki.cache.artifact_store import ArtifactStore
    from pdf_to_wiki.repair.clean_text import extract_dingbat_manifest

    artifacts = ArtifactStore(config.resolved_artifact_dir())

    # Check for cached manifest
    cached = artifacts.load_json(source.sha256, "dingbat_manifest")
    if cached is not None:
        return cached

    # Build manifest from PDF
    manifest = extract_dingbat_manifest(source.path)

    # Cache it
    if manifest:
        artifacts.save_json(source.sha256, "dingbat_manifest", manifest)

    return manifest
