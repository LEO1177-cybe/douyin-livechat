"""P2 历史 CSV 礼物名全量回归检查：确保所有非空礼物名经 canon_gift 后 100% 命中 gifts.txt。"""
from __future__ import annotations

import csv
import glob
import json
import sys
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from livechat.config import load_gifts  # noqa: E402
from livechat.parse import canon_gift  # noqa: E402


def audit_historical_gifts(root: Path = ROOT) -> Dict[str, object]:
    vocab = load_gifts(root / "gifts.txt")
    vocab_set = set(vocab)
    csv_files = sorted(
        set(glob.glob(str(root / "产出" / "*" / "弹幕.csv")))
        | set(glob.glob(str(root / "cache" / "*" / "*" / "弹幕.csv")))
    )

    total_rows = 0
    empty_legacy = 0
    unique_raw: Dict[str, str] = {}
    missed: List[Dict[str, str]] = []

    for fp in csv_files:
        with open(fp, encoding="utf-8-sig", newline="") as f:
            for row in csv.reader(f):
                if len(row) < 6 or row[1] != "礼物":
                    continue
                total_rows += 1
                raw_gift = row[4].strip()
                if not raw_gift:
                    empty_legacy += 1
                    continue
                canon = canon_gift(raw_gift, vocab)
                unique_raw[raw_gift] = canon
                if canon not in vocab_set:
                    missed.append({"file": fp, "raw": raw_gift, "canon": canon})

    hit_rate = 100.0 if not missed else round((1.0 - len(missed) / max(1, total_rows - empty_legacy)) * 100.0, 2)
    return {
        "ok": len(missed) == 0,
        "csv_files_scanned": len(csv_files),
        "gift_rows": total_rows,
        "empty_legacy_rows": empty_legacy,
        "unique_non_empty_gifts": len(unique_raw),
        "hit_rate_pct": hit_rate,
        "normalized_examples": {k: v for k, v in sorted(unique_raw.items()) if k != v},
        "missed": missed,
    }


def main() -> int:
    res = audit_historical_gifts()
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
