"""This Mac's identity on the home network, read through scripts/network_identity.sh, the one place the scripts learn it."""

import subprocess
from pathlib import Path

NETWORK_IDENTITY_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "network_identity.sh"


def read_network_identity(field: str) -> str:
    """One of the script's fields (interface, address, name, hardware); empty when it cannot be read, such as when the Mac has no default route."""
    lookup = subprocess.run([str(NETWORK_IDENTITY_SCRIPT), field], capture_output=True, text=True, check=False)
    return lookup.stdout.strip() if lookup.returncode == 0 else ""
