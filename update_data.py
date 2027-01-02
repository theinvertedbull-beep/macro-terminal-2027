#!/usr/bin/env python3
"""
MACRO-2027 Institutional Raw Data Updater (stdlib only — zero pip installs required).
Runs every 30 minutes via GitHub Actions to refresh data.json with raw, timestamped data:
  1. FRED Macro Rates & US Dollar Liquidity Plumbing (WALCL - TGA - RRP, SOFR, EFFR, IORB, DFII10, HY OAS, etc.)
  2. CoinGecko Spot Prices (BTC, ETH, SOL) & Stablecoin Peg Monitor (USDT, USDC, FDUSD, USDe)
  3. OKX Public Derivatives (OI, Funding, Mark/Index Basis) & L2 Order Book Depth/Slippage ($500K/$2M/$5M)
  4. Deribit Public Derivatives & Options Surface (Perp OI/Funding/Basis, 30d DVOL, Put/Call OI)
  5. NOAA ENSO Bulletin + RSS Headlines (BBC Business, CNBC Economy, OilPrice, Hacker News, CoinDesk)
  6. Feed Health Audit (eventTime vs ingestTime, missCount, LIVE/STALE status)
Emits last_diff.txt ONLY when actual numeric values, risk thresholds, or top headlines change.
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
USER_AGENT = "MacroTerminal2027/2.0 (+https://github.com/)"
TIMEOUT_SEC = 15

# Core macro ticker FRED series (backward compatible with data.json["values"])
FRED_SERIES = {
    "us10y": "DGS10",
    "brent": "DCOILBRENTEU",
    "wti": "DCOILWTICO",
    "usdjpy": "DEXJPUS",
    "usdcad": "DEXCAUS",
}

# Institutional Dollar Liquidity & Funding Plumbing (all free FRED CSV)
FRED_LIQUIDITY_SERIES = {
    "walcl": ("WALCL", "Fed Total Assets ($M)"),
    "tga": ("WTREGEN", "Treasury General Account ($M)"),
    "rrp": ("RRPONTSYD", "Overnight Reverse Repo ($B)"),
    "sofr": ("SOFR", "SOFR (%)"),
    "effr": ("EFFR", "EFFR (%)"),
    "iorb": ("IORB", "IORB (%)"),
    "dgs2": ("DGS2", "US 2Y Treasury (%)"),
    "dfii10": ("DFII10", "US 10Y TIPS Real (%)"),
    "t10y2y": ("T10Y2Y", "10Y-2Y Spread (%)"),
    "t10y3m": ("T10Y3M", "10Y-3M Spread (%)"),
    "hy_oas": ("BAMLH0A0HYM2", "US HY OAS (%)"),
    "nfci": ("NFCI", "Chicago Fed NFCI"),
}

RSS_FEEDS = [
    ("MACRO", "https://feeds.bbci.co.uk/news/business/rss.xml"),
    ("MACRO", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258"),
    ("ENERGY", "https://oilprice.com/rss/main"),
    ("CYBER", "https://feeds.feedburner.com/TheHackersNews"),
    ("CRYPTO", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
]

NOAA_ENSO_URL = "https://www.cpc.ncep.noaa.gov/products/analysis_monitoring/enso_advisory/ensodisc.shtml"

OKX_PERPS = [
    ("BTC", "BTC-USDT-SWAP"),
    ("ETH", "ETH-USDT-SWAP"),
    ("SOL", "SOL-USDT-SWAP"),
]

DERIBIT_PERPS = [
    ("BTC", "BTC-PERPETUAL", "BTC"),
    ("ETH", "ETH-PERPETUAL", "ETH"),
    ("SOL", "SOL_USDC-PERPETUAL", None),
]

STABLECOIN_IDS = {
    "USDT": "tether",
    "USDC": "usd-coin",
    "FDUSD": "first-digital-usd",
    "USDe": "ethena-usde",
}

SLIPPAGE_TICKETS_USD = [500_000, 2_000_000, 5_000_000]


def utc_now_str() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def ms_to_utc_str(ms_val) -> str:
    try:
        return dt.datetime.fromtimestamp(float(ms_val) / 1000.0, tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return utc_now_str()


def http_get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
        return resp.read().decode("utf-8", errors="replace")


def http_get_json(url: str):
    return json.loads(http_get(url))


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


def record_health(health: dict, key: str, ok: bool, event_time: str = "", detail: str = ""):
    prev = health.get(key, {})
    miss = 0 if ok else int(prev.get("missCount", 0)) + 1
    status = "LIVE" if ok else ("STALE" if miss >= 2 else "RETRY")
    health[key] = {
        "status": status,
        "missCount": miss,
        "lastSuccessUtc": utc_now_str() if ok else prev.get("lastSuccessUtc", "NEVER"),
        "eventTime": event_time or prev.get("eventTime", ""),
        "detail": detail,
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


def fetch_fred_liquidity(existing_liq: dict, health: dict) -> dict:
    out = dict(existing_liq or {})
    series_out = dict(out.get("series", {}))
    ok_count = 0
    latest_date = ""

    for key, (series_id, label) in FRED_LIQUIDITY_SERIES.items():
        try:
            val, date_str = fetch_fred_latest(series_id)
            if val is not None:
                series_out[key] = {
                    "id": series_id,
                    "label": label,
                    "value": round(val, 4),
                    "date": date_str,
                }
                ok_count += 1
                if date_str > latest_date:
                    latest_date = date_str
        except Exception as exc:
            print(f"[WARN] FRED {series_id} failed: {exc}")

    # Compute raw US Net Liquidity = WALCL ($M) - TGA ($M) - RRP ($B * 1000) -> $T
    walcl = (series_out.get("walcl") or {}).get("value")
    tga = (series_out.get("tga") or {}).get("value")
    rrp = (series_out.get("rrp") or {}).get("value")
    if walcl is not None and tga is not None and rrp is not None:
        net_liq_t = (walcl - tga - (rrp * 1000.0)) / 1_000_000.0
        out["netLiquidityT"] = round(net_liq_t, 3)
        out["netLiquidityDates"] = (
            f"WALCL {series_out['walcl']['date']} / TGA {series_out['tga']['date']} / RRP {series_out['rrp']['date']}"
        )

    sofr = (series_out.get("sofr") or {}).get("value")
    iorb = (series_out.get("iorb") or {}).get("value")
    if sofr is not None and iorb is not None:
        out["sofrMinusIorbBps"] = round((sofr - iorb) * 100.0, 1)

    out["series"] = series_out
    out["ingestUtc"] = utc_now_str()
    record_health(
        health,
        "fred_liquidity",
        ok_count > 0,
        event_time=latest_date,
        detail=f"{ok_count}/{len(FRED_LIQUIDITY_SERIES)} series",
    )
    print(f"[OK] FRED liquidity series fetched: {ok_count}/{len(FRED_LIQUIDITY_SERIES)}")
    return out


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
                "checkedUtc": utc_now_str(),
            }
    except Exception as exc:
        print(f"[WARN] NOAA ENSO fetch skipped: {exc}")
    return existing_el_nino


def fetch_rss_headlines(health: dict, max_items: int = 22) -> list:
    items = []
    seen = set()
    ok_feeds = 0
    for tag, feed_url in RSS_FEEDS:
        try:
            xml_text = http_get(feed_url)
            root = ET.fromstring(xml_text)
            ok_feeds += 1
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
    record_health(health, "rss_feeds", ok_feeds > 0, event_time=utc_now_str(), detail=f"{ok_feeds}/{len(RSS_FEEDS)} feeds")
    return items[:max_items]


def fetch_coingecko_spot_and_stables(existing_crypto: dict, existing_stables: dict, health: dict):
    all_ids = "bitcoin,ethereum,solana," + ",".join(STABLECOIN_IDS.values())
    url = (
        f"https://api.coingecko.com/api/v3/simple/price?"
        f"ids={all_ids}&vs_currencies=usd&include_24hr_change=true&include_last_updated_at=true"
    )
    try:
        raw = http_get_json(url)
        stamp = utc_now_str()
        btc_ev = ms_to_utc_str(raw["bitcoin"].get("last_updated_at", 0) * 1000) if raw.get("bitcoin", {}).get("last_updated_at") else stamp
        new_crypto = {
            **existing_crypto,
            "btcUsd": round(raw["bitcoin"]["usd"], 2),
            "btc24h": round(raw["bitcoin"].get("usd_24h_change", 0.0), 2),
            "ethUsd": round(raw["ethereum"]["usd"], 2),
            "eth24h": round(raw["ethereum"].get("usd_24h_change", 0.0), 2),
            "solUsd": round(raw["solana"]["usd"], 2),
            "sol24h": round(raw["solana"].get("usd_24h_change", 0.0), 2),
            "updatedUtc": stamp,
            "eventTimeUtc": btc_ev,
            "source": "CoinGecko Free API",
        }
        stables_rows = []
        for sym, cg_id in STABLECOIN_IDS.items():
            row = raw.get(cg_id)
            if not row or "usd" not in row:
                continue
            px = float(row["usd"])
            dev_bps = round((px - 1.0) * 10000.0, 1)
            ev_ts = ms_to_utc_str(row.get("last_updated_at", 0) * 1000) if row.get("last_updated_at") else stamp
            stables_rows.append({
                "symbol": sym,
                "priceUsd": round(px, 4),
                "devBps": dev_bps,
                "chg24h": round(float(row.get("usd_24h_change", 0.0)), 3),
                "eventTimeUtc": ev_ts,
                "status": "DEPEG" if abs(dev_bps) >= 25 else ("WARN" if abs(dev_bps) >= 15 else "OK"),
            })
        new_stables = {"rows": stables_rows, "ingestUtc": stamp, "source": "CoinGecko Free API"}
        record_health(health, "coingecko", True, event_time=btc_ev, detail="BTC/ETH/SOL + 4 stables")
        print(f"[OK] CoinGecko BTC=${new_crypto['btcUsd']} + {len(stables_rows)} stablecoins")
        return new_crypto, new_stables
    except Exception as exc:
        print(f"[WARN] CoinGecko fetch skipped: {exc}")
        record_health(health, "coingecko", False, detail=str(exc)[:80])
        return existing_crypto, existing_stables


def compute_book_slippage(levels: list, target_usd: float, side: str):
    """Walk L2 book levels [(price, size_usd), ...] to compute VWAP slippage in bps vs top of book."""
    if not levels:
        return None
    best_px = levels[0][0]
    remaining = target_usd
    filled_usd = 0.0
    filled_qty = 0.0
    for px, usd_liq in levels:
        if remaining <= 0:
            break
        take_usd = min(remaining, usd_liq)
        filled_usd += take_usd
        filled_qty += take_usd / px
        remaining -= take_usd
    if filled_qty <= 0 or remaining > target_usd * 0.05:
        return None  # Insufficient depth inside fetched L2 window
    vwap = filled_usd / filled_qty
    slip_bps = ((vwap - best_px) / best_px) * 10000.0 if side == "buy" else ((best_px - vwap) / best_px) * 10000.0
    return round(max(0.0, slip_bps), 2)


def fetch_okx_derivatives_and_depth(existing_okx: dict, existing_depth: dict, health: dict):
    deriv_rows = {}
    depth_rows = []
    ok_count = 0
    latest_ev = ""
    stamp = utc_now_str()

    # Fetch contract sizes once for accurate USD notional depth
    ct_val_map = {}
    try:
        inst_res = http_get_json("https://www.okx.com/api/v5/public/instruments?instType=SWAP")
        for it in inst_res.get("data", []):
            if it.get("instId") in {p[1] for p in OKX_PERPS}:
                ct_val_map[it["instId"]] = float(it.get("ctVal", 1.0))
    except Exception as exc:
        print(f"[WARN] OKX instruments skipped: {exc}")

    for sym, inst_id in OKX_PERPS:
        row = {"symbol": sym, "instId": inst_id}
        try:
            fr_res = http_get_json(f"https://www.okx.com/api/v5/public/funding-rate?instId={inst_id}")
            fr_data = (fr_res.get("data") or [{}])[0]
            fr = float(fr_data.get("fundingRate", 0.0))
            ev_ts = ms_to_utc_str(fr_data.get("fundingTime")) if fr_data.get("fundingTime") else stamp
            row["funding8hPct"] = round(fr * 100.0, 4)
            row["fundingAnnPct"] = round(fr * 3.0 * 365.0 * 100.0, 2)
            row["eventTimeUtc"] = ev_ts
            latest_ev = ev_ts
            ok_count += 1
        except Exception as exc:
            print(f"[WARN] OKX funding {inst_id} failed: {exc}")

        try:
            oi_res = http_get_json(f"https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId={inst_id}")
            oi_data = (oi_res.get("data") or [{}])[0]
            oi_usd = float(oi_data.get("oiUsd", 0.0)) if oi_data.get("oiUsd") else 0.0
            row["oiUsdM"] = round(oi_usd / 1_000_000.0, 1)
            row["oiCcy"] = round(float(oi_data.get("oiCcy", 0.0)), 1)
        except Exception as exc:
            print(f"[WARN] OKX OI {inst_id} failed: {exc}")

        try:
            mk_res = http_get_json(f"https://www.okx.com/api/v5/public/mark-price?instType=SWAP&instId={inst_id}")
            ix_res = http_get_json(f"https://www.okx.com/api/v5/market/index-tickers?instId={sym}-USDT")
            mark_px = float((mk_res.get("data") or [{}])[0].get("markPx", 0.0))
            idx_px = float((ix_res.get("data") or [{}])[0].get("idxPx", 0.0))
            if mark_px > 0 and idx_px > 0:
                row["markPx"] = round(mark_px, 2)
                row["indexPx"] = round(idx_px, 2)
                row["basisBps"] = round(((mark_px - idx_px) / idx_px) * 10000.0, 1)
        except Exception as exc:
            print(f"[WARN] OKX basis {inst_id} failed: {exc}")

        deriv_rows[sym] = row

        # L2 Order Book Depth & Slippage
        try:
            bk_res = http_get_json(f"https://www.okx.com/api/v5/market/books?instId={inst_id}&sz=200")
            bk = (bk_res.get("data") or [{}])[0]
            ct_val = ct_val_map.get(inst_id, 1.0)
            asks = [(float(a[0]), float(a[1]) * ct_val * float(a[0])) for a in bk.get("asks", [])]
            bids = [(float(b[0]), float(b[1]) * ct_val * float(b[0])) for b in bk.get("bids", [])]
            if asks and bids:
                mid = (asks[0][0] + bids[0][0]) / 2.0
                spread_bps = round(((asks[0][0] - bids[0][0]) / mid) * 10000.0, 2)
                bid_05 = sum(u for p, u in bids if p >= mid * 0.995) / 1_000_000.0
                ask_05 = sum(u for p, u in asks if p <= mid * 1.005) / 1_000_000.0
                bid_10 = sum(u for p, u in bids if p >= mid * 0.990) / 1_000_000.0
                ask_10 = sum(u for p, u in asks if p <= mid * 1.010) / 1_000_000.0
                depth_rows.append({
                    "symbol": sym,
                    "venue": "OKX SWAP",
                    "midPx": round(mid, 2),
                    "spreadBps": spread_bps,
                    "bid05M": round(bid_05, 2),
                    "ask05M": round(ask_05, 2),
                    "bid10M": round(bid_10, 2),
                    "ask10M": round(ask_10, 2),
                    "slip500kBps": compute_book_slippage(asks, SLIPPAGE_TICKETS_USD[0], "buy"),
                    "slip2mBps": compute_book_slippage(asks, SLIPPAGE_TICKETS_USD[1], "buy"),
                    "slip5mBps": compute_book_slippage(asks, SLIPPAGE_TICKETS_USD[2], "buy"),
                    "eventTimeUtc": ms_to_utc_str(bk.get("ts")) if bk.get("ts") else stamp,
                })
        except Exception as exc:
            print(f"[WARN] OKX book {inst_id} failed: {exc}")

    record_health(health, "okx_public", ok_count > 0, event_time=latest_ev, detail=f"{ok_count}/3 perps · {len(depth_rows)} books")
    new_okx = {"perps": deriv_rows, "ingestUtc": stamp, "source": "OKX Public API"} if ok_count > 0 else existing_okx
    new_depth = {"rows": depth_rows, "ingestUtc": stamp, "source": "OKX L2 Book (200 lvls)"} if depth_rows else existing_depth
    print(f"[OK] OKX perps: {ok_count}/3, L2 books: {len(depth_rows)}")
    return new_okx, new_depth


def fetch_deribit_derivatives(existing_deribit: dict, health: dict) -> dict:
    perps = {}
    ok_count = 0
    latest_ev = ""
    stamp = utc_now_str()

    for sym, inst_name, dvol_ccy in DERIBIT_PERPS:
        row = {"symbol": sym, "instName": inst_name}
        try:
            t_res = http_get_json(f"https://www.deribit.com/api/v2/public/ticker?instrument_name={inst_name}")
            td = t_res.get("result") or {}
            oi_usd = float(td.get("open_interest", 0.0))
            fr = float(td.get("current_funding", 0.0))
            mark_px = float(td.get("mark_price", 0.0))
            idx_px = float(td.get("index_price", 0.0))
            ev_ts = ms_to_utc_str(td.get("timestamp")) if td.get("timestamp") else stamp
            row.update({
                "oiUsdM": round(oi_usd / 1_000_000.0, 1),
                "funding8hPct": round(fr * 100.0, 4),
                "fundingAnnPct": round(fr * 3.0 * 365.0 * 100.0, 2),
                "markPx": round(mark_px, 2),
                "indexPx": round(idx_px, 2),
                "basisBps": round(((mark_px - idx_px) / idx_px) * 10000.0, 1) if idx_px > 0 else 0.0,
                "eventTimeUtc": ev_ts,
            })
            latest_ev = ev_ts
            ok_count += 1
        except Exception as exc:
            print(f"[WARN] Deribit ticker {inst_name} failed: {exc}")

        if dvol_ccy:
            try:
                now_ms = int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000)
                start_ms = now_ms - 3600 * 1000 * 6
                dv_res = http_get_json(
                    f"https://www.deribit.com/api/v2/public/get_volatility_index_data?"
                    f"currency={dvol_ccy}&resolution=3600&start_timestamp={start_ms}&end_timestamp={now_ms}"
                )
                dv_data = (dv_res.get("result") or {}).get("data") or []
                if dv_data:
                    row["dvol30d"] = round(float(dv_data[-1][4]), 2)
            except Exception as exc:
                print(f"[WARN] Deribit DVOL {dvol_ccy} failed: {exc}")

            try:
                opt_res = http_get_json(
                    f"https://www.deribit.com/api/v2/public/get_book_summary_by_currency?currency={dvol_ccy}&kind=option"
                )
                call_oi = 0.0
                put_oi = 0.0
                for o in opt_res.get("result") or []:
                    iname = o.get("instrument_name", "")
                    oi = float(o.get("open_interest", 0.0))
                    if iname.endswith("-C"):
                        call_oi += oi
                    elif iname.endswith("-P"):
                        put_oi += oi
                if call_oi > 0:
                    row["optPutCallOi"] = round(put_oi / call_oi, 2)
                    row["optTotalOiCcy"] = round(call_oi + put_oi, 1)
            except Exception as exc:
                print(f"[WARN] Deribit options {dvol_ccy} failed: {exc}")

        perps[sym] = row

    record_health(health, "deribit_public", ok_count > 0, event_time=latest_ev, detail=f"{ok_count}/3 perps + DVOL/P-C")
    print(f"[OK] Deribit perps: {ok_count}/3")
    return {"perps": perps, "ingestUtc": stamp, "source": "Deribit Public API"} if ok_count > 0 else existing_deribit


def main():
    data = load_existing()
    prev_values = dict(data.get("values", {}))
    prev_odds = (data.get("elNino") or {}).get("oddsText", "")
    prev_top_title = ((data.get("headlines") or [{}])[0] or {}).get("title", "")
    health = dict(data.get("feedHealth", {}))

    values = data.setdefault("values", {})
    meta = data.setdefault("fieldMeta", {})
    now_utc = dt.datetime.now(dt.timezone.utc)
    updated_count = 0
    diffs = []

    # 1. Core FRED macro tickers
    fred_ok = 0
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
                fred_ok += 1
                print(f"[OK] {key} = {values[key]} (FRED {series_id} {date_str})")
        except Exception as exc:
            print(f"[WARN] FRED {series_id} failed: {exc}")
    record_health(health, "fred_core", fred_ok > 0, event_time=utc_now_str(), detail=f"{fred_ok}/{len(FRED_SERIES)} series")

    # 2. FRED Dollar Liquidity Plumbing
    new_liq = fetch_fred_liquidity(data.get("liquidity", {}), health)
    if new_liq.get("sofrMinusIorbBps") is not None and abs(new_liq["sofrMinusIorbBps"]) >= 10:
        diffs.append(f"FUNDING STRESS: SOFR-IORB = {new_liq['sofrMinusIorbBps']:+.1f} bps")
    data["liquidity"] = new_liq
    if new_liq.get("series"):
        updated_count += 1

    # 3. NOAA ENSO
    new_el_nino = fetch_noaa_enso(data.get("elNino", {}))
    if new_el_nino.get("oddsText", "") != prev_odds and prev_odds:
        diffs.append("EL NINO UPDATE: " + new_el_nino.get("oddsText", "")[:140])
    data["elNino"] = new_el_nino

    # 4. CoinGecko Spot + Stablecoin Peg Monitor
    prev_btc = (data.get("crypto") or {}).get("btcUsd")
    new_crypto, new_stables = fetch_coingecko_spot_and_stables(
        data.get("crypto", {}), data.get("stablecoins", {}), health
    )
    if prev_btc and new_crypto.get("btcUsd") and abs(new_crypto["btcUsd"] - prev_btc) / prev_btc >= 0.03:
        diffs.append(f"BTC MOVE >=3%: ${prev_btc:,.0f} -> ${new_crypto['btcUsd']:,.0f}")
    for st in new_stables.get("rows", []):
        if abs(st.get("devBps", 0)) >= 25:
            diffs.append(f"STABLECOIN DEPEG: {st['symbol']} ${st['priceUsd']} ({st['devBps']:+.1f} bps)")
    data["crypto"] = new_crypto
    data["stablecoins"] = new_stables
    if new_crypto.get("btcUsd"):
        updated_count += 1

    # 5. OKX Public Perp OI / Funding / Basis + L2 Order Book Depth/Slippage
    new_okx, new_depth = fetch_okx_derivatives_and_depth(
        data.get("okxDerivs", {}), data.get("orderBookDepth", {}), health
    )
    data["okxDerivs"] = new_okx
    data["orderBookDepth"] = new_depth
    if new_okx.get("perps"):
        updated_count += 1

    # 6. Deribit Public Perp OI / Funding / DVOL / Put-Call OI
    new_deribit = fetch_deribit_derivatives(data.get("deribitDerivs", {}), health)
    data["deribitDerivs"] = new_deribit
    if new_deribit.get("perps"):
        updated_count += 1

    # 7. RSS Headlines
    headlines = fetch_rss_headlines(health, max_items=22)
    if headlines:
        new_top = headlines[0].get("title", "")
        if new_top and new_top != prev_top_title and prev_top_title:
            diffs.append(f"[{headlines[0].get('tag', 'NEWS')}] {new_top[:120]}")
        data["headlines"] = headlines
        updated_count += 1
        print(f"[OK] Headlines fetched: {len(headlines)}")

    data["feedHealth"] = health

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