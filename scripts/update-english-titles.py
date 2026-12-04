#!/usr/bin/env python3
"""Rebuild the offline display catalogue from a pinned TitleDB checkout."""

import gzip
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sj_switchsave.titles import CATALOGUE, latin_title


def main() -> None:
    source = Path(sys.argv[1])
    titles = {}
    for filename in ("US.en.json", "GB.en.json"):
        entries = json.loads((source / filename).read_text(encoding="utf-8"))
        for entry in entries.values():
            title_id = str(entry.get("id") or "").upper()
            name = latin_title(entry.get("name"))
            if name and re.fullmatch(r"0100[0-9A-F]{9}000", title_id):
                titles.setdefault(title_id, name)
    data = json.dumps(titles, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    CATALOGUE.write_bytes(gzip.compress(data, mtime=0))
    print(f"{len(titles)} English titles")


if __name__ == "__main__":
    main()
