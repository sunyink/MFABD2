"""无限抽抽乐判停：InfGachaJudge（设计见 priv doc/无限抽抽乐/设计.md §4.4、§4.5）。

结果页上五个节点各挂一次本识别器，参数 verdict 不同（InfGacha.json，前面的先认）：

    InfGacha_Judge     pass    达标 → 停下交用户手动购买（不等按钮）
    InfGacha_Recheck   doubt   疑似 5★ 没认出 → 隔 0.4 秒重认，每页最多 2 次
    InfGacha_Unknown   unknown 重认后仍没认出 → 停下留图；压力试验不停
    InfGacha_PageCap   cap     读满设定的页数 → 停下
    InfGacha_Reroll    reroll  认全了、没达标 → 点「再抽一次」；压力试验下没认出也抽

读卡本身在 utils/inf_gacha_read.py。同一帧只读一次（按任务号与整帧摘要缓存）。
读卡出错（模板缺失、画面尺寸不对、配置不全）一律当作没认出：先重认、再停下，不会带着错误一直重抽。
命中与否只看判定；命中后的记录与存图出错只记日志，不改变命中与否。

记录（每次任务一个文件夹 debug/inf_gacha/<开始时刻>/）。三种方式都每页记一行。
留图（_Setup.shots）：测试方式（试跑留档、压力试验）留，正常方式不留；在 VS Code 插件里跑时正常方式也留，供调试
（插件拉起 Agent 时注入 PI_CLIENT_NAME=VsCode，MFAA 等客户端不是这个值）：
    pages.jsonl         开头一行 start（排布、条件、运行方式、客户端、留不留图、卡面条范围），之后每次判定一行：
                        reroll / doubt / pass / unknown / cap / error，带页号、10 个卡位、与上一页的间隔；
                        「再抽一次」点击被吞、同一页 5 秒内再命中记一行 dup
    pNNNN_<事件>.png    整屏无损图：停在「认不出」或出错时一定存；留图时达标、读满停下与每次重认也存
    strips/             留图时每页的卡面条（读卡用到的那一横条，无损，约整屏的 40%），贴回黑底能原样重读
    crops/              停在「认不出」时的卡位裁图
另把精简行（页号、判定、5★、最低分与分差、图名）追加到 debug/custom.log.inf_gacha.jsonl.log（超过 2 MB 换新），
MFAA 导出日志包时一并收走；完整的 10 个卡位只在 pages.jsonl。
事后核对：tools/verify_inf_gacha_run.py <文件夹> 重读每张图对日志，出一张核对网页。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import time

import numpy as np
from PIL import Image

from maa.agent.agent_server import AgentServer
from maa.context import Context
from maa.custom_recognition import CustomRecognition

from utils import inf_gacha_read as igr
from utils import mfaalog

LAYOUT_NODE = "Agt_InfGacha_Layout"
RULE_NODE = "Agt_InfGacha_Rule"
DEBUG = Path(__file__).resolve().parents[2] / "debug"
RUNS = DEBUG / "inf_gacha"
TRAIL_NAME = "custom.log.inf_gacha.jsonl.log"
TRAIL_MAX_BYTES = 2_000_000
SAME_PAGE_SECONDS = 5.0     # 「再抽一次」点击被吞后同一页再命中，不算新的一页
STRESS_REPORT_EVERY = 100   # 压力试验：每多少页在界面上报一次
PNG_LEVEL = 3               # 整屏图与卡面条的压缩级别：无损，级别低一点省时间
VSCODE_CLIENT = "VsCode"    # VS Code 插件（Maa Pipeline Support）注入的 PI_CLIENT_NAME，直接启动与 debugpy 调试都注入


@dataclass(frozen=True)
class _Setup:
    layout: igr.Layout
    rule: igr.Rule
    faces: igr.Bank
    shots: bool                 # 留图：测试方式，或在 VS Code 插件里跑


@dataclass
class _Task:
    """一次任务内的状态（按 task_id 分桶，换任务即丢）。setup 为 None 时 error 写着原因。"""
    folder: Path
    setup: _Setup | None = None
    error: str = ""
    pages: int = 0              # 已经判过、点了再抽一次的页数；当前页号 = pages + 1
    doubts: int = 0             # 当前页重认了几次
    last_ids: tuple = ()
    last_at: float = 0.0
    page_started: float = field(default_factory=time.monotonic)
    tally: dict = field(default_factory=dict)


@dataclass
class _Reading:
    cards: list
    verdict: igr.Verdict


_TASK: dict = {"id": None, "state": None}
_FRAME: dict = {"key": None, "reading": None}


def _task(context: Context, task_id: int) -> _Task:
    if _TASK["id"] != task_id:
        state = _Task(folder=RUNS / datetime.now().strftime("%Y%m%d-%H%M%S"))
        client = os.environ.get("PI_CLIENT_NAME", "").strip()
        start: dict = {"client": client}
        try:
            layout_attach = _attach(context, LAYOUT_NODE)
            rule_attach = _attach(context, RULE_NODE)
            start.update(layout=layout_attach, rule=rule_attach)
            layout = igr.Layout.from_attach(layout_attach)
            rule = igr.Rule.from_attach(rule_attach)
            shots = rule.record or client == VSCODE_CLIENT
            state.setup = _Setup(layout, rule, igr.bank(layout.pack), shots)
            start.update(shots=shots, strip=list(layout.strip))
            unknown = sorted(rule.want - set(state.setup.faces.index))
            if unknown:
                mfaalog.warning(f"[InfGacha] 必出 / 想要里有服装表里没有的编号，按不要处理：{', '.join(unknown)}")
            mfaalog.info(f"[InfGacha] {_describe(rule, shots)}；必出 {len(rule.must)} 件、想要（含必出）{len(rule.want)} 件")
            mfaalog.info(f"[InfGacha] 本次记录在 debug/inf_gacha/{state.folder.name}/")
        except Exception as exc:
            state.error = f"读卡配置或模板加载失败：{exc!r}"
            mfaalog.error(f"[InfGacha] {state.error}")
        _TASK.update(id=task_id, state=state)
        _log(state, "start", **start, error=state.error or None)
    return _TASK["state"]


def _attach(context: Context, node: str) -> dict:
    obj = context.get_node_object(node)
    if obj is None:
        raise ValueError(f"缺节点 {node}")
    return dict(getattr(obj, "attach", None) or {})


def _describe(rule: igr.Rule, shots: bool) -> str:
    mode = {"normal": "正常", "record": "试跑留档（每页留图）", "stress": "压力试验（不判停，每页留图）"}[rule.mode]
    parts = []
    if rule.total:
        parts.append(f"5★≥{rule.total}")
    if rule.must_count:
        parts.append(f"必出≥{rule.must_count}")
    if rule.want_count:
        parts.append(f"想要≥{rule.want_count}")
    if any(rule.pair):
        parts.append(f"必出≥{rule.pair[0]}且想要≥{rule.pair[1]}")
    cond = "，".join(parts) + " 任一即停" if parts else "没有设置停止条件"
    cap = f"；最多读 {rule.max_pages} 页" if rule.max_pages else ""
    debug = "；在 VS Code 里跑，正常方式也每页留图" if shots and not rule.record else ""
    return f"{mode}：{cond}{cap}{debug}"


def _read(state: _Task, task_id: int, bgr: np.ndarray) -> _Reading | None:
    """同一帧只读一次；出错返回 None。
    摘要取整帧（约 1.4 ms，读卡约 33 ms）：只取抽样点的话，变化落在抽样点之间的新画面会沿用上一帧的读数。"""
    key = (task_id, bgr.shape, hash(bgr.tobytes()))
    if _FRAME["key"] == key:
        return _FRAME["reading"]
    reading = None
    setup = state.setup
    if setup is not None and not state.error:
        try:
            cards = igr.read_page(bgr, setup.layout, setup.faces)
            reading = _Reading(cards, igr.judge(cards, setup.rule))
        except Exception as exc:
            state.error = f"读卡失败：{exc!r}"
            mfaalog.error(f"[InfGacha] {state.error}")
    _FRAME.update(key=key, reading=reading)
    return reading


@AgentServer.custom_recognition("InfGachaJudge")
class InfGachaJudge(CustomRecognition):
    def analyze(self, context: Context, argv: CustomRecognition.AnalyzeArg) -> CustomRecognition.AnalyzeResult:
        want = ""
        state = None
        try:
            raw = argv.custom_recognition_param
            want = (raw if isinstance(raw, dict) else json.loads(str(raw) or "{}")).get("verdict", "")
            if want not in _ON_HIT:
                mfaalog.error(f"[InfGacha] 节点 {argv.node_name} 的 verdict 参数不认识：{want!r}")
                return CustomRecognition.AnalyzeResult(box=None, detail={"error": f"verdict {want!r}"})
            task_id = argv.task_detail.task_id
            state = _task(context, task_id)
            reading = _read(state, task_id, argv.image)
            setup = state.setup
            if reading is None or setup is None:
                hit = want in ("doubt", "unknown")
                if hit and want == "unknown":
                    _quietly(want, _stop_error, state, argv.image, state.error)
                return _result(hit, setup, None, {"verdict": "error", "error": state.error})
            hit = _hit(want, state, setup.rule, reading.verdict.kind)
            if hit:
                _quietly(want, _ON_HIT[want], state, setup, argv.image, reading)
            return _result(hit, setup, reading, reading.verdict.brief())
        except Exception as exc:
            # 判定本身出错也按「认不出」收场：重认两次后停下留图，不能让五路全不命中、卡到超时再离开重进地循环
            mfaalog.error(f"[InfGacha] 判停异常（{want}）：{exc!r}")
            hit = want in ("doubt", "unknown")
            if hit and want == "unknown" and state is not None:
                _quietly(want, _stop_error, state, argv.image, f"判停异常：{exc!r}")
            return CustomRecognition.AnalyzeResult(box=(0, 0, 1, 1) if hit else None, detail={"error": repr(exc)})


def _hit(want: str, state: _Task, rule: igr.Rule, kind: str) -> bool:
    """五路各自命中的条件（见文件头）。压力试验下认不出也照抽。"""
    go_on = kind == "reroll" or (rule.stress and kind == "unknown")
    capped = bool(rule.max_pages) and state.pages + 1 >= rule.max_pages
    if want == "pass":
        return kind == "pass"
    if want == "doubt":
        return kind == "unknown"
    if want == "unknown":
        return kind == "unknown" and not rule.stress
    if want == "cap":
        return go_on and capped
    return go_on and not capped     # reroll


def _quietly(want: str, record, *args) -> None:
    """命中后的记录与存图：出错只记日志。命中与否已经定了，记录失败不能把它改掉——
    否则「重抽」那一路记录出错时五路全不命中，会超时、离开、重进地循环。"""
    try:
        record(*args)
    except Exception as exc:
        mfaalog.error(f"[InfGacha] 记录失败（{want}），不影响判停：{exc!r}")


def _result(hit: bool, setup: _Setup | None, reading: _Reading | None, detail: dict) -> CustomRecognition.AnalyzeResult:
    if reading is not None:
        detail = dict(detail, cards=[f"{c.stars}★{c.id} {c.score:.2f}/{c.margin:.2f}{'' if c.known else '?'}"
                                     for c in reading.cards])
    box = None
    if hit:
        if setup is not None:
            layout = setup.layout
            x0, y0 = layout.centers[0] - 40, layout.face[1]
            box = (x0, y0, layout.centers[-1] + 40 - x0, layout.stars[1] - y0)
        else:
            box = (0, 0, 1, 1)
    return CustomRecognition.AnalyzeResult(box=box, detail=detail)


# ---------- 各路命中时的记录 ----------

def _names(rule: igr.Rule, cards: list) -> str:
    parts = []
    for c in cards:
        if c.known and c.stars == 5:
            tag = "（必出）" if c.id in rule.must else "（想要）" if c.id in rule.want else ""
            parts.append(f"{c.name}{tag}")
    return "、".join(parts) or "无"


def _next_page(state: _Task, setup: _Setup, bgr: np.ndarray, reading: _Reading) -> None:
    ids = tuple(c.id for c in reading.cards)
    now = time.monotonic()
    if ids == state.last_ids and now - state.last_at < SAME_PAGE_SECONDS:
        # 「再抽一次」点击被吞，同一页又命中：不算新的一页，只记一笔
        _log(state, "dup", page=state.pages, secs=round(now - state.last_at, 2))
        return
    state.last_ids, state.last_at = ids, now
    rule = setup.rule
    page = state.pages + 1
    try:
        if rule.stress:
            for c in reading.cards:
                if c.known and c.stars == 5:
                    state.tally[c.id] = state.tally.get(c.id, 0) + 1
        _page_event(state, setup, bgr, reading, "reroll", shot="strip" if setup.shots else "")
    finally:
        # 页数管着「读满就停」：记录出错也要翻页
        state.pages, state.doubts, state.page_started = page, 0, now
    if rule.stress:
        if page % STRESS_REPORT_EVERY == 0:
            mfaalog.info(f"[InfGacha] 压力试验已 {page} 页，累计 5★ {sum(state.tally.values())} 张、{len(state.tally)} 种")
    else:
        mfaalog.info(f"[InfGacha] 第 {page} 页：5★ {reading.verdict.five} 张（{_names(rule, reading.cards)}），未达标，再抽一次")


def _doubt(state: _Task, setup: _Setup, bgr: np.ndarray, reading: _Reading) -> None:
    state.doubts += 1
    _page_event(state, setup, bgr, reading, f"doubt{state.doubts}", shot="screen" if setup.shots else "")


def _stop_pass(state: _Task, setup: _Setup, bgr: np.ndarray, reading: _Reading) -> None:
    _stop(state, bgr, "pass", reading, shot=setup.shots)
    mfaalog.info(f"[InfGacha] 达标（{reading.verdict.reason}），第 {state.pages + 1} 页。5★：{_names(setup.rule, reading.cards)}")
    mfaalog.info("[InfGacha] 已停在结果页，请自己确认结果、手动购买")


def _stop_cap(state: _Task, setup: _Setup, bgr: np.ndarray, reading: _Reading) -> None:
    _stop(state, bgr, "cap", reading, shot=setup.shots)
    mfaalog.info(f"[InfGacha] 已读满 {setup.rule.max_pages} 页，停在结果页。这一页 5★：{_names(setup.rule, reading.cards)}")


def _stop_error(state: _Task, bgr: np.ndarray, error: str) -> None:
    _stop(state, bgr, "error", None, error=error)
    mfaalog.error(f"[InfGacha] 停下：{error}")


def _stop_unknown(state: _Task, setup: _Setup, bgr: np.ndarray, reading: _Reading) -> None:
    doubtful = [c for c in reading.cards if c.doubtful]
    crops = [_save_crop(bgr, setup.layout, c, state, "unknown") for c in doubtful]
    _stop(state, bgr, "unknown", reading, crops=crops or None)
    if reading.verdict.reason == "没有设置任何停止条件":
        mfaalog.error("[InfGacha] 没有设置任何停止条件，不重抽。请先设置停止条件")
        return
    detail = "；".join(f"第 {c.slot} 张 {c.stars or '?'}★ 最像 {c.name}（{c.score:.2f}，领先 {c.margin:.2f}）" for c in doubtful)
    mfaalog.warning(f"[InfGacha] 有疑似 5★ 没认出，停在结果页、不重抽：{detail}")
    mfaalog.warning(f"[InfGacha] 截图在 debug/inf_gacha/{state.folder.name}/，可能是新服装：重拆素材、重出模板即可")


# 各路命中后的记录，参数都是 (state, setup, bgr, reading)
_ON_HIT = {
    "pass": _stop_pass,
    "doubt": _doubt,
    "unknown": _stop_unknown,
    "cap": _stop_cap,
    "reroll": _next_page,
}


def _stop(state: _Task, bgr: np.ndarray, event: str, reading: _Reading | None, *, shot: bool = True, **fields) -> None:
    """停下记一行。认不出、出错一定存整屏图；达标、读满只在留图时存（shot）。"""
    image = _save_screen(bgr, state, event) if shot else ""
    extra = {"cards": [c.brief() for c in reading.cards], "verdict": reading.verdict.brief()} if reading else {}
    _log(state, event, image=image or None, **extra, **fields)


def _page_event(state: _Task, setup: _Setup, bgr: np.ndarray, reading: _Reading, event: str, *, shot: str) -> None:
    """shot：screen 存整屏图，strip 存卡面条，空串不存图。"""
    image = _save_screen(bgr, state, event) if shot == "screen" else ""
    strip = _save_strip(bgr, setup.layout, state, event) if shot == "strip" else ""
    _log(state, event, image=image or None, strip=strip or None, secs=round(time.monotonic() - state.page_started, 2),
         verdict=reading.verdict.brief(), cards=[c.brief() for c in reading.cards])


def _save_screen(bgr: np.ndarray, state: _Task, event: str) -> str:
    try:
        state.folder.mkdir(parents=True, exist_ok=True)
        path = state.folder / f"p{state.pages + 1:04d}_{event}.png"
        Image.fromarray(np.ascontiguousarray(bgr[..., ::-1])).save(path, compress_level=PNG_LEVEL)
        return path.name
    except Exception as exc:
        mfaalog.debug(f"[InfGacha] 截图保存失败: {exc!r}")
        return ""


def _save_strip(bgr: np.ndarray, layout: igr.Layout, state: _Task, event: str) -> str:
    """卡面条：读卡用到的那一横条（范围见 Layout.strip，start 行里也记着），贴回黑底能原样重读。"""
    try:
        x0, y0, x1, y1 = layout.strip
        folder = state.folder / "strips"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"p{state.pages + 1:04d}_{event}.png"
        Image.fromarray(np.ascontiguousarray(bgr[y0:y1, x0:x1, ::-1])).save(path, compress_level=PNG_LEVEL)
        return f"strips/{path.name}"
    except Exception as exc:
        mfaalog.debug(f"[InfGacha] 卡面条保存失败: {exc!r}")
        return ""


def _save_crop(bgr: np.ndarray, layout: igr.Layout, card: igr.Card, state: _Task, tag: str) -> str:
    """一张卡从脸部区上方到星级行下方。"""
    try:
        cx = card.cx or layout.centers[card.slot - 1]
        y0, y1 = max(0, layout.face[1] - 30), min(bgr.shape[0], layout.stars[1] + 8)
        crop = bgr[y0:y1, max(0, cx - 48):cx + 48, ::-1]
        folder = state.folder / "crops"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"p{state.pages + 1:04d}_{tag}_s{card.slot}.png"
        Image.fromarray(np.ascontiguousarray(crop)).save(path)
        return f"crops/{path.name}"
    except Exception as exc:
        mfaalog.debug(f"[InfGacha] 裁图保存失败: {exc!r}")
        return ""


def _trail_line(line: dict) -> dict:
    """留痕的精简行（一行约 300 字节，4 MB 装得下上万页）：5★、没认出的卡、最低分与分差、图名。
    start 行原样保留（排布与条件）；完整的 10 个卡位只在 pages.jsonl。"""
    if line["event"] == "start":
        return line
    out = {k: line[k] for k in ("at", "page", "event", "secs", "verdict", "image", "strip", "crops", "error") if k in line}
    cards = line.get("cards") or []
    known = [c for c in cards if c.get("known")]
    five = [f"{c['slot']}:{c['id']} {c['score']:.2f}/{c['margin']:.2f}" for c in known if c.get("stars") == 5]
    bad = [f"{c['slot']}:{c.get('stars') or '?'}★{c['id']} {c['score']:.2f}/{c['margin']:.2f}" for c in cards if not c.get("known")]
    if five:
        out["five"] = five
    if bad:
        out["bad"] = bad
    if known:
        out["low"] = [round(min(c["score"] for c in known), 3), round(min(c["margin"] for c in known), 3)]
    return out


def _log(state: _Task, event: str, **fields) -> None:
    """写本次文件夹的 pages.jsonl（完整行），并把精简行追加到 custom.log 留痕；写不成只记 debug，不影响判停。
    fields 里给 page 时覆盖默认页号（当前页 = pages + 1）。"""
    line = {"at": datetime.now().isoformat(timespec="milliseconds"), "page": state.pages + 1, "event": event}
    line.update({k: v for k, v in fields.items() if v is not None})
    text = json.dumps(line, ensure_ascii=False) + "\n"
    try:
        state.folder.mkdir(parents=True, exist_ok=True)
        with (state.folder / "pages.jsonl").open("a", encoding="utf-8") as f:
            f.write(text)
    except Exception as exc:
        mfaalog.debug(f"[InfGacha] 记录写入失败: {exc!r}")
    try:
        DEBUG.mkdir(parents=True, exist_ok=True)
        target = DEBUG / TRAIL_NAME
        if target.exists() and target.stat().st_size > TRAIL_MAX_BYTES:
            target.replace(target.with_name(TRAIL_NAME.replace(".jsonl.log", ".prev.jsonl.log")))
        with target.open("a", encoding="utf-8") as f:
            f.write(json.dumps(dict(_trail_line(line), run=state.folder.name), ensure_ascii=False) + "\n")
    except Exception as exc:
        mfaalog.debug(f"[InfGacha] 留痕写入失败: {exc!r}")

