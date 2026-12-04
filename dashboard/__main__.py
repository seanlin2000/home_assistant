"""Run the exchange dashboard: `uv run exchange-dashboard`, which scripts/services.sh's launchd agent does (design doc v2/13)."""

import asyncio
import logging
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import uvicorn
from starlette.applications import Starlette

from assistant_core.harness_client import HarnessClient
from assistant_service.exchange_log import ExchangeLog, TraceLog
from dashboard.app import Converse, build_app
from dashboard.exchange_views import ExchangeStore
from dashboard.memory_reader import MemoryReader, read_memory_outputs
from dashboard.model_memory import ServedModelMemory
from dashboard.music_views import MusicAccess, write_shortcuts_if_changed
from dashboard.pipeline_collector import PipelineRunCollector
from dashboard.pronunciation_views import PronunciationAccess
from dashboard.settings import (
    DASHBOARD_HOST,
    DASHBOARD_PORT,
    PIPELINE_POLL_SECONDS,
    HomeAssistantAccess,
    allowed_hosts,
    harness_key,
    harness_url,
    home_assistant_access,
    llama_server_access,
)
from dashboard.speech_preview import preview_in, voice_in_use
from music.music_assistant import KEYCHAIN_ACCOUNT, KEYCHAIN_SERVICE, MusicAssistant
from music.settings import load_music_settings
from ops import paths
from ops.ha_client import HomeAssistant
from ops.pipeline_runs import PipelineRun, PipelineRunLog, pull_and_close
from utils.keychain_utils import keychain_secret
from voice_server.settings import VOICE_ENGINES

_LOGGER = logging.getLogger(__name__)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    runs = PipelineRunLog(paths.pipeline_runs_dir())
    store = ExchangeStore(ExchangeLog(paths.exchanges_dir()), TraceLog(paths.traces_dir()), runs)
    access = home_assistant_access()
    music = music_access(access)
    lifespan = lifespan_for(collector_for(runs, access), music)
    llama_server = llama_server_access()
    pronunciations = PronunciationAccess(speakers={engine: preview_in(engine) for engine in VOICE_ENGINES}, voice_in_use=voice_in_use)
    app = build_app(
        store,
        allowed_hosts(),
        converse=converse_for(harness_key()),
        lifespan=lifespan,
        llama_server=llama_server,
        memory=memory_reader(),
        pronunciations=pronunciations,
        music=music,
    )
    uvicorn.run(app, host=DASHBOARD_HOST, port=DASHBOARD_PORT, log_level="warning")


def memory_reader() -> MemoryReader | None:
    """The memory tab reads macOS's own tools; elsewhere it is off."""
    if sys.platform != "darwin":
        return None
    return MemoryReader(read_memory_outputs, ServedModelMemory())


def converse_for(key: str | None) -> Converse | None:
    if key is None:
        _LOGGER.info("the harness's API key was not found, so the chat box is off")
        return None
    return HarnessClient(harness_url(), key).converse


def collector_for(runs: PipelineRunLog, access: HomeAssistantAccess | None) -> PipelineRunCollector | None:
    if access is None:
        _LOGGER.info("HA_HOST or HA_TOKEN is missing from .env, so the page shows no speech timings")
        return None

    async def pull_new_runs(known: set[str]) -> list[PipelineRun]:
        return await pull_and_close(HomeAssistant(access.host, access.token, access.base), None, known)

    return PipelineRunCollector(runs, pull_new_runs)


def music_access(access: HomeAssistantAccess | None) -> MusicAccess | None:
    """The Music tab writes into Home Assistant, so it is off without Home Assistant's address and token. Podcast episodes also need Music
    Assistant's own token, read from the Keychain on each listing so one stored later works without a restart."""
    if access is None:
        _LOGGER.info("HA_HOST or HA_TOKEN is missing from .env, so the Music tab is off")
        return None
    settings = load_music_settings()

    def music_assistant() -> MusicAssistant | None:
        token = keychain_secret(KEYCHAIN_SERVICE, KEYCHAIN_ACCOUNT)
        return MusicAssistant(settings.music_assistant.url, token) if token else None

    return MusicAccess(settings, lambda: HomeAssistant(access.host, access.token, access.base), music_assistant)


def lifespan_for(collector: PipelineRunCollector | None, music: MusicAccess | None) -> Callable[[Starlette], AbstractAsyncContextManager[None]]:
    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        polling = asyncio.create_task(collector.collect_forever(PIPELINE_POLL_SECONDS)) if collector else None
        reconciling = asyncio.create_task(write_shortcuts_if_changed(music)) if music else None
        yield
        for task in (polling, reconciling):
            if task:
                task.cancel()

    return lifespan


if __name__ == "__main__":
    main()
