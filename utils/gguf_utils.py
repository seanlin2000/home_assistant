"""The file names of a GGUF model split into shards, name-00001-of-00003.gguf and so on, for the serving launcher (which fetches and checks every
shard) and the dashboard's memory tab (which measures every shard)."""

import re
from pathlib import Path

SHARD_NAME = re.compile(r"-(\d{5})-of-(\d{5})\.gguf$")


def model_files(first_file: Path) -> list[Path]:
    """Every shard of the model whose first shard is first_file, in order; a file that is not split is the whole model."""
    shard = SHARD_NAME.search(first_file.name)
    if shard is None:
        return [first_file]
    count = int(shard.group(2))
    stem = first_file.name[: shard.start()]
    return [first_file.with_name(f"{stem}-{number:05d}-of-{count:05d}.gguf") for number in range(1, count + 1)]


def shard_number(file_name: str) -> int:
    """Which shard file_name is, counting from 1; a file that is not split is shard 1."""
    shard = SHARD_NAME.search(file_name)
    return int(shard.group(1)) if shard else 1


def shard_count(file_name: str) -> int:
    """How many shards the model file_name belongs to has; a file that is not split is one."""
    shard = SHARD_NAME.search(file_name)
    return int(shard.group(2)) if shard else 1
