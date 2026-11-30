#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Teach the tracker who owns which address, from transactions you already know.

learn_list.txt  (one per line):   txid, Entity name, to|from
    to   = the entity RECEIVED the coins in this tx   (alert said "Unknown -> Coinbase")
    from = the entity SENT the coins in this tx       (alert said "Coinbase -> Unknown")

Run on your PC (needs internet):   python learn_labels.py
It adds the addresses to labels_custom.json. Then upload that file to your GitHub repo.
Use --dry-run to only print what it would add.
"""
import json
import sys
import time
from pathlib import Path

import requests

BASE = Path(__file__).parent
LIST_FILE = BASE / "learn_list.txt"
OUT_FILE = BASE / "labels_custom.json"
HOSTS = ["https://mempool.space/api", "https://blockstream.info/api"]
UA = {"User-Agent": "btc-whale-label-learner/1.0"}


def get_tx(txid):
    last = None
    for base in HOSTS * 2:
        try:
            r = requests.get("%s/tx/%s" % (base, txid), headers=UA, timeout=25)
            if r.status_code == 200:
                return r.json()
            last = "HTTP %d" % r.status_code
        except requests.RequestException as e:
            last = str(e)
        time.sleep(1)
    raise RuntimeError(last or "failed")


def pick(tx, side):
    """Return [(address, btc)] that belong to the entity."""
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
    if side == "to":
        cand = {a: v for a, v in outs.items() if a not in ins} or outs     # skip change
        top = sorted(cand.items(), key=lambda kv: -kv[1])
        res = top[:1]
        if len(top) > 1 and top[1][1] > 0.5 * top[0][1]:
            print("    NOTE: another big output exists (%.2f BTC to %s...) - check manually"
                  % (top[1][1] / 1e8, top[1][0][:12]))
        return [(a, v / 1e8) for a, v in res]
    total = sum(ins.values()) or 1
    top = sorted(ins.items(), key=lambda kv: -kv[1])
    return [(a, v / 1e8) for a, v in top[:10] if v >= 0.05 * total]


def main():
    dry = "--dry-run" in sys.argv
    if not LIST_FILE.exists():
        print("learn_list.txt not found next to this script.")
        return 1
    data = json.loads(OUT_FILE.read_text(encoding="utf-8")) if OUT_FILE.exists() else {"entities": []}
    data.setdefault("entities", [])
    owner = {a: e["name"] for e in data["entities"] for a in e.get("addresses", [])}
    added = 0
    for ln in LIST_FILE.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        parts = [p.strip() for p in ln.split(",")]
        if len(parts) < 3 or parts[2].lower() not in ("to", "from"):
            print("SKIP (format: txid, Entity, to|from): %s" % ln[:80])
            continue
        txid, name, side = parts[0], parts[1], parts[2].lower()
        print("%s... -> %s (%s)" % (txid[:10], name, side))
        try:
            found = pick(get_tx(txid), side)
        except Exception as e:
            print("    FAILED: %s" % e)
            continue
        ent = next((e for e in data["entities"] if e["name"].lower() == name.lower()), None)
        if ent is None:
            ent = {"name": name, "category": parts[3] if len(parts) > 3 else "exchange", "addresses": []}
            data["entities"].append(ent)
        for a, btc in found:
            if owner.get(a) and owner[a].lower() != name.lower():
                print("    CONFLICT: %s... already belongs to %s - not changed" % (a[:14], owner[a]))
            elif a in ent["addresses"]:
                print("    already known: %s... (%.2f BTC)" % (a[:14], btc))
            else:
                ent["addresses"].append(a)
                owner[a] = ent["name"]
                added += 1
                print("    + %s  (%.2f BTC)" % (a, btc))
        time.sleep(1)
    if dry:
        print("\n--dry-run: nothing written (%d would be added)" % added)
        return 0
    OUT_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("\nDone: %d new address(es) saved to labels_custom.json - now upload it to GitHub." % added)
    return 0


if __name__ == "__main__":
    sys.exit(main())
