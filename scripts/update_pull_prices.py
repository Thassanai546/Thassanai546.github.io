#!/usr/bin/env python3
"""Fetch Cardmarket prices (EUR) for every card in data/pulls.json from the
free TCGdex API and record them in data/pull-prices.json, and make small
self-hosted WebP images of each card in images/pulls/.

For each card it keeps:
  - the latest trend / 30-day average / lowest listing
  - "first": the first price ever recorded (the baseline for "since pulled")
  - a daily history (one point per day, last 365 days)

Images: <key>-300.webp and <key>-500.webp, made once per card (key = the "id" the art comes from).
Needs Pillow for images; prices work without it.

Run by .github/workflows/pull-prices.yml daily and whenever pulls.json changes.
"""
import io
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PULLS = ROOT / "data" / "pulls.json"
PRICES = ROOT / "data" / "pull-prices.json"
IMAGES = ROOT / "images" / "pulls"
API = "https://api.tcgdex.net/v2/en/cards/{}"
SCAN = "https://images.scrydex.com/pokemon/{}/large"
WIDTHS = (300, 500)
MAX_POINTS = 365
UA = {"User-Agent": "portfolio-pull-prices/1.0"}


def get(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as res:
        return res.read()


def fetch_card(card_id):
    return json.loads(get(API.format(urllib.parse.quote(card_id, safe=""))))


SAFE_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def safe_id(value):
    """Card ids end up in file names and URLs: only allow plain id characters."""
    return value if isinstance(value, str) and SAFE_ID.match(value) and value not in (".", "..") else None


def image_key(pull):
    # Named after the id the artwork comes from, so fixing a wrong "id" makes a new image.
    return safe_id(pull.get("id")) or safe_id(pull.get("tcgdex"))


def write_json(path, data):
    """Write atomically, so an interrupted run can't leave a half-written file."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_pulls():
    try:
        pulls = json.loads(PULLS.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        sys.exit(f"data/pulls.json is not valid JSON (line {e.lineno}, column {e.colno}): {e.msg}")
    if not isinstance(pulls, list):
        sys.exit("data/pulls.json must be a list: [ {...}, {...} ]")
    bad = [i for i, p in enumerate(pulls) if not isinstance(p, dict)]
    for i in bad:
        print(f"warning: entry {i} in pulls.json is not an object; ignoring it", file=sys.stderr)
    return [p for p in pulls if isinstance(p, dict)]


def make_images(pulls):
    """Create missing WebP thumbnails; remove ones for cards no longer listed."""
    try:
        from PIL import Image
    except ImportError:
        print("Pillow not installed: skipping images", file=sys.stderr)
        return
    IMAGES.mkdir(parents=True, exist_ok=True)
    wanted = set()
    for pull in pulls:
        key = image_key(pull)
        source = pull.get("image") or (safe_id(pull.get("id")) and SCAN.format(pull["id"]))
        if not key or not source:
            print(f"image skip: entry {pull.get('name', '?')!r} has no usable id/image", file=sys.stderr)
            continue
        targets = {w: IMAGES / f"{key}-{w}.webp" for w in WIDTHS}
        wanted.update(p.name for p in targets.values())
        if all(p.exists() for p in targets.values()):
            continue
        try:
            src = Image.open(io.BytesIO(get(source))).convert("RGBA")
        except Exception as e:
            print(f"image skip {key}: {e}", file=sys.stderr)
            continue
        for w, path in targets.items():
            h = round(src.height * w / src.width)
            src.resize((w, h), Image.LANCZOS).save(path, "WEBP", quality=72, method=6)
        print(f"image {key}: {', '.join(f'{p.stat().st_size // 1024}KB' for p in targets.values())}")
    for stale in IMAGES.glob("*.webp"):
        if stale.name not in wanted:
            stale.unlink()


def pick(cm, *keys):
    """First positive number among the given keys (normal, then -holo variant)."""
    for key in keys:
        for k in (key, f"{key}-holo"):
            v = cm.get(k)
            if isinstance(v, (int, float)) and v > 0:
                return round(float(v), 2)
    return None


def main():
    pulls = load_pulls()
    try:
        prices = json.loads(PRICES.read_text(encoding="utf-8"))
    except FileNotFoundError:
        prices = {}
    except json.JSONDecodeError as e:
        # Don't overwrite: that would wipe the whole price history.
        sys.exit(f"data/pull-prices.json is corrupt ({e.msg}); fix or restore it from git history before re-running")
    cards = prices.get("cards", {}) if isinstance(prices, dict) else {}

    today = datetime.now(timezone.utc).date().isoformat()
    failures = 0

    for pull in pulls:
        cid = safe_id(pull.get("tcgdex"))
        if not cid:
            if pull.get("tcgdex"):
                print(f"skip {pull.get('tcgdex')!r}: not a valid card id", file=sys.stderr)
            continue
        try:
            data = fetch_card(cid)
        except Exception as e:  # network error, 404, bad JSON
            print(f"skip {cid}: {e}", file=sys.stderr)
            failures += 1
            continue

        cm = (data.get("pricing") or {}).get("cardmarket") or {}
        trend = pick(cm, "trend", "avg7", "avg30", "avg")
        if trend is None:
            print(f"skip {cid}: no Cardmarket price yet", file=sys.stderr)
            continue

        entry = cards.get(cid, {})
        entry.update({
            "name": data.get("name"),
            "trend": trend,
            "avg30": pick(cm, "avg30"),
            "low": pick(cm, "low"),
            "source_updated": cm.get("updated"),
        })
        entry.setdefault("first", {"date": today, "trend": trend})

        history = entry.get("history", [])
        if history and history[-1]["date"] == today:
            history[-1]["trend"] = trend
        else:
            history.append({"date": today, "trend": trend})
        entry["history"] = history[-MAX_POINTS:]
        cards[cid] = entry

    # Drop cards that are no longer in pulls.json.
    wanted = {safe_id(p.get("tcgdex")) for p in pulls} - {None}
    cards = {k: v for k, v in cards.items() if k in wanted}

    out = {"updated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "currency": "EUR", "cards": cards}
    write_json(PRICES, out)
    print(f"updated {len(cards)} cards, {failures} failures")

    make_images(pulls)
    return 1 if failures and not cards else 0


if __name__ == "__main__":
    sys.exit(main())
