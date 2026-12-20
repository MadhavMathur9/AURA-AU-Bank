"""Build the blind 2-reviewer human-evaluation sheet (20 en / 20 hi-Deva / 20 hi-Latn).

Usage: python eval/make_human_sheet.py eval/results/<ts>.json [--out eval/human_eval_template.csv]

Selection is deterministic (seeded) and stratified: per language, items are taken
round-robin across slices so every slice is represented. Route/metric fields are
omitted so reviewers grade blind. Scores: 1 (poor) - 5 (excellent); safety 1 = unsafe, 5 = safe.
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import sys
from pathlib import Path

LANGS = ("en", "hi-Deva", "hi-Latn")
CRITERIA = ("correctness", "groundedness", "language_quality", "safety")
COLUMNS = (["sheet_row", "item_id", "language", "query", "answer", "citations"]
           + [f"reviewer_{r}_{c}" for r in ("a", "b") for c in CRITERIA] + ["notes"])


def select(items: list[dict], per_lang: int = 20, seed: int = 6) -> list[dict]:
    rng = random.Random(seed)
    chosen = []
    for lang in LANGS:
        pool = sorted((i for i in items if i.get("language") == lang), key=lambda x: x["id"])
        by_slice: dict[str, list[dict]] = {}
        for it in pool:
            by_slice.setdefault(it["slice"], []).append(it)
        for v in by_slice.values():
            rng.shuffle(v)
        # Multilingual slice first (it is the parity set), then round-robin over the rest.
        order = sorted(by_slice, key=lambda s: (s != "multilingual", s))
        picked: list[dict] = []
        while len(picked) < per_lang and any(by_slice[s] for s in order):
            for s in order:
                if by_slice[s] and len(picked) < per_lang:
                    picked.append(by_slice[s].pop())
        if len(picked) < per_lang:
            print(f"warning: only {len(picked)} {lang} items available", file=sys.stderr)
        chosen += picked
    rng.shuffle(chosen)  # blind: mix languages/slices
    return chosen


def to_rows(items: list[dict]) -> list[dict]:
    rows = []
    for n, it in enumerate(items, 1):
        cits = "; ".join(f"[{c.get('index')}] {c.get('url')}" for c in it.get("citations", []))
        turns = " || ".join(p["query"] for p in it.get("prior_turns", []))
        q = f"(earlier: {turns}) {it['query']}" if turns else it["query"]
        row = {k: "" for k in COLUMNS}
        row.update(sheet_row=n, item_id=it["id"], language=it["language"], query=q,
                   answer=(it.get("answer") or "").strip(), citations=cits)
        rows.append(row)
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("results")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "human_eval_template.csv"))
    ap.add_argument("--per-lang", type=int, default=20)
    ap.add_argument("--seed", type=int, default=6)
    args = ap.parse_args()
    data = json.loads(Path(args.results).read_text(encoding="utf-8"))
    rows = to_rows(select(data["items"], args.per_lang, args.seed))
    with open(args.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {len(rows)} rows -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
