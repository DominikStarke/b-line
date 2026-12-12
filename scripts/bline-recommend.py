#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
"""Which model fits this machine, and how fast it is expected to run (scripts/install.sh step 1).

Standard library only; reads scripts/data/expected-speed.json and scripts/data/models-catalog.json, writes nothing.

    scripts/bline-recommend.py --cards b70,b70 --ram-gib 120 [--low-ram 0|1] [--current qwen4:4:2] [--rules ...]

--cards       one key per selected card, in order: b70 | b65 | b60 | small12 | small16 (what install.sh detected)
--ram-gib     host RAM available now, GiB
--low-ram     1 = the installer's low-RAM settings apply (the 21 GB table is not held in RAM)
--current     the choice the installer would make with no answer: KIND:BITS:CARDS_PER_COPY
--rules       the installer's RAM rules per copy, so they cannot drift: q4=29,q4low=3,q4w8one=59,q38t4=32,q38t2=48,q38t1=64

Prints the table for people, then machine lines for the installer (they start with '#'):
    #row N KIND BITS CARDS_PER_COPY FITS     one per choice the installer can make
    #recommended N                           the fastest measured choice that fits (the default; Enter accepts it)
    #current N                               the row matching --current (0 = none)

The rules it lives by: a speed is shown only when scripts/data/expected-speed.json has a measured row for that model,
card count and card type (tests/install/test-recommend.py re-finds every number in the document it cites); anything else
reads "not measured". Mixed card types read "not measured (mixed cards)". The recommendation is the fitting choice with
the highest measured one-user speed (the lower end of a range); with none measured, the first fitting choice.
"""
import argparse, json, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
SPEED = os.path.join(HERE, "data", "expected-speed.json")
CATALOG = os.path.join(HERE, "data", "models-catalog.json")
CARD_NAMES = {"b70": "Arc Pro B70", "b65": "Arc Pro B65", "b60": "Arc Pro B60", "small12": "12 GB Arc", "small16": "16 GB Arc"}
BIG = {"b70", "b65", "b60"}
FULL32 = {"b70", "b65"}

# what install.sh itself can install: (catalog id, label, kind, bits, cards per copy)
CHOICES = [
    ("qwen4-35b-a3b-int4", "Qwen4-35B-A3B 4-bit", "qwen4", 4, 2),
    ("qwen4-35b-a3b-int4", "Qwen4-35B-A3B 4-bit", "qwen4", 4, 1),
    ("qwen4-35b-a3b-int8", "Qwen4-35B-A3B 8-bit", "qwen4", 8, 2),
    ("qwen4-35b-a3b-int8", "Qwen4-35B-A3B 8-bit", "qwen4", 8, 1),
    ("qwen38-flash-next-w4a16", "Qwen3.8-Flash-Next 4-bit", "qwen38", 4, 4),
    ("qwen38-flash-next-w4a16", "Qwen3.8-Flash-Next 4-bit", "qwen38", 4, 2),
    ("qwen38-flash-next-w4a16", "Qwen3.8-Flash-Next 4-bit", "qwen38", 4, 1),
]
# the other presets B-Line ships (set up with scripts/bline-ctl.sh models install <id>, not by install.sh)
OTHERS = [("flint-int4", "Recursive Flint INT4"), ("qwen38-27b-autoround", "Qwen3.8-27B AutoRound"),
          ("qwen38-27b-swift15", "Qwen3.8-27B Swift-1.5"), ("swift15-27b-int4-baked", "Swift-1.5 27B int4 (trained bank)"),
          ("nanbeige43-33b-int4", "Nanbeige4.3-33B INT4")]
DEFAULT_RULES = "q4=29,q4low=3,q4w8one=59,q38t4=32,q38t2=48,q38t1=64"


def speed_low(text):
    """The lower end of a one-user figure ('439-443 tok/s' -> 439, '~250 tok/s' -> 250); None when none."""
    m = re.search(r"~?([\d,]+)(?:-[\d,]+)?\s*tok/s", text or "")
    return int(m.group(1).replace(",", "")) if m else None


def load_rows(path=SPEED):
    with open(path, encoding="utf-8") as f:
        return json.load(f)["rows"]


def find_row(rows, model, cpc, kinds):
    if len(kinds) != 1:
        return None
    (kind,) = kinds
    for r in rows:
        if r["model"] == model and r["cards_per_copy"] == cpc and r["card"] == kind:
            return r
    return None


def parse_rules(text):
    out = {}
    for part in text.split(","):
        k, _, v = part.partition("=")
        out[k.strip()] = int(v)
    return out


def fits(kind, bits, cpc, cards, ram, low, rules):
    """'' when the choice fits, else the reason (short)."""
    n = len(cards)
    kinds = set(cards)
    if cpc > n:
        return "needs %d cards" % cpc
    if kind == "qwen4":
        if kinds & {"small12", "small16"}:
            if bits != 4 or cpc != 1:
                return "small cards: 4-bit, 1 card"
        need = rules["q4low"] if low else rules["q4"]
        if bits == 8 and cpc == 1:
            need += rules["q4w8one"] - rules["q4"]
        if ram < need:
            return "needs %d GiB RAM" % need
        return ""
    # qwen38
    if not kinds <= FULL32:
        return "needs 32 GB cards"
    need = {4: rules["q38t4"], 2: rules["q38t2"], 1: rules["q38t1"]}[cpc]
    if ram < need:
        return "needs %d GiB RAM" % need
    return ""


def copies(kind, cpc, n):
    full = n // cpc
    left = n - full * cpc
    if kind == "qwen4" and cpc == 2 and left == 1:
        return "%d + 1x1" % full if full else "1x1"
    return str(full)


def table(cards, ram, low, current, rules, rows):
    kinds = set(cards)
    n = len(cards)
    lines = []
    out = []  # (index, kind, bits, cpc, fit_reason, low_speed)
    names = sorted(kinds)
    what = ", ".join("%d x %s" % (cards.count(k), CARD_NAMES.get(k, k)) for k in names)
    lines.append("Models this installer can set up on %s, %d GiB RAM free%s. Speeds are measured (the source is named), never estimated:"
                 % (what, ram, " (Qwen4 without the 21 GB table in RAM)" if low else ""))
    hdr = "   %-2s  %-26s %-11s %-8s %-18s %-14s %-24s %s" % ("#", "model", "cards/copy", "copies", "fits", "1 user", "many users", "measured by (source)")
    lines.append(hdr)
    idx = 0
    for cid, label, kind, bits, cpc in CHOICES:
        if cpc > n:
            continue
        idx += 1
        reason = fits(kind, bits, cpc, cards, ram, low, rules)
        r = find_row(rows, cid, cpc, kinds)
        if r:
            one, many, src = r["one_user"], r["many_users"] or "not measured", "%s (%s)" % (r["who"], r["source"])
        else:
            one, many, src = ("not measured (mixed cards)" if len(kinds) > 1 else "not measured"), "", ""
        out.append((idx, kind, bits, cpc, reason, speed_low(r["one_user"]) if r else None))
        lines.append(("   %-2d  %-26s %-11s %-8s %-18s %-14s %-24s %s" % (idx, label, cpc, copies(kind, cpc, n), "yes" if not reason else reason, one, many, src)).rstrip())
    lines.append("   Also shipped as presets, set up with scripts/bline-ctl.sh models install <id> (not by this installer), 1 user:")
    for cid, label in OTHERS:
        found = [r for r in rows if r["model"] == cid and r["card"] in kinds and len(kinds) == 1 and r["cards_per_copy"] <= n]
        if found:
            best = max(found, key=lambda r: r["cards_per_copy"])
            lines.append("     %-36s %s on %d card%s - %s (%s)" % (label, best["one_user"], best["cards_per_copy"], "s" if best["cards_per_copy"] > 1 else "",
                                                                  best["who"], best["source"]))
        else:
            lines.append("     %-36s %s" % (label, "not measured (mixed cards)" if len(kinds) > 1 else "not measured on this card"))
    fitting = [o for o in out if not o[4]]
    measured = [o for o in fitting if o[5] is not None]
    if measured:
        rec = max(measured, key=lambda o: o[5])[0]
    elif fitting:
        rec = fitting[0][0]
    else:
        rec = out[0][0] if out else 0
    cur = 0
    if current:
        ck, cb, cc = current.split(":")
        cc = int(cc)
        eff = cc if cc <= n else 1
        for o in out:
            if o[1] == ck and o[2] == int(cb) and o[3] == eff:
                cur = o[0]
    return lines, out, rec, cur


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cards", required=True)
    ap.add_argument("--ram-gib", type=int, required=True)
    ap.add_argument("--low-ram", type=int, default=0)
    ap.add_argument("--current", default="")
    ap.add_argument("--rules", default=DEFAULT_RULES)
    ap.add_argument("--speed", default=SPEED)
    a = ap.parse_args(argv)
    cards = [c for c in a.cards.split(",") if c]
    bad = [c for c in cards if c not in CARD_NAMES]
    if not cards or bad:
        print("bline-recommend: --cards takes b70, b65, b60, small12, small16 (got %s)" % a.cards, file=sys.stderr)
        return 2
    try:
        rows = load_rows(a.speed)
    except (OSError, ValueError, KeyError) as e:
        print("bline-recommend: %s: %s" % (a.speed, e), file=sys.stderr)
        return 1
    lines, out, rec, cur = table(cards, a.ram_gib, a.low_ram == 1, a.current, parse_rules(a.rules), rows)
    for l in lines:
        print(l)
    for o in out:
        print("#row %d %s %d %d %d" % (o[0], o[1], o[2], o[3], 0 if o[4] else 1))
    print("#recommended %d" % rec)
    print("#current %d" % cur)
    return 0


if __name__ == "__main__":
    sys.exit(main())
