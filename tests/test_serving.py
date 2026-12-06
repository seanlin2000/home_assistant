import hashlib
from pathlib import Path

import pytest
from pydantic import ValidationError

from assistant_service.settings import load_harness_config
from serving import cli as serving_cli
from serving import model_file as model_file_module
from serving.command import build_command, refuse_dangerous_flags
from serving.model_file import ModelFileMismatch, file_sha256, shard_matches, verify_model_file
from serving.settings import SERVING_CONFIG_PATH, ModelSettings, ModelShard, PinnedFile, ServingConfig, load_serving_config

F_NOCACHE_ON_MACOS = 48  # its value in macOS's <sys/fcntl.h>; given by hand because CI's Linux has no F_NOCACHE


def serving_model(model: str) -> ServingConfig:
    config = load_serving_config()
    return config.model_copy(update={"server": config.server.model_copy(update={"model": model})})


def test_the_checked_in_file_serves_flash_next_with_the_documented_command() -> None:
    command = build_command(load_serving_config())
    for flag, value in (("--host", "127.0.0.1"), ("--port", "8090"), ("-c", "34816"), ("-np", "2"), ("-cram", "1024"), ("--reasoning", "off"), ("-fa", "on")):
        assert command[command.index(flag) + 1] == value
    assert command[command.index("--alias") + 1] == "qwen3.8-flash-next"
    assert {"--kv-unified", "--no-cache-idle-slots", "--no-ui", "--jinja", "--metrics"} <= set(command)
    assert "--swa-full" not in command


def test_flash_next_drafts_with_its_pinned_dflash_model_three_tokens_at_a_time() -> None:
    serving = load_serving_config()
    command = build_command(serving)
    draft = serving.served_model.draft
    assert command[command.index("--spec-type") + 1] == "draft-dflash"
    assert command[command.index("-md") + 1] == str(draft.gguf_path)
    assert command[command.index("--spec-draft-n-max") + 1] == "3"
    assert command[command.index("-ngld") + 1] == "99"
    assert serving.served_model.pinned_files == [serving.served_model, draft]


def test_dflash_needs_a_drafter_and_a_drafter_needs_dflash() -> None:
    flash_next = load_serving_config().models["qwen3.8-flash-next"].model_dump()
    with pytest.raises(ValidationError, match="draft-dflash"):
        ModelSettings.model_validate({**flash_next, "draft": None})
    with pytest.raises(ValidationError, match="draft-dflash"):
        ModelSettings.model_validate({**flash_next, "speculative": "draft-mtp"})


def test_launch_refuses_a_drafter_that_differs_from_its_pinned_hash(tmp_path: Path) -> None:
    model_file, draft_file = tmp_path / "model.gguf", tmp_path / "draft.gguf"
    model_file.write_bytes(b"the model")
    draft_file.write_bytes(b"not the drafter")
    config = load_serving_config()
    flash_next = config.served_model
    draft = flash_next.draft.model_copy(update={"gguf": str(draft_file)})
    model = flash_next.model_copy(update={"gguf": str(model_file), "sha256": file_sha256(model_file), "draft": draft})
    with pytest.raises(SystemExit, match="draft.gguf"):
        serving_cli.launch(config.model_copy(update={"models": {**config.models, config.server.model: model}}))


def test_production_answers_with_flash_next_thinking_at_medium_within_its_budget() -> None:
    serving = load_serving_config()
    policy = load_harness_config().policy(serving)
    command = build_command(serving)
    assert (serving.server.model, policy.think) == ("qwen3.8-flash-next", "medium")
    assert (policy.max_output_tokens, policy.temperature, policy.top_p, policy.top_k) == (4096, 1.0, 0.95, 20)
    assert command[command.index("--reasoning-budget") + 1] == "3072"


def test_the_27b_drafts_with_its_own_prediction_layer_and_a_larger_prompt_cache() -> None:
    command = build_command(serving_model("qwen3.8-27b"))
    assert command[command.index("--spec-type") + 1] == "draft-mtp"
    assert command[command.index("-cram") + 1] == "2048"


def test_both_qwen_models_stop_thinking_at_their_budget_and_a_model_without_one_gets_no_flag() -> None:
    for model in ("qwen3.8-27b", "qwen3.8-flash-next"):
        command = build_command(serving_model(model))
        assert command[command.index("--reasoning-budget") + 1] == "3072"
        assert command[command.index("--reasoning-budget-message") + 1]
    assert "--reasoning-budget" not in build_command(serving_model("gemma-4-e4b"))


def test_a_model_without_a_draft_layer_gets_no_speculative_flag() -> None:
    assert {"--spec-type", "-md"}.isdisjoint(build_command(serving_model("gemma-4-e4b")))


def test_the_27b_drafts_from_its_own_file_and_loads_no_separate_drafter() -> None:
    assert "-md" not in build_command(serving_model("qwen3.8-27b"))


def test_flash_next_keeps_its_ngram_table_on_disk_and_the_27b_gets_the_default_load() -> None:
    command = build_command(serving_model("qwen3.8-flash-next"))
    assert command[command.index("-lm") + 1] == "mmap"
    assert command[command.index("-lzm") + 1] == "on"
    assert {"-lm", "-lzm"}.isdisjoint(build_command(serving_model("qwen3.8-27b")))


def test_an_unknown_key_stops_the_launch(tmp_path: Path) -> None:
    misspelt = tmp_path / "serving.toml"
    misspelt.write_text(SERVING_CONFIG_PATH.read_text().replace("swa_full = false", "swa_ful = false"))
    with pytest.raises(ValidationError, match="swa_ful"):
        load_serving_config(misspelt)


def test_dangerous_flags_are_refused() -> None:
    with pytest.raises(ValueError, match="--props"):
        refuse_dangerous_flags(["llama-server", "--props"])


def test_a_model_file_that_differs_from_its_pinned_hash_is_refused(tmp_path: Path) -> None:
    config = load_serving_config()
    model_file = tmp_path / "model.gguf"
    model_file.write_bytes(b"not the model")
    model = config.served_model.model_copy(update={"gguf": str(model_file)})
    with pytest.raises(ModelFileMismatch, match="pins"):
        verify_model_file(model)
    verify_model_file(model.model_copy(update={"sha256": file_sha256(model_file)}))


def test_hashing_reads_around_the_file_cache_without_changing_the_hash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    model_file = tmp_path / "table.gguf"
    model_file.write_bytes(b"an n-gram table" * 1000)
    fcntl_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(model_file_module.fcntl, "F_NOCACHE", F_NOCACHE_ON_MACOS, raising=False)
    monkeypatch.setattr(model_file_module.fcntl, "fcntl", lambda descriptor, command, value: fcntl_calls.append((command, value)))
    assert file_sha256(model_file) == hashlib.sha256(model_file.read_bytes()).hexdigest()
    assert fcntl_calls == [(F_NOCACHE_ON_MACOS, 1)]


def test_hashing_skips_the_cache_switch_where_the_system_has_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    model_file = tmp_path / "model.gguf"
    model_file.write_bytes(b"the model")
    monkeypatch.delattr(model_file_module.fcntl, "F_NOCACHE", raising=False)
    monkeypatch.setattr(model_file_module.fcntl, "fcntl", lambda *arguments: pytest.fail("fcntl called without F_NOCACHE"))
    assert file_sha256(model_file) == hashlib.sha256(b"the model").hexdigest()


def test_a_shard_matches_only_when_it_exists_with_its_pinned_hash(tmp_path: Path) -> None:
    shard_file = tmp_path / "model.gguf"
    shard = ModelShard(path=shard_file, download_url="https://huggingface.co/example", sha256="0" * 64)
    assert not shard_matches(shard)
    shard_file.write_bytes(b"the model")
    assert not shard_matches(shard)
    assert shard_matches(shard.model_copy(update={"sha256": file_sha256(shard_file)}))


def test_flash_next_is_fetched_from_its_quants_folder_as_two_shards_the_second_its_ngram_table() -> None:
    flash_next = load_serving_config().models["qwen3.8-flash-next"]
    first, table = flash_next.shards
    assert first.path == flash_next.gguf_path and first.sha256 == flash_next.sha256
    assert table.path.name == "Qwen3.8-Flash-Next-GSQ-RCO-IQ3_XXS-00002-of-00002.gguf"
    assert table.download_url.endswith("/resolve/ed59f92082b1e93c0e96d60a8b11aab089b52f09/IQ3_XXS/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_XXS-00002-of-00002.gguf")
    assert table.sha256 == flash_next.later_shards_sha256[0]


def test_a_file_at_the_top_of_its_repository_is_fetched_from_there() -> None:
    draft = load_serving_config().models["qwen3.8-flash-next"].draft
    assert [shard.download_url for shard in draft.shards] == [f"https://huggingface.co/{draft.source}/resolve/{draft.revision}/{draft.gguf_path.name}"]


def pinned_file(gguf: str, later_shards_sha256: list[str]) -> PinnedFile:
    return PinnedFile(gguf=gguf, source="org/repo", revision="r" * 40, sha256="a" * 64, later_shards_sha256=later_shards_sha256)


def test_a_split_model_pins_its_first_shard_and_one_hash_for_each_later_shard() -> None:
    assert len(pinned_file("/models/m-00001-of-00003.gguf", ["b" * 64, "c" * 64]).shards) == 3
    with pytest.raises(ValidationError, match="2 later shard"):
        pinned_file("/models/m-00001-of-00003.gguf", ["b" * 64])
    with pytest.raises(ValidationError, match="0 later shard"):
        pinned_file("/models/m.gguf", ["b" * 64])
    with pytest.raises(ValidationError, match="not the first shard"):
        pinned_file("/models/m-00002-of-00003.gguf", ["b" * 64, "c" * 64])


def test_launch_refuses_a_split_model_whose_later_shard_is_missing_or_differs(tmp_path: Path) -> None:
    first, second = tmp_path / "m-00001-of-00002.gguf", tmp_path / "m-00002-of-00002.gguf"
    first.write_bytes(b"the first shard")
    model = PinnedFile(gguf=str(first), source="org/repo", revision="r" * 40, sha256=file_sha256(first), later_shards_sha256=["0" * 64])
    with pytest.raises(ModelFileMismatch, match="00002-of-00002.gguf does not exist"):
        verify_model_file(model)
    second.write_bytes(b"not the table")
    with pytest.raises(ModelFileMismatch, match="00002-of-00002.gguf has SHA-256"):
        verify_model_file(model)
    verify_model_file(model.model_copy(update={"later_shards_sha256": [file_sha256(second)]}))


def test_fetch_downloads_only_the_shards_not_already_in_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    first = tmp_path / "m-00001-of-00002.gguf"
    first.write_bytes(b"the first shard")
    model = PinnedFile(gguf=str(first), source="org/repo", revision="r" * 40, sha256=file_sha256(first), later_shards_sha256=["0" * 64])
    downloaded: list[str] = []

    def record_download(shard: ModelShard) -> Path:
        downloaded.append(shard.path.name)
        return shard.path

    monkeypatch.setattr(serving_cli, "fetch_shard", record_download)
    serving_cli.fetch(model)
    assert downloaded == ["m-00002-of-00002.gguf"]


def test_thinking_takes_the_models_thinking_sampling_and_no_thinking_its_plain_set() -> None:
    qwen = load_serving_config().models["qwen3.8-27b"]
    assert qwen.sampling_for("medium").temperature == 1.0 and qwen.sampling_for("medium").presence_penalty == 0.0
    assert qwen.sampling_for(False).temperature == 0.7 and qwen.sampling_for(None).presence_penalty == 1.5
    gemma = load_serving_config().models["gemma-4-e4b"]
    assert gemma.sampling_for("medium") == gemma.sampling
