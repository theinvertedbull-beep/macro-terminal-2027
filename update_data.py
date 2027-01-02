#!/usr/bin/env python3
"""
MACRO-2027 Automated Data Updater (stdlib only — zero pip installs required).
Runs every 30 minutes via GitHub Actions to refresh data.json and emit
last_diff.txt ONLY when actual values, El Nino odds, or top headlines change.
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
DIFF_PATH = os.environ.get("MACRO_DIFF_PATH", "last_diff.txt")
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
    ("MACRO", "https://feeds.bbci.co.uk/news/business/rss.xml"),
    ("MACRO", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258"),
    ("ENERGY", "https://oilprice.com/rss/main"),
    ("CYBER", "https://feeds.feedburner.com/TheHackersNews"),
    ("CRYPTO", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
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
            for node in root.findall(".//item")[:5]:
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


def fetch_coingecko_crypto(existing_crypto: dict) -> dict:
    url = "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin,ethereum,solana&vs_currencies=usd&include_24hr_change=true"
    try:
        raw = json.loads(http_get(url))
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        return {
            **existing_crypto,
            "btcUsd": round(raw["bitcoin"]["usd"], 2),
            "btc24h": round(raw["bitcoin"].get("usd_24h_change", 0.0), 2),
            "ethUsd": round(raw["ethereum"]["usd"], 2),
            "eth24h": round(raw["ethereum"].get("usd_24h_change", 0.0), 2),
            "solUsd": round(raw["solana"]["usd"], 2),
            "sol24h": round(raw["solana"].get("usd_24h_change", 0.0), 2),
            "updatedUtc": stamp,
            "source": "CoinGecko Free API",
        }
    except Exception as exc:
        print(f"[WARN] CoinGecko crypto fetch skipped: {exc}")
        return existing_crypto


def main():
    data = load_existing()
    prev_values = dict(data.get("values", {}))
    prev_odds = (data.get("elNino") or {}).get("oddsText", "")
    prev_top_title = ((data.get("headlines") or [{}])[0] or {}).get("title", "")

    values = data.setdefault("values", {})
    meta = data.setdefault("fieldMeta", {})
    now_utc = dt.datetime.now(dt.timezone.utc)
    updated_count = 0
    diffs = []

    for key, series_id in FRED_SERIES.items():
        try:
            val, date_str = fetch_fred_latest(series_id)
            if val is not None:
                rounded = round(val, 4) if key == "usdcad" else round(val, 2)
                if key in prev_values and float(prev_values[key]) != float(rounded):
                    diffs.append(f"{key.upper()}: {prev_values[key]} -> {rounded} ({date_str})")
                values[key] = rounded
                meta[key] = f"FRED {series_id} ({date_str})"
                updated_count += 1
                print(f"[OK] {key} = {values[key]} (FRED {series_id} {date_str})")
        except Exception as exc:
            print(f"[WARN] FRED {series_id} failed: {exc}")

    new_el_nino = fetch_noaa_enso(data.get("elNino", {}))
    if new_el_nino.get("oddsText", "") != prev_odds and prev_odds:
        diffs.append("EL NINO UPDATE: " + new_el_nino.get("oddsText", "")[:140])
    data["elNino"] = new_el_nino

    prev_btc = (data.get("crypto") or {}).get("btcUsd")
    new_crypto = fetch_coingecko_crypto(data.get("crypto", {}))
    if prev_btc and new_crypto.get("btcUsd") and abs(new_crypto["btcUsd"] - prev_btc) / prev_btc >= 0.03:
        diffs.append(f"BTC MOVE >=3%: ${prev_btc:,.0f} -> ${new_crypto['btcUsd']:,.0f}")
    data["crypto"] = new_crypto

    headlines = fetch_rss_headlines(max_items=22)
    if headlines:
        new_top = headlines[0].get("title", "")
        if new_top and new_top != prev_top_title and prev_top_title:
            diffs.append(f"[{headlines[0].get('tag', 'NEWS')}] {new_top[:120]}")
        data["headlines"] = headlines
        updated_count += 1
        print(f"[OK] Headlines fetched: {len(headlines)}")

    # Write diff summary only when real changes occurred (empty file = stay silent)
    with open(DIFF_PATH, "w", encoding="utf-8") as df:
        df.write("\n".join(diffs))
    print(f"[DIFF] {len(diffs)} real change(s) detected.")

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
