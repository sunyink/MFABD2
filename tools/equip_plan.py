"""Calculate a material plan from JSON without connecting to the game."""

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from utils.equip_plan import build_material_plan


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="stock/limits JSON; see docs/equipment-planning.md")
    parser.add_argument("--max-nodes", type=int, help="LP solves allowed (default 2000)")
    parser.add_argument("--seconds", type=float, help="time limit (default 10)")
    args = parser.parse_args()
    try:
        request = json.loads(args.input.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_object)
        result = build_material_plan(request, max_nodes=args.max_nodes, seconds=args.seconds)
    except (OSError, ValueError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=True), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
