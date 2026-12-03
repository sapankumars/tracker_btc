#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BTC whale alerts -> Telegram. One-shot script for GitHub Actions.

Each run: finds big BTC transactions (confirmed in the lookback window + mempool),
labels who is behind them (free open datasets + labels_custom.json), and sends
a Telegram alert. Seen txids are kept in state/seen.json (restored via Actions cache).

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
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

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

    if force or now - rs.get("etf_checked", 0) >= 1200:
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
    if force or (slot != rs.get("flow_slot") and now - rs.get("flow_try", 0) >= 900):
        rs["flow_try"] = now
        try:
            msg = flow_message(6, env_float("FLOW_BIG_BTC", 10))
            if msg and deliver(msg):
                rs["flow_slot"] = slot
                log("order-flow report sent (slot %s)" % slot)
        except Exception as e:
            log("WARN order-flow report failed: %s" % str(e)[:100])
        save_rs(rs)


# ───────────────────────── main ─────────────────────────
def cycle(cfg, labels, seen, lookback, allow_silent):
    """One scan. Returns True if data could be fetched."""
    token, chat = cfg["token"], cfg["chat"]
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
        return 0

    seen, had_state = load_seen()
    rs = load_rs()
    labels = load_labels()
    end = time.time() + loop_min * 60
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
    save_seen(seen)
    log("done (%d polls, %d ok)" % (n, ok_cycles))
    return 0 if ok_cycles else 1


if __name__ == "__main__":
    sys.exit(main())
