#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BTC whale alerts -> Telegram. One-shot script for GitHub Actions.

Each run: finds big BTC transactions (confirmed in the lookback window + mempool),
labels who is behind them (free open datasets + labels_custom.json), and sends
a Telegram alert. Seen txids are kept in state/seen.json (restored via Actions cache).

Alert ON/OFF: file ke shuru mein ALERT_* lines (True / False).

Env:  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID           (GitHub Secrets)
      MIN_BTC=1500  MEGA_BTC=2000  LOOKBACK_MIN=45  FIRST_RUN_SILENT=true
      LOOP_MINUTES=0 (one-shot) or e.g. 345 (poll continuously)   POLL_SEC=60
      BLOCKCHAIR_KEY (optional)
All times in alerts are IST (UTC+5:30); INR values use CoinDCX BTCINR (fallback: USD/INR rate).
"""
import argparse
import gzip
import html
import json
import math
import os
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

true = TRUE = on = ON = True            # lowercase / OFF / off bhi chalega
false = FALSE = off = OFF = False
# ╔══════════════════════════ ALERT ON / OFF  (har alert ki ek line) ═══════════════════════════╗
#   True = ON,  False = OFF.  Badalke commit karo, agle session se lagu ho jayega.
ALERT_WHALE_TRANSFERS = True    # bade BTC whale transfer (MIN_BTC se upar) + labels + bullish/bearish
ALERT_ETF_REPORT      = True    # roz ka ETF flow report (BlackRock IBIT wagairah)
ALERT_ORDERFLOW       = True    # har 6 ghante order-flow report (Binance / Coinbase / Kraken buy-sell)
ALERT_PRICE_SPEED     = True    # CRASH / PUMP alarm (10 min / 1 ghanta / 24 ghante)
ALERT_NEWS            = True    # fresh breaking news (sirf pichle 20 minute ki)
ALERT_LIQUIDATION     = True    # liquidation wave (OKX)
ALERT_FEAR_GREED      = True    # Fear & Greed extreme / bada badlaav
ALERT_OPTION_CHAIN    = True    # option chain chart + summary har 2 ghante
ALERT_OPTION_BREACH   = True    # option support / resistance toot-ne par turant alert

OPTION_CHART_EVERY_MIN = 30     # option chain chart + summary har kitne minute mein (30 / 60 / 120 ...)
NEWS_EVERY_MIN         = 30     # crypto breaking news: itne minute mein sirf EK (sabse zaroori) khabar
# ╚═════════════════════════════════════════════════════════════════════════════════════════════╝
for _n in [n for n in list(globals()) if n.startswith("ALERT_")]:      # "False", 0, off, no  ->  OFF
    globals()[_n] = str(globals()[_n]).strip().lower() not in ("false", "0", "off", "no", "none", "")

BASE = Path(__file__).parent
STATE_DIR = Path(os.environ.get("STATE_DIR", BASE / "state"))
SEEN_FILE = STATE_DIR / "seen.json"
UA = {"User-Agent": "btc-whale-alerts/1.0"}
BC = "https://api.blockchair.com/bitcoin"
MS = "https://mempool.space"
LABEL_URLS = ["https://raw.githubusercontent.com/prettydeath/wallet-attribution/main/data/bitcoin.json.gz"]


def env_float(name, default):
    v = os.environ.get(name, "").strip()
    try:
        return float(v) if v else default
    except ValueError:
        return default


IST = timezone(timedelta(hours=5, minutes=30))


def log(msg):
    print("[%s IST] %s" % (datetime.now(IST).strftime("%H:%M:%S"), msg), flush=True)


def fmt_inr(x):
    """Indian style: Rs 12.34 Cr / 5.60 L."""
    if x >= 1e7:
        return "₹%s Cr" % format(x / 1e7, ",.2f")
    if x >= 1e5:
        return "₹%s L" % format(x / 1e5, ",.2f")
    return "₹%s" % format(x, ",.0f")


def ist_time(utc_str=None):
    """'YYYY-MM-DD HH:MM:SS' (UTC) -> '27 Nov 2026, 04:32 PM IST'; None -> now."""
    try:
        dt = datetime.strptime(utc_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc) if utc_str else datetime.now(timezone.utc)
    except ValueError:
        dt = datetime.now(timezone.utc)
    return dt.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")


# ───────────────────────── labels ─────────────────────────
def load_labels():
    """address -> (entity, category). Custom file overrides the public datasets."""
    labels = {}
    for url in LABEL_URLS:
        try:
            r = requests.get(url, headers=UA, timeout=120)
            r.raise_for_status()
            raw = r.content
            try:
                raw = gzip.decompress(raw)
            except OSError:
                pass
            for x in json.loads(raw):
                a = x.get("address")
                if a:
                    labels[a] = (x.get("entity") or x.get("label") or "unknown",
                                 str(x.get("category") or "").lower())
            log("labels loaded: %d addresses" % len(labels))
        except Exception as e:
            log("WARN label dataset failed (%s) - continuing without it" % str(e)[:80])
    custom = BASE / "labels_custom.json"
    if custom.exists():
        try:
            n = 0
            for ent in json.loads(custom.read_text(encoding="utf-8")).get("entities", []):
                for a in ent.get("addresses", []):
                    labels[a.strip()] = (ent["name"], str(ent.get("category", "")).lower())
                    n += 1
            log("custom labels: %d addresses" % n)
        except Exception as e:
            log("WARN labels_custom.json unreadable: %s" % e)
    return labels


# ───────────────────────── data sources ─────────────────────────
def bc_get(path, params):
    key = os.environ.get("BLOCKCHAIR_KEY", "").strip()
    if key:
        params = dict(params, key=key)
    r = requests.get(BC + path, params=params, headers=UA, timeout=25)
    r.raise_for_status()
    return r.json().get("data") or []


BC_OFF = {"until": 0.0}      # Blockchair cool-down (it blocks many datacenter IPs with HTTP 430)
SCAN = {"last": None}        # last block height scanned via mempool.space


HOSTS = ["https://mempool.space/api", "https://blockstream.info/api"]   # same (Esplora) API, load is split


def _api_get(path, prefer=0):
    """GET from mempool.space / blockstream.info; switches host on 429/5xx/network errors.
    Returns the response (a 404 is returned to the caller, not raised)."""
    last = None
    for k in range(5):
        try:
            r = requests.get(HOSTS[(prefer + k) % 2] + path, headers=UA, timeout=25)
        except requests.RequestException as e:
            last = e
            time.sleep(1)
            continue
        if r.status_code == 404:
            return r
        if r.status_code == 429 or r.status_code >= 500:
            last = RuntimeError("HTTP %d from %s" % (r.status_code, HOSTS[(prefer + k) % 2]))
            time.sleep(2 * k)
            continue
        r.raise_for_status()
        return r
    raise last or RuntimeError("all API hosts failed")


def _utc_str(epoch):
    try:
        return datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def scan_block(height, min_sats):
    """All non-coinbase txs in a block whose total outputs >= min_sats (full tx data included)."""
    r = _api_get("/block-height/%d" % height)
    if r.status_code == 404:
        raise RuntimeError("block %d not found" % height)
    bhash = r.text.strip()
    found, start, page, blk_time = [], 0, 0, None
    while True:
        r = _api_get("/block/%s/txs/%d" % (bhash, start), prefer=page % 2)
        if r.status_code == 404:          # past the last page (block size is an exact multiple of 25)
            if start == 0:
                raise RuntimeError("block %d txs not found" % height)
            break
        txs = r.json()
        if not txs:
            break
        if blk_time is None:
            blk_time = (txs[0].get("status") or {}).get("block_time")
        for t in txs:
            vin = t.get("vin") or []
            if vin and vin[0].get("is_coinbase"):
                continue
            total = sum(int(o.get("value", 0)) for o in t.get("vout", []))
            if total >= min_sats:
                found.append({"txid": t["txid"], "out_sats": total, "usd": None, "fee": int(t.get("fee") or 0),
                              "time": _utc_str((t.get("status") or {}).get("block_time")),
                              "status": "confirmed", "block": height, "detail": t})
        if len(txs) < 25:
            break
        start += 25
        page += 1
        time.sleep(0.3)
    return found, blk_time


SCAN_FAILS = {}


def scan_new_blocks(min_sats):
    tip = int(_api_get("/blocks/tip/height").text.strip())
    first = tip - 2 if SCAN["last"] is None else SCAN["last"] + 1     # first run: last 3 blocks
    first = max(first, tip - 5)
    out = []
    for h in range(first, tip + 1):
        t0 = time.time()
        try:
            found, blk_time = scan_block(h, min_sats)
        except Exception as e:
            SCAN_FAILS[h] = SCAN_FAILS.get(h, 0) + 1
            log("WARN block %d scan failed (%d/3): %s" % (h, SCAN_FAILS[h], str(e)[:80]))
            if SCAN_FAILS[h] >= 3:
                log("skipping block %d" % h)
                SCAN["last"] = h
                continue
            break                          # retry this block next poll; keep what we already found
        SCAN["last"] = h
        age = " | block age %d min" % ((time.time() - int(blk_time)) / 60) if blk_time else ""
        log("scanned block %d: %d big tx (scan took %ds%s)" % (h, len(found), time.time() - t0, age))
        out += found
    return out


def _norm_bc(t, status):
    block = t.get("block_id")
    return {"txid": str(t.get("hash") or t.get("id")), "out_sats": int(t.get("output_total") or 0),
            "usd": t.get("output_total_usd"), "fee": int(t.get("fee") or 0),
            "time": t.get("time") if status == "confirmed" else None, "status": status,
            "block": block if isinstance(block, int) and block > 0 else None}


def fetch_whales(min_sats, lookback):
    """Blockchair first (fast, if it allows us); otherwise scan new blocks on mempool.space."""
    out, ok = [], False
    if time.time() >= BC_OFF["until"]:
        try:
            rows = bc_get("/transactions", {"q": "time(~PT%dM),output_total(%d..),is_coinbase(false)" % (lookback, min_sats),
                                            "s": "output_total(desc)", "limit": 100})
            out += [_norm_bc(t, "confirmed") for t in rows]
            rows = bc_get("/mempool/transactions", {"q": "output_total(%d..)" % min_sats,
                                                    "s": "output_total(desc)", "limit": 50})
            out += [_norm_bc(t, "mempool") for t in rows]
            ok = True
        except Exception as e:
            BC_OFF["until"] = time.time() + 1800
            out = []
            log("WARN blockchair unavailable (%s) - using mempool.space block scan for 30 min" % str(e)[:60])
    if not ok:
        out += scan_new_blocks(min_sats)                       # confirmed whales
        try:                                                   # newest unconfirmed txs (small sample)
            for t in _api_get("/mempool/recent").json():
                if int(t.get("value", 0)) >= min_sats:
                    out.append({"txid": t["txid"], "out_sats": int(t["value"]), "usd": None,
                                "fee": int(t.get("fee") or 0), "time": None, "status": "mempool", "block": None})
        except Exception as e:
            log("WARN mempool recent failed: %s" % str(e)[:60])
    seen, uniq = set(), []
    for w in sorted(out, key=lambda x: (x["status"] != "confirmed", -x["out_sats"])):
        if w["txid"] not in seen:
            seen.add(w["txid"])
            uniq.append(w)
    return uniq


def btc_price(whales):
    try:
        r = requests.get(MS + "/api/v1/prices", headers=UA, timeout=15)
        r.raise_for_status()
        return float(r.json()["USD"])
    except Exception:
        for w in whales:
            if w.get("usd") and w["out_sats"]:
                return float(w["usd"]) / (w["out_sats"] / 1e8)
    return None


def btc_inr(usd_price):
    """INR per BTC: CoinDCX BTCINR ticker, else USD price x USD/INR rate."""
    try:
        r = requests.get("https://api.coindcx.com/exchange/ticker", headers=UA, timeout=15)
        r.raise_for_status()
        for t in r.json():
            if t.get("market") == "BTCINR":
                return float(t["last_price"])
    except Exception:
        pass
    try:
        r = requests.get("https://open.er-api.com/v6/latest/USD", headers=UA, timeout=15)
        r.raise_for_status()
        if usd_price:
            return usd_price * float(r.json()["rates"]["INR"])
    except Exception:
        pass
    return None


def tx_detail(txid):
    r = requests.get("%s/api/tx/%s" % (MS, txid), headers=UA, timeout=20)
    r.raise_for_status()
    return r.json()


# ───────────────────────── analysis ─────────────────────────
def side(addr_vals, labels):
    """Summarise one side: ('Binance, Kraken' | 'unknown', set(categories), labeled?)"""
    ents, cats = {}, set()
    for a, v in addr_vals.items():
        if a in labels:
            name, cat = labels[a]
            ents[name] = ents.get(name, 0) + v
            cats.add(cat)
    if not ents:
        return "unknown", cats, False
    top = sorted(ents, key=lambda k: -ents[k])[:3]
    return ", ".join(top), cats, True


def analyze(w, labels):
    """Return dict with net moved BTC (change excluded), from/to labels and flow type."""
    info = {"net_sats": w["out_sats"], "approx": True, "frm": "unknown", "to": "unknown", "flow": "Wallet to wallet", "signal": "neutral", "internal": False, "labeled": False, "same_entity": False,
            "inputs": 0, "outputs": 0}
    try:
        tx = w.get("detail") or tx_detail(w["txid"])
    except Exception as e:
        log("WARN tx detail failed %s: %s" % (w["txid"][:10], str(e)[:60]))
        return info
    ins, outs = {}, {}
    for v in tx.get("vin", []):
        p = v.get("prevout") or {}
        a = p.get("scriptpubkey_address")
        if a:
            ins[a] = ins.get(a, 0) + int(p.get("value", 0))
    for o in tx.get("vout", []):
        a = o.get("scriptpubkey_address")
        if a:
            outs[a] = outs.get(a, 0) + int(o.get("value", 0))
    moved = {a: v for a, v in outs.items() if a not in ins}      # outputs that are not change
    consolidation = not moved
    if consolidation:
        moved = outs
    elif len(outs) == 2 and not (set(outs) & set(ins)):
        # payment + change sent to a fresh address: count only the main output
        vals = sorted(outs.values(), reverse=True)
        if vals[1] <= 0.25 * vals[0]:
            top = max(outs, key=outs.get)
            moved = {top: outs[top]}
    frm, fcat, fknown = side(ins, labels)
    to, tcat, tknown = side(moved, labels)
    f_ex, t_ex = "exchange" in " ".join(fcat), "exchange" in " ".join(tcat)
    same_entity = fknown and tknown and frm == to
    if consolidation:
        flow = "Internal move / consolidation"
    elif fknown and tknown:
        flow = "Exchange to exchange" if f_ex and t_ex else "Known entity to known entity"
    elif f_ex:
        flow = "Exchange withdrawal"
    elif t_ex:
        flow = "Deposit to exchange"
    elif fknown or tknown:
        flow = "Known entity transfer"
    else:
        flow = "Wallet to wallet"
    if consolidation:
        signal = "neutral"
    elif t_ex and not f_ex:
        signal = "bearish"      # coins moving INTO an exchange -> possible selling
    elif f_ex and not t_ex:
        signal = "bullish"      # coins moving OUT of an exchange -> accumulation
    else:
        signal = "neutral"
    info.update(net_sats=sum(moved.values()), approx=False, frm=frm, to=to, flow=flow, signal=signal,
                internal=consolidation, labeled=(fknown or tknown), same_entity=same_entity,
                inputs=len(tx.get("vin", [])), outputs=len(tx.get("vout", [])))
    return info


# ───────────────────────── telegram ─────────────────────────
def tg_send(token, chat, text):
    try:
        r = requests.post("https://api.telegram.org/bot%s/sendMessage" % token,
                          json={"chat_id": chat, "text": text, "parse_mode": "HTML",
                                "disable_web_page_preview": True}, timeout=20)
        if r.ok:
            return True, ""
        try:
            return False, r.json().get("description", "HTTP %s" % r.status_code)
        except Exception:
            return False, "HTTP %s" % r.status_code
    except Exception as e:
        return False, str(e)


def fmt_alert(a, mega_btc):
    btc = a["net_sats"] / 1e8
    mega = btc >= mega_btc
    e = html.escape
    usd = " (≈ $%s)" % format(btc * a["price"], ",.0f") if a.get("price") else ""
    inr = "\n🇮🇳 ≈ %s" % fmt_inr(btc * a["price_inr"]) if a.get("price_inr") else ""
    status = "confirmed · block %s" % a["block"] if a["status"] == "confirmed" and a.get("block") else (
        "confirmed" if a["status"] == "confirmed" else "mempool (unconfirmed)")
    sig = {"bullish": "🟢 <b>BULLISH · BUY signal</b>", "bearish": "🔴 <b>BEARISH · SELL signal</b>"}.get(
        a.get("signal"), "⚪ <b>NEUTRAL</b> · no clear direction")
    lines = ["🚨🐳 <b>MEGA WHALE · BTC</b>" if mega else "🐋 <b>Whale alert · BTC</b>", sig, "",
             "💰 <b>%s BTC</b>%s%s%s" % (format(btc, ",.4f"), e(usd), " (approx)" if a["approx"] else "", e(inr)),
             "📤 From: %s" % e(a["frm"]), "📥 To: %s" % e(a["to"]), "🔀 %s" % e(a["flow"]),
             "⛓ %s" % e(status), "🕐 %s" % ist_time(a.get("time")), "💸 Fee: %s sat" % format(a["fee"], ","),
             '🔗 <a href="%s/tx/%s">%s...%s</a>' % (MS, a["txid"], a["txid"][:6], a["txid"][-4:])]
    live = ""
    if a.get("price"):
        live = "$%s" % format(a["price"], ",.0f")
    if a.get("price_inr"):
        live += (" · " if live else "") + fmt_inr(a["price_inr"])
    if live:
        lines.insert(4, "📈 BTC live price: %s" % e(live))
    return "\n".join(lines)


def send_batches(token, chat, alerts, mega_btc):
    """Combine alerts into messages (<4000 chars). Returns set of txids sent OK."""
    done, chunk, size = set(), [], 0
    parts = [(a["txid"], fmt_alert(a, mega_btc)) for a in alerts]

    def flush():
        nonlocal chunk, size
        if not chunk:
            return
        ok, err = tg_send(token, chat, "\n\n──────────\n\n".join(t for _, t in chunk))
        if ok:
            done.update(i for i, _ in chunk)
        else:
            log("ERROR telegram: %s" % err)
        chunk, size = [], 0
        time.sleep(1.1)

    for txid, text in parts:
        if size + len(text) > 3800 or len(chunk) >= 5:
            flush()
        chunk.append((txid, text))
        size += len(text)
    flush()
    return done


# ───────────────────────── state ─────────────────────────
def load_seen():
    try:
        return json.loads(SEEN_FILE.read_text(encoding="utf-8")), True
    except Exception:
        return {}, False


def save_seen(seen):
    cutoff = time.time() - 3 * 86400
    seen = {k: v for k, v in seen.items() if v > cutoff}
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    SEEN_FILE.write_text(json.dumps(seen), encoding="utf-8")


# ───────────────────────── REPORTS: ETF flows (A) + order-flow (B) ─────────────────────────
RS_FILE = STATE_DIR / "reports.json"
ETF_URL = "https://www.tftc.io/bitcoin-etf-flows/latest.json"    # free open JSON (CC BY 4.0), SoSoValue + Farside data
ETF_NAMES = {"IBIT": "BlackRock IBIT", "FBTC": "Fidelity FBTC", "GBTC": "Grayscale GBTC", "BTC": "Grayscale BTC Mini",
             "BITB": "Bitwise BITB", "ARKB": "ARK ARKB", "MSBT": "Morgan Stanley MSBT", "HODL": "VanEck HODL",
             "EZBC": "Franklin EZBC", "BRRR": "CoinShares BRRR", "BTCO": "Invesco BTCO", "BTCW": "WisdomTree BTCW",
             "DEFI": "Hashdex DEFI"}


def load_rs():
    try:
        return json.loads(RS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_rs(rs):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    RS_FILE.write_text(json.dumps(rs), encoding="utf-8")


def usd_short(x, sign=True):
    a = abs(x)
    body = "$%s" % (format(a / 1e9, ",.2f") + "B" if a >= 1e9 else format(a / 1e6, ",.1f") + "M")
    if not sign:
        return body
    return ("+" if x > 0 else "-" if x < 0 else "") + body


def etf_message(j):
    ss = j["latestSession"]
    net = float(ss["netFlowUsd"])
    per = {k: float(v) for k, v in (ss.get("perEtfUsd") or {}).items()}
    px = ss.get("btcCloseUsd")
    try:
        day = datetime.strptime(ss["date"], "%Y-%m-%d").strftime("%d %b %Y")
    except Exception:
        day = str(ss.get("date"))
    if net >= 50e6:
        head = "🟢 <b>BULLISH · BUY signal</b> (ETFs buying)"
    elif net <= -50e6:
        head = "🔴 <b>BEARISH · SELL signal</b> (ETFs selling)"
    else:
        head = "⚪ <b>NEUTRAL</b> · small net flow"
    btc_eq = lambda usd: " (≈ %s BTC)" % format(usd / px, "+,.0f") if px else ""
    lines = ["📊 <b>Bitcoin ETF flows · US session %s</b>" % day, head, "",
             "💰 Net: <b>%s</b>%s" % (usd_short(net), btc_eq(net))]
    if "IBIT" in per:
        lines.append("🏦 <b>BlackRock IBIT: %s</b>%s" % (usd_short(per["IBIT"]), btc_eq(per["IBIT"])))
    others = sorted(((k, v) for k, v in per.items() if k != "IBIT" and abs(v) >= 0.05e6), key=lambda kv: -abs(kv[1]))
    for k, v in others:
        lines.append("• %s: %s" % (ETF_NAMES.get(k, k), usd_short(v)))
    rec = j.get("recentSessions") or []
    if rec:
        tot = sum(float(x["netFlowUsd"]) for x in rec)
        lines += ["", "📉 Last %d sessions: %s" % (len(rec), ", ".join(usd_short(float(x["netFlowUsd"])) for x in rec)),
                  "   Total: <b>%s</b>" % usd_short(tot)]
    if px:
        lines.append("📈 BTC close: $%s" % format(px, ",.0f"))
    if ss.get("totalNetAssetsUsd"):
        lines.append("💼 ETF holdings: %s" % usd_short(float(ss["totalNetAssetsUsd"]), sign=False))
    lines += ["🕐 %s" % ist_time(), "<i>Data: TFTC (SoSoValue / Farside). Daily, after US close.</i>"]
    return "\n".join(lines)


def _iso_ts(x):
    return datetime.fromisoformat(x.replace("Z", "+00:00")).timestamp()


def coinbase_trades_since(cutoff, max_pages=250):
    """Coinbase BTC-USD trades newer than cutoff. side = MAKER side, so taker = opposite."""
    out, after, pages, oldest = [], None, 0, time.time()
    while pages < max_pages:
        params = {"limit": 1000}
        if after:
            params["after"] = after
        r = requests.get("https://api.exchange.coinbase.com/products/BTC-USD/trades", params=params,
                         headers=UA, timeout=20)
        if r.status_code == 429:
            time.sleep(2)
            continue
        r.raise_for_status()
        rows = r.json()
        if not rows:
            break
        for t in rows:
            ts = _iso_ts(t["time"])
            oldest = min(oldest, ts)
            if ts >= cutoff:
                out.append((ts, float(t["price"]), float(t["size"]), "buy" if t["side"] == "sell" else "sell"))
        after = rows[-1]["trade_id"]
        pages += 1
        if oldest < cutoff:
            break
        time.sleep(0.15)
    return out, oldest


def kraken_trades_since(cutoff, max_pages=60):
    """Kraken XBT/USD trades since cutoff; b = taker buy, s = taker sell."""
    out, since, pages = [], int(cutoff * 1e9), 0
    while pages < max_pages:
        r = requests.get("https://api.kraken.com/0/public/Trades",
                         params={"pair": "XBTUSD", "since": since, "count": 1000}, headers=UA, timeout=25)
        r.raise_for_status()
        j = r.json()
        if j.get("error"):
            raise RuntimeError(str(j["error"])[:80])
        res = j["result"]
        key = [k for k in res if k != "last"][0]
        rows = res[key]
        for x in rows:
            out.append((float(x[2]), float(x[0]), float(x[1]), "buy" if x[3] == "b" else "sell"))
        pages += 1
        if len(rows) < 1000:
            break
        since = res["last"]
        time.sleep(1.1)           # Kraken public rate limit
    return out


def flow_stats(trades, big_btc):
    buy = sum(t[2] for t in trades if t[3] == "buy")
    sell = sum(t[2] for t in trades if t[3] == "sell")
    bb = [t for t in trades if t[3] == "buy" and t[2] >= big_btc]
    bs = [t for t in trades if t[3] == "sell" and t[2] >= big_btc]
    usd_net = sum(t[1] * t[2] * (1 if t[3] == "buy" else -1) for t in trades)
    ordered = sorted(trades, key=lambda t: t[0])
    return {"buy": buy, "sell": sell, "net": buy - sell, "usd_net": usd_net, "n_bb": len(bb), "n_bs": len(bs),
            "big_net": sum(t[2] for t in bb) - sum(t[2] for t in bs),
            "first": ordered[0][1] if ordered else None, "last": ordered[-1][1] if ordered else None}


def coinbase_premium():
    cb = float(requests.get("https://api.exchange.coinbase.com/products/BTC-USD/ticker", headers=UA, timeout=15).json()["price"])
    refs = [("Binance", "https://api.binance.com/api/v3/ticker/price", {"symbol": "BTCUSDT"}, lambda j: float(j["price"])),
            ("Binance", "https://data-api.binance.vision/api/v3/ticker/price", {"symbol": "BTCUSDT"}, lambda j: float(j["price"])),
            ("Kraken USDT", "https://api.kraken.com/0/public/Ticker", {"pair": "XBTUSDT"},
             lambda j: float(list(j["result"].values())[0]["c"][0]))]
    for name, url, params, get in refs:
        try:
            r = requests.get(url, params=params, headers=UA, timeout=15)
            r.raise_for_status()
            ref = get(r.json())
            return cb - ref, (cb - ref) / ref * 100, name
        except Exception:
            continue
    return None


def binance_flow(hours):
    """Binance BTCUSDT taker buy/sell over the full window from 1-minute candles (one request)."""
    n = min(int(hours * 60), 1000)
    last_err = None
    for host in ("https://api.binance.com", "https://data-api.binance.vision"):
        try:
            r = requests.get(host + "/api/v3/klines", params={"symbol": "BTCUSDT", "interval": "1m", "limit": n},
                             headers=UA, timeout=20)
            r.raise_for_status()
            rows = r.json()
            vol = sum(float(k[5]) for k in rows)
            buy = sum(float(k[9]) for k in rows)
            q_vol = sum(float(k[7]) for k in rows)
            q_buy = sum(float(k[10]) for k in rows)
            return {"buy": buy, "sell": vol - buy, "net": 2 * buy - vol, "usd_net": 2 * q_buy - q_vol,
                    "first": float(rows[0][1]), "last": float(rows[-1][4]), "minutes": len(rows)}
        except Exception as e:
            last_err = e
    raise last_err


def _venue_lines(icon, name, st, big_btc, note=""):
    ls = ["%s <b>%s</b>%s" % (icon, name, note),
          "  Buy %s · Sell %s BTC" % (format(st["buy"], ",.0f"), format(st["sell"], ",.0f")),
          "  Net <b>%s BTC</b> (≈ %s)" % (format(st["net"], "+,.0f"), usd_short(st["usd_net"]))]
    if "n_bb" in st:
        ls.append("  Big trades ≥%g BTC: %d buys / %d sells → net %s BTC"
                  % (big_btc, st["n_bb"], st["n_bs"], format(st["big_net"], "+,.0f")))
    return ls


def flow_message(hours, big_btc):
    """Verdict uses only venues that cover the FULL window; partial venues are shown but not counted."""
    now = time.time()
    cutoff = now - hours * 3600
    lines, counted, partial_names = [], [], []
    first = last = None

    try:                                                   # Binance (full window, one request)
        st = binance_flow(hours)
        lines += _venue_lines("🟡", "Binance", st, big_btc)
        counted.append(("Binance", st))
        first, last = st["first"], st["last"]
    except Exception as e:
        log("WARN binance klines failed: %s" % str(e)[:80])
        lines.append("🟡 Binance: data unavailable")

    try:                                                   # Coinbase (paged trades, often only a short window)
        trades, oldest = coinbase_trades_since(cutoff)
        st = flow_stats(trades, big_btc)
        covered = (now - oldest) / 3600
        full = oldest <= cutoff + 600
        log("coinbase: %d trades, covered %.1fh of %gh" % (len(trades), min(covered, hours), hours))
        lines += _venue_lines("🇺🇸", "Coinbase (US institutions)", st, big_btc,
                              "" if full else " — only last %.1fh, not in verdict" % covered)
        if full:
            counted.append(("Coinbase", st))
        else:
            partial_names.append("Coinbase")
        if first is None:
            first, last = st["first"], st["last"]
    except Exception as e:
        log("WARN coinbase trades failed: %s" % str(e)[:80])
        lines.append("🇺🇸 Coinbase: data unavailable")

    try:                                                   # Kraken (paged trades)
        kt = kraken_trades_since(cutoff)
        st = flow_stats(kt, big_btc)
        last_ts = max((t[0] for t in kt), default=0)
        full = bool(kt) and now - last_ts <= 900
        log("kraken: %d trades, %s" % (len(kt), "full window" if full else "partial"))
        lines += _venue_lines("🌐", "Kraken", st, big_btc,
                              "" if full else " — partial data, not in verdict")
        if full:
            counted.append(("Kraken", st))
        else:
            partial_names.append("Kraken")
        if first is None:
            first, last = st["first"], st["last"]
    except Exception as e:
        log("WARN kraken trades failed: %s" % str(e)[:80])
        lines.append("🌐 Kraken: data unavailable")

    if not counted:
        return None
    tot_buy = sum(st["buy"] for _, st in counted)
    tot_sell = sum(st["sell"] for _, st in counted)
    share = tot_buy / (tot_buy + tot_sell) * 100
    if share >= 55:
        head = "🟢 <b>BULLISH · BUY signal</b> (buyers aggressive)"
    elif share <= 45:
        head = "🔴 <b>BEARISH · SELL signal</b> (sellers aggressive)"
    else:
        head = "⚪ <b>NEUTRAL</b> · balanced"
    out = ["📊 <b>BTC order-flow · last %gh</b>" % hours, head,
           "Buy share: <b>%.0f%%</b> (%s BTC bought vs %s sold)" % (share, format(tot_buy, ",.0f"), format(tot_sell, ",.0f")),
           "<i>Verdict from: %s (full %gh)</i>" % (" + ".join(n for n, _ in counted), hours), ""] + lines
    try:
        prem = coinbase_premium()
        if prem:
            out += ["", "💱 Coinbase premium: %s (%s%%) vs %s" % (format(prem[0], "+,.0f") + " $", format(prem[1], "+.3f"), prem[2])]
    except Exception:
        pass
    if first and last:
        out.append("📈 Price: $%s → $%s (%s%%)" % (format(first, ",.0f"), format(last, ",.0f"), format((last - first) / first * 100, "+.2f")))
    out += ["🕐 %s" % ist_time(), "<i>Taker flow = who hit the order book. Anonymous - no names.</i>"]
    return "\n".join(out)


def maybe_reports(cfg, rs, force=False):
    """A: ETF report when a new US session appears. B: order-flow every 6h (IST 00/06/12/18)."""
    if os.environ.get("REPORTS", "true").lower() == "false":
        return
    token, chat, now = cfg["token"], cfg["chat"], time.time()

    def deliver(text):
        if token and chat:
            ok, err = tg_send(token, chat, text)
            if not ok:
                log("ERROR telegram report: %s" % err)
            return ok
        print(text, "\n")
        return True

    if ALERT_ETF_REPORT and (force or now - rs.get("etf_checked", 0) >= 1200):
        rs["etf_checked"] = now
        try:
            j = requests.get(ETF_URL, headers=UA, timeout=25)
            j.raise_for_status()
            j = j.json()
            d = j["latestSession"]["date"]
            if force or d != rs.get("etf_date"):
                if deliver(etf_message(j)):
                    rs["etf_date"] = d
                    log("ETF report sent (session %s)" % d)
        except Exception as e:
            log("WARN ETF report failed: %s" % str(e)[:100])
        save_rs(rs)

    dt = datetime.now(IST)
    slot = "%s-%02d" % (dt.strftime("%Y-%m-%d"), dt.hour // 6 * 6)
    if ALERT_ORDERFLOW and (force or (slot != rs.get("flow_slot") and now - rs.get("flow_try", 0) >= 900)):
        rs["flow_try"] = now
        try:
            msg = flow_message(6, env_float("FLOW_BIG_BTC", 10))
            if msg and deliver(msg):
                rs["flow_slot"] = slot
                log("order-flow report sent (slot %s)" % slot)
        except Exception as e:
            log("WARN order-flow report failed: %s" % str(e)[:100])
        save_rs(rs)


# ───────────────────────── OPTION CHAIN (Delta Exchange India): support / resistance ─────────────────────────
DELTA_API = "https://api.india.delta.exchange/v2"
OPT_BASE_FILE = STATE_DIR / "opt_baseline.json"
DELTA_EXPIRY_HOUR_UTC = 12            # Delta options expire ~12:00 UTC (5:30 PM IST); same estimate as btc_option_chain.py


def _fnum(x, default=0.0):
    try:
        v = float(x)
        return v if v == v else default
    except (TypeError, ValueError):
        return default


def fetch_delta_options():
    """All BTC call/put tickers in one public call (same as btc_option_chain.py). -> (records, spot)."""
    r = requests.get(DELTA_API + "/tickers", params={"contract_types": "call_options,put_options",
                                                     "underlying_asset_symbols": "BTC"}, headers=UA, timeout=25)
    r.raise_for_status()
    size = env_float("OPT_CONTRACT_SIZE", 0.001)         # BTC per contract (verify once against the Delta app)
    recs, spots = [], []
    for t in r.json().get("result") or []:
        parts = str(t.get("symbol", "")).split("-")
        if len(parts) != 4 or parts[0] not in ("C", "P") or parts[1] != "BTC":
            continue
        try:
            exp = datetime.strptime(parts[3], "%d%m%y").date()
            strike = float(parts[2])
        except ValueError:
            continue
        q = t.get("quotes") or {}
        iv = _fnum(q.get("mark_iv") or t.get("mark_vol"))
        if 0 < iv <= 5:
            iv *= 100
        oi_c = t.get("oi_contracts")
        oi = _fnum(oi_c) * size if oi_c is not None else _fnum(t.get("oi"))
        sp = _fnum(t.get("spot_price"))
        if sp > 0:
            spots.append(sp)
        bid, ask, mark = _fnum(q.get("best_bid")), _fnum(q.get("best_ask")), _fnum(t.get("mark_price"))
        px = mark if mark > 0 else ((bid + ask) / 2 if bid > 0 and ask > 0 else _fnum(t.get("close")))
        recs.append({"sym": t["symbol"], "type": parts[0], "strike": strike, "expiry": exp, "oi": oi, "iv": iv, "px": px})
    if not recs:
        raise RuntimeError("no BTC options returned by Delta")
    spots.sort()
    return recs, (spots[len(spots) // 2] if spots else None)


def _exp_dt(d):
    return datetime(d.year, d.month, d.day, DELTA_EXPIRY_HOUR_UTC, 0, tzinfo=timezone.utc)


OPT_HIST_FILE = STATE_DIR / "opt_hist.json"


def _bs_delta(S, K, T, sigma, typ):
    try:
        d1 = (math.log(S / K) + 0.5 * sigma * sigma * T) / (sigma * math.sqrt(T))
        n = 0.5 * (1 + math.erf(d1 / math.sqrt(2)))
        return n if typ == "C" else n - 1
    except Exception:
        return 0.5 if typ == "C" else -0.5


def _bs_price(S, K, T, sigma, typ):
    try:
        d1 = (math.log(S / K) + 0.5 * sigma * sigma * T) / (sigma * math.sqrt(T))
        d2 = d1 - sigma * math.sqrt(T)
        N = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))
        return S * N(d1) - K * N(d2) if typ == "C" else K * N(-d2) - S * N(-d1)
    except Exception:
        return None


def _hist_add(recs, spot, ts):
    """Keep a snapshot (OI, premium, IV per contract) every ~20 min for the last 6h, to measure what changed in ~2h."""
    hist = _load_json(OPT_HIST_FILE, [])
    if hist and ts - hist[-1]["ts"] < 1100:
        return
    hist = [h for h in hist if ts - h["ts"] < 6 * 3600]
    hist.append({"ts": ts, "spot": spot, "d": {r["sym"]: [round(r["oi"], 4), round(r["px"], 2), round(r["iv"], 2)] for r in recs}})
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        OPT_HIST_FILE.write_text(json.dumps(hist), encoding="utf-8")
    except Exception:
        pass


def _pick_ref(ts):
    """Snapshot ~2h old (>=100 min); else the oldest one that is at least 30 min old; else None."""
    hist = _load_json(OPT_HIST_FILE, [])
    old = [h for h in hist if ts - h["ts"] >= 1800]
    if not old:
        return None
    two_h = [h for h in old if ts - h["ts"] >= 6000]
    return two_h[-1] if two_h else old[0]


def classify_oi(recs, spot, ref, now_dt):
    """Remark for EVERY (call/put, strike): what happened to OI since `ref`, and which way the option price moved.
    premium up (OI up OR down) = BUY · OI up + premium down = WRITE · OI down + premium down = LONG_UNWIND
    -> {("C"|"P", strike): (kind, dOI_btc, excess_premium_pct)}   kind also: OI_UP, OI_DOWN, FLAT"""
    if not ref:
        return {}
    mode = os.environ.get("OPT_PREMIUM_MODE", "raw").strip().lower()      # raw (default) | adjusted
    agg = {}
    for r in recs:
        old = ref["d"].get(r["sym"])
        a = agg.setdefault((r["type"], r["strike"]), [0.0, 0.0, 0.0])
        if not old:
            continue
        d_oi = r["oi"] - old[0]
        w = max(abs(d_oi), 1e-9)
        a[0] += d_oi
        if r["px"] > 0 and old[1] > 0:
            excess = r["px"] - old[1]                       # raw: simply how the option price moved (as on the chain)
            if mode == "adjusted":                          # fair price at NEW spot/time with the OLD IV -> what is left is demand
                T = max((_exp_dt(r["expiry"]) - now_dt).total_seconds() / 86400, 0.02) / 365
                theo = _bs_price(spot, r["strike"], T, (old[2] or r["iv"] or 50) / 100, r["type"])
                if theo is not None:
                    excess = r["px"] - theo
            a[1] += max(-300.0, min(300.0, excess / old[1] * 100)) * w
            a[2] += w
    thr, pth = env_float("OPT_MIN_OI_BTC", 2.0), env_float("OPT_MIN_PREMIUM_PCT", 3.0)
    out = {}
    for key, (d_oi, ws, w) in agg.items():
        pct = ws / w if w else 0.0
        if abs(d_oi) < thr:
            kind = "FLAT"
        elif d_oi > 0:
            kind = "BUY" if pct >= pth else "WRITE" if pct <= -pth else "OI_UP"
        else:
            kind = "BUY" if pct >= pth else "LONG_UNWIND" if pct <= -pth else "OI_DOWN"
        out[key] = (kind, d_oi, pct)
    return out


def detect_buying(recs, spot, ref, now_dt):
    """Only the BUY / WRITE strikes (used by the text summary)."""
    return {k: v for k, v in classify_oi(recs, spot, ref, now_dt).items() if v[0] in ("BUY", "WRITE")}


def _oi_baseline(recs, now_dt):
    """OI change since the first snapshot of the UTC day (Delta gives no COI)."""
    today = now_dt.strftime("%Y-%m-%d")
    base = _load_json(OPT_BASE_FILE, None)
    if not base or base.get("date") != today:
        base = {"date": today, "oi": {r["sym"]: r["oi"] for r in recs}}
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            OPT_BASE_FILE.write_text(json.dumps(base), encoding="utf-8")
        except Exception:
            pass
    return base["oi"]


def _max_pain(calls, puts):
    best, best_k = None, None
    for k in sorted(set(calls) | set(puts)):
        pain = sum(oi * max(0.0, k - kc) for kc, oi in calls.items()) + sum(oi * max(0.0, kp - k) for kp, oi in puts.items())
        if best is None or pain < best:
            best, best_k = pain, k
    return best_k


def _walls(calls, puts, spot, n=3):
    up = sorted(((k, v) for k, v in calls.items() if k > spot and v > 0), key=lambda kv: -kv[1])[:n]
    dn = sorted(((k, v) for k, v in puts.items() if k < spot and v > 0), key=lambda kv: -kv[1])[:n]
    return sorted(up), sorted(dn, reverse=True)           # resistance: low->high, support: high->low (nearest first)


def _expiry_block(recs, spot, label, exp_dt, now_dt):
    calls, puts = {}, {}
    for r in recs:
        side = calls if r["type"] == "C" else puts
        side[r["strike"]] = side.get(r["strike"], 0.0) + r["oi"]
    res, sup = _walls(calls, puts, spot)
    ivs = [r["iv"] for r in recs if r["iv"] > 0 and abs(r["strike"] - spot) <= 0.03 * spot]
    iv = sum(ivs) / len(ivs) if ivs else None
    days = max((exp_dt - now_dt).total_seconds() / 86400, 0.01)
    move = spot * iv / 100 * (days / 365) ** 0.5 if iv else None
    tc, tp = sum(calls.values()), sum(puts.values())
    return {"label": label, "calls": calls, "puts": puts, "res": res, "sup": sup, "max_pain": _max_pain(calls, puts),
            "pcr": (tp / tc if tc else None), "iv": iv, "move": move, "days": days, "call_oi": tc, "put_oi": tp}


def analyze_options(recs, spot, now_dt=None):
    now_dt = now_dt or datetime.now(timezone.utc)
    live = sorted({r["expiry"] for r in recs if _exp_dt(r["expiry"]) > now_dt + timedelta(minutes=30)})
    if not live or not spot:
        raise RuntimeError("no live expiry / spot")
    forced = os.environ.get("OPT_EXPIRY", "").strip()
    first = live[0]
    if forced:
        try:
            d = datetime.strptime(forced.upper(), "%d%b%y").date()
            if d in live:
                first = d
        except ValueError:
            pass

    def lab(d):
        return "%s (expiry %s IST)" % (d.strftime("%d %b"), _exp_dt(d).astimezone(IST).strftime("%I:%M %p").lstrip("0"))

    near = _expiry_block([r for r in recs if r["expiry"] == first], spot, lab(first), _exp_dt(first), now_dt)
    nxt = [d for d in live if d > first]
    second = _expiry_block([r for r in recs if r["expiry"] == nxt[0]], spot, lab(nxt[0]), _exp_dt(nxt[0]), now_dt) if nxt else None
    in30 = [d for d in live if (_exp_dt(d) - now_dt).days <= 30]
    comb_recs = [r for r in recs if r["expiry"] in in30]
    comb = _expiry_block(comb_recs, spot, "All expiries within 30 days", _exp_dt(in30[-1]), now_dt)
    # fresh OI (today) per strike on the combined set
    base = _oi_baseline(recs, now_dt)
    add_c, add_p = {}, {}
    for r in comb_recs:
        d = r["oi"] - base.get(r["sym"], 0.0)
        (add_c if r["type"] == "C" else add_p)[r["strike"]] = (add_c if r["type"] == "C" else add_p).get(r["strike"], 0.0) + d
    fresh_up = sorted(((k, v) for k, v in add_c.items() if k > spot and v > 0), key=lambda kv: -kv[1])[:2]
    fresh_dn = sorted(((k, v) for k, v in add_p.items() if k < spot and v > 0), key=lambda kv: -kv[1])[:2]
    ts = now_dt.timestamp()
    ref = _pick_ref(ts)
    near["flow_all"] = classify_oi([r for r in recs if r["expiry"] == first], spot, ref, now_dt)
    comb["flow_all"] = classify_oi(comb_recs, spot, ref, now_dt)
    near["flow"] = {k: v for k, v in near["flow_all"].items() if v[0] in ("BUY", "WRITE")}
    comb["flow"] = {k: v for k, v in comb["flow_all"].items() if v[0] in ("BUY", "WRITE")}
    _hist_add(recs, spot, ts)
    return {"spot": spot, "near": near, "second": second, "comb": comb, "fresh_up": fresh_up, "fresh_dn": fresh_dn,
            "ts": ts, "flow_win": int((ts - ref["ts"]) / 60) if ref else None}


def _slot(dt_, every_min):
    """Clock slot id: changes every `every_min` minutes (IST), e.g. 30 -> 10:00-10:29 / 10:30-10:59 ..."""
    return "%s-%d" % (dt_.strftime("%Y-%m-%d"), (dt_.hour * 60 + dt_.minute) // max(5, int(every_min)))


def _kfmt(k):
    return format(k, ",.0f")


def _wall_line(items):
    return " · ".join("%s (%s BTC)" % (_kfmt(k), format(v, ",.0f")) for k, v in items) or "no big wall"


def option_text(an):
    sp, n, c = an["spot"], an["near"], an["comb"]
    lines = ["🎯 <b>BTC Option Chain · Delta India</b>", "💵 Spot: <b>$%s</b>" % format(sp, ",.0f"), ""]
    for b in [n] + ([an["second"]] if an.get("second") else []):
        lines.append("━ <b>%s</b>" % b["label"])
        lines.append("🔴 Resistance (Call OI): %s" % _wall_line(b["res"][:2]))
        lines.append("🟢 Support (Put OI): %s" % _wall_line(b["sup"][:2]))
        extra = []
        if b["max_pain"]:
            extra.append("Max pain %s" % _kfmt(b["max_pain"]))
        if b["pcr"]:
            extra.append("PCR %.2f" % b["pcr"])
        if b["iv"]:
            extra.append("IV %.0f%%" % b["iv"])
        if extra:
            lines.append("📌 " + " · ".join(extra))
        if b["move"]:
            lines.append("↔️ Expected move ≈ ±$%s (±%.1f%%) → $%s – $%s"
                         % (format(b["move"], ",.0f"), b["move"] / sp * 100, format(sp - b["move"], ",.0f"), format(sp + b["move"], ",.0f")))
        lines.append("")
    lines.append("━ <b>Swing view (30 days)</b>")
    lines.append("🔴 Resistance: %s" % _wall_line(c["res"]))
    lines.append("🟢 Support: %s" % _wall_line(c["sup"]))
    if c["sup"]:
        lines.append("⬇️ Last big put wall: <b>$%s</b> (isse neeche bada support nahi)" % _kfmt(min(k for k, _ in c["sup"])))
    if c["res"]:
        lines.append("⬆️ Last big call wall: <b>$%s</b>" % _kfmt(max(k for k, _ in c["res"])))
    lines += ["", "🛒 <b>BUYING FLOW</b> " + ("(pichle ~%d min)" % an["flow_win"] if an.get("flow_win") else "")]
    if not an.get("flow_win"):
        lines.append("Pehla snapshot hai, buying/writing ka data ~30 min baad dikhega.")
    else:
        tot_c = tot_p = 0.0
        for title, flow in (("Nearest expiry", n.get("flow") or {}), ("30 din", c.get("flow") or {})):
            cs = sorted(((k, v[1]) for (t, k), v in flow.items() if t == "C" and v[0] == "BUY"), key=lambda kv: -abs(kv[1]))[:3]
            ps = sorted(((k, v[1]) for (t, k), v in flow.items() if t == "P" and v[0] == "BUY"), key=lambda kv: -abs(kv[1]))[:3]
            if title == "30 din":
                tot_c = sum(abs(v[1]) for (t, k), v in flow.items() if t == "C" and v[0] == "BUY")
                tot_p = sum(abs(v[1]) for (t, k), v in flow.items() if t == "P" and v[0] == "BUY")
            lines.append("<b>%s</b>" % title)
            lines.append("  📈 CALL buying: %s" % (", ".join("%s (OI %s)" % (_kfmt(k), format(v, "+,.0f")) for k, v in cs) or "koi saaf nahi"))
            lines.append("  📉 PUT buying: %s" % (", ".join("%s (OI %s)" % (_kfmt(k), format(v, "+,.0f")) for k, v in ps) or "koi saaf nahi"))
        if tot_c > 1.25 * tot_p and tot_c > 0:
            lines.append("➡️ <b>Call buying zyada</b> (%s vs %s BTC): buyers ka jhukaav upar" % (format(tot_c, ",.0f"), format(tot_p, ",.0f")))
        elif tot_p > 1.25 * tot_c and tot_p > 0:
            lines.append("➡️ <b>Put buying zyada</b> (%s vs %s BTC): buyers ka jhukaav neeche" % (format(tot_p, ",.0f"), format(tot_c, ",.0f")))
        else:
            lines.append("➡️ Call aur put buying lagbhag barabar (%s vs %s BTC)" % (format(tot_c, ",.0f"), format(tot_p, ",.0f")))
        lines.append("<i>Buying = option ka price badha (OI badha = long buildup, OI ghata = short covering). Andaaza hai, trade data nahi.</i>")
    fresh = []
    if an["fresh_dn"]:
        fresh.append("🟢 Puts: " + ", ".join("%s (+%s)" % (_kfmt(k), format(v, ",.0f")) for k, v in an["fresh_dn"]))
    if an["fresh_up"]:
        fresh.append("🔴 Calls: " + ", ".join("%s (+%s)" % (_kfmt(k), format(v, ",.0f")) for k, v in an["fresh_up"]))
    if fresh:
        lines += ["", "🆕 <b>Aaj naya OI (BTC)</b>"] + fresh
    lines += ["", "🕐 %s" % ist_time(),
              "<i>Levels = jahan bade positions hain (Delta India). Guarantee nahi, OI badalta rehta hai.</i>"]
    return "\n".join(lines)


REMARK = {"BUY": ("BUYING", True), "WRITE": ("WRITING", False),
          "LONG_UNWIND": ("LONG UNWIND", False), "OI_UP": ("OI UP", False), "OI_DOWN": ("OI DOWN", False)}
REMARK_COLOR = {"BUY_C": "#b00000", "BUY_P": "#00703c", "WRITE": "#c26a00", "LONG_UNWIND": "#7a3fbf",
                "OI_UP": "#666666", "OI_DOWN": "#666666", "FLAT": "#9a9a9a"}


def _remark(t, kind, d_oi):
    side = "CALL" if t == "C" else "PUT"
    if kind == "FLAT":
        return "NO CHANGE", REMARK_COLOR["FLAT"], False
    name, bold = REMARK[kind]
    col = REMARK_COLOR.get("BUY_" + t) if kind == "BUY" else REMARK_COLOR[kind]
    sign = "+" if d_oi > 0 else "-"
    return "%s %s %s%s" % (side, name, sign, format(abs(d_oi), ",.0f")), col, bold


def _total_box(b, win, show_pain=False):
    """Compact TOTAL table that sits INSIDE the plot (top-right corner)."""
    f = lambda x: format(x, ",.0f")
    lines = ["TOTAL (all strikes)", "Call OI %s | Put OI %s BTC" % (f(b["call_oi"]), f(b["put_oi"])),
             "PCR %s%s" % (("%.2f" % b["pcr"]) if b["pcr"] else "-",
                           (" | Max pain %s" % f(b["max_pain"])) if show_pain and b.get("max_pain") else "")]
    fa = b.get("flow_all") or {}
    if fa:
        def tot(t, kind):
            if kind == "BUY":                                   # OI went up or down, price up: count the size of the move
                return sum(abs(v[1]) for (tt, k), v in fa.items() if tt == t and v[0] == "BUY")
            return sum(v[1] for (tt, k), v in fa.items() if tt == t and v[0] == kind)
        sg = lambda sign, x: (sign + f(abs(x))) if abs(x) >= 0.5 else "0"
        cb, pb = tot("C", "BUY"), tot("P", "BUY")
        lines.append("%-14s%6s %6s" % ("Last ~%d min" % win, "CALL", "PUT"))
        lines.append("%-14s%6s %6s" % ("BUYING", sg("", cb), sg("", pb)))
        lines.append("%-14s%6s %6s" % ("WRITING", sg("+", tot("C", "WRITE")), sg("+", tot("P", "WRITE"))))
        lines.append("%-14s%6s %6s" % ("LONG UNWIND", sg("-", tot("C", "LONG_UNWIND")), sg("-", tot("P", "LONG_UNWIND"))))
        if cb > 1.25 * pb and cb > 0:
            lines.append("Buyers lean: CALL (up)")
        elif pb > 1.25 * cb and pb > 0:
            lines.append("Buyers lean: PUT (down)")
        else:
            lines.append("Buyers lean: balanced")
    else:
        lines.append("Remarks: ~30 min baad (pehla snapshot)")
    return "\n".join(lines)


def _pick_strikes(b, sp, max_n=36):
    """Strikes within +-12% of spot that carry real OI (+ walls and BUYING strikes), at most max_n."""
    cand = [k for k in set(b["calls"]) | set(b["puts"]) if 0.88 * sp <= k <= 1.12 * sp]
    tot = {k: b["calls"].get(k, 0) + b["puts"].get(k, 0) for k in cand}
    mx = max(tot.values(), default=0)
    forced = {k for k, _ in b["res"]} | {k for k, _ in b["sup"]} | \
             {k for (t, k), v in (b.get("flow_all") or {}).items() if v[0] == "BUY" and k in tot}
    keep = {k for k in cand if tot[k] >= 0.05 * mx} | (forced & set(cand))
    if len(keep) > max_n:
        rest = sorted((k for k in keep if k not in forced), key=lambda k: -tot[k])
        keep = (forced & keep) | set(rest[:max(0, max_n - len(forced & keep))])
    return sorted(keep)


def _idx(ks, v):
    if v <= ks[0]:
        return 0.0
    if v >= ks[-1]:
        return float(len(ks) - 1)
    j = max(i for i in range(len(ks)) if ks[i] <= v)
    return j + (v - ks[j]) / (ks[j + 1] - ks[j])


def render_chart(an):
    """PNG bytes: remark above each column that has a real signal + TOTAL box inside the plot. None if matplotlib is missing."""
    try:
        import io
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:
        return None
    sp = an["spot"]
    win = an.get("flow_win") or 0
    mode = os.environ.get("OPT_PREMIUM_MODE", "raw").strip().lower()
    fig, axes = plt.subplots(2, 1, figsize=(14, 12), dpi=100)
    for ax, b in zip(axes, [an["near"], an["comb"]]):
        ks = _pick_strikes(b, sp)
        if not ks:
            ax.set_title(b["label"] + " (no data)")
            continue
        w = 0.38
        res_k, sup_k = {k for k, _ in b["res"]}, {k for k, _ in b["sup"]}
        xs = list(range(len(ks)))
        cvals = [b["calls"].get(k, 0) for k in ks]
        pvals = [b["puts"].get(k, 0) for k in ks]
        ax.bar([x - w / 2 for x in xs], cvals, width=w, color="#e05555", label="Call OI",
               edgecolor=["black" if k in res_k else "none" for k in ks], linewidth=[1.6 if k in res_k else 0 for k in ks])
        ax.bar([x + w / 2 for x in xs], pvals, width=w, color="#2fa36b", label="Put OI",
               edgecolor=["black" if k in sup_k else "none" for k in ks], linewidth=[1.6 if k in sup_k else 0 for k in ks])
        top = max(cvals + pvals + [1])
        fa = b.get("flow_all") or {}
        n_rem = 0
        for x, k in zip(xs, ks):                               # remark only where something real happened
            for t, xx, h in (("C", x - w / 2, b["calls"].get(k, 0)), ("P", x + w / 2, b["puts"].get(k, 0))):
                kind, d_oi, _ = fa.get((t, k), ("FLAT", 0.0, 0.0))
                if kind in ("FLAT", "OI_UP", "OI_DOWN"):         # calculated, but not drawn (keeps the image clean)
                    continue
                txt, col, bold = _remark(t, kind, d_oi)
                ax.text(xx, h + top * 0.012, txt, rotation=90, ha="center", va="bottom", fontsize=7,
                        fontweight="bold" if bold else "normal", color=col)
                n_rem += 1
        ax.set_ylim(0, top * (2.1 if n_rem else 1.35))
        spx = _idx(ks, sp)
        ax.axvline(spx, color="black", ls="--", lw=1.3)
        ax.annotate("Spot %s" % _kfmt(sp), xy=(spx, 1.0), xycoords=("data", "axes fraction"), xytext=(0, 3),
                    textcoords="offset points", ha="center", va="bottom", fontsize=9, fontweight="bold")
        if b["max_pain"] and b is an["near"] and ks[0] <= b["max_pain"] <= ks[-1]:
            ax.axvline(_idx(ks, b["max_pain"]), color="#7a5cff", ls=":", lw=1.5)
        ax.set_xlim(-0.8, len(ks) - 0.2)
        ax.set_title(b["label"], fontsize=11, fontweight="bold", loc="left")
        ax.set_ylabel("Open interest (BTC)")
        ax.set_xticks(xs)
        ax.set_xticklabels([_kfmt(k) for k in ks], rotation=60, fontsize=8)
        ax.legend(loc="upper left", fontsize=8)
        ax.grid(axis="y", alpha=0.25)
        ax.text(0.995, 0.985, _total_box(b, win, b is an["near"]), transform=ax.transAxes, va="top", ha="right", fontsize=8,
                family="monospace", zorder=10, multialignment="left",
                bbox=dict(boxstyle="round,pad=0.45", facecolor="white", edgecolor="#777777", alpha=0.96))
    fig.suptitle("BTC Options · Delta India · %s" % ist_time(), fontsize=13, fontweight="bold")
    note = " (spot + time effect removed)" if mode == "adjusted" else ""
    fig.text(0.01, 0.005, "BUYING = option price up (OI up = long buildup, OI down = short covering)%s  |  WRITING = OI up + price down  |  "
             "LONG UNWIND = OI down + premium down  |  black outline = biggest walls  |  strikes with tiny OI are hidden" % note,
             fontsize=8, color="#444444")
    fig.subplots_adjust(left=0.06, right=0.985, top=0.94, bottom=0.08, hspace=0.3)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight")
    plt.close(fig)
    return buf.getvalue()


def tg_photo(token, chat, png, caption=""):
    try:
        r = requests.post("https://api.telegram.org/bot%s/sendPhoto" % token,
                          data={"chat_id": chat, "caption": caption[:1000], "parse_mode": "HTML"},
                          files={"photo": ("btc_options.png", png, "image/png")}, timeout=40)
        if r.ok:
            return True, ""
        try:
            return False, r.json().get("description", "HTTP %s" % r.status_code)
        except Exception:
            return False, "HTTP %s" % r.status_code
    except Exception as e:
        return False, str(e)


# ───────────────────────── MONITORS: price-speed alarm, news, liquidations, Fear & Greed ─────────────────────────
MON_FILE = STATE_DIR / "monitors.json"
RULES = [("10 min", 600, 2.0, 1.0), ("1 hour", 3600, 4.0, 2.0), ("24 hours", 86400, 7.0, 3.0)]  # label, secs, alert %, re-alert step %
NEWS_FEEDS = [
    ("Google News", "https://news.google.com/rss/search?q=bitcoin+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("Google News", "https://news.google.com/rss/search?q=crypto+(NSA+OR+SEC+OR+hack+OR+ban+OR+quantum+OR+liquidations+OR+ETF)+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("The Block", "https://www.theblock.co/rss.xml"),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
]
TOPIC_RE = re.compile(r"bitcoin|\bbtc\b|crypto|ethereum|stablecoin|\betfs?\b|microstrategy|binance|coinbase|tether|blockchain", re.I)
STRONG_RE = re.compile(r"\bbreaking\b|just in|\bnsa\b|\bcisa\b|quantum|cryptograph|encryption|\bhack|exploit|stolen|breach"
                       r"|\bban(s|ned)?\b|crackdown|lawsuit|\bsues?\b|bankrupt|insolven|\bhalt|emergency|sanction|seiz|collapse|depeg", re.I)
WEAK_RE = re.compile(r"\bsec\b|cftc|\bfed\b|fomc|\bcpi\b|rate (hike|cut)|tariff|etf (approv|outflow|inflow|filing)|record|surge|soar"
                     r"|rally|slump|tumble|sell-?off|treasury|\bfbi\b|\bdoj\b", re.I)


def _load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def kraken_ohlc(interval):
    """[(ts_close, close)] from Kraken OHLC (interval minutes)."""
    r = requests.get("https://api.kraken.com/0/public/OHLC", params={"pair": "XBTUSD", "interval": interval},
                     headers=UA, timeout=20)
    r.raise_for_status()
    j = r.json()
    if j.get("error"):
        raise RuntimeError(str(j["error"])[:80])
    res = j["result"]
    key = [k for k in res if k != "last"][0]
    return [(float(x[0]) + interval * 60, float(x[4])) for x in res[key]]


def live_price():
    try:
        r = requests.get("https://api.exchange.coinbase.com/products/BTC-USD/ticker", headers=UA, timeout=12)
        r.raise_for_status()
        return float(r.json()["price"])
    except Exception:
        r = requests.get("https://api.kraken.com/0/public/Ticker", params={"pair": "XBTUSD"}, headers=UA, timeout=12)
        r.raise_for_status()
        return float(list(r.json()["result"].values())[0]["c"][0])


def fetch_fng():
    r = requests.get("https://api.alternative.me/fng/", params={"limit": 2}, headers=UA, timeout=15)
    r.raise_for_status()
    d = r.json()["data"]
    return int(d[0]["value"]), str(d[0]["value_classification"])


def _news_score(title):
    """Higher = more important: 'breaking' counts most, then number of distinct serious keywords."""
    hits = {m.group(0).lower() for m in STRONG_RE.finditer(title)}
    return len(hits) + (3 if re.search(r"\bbreaking\b|just in", title, re.I) else 0)


def fetch_feed(url):
    r = requests.get(url, headers=UA, timeout=15)
    r.raise_for_status()
    out = []
    for it in ET.fromstring(r.content).iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        try:
            ts = parsedate_to_datetime(it.findtext("pubDate")).timestamp()
        except Exception:
            ts = None
        if title and link:
            out.append((title, link, ts, (it.findtext("source") or "").strip()))
    return out


def okx_liquidations(now, window=900):
    """BTC-USDT swap liquidations on OKX in the last `window` s (lower bound: API returns only the newest ones)."""
    r = requests.get("https://www.okx.com/api/v5/public/liquidation-orders",
                     params={"instType": "SWAP", "uly": "BTC-USDT", "state": "filled"}, headers=UA, timeout=15)
    r.raise_for_status()
    j = r.json()
    if str(j.get("code")) != "0":
        raise RuntimeError("okx code %s" % j.get("code"))
    longs = shorts = 0.0
    n = 0
    for grp in j.get("data", []):
        for d in grp.get("details", []):
            if now - int(d["ts"]) / 1000 > window:
                continue
            usd = float(d["sz"]) * 0.01 * float(d["bkPx"])      # BTC-USDT-SWAP: 1 contract = 0.01 BTC
            is_long = d.get("posSide") == "long" or (d.get("posSide") in ("net", "", None) and d.get("side") == "sell")
            if is_long:
                longs += usd
            else:
                shorts += usd
            n += 1
    return longs, shorts, n


class Monitor:
    """Runs in a background thread so block scanning (slow) never delays these alerts."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.st = _load_json(MON_FILE, {"news_seen": [], "lvl": {}, "t": {}})
        self.hist = []                 # [(ts, price)] sorted
        self.due = {"px": 0, "news": 0, "fg": 0, "liq": 0, "opt": 0}
        self.opt = None                # cached option levels {"ts","spot","sup","res"}
        self.now = 0.0
        self.fg = None                 # (value, class)
        self.liq_t, self.liq_fail = 0.0, 0

    def send(self, text):
        if self.cfg["token"] and self.cfg["chat"]:
            ok, err = tg_send(self.cfg["token"], self.cfg["chat"], text)
            if not ok:
                log("ERROR telegram monitor: %s" % err)
        else:
            print(text, "\n")

    def save(self):
        try:
            self.st["news_seen"] = self.st["news_seen"][-600:]
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            MON_FILE.write_text(json.dumps(self.st), encoding="utf-8")
        except Exception:
            pass

    # ---- price-speed alarm ----
    def prefill(self):
        pts = {}
        for interval in (15, 1):
            try:
                for ts, px in kraken_ohlc(interval):
                    pts[ts] = px
            except Exception as e:
                log("WARN price history prefill (%dm) failed: %s" % (interval, str(e)[:70]))
        self.hist = sorted(pts.items())
        log("price history: %d points" % len(self.hist))

    def ref(self, now, secs):
        target = now - secs
        older = [p for p in self.hist if p[0] <= target]
        if not older or target - older[-1][0] > max(1800, secs * 0.15):
            return None
        return older[-1][1]

    def moves(self, now, px):
        out = {}
        for label, secs, th, step in RULES:
            r = self.ref(now, secs)
            if r:
                out[label] = ((px - r) / r * 100, r)
        return out

    def tick_price(self, now):
        px = live_price()
        self.hist.append((now, px))
        self.hist = [p for p in self.hist if p[0] > now - 26 * 3600]
        mv = self.moves(now, px)
        fired = []
        for label, secs, th, step in (RULES if ALERT_PRICE_SPEED else []):
            if label not in mv:
                continue
            move = mv[label][0]
            for direction, m in (("down", -move), ("up", move)):
                key = label + direction
                last = self.st["lvl"].get(key, 0)
                if m >= th and m >= max(th, last + step) and now - self.st["t"].get(key, 0) >= 120:
                    fired.append((label, direction, move, mv[label][1]))
                    self.st["lvl"][key] = m
                    self.st["t"][key] = now
                elif m < th / 2:
                    self.st["lvl"][key] = 0
        if fired:
            self.send(self.price_message(px, mv, fired))
            self.save()
        if ALERT_OPTION_BREACH:
            self.check_breach(px, now)

    def check_breach(self, px, now):
        """Spot crossed the nearest big put wall (support) or call wall (resistance) from the option chain."""
        o = self.opt
        if not o or now - o["ts"] > 3 * 3600:
            return
        events = []
        if o["sup"] and px < max(o["sup"]) * 0.998:
            s1 = max(o["sup"])
            lower = sorted((k for k in o["sup"] if k < px), reverse=True)
            events.append(("support", s1, "⚠️ <b>Options SUPPORT toot gaya</b>",
                           "Agla put wall: %s" % (" · ".join("$" + _kfmt(k) for k in lower) if lower
                                                   else "neeche koi bada put wall nahi")))
        if o["res"] and px > min(o["res"]) * 1.002:
            r1 = min(o["res"])
            higher = sorted(k for k in o["res"] if k > px)
            events.append(("resistance", r1, "🚀 <b>Options RESISTANCE paar</b>",
                           "Agla call wall: %s" % (" · ".join("$" + _kfmt(k) for k in higher) if higher
                                                    else "upar koi bada call wall nahi")))
        for kind, level, head, tail in events:
            key = "breach-%s-%d" % (kind, level)
            if now - self.st["t"].get(key, 0) < 7200:
                continue
            self.st["t"][key] = now
            self.send("%s\n💵 Spot $%s vs level $%s (Delta India OI)\n%s\n🕐 %s"
                      % (head, format(px, ",.0f"), _kfmt(level), tail, ist_time()))
            self.save()

    def price_message(self, px, mv, fired):
        down = sum(1 for f in fired if f[1] == "down") >= sum(1 for f in fired if f[1] == "up")
        inr = btc_inr(px)
        lines = ["🔻🚨 <b>BTC CRASH ALERT</b>" if down else "🚀 <b>BTC PUMP ALERT</b>", "",
                 "💵 <b>$%s</b>%s" % (format(px, ",.0f"), " · %s" % fmt_inr(inr) if inr else "")]
        for label, direction, move, ref in fired:
            lines.append("%s <b>%s in %s</b> (from $%s)" % ("📉" if move < 0 else "📈", format(move, "+.1f") + "%",
                                                              label, format(ref, ",.0f")))
        rest = ["%s: %s" % (l, format(v[0], "+.1f") + "%") for l, v in mv.items() if l not in [f[0] for f in fired]]
        if rest:
            lines.append("   " + " · ".join(rest))
        if self.fg:
            lines.append("😨 Fear & Greed: %d (%s)" % self.fg)
        if self.opt and self.now - self.opt["ts"] < 3 * 3600:
            lines.append("🎯 Options: support %s | resistance %s" % (
                " · ".join(_kfmt(k) for k in sorted(self.opt["sup"], reverse=True)) or "-",
                " · ".join(_kfmt(k) for k in sorted(self.opt["res"])) or "-"))
        lines += ["🕐 %s" % ist_time(), "<i>Price-speed alarm: check the news before acting.</i>"]
        return "\n".join(lines)

    # ---- news ----
    def tick_news(self, now):
        fresh_start = not self.st["news_seen"]
        seen = set(self.st["news_seen"])
        cand = []
        for src, url in NEWS_FEEDS:
            try:
                for title, link, ts, source in fetch_feed(url):
                    key = re.sub(r"[^a-z0-9]", "", title.rsplit(" - ", 1)[0].lower())[:70]
                    if key in seen:
                        continue
                    seen.add(key)
                    self.st["news_seen"].append(key)
                    if fresh_start:
                        continue                       # first run: remember, don't alert
                    max_age = env_float("NEWS_MAX_AGE_MIN", 20) * 60
                    if not ts or now - ts > max_age or ts - now > 600:
                        continue                       # no timestamp / older than max age / future-dated: not fresh
                    if not TOPIC_RE.search(title):
                        continue
                    strong = bool(STRONG_RE.search(title))
                    weak_ok = os.environ.get("NEWS_INCLUDE_WEAK", "false").lower() == "true"
                    if strong or (weak_ok and WEAK_RE.search(title) and re.search(r"bitcoin|\bbtc\b", title, re.I)):
                        cand.append((strong, title, link, source or src, ts))
            except Exception as e:
                log("WARN news feed failed (%s): %s" % (src, str(e)[:60]))
        if now - self.st.get("news_last", 0) < NEWS_EVERY_MIN * 60:
            cand = []                                  # cooling down: only one headline per NEWS_EVERY_MIN minutes
        else:
            cand.sort(key=lambda c: (-_news_score(c[1]), -c[4]))       # most important first, then newest
            cand = cand[:1]
        if cand:
            strong, title, link, source, ts = cand[0]
            self.send("🚨 <b>CRYPTO BREAKING NEWS</b>\n\n%s\n<i>%s · %d min pehle</i>\n<a href=\"%s\">open</a>\n\n🕐 %s" % (
                html.escape(title), html.escape(source), max(0, int((now - ts) / 60)), html.escape(link, quote=True), ist_time()))
            self.st["news_last"] = now
        self.save()

    # ---- Fear & Greed ----
    def tick_fg(self, now):
        val, cls = fetch_fng()
        old = self.fg
        self.fg = (val, cls)
        if ALERT_FEAR_GREED and old and ((cls != old[1] and cls in ("Extreme Fear", "Extreme Greed")) or abs(val - old[0]) >= 15):
            self.send("😨 <b>Fear &amp; Greed: %d (%s)</b>\nwas %d (%s)\n🕐 %s" % (val, cls, old[0], old[1], ist_time()))

    # ---- liquidations ----
    def tick_liq(self, now):
        if self.liq_fail >= 5:
            return
        try:
            longs, shorts, n = okx_liquidations(now)
            self.liq_fail = 0
        except Exception as e:
            self.liq_fail += 1
            log("WARN liquidations (OKX) failed %d/5: %s" % (self.liq_fail, str(e)[:60]))
            return
        total = longs + shorts
        if total >= env_float("LIQ_ALERT_USD", 20e6) and now - self.liq_t >= 900:
            self.liq_t = now
            side = "LONGS wiped out (price falling)" if longs >= shorts else "SHORTS wiped out (price rising)"
            self.send("⚡ <b>Liquidation wave · OKX BTC</b>\n💥 Last 15 min: <b>%s</b> (%d orders)\n"
                      "🔴 Longs: %s · 🟢 Shorts: %s\n%s\n🕐 %s\n<i>OKX only, so the real market total is higher.</i>"
                      % (usd_short(total, sign=False), n, usd_short(longs, sign=False), usd_short(shorts, sign=False),
                         side, ist_time()))

    # ---- option chain (Delta India) ----
    def send_options(self, an):
        png = render_chart(an)
        if png and self.cfg["token"] and self.cfg["chat"]:
            ok, err = tg_photo(self.cfg["token"], self.cfg["chat"], png, "🎯 <b>BTC option chain · support / resistance</b>")
            if not ok:
                log("WARN option chart not sent: %s" % err)
        elif not png:
            log("WARN matplotlib missing - option chart skipped (text only)")
        self.send(option_text(an))

    def tick_opt(self, now, force=False):
        recs, spot = fetch_delta_options()
        an = analyze_options(recs, spot)
        c = an["comb"]
        self.opt = {"ts": now, "spot": spot, "sup": [k for k, _ in c["sup"]], "res": [k for k, _ in c["res"]]}
        dt_ = datetime.now(IST)
        slot = _slot(dt_, OPTION_CHART_EVERY_MIN)                                 # one chart per slot (IST clock)
        if ALERT_OPTION_CHAIN and (force or slot != self.st.get("opt_slot")):
            self.send_options(an)
            self.st["opt_slot"] = slot
            self.save()
            log("option chain report sent (slot %s)" % slot)

    def step(self, now):
        self.now = now
        on = {"px": ALERT_PRICE_SPEED or ALERT_OPTION_BREACH, "news": ALERT_NEWS, "fg": ALERT_FEAR_GREED or ALERT_PRICE_SPEED,
              "liq": ALERT_LIQUIDATION, "opt": ALERT_OPTION_CHAIN or ALERT_OPTION_BREACH}
        for name, every, fn in (("px", 30, self.tick_price), ("news", 180, self.tick_news),
                                ("fg", 1800, self.tick_fg), ("liq", 120, self.tick_liq), ("opt", 300, self.tick_opt)):
            if on[name] and now >= self.due[name]:
                self.due[name] = now + every
                try:
                    fn(now)
                except Exception as e:
                    log("WARN monitor %s failed: %s" % (name, str(e)[:80]))

    def snapshot(self, now):
        """One-off status text (used by --reports to prove every data source works)."""
        lines = ["🩺 <b>Monitor snapshot</b>"]
        try:
            px = live_price()
            self.hist.append((now, px))
            mv = self.moves(now, px)
            lines.append("💵 BTC $%s" % format(px, ",.0f"))
            lines.append("   " + (" · ".join("%s: %s" % (l, format(v[0], "+.1f") + "%") for l, v in mv.items()) or "history n/a"))
        except Exception as e:
            lines.append("💵 price: unavailable (%s)" % str(e)[:50])
        try:
            self.fg = fetch_fng()
            lines.append("😨 Fear & Greed: %d (%s)" % self.fg)
        except Exception as e:
            lines.append("😨 Fear & Greed: unavailable (%s)" % str(e)[:50])
        try:
            longs, shorts, n = okx_liquidations(now)
            lines.append("⚡ OKX liquidations (15 min): %s (%d orders)" % (usd_short(longs + shorts, sign=False), n))
        except Exception as e:
            lines.append("⚡ OKX liquidations: unavailable (%s)" % str(e)[:50])
        try:
            recs, spot = fetch_delta_options()
            an = analyze_options(recs, spot)
            self.opt = {"ts": now, "spot": spot, "sup": [k for k, _ in an["comb"]["sup"]], "res": [k for k, _ in an["comb"]["res"]]}
            lines.append("🎯 Option chain (Delta India): %d contracts OK" % len(recs))
        except Exception as e:
            lines.append("🎯 Option chain: unavailable (%s)" % str(e)[:50])
        ok = 0
        for src, url in NEWS_FEEDS:
            try:
                fetch_feed(url)
                ok += 1
            except Exception:
                pass
        lines.append("📰 News feeds working: %d/%d" % (ok, len(NEWS_FEEDS)))
        lines.append("🕐 %s" % ist_time())
        return "\n".join(lines)


def monitor_thread(cfg, end_ts, stop):
    try:
        m = Monitor(cfg)
        m.prefill()
        log("monitors started (price-speed, news, Fear&Greed, liquidations)")
        while not stop.is_set() and time.time() < end_ts:
            m.step(time.time())
            stop.wait(10)
        m.save()
    except Exception as e:
        log("ERROR monitor thread: %s" % str(e)[:100])


# ───────────────────────── main ─────────────────────────
def cycle(cfg, labels, seen, lookback, allow_silent):
    """One scan. Returns True if data could be fetched."""
    token, chat = cfg["token"], cfg["chat"]
    if not ALERT_WHALE_TRANSFERS:
        return True
    try:
        whales = fetch_whales(int(cfg["min_btc"] * 1e8), lookback)
    except Exception as e:
        log("ERROR: could not fetch any data: %s" % e)
        return False
    new = [w for w in whales if w["txid"] not in seen]
    if new or cfg.get("verbose"):
        log("candidates: %d, new: %d" % (len(whales), len(new)))
    if not new:
        return True
    price = btc_price(whales)
    alerts, now, skipped = [], time.time(), 0
    for w in new:
        info = analyze(w, labels)
        if (info["same_entity"] or (info["internal"] and not info["labeled"])) and not cfg["include_internal"]:
            seen[w["txid"]] = now        # unknown wallet re-sending coins to itself: not a real transfer
            skipped += 1
            continue
        if info["net_sats"] / 1e8 >= cfg["min_btc"]:
            alerts.append(dict(w, price=price, **info))
        else:
            seen[w["txid"]] = now        # mostly change - ignore
    if skipped:
        log("ignored %d internal move(s) (same wallet/exchange moving its own coins)" % skipped)
    alerts.sort(key=lambda a: -a["net_sats"])
    if alerts:
        inr = btc_inr(price)
        for a in alerts:
            a["price_inr"] = inr
    if alerts and allow_silent:
        log("first run: %d whales recorded silently (no alerts)" % len(alerts))
        for a in alerts:
            seen[a["txid"]] = now
    elif alerts and token and chat:
        for t in send_batches(token, chat, alerts, cfg["mega_btc"]):
            seen[t] = now
        log("alerts sent: %d of %d" % (sum(1 for a in alerts if a["txid"] in seen), len(alerts)))
    elif alerts:
        log("Telegram secrets missing - printing alerts only")
        for a in alerts:
            print(fmt_alert(a, cfg["mega_btc"]), "\n")
            seen[a["txid"]] = now
    save_seen(seen)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true", help="send a Telegram test message and exit")
    ap.add_argument("--reports", action="store_true", help="send the ETF + order-flow reports now and exit")
    args = ap.parse_args()
    STATE_DIR.mkdir(parents=True, exist_ok=True)

    cfg = {"token": os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
           "chat": os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
           "min_btc": env_float("MIN_BTC", 1500), "mega_btc": env_float("MEGA_BTC", 2000),
           "include_internal": os.environ.get("INCLUDE_INTERNAL", "false").lower() == "true"}
    lookback = int(env_float("LOOKBACK_MIN", 45))
    loop_min = env_float("LOOP_MINUTES", 0)
    poll = max(10, int(env_float("POLL_SEC", 60)))
    silent_first = os.environ.get("FIRST_RUN_SILENT", "true").lower() != "false"

    if args.test:
        if not (cfg["token"] and cfg["chat"]):
            log("ERROR: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID secrets missing")
            return 1
        ok, err = tg_send(cfg["token"], cfg["chat"],
                          "✅ <b>BTC whale bot</b>: test message OK\nThreshold: %s BTC\n🕐 %s"
                          % (format(cfg["min_btc"], ",.0f"), ist_time()))
        log("test message sent" if ok else "ERROR telegram: %s" % err)
        return 0 if ok else 1

    if args.reports:
        rs = load_rs()
        maybe_reports(cfg, rs, force=True)
        m = Monitor(cfg)
        m.prefill()
        m.send(m.snapshot(time.time()))
        try:
            m.tick_opt(time.time(), force=True)
        except Exception as e:
            log("WARN option report failed: %s" % str(e)[:100])
        return 0

    seen, had_state = load_seen()
    rs = load_rs()
    labels = load_labels()
    sw = [(n[6:], v) for n, v in globals().items() if n.startswith("ALERT_")]
    log("alerts ON: %s | OFF: %s" % (", ".join(n for n, v in sw if v) or "-", ", ".join(n for n, v in sw if not v) or "-"))
    end = time.time() + loop_min * 60
    stop_evt = threading.Event()
    if loop_min > 0 and os.environ.get("MONITORS", "true").lower() != "false" and (
            ALERT_PRICE_SPEED or ALERT_NEWS or ALERT_LIQUIDATION or ALERT_FEAR_GREED or ALERT_OPTION_CHAIN or ALERT_OPTION_BREACH):
        threading.Thread(target=monitor_thread, args=(cfg, end, stop_evt), daemon=True).start()
    log("start: min %s BTC, mode %s" % (format(cfg["min_btc"], ",.0f"),
        "loop %.0f min / poll %ss" % (loop_min, poll) if loop_min > 0 else "one-shot"))
    first, ok_cycles, n = True, 0, 0
    while True:
        n += 1
        cfg["verbose"] = (n % 30 == 1)         # heartbeat line every ~30 polls
        try:
            ok = cycle(cfg, labels, seen, lookback if first else min(lookback, 15), first and silent_first and not had_state)
        except Exception as e:                   # never let one bad poll kill a 6h session
            log("ERROR in cycle: %s" % str(e)[:120])
            ok = False
        ok_cycles += 1 if ok else 0
        first = False
        try:
            maybe_reports(cfg, rs)
        except Exception as e:
            log("WARN reports error: %s" % str(e)[:100])
        if loop_min <= 0 or time.time() + poll >= end:
            break
        time.sleep(poll)
    stop_evt.set()
    save_seen(seen)
    log("done (%d polls, %d ok)" % (n, ok_cycles))
    return 0 if ok_cycles else 1


if __name__ == "__main__":
    sys.exit(main())
