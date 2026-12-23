#!/usr/bin/env python3
"""Scrape planned power outages published by Elektrodistribucija Srbije.

Writes data/outages.json and sends ntfy.sh / Telegram alerts for new entries.
Requires Python 3.11+, requests and beautifulsoup4.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------- configuration

BASE = "https://elektrodistribucija.rs"
FALLBACK_BASE = "https://www.elektrodistribucija.rs"
_SRB = "/planirana-iskljucenja-srbija/"

# Set "enabled" to True, or list keys in the REGIONS env var ("beograd,nis").
REGIONS: dict[str, dict] = {
    "beograd": {"name": "Beograd", "enabled": True,
                "path": "/planirana-iskljucenja-beograd/Dan_{day}_Iskljucenja.htm"},
    "novi_sad": {"name": "Novi Sad", "enabled": False,
                 "path": _SRB + "NoviSad_Dan_{day}_Iskljucenja.htm"},
    "nis": {"name": "Niš", "enabled": False,
            "path": _SRB + "Nis_Dan_{day}_Iskljucenja.htm"},
    "kragujevac": {"name": "Kragujevac", "enabled": False,
                   "path": _SRB + "Kragujevac_Dan_{day}_Iskljucenja.htm"},
    "kraljevo": {"name": "Kraljevo", "enabled": False,
                 "path": _SRB + "Kraljevo_Dan_{day}_Iskljucenja.htm"},
}

DAYS = range(4)  # Dan_0 (today) .. Dan_3
DATA_FILE = Path(__file__).resolve().parent / "data" / "outages.json"
TZ = ZoneInfo("Europe/Belgrade")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; struja-srbija/1.0; +https://github.com)",
    "Accept-Language": "sr,en;q=0.8",
}
MAX_SINGLE_ALERTS = 8      # more new matches than this are merged into digests
MAX_MESSAGE_BYTES = 3500   # ntfy and Telegram both cap messages near 4096

log = logging.getLogger("struja")

# ------------------------------------------------------------- transliteration

_CYR = "абвгдђежзијклљмнњопрстћуфхцчџш"
_LAT = ["a", "b", "v", "g", "d", "đ", "e", "ž", "z", "i", "j", "k", "l", "lj", "m",
        "n", "nj", "o", "p", "r", "s", "t", "ć", "u", "f", "h", "c", "č", "dž", "š"]
CYR_TO_LAT = dict(zip(_CYR, _LAT))
LAT_TO_CYR = {lat: cyr for cyr, lat in CYR_TO_LAT.items()}
_LAT_TOKEN = re.compile(r"dž|lj|nj|[a-zđžćčš]", re.IGNORECASE)
_ROMAN = re.compile(r"\b[IVX]{1,5}\b")


def to_latin(text: str) -> str:
    """Serbian Cyrillic to Latin, keeping capitalisation (Љ -> Lj or LJ)."""
    out = []
    for i, ch in enumerate(text):
        lat = CYR_TO_LAT.get(ch.lower())
        if lat is None:
            out.append(ch)
        elif ch.islower():
            out.append(lat)
        else:
            near = text[i + 1 : i + 2] or text[max(i - 1, 0) : i]
            out.append(lat.upper() if near.isupper() else lat.capitalize())
    return "".join(out)


def to_cyrillic(text: str) -> str:
    """Serbian Latin to Cyrillic. Roman numerals are left as they are."""
    def convert(chunk: str) -> str:
        def repl(match: re.Match) -> str:
            token = match.group(0)
            cyr = LAT_TO_CYR.get(token.lower())
            if cyr is None:
                return token
            return cyr.upper() if token[0].isupper() else cyr
        return _LAT_TOKEN.sub(repl, chunk)

    parts, last = [], 0
    for m in _ROMAN.finditer(text):
        parts += [convert(text[last : m.start()]), m.group(0)]
        last = m.end()
    parts.append(convert(text[last:]))
    return "".join(parts)


def fold(text: str) -> str:
    """Alphabet- and diacritic-insensitive form used for all matching."""
    text = to_latin(text).lower().replace("đ", "dj")
    text = text.translate(str.maketrans("čćšž", "ccsz"))
    return " ".join(text.split())


# -------------------------------------------------------------------- scraping


def decode(raw: bytes) -> str:
    """Decode a page: UTF-8 first, then the declared charset, then cp125x."""
    declared = re.search(rb"charset=[\"']?([\w-]+)", raw[:3000], re.IGNORECASE)
    encodings = ["utf-8-sig"]
    if declared:
        encodings.append(declared.group(1).decode("ascii"))
    encodings.append("windows-1250")
    for encoding in encodings:
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def fetch(session: requests.Session, path: str) -> tuple[str, str] | None:
    """Return (html, final_url), trying the fallback host; None if unavailable."""
    for base in (BASE, FALLBACK_BASE):
        url = base + path
        for attempt in range(2):
            try:
                response = session.get(url, headers=HEADERS, timeout=30)
            except requests.RequestException as exc:
                log.warning("%s: %s", url, type(exc).__name__)
                time.sleep(2 * (attempt + 1))
                continue
            if response.status_code == 200:
                return decode(response.content), response.url
            log.warning("%s: HTTP %s", url, response.status_code)
            if response.status_code < 500:
                break  # 404/403 will not improve on retry
            time.sleep(2 * (attempt + 1))
    return None


TIME_RE = re.compile(r"(\d{1,2})[:.](\d{2})\s*[-–—]\s*(\d{1,2})[:.](\d{2})")
HOUSE_RE = re.compile(
    r"^(?:bb|\d+\s*[a-z]?(?:/\w+)?(?:\s*-\s*(?:\d+\s*[a-z]?(?:/\w+)?|bb))?)\.?$"
)


def parse_page_date(text: str) -> date | None:
    """Find the date in the page heading (2026-12-23 or 23.12.2026)."""
    match = re.search(r"(\d{4})-(\d{2})-(\d{2})|(\d{1,2})\.\s?(\d{1,2})\.\s?(\d{4})", text)
    if not match:
        return None
    try:
        if match.group(1):
            return date(*map(int, match.group(1, 2, 3)))
        day, month, year = map(int, match.group(4, 5, 6))
        return date(year, month, day)
    except ValueError:
        return None


def split_streets(raw: str) -> list[str]:
    """Split a cell into streets, keeping house numbers with their street."""
    streets: list[str] = []
    depth, current, pieces = 0, "", []
    for ch in raw:  # split on , and ; but not inside parentheses
        depth += ch == "("
        depth -= ch == ")" and depth > 0
        if ch in ",;" and depth == 0:
            pieces.append(current)
            current = ""
        else:
            current += ch
    pieces.append(current)
    for piece in (p.strip() for p in pieces):
        if not piece:
            continue
        if streets and HOUSE_RE.match(fold(piece).replace("–", "-")):
            separator = " " if streets[-1].endswith(":") else ", "
            streets[-1] += separator + piece
        else:
            streets.append(piece)
    return streets


def parse_rows(soup: BeautifulSoup) -> list[tuple[str, str, str]]:
    """Return (municipality, time_window, streets) for every data row.

    Columns are located by the time cell, so this handles both the Belgrade
    layout (municipality, time, streets) and the layout with a branch column.
    """
    rows = []
    for tr in soup.find_all("tr"):
        cells = [" ".join(td.get_text(" ").split())
                 for td in tr.find_all(["td", "th"], recursive=False)]
        for i in range(1, len(cells) - 1):
            match = TIME_RE.fullmatch(cells[i])
            if match:
                h1, m1, h2, m2 = match.groups()
                window = f"{int(h1):02d}:{m1} - {int(h2):02d}:{m2}"
                streets = " ".join(cells[i + 1 :]).strip()
                if cells[i - 1] and streets:
                    rows.append((cells[i - 1], window, streets))
                break
    return rows


def day_label(day: date, today: date) -> str:
    delta = (day - today).days
    labels = {0: "Danas", 1: "Sutra", 2: "Prekosutra"}
    return labels.get(delta, f"Za {delta} dana" if delta > 0 else "Prošlo")


def make_entry(day: date, region: str, municipality: str, window: str,
               streets: str, source: str, today: date) -> dict:
    municipality = to_latin(municipality).strip()
    if municipality.isupper():
        municipality = municipality.title()
    key = "|".join([day.isoformat(), fold(municipality), window, fold(streets)])
    return {
        "id": hashlib.sha256(key.encode("utf-8")).hexdigest(),
        "date": day.isoformat(),
        "day_label": day_label(day, today),
        "region": region,
        "municipality": municipality,
        "time_window": window,
        "streets_raw": streets,
        "streets": split_streets(streets),
        "streets_latin": to_latin(streets),
        "streets_cyrillic": to_cyrillic(streets),
        "source_url": source,
    }


def scrape(session: requests.Session, regions: dict[str, dict], today: date):
    """Return (entries, failed, ok_count); failed holds (region, date) pairs."""
    entries: dict[str, dict] = {}
    failed: set[tuple[str, str]] = set()
    ok_count = 0
    for region in regions.values():
        for offset in DAYS:
            expected = today + timedelta(days=offset)
            path = region["path"].format(day=offset)
            result = fetch(session, path)
            if result is None:
                failed.add((region["name"], expected.isoformat()))
                continue
            html, url = result
            soup = BeautifulSoup(html, "html.parser")
            text = " ".join(soup.get_text(" ").split())
            rows = parse_rows(soup)
            # A real page with no outages still has the heading.
            if not rows and "iskljucenja za datum" not in fold(text):
                log.warning("%s: unrecognised page layout", url)
                failed.add((region["name"], expected.isoformat()))
                continue
            ok_count += 1
            day = parse_page_date(text[:500]) or expected
            if day < today:
                log.info("%s: page is still dated %s, skipping", url, day)
                continue
            log.info("%s: %d rows for %s", url, len(rows), day)
            for municipality, window, streets in rows:
                entry = make_entry(day, region["name"], municipality, window,
                                   streets, url, today)
                entries[entry["id"]] = entry
    return list(entries.values()), failed, ok_count


# --------------------------------------------------------------- notifications


def env_list(name: str) -> list[str]:
    """Comma, semicolon or newline separated env var, folded for matching."""
    return [fold(v) for v in re.split(r"[,;\n]+", os.getenv(name, "")) if v.strip()]


def matches(entry: dict, municipalities: list[str], streets: list[str]) -> bool:
    """True if no filters are set, or any municipality or street matches."""
    if not municipalities and not streets:
        return True
    if fold(entry["municipality"]) in municipalities:
        return True
    haystack = fold(entry["streets_latin"])
    return any(re.search(rf"(?<!\w){re.escape(s)}(?!\w)", haystack) for s in streets)


def clip(text: str, limit: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    return data[: limit - 3].decode("utf-8", errors="ignore") + "…"


def describe(entry: dict) -> str:
    day = date.fromisoformat(entry["date"]).strftime("%d.%m.")
    return (f"{entry['municipality']}: {day} {entry['time_window']}\n"
            f"{entry['streets_latin']}")


def build_messages(entries: list[dict]) -> list[tuple[str, str, list[str]]]:
    """Return (title, body, entry_ids). Large batches become digests."""
    entries = sorted(entries, key=lambda e: (e["date"], e["municipality"], e["time_window"]))
    if len(entries) <= MAX_SINGLE_ALERTS:
        return [(f"Isključenje struje: {e['municipality']} ({e['day_label']})",
                 clip(describe(e), MAX_MESSAGE_BYTES), [e["id"]]) for e in entries]
    messages, body, ids = [], "", []
    for entry in entries:
        block = clip(describe(entry), 500)
        if body and len(f"{body}\n\n{block}".encode("utf-8")) > MAX_MESSAGE_BYTES:
            messages.append((body, ids))
            body, ids = "", []
        body = f"{body}\n\n{block}" if body else block
        ids.append(entry["id"])
    messages.append((body, ids))
    return [(f"Planirana isključenja ({n}/{len(messages)})", b, i)
            for n, (b, i) in enumerate(messages, 1)]


def post(session: requests.Session, label: str, url: str, payload: dict) -> bool:
    """POST with retries. Never logs the URL, which can contain a secret."""
    for attempt in range(3):
        try:
            response = session.post(url, json=payload, timeout=20)
            if response.ok:
                return True
            log.warning("%s: HTTP %s", label, response.status_code)
        except requests.RequestException as exc:
            log.warning("%s: %s", label, type(exc).__name__)
        time.sleep(5 * (attempt + 1))
    return False


def send(session: requests.Session, title: str, body: str, click: str) -> bool | None:
    """Send to every configured channel. None means no channel is configured."""
    results = []
    topic = os.getenv("NTFY_TOPIC", "").strip().strip("/")
    if topic:
        payload = {"topic": topic, "title": title, "message": body,
                   "tags": ["zap"], "priority": 4}
        if click:
            payload["click"] = click
        results.append(post(session, "ntfy", "https://ntfy.sh/", payload))
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if token and chat:
        payload = {"chat_id": chat, "text": clip(f"⚡ {title}\n\n{body}", 3900),
                   "disable_web_page_preview": True}
        results.append(post(session, "Telegram",
                            f"https://api.telegram.org/bot{token}/sendMessage", payload))
    return any(results) if results else None


def site_url() -> str:
    repo = os.getenv("GITHUB_REPOSITORY", "")
    if "/" not in repo:
        return ""
    owner, name = repo.split("/", 1)
    root = f"https://{owner.lower()}.github.io"
    return f"{root}/" if name.lower() == f"{owner.lower()}.github.io" else f"{root}/{name}/"


def notify(session: requests.Session, entries: list[dict], seen: dict[str, str],
           first_run: bool) -> None:
    """Alert for unseen matching entries and record what has been handled.

    Entries whose delivery failed stay unseen, so the next run retries them.
    """
    municipalities = env_list("WATCH_MUNICIPALITIES")
    streets = env_list("WATCH_STREETS")
    fresh = [e for e in entries if e["id"] not in seen]
    wanted = [e for e in fresh if matches(e, municipalities, streets)]
    wanted_ids = {e["id"] for e in wanted}
    seen.update({e["id"]: e["date"] for e in fresh if e["id"] not in wanted_ids})

    if first_run:
        # Do not flood the phone with the whole backlog on installation.
        send(session, "struja-srbija je aktivna",
             f"Praćenje je uključeno. Trenutno najavljenih isključenja po vašim "
             f"filterima: {len(wanted)}. Od sada stižu samo nova.", site_url())
        seen.update({e["id"]: e["date"] for e in wanted})
        return

    log.info("%d new entries, %d match the filters", len(fresh), len(wanted))
    dates = {e["id"]: e["date"] for e in wanted}
    for title, body, ids in build_messages(wanted) if wanted else []:
        if send(session, title, body, site_url()) is not False:
            seen.update({i: dates[i] for i in ids})
        time.sleep(1)


# ------------------------------------------------------------------------ main


def load_previous() -> dict:
    try:
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Ignoring unreadable %s: %s", DATA_FILE.name, exc)
        return {}


def selected_regions() -> dict[str, dict]:
    wanted = [k.strip().lower() for k in os.getenv("REGIONS", "").split(",") if k.strip()]
    if not wanted:
        return {k: v for k, v in REGIONS.items() if v["enabled"]}
    unknown = set(wanted) - set(REGIONS)
    if unknown:
        raise SystemExit(f"Unknown REGIONS: {', '.join(sorted(unknown))}")
    return {k: REGIONS[k] for k in wanted}


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    now = datetime.now(TZ)
    today = now.date()
    previous = load_previous()
    regions = selected_regions()

    with requests.Session() as session:
        entries, failed, ok_count = scrape(session, regions, today)

        # Keep yesterday's knowledge for pages that could not be read now.
        names = {r["name"] for r in regions.values()}
        known = {e["id"] for e in entries}
        for old in previous.get("outages", []):
            if (old["region"] in names and old["id"] not in known
                    and (old["region"], old["date"]) in failed
                    and old["date"] >= today.isoformat()):
                old["day_label"] = day_label(date.fromisoformat(old["date"]), today)
                entries.append(old)

        seen = {i: d for i, d in previous.get("seen", {}).items() if d >= today.isoformat()}
        seeded = previous.get("seeded", False)
        if ok_count:
            notify(session, entries, seen, first_run=not seeded)
            seeded = True

    entries.sort(key=lambda e: (e["date"], e["region"], e["municipality"], e["time_window"]))
    output = {
        "last_updated": now.isoformat(timespec="seconds"),
        # Only advances when at least one page was actually read.
        "last_success": now.isoformat(timespec="seconds") if ok_count
                        else previous.get("last_success"),
        "failed_pages": len(failed),
        "repository": os.getenv("GITHUB_REPOSITORY", ""),
        # Shown on the website only when the owner chose a public Variable.
        "ntfy_topic": os.getenv("PUBLIC_NTFY_TOPIC", "").strip(),
        "seeded": seeded,
        "outages": entries,
        "seen": dict(sorted(seen.items())),
    }
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp = DATA_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(output, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    temp.replace(DATA_FILE)
    log.info("Saved %d outages (%d pages failed)", len(entries), len(failed))

    if not ok_count:
        log.error("No page could be read. The site may be down or blocking this runner.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
