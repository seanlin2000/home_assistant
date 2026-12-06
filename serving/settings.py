"""The typed contents of config/serving.toml. Every table forbids unknown keys, so a misspelt setting stops the launch instead of being ignored."""

import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from utils.engine_override_utils import OVERRIDES_DIR, EngineOverride
from utils.gguf_utils import model_files, shard_count, shard_number

PROJECT_DIR = Path(__file__).resolve().parent.parent
SERVING_CONFIG_PATH = PROJECT_DIR / "config" / "serving.toml"
# A file holding "llama-server" or "strata" overrides [server] engine on this Mac only: scripts/services.sh engine writes it, for a rollback
# that needs no commit (design doc v2/02 section 3.10).
ENGINE_OVERRIDE_PATH = OVERRIDES_DIR / "engine"
Engine = Literal["llama-server", "strata"]
ENGINES: tuple[Engine, ...] = ("llama-server", "strata")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ServerSettings(StrictModel):
    engine: Engine  # which program serves the model; both read the same model table, and Strata also its own [models.<name>.strata] table
    host: str
    port: int
    api_key_file: str
    model: str

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def api_key_path(self) -> Path:
        return Path(self.api_key_file).expanduser()


class Sampling(StrictModel):
    """How the model picks each next token, with the names llama-server takes per request."""

    temperature: float
    top_p: float
    top_k: int
    min_p: float
    presence_penalty: float
    repeat_penalty: float
    max_output_tokens: int

    def policy_fields(self) -> dict[str, float | int]:
        """The fields of an AgentPolicy these settings fill."""
        return self.model_dump()


class ModelShard(StrictModel):
    """One file of a pinned model: where it goes on this Mac, where Hugging Face serves it, and the SHA-256 it must have."""

    path: Path
    download_url: str
    sha256: str


class PinnedFile(StrictModel):
    """A GGUF file pinned to one Hugging Face revision and SHA-256, so the launch serves exactly the file the benchmark measured. A model split into
    shards names its first shard in gguf and sha256, and the later shards' hashes in later_shards_sha256."""

    gguf: str
    source: str
    revision: str
    sha256: str
    source_folder: str = ""  # the folder inside the Hugging Face repository that holds the file; empty when it sits at the top
    later_shards_sha256: list[str] = []  # shards 2 to N of a split model, in order; empty for a model in one file

    @model_validator(mode="after")
    def require_the_first_shard_and_one_hash_per_later_shard(self) -> "PinnedFile":
        name = self.gguf_path.name
        if shard_number(name) != 1:
            raise ValueError(f"gguf = {name!r} is not the first shard; name the -00001- file and list the later shards' hashes in later_shards_sha256")
        later_shard_count = shard_count(name) - 1
        if len(self.later_shards_sha256) != later_shard_count:
            raise ValueError(f"{name} has {later_shard_count} later shard(s), but later_shards_sha256 lists {len(self.later_shards_sha256)} hash(es)")
        return self

    @property
    def gguf_path(self) -> Path:
        return Path(self.gguf).expanduser()

    @property
    def shards(self) -> list[ModelShard]:
        """Every file the launch loads for this model, in order: the first shard (or the only file), then the later shards."""
        hashes = [self.sha256, *self.later_shards_sha256]
        return [ModelShard(path=path, download_url=self.download_url(path.name), sha256=sha256) for path, sha256 in zip(model_files(self.gguf_path), hashes)]

    def download_url(self, file_name: str) -> str:
        repository_path = f"{self.source_folder}/{file_name}" if self.source_folder else file_name
        return f"https://huggingface.co/{self.source}/resolve/{self.revision}/{repository_path}"


class DraftModel(PinnedFile):
    """A separate small model that proposes tokens for the served model to check (-md), for a model whose own file has no draft layer."""

    gpu_layers: int | Literal["all", "auto"]  # -ngld
    max_draft_tokens: int  # --spec-draft-n-max; each step the drafter proposes up to this many tokens and the served model checks them all at once


class StrataSettings(StrictModel):
    """Strata (github.com/Niko1221/Strata) built from one pinned commit with our patches; the launch refuses any other checkout (design doc v2/02 section 3.10)."""

    install_dir: str
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")  # the whole SHA-1: a tag or branch could move
    release: str  # the commit's release name, for people; the commit is what is checked
    setup_config: str  # the run config Strata's setup wrote, relative to install_dir; the launch builds ours on top of it
    patches: list[str]  # relative to this repository, applied in this order
    drafting: Literal["dflash2", "off"]
    conversation_cache_mib: int  # --conversation-cache-mib: room for parked conversations; one conversation parks nothing
    env: dict[str, str]  # the engine's environment switches

    @property
    def install_path(self) -> Path:
        return Path(self.install_dir).expanduser()

    @property
    def patch_paths(self) -> list[Path]:
        return [PROJECT_DIR / patch for patch in self.patches]


class ModelSettings(PinnedFile):
    context_tokens: int
    conversation_tokens: int
    slots: int
    kv_unified: bool
    cache_idle_slots: bool
    gpu_layers: int | Literal["all", "auto"]
    flash_attention: Literal["on", "off", "auto"]
    prompt_cache_mib: int
    reasoning: Literal["on", "off", "auto"]
    reasoning_budget_tokens: int | None = None  # --reasoning-budget; past it the server ends the thinking block, so the answer keeps the rest of the cap
    swa_full: bool
    speculative: Literal["none", "draft-mtp", "draft-dflash"]  # --spec-type; draft-mtp uses the model file's own layer, draft-dflash needs `draft`
    draft: DraftModel | None = None
    load_mode: Literal["auto", "mmap"] = "auto"  # -lm; "mmap" keeps the file memory-mapped, which lazy_mode needs
    lazy_mode: Literal["off", "on"] = "off"  # -lzm; "on" reads per-layer embedding tables (an n-gram table) from disk on demand instead of keeping them resident
    sampling: Sampling
    thinking_sampling: Sampling | None = None  # the model maker's set for thinking mode; without one, thinking uses `sampling`
    strata: StrataSettings | None = None  # how Strata serves this model; needed only when the engine is Strata

    @model_validator(mode="after")
    def require_a_draft_model_exactly_for_dflash(self) -> "ModelSettings":
        if (self.speculative == "draft-dflash") != (self.draft is not None):
            raise ValueError('speculative = "draft-dflash" needs a [draft] table, and a [draft] table needs speculative = "draft-dflash"')
        return self

    def sampling_for(self, think: bool | str | None) -> Sampling:
        """The set for answering with thinking on (a level or True) or off (False or None)."""
        return self.thinking_sampling if think not in (None, False) and self.thinking_sampling else self.sampling

    @property
    def pinned_files(self) -> list[PinnedFile]:
        """Every file the launch loads: the model, then its drafter if it has one."""
        return [self, self.draft] if self.draft else [self]


class ServingConfig(StrictModel):
    server: ServerSettings
    models: dict[str, ModelSettings] = Field(min_length=1)

    @property
    def served_model(self) -> ModelSettings:
        if self.server.model not in self.models:
            raise KeyError(f"[server] model = {self.server.model!r} names no [models.{self.server.model}] table")
        return self.models[self.server.model]

    @model_validator(mode="after")
    def require_strata_settings_for_strata(self) -> "ServingConfig":
        if self.server.engine == "strata" and self.server.model in self.models and self.models[self.server.model].strata is None:
            raise ValueError(f'engine = "strata" needs a [models."{self.server.model}".strata] table')
        return self


def active_engine(config: ServingConfig) -> Engine:
    """The engine this Mac runs: the override file's, when scripts/services.sh engine wrote one, else serving.toml's."""
    return EngineOverride(path=ENGINE_OVERRIDE_PATH, engines=ENGINES, reset_command="scripts/services.sh engine default").engine_or(config.server.engine)


def load_serving_config(path: Path = SERVING_CONFIG_PATH) -> ServingConfig:
    return ServingConfig.model_validate(tomllib.loads(path.read_text()))


def read_api_key(path: Path) -> str:
    return path.read_text().strip()
