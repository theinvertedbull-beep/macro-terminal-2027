#!/usr/bin/env python3
"""
MACRO-2027 Automated Data Updater (stdlib only — zero pip installs required).
Runs every 30 minutes via GitHub Actions to refresh data.json for macro-terminal-2027.html.

Live sources wired (no API key required):
  - FRED CSV: DGS10 (US 10Y), DCOILBRENTEU (Brent), DCOILWTICO (WTI),
              DEXJPUS (USD/JPY), DEXCAUS (USD/CAD)
  - NOAA CPC ENSO Diagnostic page (best-effort El Nino probability extraction)
  - Public RSS feeds (macro news, energy, cyber)

Any metric without a free public API (CoreWeave/Oracle spreads, OAT-Bund, EU TTF, etc.)
is preserved safely from the previous data.json so nothing breaks or gets overwritten with NaN.
"""

import csv
import datetime as dt
import io
import json
import os
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

DATA_PATH = os.environ.get("MACRO_DATA_PATH", "data.json")
USER_AGENT = "MacroTerminal2027/1.0 (+https://github.com/)"
TIMEOUT_SEC = 15

FRED_SERIES = {
    "us10y": "DGS10",
    "brent": "DCOILBRENTEU",
    "wti": "DCOILWTICO",
    "usdjpy": "DEXJPUS",
    "usdcad": "DEXCAUS",
}

RSS_FEEDS = [
    ("MACRO", "https://www.investing.com/rss/news_14.rss"),
    ("ENERGY", "https://oilprice.com/rss/main"),
    ("CYBER", "https://feeds.feedburner.com/TheHackersNews"),
]

NOAA_ENSO_URL = "https://www.cpc.ncep.noaa.gov/products/analysis_monitoring/enso_advisory/ensodisc.shtml"


def http_get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
        return resp.read().decode("utf-8", errors="replace")


def load_existing() -> dict:
    if os.path.exists(DATA_PATH):
        with open(DATA_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {
        "timestamp": "DEC 31, 2026 (VERIFIED BASELINE)",
        "updatedAtUtc": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "mode": "baseline",
        "values": {},
        "elNino": {},
        "fieldMeta": {},
        "headlines": [],
    }


def fetch_fred_latest(series_id: str):
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    text = http_get(url)
    rows = list(csv.reader(io.StringIO(text)))
    for date_str, val_str in reversed(rows[1:]):
        val_str = val_str.strip()
        if val_str and val_str != ".":
            return float(val_str), date_str.strip()
    return None, None


def fetch_noaa_enso(existing_el_nino: dict) -> dict:
    try:
        html = http_get(NOAA_ENSO_URL)
        plain = re.sub(r"<[^>]+>", " ", html)
        plain = re.sub(r"\s+", " ", plain)
        # Look for El Nino advisory probability sentence
        m = re.search(
            r"(El\s*Ni[\u00f1n]o[^.]{0,160}?\d{1,3}%[^.]{0,120}\.)",
            plain,
            flags=re.IGNORECASE,
        )
        if m:
            snippet = m.group(1).strip()
            return {
                **existing_el_nino,
                "oddsText": snippet[:180],
                "source": "NOAA CPC ENSO Live",
                "checkedUtc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            }
    except Exception as exc:
        print(f"[WARN] NOAA ENSO fetch skipped: {exc}")
    return existing_el_nino


def fetch_rss_headlines(max_items: int = 12) -> list:
    items = []
    seen = set()
    for tag, feed_url in RSS_FEEDS:
        try:
            xml_text = http_get(feed_url)
            root = ET.fromstring(xml_text)
            for node in root.findall(".//item")[:6]:
                title = (node.findtext("title") or "").strip()
                link = (node.findtext("link") or "").strip()
                pub = (node.findtext("pubDate") or "").strip()
                if not title or title in seen:
                    continue
                seen.add(title)
                items.append({
                    "tag": tag,
                    "title": title,
                    "link": link,
                    "pubDate": pub[:22],
                })
        except Exception as exc:
            print(f"[WARN] RSS {tag} ({feed_url}) failed: {exc}")
    return items[:max_items]


def main():
    data = load_existing()
    values = data.setdefault("values", {})
    meta = data.setdefault("fieldMeta", {})
    now_utc = dt.datetime.now(dt.timezone.utc)
    updated_count = 0

    for key, series_id in FRED_SERIES.items():
        try:
            val, date_str = fetch_fred_latest(series_id)
            if val is not None:
                values[key] = round(val, 4) if key == "usdcad" else round(val, 2)
                meta[key] = f"FRED {series_id} ({date_str})"
                updated_count += 1
                print(f"[OK] {key} = {values[key]} (FRED {series_id} {date_str})")
        except Exception as exc:
            print(f"[WARN] FRED {series_id} failed: {exc}")

    data["elNino"] = fetch_noaa_enso(data.get("elNino", {}))

    headlines = fetch_rss_headlines(max_items=12)
    if headlines:
        data["headlines"] = headlines
        updated_count += 1
        print(f"[OK] Headlines fetched: {len(headlines)}")

    data["updatedAtUtc"] = now_utc.isoformat().replace("+00:00", "Z")
    data["mode"] = "live_auto" if updated_count > 0 else data.get("mode", "baseline")
    data["timestamp"] = f"LIVE AUTO ({now_utc.strftime('%b %d, %Y %H:%M UTC')})"

    tmp_path = DATA_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp_path, DATA_PATH)
    print(f"[DONE] Wrote {DATA_PATH} (sources updated: {updated_count})")


if __name__ == "__main__":
    main()