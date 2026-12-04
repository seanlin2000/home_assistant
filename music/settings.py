"""The typed contents of config/music.toml. Every table forbids unknown keys, so a misspelt setting stops the reader instead of being ignored."""

import tomllib
from pathlib import Path

from pydantic import Field

from serving.settings import StrictModel

MUSIC_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "music.toml"
# An entity id as Home Assistant writes one. The automations put these ids inside templates, so nothing else may get through.
ENTITY_ID_OR_EMPTY = r"^([a-z_]+\.[a-z0-9_]+)?$"


class HomeAssistantEntities(StrictModel):
    player: str = Field(pattern=ENTITY_ID_OR_EMPTY)
    speaker: str = Field(pattern=ENTITY_ID_OR_EMPTY)
    satellite: str = Field(pattern=ENTITY_ID_OR_EMPTY)


class DuckingSettings(StrictModel):
    volume: float = Field(gt=0, lt=1)
    limit_seconds: int = Field(gt=0)


class MusicAssistantSettings(StrictModel):
    url: str


class TabSettings(StrictModel):
    search_limit: int = Field(ge=1, le=25)
    names_limit: int = Field(ge=1)


class MusicSettings(StrictModel):
    home_assistant: HomeAssistantEntities
    ducking: DuckingSettings
    music_assistant: MusicAssistantSettings
    tab: TabSettings


def load_music_settings(path: Path = MUSIC_CONFIG_PATH) -> MusicSettings:
    with path.open("rb") as handle:
        return MusicSettings.model_validate(tomllib.load(handle))
