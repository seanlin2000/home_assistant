"""Where the price tracker's API answers, where its key is, and how long a request may take, from PRICE_TRACKING_* environment variables (design doc
v2/18 section 5). Every field has a working default."""

import os
from pathlib import Path

from pydantic import BaseModel

TRACKER_API_URL = "http://127.0.0.1:8785"
# Written by the tracker's own install script (price_tracker scripts/install_studio.sh), which its server reads too.
TRACKER_KEY_FILE = Path.home() / "Library" / "Application Support" / "PriceTracker" / "api.key"


class PriceTrackingSettings(BaseModel):
    api_url: str = TRACKER_API_URL
    key_file: Path = TRACKER_KEY_FILE
    timeout_seconds: float = 5.0


def price_tracking_settings_from_environment() -> PriceTrackingSettings:
    """PRICE_TRACKING_API_URL, PRICE_TRACKING_KEY_FILE and PRICE_TRACKING_TIMEOUT_SECONDS override the defaults; an empty value counts as unset."""
    overrides = {key.removeprefix("PRICE_TRACKING_").lower(): value for key, value in os.environ.items() if key.startswith("PRICE_TRACKING_") and value.strip()}
    return PriceTrackingSettings(**overrides)
