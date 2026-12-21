"""HOL Light's reference manual (https://hol-light.github.io/references/HTML/),
from the entry list it publishes."""

from __future__ import annotations

import json
import urllib.request

MANUAL_URL = "https://hol-light.github.io/references/HTML/"
ENTRIES_URL = MANUAL_URL + "entries.js"
REFERENCE_URL = MANUAL_URL + "index.html#"


def read_manual(source: str = ENTRIES_URL) -> dict[str, tuple[str, str]]:
    """Name -> (URL of its entry, synopsis), from the manual's entries.js (a
    URL, or a local copy). The entry's page is not always the name:
    `REPEAT` is REPEAT_UPPERCASE and `++` is DOT_joinparsers."""
    if source.startswith(("https://", "http://")):
        with urllib.request.urlopen(source, timeout=30) as response:
            text = response.read().decode("utf-8")
    else:
        with open(source, encoding="utf-8") as f:
            text = f.read()
    # window.HOL_LIGHT_ENTRIES = {"entries": [[name, file, synopsis, see also], ...]};
    data = json.loads(text[text.index("{"):text.rindex("}") + 1])
    return {name: (REFERENCE_URL + file, synopsis) for name, file, synopsis, *_ in data["entries"]}
