"""The model's GGUF files (every shard of the model, and any drafter): check each against its pinned SHA-256, and download it from Hugging Face at its
pinned revision."""

import fcntl
import hashlib
import mmap
from pathlib import Path

import httpx

from serving.settings import ModelShard, PinnedFile

HASH_CHUNK_BYTES = 8 * 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 60.0


class ModelFileMismatch(Exception):
    """The file on disk is missing or is not the one the benchmark measured."""


def file_sha256(path: Path) -> str:
    # Every engine start hashes every shard, Flash Next's 26.8 GiB n-gram table included, which Strata reads from the SSD a few rows at a time. Read
    # through macOS's file cache, one check left the whole table in memory, and the dashboard counted it as the model's.
    digest = hashlib.sha256()
    with path.open("rb", buffering=0) as handle, mmap.mmap(-1, HASH_CHUNK_BYTES) as page_aligned_buffer:
        keep_reads_out_of_file_cache(handle.fileno())
        with memoryview(page_aligned_buffer) as chunk:
            while count := handle.readinto(page_aligned_buffer):
                digest.update(chunk[:count])
    return digest.hexdigest()


def keep_reads_out_of_file_cache(descriptor: int) -> None:
    # macOS honours F_NOCACHE only for reads into a page-aligned buffer, hence the anonymous mapping above: with Python's own buffer, 445 of 512 MiB
    # stayed cached. Linux has no F_NOCACHE.
    if hasattr(fcntl, "F_NOCACHE"):
        fcntl.fcntl(descriptor, fcntl.F_NOCACHE, 1)


def verify_model_file(model: PinnedFile) -> None:
    """Every shard must be on disk with its pinned hash: a split model missing its n-gram table would fail to load, or load a different model."""
    for shard in model.shards:
        verify_shard(shard)


def verify_shard(shard: ModelShard) -> None:
    if not shard.path.is_file():
        raise ModelFileMismatch(f"{shard.path} does not exist; run `uv run serving fetch`")
    actual = file_sha256(shard.path)
    if actual != shard.sha256:
        raise ModelFileMismatch(f"{shard.path} has SHA-256 {actual}, but config/serving.toml pins {shard.sha256}")


def shard_matches(shard: ModelShard) -> bool:
    try:
        verify_shard(shard)
    except ModelFileMismatch:
        return False
    return True


def fetch_shard(shard: ModelShard) -> Path:
    """Download into a partial file, check its hash, then move it into place, so a broken download never sits where the launcher looks."""
    shard.path.parent.mkdir(parents=True, exist_ok=True)
    partial = shard.path.with_name(f"{shard.path.name}.partial")
    with httpx.stream("GET", shard.download_url, follow_redirects=True, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
        response.raise_for_status()
        with partial.open("wb") as handle:
            for chunk in response.iter_bytes(HASH_CHUNK_BYTES):
                handle.write(chunk)
    actual = file_sha256(partial)
    if actual != shard.sha256:
        partial.unlink()
        raise ModelFileMismatch(f"downloaded {shard.download_url} has SHA-256 {actual}, but config/serving.toml pins {shard.sha256}")
    partial.replace(shard.path)
    return shard.path
