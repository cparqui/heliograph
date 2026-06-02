#!/usr/bin/env python3
"""Generate heliograph agent identity names: {adj}-{noun}, exactly 11 chars total.

Valid length splits (no hyphen): 4+6, 5+5, 6+4. With hyphen = 11 chars.

Dictionaries are intentionally multilingual and start as small seeds; expand as the
project matures. Words are lowercase ASCII (some accented words are romanized for
filesystem safety).

Usage:
  genname.py                                  # one random name
  genname.py -n 5                             # 5 random names
  genname.py --check-collision <dir>          # avoid names already used as
                                              # subdirectories under <dir>
  genname.py --seed 42                        # deterministic
"""

import argparse
import os
import random
import sys
from typing import Iterable

# ─────────────────────────────── seed dictionaries ──────────────────────────────
# Curated for readability and cross-language flavor. 4–6 chars each. Expand freely.

ADJ_4 = [
    # English
    "calm", "wise", "bold", "kind", "keen", "lush",
    # Latin / Italian
    "alba", "luna", "onyx", "ruby", "sage", "vita",
    # Japanese (romaji)
    "kuon", "maru", "sora", "aria", "yuki",
    # Spanish
    "azul", "rico", "frio",
]

ADJ_5 = [
    # English
    "swift", "brave", "merry", "agile", "amber", "brisk", "clear",
    "ember", "ivory", "jolly", "lucid", "noble", "quick", "umbra",
    "vivid", "witty", "stoic",
    # Italian / Latin
    "primo", "verde", "salva", "felix",
    # Japanese romaji
    "kotai", "hikari", "tsuki",
    # Spanish
    "negra", "blanca", "claro",
]

ADJ_6 = [
    # English
    "argent", "bronze", "cosmic", "mosaic", "placid", "silver", "stoic",
    "humble", "fluent", "candid",
    # Italian
    "vivace", "rapido", "limpid",
    # Latin
    "lucens", "fortis", "sereno",
    # Spanish
    "dorado", "secreto",
]

NOUN_4 = [
    # English
    "bear", "crab", "deer", "dove", "fawn", "hawk", "ibis", "lark",
    "lynx", "mole", "seal", "swan", "wren",
    # Latin / animals
    "lupa", "cervi", "talp",
    # Japanese romaji
    "tora", "kuma", "saru", "tsuru",
    # Spanish
    "lobo", "buho", "cabra",
]

NOUN_5 = [
    # English
    "raven", "otter", "tiger", "heron", "panda", "finch", "eagle",
    "crane", "sable", "stoat", "koala", "hound", "gecko", "moose",
    "lemur",
    # Italian / Latin
    "corvo", "falco", "drago",
    # Japanese romaji
    "taiyo", "kitsu", "kawak",
    # Spanish
    "tigre", "buhos", "ciervo",
]

NOUN_6 = [
    # English
    "falcon", "shadow", "badger", "marten", "puffin", "weasel",
    "jaguar", "pigeon", "martin", "walrus", "ferret",
    # Latin / Italian / Portuguese
    "cuervo", "corvid", "lobito", "raposa",
    # Japanese romaji (longer compounds)
    "tanuki", "hashik",
    # Spanish
    "buharo", "tortug",
]


def _by_len(words: Iterable[str], n: int) -> list[str]:
    return [w for w in words if len(w) == n]


def all_names() -> list[str]:
    """Return all unique {adj}-{noun} pairs whose total char count is 10 (11 with hyphen)."""
    seen = set()
    result: list[str] = []
    pools = [
        (_by_len(ADJ_4 + ADJ_5 + ADJ_6, 4), _by_len(NOUN_4 + NOUN_5 + NOUN_6, 6)),
        (_by_len(ADJ_4 + ADJ_5 + ADJ_6, 5), _by_len(NOUN_4 + NOUN_5 + NOUN_6, 5)),
        (_by_len(ADJ_4 + ADJ_5 + ADJ_6, 6), _by_len(NOUN_4 + NOUN_5 + NOUN_6, 4)),
    ]
    for adjs, nouns in pools:
        for a in adjs:
            for n in nouns:
                name = f"{a}-{n}"
                if len(name) != 11:
                    continue
                if name in seen:
                    continue
                seen.add(name)
                result.append(name)
    return result


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("-n", type=int, default=1, help="how many names to print")
    p.add_argument("--seed", type=int, default=None, help="RNG seed for reproducibility")
    p.add_argument("--check-collision", default=None,
                   help="directory whose subdirectories are reserved names to avoid")
    p.add_argument("--list-all", action="store_true",
                   help="print all valid names (debug/inspection)")
    args = p.parse_args()

    all_n = all_names()

    if args.list_all:
        for name in sorted(all_n):
            print(name)
        return 0

    rng = random.Random(args.seed) if args.seed is not None else random.Random()
    rng.shuffle(all_n)

    used: set[str] = set()
    if args.check_collision:
        if not os.path.isdir(args.check_collision):
            print(f"genname: --check-collision dir not found: {args.check_collision}",
                  file=sys.stderr)
            return 2
        for entry in os.listdir(args.check_collision):
            full = os.path.join(args.check_collision, entry)
            if os.path.isdir(full):
                used.add(entry)

    picked = []
    for name in all_n:
        if name in used:
            continue
        picked.append(name)
        if len(picked) >= args.n:
            break

    if len(picked) < args.n:
        print(f"genname: only {len(picked)} unused names available (asked for {args.n})",
              file=sys.stderr)
        return 3

    for name in picked:
        print(name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
