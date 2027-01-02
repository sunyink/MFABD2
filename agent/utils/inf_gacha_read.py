"""无限抽抽乐结果页读卡与判停（设计见 priv doc/无限抽抽乐/设计.md §2.4、§2.5、§4.4）。

不依赖 maa：识别器 recognition/inf_gacha.py 调它，tools/verify_inf_gacha_read.py 拿截图离线验证它。

- 卡位：每页先从星星行的黄色星簇量出 10 张卡的实际中心（12-06 PC 实跑：同一窗口大小下两个时段的中缝差 10 像素），
  量不出 10 簇、或有一簇偏离标定值超过 drift，就退回标定的卡中心。
- 星级：星星行里黄色像素的横向宽度（3/4/5 颗星宽度分得很开），不数星星（星距约 11 像素，单颗星模板会带进邻星）。
- 服装：脸部区灰度减均值后与全部模板做归一化相关（NCC），每张卡在标定位置上下左右各容许 pad 像素。
  模板图集由 tools/gen_inf_gacha_templates.py 从游戏原图生成，两端只差缩放与裁切。
- 认定：第一名分数 ≥ known、领先第二名 ≥ margin，且第一名在数据里的星级等于画面星级；缺一条就算没认出。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path

import numpy as np
from PIL import Image

DATA = Path(__file__).resolve().parents[1] / "data"
TABLE = DATA / "inf_gacha_costumes.json"
SCREEN = (720, 1280)
YELLOW_ROWS = 2   # 一列里至少几个黄色像素才算星星的一列
CLUSTER_GAP = 12  # 同一簇星星里黄色列的空隙上限（星距约 11 像素；卡与卡之间的空隙 ≥ 25）
CLUSTER_MIN = 15  # 一簇星星至少多宽（3★ 最窄 27），排除光效里零星的黄点
STRIP_PAD = 8     # 卡面条在读卡范围外四周多留的像素，只为看图方便


@dataclass(frozen=True)
class Layout:
    """结果页排布（1280×720 坐标），来自资源包节点 Agt_InfGacha_Layout 的 attach，PC 包整节点覆盖。"""
    pack: str                 # 模板图集名：base（模拟器）/ pc
    centers: tuple            # 10 张卡的中心 x
    face: tuple               # (dx, y, w, h)：脸部区左上 = (卡中心 + dx, y)，宽高须与图集块一致
    pad: int                  # 脸部区位置容差（像素）
    stars: tuple              # (y0, y1, half)：星星行 y0 ≤ y < y1、卡中心 ±half
    widths: tuple             # 判 3★ / 4★ / 5★ 的黄色宽度下限
    known: float              # 认定的最低分
    margin: float             # 认定时第一名要领先第二名的分差
    drift: int = 16           # 按星簇量出的卡中心最多偏离标定值多少像素，超过就不信、退回标定值

    @classmethod
    def from_attach(cls, attach: dict) -> "Layout":
        layout = cls(
            pack=str(attach["pack"]),
            centers=tuple(int(x) for x in attach["centers"]),
            face=tuple(int(v) for v in attach["face"]),
            pad=int(attach.get("pad", 3)),
            stars=tuple(int(v) for v in attach["stars"]),
            widths=tuple(int(v) for v in attach["widths"]),
            known=float(attach["known"]),
            margin=float(attach["margin"]),
            drift=int(attach.get("drift", 16)),
        )
        if len(layout.centers) != 10 or len(layout.face) != 4 or len(layout.stars) != 3 or len(layout.widths) != 3:
            raise ValueError(f"Agt_InfGacha_Layout 的 attach 不完整：{attach}")
        return layout

    @property
    def strip(self) -> tuple:
        """卡面条 (x0, y0, x1, y1)：read_page 会读到的全部像素（脸部带含 pad、星星行、卡中心 ±drift），四周再留 STRIP_PAD。
        测试方式每页只存这一块（约整屏的 40%）；贴回黑底重读与整屏逐项一致（12-07 ADB、PC 各 60 张实测）。"""
        dx, fy, fw, fh = self.face
        y0s, y1s, half = self.stars
        first, last = self.centers[0], self.centers[-1]
        x0 = min(first - half, first + dx - self.pad) - self.drift - STRIP_PAD
        x1 = max(last + half, last + dx + fw + self.pad) + self.drift + STRIP_PAD
        y0 = min(fy - self.pad, y0s) - STRIP_PAD
        y1 = max(fy + fh + self.pad, y1s) + STRIP_PAD
        return max(0, x0), max(0, y0), min(SCREEN[1], x1), min(SCREEN[0], y1)


def from_strip(strip: np.ndarray, box: tuple) -> np.ndarray:
    """卡面条贴回黑底 1280×720 整屏，供 read_page 重读。"""
    x0, y0, x1, y1 = box
    canvas = np.zeros((*SCREEN, 3), dtype=np.uint8)
    canvas[y0:y1, x0:x1] = strip
    return canvas


@dataclass(frozen=True)
class Costume:
    id: str
    grade: int
    name: str                 # 「角色 - 服装」简体，日志用


class Bank:
    """一个平台的全部脸部模板：减均值、归一化后排成矩阵（像素数 × 服装数）。"""

    def __init__(self, pack: str):
        table = json.loads(TABLE.read_text(encoding="utf-8"))
        spec = table["packs"][pack]
        self.costumes = [Costume(str(c["id"]), int(c["grade"]), f"{c['char_cn']} - {c['costume_cn']}")
                         for c in table["costumes"]]
        self.tile = (int(spec["tile"][0]), int(spec["tile"][1]))
        tw, th = self.tile
        columns = int(spec["columns"])
        with Image.open(DATA / spec["image"]) as image:
            atlas = np.asarray(image.convert("L"), dtype=np.float32)
        tiles = []
        for index in range(len(self.costumes)):
            r, c = divmod(index, columns)
            tiles.append(atlas[r * th:(r + 1) * th, c * tw:(c + 1) * tw].ravel())
        matrix = np.stack(tiles)
        matrix -= matrix.mean(axis=1, keepdims=True)
        matrix /= np.linalg.norm(matrix, axis=1, keepdims=True) + 1e-6
        self.matrix = np.ascontiguousarray(matrix.T)
        self.index = {c.id: i for i, c in enumerate(self.costumes)}


@lru_cache(maxsize=2)
def bank(pack: str) -> Bank:
    return Bank(pack)


@dataclass
class Card:
    slot: int                 # 第几张（1–10，从左到右）
    stars: int                # 画面星级；0 = 星星行没读出来
    width: int                # 黄色宽度（像素）
    id: str                   # 第一名服装编号
    name: str
    grade: int                # 第一名在数据里的星级
    score: float
    margin: float             # 第一名 − 第二名
    second: str               # 第二名服装编号
    known: bool
    cx: int = 0               # 这张卡实际用的中心 x（按星簇量出，或退回标定值）

    @property
    def doubtful(self) -> bool:
        """没认出、而且可能是 5★：要停下或重认。3★、4★ 没认出不影响判停。"""
        return not self.known and (self.stars in (0, 5) or self.grade == 5)

    def brief(self) -> dict:
        return {"slot": self.slot, "stars": self.stars, "w": self.width, "id": self.id, "name": self.name,
                "score": round(self.score, 4), "margin": round(self.margin, 4), "second": self.second, "known": self.known, "cx": self.cx}


def _yellow_columns(region: np.ndarray) -> np.ndarray:
    """星星行一段（BGR）里算作星星的列号。"""
    pixels = region.astype(np.int16)
    b, g, r = pixels[..., 0], pixels[..., 1], pixels[..., 2]
    yellow = (r >= 170) & (g >= 120) & (r - b >= 70) & (g - b >= 40)
    return np.flatnonzero(yellow.sum(axis=0) >= YELLOW_ROWS)


def locate(bgr: np.ndarray, layout: Layout) -> tuple | None:
    """从星星行的黄色星簇量 10 张卡的中心；量不出 10 簇或偏离标定值超过 drift 时返回 None。"""
    y0, y1, half = layout.stars
    lo = max(0, layout.centers[0] - half - layout.drift)
    hi = min(bgr.shape[1], layout.centers[-1] + half + layout.drift)
    columns = _yellow_columns(bgr[y0:y1, lo:hi])
    if not len(columns):
        return None
    breaks = np.flatnonzero(np.diff(columns) > CLUSTER_GAP)
    starts = np.concatenate(([columns[0]], columns[breaks + 1]))
    ends = np.concatenate((columns[breaks], [columns[-1]]))
    centers = tuple(lo + int(round((a + z) / 2)) for a, z in zip(starts, ends) if z - a + 1 >= CLUSTER_MIN)
    if len(centers) != len(layout.centers):
        return None
    if any(abs(c - e) > layout.drift for c, e in zip(centers, layout.centers)):
        return None
    return centers


def star_level(bgr: np.ndarray, cx: int, layout: Layout) -> tuple[int, int]:
    y0, y1, half = layout.stars
    columns = _yellow_columns(bgr[y0:y1, cx - half:cx + half])
    if not len(columns):
        return 0, 0
    width = int(columns[-1] - columns[0] + 1)
    level = 0
    for stars, low in zip((3, 4, 5), layout.widths):
        if width >= low:
            level = stars
    return level, width


def read_page(bgr: np.ndarray, layout: Layout, faces: Bank) -> list[Card]:
    """读一页结果（720p BGR 整屏）。画面尺寸不对时抛 ValueError。"""
    if bgr.ndim != 3 or bgr.shape[:2] != SCREEN:
        raise ValueError(f"画面尺寸 {bgr.shape[:2]} 不是 720×1280")
    dx, fy, fw, fh = layout.face
    if (fw, fh) != faces.tile:
        raise ValueError(f"脸部区 {fw}×{fh} 与模板图集 {layout.pack} 的块 {faces.tile} 不一致")
    centers = locate(bgr, layout) or layout.centers
    pad = layout.pad
    band = bgr[fy - pad:fy + fh + pad].astype(np.float32)
    gray = band[..., 2] * 0.299 + band[..., 1] * 0.587 + band[..., 0] * 0.114
    windows = []
    for cx in centers:
        x0 = cx + dx - pad
        patch = gray[:, x0:x0 + fw + 2 * pad]
        windows.append(np.lib.stride_tricks.sliding_window_view(patch, (fh, fw)).reshape(-1, fh * fw))
    shifts = windows[0].shape[0]
    stacked = np.concatenate(windows)
    stacked = stacked - stacked.mean(axis=1, keepdims=True)
    stacked /= np.linalg.norm(stacked, axis=1, keepdims=True) + 1e-6
    scores = (stacked @ faces.matrix).reshape(len(centers), shifts, -1).max(axis=1)

    cards = []
    for slot, (cx, row) in enumerate(zip(centers, scores), start=1):
        top2 = np.argpartition(row, -2)[-2:]
        top2 = top2[np.argsort(row[top2])[::-1]]
        best, runner = faces.costumes[top2[0]], faces.costumes[top2[1]]
        stars, width = star_level(bgr, cx, layout)
        score, margin = float(row[top2[0]]), float(row[top2[0]] - row[top2[1]])
        known = stars > 0 and best.grade == stars and score >= layout.known and margin >= layout.margin
        cards.append(Card(slot, stars, width, best.id, best.name, best.grade, score, margin, runner.id, known, cx))
    return cards


MODES = ("normal", "record", "stress")


def _ids(value) -> frozenset:
    """服装编号：列表，或逗号 / 顿号 / 空白分隔的文本（interface 输入框给的是文本）。"""
    if isinstance(value, str):
        value = value.replace("，", ",").replace("、", ",").replace(";", ",").replace(" ", ",").split(",")
    return frozenset(str(x).strip() for x in value or () if str(x).strip())


@dataclass(frozen=True)
class Rule:
    """判停条件（设计 §4.4），来自资源包节点 Agt_InfGacha_Rule 的 attach。阈值写 0 表示不用这一条。"""
    must: frozenset           # 必出
    want: frozenset           # 想要（含必出）
    total: int                # A：本次十连 5★ 总数 ≥ A
    must_count: int           # B：必出张数 M ≥ B
    want_count: int           # C：想要张数 W ≥ C（W 含必出）
    pair: tuple               # (D, E)：M ≥ D 且 W ≥ E
    mode: str                 # normal 正常；record 试跑留档；stress 压力试验（从不判停）。后两种每页留图
    max_pages: int            # 最多读几页结果（含第一页），到了就停；0 不限

    @classmethod
    def from_attach(cls, attach: dict) -> "Rule":
        """必出 / 想要两种写法并存：界面「④ 卡池」逐件选择写 pick_<服装编号> = must / want（一件一个键，attach 按键合并）；
        must / want 两个键直接给编号列表或逗号分隔的文本（离线验证与手改节点用）。"""
        picks = {key[len("pick_"):]: str(value) for key, value in attach.items() if key.startswith("pick_")}
        must = _ids(attach.get("must")) | {cid for cid, value in picks.items() if value == "must"}
        mode = str(attach.get("mode") or "normal")
        if mode not in MODES:
            raise ValueError(f"运行方式 {mode!r} 不认识，应为 {MODES}")
        return cls(
            must=must,
            want=must | _ids(attach.get("want")) | {cid for cid, value in picks.items() if value == "want"},
            total=int(attach.get("five_star_total") or 0),
            must_count=int(attach.get("must_count") or 0),
            want_count=int(attach.get("want_count") or 0),
            pair=(int(attach.get("pair_must") or 0), int(attach.get("pair_want") or 0)),
            mode=mode,
            max_pages=int(attach.get("max_pages") or 0),
        )

    @property
    def stress(self) -> bool:
        return self.mode == "stress"

    @property
    def record(self) -> bool:
        """测试方式（试跑留档、压力试验）：每页存卡面条，每次重认存整屏图。正常方式只存停下那页。"""
        return self.mode in ("record", "stress")

    @property
    def empty(self) -> bool:
        return not (self.total or self.must_count or self.want_count or any(self.pair))


@dataclass
class Verdict:
    kind: str                 # pass（达标）/ unknown（有疑似 5★ 没认出）/ reroll（认全了、没达标）
    reason: str
    five: int                 # 5★ 张数
    must: int                 # M
    want: int                 # W

    def brief(self) -> dict:
        return {"kind": self.kind, "reason": self.reason, "five": self.five, "M": self.must, "W": self.want}


def judge(cards: list[Card], rule: Rule) -> Verdict:
    doubtful = [c.slot for c in cards if c.doubtful]
    fives = [c for c in cards if c.known and c.stars == 5]
    m = sum(c.id in rule.must for c in fives)
    w = sum(c.id in rule.want for c in fives)
    if doubtful:
        return Verdict("unknown", "没认出的卡位 " + ",".join(map(str, doubtful)), len(fives), m, w)
    if rule.stress:
        return Verdict("reroll", "压力试验", len(fives), m, w)
    if rule.empty:
        return Verdict("unknown", "没有设置任何停止条件", len(fives), m, w)
    hits = []
    if rule.total and len(fives) >= rule.total:
        hits.append(f"5★ {len(fives)} ≥ {rule.total}")
    if rule.must_count and m >= rule.must_count:
        hits.append(f"必出 {m} ≥ {rule.must_count}")
    if rule.want_count and w >= rule.want_count:
        hits.append(f"想要 {w} ≥ {rule.want_count}")
    d, e = rule.pair
    if (d or e) and m >= d and w >= e:
        hits.append(f"必出 {m} ≥ {d} 且想要 {w} ≥ {e}")
    if hits:
        return Verdict("pass", "；".join(hits), len(fives), m, w)
    return Verdict("reroll", "未达标", len(fives), m, w)
