#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 nxtlvltech. B-Line, built on Niluthon's Xenithium; Apache-2.0 (see LICENSE, NOTICE).
# The installer's model table (scripts/bline-recommend.py over scripts/data/expected-speed.json). Host only: no GPU, no
# network, nothing written.
#   PYTHONDONTWRITEBYTECODE=1 python3 -I tests/install/test-recommend.py
# What it checks:
#   - every speed row names a catalog model, a card type and a card count the catalog supports, and cites documents that
#     still hold the cited text word for word;
#   - every tok/s number a row shows (both ends of a range) is in its cites: a number can only come from a document;
#   - the table on typical machines: measured rows show their figure and source, the rest read "not measured"; mixed
#     cards read "not measured (mixed cards)"; Qwen3.8 needs 32 GB cards; RAM rules come from the installer's numbers;
#   - the recommendation: the fastest measured choice that fits, the same as the installer's own defaults on every
#     machine the install tests use (so a run without an answer installs what it installed before).
import json, os, re, subprocess, sys

sys.dont_write_bytecode = True
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
TOOL = os.path.join(REPO, "scripts", "bline-recommend.py")
PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS  %s" % name)
    else:
        FAIL += 1
        print("FAIL  %s%s" % (name, ("\n      " + detail.strip().replace("\n", "\n      ")) if detail else ""))


speed = json.load(open(os.path.join(REPO, "scripts", "data", "expected-speed.json")))
catalog = json.load(open(os.path.join(REPO, "scripts", "data", "models-catalog.json")))
ids = {m["id"]: m for m in catalog["models"]}
check("expected-speed.json: schema 1 and the credit line", speed.get("schema_version") == 1 and speed.get("credit") == "B-Line, built on Niluthon's Xenithium")
docs = {}


def doc(path):
    if path not in docs:
        docs[path] = open(os.path.join(REPO, path), encoding="utf-8").read()
    return docs[path]


seen = set()
for r in speed["rows"]:
    tag = "%s/%s/%d" % (r.get("model"), r.get("card"), r.get("cards_per_copy", 0))
    check("%s: a catalog model" % tag, r.get("model") in ids)
    check("%s: card type is b70 / b65 / b60 / small12 / small16" % tag, r.get("card") in ("b70", "b65", "b60", "small12", "small16"))
    m = ids.get(r.get("model"))
    if m:
        check("%s: a card count the catalog supports (%s)" % (tag, m["cards_supported"]),
              r["cards_per_copy"] in m["cards_supported"] or (r["model"].startswith("qwen38-flash") and r["cards_per_copy"] in (1, 2, 4)))
    check("%s: one row per model, card type and count" % tag, tag not in seen)
    seen.add(tag)
    check("%s: who and source are said" % tag, bool(r.get("who", "").strip()) and bool(r.get("source", "").strip()))
    cites = r.get("cites") or []
    check("%s: at least one cite" % tag, len(cites) >= 1)
    text = ""
    for c in cites:
        ok = os.path.isfile(os.path.join(REPO, c["file"])) and c["text"] in doc(c["file"])
        check("%s: cite in %s: %r" % (tag, c["file"], c["text"][:60]), ok)
        text += " " + c["text"]
    for field in ("one_user", "many_users"):
        v = r.get(field)
        if not v:
            continue
        for m_ in re.finditer(r"~?([\d,]+)(?:-([\d,]+))?\s*tok/s", v):
            for num in (m_.group(1), m_.group(2)):
                if num:
                    check("%s: %s figure %s is in its cites" % (tag, field, num), re.search(r"(?<![\d,])" + re.escape(num) + r"(?![\d,])", text) is not None, text)


def run(cards, ram=120, low=0, current="qwen4:4:2"):
    r = subprocess.run([sys.executable, "-I", TOOL, "--cards", cards, "--ram-gib", str(ram), "--low-ram", str(low), "--current", current],
                       capture_output=True, text=True)
    rows = {}
    rec = cur = None
    for line in r.stdout.splitlines():
        if line.startswith("#row "):
            _, n, kind, bits, cpc, fits = line.split()
            rows[int(n)] = (kind, int(bits), int(cpc), fits == "1")
        elif line.startswith("#recommended "):
            rec = int(line.split()[1])
        elif line.startswith("#current "):
            cur = int(line.split()[1])
    table = "\n".join(l for l in r.stdout.splitlines() if not l.startswith("#"))
    return r.returncode, rows, rec, cur, table


def line_of(table, n):
    for l in table.splitlines():
        if re.match(r"^\s+%d\s" % n, l):
            return l
    return ""


# 2 x B70: the 2-card 4-bit copy is the default (the installer's own default)
rc, rows, rec, cur, t = run("b70,b70")
check("2 x B70: exit 0, six choices (no 4-card row)", rc == 0 and len(rows) == 6 and all(v[2] <= 2 for v in rows.values()), t)
check("2 x B70: recommends #1 = Qwen4 4-bit on 2 cards, which is also the installer's default", rows.get(rec) == ("qwen4", 4, 2, True) and cur == rec, t)
check("2 x B70: #1 shows 439-443 tok/s and 1,122 at 16 users, from README.md", "439-443 tok/s" in line_of(t, 1) and "1,122 tok/s" in line_of(t, 1) and "README.md" in line_of(t, 1), t)
check("2 x B70: 1-card 4-bit shows 322-334 tok/s", "322-334 tok/s" in line_of(t, 2), t)
check("2 x B70: Qwen3.8 on 2 cards shows the issue #16 tester's 140 tok/s", any("Qwen3.8" in l and "140 tok/s" in l and "#16" in l for l in t.splitlines()), t)
check("2 x B70: Qwen3.8 on 1 card reads not measured", any("Qwen3.8" in l and "not measured" in l and re.match(r"^\s+\d+\s+Qwen3.8-Flash-Next 4-bit\s+1\s", l) for l in t.splitlines()), t)
check("2 x B70: the other presets are listed with their source", "Recursive Flint INT4" in t and "502 tok/s on 2 cards" in t and "upstream's table" in t and "Nanbeige4.3-33B INT4" in t, t)

rc, rows, rec, cur, t = run("b70")
check("1 x B70: recommends Qwen4 4-bit on 1 card; the installer's default (copies of 2 on one card) is the same row", rows.get(rec) == ("qwen4", 4, 1, True) and cur == rec, t)

rc, rows, rec, cur, t = run("b70,b70,b70,b70")
check("4 x B70: Qwen3.8 on 4 cards listed (~250 tok/s, 746 at 16), Qwen4 4-bit 2-card copies still the default",
      any("Qwen3.8" in l and "~250 tok/s" in l and "746 tok/s" in l for l in t.splitlines()) and rows.get(rec) == ("qwen4", 4, 2, True) and cur == rec, t)
rc, rows, rec, cur, t = run("b70,b70,b70,b70", current="qwen38:4:4")
check("4 x B70 with --model qwen38: the current row is Qwen3.8 on 4 cards", rows.get(cur) == ("qwen38", 4, 4, True), t)

rc, rows, rec, cur, t = run("b60")
check("1 x B60: 4-bit shows 201-264 tok/s from the testers; 8-bit not measured; Qwen3.8 needs 32 GB cards",
      "201-264 tok/s" in line_of(t, 1) and "not measured" in line_of(t, 2) and "needs 32 GB cards" in line_of(t, 3) and rows[3][3] is False, t)
check("1 x B60: recommends Qwen4 4-bit on 1 card", rows.get(rec) == ("qwen4", 4, 1, True) and cur == rec, t)
rc, rows, rec, cur, t = run("b60,b60")
check("2 x B60: 2-card 4-bit shows the issue #4 tester's 332 tok/s and is the default", "332 tok/s" in line_of(t, 1) and rows.get(rec) == ("qwen4", 4, 2, True) and cur == rec, t)

rc, rows, rec, cur, t = run("b65,b65")
check("2 x B65: 328-373 tok/s (#2, #11), 931 at 16 users", "328-373 tok/s" in line_of(t, 1) and "931 tok/s" in line_of(t, 1), t)

rc, rows, rec, cur, t = run("b70,b60")
check("B70 + B60: every speed reads not measured (mixed cards)", "439" not in t and t.count("not measured (mixed cards)") >= 6, t)
check("B70 + B60: Qwen3.8 needs 32 GB cards (a B60 is 24 GB)", all(not v[3] for v in rows.values() if v[0] == "qwen38"), t)

rc, rows, rec, cur, t = run("small16")
check("one 16 GB card: only Qwen4 4-bit on 1 card fits; 152-270 tok/s measured on a capped B70, said so",
      rows.get(rec) == ("qwen4", 4, 1, True) and "152-270 tok/s" in t and "capped" in t and all(not v[3] for k, v in rows.items() if k != rec), t)
rc, rows, rec, cur, t = run("small12,small12")
check("two 12 GB cards: 1-card copies are the default (the 2-card row does not fit small cards)", rows.get(rec) == ("qwen4", 4, 1, True) and rec != cur, t)

rc, rows, rec, cur, t = run("b70,b70", ram=40)
check("2 x B70, 40 GiB free: Qwen3.8 on 2 cards needs 48 GiB RAM (the installer's rule)", any(v[0] == "qwen38" and v[2] == 2 and not v[3] for v in rows.values()) and "needs 48 GiB RAM" in t, t)
rc, rows, rec, cur, t = run("b70", ram=40)
check("1 x B70, 40 GiB: 8-bit on 1 card needs 59 GiB (21 table + 8 spare + 30 experts)", "needs 59 GiB RAM" in line_of(t, 2), t)
rc, rows, rec, cur, t = run("b70", ram=20, low=1)
check("1 x B70, 20 GiB with the low-RAM settings: 4-bit fits (3 GiB a copy), 8-bit 1-card needs 33", rows[1][3] and "needs 33 GiB RAM" in line_of(t, 2), t)

r = subprocess.run([sys.executable, "-I", TOOL, "--cards", "a770", "--ram-gib", "10"], capture_output=True, text=True)
check("an unknown card key: exit 2 with the accepted keys", r.returncode == 2 and "b70" in r.stderr, r.stderr)
r = subprocess.run([sys.executable, "-I", TOOL, "--cards", "b70", "--ram-gib", "10", "--speed", "/nonexistent.json"], capture_output=True, text=True)
check("a missing speed file: exit 1, named", r.returncode == 1 and "/nonexistent.json" in r.stderr, r.stderr)

inst = open(os.path.join(REPO, "scripts", "install.sh"), encoding="utf-8").read()
check("install.sh passes its own RAM constants to the table (no second copy of the rules)",
      "q4=$((ENGRAM_GIB + RAM_MARGIN_GIB))" in inst and "q38t4=$Q38_RAM_TP4_GIB" in inst and "q4low=$LOW_RAM_COPY_GIB" in inst)

print("test-recommend: %d checks, %d failed" % (PASS + FAIL, FAIL))
sys.exit(1 if FAIL else 0)
