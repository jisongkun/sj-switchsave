"""English display names for Switch Title IDs."""

import gzip
import json
import os
import unicodedata
from functools import lru_cache
from pathlib import Path


CATALOGUE = Path(__file__).with_name("switch-titles-en.json.gz")


def latin_title(value: str | None) -> str | None:
    name = value.strip() if isinstance(value, str) else ""
    letters = [character for character in name if character.isalpha()]
    if letters and all("LATIN" in unicodedata.name(character, "") for character in letters):
        return name
    return None


@lru_cache(maxsize=1)
def _catalogue() -> dict[str, str]:
    with gzip.open(CATALOGUE, "rt", encoding="utf-8") as source:
        return json.load(source)


@lru_cache(maxsize=1)
def _overrides(path: str) -> dict[str, str]:
    if not path:
        return {}
    try:
        entries = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(entries, dict):
        return {}
    return {key.upper(): name for key, value in entries.items() if (name := latin_title(value))}


def english_name(title_id: str, *fallbacks: str | None) -> str:
    title_id = title_id.upper()
    custom = _overrides(os.environ.get("SJ_SWITCHSAVE_ENGLISH_TITLES_FILE", ""))
    name = custom.get(title_id) or _catalogue().get(title_id)
    if name:
        return name
    return next((name for value in fallbacks if (name := latin_title(value))), f"Title {title_id}")
