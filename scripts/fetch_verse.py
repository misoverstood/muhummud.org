"""
Verse of the day fetcher for GitHub Actions.
Walks the Quran in order, one verse per day (1:1, 1:2, ... 114:6, then wraps),
pulls IndoPak Arabic + English (Mufti Taqi Usmani) from the Quran Foundation Content API,
and writes data/verse.json for the static site.

data/verse.json holds today's verse at the top level and tomorrow's under "next".
GitHub's scheduled runs often land hours late, so writing tomorrow's verse a day
early means the right verse is already in place at midnight, whenever the run happens.
The file is also the state: the next new day is the latest stored verse plus one,
so a missed day skips nothing, and a run that finds both days present changes nothing.
"""
import json
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ENV = os.getenv("QF_ENV", "prelive")
CLIENT_ID = os.environ["QF_CLIENT_ID"]
CLIENT_SECRET = os.environ["QF_CLIENT_SECRET"]
TRANSLATION_ID = os.getenv("QF_TRANSLATION_ID") or None  # optional numeric override
TRANSLATION_MATCH = (os.getenv("QF_TRANSLATION_MATCH") or "usmani").strip().lower()  # preferred, case-insensitive name/author match (Mufti Taqi Usmani)
TRANSLATION_FALLBACK = (os.getenv("QF_TRANSLATION_FALLBACK") or "saheeh").strip().lower()  # used if the preferred one is unavailable
OUT = Path(os.getenv("OUT_PATH", "data/verse.json"))
TZ = ZoneInfo("America/Toronto")

URLS = {
    "prelive": ("https://prelive-oauth2.quran.foundation", "https://apis-prelive.quran.foundation"),
    "production": ("https://oauth2.quran.foundation", "https://apis.quran.foundation"),
}
AUTH_BASE, API_BASE = URLS[ENV]

# Ayah count per surah, 1..114 (sums to 6236)
AYAH_COUNTS = [7,286,200,176,120,165,206,75,129,109,123,111,43,52,99,128,111,110,98,135,
112,78,118,64,77,227,93,88,69,60,34,30,73,54,45,83,182,88,75,85,54,53,89,59,37,35,38,29,
18,45,60,49,62,55,78,96,29,22,24,13,14,11,11,18,12,12,30,52,52,44,28,28,20,56,40,31,50,
40,46,42,29,19,36,25,22,17,19,26,30,20,15,21,11,8,8,19,5,8,8,11,11,8,3,9,5,4,7,3,6,3,5,4,5,6]
TOTAL = sum(AYAH_COUNTS)


def key_to_index(key: str) -> int:
    """'2:255' -> 0-based position in the whole Quran. Rejects keys that don't exist."""
    surah, ayah = (int(x) for x in key.split(":"))
    if not (1 <= surah <= 114 and 1 <= ayah <= AYAH_COUNTS[surah - 1]):
        raise ValueError(f"verse key out of range: {key}")
    return sum(AYAH_COUNTS[: surah - 1]) + ayah - 1


def index_to_key(idx: int) -> str:
    idx %= TOTAL
    for surah, count in enumerate(AYAH_COUNTS, start=1):
        if idx < count:
            return f"{surah}:{idx + 1}"
        idx -= count
    raise RuntimeError("unreachable")


def next_key(key: str) -> str:
    return index_to_key(key_to_index(key) + 1)


def load_entries() -> dict[str, dict]:
    """Every stored day, keyed by ISO date: the top-level entry plus its 'next'."""
    if not OUT.exists():
        return {}
    data = json.loads(OUT.read_text(encoding="utf-8"))
    entries = {}
    for e in (data, data.get("next")):
        if isinstance(e, dict) and e.get("date") and e.get("verse_key"):
            key_to_index(e["verse_key"])  # fail loudly on corrupted state rather than guess
            entries[e["date"]] = {k: v for k, v in e.items() if k != "next"}
    return entries


def get_token() -> str:
    r = requests.post(
        f"{AUTH_BASE}/oauth2/token",
        auth=(CLIENT_ID, CLIENT_SECRET),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data="grant_type=client_credentials&scope=content",
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def api_get(token: str, path: str, params: dict | None = None) -> dict:
    r = requests.get(
        f"{API_BASE}/content/api/v4{path}",
        headers={"x-auth-token": token, "x-client-id": CLIENT_ID},
        params=params,
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def resolve_translation(token: str) -> tuple[int, str]:
    """Find the translation by name so we don't depend on quran.com's public IDs.
    Returns (id, credit), with the credit taken from the same record as the id,
    so the page can never credit one translator for another's text."""
    items = api_get(token, "/resources/translations", {"language": "en"})["translations"]
    english = [t for t in items if (t.get("language_name") or "").lower() == "english"]

    def credit(t: dict) -> str:
        return (t.get("author_name") or t.get("name") or "").strip()

    if TRANSLATION_ID:
        for t in english:
            if int(t["id"]) == int(TRANSLATION_ID) and credit(t):
                return int(t["id"]), credit(t)
        print(f"Translation id {TRANSLATION_ID} is not available to this app.")
        raise SystemExit(1)

    def find(needle: str) -> tuple[int, str] | None:
        hits = [t for t in english if needle in f"{t.get('name','')} {t.get('author_name','')}".lower()]
        if len(hits) > 1:
            print(f"'{needle}' matches more than one translation: {[t['id'] for t in hits]}. Use QF_TRANSLATION_ID.")
            raise SystemExit(1)
        if hits and credit(hits[0]):
            return int(hits[0]["id"]), credit(hits[0])
        return None

    if (found := find(TRANSLATION_MATCH)) is not None:
        return found
    if (found := find(TRANSLATION_FALLBACK)) is not None:
        print(f"'{TRANSLATION_MATCH}' not available to this app; falling back to '{TRANSLATION_FALLBACK}' (id {found[0]})")
        return found
    print(f"Neither '{TRANSLATION_MATCH}' nor '{TRANSLATION_FALLBACK}' matched. Available:")
    for t in english:
        print(f"  {t['id']:>5}  {t.get('name')}  ({t.get('author_name')})")
    raise SystemExit(1)


def clean(html: str) -> str:
    """Drop footnote markers (<sup ...>1</sup>) and any other tags, tidy spaces."""
    text = re.sub(r"<sup\b[^>]*>.*?</sup>", "", html, flags=re.S)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", text).strip()


def build_entry(token: str, translation: tuple[int, str], key: str, day: date) -> dict:
    """Fetch one verse and return its entry. Exits rather than returning anything partial."""
    translation_id, source = translation
    surah_num, verse_number = (int(x) for x in key.split(":"))
    try:
        script = api_get(token, "/quran/verses/indopak", {"verse_key": key})["verses"][0]
        tr = api_get(token, f"/quran/translations/{translation_id}", {"verse_key": key})["translations"][0]
        chapter = api_get(token, f"/chapters/{surah_num}", {"language": "en"})["chapter"]
        arabic = (script.get("text_indopak") or "").strip()
        translation = clean(tr.get("text") or "")
        names = (chapter["name_arabic"], chapter["name_simple"], chapter["translated_name"]["name"])
    except (KeyError, IndexError, TypeError) as e:
        # Report the shape problem only; never dump verse text or tokens into the log.
        print(f"Unexpected API response shape for {key}: {e!r}")
        raise SystemExit(1)
    if script.get("verse_key") not in (None, key):
        print(f"Asked for {key}, API returned {script.get('verse_key')}")
        raise SystemExit(1)
    if not arabic or not translation or not all(names):
        print(f"Empty Arabic, translation or surah name for {key}")
        raise SystemExit(1)

    return {
        "date": day.isoformat(),
        "verse_key": key,
        "surah": {"number": surah_num, "name_arabic": names[0], "name_simple": names[1], "translated_name": names[2]},
        "ayah": verse_number,
        "position": key_to_index(key) + 1,
        "total": TOTAL,
        "arabic": arabic,
        "script": "indopak",
        "translation": translation,
        "translation_source": source,
        "generated_at": datetime.now(ZoneInfo("UTC")).isoformat(timespec="seconds"),
    }


def main() -> int:
    today = datetime.now(TZ).date()
    tomorrow = today + timedelta(days=1)
    entries = load_entries()
    today_e = entries.get(today.isoformat())
    tomorrow_e = entries.get(tomorrow.isoformat())

    if today_e and tomorrow_e:
        print(f"verse.json already holds {today} and {tomorrow}")
        return 0

    token = get_token()
    translation = resolve_translation(token)
    print(f"Using translation id {translation[0]} ({translation[1]})")

    if not today_e:
        earlier = [e for d, e in entries.items() if d < today.isoformat()]
        if earlier:
            latest = max(earlier, key=lambda e: e["date"])
            key = next_key(latest["verse_key"])
        else:
            key = index_to_key(int(os.getenv("START_INDEX") or 0))
        today_e = build_entry(token, translation, key, today)
        print(f"Today, {today}: {key}")
    if not tomorrow_e:
        key = next_key(today_e["verse_key"])
        tomorrow_e = build_entry(token, translation, key, tomorrow)
        print(f"Tomorrow, {tomorrow}: {key}")

    payload = {**today_e, "next": tomorrow_e}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(OUT)  # atomic: a crash can't leave a half-written verse.json
    print(f"Wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
