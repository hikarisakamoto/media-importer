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
from dataclasses import dataclass, replace

from .inventory import Entry


FORMATS = {
    "matroska,webm": {".mkv", ".webm"},
    "mov,mp4,m4a,3gp,3g2,mj2": {".mp4", ".mov", ".m4v"},
    "avi": {".avi"},
    "mpegts": {".ts", ".m2ts"},
}


@dataclass(frozen=True, slots=True)
class Validation:
    """`sha256` is set with no reason, and with a reason the probes gave after the whole file was read."""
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


def _seconds(text):
    """A length ffprobe prints as seconds, or a Matroska tag as HH:MM:SS.fraction. None when it is neither."""
    try:
        *larger, seconds = str(text).split(":")
        if len(larger) not in (0, 2):
            return None
        hours, minutes = map(int, larger) if larger else (0, 0)
        return hours * 3600 + minutes * 60 + float(seconds)
    except ValueError:
        return None


def _picture(video, duration):
    """How long the picture lasts. The container's duration is that of its longest track, and sound or
    subtitles often run on for some seconds after the last picture. The video track's own length counts
    when the file states one: the stream's, or the tag Matroska writers leave. The file is not trusted
    with more than that: a length over the container's, or under nine tenths of it, is not used."""
    tags = video.get("tags", {})
    for text in (video.get("duration"), tags.get("DURATION"), tags.get("DURATION-eng")):
        length = _seconds(text)
        if length is not None and duration * 0.9 <= length <= duration:
            return length
    return duration


def _check(fd, entry, category, timeout):
    deadline = time.monotonic() + min(timeout, 60)
    stage = "probe"
    try:
        data = _probe(fd, deadline, "-show_entries",
                      "format=format_name,duration,start_time:stream=index,codec_type,width,height,duration:"
                      "stream_disposition=attached_pic:stream_tags=DURATION,DURATION-eng")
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
        picture = _picture(video, duration)
        last = _packets(fd, deadline, video["index"], f"{max(0, picture - 1):.6f}")
        if not math.isfinite(last) or last < start + picture - min(3, picture / 2):
            return Validation(stage)
        return Validation(None, duration=duration)
    except subprocess.TimeoutExpired:
        return Validation("timeout")
    except (ValueError, KeyError, TypeError, OSError, OverflowError):
        return Validation(stage)


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink


def validate(fd: int, entry: Entry, *, expected_size=None, category="video", largest_size=0,
             timeout=60) -> Validation:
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
        digest = hashlib.sha256()
        offset = 0
        while offset < info.st_size:
            chunk = os.pread(fd, min(1024**2, info.st_size - offset), offset)
            if not chunk:
                return Validation("changed")
            digest.update(chunk)
            offset += len(chunk)
        position = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            result = replace(_check(fd, entry, category, timeout), sha256=digest.hexdigest())
        finally:
            os.lseek(fd, position, os.SEEK_SET)
        if _identity(os.fstat(fd)) != _identity(info):
            return Validation("changed")
        if not result.reason and expected_size is None:
            return Validation("unverified-size")
        return result
    except OSError:
        return Validation("unreadable")
