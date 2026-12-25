"""Create a transactionally consistent SQLite backup (includes committed WAL content)."""

import argparse
import os
import sqlite3
from pathlib import Path

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", help="New backup file path; must not already exist")
    parser.add_argument("--source", default=os.getenv("DATABASE_PATH", "./data/tomato.db"))
    args = parser.parse_args()
    source = Path(args.source).resolve()
    destination = Path(args.destination).resolve()
    if not source.is_file():
        parser.error("Source database does not exist")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation protects an existing backup from accidental replacement.
    with destination.open("xb"):
        pass
    with sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True) as original:
        with sqlite3.connect(destination) as backup:
            original.backup(backup)
    print(f"Backup written to {destination}")
