"""Repair and normalization pipeline for extracted text.

Applies deterministic fixes to extracted text before emission:

1. OCR word-break repair (split words like "vio lence" → "violence")
2. Heading normalization (strip Markdown formatting from headings)
3. Bullet list normalization (standardize bullet characters)
4. Page reference detection and annotation (for future wiki-link rewriting)
5. Whitespace and paragraph normalization
"""

from __future__ import annotations

import re
from pdf_to_wiki.logging import get_logger

logger = get_logger(__name__)


def repair_text(
    text: str,
    tree: "SectionTree | None" = None,
    current_note_path: str | None = None,
    dingbat_manifest: dict[str, list[str]] | None = None,
) -> str:
    """Apply all repair/normalization steps to extracted text."""
    text = clean_marker_artifacts(text)
    text = remap_dingbat_bullets(text, dingbat_manifest=dingbat_manifest)
    text = strip_running_headers(text)
    text = fix_ocr_word_breaks(text)
    text = normalize_bullets(text)
    text = normalize_whitespace(text)
    text = annotate_page_references(text)
    # Page reference rewriting requires section tree context
    if tree is not None:
        from pdf_to_wiki.repair.rewrite_refs import rewrite_page_references
        text = rewrite_page_references(
            text,
            tree,
            current_note_path=current_note_path,
            keep_unresolved=False,
        )
    return text


def clean_marker_artifacts(text: str) -> str:
    """Remove Marker-specific HTML artifacts from extracted text.

    Marker inserts:
    - Page-anchor spans like <span id="page-42-0"></span>
    - Page-reference links like [\\(p.21\\)](#page-21-0)

    The page-anchor spans are stripped entirely. The page-reference links
    are unwrapped — the link text (e.g., "p. 21") is preserved as plain
    text so that annotate_page_references() can later convert it to
    {{page-ref:21}} and then to a proper Markdown relative link.

    Without this unwrapping, the page-ref annotation would nest inside
    the Marker link, producing malformed output like:
      [[Momentum](momentum.md)](#page-21-0)
    """
    # Unwrap Marker page-reference links: [\(p.21\)](#page-21-0) → p.21
    # These have the form [(...\(text)p. NUM\)...](#page-N-X)
    # The link text usually contains escaped parens and a page ref.
    # We extract just the page reference portion.
    def _unwrap_page_ref(m):
        link_text = m.group(1)
        # Remove backslash-escaped parens: \( and \)
        link_text = link_text.replace('\\(', '').replace('\\)', '')
        # Strip outer whitespace
        link_text = link_text.strip()
        # Remove leading/trailing punctuation that was part of the wrapper
        link_text = link_text.strip('().')
        return link_text

    # Match links with #page- anchors — these are Marker page refs
    # Pattern: [link_text](#page-N-M) where link_text may contain \( \)
    text = re.sub(
        r'\[([^]]*?)\]\(#page-\d+-\d+\)',
        _unwrap_page_ref,
        text,
    )

    # Remove page-anchor spans (self-closing or empty)
    text = re.sub(r'<span\s+id="page-\d+-\d+"\s*>\s*</span>', '', text)
    # Remove any leftover empty span tags
    text = re.sub(r'<span\s*>\s*</span>', '', text)

    # Convert <br> in pipe tables to " / " for broad Markdown compatibility.
    # Marker inserts <br> for multi-line content within pipe-table cells,
    # e.g., | Fragile<br>Volatile |. GitHub renders <br> in tables, but
    # many other Markdown renderers do not. Converting to " / " preserves
    # the multi-value semantics while working in all renderers.
    # Only replace <br> that appears within pipe-table rows (lines
    # containing | delimiters), not in general HTML content.
    def _br_in_table(line):
        if '|' not in line:
            return line
        return re.sub(r'<br\s*/?>', ' / ', line, flags=re.IGNORECASE)

    text = '\n'.join(_br_in_table(line) for line in text.split('\n'))
    return text


def fix_ocr_word_breaks(text: str) -> str:
    """Fix OCR-induced word breaks where a word is split with a space.

    Pattern: lowercase letter + space + lowercase letter (within same line)
    when the two halves form a known compound or when no dictionary is
    available, check if removing the space produces a valid word.

    Heuristic: If a line contains a pattern like "vio lence" or "accom plish"
    where both halves are lowercase and short (≤4 chars for the first half),
    try joining them. We're conservative — only join when:
    - First part is ≤5 chars
    - Second part continues immediately (no punctuation between)
    - Both parts are all-lowercase
    """
    # Pattern: word fragment (lowercase, 2-5 chars) + space + continuation (lowercase, 3+ chars)
    # Only apply when the fragment + continuation forms a plausible word.
    # We use a conservative approach: only fix common OCR split patterns.

    # Common OCR word-break patterns from Marker
    # These are suffixes that get split by OCR column/line detection
def fix_ocr_word_breaks(text: str) -> str:
    """Fix OCR-induced word breaks where a word is split with a space.

    Pattern: lowercase letter + space + lowercase letter (within same line)
    when the two halves form a known compound or when no dictionary is
    available, check if removing the space produces a valid word.

    Heuristic: If a line contains a pattern like "vio lence" or "accom plish"
    where both halves are lowercase and short, try joining them. We use
    suffix-based rules and verify the joined result is all-alpha lowercase.
    """
    # Pattern: word fragment (lowercase, 2-7 chars) + space + suffix (lowercase)
    # Only apply when the suffix is a known word-ending pattern.
    # IMPORTANT: suffixes must match only as complete suffixes, not prefixes.
    # E.g., "al" matches "also" prefix, so we require the combined word
    # to end at a word boundary.

    common_splits = [
        # -tion splits (2-7 char prefix)
        (r"(\w{2,7})\s+(tion|tions|tive|tively)\b", r"\1\2"),
        # -lence/-rence splits (violence, reference, difference, etc.)
        (r"(\w{2,7})\s+(lence|rence|sion|sure|plish|nish|tish|lish)\b", r"\1\2"),
        # -ment splits
        (r"(\w{3,7})\s+(ment|ments|mental)\b", r"\1\2"),
        # -ence/-ance splits
        (r"(\w{3,7})\s+(ence|ences|ance|ances)\b", r"\1\2"),
        # -ous/-ive splits
        (r"(\w{3,7})\s+(ous|ously|ive|ively|ivity)\b", r"\1\2"),
        # -able/-ible splits
        (r"(\w{3,7})\s+(able|ably|ible|ibly)\b", r"\1\2"),
        # -al/-ar splits — require \b to avoid matching "al" in "also"
        (r"(\w{3,7})\s+(ally)\b", r"\1\2"),  # only "ally" (not bare "al")
        (r"(\w{3,7})\s+(arly)\b", r"\1\2"),    # only "arly"
        # -ly splits on common adverbs (requires word boundary after)
        (r"(\w{3,8})\s+(ly)\b", r"\1\2"),
        # -ing splits
        (r"(\w{3,7})\s+(ing|ingly|ation|ations)\b", r"\1\2"),
        # -er/-est splits
        (r"(\w{3,7})\s+(er|ers|est)\b", r"\1\2"),
        # -ed splits
        (r"(\w{3,7})\s+(ed|edly|ening)\b", r"\1\2"),
        # -ful/-less splits
        (r"(\w{3,7})\s+(ful|fully|less|lessly)\b", r"\1\2"),
        # -ness splits
        (r"(\w{3,7})\s+(ness|nesses)\b", r"\1\2"),
        # -ize/-ise splits
        (r"(\w{3,7})\s+(ize|ized|izes|ise|ised|ises)\b", r"\1\2"),
    ]

    # Additional common English word splits that don't fit suffix patterns
    specific_splits = [
        # -ant/-ent adjective splits
        (r"(import)\s+(ant)\b", r"\1\2"),
        (r"(import)\s+(ance)\b", r"\1\2"),
        # -counter splits
        (r"(\ben)\s+(counter)\b", r"\1\2"),
        (r"(\bdis)\s+(count)\b", r"\1\2"),
        # -sider splits
        (r"(\bcon)\s+(sider)\b", r"\1\2"),
        (r"(\bcon)\s+(sideration)\b", r"\1\2"),
        # -petition splits
        (r"(\bcom)\s+(petition)\b", r"\1\2"),
        # -pelling splits
        (r"(\brap)\s+(pelling)\b", r"\1\2"),
        (r"(\bspell)\s+(ing)\b", r"\1\2"),
        # -less adjectives — but "much less" is two words, don't join
        (r"(end)\s+(less)\b", r"\1\2"),
        (r"(regard)\s+(less)\b", r"\1\2"),
        # -lish verbs
        (r"(\bestab)\s+(lish)\b", r"\1\2"),
        (r"(\bpun)\s+(lish)\b", r"\1\2"),
        # Common short-word splits
        (r"(\bhow)\s+(ever)\b", r"\1\2"),
        (r"(\bnever)\s+(the)\s+(less)\b", r"\1\2\3"),
        (r"(\bwhat)\s+(ever)\b", r"\1\2"),
        (r"(\bwhere)\s+(ever)\b", r"\1\2"),
        # -nish verbs
        (r"(\bfur)\s+(nish)\b", r"\1\2"),
        (r"(\bvan)\s+(ish)\b", r"\1\2"),
        # -plish
        (r"(\baccom)\s+(plish)\b", r"\1\2"),
        # Word-internal splits (common in OCR)
        (r"(\bcharac)\s+(ter)\b", r"\1\2"),
        (r"(\bcharac)\s+(ters)\b", r"\1\2"),
        (r"(\bfor)\s+(ward)\b", r"\1\2"),
        (r"(\bel)\s+(ement)\b", r"\1\2"),     # "el ement"
        (r"(\bel)\s+(ements)\b", r"\1\2"),   # "el ements"
    ]

    # Exclusions: word pairs that look like suffix splits but are real words
    exclusions = {
        "much less", "much lessly",
        "will less", "with less",
    }

    result = text
    for pattern, replacement in common_splits + specific_splits:
        # Only apply within lines (not across paragraphs)
        # Use a function to check that both sides are lowercase
        def _rejoin(m):
            prefix = m.group(1)
            suffix = m.group(2)
            # Only rejoin if prefix+suffix looks like a word (all lowercase, no space)
            joined = prefix + suffix
            # Skip if the original pair is in our exclusion list
            if f"{prefix} {suffix}" in exclusions:
                return m.group(0)  # Keep original
            if joined.isalpha() and joined.islower():
                return joined
            return m.group(0)  # Keep original

        result = re.sub(pattern, _rejoin, result)

    return result


def remap_dingbat_bullets(text: str, dingbat_manifest: dict[str, list[str]] | None = None) -> str:
    """Remap dingbat font characters that survived Marker extraction.

    When Marker processes PDFs that use symbol/dingbat fonts like
    FantasyRPGDings, it extracts the character code (e.g., 'Y') instead
    of the visual glyph (e.g., '•'). The PyMuPDF engine handles this
    at span level via DINGBATS_FONT_MAP, but Marker doesn't preserve
    font information.

    If a dingbat_manifest is provided (extracted from PyMuPDF font analysis
    of the source PDF), it is used to determine which characters need
    replacement and what they map to. This is robust — it's based on
    actual font data from the PDF, not heuristics.

    Without a manifest, the function applies heuristic pattern matching
    for the most common dingbat case (FantasyRPGDings 'Y' → '•').
    """
    # Determine character replacements
    if dingbat_manifest is not None:
        # Use the manifest from PyMuPDF font analysis
        # E.g., {"Y": ["\u2022"]}
        # Empty manifest (no dingbats found) means no remapping
        replacements = {
            ch: repls[0] for ch, repls in dingbat_manifest.items() if repls
        }
    else:
        # Fallback heuristic: FantasyRPGDings 'Y' = bullet (•)
        replacements = {'Y': '\u2022'}

    for dingbat_char, replacement in replacements.items():
        # Pattern 1: List item '- Y ' or '- YY ' at line start
        # Matches: '- Y **Bold text**', '- Y Some text'
        # Does NOT match: '- Yes,', '- You', '- Your' (common English words)
        text = re.sub(
            r'^(- )(' + re.escape(dingbat_char) + r'+)(?=\s|$)',
            lambda m, r=replacement: m.group(1) + r * len(m.group(2)),
            text,
            flags=re.MULTILINE,
        )

        # Pattern 2: Dot-rating in parentheses: '(Y)', '(YY)', '(YYY)'
        # Common in TTRPG content: "Ambusher (Y)", "Sprinter (YY)"
        text = re.sub(
            r'\((' + re.escape(dingbat_char) + r'+)\)',
            lambda m, r=replacement: '(' + r * len(m.group(1)) + ')',
            text,
        )

        # Pattern 3: Dot-rating range: '(Y to YYY)', '(Y-YYY)'
        text = re.sub(
            r'\((' + re.escape(dingbat_char) + r'+)\s+to\s+(' + re.escape(dingbat_char) + r'+)\)',
            lambda m, r=replacement: '(' + r * len(m.group(1)) + ' to ' + r * len(m.group(2)) + ')',
            text,
        )

    return text


def normalize_bullets(text: str) -> str:
    """Normalize bullet list markers to standard Markdown.

    Converts various bullet characters (•, ◦, ▪, ►, ‣, etc.) to
    standard Markdown `-` or `*` bullets, preserving indentation.

    When a line starts with multiple bullet characters (e.g., •• or •••),
    these are dot ratings (common in TTRPGs) — the first • becomes the
    list marker and subsequent • characters are preserved as ratings.
    """
    # Map of bullet characters to Markdown equivalents
    bullet_chars = "•◦▪►‣▸▹●○◎"
    bullet_re = re.compile(
        r"^(\s*)([" + re.escape(bullet_chars) + r"])([" + re.escape(bullet_chars) + r"]*)\s*",
        re.MULTILINE,
    )

    def _replace_bullet(m):
        indent = m.group(1)
        first_bullet = m.group(2)  # First bullet char (list marker)
        extra_dots = m.group(3)     # Additional bullet chars (dot rating)
        if extra_dots:
            # Multiple bullet chars = dot rating (••, •••, etc.)
            # First char becomes list marker, rest preserved as rating
            return f"{indent}- {extra_dots} "
        else:
            return f"{indent}- "

    return bullet_re.sub(_replace_bullet, text)


def normalize_whitespace(text: str) -> str:
    """Normalize whitespace in extracted text.

    - Collapse runs of 2+ blank lines to 1 (i.e., max one blank line between paragraphs)
    - Strip trailing whitespace from lines
    - Ensure file ends with single newline
    """
    lines = text.split("\n")
    result: list[str] = []
    blank_count = 0

    for line in lines:
        stripped = line.rstrip()

        if not stripped:
            blank_count += 1
            if blank_count <= 1:
                result.append("")
        else:
            blank_count = 0
            result.append(stripped)

    return "\n".join(result).strip() + "\n"


def strip_running_headers(text: str) -> str:
    """Remove PDF running headers from extracted text.

    Some publishers use distinctive markup for running chapter headers
    that survive header/footer detection. Known patterns:

    - `\u003e\u003e CHAPTER NAME \u003c\u003c` — Shadowrun / Catalyst Game Labs uses
      `\u003e\u003e GAMEMASTER ADVICE \u003c\u003c`, `\u003e\u003e COMBAT \u003c\u003c`, etc.
      These appear at the top of pages as running section indicators.
    """
    # Strip >> TEXT << running headers (Shadowrun/Catalyst)
    text = re.sub(r'^\s*>>\s+.+?\s+<<\s*$', '', text, flags=re.MULTILINE)
    return text


def annotate_page_references(text: str) -> str:
    """Detect and annotate page references like 'p. 43' or 'see page 12'.

    Wraps references in a special annotation format for later wiki-link
    rewriting: {{page-ref:43}} becomes a link to the relevant section.

    This is a detection/annotation step. The actual wiki-link rewriting
    requires the section tree context and is done in a later step.

    Handles both standalone references ("see p. 43") and joined references
    where a game term runs into the page indicator ("Parkourp. 48").
    The joined pattern is common in Marker output where bold game terms
    are adjacent to page references with no separating space.
    """
    result = text

    # Pre-processing: separate joined Capitalized-term + page-ref patterns
    # E.g., "Parkourp. 48" → "Parkour p. 48", "Crack Driverp. 47" → "Crack Driver p. 47"
    # Only matches when the preceding word starts with uppercase (game term),
    # which avoids false positives like "map. 12" (sentence period).
    result = re.sub(
        r"([A-Z]\w*?)p\.\s*(\d+(?:\s*[-–]\s*\d+)?)\b",
        r"\1 p. \2",
        result,
    )

    # Pattern: "p. NN", "pp. NN-NN", "see page NN", "on page NN"
    patterns = [
        # "p. NN" or "pp. NN-NN"
        (r"\b[pP]{1,2}\.\s*(\d+(?:\s*[-–]\s*\d+)?)\b", r"{{page-ref:\1}}"),
        # "see page NN" or "on page NN"
        (r"\b(?:see|on|at|to)\s+page\s+(\d+)\b", r"{{page-ref:\1}}"),
    ]

    for pattern, replacement in patterns:
        result = re.sub(pattern, replacement, result, flags=re.IGNORECASE)

    return result
