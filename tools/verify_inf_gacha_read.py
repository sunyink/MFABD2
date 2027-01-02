"""离线验证无限抽抽乐读卡（agent/utils/inf_gacha_read.py）：拿实机结果页截图逐卡位对真值，并测耗时。

排布取资源包里真实的 Agt_InfGacha_Layout（base 包；--pc 时取 pc 包的整节点覆盖），模板图集取 agent/data。
真值是标定时用 OpenCV 大范围滑动认出、再经人工抽查详情弹窗核对过的结果（calib json 的 shots：截图名 → 10 个卡位）。

用法：
    python tools/verify_inf_gacha_read.py --shots <截图目录> --calib <calib_adb.json>
    python tools/verify_inf_gacha_read.py --pc --shots <截图目录> --calib <calib_pc.json>
    另给 --extra <截图...> 只读不对真值（看弹窗、动画帧上读出什么）。
截图与真值在 priv doc/无限抽抽乐/data/2026-12-06-导航/、data/2026-12-06-PC导航/ 与 verify/2026-12-06-*标定/。
"""

import argparse
import json
from pathlib import Path
import sys
import time

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from utils import inf_gacha_read as igr  # noqa: E402


def layout_attach(pc: bool) -> dict:
    node = "Agt_InfGacha_Layout"
    attach = json.loads((ROOT / "assets/resource/base/pipeline/InfGacha.json").read_text(encoding="utf-8"))[node]["attach"]
    if pc:
        attach = json.loads((ROOT / "assets/resource/pc/pipeline/InfGacha.json").read_text(encoding="utf-8"))[node]["attach"]
    return attach


def load_bgr(path: Path) -> np.ndarray:
    with Image.open(path) as image:
        return np.ascontiguousarray(np.asarray(image.convert("RGB"))[..., ::-1])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pc", action="store_true")
    parser.add_argument("--shots", required=True, type=Path)
    parser.add_argument("--calib", required=True, type=Path)
    parser.add_argument("--extra", nargs="*", type=Path, default=[])
    args = parser.parse_args()

    layout = igr.Layout.from_attach(layout_attach(args.pc))
    start = time.perf_counter()
    faces = igr.bank(layout.pack)
    print(f"排布 {layout.pack}；模板 {len(faces.costumes)} 件，加载 {1000 * (time.perf_counter() - start):.0f} ms")

    truth = json.loads(args.calib.read_text(encoding="utf-8"))["shots"]
    rule = igr.Rule.from_attach({"five_star_total": 3})
    agree = total = stars_ok = known = 0
    times, weakest, failures = [], [], 0
    for name, slots in truth.items():
        bgr = load_bgr(args.shots / name)
        start = time.perf_counter()
        cards = igr.read_page(bgr, layout, faces)
        verdict = igr.judge(cards, rule)
        times.append(1000 * (time.perf_counter() - start))
        for card, ref in zip(cards, slots):
            total += 1
            agree += card.id == ref["cid"]
            # 画面星级对真值服装在数据里的星级（ADB 真值的 stars 是早先单颗星模板的计数，不能用）
            stars_ok += card.stars == ref["grade"]
            known += card.known
            weakest.append((card.margin, card.score, name, card.slot, card.name))
            if card.id != ref["cid"] or card.stars != ref["grade"] or not card.known:
                failures += 1
                print("  不一致", name, card.brief(), "| 真值", ref["cid"], ref["name"], ref["grade"])
        print(f"{name}: {verdict.kind}（{verdict.reason}，5★ {verdict.five}）")
    print(f"服装对上真值 {agree}/{total}；画面星级 = 真值的数据星级 {stars_ok}/{total}；认定 {known}/{total}")
    print(f"每页（读 10 张 + 判停）中位 {np.median(times):.1f} ms，最慢 {max(times):.1f} ms")
    weakest.sort()
    print("分差最小的 3 个：")
    for margin, score, name, slot, costume in weakest[:3]:
        print(f"   分差 {margin:.3f} 分 {score:.3f} {name} 卡位 {slot} {costume}")
    for path in args.extra:
        cards = igr.read_page(load_bgr(path), layout, faces)
        verdict = igr.judge(cards, rule)
        stars = "".join(str(c.stars) for c in cards)
        print(f"[只读] {path.name}: {verdict.kind}（{verdict.reason}）星级 {stars} 认定 {sum(c.known for c in cards)}/10 "
              f"最低分 {min(c.score for c in cards):.2f}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
