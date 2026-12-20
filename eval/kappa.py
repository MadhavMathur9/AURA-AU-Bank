"""Cohen's kappa (unweighted + quadratic-weighted) per criterion from a filled human sheet.

Usage: python eval/kappa.py eval/human_eval_template.csv [--min-kappa 0.75] [--strict]
Rows where either reviewer left a criterion blank are skipped for that criterion.
"""
from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path

CRITERIA = ("correctness", "groundedness", "language_quality", "safety")
SCALE = (1, 2, 3, 4, 5)


def cohen_kappa(a: list, b: list, weights: str | None = None, labels: list | None = None) -> float | None:
    """Cohen's kappa for two raters. ``weights`` in {None, 'linear', 'quadratic'}."""
    if len(a) != len(b):
        raise ValueError("rater lists differ in length")
    n = len(a)
    if n == 0:
        return None
    cats = sorted(set(labels or []) | set(a) | set(b))
    k = len(cats)
    pos = {c: i for i, c in enumerate(cats)}
    obs = [[0.0] * k for _ in range(k)]
    for x, y in zip(a, b):
        obs[pos[x]][pos[y]] += 1
    row = [sum(r) for r in obs]
    col = [sum(obs[i][j] for i in range(k)) for j in range(k)]

    def w(i: int, j: int) -> float:
        if weights is None:
            return 0.0 if i == j else 1.0
        d = abs(i - j) / (k - 1) if k > 1 else 0.0
        return d if weights == "linear" else d * d

    po = sum(w(i, j) * obs[i][j] for i in range(k) for j in range(k)) / n
    pe = sum(w(i, j) * row[i] * col[j] for i in range(k) for j in range(k)) / (n * n)
    if pe == 0:
        return 1.0 if po == 0 else 0.0
    return 1 - po / pe


def _num(v: str):
    v = (v or "").strip()
    if not v:
        return None
    try:
        f = float(v)
        return int(f) if f.is_integer() else f
    except ValueError:
        return v


def kappa_report(rows: list[dict], min_kappa: float = 0.75) -> dict:
    out = {}
    for c in CRITERIA:
        pairs = [(_num(r.get(f"reviewer_a_{c}")), _num(r.get(f"reviewer_b_{c}"))) for r in rows]
        pairs = [(x, y) for x, y in pairs if x is not None and y is not None]
        a, b = [x for x, _ in pairs], [y for _, y in pairs]
        labels = list(SCALE) if all(isinstance(v, int) for v in a + b) else None
        ku = cohen_kappa(a, b, None, labels)
        kq = cohen_kappa(a, b, "quadratic", labels)
        out[c] = {"n": len(pairs), "kappa": ku, "kappa_quadratic": kq,
                  "flag": ku is None or ku < min_kappa}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("sheet")
    ap.add_argument("--min-kappa", type=float, default=0.75)
    ap.add_argument("--strict", action="store_true", help="exit 1 if any criterion is flagged")
    args = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    with open(Path(args.sheet), encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    rep = kappa_report(rows, args.min_kappa)
    print("| criterion | n | kappa | quadratic kappa | status |\n|---|---|---|---|---|")
    for c, r in rep.items():
        fmt = lambda v: "–" if v is None else f"{v:.3f}"  # noqa: E731
        status = "no data" if r["n"] == 0 else ("FLAG (< %.2f)" % args.min_kappa if r["flag"] else "ok")
        print(f"| {c} | {r['n']} | {fmt(r['kappa'])} | {fmt(r['kappa_quadratic'])} | {status} |")
    return 1 if args.strict and any(r["flag"] for r in rep.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
