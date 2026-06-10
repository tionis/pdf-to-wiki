"""Import BlobForge conversion output into the pdf-to-wiki pipeline.

BlobForge (https://github.com/tionis/blobforge) runs Marker on distributed
workers and stores results as zip archives in S3. Each zip contains:
  - content.md  (raw Marker full-PDF output)
  - assets/     (extracted images)
  - info.json   (metadata: hash, filename, tags, marker version)

This module provides the import path: place BlobForge's Marker output into
the pdf-to-wiki artifact store and skip the expensive Marker conversion step
when running `build`. The rest of the pipeline (TOC extraction, section tree
construction, heading splitting, repair, emission, validation) runs normally.

Usage:
  # From BlobForge S3, using the PDF's SHA-256 hash:
  pdf-to-wiki import-blobforge /path/to/source.pdf

  # From a BlobForge conversion zip:
  pdf-to-wiki import-blobforge /path/to/source.pdf --zip /path/to/hash.zip

  # From an already-extracted content.md:
  pdf-to-wiki import-blobforge /path/to/source.pdf --markdown /path/to/content.md

  # Then run the build (Marker conversion is skipped, cached output used):
  pdf-to-wiki build SOURCE_ID --engine marker
"""

from __future__ import annotations

import json
import os
import re
import zipfile
from pathlib import Path
from typing import Any

from pdf_to_wiki.cache.artifact_store import ArtifactStore
from pdf_to_wiki.config import WikiConfig
from pdf_to_wiki.logging import get_logger

logger = get_logger(__name__)

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def import_blobforge(
    pdf_path: str,
    config: WikiConfig,
    zip_path: str | None = None,
    markdown_path: str | None = None,
    force: bool = False,
    s3_client: Any | None = None,
    s3_prefix_done: str | None = None,
) -> dict:
    """Import a BlobForge conversion into the pdf-to-wiki pipeline.

    Places the BlobForge Marker output into the artifact store as
    `marker_full_md.md`, which causes the pdf-to-wiki Marker engine
    to skip conversion and use the cached output.

    Args:
        pdf_path: Path to the original PDF file (needed for TOC extraction).
        config: Pipeline configuration.
        zip_path: Path to a BlobForge conversion zip (contains content.md).
        markdown_path: Path to an already-extracted content.md file.
        force: Overwrite existing marker_full_md.md if it exists.
        s3_client: Optional test/client injection with exists() and download_file().
        s3_prefix_done: Optional BlobForge done-store prefix override.

    Returns:
        Dict with import status and metadata.
    """
    if zip_path and markdown_path:
        raise ValueError("Provide only one of --zip or --markdown")

    # Step 1: Register the PDF (needed for TOC extraction, page labels, etc.)
    from pdf_to_wiki.ingest.register_pdf import register_pdf

    source = register_pdf(pdf_path, config, force=force)
    source_id = source.source_id
    sha256 = source.sha256
    logger.info(f"Registered PDF: {source_id} ({source.page_count} pages)")

    # Step 2: Skip before reading/downloading if the cached Marker output exists.
    artifacts = ArtifactStore(config.resolved_artifact_dir())
    marker_artifact_path = artifacts.artifact_path(sha256, "marker_full_md", suffix=".md")
    existing_md = artifacts.load_text(sha256, "marker_full_md", suffix=".md")
    if existing_md is not None and not force:
        logger.warning(
            f"Marker artifact already exists for {source_id} "
            f"({len(existing_md):,} chars). Use --force to overwrite."
        )
        return {
            "source_id": source_id,
            "status": "skipped_existing",
            "chars": len(existing_md),
            "message": "Marker artifact already exists; use --force to overwrite",
        }

    # Step 3: Read the Marker Markdown content from a local path or BlobForge S3.
    temp_zip_path: Path | None = None
    blobforge_key: str | None = None
    try:
        if not zip_path and not markdown_path:
            temp_zip_path, blobforge_key = _download_blobforge_zip_from_s3(
                sha256,
                s3_client=s3_client,
                s3_prefix_done=s3_prefix_done,
            )
            zip_path = str(temp_zip_path)

        if zip_path:
            content_md, info = _read_from_zip(zip_path)
        else:
            content_md = Path(markdown_path).read_text(encoding="utf-8")
            info = {}

        if not content_md.strip():
            raise ValueError("No content found in BlobForge output (empty content.md)")

        logger.info(f"Read BlobForge output: {len(content_md):,} chars")

        # Step 4: Place the Marker output as the cached artifact.
        artifacts.save_text(sha256, "marker_full_md", content_md, suffix=".md")
        logger.info(f"Cached Marker output: {len(content_md):,} chars → {marker_artifact_path}")

        # Step 5: Also extract images from the zip if available.
        image_count = 0
        if zip_path:
            image_count = _extract_images_from_zip(zip_path, source_id, config)

        # Step 6: Save info.json as a blobforge_info artifact (for reference).
        if blobforge_key:
            info = dict(info)
            info.setdefault("hash", sha256)
            info.setdefault("s3_key", blobforge_key)
        if info:
            artifacts.save_json(sha256, "blobforge_info", info)
            logger.info(f"Saved BlobForge metadata: {list(info.keys())}")
    finally:
        if temp_zip_path is not None:
            temp_zip_path.unlink(missing_ok=True)

    return {
        "source_id": source_id,
        "status": "imported",
        "chars": len(content_md),
        "images": image_count,
        "blobforge_key": blobforge_key,
        "message": (
            f"Imported {len(content_md):,} chars from BlobForge. "
            f"Run 'pdf-to-wiki build {source_id} --engine marker' to complete the pipeline."
        ),
    }


def _read_from_zip(zip_path: str) -> tuple[str, dict]:
    """Read content.md and info.json from a BlobForge conversion zip.

    Returns:
        Tuple of (markdown_text, info_dict).
    """
    md_text = ""
    info = {}

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()

        # Read content.md
        if "content.md" in names:
            md_text = zf.read("content.md").decode("utf-8", errors="replace")
        else:
            # Try to find any .md file
            md_files = [n for n in names if n.endswith(".md")]
            if md_files:
                md_text = zf.read(md_files[0]).decode("utf-8", errors="replace")
                logger.warning(f"No content.md found; using {md_files[0]} instead")

        # Read info.json
        if "info.json" in names:
            try:
                info = json.loads(zf.read("info.json").decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                logger.warning("Could not parse info.json from zip")

    return md_text, info


def _extract_images_from_zip(
    zip_path: str,
    source_id: str,
    config: WikiConfig,
) -> int:
    """Extract images from a BlobForge zip into the wiki assets directory.

    BlobForge saves images under `assets/` in the zip. We translate
    them to `books/<source_id>/.assets/` in the wiki output directory.

    Note: pdf-to-wiki normally extracts images via PyMuPDF (which gives
    better deduplication). This extraction is provided as a fallback
    when the original PDF is unavailable or PyMuPDF extraction fails.

    Returns:
        Number of images extracted.
    """
    import shutil

    output_dir = config.resolved_output_dir()
    assets_dir = output_dir / config.books_dir / source_id / ".assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    count = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        for name in zf.namelist():
            # Match assets/* entries
            if not name.startswith("assets/"):
                continue
            if name.endswith("/"):
                continue

            # Get just the filename part
            filename = name[len("assets/"):]
            if not filename or filename.startswith("..") or "/" in filename:
                continue

            # Convert image extension to .png for consistency
            # (BlobForge may save as .jpeg or .png)
            target = assets_dir / filename

            with zf.open(name) as src:
                with open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            count += 1

    if count:
        logger.info(f"Extracted {count} images from BlobForge zip to {assets_dir}")

    return count


def import_from_s3(
    pdf_path: str,
    file_hash: str | None,
    config: WikiConfig,
    force: bool = False,
    s3_client: Any | None = None,
    s3_prefix_done: str | None = None,
) -> dict:
    """Import a BlobForge conversion from S3 by downloading the zip.

    This connects to the BlobForge S3 bucket, downloads the completed
    conversion zip, and imports it. Requires BlobForge S3 credentials
    to be configured (environment variables or blobforge config).

    Args:
        pdf_path: Path to the original PDF file.
        file_hash: SHA-256 hash of the PDF (as used by BlobForge). If None,
            the PDF is registered and its SHA-256 hash is used.
        config: pdf-to-wiki pipeline configuration.
        force: Overwrite existing artifacts.
        s3_client: Optional test/client injection with exists() and download_file().
        s3_prefix_done: Optional BlobForge done-store prefix override.

    Returns:
        Dict with import status and metadata.
    """
    if file_hash is None:
        return import_blobforge(
            pdf_path=pdf_path,
            config=config,
            force=force,
            s3_client=s3_client,
            s3_prefix_done=s3_prefix_done,
        )

    temp_zip_path, _done_key = _download_blobforge_zip_from_s3(
        file_hash,
        s3_client=s3_client,
        s3_prefix_done=s3_prefix_done,
    )

    try:
        logger.info(f"Downloaded BlobForge conversion: {temp_zip_path}")
        return import_blobforge(
            pdf_path,
            config,
            zip_path=str(temp_zip_path),
            force=force,
        )
    finally:
        temp_zip_path.unlink(missing_ok=True)


def _download_blobforge_zip_from_s3(
    file_hash: str,
    s3_client: Any | None = None,
    s3_prefix_done: str | None = None,
) -> tuple[Path, str]:
    """Download a BlobForge conversion zip from S3 and return its temp path."""
    import tempfile

    normalized_hash = _normalize_sha256(file_hash)
    client = s3_client or _create_blobforge_s3_client()
    done_key = f"{_blobforge_done_prefix(s3_prefix_done)}/{normalized_hash}.zip"

    if not client.exists(done_key):
        raise FileNotFoundError(
            f"No completed BlobForge conversion found for hash {normalized_hash[:12]}... "
            f"at {done_key}"
        )

    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
        tmp_path = tmp.name

    client.download_file(done_key, tmp_path)
    logger.info(f"Downloaded BlobForge conversion from {done_key}")
    return Path(tmp_path), done_key


def _normalize_sha256(file_hash: str) -> str:
    """Validate and normalize a SHA-256 hash."""
    normalized = file_hash.strip().lower()
    if not _SHA256_RE.match(normalized):
        raise ValueError(f"Expected a 64-character SHA-256 hash, got {file_hash!r}")
    return normalized


def _blobforge_done_prefix(s3_prefix_done: str | None = None) -> str:
    """Return BlobForge's completed-output prefix from override or env vars."""
    if s3_prefix_done:
        return s3_prefix_done.rstrip("/")

    prefix = os.getenv("BLOBFORGE_S3_PREFIX", "pdf/")
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    return f"{prefix}store/out"


def _create_blobforge_s3_client() -> Any:
    """Create a BlobForge-compatible S3 client from BLOBFORGE_* env vars."""
    try:
        return _EnvBlobForgeS3Client()
    except ImportError as boto_error:
        try:
            from blobforge.s3_client import S3Client
        except ImportError:
            raise ImportError(
                "BlobForge S3 import requires boto3 or the blobforge package. "
                "Install one of them, or pass --zip/--markdown explicitly."
            ) from boto_error
        return S3Client()


class _EnvBlobForgeS3Client:
    """Minimal BlobForge S3 client using BLOBFORGE_S3_* env vars."""

    def __init__(self) -> None:
        try:
            import boto3
            import botocore.exceptions
        except ImportError as exc:
            raise ImportError("boto3 is not installed") from exc

        self.bucket = os.getenv("BLOBFORGE_S3_BUCKET", "blobforge")
        kwargs: dict[str, str] = {
            "region_name": os.getenv("BLOBFORGE_S3_REGION", "us-east-1"),
        }
        access_key = os.getenv("BLOBFORGE_S3_ACCESS_KEY_ID")
        secret_key = os.getenv("BLOBFORGE_S3_SECRET_ACCESS_KEY")
        endpoint_url = os.getenv("BLOBFORGE_S3_ENDPOINT_URL")
        if access_key:
            kwargs["aws_access_key_id"] = access_key
        if secret_key:
            kwargs["aws_secret_access_key"] = secret_key
        if endpoint_url:
            kwargs["endpoint_url"] = endpoint_url

        self._s3 = boto3.client("s3", **kwargs)
        self._client_error = botocore.exceptions.ClientError

    def exists(self, key: str) -> bool:
        """Check whether a BlobForge object exists."""
        try:
            self._s3.head_object(Bucket=self.bucket, Key=key)
            return True
        except self._client_error as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code in {"404", "NoSuchKey", "NotFound"}:
                return False
            raise

    def download_file(self, key: str, local_path: str) -> None:
        """Download a BlobForge object to a local file."""
        self._s3.download_file(self.bucket, key, local_path)
