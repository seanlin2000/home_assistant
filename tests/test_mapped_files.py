"""Measuring a file by the mappings of the processes using it: this test process is the engine, mapping or reading a file of its own."""

import mmap
from pathlib import Path

import pytest

from dashboard.mapped_files import IS_MACOS, mapped_resident_bytes

pytestmark = pytest.mark.skipif(not IS_MACOS, reason="the region table is macOS's (libproc); CI runs on Linux")

FILE_BYTES = 64 * mmap.PAGESIZE


def model_file(tmp_path: Path) -> Path:
    path = tmp_path / "model.gguf"
    path.write_bytes(b"\x01" * FILE_BYTES)
    return path


def touch_every_page(mapping: mmap.mmap) -> int:
    return sum(mapping[offset] for offset in range(0, len(mapping), mmap.PAGESIZE))


def test_a_file_read_or_just_written_but_not_mapped_counts_nothing_though_macos_caches_it(tmp_path: Path) -> None:
    path = model_file(tmp_path)
    with path.open("rb") as engine_reads_it:
        engine_reads_it.read()
        assert mapped_resident_bytes(path) == 0


def test_the_pages_a_process_maps_and_touches_are_counted(tmp_path: Path) -> None:
    path = model_file(tmp_path)
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, prot=mmap.PROT_READ) as mapping:
        touch_every_page(mapping)
        assert mapped_resident_bytes(path) == FILE_BYTES


def test_one_file_mapped_twice_is_counted_once(tmp_path: Path) -> None:
    path = model_file(tmp_path)
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, prot=mmap.PROT_READ) as first, mmap.mmap(handle.fileno(), 0, prot=mmap.PROT_READ) as second:
        touch_every_page(first)
        touch_every_page(second)
        assert mapped_resident_bytes(path) == FILE_BYTES


def test_a_file_nobody_uses_counts_nothing(tmp_path: Path) -> None:
    assert mapped_resident_bytes(model_file(tmp_path)) == 0
