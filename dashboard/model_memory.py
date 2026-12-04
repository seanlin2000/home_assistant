"""What the served model holds in RAM, measured without touching the engine, for the memory tab (design doc v2/13 section 3.11).

Model weights: the engine maps the model's GGUF files (llama-server also its speculative drafter's, when serving.toml names one), so how much of a
file is the engine's is how many of its pages the engine's mappings hold in RAM (dashboard/mapped_files.py). A model whose n-gram table stays on the
SSD has only the rows read so far in RAM, so a file's size would overstate it by tens of gigabytes. Strata reads that table without mapping it, so it
shows none of it, whatever macOS keeps of the file in its cache: those pages are file cache, counted as free. Nothing here depends on which model
or engine it is.

KV cache: llama-server reports no size, so it is worked out from the model file's header as llama.cpp lays the cache out: keys and values (f16) for
every cell on each attention layer, one fixed recurrent state (f32) per slot on each recurrent layer, and for Qwen 4's sparse attention an indexer
key per cell. A layout this does not know (sliding-window layers, per-layer head counts, other indexers) gives no figure rather than a wrong one.

Under Strata the cache is Strata v0.2.16's own layout (strata_kv_cache_bytes): int8 keys and values with f32 scales, which it allocates for the whole
context when it starts, for the one conversation it serves.

Prompt cache: llama-server logs its use only at trace level, so the tab shows the limit it was started with; under Strata, its conversation cache's.
"""

import asyncio
import time
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel

from dashboard.gguf_header import MetadataValue, read_gguf_metadata
from dashboard.mapped_files import mapped_resident_bytes
from serving.settings import Engine, ModelSettings, active_engine, load_serving_config
from utils.gguf_utils import model_files

RESIDENCY_SECONDS = 30.0  # walking the engine's regions takes about a quarter of a second per file; what is resident changes slowly
F16_BYTES = 2
F32_BYTES = 4
MIB = 1024**2
QWEN4_SPARSE_ATTENTION = "qwen4exp"
QWEN4_INDEXER_ROWS = 2  # a raw and a pooled key per cell, when its keys are pooled (llama.cpp src/models/qwen4exp.cpp)
INT8_BYTES = 1
# Strata v0.2.16, engine/metal/src/engine/window.cpp: the cells it allocates (Window::init), and per attention layer the indexer's raw tail of four
# keys and its tail-block key (TAIL_B, DEAD_B), and two f32 scales per cell for each of keys and values; one pooled indexer key per four cells.
STRATA_MIN_CELLS = 4096
STRATA_INDEXER_TAIL_KEYS = 5
STRATA_SCALES_PER_CELL = 2
STRATA_CELLS_PER_POOLED_KEY = 4
STRATA_CONV_HISTORY_ROWS = 3  # each of a GatedDeltaNet layer's two convolution histories (HIST_B)


class ModelFileMemory(BaseModel):
    name: str
    resident_bytes: int
    size_bytes: int
    is_drafter: bool = False  # the speculative drafter's file (-md), which llama-server maps beside the model's


class ModelMemory(BaseModel):
    files: list[ModelFileMemory]
    kv_cache_bytes: int | None  # None when the model's cache layout is not one model_memory works out
    context_tokens: int
    slots: int
    prompt_cache_limit_bytes: int

    @property
    def weights_bytes(self) -> int:
        return sum(model_file.resident_bytes for model_file in self.files)


class ServedModelMemory:
    """Reads config/serving.toml at every reading, so a switch to another model shows at the next one; a file's residency is kept RESIDENCY_SECONDS."""

    def __init__(
        self,
        load_model: Callable[[], ModelSettings] = lambda: load_serving_config().served_model,
        clock: Callable[[], float] = time.monotonic,
        load_engine: Callable[[], Engine] = lambda: active_engine(load_serving_config()),
        measure_file: Callable[[Path], int] = mapped_resident_bytes,
    ) -> None:
        self._measure_file = measure_file
        self._load_model = load_model
        self._load_engine = load_engine
        self._clock = clock
        self._residency: dict[Path, tuple[float, int]] = {}
        self._metadata: dict[Path, dict[str, MetadataValue]] = {}

    async def current(self) -> ModelMemory:
        model = self._load_model()
        model_paths = model_files(model.gguf_path)
        files = [await self._file_memory(path) for path in model_paths]
        metadata = await self._header(model_paths[0])
        if self._load_engine() == "strata":
            return strata_model_memory(model, files, metadata)
        drafter_paths = model_files(model.draft.gguf_path) if model.draft else []
        drafter_files = [(await self._file_memory(path)).model_copy(update={"is_drafter": True}) for path in drafter_paths]
        return ModelMemory(
            files=files + drafter_files,
            kv_cache_bytes=kv_cache_bytes(metadata, model.context_tokens, model.slots),
            context_tokens=model.context_tokens,
            slots=model.slots,
            prompt_cache_limit_bytes=model.prompt_cache_mib * MIB,
        )

    async def _file_memory(self, path: Path) -> ModelFileMemory:
        return ModelFileMemory(name=path.name, resident_bytes=await self._resident(path), size_bytes=path.stat().st_size)

    async def _resident(self, path: Path) -> int:
        kept = self._residency.get(path)
        if kept is None or self._clock() - kept[0] >= RESIDENCY_SECONDS:
            kept = (self._clock(), await asyncio.to_thread(self._measure_file, path))
            self._residency[path] = kept
        return kept[1]

    async def _header(self, path: Path) -> dict[str, MetadataValue]:
        if path not in self._metadata:
            self._metadata[path] = await asyncio.to_thread(read_gguf_metadata, path)
        return self._metadata[path]


def strata_model_memory(model: ModelSettings, files: list[ModelFileMemory], metadata: dict[str, MetadataValue]) -> ModelMemory:
    """Strata serves one conversation and drafts with its own DFlash2 pack, so llama-server's drafter file and second slot are not in its memory."""
    return ModelMemory(
        files=files,
        kv_cache_bytes=strata_kv_cache_bytes(metadata, model.context_tokens),
        context_tokens=model.context_tokens,
        slots=1,
        prompt_cache_limit_bytes=model.strata.conversation_cache_mib * MIB if model.strata else 0,
    )


def kv_cache_bytes(metadata: dict[str, MetadataValue], context_tokens: int, slots: int) -> int | None:
    """Every cell of the context pool on each attention layer, and one recurrent state per slot on each recurrent layer."""
    architecture = str(metadata.get("general.architecture", ""))
    hyperparameters = {key.removeprefix(f"{architecture}."): value for key, value in metadata.items() if key.startswith(f"{architecture}.")}
    if not cache_layout_is_known(architecture, hyperparameters):
        return None
    layers = int(hyperparameters["block_count"])
    attention_layers = layers // int(hyperparameters.get("full_attention_interval") or 1)
    recurrent_layers = layers - attention_layers
    return attention_layers * context_tokens * attention_bytes_per_cell(architecture, hyperparameters) + recurrent_layers * slots * recurrent_state_bytes(hyperparameters)


def cache_layout_is_known(architecture: str, hyperparameters: dict[str, MetadataValue]) -> bool:
    if not architecture or "block_count" not in hyperparameters or "attention.sliding_window" in hyperparameters:
        return False
    if not isinstance(hyperparameters.get("attention.head_count_kv"), int):
        return False
    has_indexer = "attention.indexer.key_length" in hyperparameters
    return not has_indexer or architecture == QWEN4_SPARSE_ATTENTION


def attention_bytes_per_cell(architecture: str, hyperparameters: dict[str, MetadataValue]) -> int:
    head_width = int(hyperparameters["embedding_length"]) // int(hyperparameters["attention.head_count"])
    key_width = int(hyperparameters.get("attention.key_length") or head_width)
    value_width = int(hyperparameters.get("attention.value_length") or head_width)
    keys_and_values = int(hyperparameters["attention.head_count_kv"]) * (key_width + value_width) * F16_BYTES
    return keys_and_values + indexer_bytes_per_cell(architecture, hyperparameters)


def indexer_bytes_per_cell(architecture: str, hyperparameters: dict[str, MetadataValue]) -> int:
    if architecture != QWEN4_SPARSE_ATTENTION or "attention.indexer.key_length" not in hyperparameters:
        return 0
    pooled = any(ratio for ratio in hyperparameters.get("attention.compress_ratios") or [])
    return int(hyperparameters["attention.indexer.key_length"]) * (QWEN4_INDEXER_ROWS if pooled else 1) * F16_BYTES


def recurrent_state_bytes(hyperparameters: dict[str, MetadataValue]) -> int:
    """llama.cpp's convolution state, (kernel - 1) x (inner + 2 x groups x state), plus its state, state x inner, both f32."""
    if "ssm.inner_size" not in hyperparameters:
        return 0
    inner, state = int(hyperparameters["ssm.inner_size"]), int(hyperparameters["ssm.state_size"])
    groups, kernel = int(hyperparameters.get("ssm.group_count") or 0), int(hyperparameters["ssm.conv_kernel"])
    return ((kernel - 1) * (inner + 2 * groups * state) + state * inner) * F32_BYTES


def strata_kv_cache_bytes(metadata: dict[str, MetadataValue], context_tokens: int) -> int | None:
    """One conversation's state as Strata v0.2.16 allocates it (Window::alloc_set): the attention layers' cache and the GatedDeltaNet layers' state.
    Its log names the same sum: "strata metal: 2 batch slots ... (0.62 GB each)" at 34,816 tokens."""
    hyperparameters = architecture_hyperparameters(metadata)
    if str(metadata.get("general.architecture", "")) != QWEN4_SPARSE_ATTENTION or not strata_layout_keys_present(hyperparameters):
        return None
    layers = int(hyperparameters["block_count"])
    attention_layers = layers // int(hyperparameters["full_attention_interval"])
    cells = strata_cells(context_tokens)
    return attention_layers * strata_attention_layer_bytes(hyperparameters, cells) + (layers - attention_layers) * strata_recurrent_layer_bytes(hyperparameters)


def architecture_hyperparameters(metadata: dict[str, MetadataValue]) -> dict[str, MetadataValue]:
    architecture = str(metadata.get("general.architecture", ""))
    return {key.removeprefix(f"{architecture}."): value for key, value in metadata.items() if key.startswith(f"{architecture}.")}


def strata_layout_keys_present(hyperparameters: dict[str, MetadataValue]) -> bool:
    needed = ("block_count", "full_attention_interval", "attention.head_count_kv", "attention.key_length", "attention.indexer.key_length")
    return all(isinstance(hyperparameters.get(key), int) for key in needed + ("ssm.state_size", "ssm.time_step_rank", "ssm.group_count"))


def strata_cells(context_tokens: int) -> int:
    """The cells Window::init allocates for --max-context: rounded to a multiple of four, plus 64, and at least 4,096."""
    return max(STRATA_MIN_CELLS, (context_tokens + 64) // 4 * 4 + 64)


def strata_attention_layer_bytes(hyperparameters: dict[str, MetadataValue], cells: int) -> int:
    kv_heads, head_width = int(hyperparameters["attention.head_count_kv"]), int(hyperparameters["attention.key_length"])
    indexer_width = int(hyperparameters["attention.indexer.key_length"])
    keys_and_values = 2 * cells * kv_heads * head_width * INT8_BYTES
    scales = 2 * STRATA_SCALES_PER_CELL * cells * kv_heads * F32_BYTES
    pooled_indexer_keys = (cells // STRATA_CELLS_PER_POOLED_KEY + 2) * indexer_width * F32_BYTES
    return keys_and_values + scales + pooled_indexer_keys + STRATA_INDEXER_TAIL_KEYS * indexer_width * F32_BYTES


def strata_recurrent_layer_bytes(hyperparameters: dict[str, MetadataValue]) -> int:
    """The f32 recurrence, state x value heads x state, and two convolution histories over the layer's q, k and v channels."""
    state, value_heads, key_heads = int(hyperparameters["ssm.state_size"]), int(hyperparameters["ssm.time_step_rank"]), int(hyperparameters["ssm.group_count"])
    conv_channels = 2 * state * key_heads + state * value_heads
    return state * value_heads * state * F32_BYTES + 2 * STRATA_CONV_HISTORY_ROWS * conv_channels * F32_BYTES
