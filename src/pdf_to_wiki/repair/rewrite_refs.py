"""Reference rewriting — convert page references to Markdown relative links.

Takes the section tree + extracted text with {{page-ref:N}} annotations
and resolves them to [Section Title](../relative/path.md) relative links
by looking up which section covers that printed page number.

This is a deterministic step — no LLM is needed. It uses the section tree's
page range mappings to find the right section for each page reference.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from pdf_to_wiki.models import SectionTree
from pdf_to_wiki.emit.obsidian_paths import section_note_path, relative_markdown_link
from pdf_to_wiki.logging import get_logger

logger = get_logger(__name__)


def rewrite_page_references(
    text: str,
    tree: SectionTree,
    current_note_path: str | None = None,
    books_dir: str = "books",
    all_trees: dict[str, SectionTree] | None = None,
    keep_unresolved: bool = True,
) -> str:
    """Rewrite {{page-ref:N}} annotations to Markdown relative links.

    For each {{page-ref:N}}, find the section whose page range covers
    printed page number N, and replace with [Title](../path/to/section.md).

    If multiple sections match (e.g., chapter-level sections), prefer
    leaf sections (no children) for more specific links.

    If no section matches in the current tree, and all_trees is provided,
    search other books' section trees for a match.

    If no section matches anywhere, leave the annotation as-is by default,
    or render it back to plain page text when keep_unresolved=False.

    Args:
        text: The Markdown text containing {{page-ref:N}} annotations.
        tree: The current book's section tree.
        current_note_path: Path of the current note relative to wiki root
            (e.g., 'books/source_id/chapter/section.md'). Required for
            computing relative links.
        books_dir: The books directory name (default 'books').
        all_trees: Optional dict of source_id → SectionTree for cross-book lookups.
        keep_unresolved: Keep unresolved annotations for diagnostics. If False,
            unresolved annotations are rendered as plain page references.
    """
    # Build lookup for the primary tree
    page_to_sections, pdf_page_to_sections = _build_page_lookup(tree)

    # Build lookups for all trees (cross-book resolution)
    all_page_lookups: dict[str, tuple[dict, dict]] = {}
    if all_trees:
        for sid, t in all_trees.items():
            if sid != tree.source_id:
                all_page_lookups[sid] = _build_page_lookup(t)

    # Pre-compute note paths for all sections in the current tree
    note_paths: dict[str, str] = {}
    for section_id, node in tree.nodes.items():
        note_paths[section_id] = section_note_path(node, tree, books_dir)

    # Also for cross-book trees
    if all_trees:
        for sid, t in all_trees.items():
            for section_id, node in t.nodes.items():
                note_paths[section_id] = section_note_path(node, t, books_dir)

    def _replace_ref(m):
        page_str = m.group(1)
        page_num = _parse_page_label(page_str)
        if page_num is None:
            return m.group(0)  # Keep original if can't parse

        # Try current tree first
        sections = page_to_sections.get(page_num, [])
        target_tree = tree

        # If not found, try as PDF page index (0-based)
        if not sections:
            try:
                pdf_idx = int(page_str)
                sections = pdf_page_to_sections.get(pdf_idx, [])
            except ValueError:
                pass

        # If not found in current tree, search other books
        if not sections and all_page_lookups:
            for other_sid, (other_page, other_pdf) in all_page_lookups.items():
                sections = other_page.get(page_num, [])
                if not sections:
                    try:
                        sections = other_pdf.get(int(page_str), [])
                    except ValueError:
                        pass
                if sections:
                    target_tree = all_trees[other_sid]
                    break

        if not sections:
            if keep_unresolved:
                # No matching section anywhere — keep the annotation
                return m.group(0)
            return _format_unresolved_page_ref(page_str)

        # Prefer leaf sections for more specific links
        leaf_sections = [s for s in sections if s[2]]  # is_leaf=True
        if leaf_sections:
            chosen = leaf_sections[0]
        else:
            chosen = sections[0]

        section_id, title, _ = chosen

        # Get target note path
        target_path = note_paths.get(section_id)
        if target_path is None:
            # Fallback: compute on the fly
            target_node = target_tree.nodes.get(section_id)
            if target_node:
                target_path = section_note_path(target_node, target_tree, books_dir)
            else:
                return m.group(0) if keep_unresolved else _format_unresolved_page_ref(page_str)

        # Compute relative link
        if current_note_path:
            return relative_markdown_link(current_note_path, target_path, title)
        else:
            # Fallback: use absolute path within the wiki
            return f"[{title}]({target_path})"

    return re.sub(r"\{\{page-ref:(\d+(?:\s*[-–]\s*\d+)?)\}\}", _replace_ref, text)


def _format_unresolved_page_ref(page_str: str) -> str:
    """Render an unresolved page-ref annotation back to readable text."""
    page_str = re.sub(r"\s*([-–])\s*", r"\1", page_str.strip())
    if "-" in page_str or "–" in page_str:
        return f"pp. {page_str}"
    return f"p. {page_str}"


def _build_page_lookup(tree: SectionTree) -> tuple[dict, dict]:
    """Build page-number → section lookup tables from a section tree.

    Returns (page_to_sections, pdf_page_to_sections).
    """
    page_to_sections: dict[int, list[tuple[str, str, bool]]] = {}
    pdf_page_to_sections: dict[int, list[tuple[str, str, bool]]] = {}

    for section_id, node in tree.nodes.items():
        # Use printed page labels if available, else pdf page index
        if node.printed_page_start is not None:
            start = _parse_page_label(node.printed_page_start)
            end = _parse_page_label(node.printed_page_end or node.printed_page_start)
        else:
            start = node.pdf_page_start
            end = node.pdf_page_end

        is_leaf = len(node.children) == 0

        if start is not None and end is not None:
            for page in range(start, end + 1):
                if page not in page_to_sections:
                    page_to_sections[page] = []
                page_to_sections[page].append((section_id, node.title, is_leaf))

        for page in range(node.pdf_page_start, node.pdf_page_end + 1):
            if page not in pdf_page_to_sections:
                pdf_page_to_sections[page] = []
            pdf_page_to_sections[page].append((section_id, node.title, is_leaf))

    return page_to_sections, pdf_page_to_sections


def _parse_page_label(label: str) -> int | None:
    """Parse a page label string to an integer.

    Handles Arabic numerals only. Roman numerals return None
    (they're rare in page references within body text).
    """
    try:
        # Handle ranges like "43-45" — use the first number
        first = re.split(r"[-–]", label)[0].strip()
        return int(first)
    except (ValueError, AttributeError):
        return None
