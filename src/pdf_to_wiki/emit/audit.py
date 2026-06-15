"""Quality audit helpers for emitted Markdown wikis.

Validation catches broken references. This module catches content-quality
signals that usually mean extraction or splitting needs another pass.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from pdf_to_wiki.cache.artifact_store import ArtifactStore
from pdf_to_wiki.cache.db import CacheDB
from pdf_to_wiki.config import WikiConfig
from pdf_to_wiki.emit.validate import validate_wiki
from pdf_to_wiki.logging import get_logger
from pdf_to_wiki.models import SectionTree

logger = get_logger(__name__)

_PLACEHOLDER = "> Content extraction not yet populated."


@dataclass
class QualityAuditReport:
    """Content-quality audit result for one emitted book."""

    source_id: str
    total_files: int = 0
    section_files: int = 0
    placeholders: list[str] = field(default_factory=list)
    tiny_leaf_notes: list[tuple[str, int]] = field(default_factory=list)
    multiple_h1: list[tuple[str, int]] = field(default_factory=list)
    sibling_heading_bleed: list[tuple[str, str]] = field(default_factory=list)
    suspicious_entities: list[str] = field(default_factory=list)
    broken_links: int = 0
    broken_images: int = 0
    orphan_files: int = 0
    unresolved_page_refs: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def issue_count(self) -> int:
        return (
            len(self.placeholders)
            + len(self.tiny_leaf_notes)
            + len(self.multiple_h1)
            + len(self.sibling_heading_bleed)
            + len(self.suspicious_entities)
            + self.broken_links
            + self.broken_images
            + self.orphan_files
            + self.unresolved_page_refs
            + len(self.warnings)
        )

    def summary(self, sample_limit: int = 10) -> str:
        lines = [
            f"Quality audit for {self.source_id}:",
            f"  Files checked: {self.total_files}",
            f"  Section files: {self.section_files}",
            f"  Placeholders: {len(self.placeholders)}",
            f"  Tiny leaf notes: {len(self.tiny_leaf_notes)}",
            f"  Multiple H1 files: {len(self.multiple_h1)}",
            f"  Same-page heading bleed: {len(self.sibling_heading_bleed)}",
            f"  Suspicious entity pages: {len(self.suspicious_entities)}",
            f"  Broken links: {self.broken_links}",
            f"  Broken images: {self.broken_images}",
            f"  Orphan files: {self.orphan_files}",
            f"  Unresolved page refs: {self.unresolved_page_refs}",
        ]
        if self.placeholders:
            lines.append("  Placeholder samples:")
            lines.extend(f"    {path}" for path in self.placeholders[:sample_limit])
        if self.tiny_leaf_notes:
            lines.append("  Tiny leaf samples:")
            lines.extend(f"    {path} ({chars} chars)" for path, chars in self.tiny_leaf_notes[:sample_limit])
        if self.sibling_heading_bleed:
            lines.append("  Heading bleed samples:")
            lines.extend(f"    {path}: contains sibling heading {title!r}" for path, title in self.sibling_heading_bleed[:sample_limit])
        if self.suspicious_entities:
            lines.append("  Suspicious entity samples:")
            lines.extend(f"    {path}" for path in self.suspicious_entities[:sample_limit])
        if self.issue_count == 0:
            lines.append("  No quality issues found")
        return "\n".join(lines)


def audit_wiki(source_id: str, config: WikiConfig, tiny_leaf_min_chars: int = 80) -> QualityAuditReport:
    """Audit one emitted wiki for common extraction-quality issues."""
    db = CacheDB(config.resolved_cache_db_path())
    artifacts = ArtifactStore(config.resolved_artifact_dir())
    output_dir = config.resolved_output_dir()
    book_dir = output_dir / config.books_dir / source_id

    report = QualityAuditReport(source_id=source_id)
    source = db.get_pdf_source(source_id)
    if source is None:
        report.warnings.append(f"No registered PDF with source_id={source_id!r}")
        db.close()
        return report

    manifest = artifacts.load_json(source_id, "emit_manifest")
    if manifest is None:
        manifest = artifacts.load_json(source.sha256, "emit_manifest")
    manifest = manifest or {}

    tree_data = artifacts.load_json(source.sha256, "section_tree")
    tree = SectionTree(**tree_data) if tree_data else SectionTree(source_id=source_id)
    if tree.source_id != source_id:
        from pdf_to_wiki.emit.markdown_writer import _remap_tree_source

        tree = _remap_tree_source(tree, source_id, config.books_dir)

    if not book_dir.exists():
        report.warnings.append(f"Output directory does not exist: {book_dir}")
        db.close()
        return report

    validation = validate_wiki(source_id, config)
    report.broken_links = len(validation.broken_links)
    report.broken_images = len(validation.broken_images)
    report.orphan_files = len(validation.orphan_files)
    report.unresolved_page_refs = len(validation.unresolved_page_refs)
    report.warnings.extend(validation.warnings)

    all_md_files = sorted(book_dir.rglob("*.md"))
    report.total_files = len(all_md_files)
    report.section_files = len(manifest)

    following_same_page = _following_same_page_siblings(tree)

    for section_id, rel_path in sorted(manifest.items()):
        abs_path = output_dir / rel_path
        if not abs_path.exists():
            continue
        content = abs_path.read_text(encoding="utf-8")
        rel = str(abs_path.relative_to(output_dir))
        body = _strip_frontmatter(content)

        if _PLACEHOLDER in body:
            report.placeholders.append(rel)

        h1_count = len(re.findall(r"^#\s+", body, flags=re.MULTILINE))
        if h1_count > 1:
            report.multiple_h1.append((rel, h1_count))

        node = tree.nodes.get(section_id)
        if node and not node.children:
            chars = _body_text_chars(body)
            if chars < tiny_leaf_min_chars:
                report.tiny_leaf_notes.append((rel, chars))

        if node:
            normalized_lines = _normalized_heading_lines(body)
            for later_id in following_same_page.get(section_id, []):
                later = tree.nodes[later_id]
                if _normalize_heading(later.title) in normalized_lines:
                    report.sibling_heading_bleed.append((rel, later.title))
                    break

    entities_dir = book_dir / "entities"
    if entities_dir.exists():
        for entity_path in sorted(entities_dir.glob("*.md")):
            if entity_path.name == "index.md":
                continue
            content = entity_path.read_text(encoding="utf-8")
            body = _strip_frontmatter(content)
            first_heading = next((line[2:].strip() for line in body.splitlines() if line.startswith("# ")), "")
            if len(first_heading) > 96 or "## " in body[:500]:
                report.suspicious_entities.append(str(entity_path.relative_to(output_dir)))

    db.close()
    logger.info(f"Quality audit of {source_id}: {report.issue_count} issue(s)")
    return report


def audit_all(config: WikiConfig, tiny_leaf_min_chars: int = 80) -> dict[str, QualityAuditReport]:
    """Audit all registered PDF wikis."""
    db = CacheDB(config.resolved_cache_db_path())
    sources = db.list_pdf_sources()
    db.close()
    return {
        source.source_id: audit_wiki(source.source_id, config, tiny_leaf_min_chars=tiny_leaf_min_chars)
        for source in sources
    }


def _strip_frontmatter(text: str) -> str:
    return re.sub(r"^---\n.*?\n---\n", "", text, flags=re.S).strip()


def _body_text_chars(body: str) -> int:
    lines = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("!["):
            continue
        if stripped == _PLACEHOLDER:
            continue
        lines.append(stripped)
    return len(" ".join(lines))


def _normalize_heading(text: str) -> str:
    text = text.strip()
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"^#{1,6}\s*", "", text)
    text = re.sub(r"[*_`\[\]():]", "", text)
    text = text.replace("\u00ad", "")
    if any(dash in text for dash in "-‐‑‒–—"):
        text = re.sub(r"\s*[-‐‑‒–—]\s*", "-", text)
    text = text.replace("‘", "'").replace("’", "'")
    text = re.sub(r"\s+", " ", text)
    return text.strip().rstrip(".,;:!?").casefold()


def _normalized_heading_lines(body: str) -> set[str]:
    return {
        normalized
        for line in body.splitlines()
        if _is_heading_like_line(line) and (normalized := _normalize_heading(line))
    }


def _is_heading_like_line(line: str) -> bool:
    """Return whether a line looks like a heading rather than prose."""
    stripped = line.strip()
    if not stripped:
        return False
    if stripped.startswith("#"):
        return True
    if stripped.startswith((">", "![", "|", "- [")):
        return False
    if len(stripped) > 120:
        return False
    if re.search(r"[.!?]\s*$", stripped):
        return False

    words = stripped.split()
    if len(words) > 12:
        return False

    letters = [char for char in stripped if char.isalpha()]
    if not letters:
        return False
    upper_ratio = sum(1 for char in letters if char.isupper()) / len(letters)
    if upper_ratio >= 0.55:
        return True

    title_words = [word for word in words if any(char.isalpha() for char in word)]
    if not title_words or len(title_words) > 8:
        return False
    starts_upper = sum(1 for word in title_words if word[:1].isupper())
    return starts_upper >= max(1, len(title_words) // 2)


def _following_same_page_siblings(tree: SectionTree) -> dict[str, list[str]]:
    parent_children: dict[str | None, list[str]] = {None: list(tree.root_ids)}
    for section_id, node in tree.nodes.items():
        if node.children:
            parent_children[section_id] = list(node.children)

    following: dict[str, list[str]] = {}
    for child_ids in parent_children.values():
        for i, section_id in enumerate(child_ids):
            node = tree.nodes[section_id]
            later_same_page = [
                later_id
                for later_id in child_ids[i + 1:]
                if tree.nodes[later_id].pdf_page_start == node.pdf_page_start
            ]
            if later_same_page:
                following[section_id] = later_same_page
    return following
