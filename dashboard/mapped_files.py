"""How much of a file the processes using it hold in RAM through their own mappings, read from macOS's per-process region table.

macOS's file cache keeps pages of a file that nothing maps, such as a copy's or a plain read's, and mincore cannot tell those from pages an engine
maps. So a file is measured from the processes that use it (proc_listpidspath) and their mapped regions of it (proc_pidinfo with
PROC_PIDREGIONPATHINFO), which neither pauses the process nor needs its task port. A file an engine reads without mapping it, such as Strata's
n-gram table, has no mapped pages; whatever macOS keeps of it is file cache, which the memory tab counts as free.

A process can map one part of a file twice (Strata maps its model file once and hands the GPU a second mapping of the same pages), so a memory
object's range of the file is counted once.
"""

import ctypes
import ctypes.util
import mmap
import sys
from pathlib import Path

PROC_ALL_PIDS = 1
PROC_LISTPIDSPATH_EXCLUDE_EVTONLY = 2  # leave out processes only watching the file for changes
PROC_PIDREGIONPATHINFO = 8
MAX_PROCESSES = 4096
MAXPATHLEN = 1024


class RegionInfo(ctypes.Structure):
    """struct proc_regioninfo, <sys/proc_info.h>."""

    _fields_ = [
        ("protection", ctypes.c_uint32),
        ("max_protection", ctypes.c_uint32),
        ("inheritance", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("offset", ctypes.c_uint64),
        ("behavior", ctypes.c_uint32),
        ("user_wired_count", ctypes.c_uint32),
        ("user_tag", ctypes.c_uint32),
        ("pages_resident", ctypes.c_uint32),
        ("pages_shared_now_private", ctypes.c_uint32),
        ("pages_swapped_out", ctypes.c_uint32),
        ("pages_dirtied", ctypes.c_uint32),
        ("ref_count", ctypes.c_uint32),
        ("shadow_depth", ctypes.c_uint32),
        ("share_mode", ctypes.c_uint32),
        ("private_pages_resident", ctypes.c_uint32),
        ("shared_pages_resident", ctypes.c_uint32),
        ("obj_id", ctypes.c_uint32),
        ("depth", ctypes.c_uint32),
        ("address", ctypes.c_uint64),
        ("size", ctypes.c_uint64),
    ]


class VnodeStat(ctypes.Structure):
    """struct vinfo_stat, <sys/proc_info.h>: the eight times are four seconds-and-nanoseconds pairs."""

    _fields_ = [
        ("dev", ctypes.c_uint32),
        ("mode", ctypes.c_uint16),
        ("nlink", ctypes.c_uint16),
        ("ino", ctypes.c_uint64),
        ("uid", ctypes.c_uint32),
        ("gid", ctypes.c_uint32),
        ("times", ctypes.c_int64 * 8),
        ("size", ctypes.c_int64),
        ("blocks", ctypes.c_int64),
        ("blksize", ctypes.c_int32),
        ("flags", ctypes.c_uint32),
        ("gen", ctypes.c_uint32),
        ("rdev", ctypes.c_uint32),
        ("qspare", ctypes.c_int64 * 2),
    ]


class RegionWithPath(ctypes.Structure):
    """struct proc_regionwithpathinfo: the region, then the file behind it (vnode_info_path), whose path is empty for anonymous memory."""

    _fields_ = [
        ("region", RegionInfo),
        ("stat", VnodeStat),
        ("vnode_type", ctypes.c_int),
        ("pad", ctypes.c_int),
        ("fsid", ctypes.c_int32 * 2),
        ("path", ctypes.c_char * MAXPATHLEN),
    ]


# libproc is macOS's. The dashboard runs only on a Mac; elsewhere (CI runs on Linux) no process is found using a file, so every file counts 0.
IS_MACOS = sys.platform == "darwin"
if IS_MACOS:
    _LIBPROC = ctypes.CDLL(ctypes.util.find_library("proc"), use_errno=True)
    _LIBPROC.proc_listpidspath.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
    _LIBPROC.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]


def mapped_resident_bytes(path: Path) -> int:
    """The bytes of the file in RAM through the mappings of every process using it, each memory object's range counted once."""
    encoded_path = str(path.resolve()).encode()
    resident_by_range: dict[tuple[int, int, int], int] = {}
    for pid in processes_using(encoded_path):
        for region in mapped_regions(pid, encoded_path):
            object_range = (region.obj_id, region.offset, region.size)
            resident_by_range[object_range] = max(resident_by_range.get(object_range, 0), region.pages_resident * mmap.PAGESIZE)
    return min(sum(resident_by_range.values()), path.stat().st_size)


def processes_using(encoded_path: bytes) -> set[int]:
    """Every process with the file open or mapped; a process doing both is listed twice, hence the set."""
    if not IS_MACOS:
        return set()
    pids = (ctypes.c_int * MAX_PROCESSES)()
    filled = _LIBPROC.proc_listpidspath(PROC_ALL_PIDS, 0, encoded_path, PROC_LISTPIDSPATH_EXCLUDE_EVTONLY, pids, ctypes.sizeof(pids))
    return {pid for pid in pids[: max(filled, 0) // ctypes.sizeof(ctypes.c_int)] if pid > 0}


def mapped_regions(pid: int, encoded_path: bytes) -> list[RegionInfo]:
    """The process's regions backed by the file, walked from address 0; an empty list when the process has ended or is not ours to read."""
    regions, address = [], 0
    entry = RegionWithPath()
    while _LIBPROC.proc_pidinfo(pid, PROC_PIDREGIONPATHINFO, address, ctypes.byref(entry), ctypes.sizeof(entry)) > 0:
        if entry.path == encoded_path:
            regions.append(RegionInfo.from_buffer_copy(entry.region))
        address = entry.region.address + entry.region.size
    return regions
