"""核对一次无限抽抽乐实跑的记录（人工维护脚本，CI 不调用）：重读截图对日志，出一张本地核对网页。

记录由识别器 agent/recognition/inf_gacha.py 写在 debug/inf_gacha/<开始时刻>/：
    pages.jsonl        开头一行 start（排布、条件、卡面条范围），之后每次判定一行
                       （reroll / doubt1–2 / pass / unknown / cap / error / dup）
    pNNNN_<事件>.png   整屏图：停下的那页；测试方式（试跑留档、压力试验）下每次重认
    strips/            测试方式下每页的卡面条（读卡用到的那一横条），贴回黑底重读

做三件事：
1. 重读：有图的行（整屏图或卡面条），用当时的排布与现在的模板图集重读一遍，逐卡位对日志（服装、星级、认定）
   和判定结果。不一致说明读卡不稳定，或模板图集换过。
2. 汇总：各类事件数、每页间隔、最低分与最小分差、重认后结论变没变；--stats 另按服装汇总分数与分差的分布，
   用来定 known / margin 门槛。
3. 出网页（与记录同目录，用相对路径引用图）：每页一行卡面条，下面逐张写星级、服装、分数，没认出的标红。

用法：
    python tools/verify_inf_gacha_run.py debug/inf_gacha/<开始时刻> [选项]
      --pages 200-400     只看这个范围的页（也可写 200-、-400、350）；汇总、重读、网页都只算范围内
      --only issues|all   网页只列异常页 / 列全部。异常页＝重认、停下、出错，含没认出或分差低的卡，或重读不一致。
                          默认：压力试验 issues，其他 all
      --stats             按服装汇总分数与分差（控制台列最低的 20 件，网页列全部）
      --no-reread         不重读（只看日志，快）
      --out 文件名        网页文件名，默认 review.html
    退出码：重读全部一致为 0，有不一致为 1。
"""

import argparse
from collections import Counter, defaultdict
import html
import json
from pathlib import Path
import sys

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))

from utils import inf_gacha_read as igr  # noqa: E402

LOW_MARGIN = 0.15   # 网页上标黄、算作异常的分差
STOP_EVENTS = ("pass", "unknown", "cap", "error")


def load_bgr(path: Path) -> np.ndarray:
    with Image.open(path) as image:
        return np.ascontiguousarray(np.asarray(image.convert("RGB"))[..., ::-1])


def page_range(text: str | None) -> tuple[int, int]:
    if not text:
        return 1, sys.maxsize
    lo, sep, hi = text.partition("-")
    if not sep:
        return int(lo), int(lo)
    return int(lo) if lo.strip() else 1, int(hi) if hi.strip() else sys.maxsize


def frame_of(folder: Path, line: dict, box: tuple) -> np.ndarray | None:
    """整屏图优先；只有卡面条时贴回黑底。没有图返回 None。"""
    if line.get("image") and (folder / line["image"]).is_file():
        return load_bgr(folder / line["image"])
    if line.get("strip") and (folder / line["strip"]).is_file():
        return igr.from_strip(load_bgr(folder / line["strip"]), box)
    return None


def reread(folder: Path, line: dict, layout, rule, faces, box) -> list | None:
    """返回不一致的描述；没有图返回 None。"""
    bgr = frame_of(folder, line, box)
    if bgr is None:
        return None
    cards = igr.read_page(bgr, layout, faces)
    diffs = []
    for card, logged in zip(cards, line.get("cards") or []):
        for key, now in (("id", card.id), ("stars", card.stars), ("known", card.known)):
            if logged.get(key) != now:
                diffs.append(f"第 {card.slot} 张 {key}：日志 {logged.get(key)} / 重读 {now}")
    verdict = igr.judge(cards, rule)
    if line.get("verdict") and verdict.kind != line["verdict"].get("kind"):
        diffs.append(f"判定：日志 {line['verdict'].get('kind')} / 重读 {verdict.kind}")
    return diffs


def is_issue(line: dict) -> bool:
    if line["event"].startswith("doubt") or line["event"] in STOP_EVENTS or line.get("_diffs"):
        return True
    return any(not c.get("known") or c.get("margin", 1) < LOW_MARGIN for c in line.get("cards") or [])


def costume_stats(decided: list, doubts: list) -> list[dict]:
    """按服装汇总认出的卡（每页一次判定，不含重认）；另记它作为第一名出现在重认里的次数。"""
    seen = defaultdict(lambda: {"scores": [], "margins": [], "doubt": 0, "doubt_scores": []})
    for line in decided:
        for c in line.get("cards") or []:
            if c.get("known"):
                row = seen[c["id"]]
                row["name"], row["stars"] = c.get("name", ""), c.get("stars")
                row["scores"].append(c["score"])
                row["margins"].append(c["margin"])
    for line in doubts:
        for c in line.get("cards") or []:
            if not c.get("known"):
                row = seen[c["id"]]
                row.setdefault("name", c.get("name", ""))
                row.setdefault("stars", c.get("stars"))
                row["doubt"] += 1
                row["doubt_scores"].append(c["score"])
    out = []
    for cid, row in seen.items():
        scores, margins = np.array(row["scores"] or [np.nan]), np.array(row["margins"] or [np.nan])
        out.append({
            "id": cid, "name": row.get("name", ""), "stars": row.get("stars"), "n": len(row["scores"]),
            "min": float(np.nanmin(scores)) if row["scores"] else None,
            "p5": float(np.nanpercentile(scores, 5)) if row["scores"] else None,
            "median": float(np.nanmedian(scores)) if row["scores"] else None,
            "min_margin": float(np.nanmin(margins)) if row["margins"] else None,
            "doubt": row["doubt"],
            "doubt_max": max(row["doubt_scores"]) if row["doubt_scores"] else None,
        })
    out.sort(key=lambda r: (r["min"] if r["min"] is not None else -1, -r["doubt"]))
    return out


def histogram(values: list, edges: list) -> str:
    counts = np.histogram(values, bins=edges)[0] if values else [0] * (len(edges) - 1)
    return "，".join(f"{a:.2f}–{b:.2f}: {n}" for a, b, n in zip(edges, edges[1:], counts) if n)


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


def strip_view(line: dict, view: tuple, box: tuple) -> str:
    """网页上的卡面条：整屏图按 view 偏移显示，卡面条按它在整屏里的位置偏移显示。"""
    x0, y0, x1, y1 = view
    if line.get("image"):
        src, ox, oy = line["image"], x0, y0
    elif line.get("strip"):
        src, ox, oy = line["strip"], x0 - box[0], y0 - box[1]
    else:
        return ""
    src = html.escape(src)
    return (f'<a href="{src}"><div class=strip style="width:{x1 - x0}px;height:{y1 - y0}px;'
            f'background:url(\'{src}\') -{ox}px -{oy}px no-repeat"></div></a>')


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", type=Path)
    parser.add_argument("--pages", help="页范围，如 200-400、200-、-400、350")
    parser.add_argument("--only", choices=("issues", "all"), help="网页只列异常页，或列全部（默认压力试验 issues，其他 all）")
    parser.add_argument("--stats", action="store_true", help="按服装汇总分数与分差")
    parser.add_argument("--no-reread", action="store_true", help="不重读截图")
    parser.add_argument("--out", default="review.html", help="网页文件名（写在记录文件夹里）")
    args = parser.parse_args()
    folder = args.folder
    lines = [json.loads(t) for t in (folder / "pages.jsonl").read_text(encoding="utf-8").splitlines() if t.strip()]
    start = next((x for x in lines if x["event"] == "start"), None)
    if not start or "layout" not in start:
        print("pages.jsonl 没有 start 行或缺排布，无法重读")
        return 1
    layout = igr.Layout.from_attach(start["layout"])
    rule = igr.Rule.from_attach(start.get("rule") or {})
    box = tuple(start.get("strip") or layout.strip)
    lo, hi = page_range(args.pages)
    only = args.only or ("issues" if rule.stress else "all")
    events = [x for x in lines if x["event"] != "start" and lo <= x["page"] <= hi]

    # 重读
    mismatches, reread_count, shots = [], 0, Counter()
    faces = igr.bank(layout.pack)
    for line in events:
        shots.update(k for k in ("image", "strip") if line.get(k))
        if args.no_reread:
            continue
        diffs = reread(folder, line, layout, rule, faces, box)
        if diffs is None:
            continue
        reread_count += 1
        line["_diffs"] = diffs
        if diffs:
            mismatches.append((line["page"], line["event"], diffs))

    # 汇总
    counts = Counter(x["event"] if not x["event"].startswith("doubt") else "doubt" for x in events)
    decided = [x for x in events if x["event"] in ("reroll", "pass", "unknown", "cap")]
    doubts = [x for x in events if x["event"].startswith("doubt")]
    secs = [x["secs"] for x in events if x["event"] == "reroll" and "secs" in x and x["page"] > 1]
    all_cards = [c for x in decided for c in x.get("cards") or []]
    known_cards = [c for c in all_cards if c.get("known")]
    first_five = sum(1 for x in decided if (x.get("cards") or [{}])[0].get("stars") == 5)
    doubt_pages = sorted({x["page"] for x in doubts})
    doubt_then = {p: next((x["event"] for x in decided if x["page"] == p), "?") for p in doubt_pages}
    scope = f"第 {lo}–{hi if hi != sys.maxsize else '末'} 页" if args.pages else "全部页"
    summary = [
        f"运行方式 {rule.mode}；排布 {layout.pack}；{scope}：判定 {len(decided)} 页（{dict(counts)}）",
        f"有图：整屏 {shots['image']} 张、卡面条 {shots['strip']} 张；"
        + ("没重读" if args.no_reread else f"重读 {reread_count} 张，不一致 {len(mismatches)} 张"),
        f"每页间隔（重抽，去掉第 1 页）：中位 {np.median(secs):.1f} 秒，最长 {max(secs):.1f} 秒" if secs else "每页间隔：不足两页",
        f"认出的卡最低分 {min(c['score'] for c in known_cards):.3f}，最小分差 {min(c['margin'] for c in known_cards):.3f}；"
        f"没认出 {len(all_cards) - len(known_cards)} 张" if known_cards else "没有认出的卡",
        f"第 1 张是 5★：{first_five}/{len(decided)} 页",
        "卡中心（按星簇量出，量不出用标定值 " + ",".join(map(str, layout.centers)) + "）："
        + "；".join(f"{k} × {v} 页" for k, v in Counter(
            ",".join(str(c.get("cx", "?")) for c in x.get("cards") or []) for x in decided).most_common(4)),
        f"重认过 {len(doubt_pages)} 页，最终结论：" + (
            "；".join(f"{e} {n} 页" for e, n in Counter(doubt_then.values()).most_common()) if doubt_then else "无"),
    ]
    for text in summary:
        print(text)
    for page, event, diffs in mismatches[:20]:
        print(f"  不一致 第 {page} 页 {event}：{'；'.join(diffs)}")

    stats_html = ""
    if args.stats:
        rows = costume_stats(decided, doubts)
        five_known = [c for c in known_cards if c.get("stars") == 5]
        edges_s = [0.0, 0.6, 0.65, 0.7, 0.75, 0.8, 0.85, 0.9, 0.95, 1.01]
        edges_m = [0.0, 0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5, 1.01]
        dists = [
            f"5★ 认出 {len(five_known)} 张，分数分布：{histogram([c['score'] for c in five_known], edges_s)}",
            f"5★ 分差分布：{histogram([c['margin'] for c in five_known], edges_m)}",
            f"全部认出 {len(known_cards)} 张，分数分布：{histogram([c['score'] for c in known_cards], edges_s)}",
            f"重认时没认出的卡（按第一名）：" + "；".join(
                f"{r['name']} {r['doubt']} 次（最高 {r['doubt_max']:.3f}）"
                for r in sorted(rows, key=lambda r: -r["doubt"]) if r["doubt"]) if doubts else "重认：无",
        ]
        print("—— 按服装（最低分最低的 20 件）——")
        for text in dists:
            print(text)
        fmt = lambda v: "—" if v is None else f"{v:.3f}"  # noqa: E731
        for r in rows[:20]:
            print(f"  {r['stars']}★ {r['id']} {r['name']}：{r['n']} 张，最低 {fmt(r['min'])}，5% 分位 {fmt(r['p5'])}，"
                  f"中位 {fmt(r['median'])}，最小分差 {fmt(r['min_margin'])}；重认没认出 {r['doubt']} 次")
        table = "".join(
            f"<tr class='{'five' if r['stars'] == 5 else ''}'><td>{r['stars']}★</td><td>{html.escape(r['id'])}</td>"
            f"<td>{html.escape(r['name'])}</td><td>{r['n']}</td><td>{fmt(r['min'])}</td><td>{fmt(r['p5'])}</td>"
            f"<td>{fmt(r['median'])}</td><td>{fmt(r['min_margin'])}</td><td>{r['doubt'] or ''}</td>"
            f"<td>{fmt(r['doubt_max']) if r['doubt'] else ''}</td></tr>" for r in rows)
        stats_html = (
            "<h3>按服装汇总（每页一次判定，不含重认；按最低分升序）</h3><ul>"
            + "".join(f"<li>{html.escape(t)}</li>" for t in dists)
            + "</ul><table><tr><th>星</th><th>编号</th><th>服装</th><th>张数</th><th>最低分</th><th>5% 分位</th>"
              "<th>中位</th><th>最小分差</th><th>重认没认出</th><th>其中最高分</th></tr>" + table + "</table>")

    # 网页
    view = layout.strip
    x0, y0, x1, y1 = view
    shown = [x for x in events if x["event"] != "dup" and (only == "all" or is_issue(x))]
    rows_html = []
    for line in shown:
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
        cells = "".join(card_cell(c, c.get("cx") or layout.centers[c["slot"] - 1], x0, rule) for c in line.get("cards") or [])
        rows_html.append(f'<section class="{html.escape(line["event"][:6])}"><h3>{head}</h3>{strip_view(line, view, box)}'
                         f'<div class=cards style="width:{x1 - x0}px">{cells}</div></section>')
    listing = f"{'异常页' if only == 'issues' else '全部页'} {len(shown)} 行（{scope}，dup 不列）"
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
table{{border-collapse:collapse;background:#fff}} td,th{{border:1px solid #ddd;padding:2px 6px;text-align:right}}
td:nth-child(3){{text-align:left}} tr.five{{background:#fff6d8}}
</style>
<h2>无限抽抽乐核对 · {html.escape(folder.name)}</h2>
<ul>{"".join(f"<li>{html.escape(t)}</li>" for t in summary)}</ul>
{stats_html}
<p>{html.escape(listing)}。每格下方：星级 · 服装 · 第一名分数 / 领先第二名的分差。红底 = 没认出；橙框 = 分差低于 {LOW_MARGIN}；黄底 = 5★。点卡面条看原图（整屏图或卡面条）。</p>
{"".join(rows_html)}
</html>"""
    out = folder / args.out
    out.write_text(page, encoding="utf-8")
    print(f"核对网页：{out}（{listing}）")
    return 1 if mismatches else 0


if __name__ == "__main__":
    sys.exit(main())
