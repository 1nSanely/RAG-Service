import json
import sqlite3
import sys

from .config import Settings
from .storage import Store


def main() -> int:
    try:
        settings = Settings.from_env()
        result = Store(settings.data_dir, settings).migrate_local_assets()
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(bool(result["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
