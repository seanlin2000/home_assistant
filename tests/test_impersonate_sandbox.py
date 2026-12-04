"""impersonate/sandbox.sb, the sandbox the curl_cffi helper runs in, tried with this test's own interpreter: the helper's folder can be read, but
a file elsewhere cannot be read or written, no other program can start, and no connection reaches this Mac. macOS only; CI's Linux skips it."""

import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from utils.impersonate_utils import HELPER_DIR, SANDBOX_EXEC, SANDBOX_PROFILE

pytestmark = pytest.mark.skipif(sys.platform != "darwin" or not Path(SANDBOX_EXEC).exists(), reason="the sandbox is macOS's")


def run_sandboxed(code: str) -> subprocess.CompletedProcess[str]:
    interpreter = Path(sys.executable).resolve()
    parameters = {"PYTHON": interpreter, "PYTHON_HOME": interpreter.parents[1], "ENVIRONMENT": Path(sys.prefix).resolve(), "HELPER_DIR": HELPER_DIR}
    definitions = [part for name, path in parameters.items() for part in ("-D", f"{name}={path}")]
    command = [SANDBOX_EXEC, "-f", str(SANDBOX_PROFILE), *definitions, sys.executable, "-I", "-c", code]
    return subprocess.run(command, capture_output=True, text=True, env={}, timeout=30)


def refused(code: str) -> bool:
    result = run_sandboxed(code)
    return result.returncode != 0 and ("PermissionError" in result.stderr or "Operation not permitted" in result.stderr)


@pytest.fixture
def local_listener() -> Iterator[int]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        yield listener.getsockname()[1]


def test_the_helpers_own_folder_can_be_read() -> None:
    result = run_sandboxed(f"print(len(open({str(HELPER_DIR / 'fetch_helper.py')!r}).read()))")

    assert result.returncode == 0, result.stderr


def test_a_file_outside_the_allowed_folders_cannot_be_read(tmp_path: Path) -> None:
    secret = tmp_path / "secret.env"
    secret.write_text("TOKEN=1")

    assert refused(f"open({str(secret.resolve())!r}).read()")


def test_nothing_can_be_written(tmp_path: Path) -> None:
    assert refused(f"open({str(tmp_path.resolve() / 'written.txt')!r}, 'w').write('x')")
    assert not (tmp_path / "written.txt").exists()


def test_no_other_program_can_start() -> None:
    assert refused("import subprocess; subprocess.run(['/bin/sh', '-c', 'true'], check=True)")


def test_no_connection_reaches_this_mac(local_listener: int) -> None:
    assert refused(f"import socket; socket.create_connection(('127.0.0.1', {local_listener}), timeout=5)")


def test_the_home_folder_cannot_be_listed() -> None:
    assert refused(f"import os; os.listdir({str(Path.home())!r})")
