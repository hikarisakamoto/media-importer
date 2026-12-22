"""One-shot checks or the explicitly selected inbox service."""

import argparse
import os
import sqlite3
import sys
from pathlib import Path

from .settings import ConfigError, Settings, check_mounts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--smoke", action="store_true", help="check the runtime offline")
    mode.add_argument("--check-config", action="store_true", help="validate Compose settings and mounts")
    mode.add_argument("--serve", action="store_true", help="run the inbox HTTP service and workers")
    args = parser.parse_args()
    if args.smoke:
        if sys.version_info[:2] != (3, 14):
            parser.error("Python 3.14 required")
        db = sqlite3.connect(":memory:")
        try:
            db.execute("SELECT 1").fetchone()
        finally:
            db.close()
        print("media-inbox: Python 3.14 and SQLite OK")
        return 0

    try:
        settings = Settings.from_env(os.environ)
        root = Path("/run/secrets")
        check_mounts(root)
        if args.serve:
            from .runtime import serve
            return serve(settings, os.environ, root)
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 1
    except Exception:
        print("media-inbox: service unavailable", file=sys.stderr)
        return 1
    print("media-inbox: settings and mounts OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
