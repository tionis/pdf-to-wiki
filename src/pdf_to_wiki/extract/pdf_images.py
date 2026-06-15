"""Image extraction from PDFs — save images to wiki assets directory.

Extracts images from PDF pages and saves them as PNG files in the
wiki's assets directory. Matches Marker's image references
(`_page_N_Picture_X.jpeg`) with actual images extracted from
corresponding PDF pages using PyMuPDF.

This module works alongside Marker's Markdown output, which contains
image references like `![](_page_0_Picture_0.jpeg)`. Since Marker
provides the images as PIL objects only during a full re-conversion
(which is expensive), we extract them independently via PyMuPDF.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import fitz

from pdf_to_wiki.logging import get_logger

logger = get_logger(__name__)

_IMAGE_EXTENSIONS = (".png", ".jpeg", ".jpg", ".webp", ".jpx", ".jp2")


def extract_pdf_images(
    pdf_path: str,
    source_id: str,
    output_dir: Path,
    books_dir: str = "books",
) -> dict[str, str]:
    """Extract images from a PDF and save them to the wiki assets directory.

    Uses PyMuPDF to extract images from each page and saves them as PNG.
    The filenames are derived from Marker's naming convention
    (_page_N_Picture_X.jpeg) and matched by page position.

    Images are saved in books/source_id/.assets/ (hidden directory)
    alongside the book's Markdown files.

    Args:
        pdf_path: Path to the PDF file.
        source_id: The PDF source ID for namespacing.
        output_dir: The wiki output directory.
        books_dir: The books directory name (default 'books').

    Returns:
        Dict mapping Marker-style filenames (e.g., '_page_0_Picture_0.jpeg')
        to relative paths from the wiki root (e.g., 'assets/source_id/page_0_picture_0.png').
    """
    assets_dir = output_dir / books_dir / source_id / ".assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    doc = fitz.open(pdf_path)
    image_map: dict[str, str] = {}
    seen_hashes: dict[str, str] = {}  # Deduplicate by content hash

    for page_num in range(len(doc)):
        page = doc[page_num]
        images = page.get_images(full=True)

        for img_idx, img_info in enumerate(images):
            xref = img_info[0]

            # Extract image using PyMuPDF
            try:
                base_image = doc.extract_image(xref)
            except Exception:
                continue

            if base_image is None:
                continue

            image_bytes = base_image["image"]
            image_ext = base_image.get("ext", "png")

            # Deduplicate by content hash
            content_hash = hashlib.sha256(image_bytes).hexdigest()[:16]
            if content_hash in seen_hashes:
                # Reference the already-saved file
                marker_name = f"_page_{page_num}_Picture_{img_idx}.jpeg"
                image_map[marker_name] = seen_hashes[content_hash]
                continue

            # Save as PNG when Pillow can decode the source. If it cannot,
            # preserve the original image bytes and extension, and make the
            # image map point at the file that actually exists.
            save_path = assets_dir / f"page_{page_num}_picture_{img_idx}.png"

            # Convert to PNG if needed
            try:
                from PIL import Image
                import io
                img = Image.open(io.BytesIO(image_bytes))
                img.save(str(save_path), "PNG")
            except ImportError:
                # PIL not available — save raw bytes with original extension
                save_path = assets_dir / f"page_{page_num}_picture_{img_idx}.{image_ext}"
                save_path.write_bytes(image_bytes)
            except Exception as e:
                save_path = assets_dir / f"page_{page_num}_picture_{img_idx}.{image_ext}"
                try:
                    save_path.write_bytes(image_bytes)
                except Exception:
                    logger.debug(f"Skipping image page_{page_num}_picture_{img_idx}: {e}")
                    continue

            # Relative path from wiki root
            rel_path = f"assets/{source_id}/{save_path.name}"

            # Map both the Marker filename pattern and variants
            marker_name = f"_page_{page_num}_Picture_{img_idx}.jpeg"
            image_map[marker_name] = rel_path
            # Also map without leading underscore and with Figure
            alt_name = f"_page_{page_num}_Figure_{img_idx}.jpeg"
            image_map[alt_name] = rel_path
            # Map .jpeg extension to .png in case Marker references differ
            marker_png = f"_page_{page_num}_Picture_{img_idx}.png"
            image_map[marker_png] = rel_path

            seen_hashes[content_hash] = rel_path

    doc.close()

    if image_map:
        logger.info(f"Extracted {len(set(image_map.values()))} unique images ({len(image_map)} references) from {pdf_path}")
    else:
        logger.info(f"No images extracted from {pdf_path}")

    return image_map


def resolve_asset_filename(assets_dir: Path, filename: str) -> str | None:
    """Return an existing asset filename matching filename, with fallbacks.

    Cached image maps and BlobForge/PyMuPDF asset imports can disagree on
    extension (`.png` in the map, `.jpeg` on disk). Marker-style names such as
    `_page_12_Picture_0.jpeg` may also need normalizing to
    `page_12_picture_0.jpeg`.
    """
    direct = assets_dir / filename
    if direct.exists():
        return filename

    candidates: list[str] = []
    path = Path(filename)

    # Same stem, different common image extension.
    candidates.extend(f"{path.stem}{ext}" for ext in _IMAGE_EXTENSIONS)

    marker_match = re.match(
        r"_?page_(\d+)_(?:Picture|Figure|picture|figure)_(\d+)(?:\.[A-Za-z0-9]+)?$",
        filename,
    )
    if marker_match:
        page_num, img_idx = marker_match.groups()
        normalized_stem = f"page_{page_num}_picture_{img_idx}"
        candidates.extend(f"{normalized_stem}{ext}" for ext in _IMAGE_EXTENSIONS)
        # Last-resort same-page fallback mirrors the extraction-time matching.
        candidates.extend(sorted(p.name for p in assets_dir.glob(f"page_{page_num}_picture_*")))
        # Marker and PyMuPDF occasionally disagree on page numbering by a
        # couple of pages, especially around front matter or inserted art
        # pages. Prefer the closest extracted asset over leaving a broken
        # image reference in emitted Markdown.
        page_index = int(page_num)
        for offset in (1, -1, 2, -2):
            nearby_page = page_index + offset
            if nearby_page < 0:
                continue
            candidates.extend(sorted(p.name for p in assets_dir.glob(f"page_{nearby_page}_picture_*")))

    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if (assets_dir / candidate).exists():
            return candidate

    return None


def repair_image_map_paths(
    image_map: dict[str, str],
    output_dir: Path,
    source_id: str,
    books_dir: str = "books",
) -> tuple[dict[str, str], bool, int]:
    """Repair stale image-map paths against files currently in .assets.

    Returns `(repaired_map, all_targets_exist, changed_count)`.
    """
    assets_dir = output_dir / books_dir / source_id / ".assets"
    repaired: dict[str, str] = {}
    changed = 0
    missing = 0

    for key, rel_path in image_map.items():
        filename = Path(rel_path).name
        resolved = resolve_asset_filename(assets_dir, filename)
        if resolved is None:
            missing += 1
            repaired[key] = rel_path
            continue

        new_rel_path = f"assets/{source_id}/{resolved}"
        if new_rel_path != rel_path:
            changed += 1
        repaired[key] = new_rel_path

    return repaired, missing == 0, changed


def rewrite_image_refs_in_sections(
    extracted: dict[str, str],
    image_map: dict[str, str],
) -> dict[str, str]:
    """Rewrite Marker image references in extracted section text.

    Converts references like ![](_page_0_Picture_0.jpeg) to
    proper relative paths like ![](../assets/source_id/page_0_picture_0.png).

    This rewrites to wiki-root-relative paths (assets/...), which
    are later made note-relative during emission.

    Args:
        extracted: Dict mapping section_id → extracted text with image refs.
        image_map: Dict mapping Marker filenames to wiki-root-relative paths.

    Returns:
        Updated dict with rewritten image references.
    """
    if not image_map:
        return extracted

    result: dict[str, str] = {}
    for section_id, text in extracted.items():
        result[section_id] = _rewrite_refs(text, image_map)

    return result


def _rewrite_refs(text: str, image_map: dict[str, str]) -> str:
    """Rewrite image references in a single text block."""

    def _replace(m):
        alt_text = m.group(1)
        original_ref = m.group(2)

        if original_ref in image_map:
            new_path = image_map[original_ref]
            return f"![{alt_text}]({new_path})"

        # Try without leading underscore
        clean_ref = original_ref.lstrip("_")
        for orig_key, new_path in image_map.items():
            if orig_key.lstrip("_") == clean_ref:
                return f"![{alt_text}]({new_path})"

        # Fallback: find any image from the same Marker page
        # Marker _page_N references don't correspond directly to PDF page N,
        # but we can look up any mapping entry that starts with _page_N_
        page_match = re.match(r"_page_(\d+)", original_ref)
        if page_match:
            page_num = page_match.group(1)
            prefix = f"_page_{page_num}_"
            for key, path in image_map.items():
                if key.startswith(prefix):
                    logger.debug(f"Fallback image match: {original_ref} -> {path}")
                    return f"![{alt_text}]({path})"

        # No match — leave as-is (broken reference)
        return m.group(0)

    return re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", _replace, text)
