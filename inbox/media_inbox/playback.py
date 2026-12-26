"""What is being played now, as a program on the host reports it.

The inbox holds no key to the media server. A host program that does writes one file,
`playing.json`, into `/run/media-playback`, a root-owned folder bound read-only into the container:

    {"version": 1, "at": <seconds since the epoch>, "active": ["<path>", ...]}

`at` is when the players were asked and `active` lists every Watch Later file being played or paused
then, relative to the library's temporary folder; an empty list says that nothing is. The writer
replaces the file whole, at least once a minute, and removes it when it cannot tell.

`status()` answers `{"active": bool}` only while the report is 0 to 120 seconds old and passes the
same ownership and mount checks as an egress proof. Anything else is `{}`: not known, so nothing is
removed. A playback that began after the report is not seen; the owner confirms each removal.
"""

import json
import time

from .egress import read_proof

DIRECTORY = "/run/media-playback"
NAME = "playing.json"
VERSION = 1
MAX_AGE = 120
MAX_BYTES = 64 << 10


def status(relative: str) -> dict:
    try:
        active = _active()
    except (OSError, ValueError, RecursionError):
        return {}
    return {} if active is None else {"active": relative in active}


def _active():
    data = read_proof(DIRECTORY, NAME, MAX_BYTES)
    report = json.loads(data) if data else None
    if not isinstance(report, dict) or type(report.get("version")) is not int or report["version"] != VERSION:
        return None
    at, active = report.get("at"), report.get("active")
    if (type(at) not in (int, float) or not 0 <= time.time() - at <= MAX_AGE
            or not isinstance(active, list) or not all(isinstance(path, str) for path in active)):
        return None
    return active
