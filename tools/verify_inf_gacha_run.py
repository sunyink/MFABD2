"""核对一次无限抽抽乐实跑的记录（人工维护脚本，CI 不调用）：重读每张截图对日志，出一张本地核对网页。

记录由识别器 agent/recognition/inf_gacha.py 写在 debug/inf_gacha/<开始时刻>/：
    pages.jsonl        开头一行 start（排布、条件），之后每次判定一行（reroll / doubt / pass / unknown / cap / error）
    pNNNN_<事件>.png   试跑留档每页都有；其他方式只有停下的那页

做三件事：
1. 重读：有截图的行，用当时的排布与现在的模板图集重读一遍，逐卡位对日志（服装、星级、认定）和判定结果。
   不一致说明读卡不稳定，或模板图集换过。
2. 汇总：各类事件数、每页间隔、最低分与最小分差、第 1 张是不是都是 5★、重认后结论变没变。
3. 出网页 review.html（与截图同目录，用相对路径引用图）：每页一行卡带条，下面逐张写星级、服装、分数，没认出的标红。

用法：
    python tools/verify_inf_gacha_run.py debug/inf_gacha/<开始时刻>
    退出码：重读全部一致为 0，有不一致为 1。
"""

import argparse
from collections import Counter
import html
import json
from pathlib import Path
import sys

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from utils import inf_gacha_read as igr  # noqa: E402

LOW_MARGIN = 0.15   # 网页上标黄的分差


def load_bgr(path: Path) -> np.ndarray:
    with Image.open(path) as image:
        return np.ascontiguousarray(np.asarray(image.convert("RGB"))[..., ::-1])


def reread(folder: Path, line: dict, layout, rule) -> list | None:
    """返回不一致的描述；没有截图返回 None。"""
    if not line.get("image") or not (folder / line["image"]).is_file():
        return None
    cards = igr.read_page(load_bgr(folder / line["image"]), layout, igr.bank(layout.pack))
    diffs = []
    for card, logged in zip(cards, line.get("cards") or []):
        for key, now in (("id", card.id), ("stars", card.stars), ("known", card.known)):
            if logged.get(key) != now:
                diffs.append(f"第 {card.slot} 张 {key}：日志 {logged.get(key)} / 重读 {now}")
    verdict = igr.judge(cards, rule)
    if line.get("verdict") and verdict.kind != line["verdict"].get("kind"):
        diffs.append(f"判定：日志 {line['verdict'].get('kind')} / 重读 {verdict.kind}")
    return diffs


def card_cell(card: dict, cx: int, x0: int, rule) -> str:
    known, stars = card.get("known"), card.get("stars", 0)
    classes = ["card"]
    if not known:
        classes.append("bad")
    elif card.get("margin", 1) < LOW_MARGIN:
        classes.append("low")
    if stars == 5:
        classes.append("five")
    tag = ""
    if card.get("id") in rule.must:
        tag = "<b class=must>必出</b>"
    elif card.get("id") in rule.want:
        tag = "<b class=want>想要</b>"
    name = html.escape(card.get("name") or card.get("id", ""))
    return (f'<div class="{" ".join(classes)}" style="left:{cx - x0 - 48}px">'
            f'<div>{stars or "?"}★ {tag}</div><div class=name>{name}</div>'
            f'<div class=num>{card.get("score", 0):.2f} / {card.get("margin", 0):.2f}{"" if known else " 没认出"}</div></div>')


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    args = parser.parse_args()
    folder = args.folder
    lines = [json.loads(t) for t in (folder / "pages.jsonl").read_text(encoding="utf-8").splitlines() if t.strip()]
    start = next((x for x in lines if x["event"] == "start"), None)
    if not start or "layout" not in start:
        print("pages.jsonl 没有 start 行或缺排布，无法重读")
        return 1
    layout = igr.Layout.from_attach(start["layout"])
    rule = igr.Rule.from_attach(start.get("rule") or {})
    events = [x for x in lines if x["event"] != "start"]

    # 重读
    mismatches, reread_count = [], 0
    for line in events:
        diffs = reread(folder, line, layout, rule)
        if diffs is None:
            continue
        reread_count += 1
        line["_diffs"] = diffs
        if diffs:
            mismatches.append((line["page"], line["event"], diffs))

    # 汇总
    counts = Counter(x["event"] if not x["event"].startswith("doubt") else "doubt" for x in events)
    decided = [x for x in events if x["event"] in ("reroll", "pass", "unknown", "cap")]
    secs = [x["secs"] for x in events if x["event"] == "reroll" and "secs" in x and x["page"] > 1]
    all_cards = [c for x in decided for c in x.get("cards") or []]
    known_cards = [c for c in all_cards if c.get("known")]
    first_five = sum(1 for x in decided if (x.get("cards") or [{}])[0].get("stars") == 5)
    doubt_pages = sorted({x["page"] for x in events if x["event"].startswith("doubt")})
    doubt_then = {p: next((x["event"] for x in decided if x["page"] == p), "?") for p in doubt_pages}
    summary = [
        f"运行方式 {rule.mode}；排布 {layout.pack}；判定 {len(decided)} 页（{dict(counts)}）",
        f"重读 {reread_count} 张截图，不一致 {len(mismatches)} 张",
        f"每页间隔（重抽，去掉第 1 页）：中位 {np.median(secs):.1f} 秒，最长 {max(secs):.1f} 秒" if secs else "每页间隔：不足两页",
        f"认出的卡最低分 {min(c['score'] for c in known_cards):.3f}，最小分差 {min(c['margin'] for c in known_cards):.3f}；"
        f"没认出 {len(all_cards) - len(known_cards)} 张" if known_cards else "没有认出的卡",
        f"第 1 张是 5★：{first_five}/{len(decided)} 页",
        "卡中心（按星簇量出，量不出用标定值 " + ",".join(map(str, layout.centers)) + "）："
        + "；".join(f"{k} × {v} 页" for k, v in Counter(
            ",".join(str(c.get("cx", "?")) for c in x.get("cards") or []) for x in decided).most_common(4)),
        "重认过的页与最终结论：" + ("、".join(f"第 {p} 页→{e}" for p, e in doubt_then.items()) if doubt_then else "无"),
    ]
    for text in summary:
        print(text)
    for page, event, diffs in mismatches[:20]:
        print(f"  不一致 第 {page} 页 {event}：{'；'.join(diffs)}")

    # 网页
    x0, x1 = layout.centers[0] - 48, layout.centers[-1] + 48
    y0, y1 = layout.face[1] - 30, layout.stars[1] + 8
    rows = []
    for line in events:
        verdict = line.get("verdict") or {}
        head = (f'第 {line["page"]} 页 · <b>{html.escape(line["event"])}</b> · {html.escape(line["at"][11:23])}'
                + (f' · 距上页 {line["secs"]} 秒' if "secs" in line else "")
                + (f' · {html.escape(verdict.get("reason", ""))}（5★ {verdict.get("five")}，必出 {verdict.get("M")}，想要 {verdict.get("W")}）'
                   if verdict else "")
                + (f' · <span class=err>{html.escape(line.get("error", ""))}</span>' if line.get("error") else ""))
        diffs = line.get("_diffs")
        if diffs:
            head += f' · <span class=err>重读不一致：{html.escape("；".join(diffs))}</span>'
        elif diffs == []:
            head += " · 重读一致"
        strip = ""
        if line.get("image"):
            img = html.escape(line["image"])
            strip = (f'<a href="{img}"><div class=strip style="width:{x1 - x0}px;height:{y1 - y0}px;'
                     f'background:url(\'{img}\') -{x0}px -{y0}px no-repeat"></div></a>')
        cells = "".join(card_cell(c, c.get("cx") or layout.centers[c["slot"] - 1], x0, rule) for c in line.get("cards") or [])
        rows.append(f'<section class="{html.escape(line["event"][:6])}"><h3>{head}</h3>{strip}'
                    f'<div class=cards style="width:{x1 - x0}px">{cells}</div></section>')
    page = f"""<!doctype html><html lang=zh-CN><meta charset=utf-8><title>无限抽抽乐核对 {html.escape(folder.name)}</title>
<style>
body{{font:13px/1.4 system-ui,"Microsoft YaHei",sans-serif;margin:16px;background:#f6f6f4;color:#222}}
ul{{background:#fff;border:1px solid #ddd;padding:10px 28px}} h3{{font-size:13px;font-weight:normal;margin:4px 0}}
section{{background:#fff;border:1px solid #ddd;margin:10px 0;padding:6px 10px}}
section.pass{{border-left:6px solid #2a8}} section.unknow,section.error{{border-left:6px solid #c33}}
section.cap{{border-left:6px solid #888}} section.doubt1,section.doubt2{{border-left:6px solid #e90}}
.strip{{border:1px solid #ccc}} .cards{{position:relative;height:64px}}
.card{{position:absolute;top:2px;width:92px;font-size:11px;text-align:center;border:1px solid #ddd;border-radius:3px;padding:1px}}
.card.five{{background:#fff6d8}} .card.low{{outline:2px solid #e90}} .card.bad{{background:#fde0e0;border-color:#c33}}
.name{{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}} .num{{color:#666}}
.must{{color:#c33}} .want{{color:#d70}} .err{{color:#c33}}
</style>
<h2>无限抽抽乐核对 · {html.escape(folder.name)}</h2>
<ul>{"".join(f"<li>{html.escape(t)}</li>" for t in summary)}</ul>
<p>每格下方：星级 · 服装 · 第一名分数 / 领先第二名的分差。红底 = 没认出；橙框 = 分差低于 {LOW_MARGIN}；黄底 = 5★。点卡带条看整屏原图。</p>
{"".join(rows)}
</html>"""
    out = folder / "review.html"
    out.write_text(page, encoding="utf-8")
    print(f"核对网页：{out}")
    return 1 if mismatches else 0


if __name__ == "__main__":
    sys.exit(main())
