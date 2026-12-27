"""Build the same last-spelling-wins ё dictionary as the pinned normalizer."""
import sqlite3
from pathlib import Path


def build(source, target):
    if target.exists():
        raise FileExistsError(target)
    count = 0
    with sqlite3.connect(target) as db, source.open(encoding="utf-8") as lines:
        db.execute("CREATE TABLE spelling (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID")
        for line in lines:
            word = line.strip().lower()
            key = word.replace("ё", "е")
            if key != word:
                db.execute("INSERT OR REPLACE INTO spelling VALUES (?, ?)", (key, word))
                count += 1
        if not count:
            raise ValueError("Empty ё dictionary")
    db.close()


if __name__ == "__main__":
    from importlib.util import find_spec
    build(Path(find_spec("wyoming_piper").origin).with_name("yo.txt"), Path("/opt/yo.sqlite"))
