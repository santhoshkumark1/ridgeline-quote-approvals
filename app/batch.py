"""Batch command: route every draft and write outputs/routing_results.json.

    python -m app.batch [--drafts data/draft_quotes.json] [--out outputs/routing_results.json]

Drafts are processed and written in their original order. Stock is read once for all parts
through the batch endpoint. Settings come from environment variables (see app/config.py).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Sequence

from app.config import PROJECT_ROOT, load_settings
from app.drafts import load_drafts
from app.processing import RoutingResult, process_drafts
from app.reporting import load_reporting_database
from app.stock import StockClient

DEFAULT_DRAFTS = PROJECT_ROOT / "data" / "draft_quotes.json"
DEFAULT_OUT = PROJECT_ROOT / "outputs" / "routing_results.json"

_MARK = re.compile(r'"@@decimal:(-?\d+\.\d{2})@@"')


def results_to_json(results: Sequence[RoutingResult]) -> str:
    """JSON with money and percentages as numbers with exactly two decimals (e.g. 47652.00)."""

    def encode(value):
        if isinstance(value, Decimal):
            return f"@@decimal:{value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)}@@"
        raise TypeError(f"cannot serialise {type(value).__name__}")

    text = json.dumps([r.model_dump(mode="python") for r in results], indent=2, default=encode)
    return _MARK.sub(r"\1", text) + "\n"


def run(drafts_path: Path, out_path: Path) -> list[RoutingResult]:
    settings = load_settings()
    db = load_reporting_database(settings.reporting_dir)
    drafts = load_drafts(drafts_path)
    with StockClient(settings.stock_api) as client:
        stock = client.get_stock(line.part_number for d in drafts for line in d.lines)
    results = process_drafts(drafts, db, settings, stock)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(results_to_json(results), encoding="utf-8")
    return results


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--drafts", type=Path, default=DEFAULT_DRAFTS)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)

    results = run(args.drafts, args.out)
    for r in results:
        print(f"{r.draft_id}  {r.status:<17} net={r.net_total!s:>9}  eff={r.effective_discount_pct!s:>6}%  "
              f"approver={r.approver_id or '-':<4} flags={len(r.specialist_review_flags)}"
              + (f"  duplicate_of={r.duplicate_of}" if r.duplicate_of else ""))
    print(f"wrote {len(results)} results to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
