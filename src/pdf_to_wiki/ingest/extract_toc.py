"""TOC extraction — extract the embedded PDF bookmarks / outline using PyMuPDF.

This is a deterministic operation; no LLM is involved.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone

import fitz  # PyMuPDF

from pdf_to_wiki.cache.artifact_store import ArtifactStore
from pdf_to_wiki.cache.db import CacheDB
from pdf_to_wiki.cache.manifests import StepManifestStore
from pdf_to_wiki.config import WikiConfig
from pdf_to_wiki.logging import get_logger
from pdf_to_wiki.models import PdfSource, ProvenanceRecord, TocEntry

logger = get_logger(__name__)


@dataclass(frozen=True)
class _SyntheticLine:
    text: str
    max_size: float
    x0: float
    y0: float
    x1: float
    y1: float
    block_index: int
    line_index: int


@dataclass(frozen=True)
class _SyntheticHeading:
    level: int
    title: str
    page: int
    x0: float
    y0: float
    x1: float
    y1: float
    size: float
    block_index: int

    def as_tuple(self) -> tuple[int, str, int]:
        return (self.level, self.title, self.page)


def extract_toc(
    source_id: str,
    config: WikiConfig,
    force: bool = False,
) -> list[TocEntry]:
    """Extract the PDF's embedded TOC / bookmarks.

    - Reads the TOC via PyMuPDF
    - Normalizes level numbering (PyMuPDF uses 1-based, we keep 1-based)
    - Page numbers are converted from 1-based (PyMuPDF) to 0-based
    - Persists the TOC as a JSON artifact
    - Records provenance

    Returns a list of TocEntry objects.
    """
    db = CacheDB(config.resolved_cache_db_path())
    artifacts = ArtifactStore(config.resolved_artifact_dir())
    manifests = StepManifestStore(db)

    # Look up source
    source = db.get_pdf_source(source_id)
    if source is None:
        raise ValueError(f"No registered PDF with source_id={source_id!r}. Run 'register' first.")

    # Check cache
    if not force and manifests.is_completed(source_id, "toc"):
        cached = artifacts.load_json(source.sha256, "toc")
        if cached is not None:
            logger.info(f"TOC for {source_id} already cached. Use --force to re-extract.")
            entries = [TocEntry(**e) for e in cached]
            db.close()
            return entries

    manifests.mark_running(source_id, "toc")

    # Extract TOC
    doc = fitz.open(source.path)
    raw_toc = doc.get_toc()  # List of [level, title, page] where page is 1-based

    # If no embedded TOC, synthesize one from font-size headings
    if not raw_toc:
        logger.info(f"No embedded TOC found in {source.path}. Synthesizing from font-size headings...")
        raw_toc = _synthesize_toc_from_headings(doc, source.page_count)

    doc.close()

    entries: list[TocEntry] = []
    for level, title, page_1based in raw_toc:
        page_0based = max(0, page_1based - 1)  # Convert to 0-based; clamp to 0 for negative
        # Normalize title: strip leading/trailing whitespace and collapse internal newlines
        # (PyMuPDF sometimes splits long bookmark titles across lines)
        title_clean = " ".join(title.split())
        entries.append(
            TocEntry(
                level=level,
                title=title_clean,
                pdf_page=page_0based,
            )
        )

    # Persist
    toc_data = [e.model_dump() for e in entries]
    artifacts.save_json(source.sha256, "toc", toc_data)

    now = datetime.now(timezone.utc).isoformat()
    prov = ProvenanceRecord(
        artifact_id=f"{source_id}/toc",
        source_id=source_id,
        step="toc",
        tool="pymupdf",
        tool_version=fitz.version[0],
        config_hash="",
        created_at=now,
    )
    db.insert_provenance(prov)
    manifests.mark_completed(source_id, "toc", artifact_path=f"{source_id}/toc.json")

    logger.info(f"Extracted {len(entries)} TOC entries for {source_id}")
    db.close()
    return entries


def _synthesize_toc_from_headings(
    doc: fitz.Document,
    page_count: int,
    min_pages_per_section: int = 1,
) -> list[list[int, str, int]]:
    """Synthesize a TOC from font-size heading detection when the PDF has no bookmarks.

    Scans each page looking for text spans with font sizes significantly
    larger than the body text. Lines with font size >= 1.3× the body text
    are treated as headings.

    Heading levels are estimated by relative font size:
    - >= 2.0× body text → level 1 (chapter)
    - >= 1.5× body text → level 2 (section)
    - >= 1.3× body text → level 3 (subsection)

    Returns:
        List of [level, title, page_1based] entries compatible with
        PyMuPDF's get_toc() format.
    """
    from collections import Counter

    # First pass: determine body text font size
    font_sizes = []
    for page_num in range(min(page_count, 50)):
        page = doc[page_num]
        data = page.get_text("dict")
        for block in data.get("blocks", []):
            if "lines" not in block:
                continue
            for line in block["lines"]:
                for span in line["spans"]:
                    if span["text"].strip() and not span["text"].strip().isdigit():
                        font_sizes.append(span["size"])

    if not font_sizes:
        logger.warning("No text found in PDF; cannot synthesize TOC")
        return []

    body_size = Counter(font_sizes).most_common(1)[0][0]
    logger.info(f"Body text font size: {body_size:.1f}")

    # Second pass: detect headings
    headings: list[_SyntheticHeading] = []

    for page_num in range(page_count):
        page = doc[page_num]
        line_records = _extract_synthetic_lines(page)

        page_line_sizes = [
            line.max_size
            for line in line_records
            if line.text.strip() and not line.text.strip().isdigit()
        ]
        page_body_size = (
            Counter(round(size, 1) for size in page_line_sizes).most_common(1)[0][0]
            if page_line_sizes
            else body_size
        )

        page_candidates: list[_SyntheticHeading] = []
        by_block: dict[int, list[_SyntheticLine]] = {}
        for line in line_records:
            by_block.setdefault(line.block_index, []).append(line)

        for block_lines in by_block.values():
            block_candidates: list[_SyntheticHeading] = []
            for line in _merge_same_baseline_fragments(block_lines):
                line_text = line.text
                max_size = line.max_size
                if not line_text:
                    continue

                # A no-TOC fallback cannot rely on one global body size. Some PDFs
                # use a larger body font for fiction/opening prose than for credits
                # or legal text; treating that prose as headings creates hundreds of
                # fragment notes. Require headings to stand out on their own page.
                if max_size < page_body_size * 1.2:
                    continue

                # Skip lines that are just page numbers or bottom running footers.
                if line_text.strip().isdigit():
                    continue
                if line.y0 > page.rect.height * 0.92:
                    continue
                if _looks_like_toc_listing_candidate(line_text, page_num, page_count):
                    continue

                # Skip very short headings (likely running headers)
                if len(line_text.strip()) < 3:
                    continue
                if _looks_like_prose_heading_candidate(line_text):
                    continue

                # Determine heading level based on relative font size. Use the
                # smaller of the document and page body sizes so a page with large
                # body prose can still classify a genuine larger heading.
                body_for_level = min(body_size, page_body_size)
                if max_size >= body_for_level * 2.0:
                    level = 1
                elif max_size >= body_for_level * 1.5:
                    level = 2
                else:
                    level = 3

                clean_title = _clean_synthetic_heading_title(line_text)
                if clean_title:
                    block_candidates.append(
                        _SyntheticHeading(
                            level=level,
                            title=clean_title,
                            page=page_num,
                            x0=line.x0,
                            y0=line.y0,
                            x1=line.x1,
                            y1=line.y1,
                            size=max_size,
                            block_index=line.block_index,
                        )
                    )
            page_candidates.extend(_merge_wrapped_synthetic_heading_candidates(block_candidates))

        page_candidates = sorted(page_candidates, key=_synthetic_heading_sort_key)
        headings.extend(_merge_wrapped_synthetic_heading_candidates(page_candidates))

    if not headings:
        logger.warning("No headings detected in PDF; creating single-section TOC")
        return [[1, "Document", 1]]

    headings = _merge_wrapped_synthetic_heading_candidates(headings)

    # Deduplicate consecutive same-page same-level headings
    # (running headers on consecutive pages)
    deduped = []
    prev = None
    for heading in headings:
        level, title, page = heading.as_tuple()
        key = (level, title)
        if key == prev:
            continue  # Skip duplicate
        prev = key
        deduped.append([level, title, page + 1])  # Convert to 1-based page

    # If we only got level 3 headings, promote them
    levels = set(h[0] for h in deduped)
    if levels == {3}:
        deduped = [[1, t, p] for _, t, p in deduped]
    elif levels == {2, 3} or levels == {3, 2}:
        deduped = [
            [1 if l == 2 else 2, t, p]
            for l, t, p in deduped
        ]

    logger.info(f"Synthesized {len(deduped)} TOC entries from font-size headings")
    return deduped


_WRAP_SUFFIX_WORDS = {
    "a",
    "an",
    "and",
    "for",
    "from",
    "in",
    "of",
    "or",
    "the",
    "to",
    "with",
}
_WRAP_PREFIX_WORDS = {"and", "of", "the", "who", "that", "which"}


def _extract_synthetic_lines(page: fitz.Page) -> list[_SyntheticLine]:
    """Extract line records with geometry, dropping duplicate PDF overlays."""
    records: list[_SyntheticLine] = []
    seen: set[tuple[str, float, float, float, float, float]] = set()
    data = page.get_text("dict")
    for block_index, block in enumerate(data.get("blocks", [])):
        if "lines" not in block:
            continue
        for line_index, line in enumerate(block["lines"]):
            line_text = ""
            max_size = 0.0
            for span in line["spans"]:
                text = span["text"].strip()
                if text:
                    line_text += (" " if line_text else "") + text
                    max_size = max(max_size, span["size"])
            if not line_text:
                continue

            x0, y0, x1, y1 = (float(value) for value in line.get("bbox", (0, 0, 0, 0)))
            key = (
                line_text,
                round(max_size, 1),
                round(x0, 1),
                round(y0, 1),
                round(x1, 1),
                round(y1, 1),
            )
            if key in seen:
                continue
            seen.add(key)
            records.append(
                _SyntheticLine(
                    text=line_text,
                    max_size=max_size,
                    x0=x0,
                    y0=y0,
                    x1=x1,
                    y1=y1,
                    block_index=block_index,
                    line_index=line_index,
                )
            )
    return records


def _merge_same_baseline_fragments(lines: list[_SyntheticLine]) -> list[_SyntheticLine]:
    """Merge heading fragments that PyMuPDF emitted as separate same-line records."""
    if not lines:
        return []

    groups: list[list[_SyntheticLine]] = []
    for line in sorted(lines, key=lambda item: (item.line_index, item.y0, item.x0)):
        for group in groups:
            baseline = group[0]
            if abs(line.y0 - baseline.y0) <= 1.5 and abs(line.max_size - baseline.max_size) <= 0.5:
                group.append(line)
                break
        else:
            groups.append([line])

    merged: list[_SyntheticLine] = []
    for group in groups:
        if len(group) == 1:
            merged.append(group[0])
            continue

        ordered = sorted(group, key=lambda item: item.x0)
        text = " ".join(item.text for item in ordered)
        merged.append(
            _SyntheticLine(
                text=text,
                max_size=max(item.max_size for item in ordered),
                x0=min(item.x0 for item in ordered),
                y0=min(item.y0 for item in ordered),
                x1=max(item.x1 for item in ordered),
                y1=max(item.y1 for item in ordered),
                block_index=ordered[0].block_index,
                line_index=min(item.line_index for item in ordered),
            )
        )

    return sorted(merged, key=lambda item: (item.line_index, item.y0, item.x0))


def _synthetic_heading_sort_key(heading: _SyntheticHeading) -> tuple[int, int, int, float, float]:
    # Treat headings within the same visual row as a band so a large page title
    # at x=50 sorts before a sidebar subsection at x=315 even if their y values
    # differ by a few points.
    y_band = round(heading.y0 / 18)
    return (heading.page, y_band, heading.level, heading.x0, heading.y0)


def _merge_wrapped_synthetic_heading_candidates(
    headings: list[_SyntheticHeading],
) -> list[_SyntheticHeading]:
    """Merge consecutive synthetic heading candidates that are one wrapped title."""
    merged: list[_SyntheticHeading] = []
    for heading in headings:
        if merged and _should_merge_wrapped_heading_candidate(merged[-1], heading):
            prev = merged[-1]
            merged[-1] = _SyntheticHeading(
                level=min(prev.level, heading.level),
                title=_clean_synthetic_heading_title(f"{prev.title} {heading.title}"),
                page=prev.page,
                x0=min(prev.x0, heading.x0),
                y0=min(prev.y0, heading.y0),
                x1=max(prev.x1, heading.x1),
                y1=max(prev.y1, heading.y1),
                size=max(prev.size, heading.size),
                block_index=prev.block_index,
            )
        else:
            merged.append(
                _SyntheticHeading(
                    level=heading.level,
                    title=_clean_synthetic_heading_title(heading.title),
                    page=heading.page,
                    x0=heading.x0,
                    y0=heading.y0,
                    x1=heading.x1,
                    y1=heading.y1,
                    size=heading.size,
                    block_index=heading.block_index,
                )
            )
    return merged


def _should_merge_wrapped_heading_candidate(
    prev: _SyntheticHeading,
    current: _SyntheticHeading,
) -> bool:
    if not _should_merge_wrapped_heading(prev.as_tuple(), current.as_tuple()):
        return False
    return _synthetic_headings_are_adjacent(prev, current)


def _synthetic_headings_are_adjacent(prev: _SyntheticHeading, current: _SyntheticHeading) -> bool:
    if prev.page != current.page:
        return False

    y_gap = current.y0 - prev.y0
    max_line_gap = max(prev.size, current.size) * 1.7
    if y_gap < -2 or y_gap > max_line_gap:
        return False

    overlap = min(prev.x1, current.x1) - max(prev.x0, current.x0)
    if overlap >= -8:
        return True

    prev_width = max(1.0, prev.x1 - prev.x0)
    current_width = max(1.0, current.x1 - current.x0)
    prev_center = (prev.x0 + prev.x1) / 2
    current_center = (current.x0 + current.x1) / 2
    return abs(prev_center - current_center) <= max(prev_width, current_width) * 0.75


def _merge_wrapped_synthetic_headings(
    headings: list[tuple[int, str, int]],
) -> list[tuple[int, str, int]]:
    """Merge consecutive synthetic heading lines that are one wrapped title."""
    merged: list[tuple[int, str, int]] = []
    for level, title, page in headings:
        if merged and _should_merge_wrapped_heading(merged[-1], (level, title, page)):
            prev_level, prev_title, prev_page = merged[-1]
            merged[-1] = (
                min(prev_level, level),
                _clean_synthetic_heading_title(f"{prev_title} {title}"),
                prev_page,
            )
        else:
            merged.append((level, _clean_synthetic_heading_title(title), page))
    return merged


def _should_merge_wrapped_heading(
    prev: tuple[int, str, int],
    current: tuple[int, str, int],
) -> bool:
    """Return whether two adjacent heading lines look like one wrapped title."""
    prev_level, prev_title, prev_page = prev
    level, title, page = current
    if prev_page != page or abs(prev_level - level) > 1:
        return False

    prev_clean = prev_title.strip()
    title_clean = title.strip()
    if not prev_clean or not title_clean:
        return False

    prev_words = prev_clean.split()
    title_words = title_clean.split()
    if len(prev_words) + len(title_words) > 12:
        return False

    prev_last = prev_words[-1].strip(".,;:!?").casefold()
    title_first = title_words[0].strip(".,;:!?").casefold()

    if prev_clean.endswith((",", ":", "/", "-", "–", "—")):
        return True
    if prev_last in _WRAP_SUFFIX_WORDS:
        return True
    if title_first in _WRAP_PREFIX_WORDS and (
        "," in prev_clean or len(prev_words) + len(title_words) <= 10
    ):
        return True

    if _is_upper_heading_fragment(prev_clean) and _is_upper_heading_fragment(title_clean):
        if (
            prev_level == level
            and prev_clean.casefold().startswith("chapter ")
            and len(prev_words) < 4
            and len(title_words) <= 4
            and "," not in title_clean
        ):
            return True
        if "," in prev_clean and len(title_words) == 1:
            return True
        if prev_last in {"god", "goddess", "primordial"} and len(title_words) <= 5:
            return True

    return False


def _looks_like_prose_heading_candidate(text: str) -> bool:
    """Reject obvious prose lines that happen to use a larger font."""
    stripped = text.strip()
    if not stripped:
        return True
    if stripped.startswith(("“", "”", "‘", "’", '"', "—", "–")):
        return True

    first_alpha = next((char for char in stripped if char.isalpha()), "")
    if first_alpha and first_alpha.islower():
        return True

    words = stripped.split()
    if len(words) > 14:
        return True
    if re.search(r"[.!?]\s*$", stripped):
        return True
    return False


def _looks_like_toc_listing_candidate(text: str, page_num: int, page_count: int) -> bool:
    """Reject early table-of-contents rows masquerading as headings."""
    if page_num > min(8, page_count - 1):
        return False

    stripped = text.strip()
    match = re.search(r"\s+(\d{1,4})$", stripped)
    if not match:
        return False

    page_ref = int(match.group(1))
    if page_ref > page_count + 20:
        return False

    title = stripped[: match.start()].strip()
    if len(title) < 3:
        return False

    if re.fullmatch(r"(?i)(chapter|part|book|act)\s+\d+", stripped):
        return False

    return True


def _clean_synthetic_heading_title(text: str) -> str:
    """Clean repeated words/phrases from synthetic heading candidates."""
    words = text.split()
    if not words:
        return ""

    # PyMuPDF can join duplicated running-header spans into one line, e.g.
    # "THE NEW GODS THE NEW GODS". Collapse exact duplicated halves.
    if len(words) % 2 == 0:
        midpoint = len(words) // 2
        if [w.casefold() for w in words[:midpoint]] == [w.casefold() for w in words[midpoint:]]:
            words = words[:midpoint]

    # Also collapse adjacent duplicated words, e.g. "HELL HELL".
    deduped: list[str] = []
    for word in words:
        if deduped and word.casefold() == deduped[-1].casefold():
            continue
        deduped.append(word)
    return " ".join(deduped).strip()


def _is_upper_heading_fragment(text: str) -> bool:
    letters = [char for char in text if char.isalpha()]
    if not letters:
        return False
    return sum(1 for char in letters if char.isupper()) / len(letters) >= 0.65
