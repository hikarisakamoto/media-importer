"""Check one inventoried video without resolving its name or modifying it."""

import hashlib
import json
import math
import os
from pathlib import Path
import selectors
import stat
import subprocess
import time
from dataclasses import dataclass

from .inventory import Entry


FORMATS = {
    "matroska,webm": {".mkv", ".webm"},
    "mov,mp4,m4a,3gp,3g2,mj2": {".mp4", ".mov", ".m4v"},
    "avi": {".avi"},
    "mpegts": {".ts", ".m2ts"},
}


@dataclass(frozen=True, slots=True)
class Validation:
    reason: str | None
    sha256: str | None = None
    duration: float | None = None


def _probe(fd, deadline, *options):
    # The fd protocol defaults to stdin and preserves seeking on regular files.
    # Never allow file:, network protocols, playlist demuxers or submitted paths.
    os.lseek(fd, 0, os.SEEK_SET)
    with subprocess.Popen(
        ["ffprobe", "-v", "error", "-protocol_whitelist", "fd",
         "-format_whitelist", ",".join(FORMATS), "-max_alloc", "67108864",
         "-probesize", "5000000", "-analyzeduration", "5000000",
         "-of", "json", *options, "-i", "fd:"],
        stdin=fd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as child, selectors.DefaultSelector() as streams:
        # A corrupt file can produce unlimited error text. Stop on the first
        # error byte; never retain diagnostics or return them to the client.
        streams.register(child.stdout, selectors.EVENT_READ)
        streams.register(child.stderr, selectors.EVENT_READ)
        output = bytearray()
        try:
            while streams.get_map():
                ready = streams.select(deadline - time.monotonic())
                if not ready or time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired("ffprobe", 60)
                for key, _ in ready:
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        streams.unregister(key.fd)
                    elif key.fileobj is child.stderr or len(output) + len(chunk) > 1024**2:
                        raise ValueError("probe")
                    else:
                        output.extend(chunk)
            if child.wait(timeout=max(0, deadline - time.monotonic())):
                raise ValueError("probe")
        finally:
            if child.poll() is None:
                child.kill()
    return json.loads(output)


def _packets(fd, deadline, index, start):
    result = _probe(fd, deadline, "-select_streams", str(index),
                    "-read_intervals", f"{start}%+#256", "-show_entries",
                    "packet=pts_time,size,flags")
    packets = result["packets"]
    if not packets or any(int(p["size"]) <= 0 or "C" in p["flags"] for p in packets):
        raise ValueError("packets")
    return max(float(p["pts_time"]) for p in packets if "pts_time" in p)


def _check(fd, entry, category, timeout, digest):
    deadline = time.monotonic() + min(timeout, 60)
    stage = "probe"
    try:
        data = _probe(fd, deadline, "-show_entries",
                      "format=format_name,duration,start_time:stream=index,codec_type,width,height:"
                      "stream_disposition=attached_pic")
        fmt = data["format"]
        if Path(entry.path).suffix.lower() not in FORMATS.get(fmt["format_name"], ()):
            return Validation("container")
        stage = "stream"
        video = next((s for s in data["streams"] if s["codec_type"] == "video"
                      and not s["disposition"]["attached_pic"] and s["width"] and s["height"]), None)
        if not video:
            return Validation(stage)
        stage = "duration"
        duration = float(fmt["duration"])
        start = float(fmt.get("start_time", 0))
        if not math.isfinite(duration) or duration <= 0 or not math.isfinite(start):
            return Validation(stage)
        if duration < {"movie": 600, "series": 300, "episode": 300}.get(category, 0):
            return Validation("sample")
        stage = "head"
        _packets(fd, deadline, video["index"], "")
        stage = "tail"
        # Seek near the end. A seek can silently fall back to an earlier keyframe.
        last = _packets(fd, deadline, video["index"], f"{max(0, duration - 1):.6f}")
        if not math.isfinite(last) or last < start + duration - min(3, duration / 2):
            return Validation(stage)
        return Validation(None, digest, duration)
    except subprocess.TimeoutExpired:
        return Validation("timeout")
    except (ValueError, KeyError, TypeError, OSError, OverflowError):
        return Validation(stage)


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink


def validate(fd: int, entry: Entry, *, expected_size=None, md5=None, sha256=None,
             category="video", largest_size=0, timeout=60) -> Validation:
    """Caller owns an exclusively used read descriptor from a safe, completed job.

    A reason holds the input for review. The timeout covers all ffprobe calls
    together, independent of the full sequential checksum pass.
    """
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or _identity(info)[:3] != (entry.device, entry.inode, entry.size)):
            return Validation("changed")
        if entry.role == "sample":
            return Validation("sample")
        if entry.role != "video" or entry.reason:
            return Validation("unreadable")
        if expected_size is not None and info.st_size != expected_size:
            return Validation("size")
        if info.st_size * 20 < largest_size or (largest_size > 2 * 1024**3 and info.st_size < 300 * 1024**2):
            return Validation("sample")
        hashes = {"sha256": hashlib.sha256()}
        if md5 is not None:
            hashes["md5"] = hashlib.md5(usedforsecurity=False)
        offset = 0
        while offset < info.st_size:
            chunk = os.pread(fd, min(1024**2, info.st_size - offset), offset)
            if not chunk:
                return Validation("changed")
            for value in hashes.values():
                value.update(chunk)
            offset += len(chunk)
        for name, expected in (("md5", md5), ("sha256", sha256)):
            if expected is not None and hashes[name].hexdigest() != expected.lower():
                return Validation(name)
        position = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            result = _check(fd, entry, category, timeout, hashes["sha256"].hexdigest())
        finally:
            os.lseek(fd, position, os.SEEK_SET)
        if _identity(os.fstat(fd)) != _identity(info):
            return Validation("changed")
        if not result.reason and expected_size is None:
            return Validation("unverified-size")
        return result
    except OSError:
        return Validation("unreadable")
