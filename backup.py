#!/usr/bin/env python
"""Export or restore a QD SQLite database, including committed WAL contents."""

import argparse
import sqlite3
from pathlib import Path

from db.backup import DBnew, copy_database

__all__ = ["DBnew", "main"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    export = actions.add_parser("export", help="create a SQLite snapshot")
    export.add_argument("database", type=Path)
    export.add_argument("archive", type=Path)
    export.add_argument("--user", type=int, help="export only this user's records")
    restore = actions.add_parser("restore", aliases=["import"], help="restore a SQLite snapshot")
    restore.add_argument("archive", type=Path)
    restore.add_argument("database", type=Path)
    for command in (export, restore):
        command.add_argument("--force", action="store_true", help="replace the contents of an existing destination")
    args = parser.parse_args(argv)
    try:
        if args.action == "export":
            copy_database(args.database, args.archive, overwrite=args.force, user_id=args.user)
        else:
            copy_database(args.archive, args.database, overwrite=args.force)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"backup: {exc}\n")
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
