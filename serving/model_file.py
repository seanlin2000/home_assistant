"""The model's GGUF files (every shard of the model, and any drafter): check each against its pinned SHA-256, and download it from Hugging Face at its
pinned revision."""

import hashlib
from pathlib import Path

import httpx

from serving.settings import ModelShard, PinnedFile

HASH_CHUNK_BYTES = 8 * 1024 * 1024
DOWNLOAD_TIMEOUT_SECONDS = 60.0


class ModelFileMismatch(Exception):
    """The file on disk is missing or is not the one the benchmark measured."""


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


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
