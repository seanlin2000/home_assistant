from pathlib import Path

from utils.gguf_utils import model_files, shard_count, shard_number


def test_every_shard_of_a_split_model_is_listed_in_order() -> None:
    first = Path("/models/Flash-Next-IQ3_XXS-00001-of-00002.gguf")
    assert model_files(first) == [first, Path("/models/Flash-Next-IQ3_XXS-00002-of-00002.gguf")]
    assert model_files(Path("/models/gemma.gguf")) == [Path("/models/gemma.gguf")]


def test_a_file_that_is_not_split_is_shard_one_of_one() -> None:
    assert (shard_number("m-00003-of-00004.gguf"), shard_count("m-00003-of-00004.gguf")) == (3, 4)
    assert (shard_number("gemma.gguf"), shard_count("gemma.gguf")) == (1, 1)
