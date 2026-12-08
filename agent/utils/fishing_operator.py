"""钓鱼小游戏的截图操作器：取帧、认画面、预判、出手在同一个循环里，管判定条出现到消失这一段。

只依赖 numpy，不碰 maa。取帧、点击、时钟都从 io 进来，所以能离线拿模拟器整局跑（tools/test_fishing_operator.py）。

时间一律用「观测时钟」：一帧画面的时刻取它返回的那一刻。画面比真实晚多少、点击多久生效分不开，
只用两者之和 delay —— 想让一击在观测时钟的 T 落下，就在 T - delay 提交；每次命中，判定字出现那一帧
游标停住的位置对应的时刻减去提交时刻，就是一次 delay 的实测。

量得到的都现量：游标速度、蓝区两条边的收缩速度只用本回合最近几帧，量不出来才沿用上一个量到的值；
当常量用的只有游标的两个折返端点。

io 要提供：now() 秒、sleep_until(t)、grab() -> (图或 None, 请求时刻, 返回时刻)、
tap(pos=None) -> (提交时刻, 完成时刻, 成没成)、stopping() -> bool、trail(dict)、sample(图, 原因, 附注=None)。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

DEFAULTS = {
    # 位置（1280×720）。这里是 PC 上量的约数，各端的实测值由节点覆盖
    "band": [482, 618, 371, 26],     # 色区带 x, y, 宽, 高
    "turn": [510, 821],              # 游标折返的两端
    "ring": [446, 611, 0, 39],       # 倒计时圆圈：圆心 x, y，取样环带的内、外半径（内半径 0 就是整个圆）
    "text": [560, 528, 160, 36],     # 判定字区 x, y, 宽, 高
    # 颜色，HSV 按 OpenCV 尺度（H 0–180）；一种颜色可以给几段范围。
    # 蓝、黄取自 base 的 Rec_FishMinigame_*_Clr 节点；游标、圆圈的亮绿是 PC 无损截图上量的；
    # 圆圈的红（剩 3 秒起）是安卓录像上量的（H 175、S 140–160、V 170–255）；其余是占位，要拿实机截图定
    "colors": {
        "cursor": [[0, 0, 225], [180, 60, 255]],
        "blue": [[95, 130, 250], [115, 255, 255]],
        "yellow": [[15, 40, 250], [35, 255, 255]],
        "ink": [[0, 0, 0], [180, 255, 45]],
        "gray": [[0, 0, 110], [180, 40, 200]],
        "teeth": [[[0, 150, 150], [8, 255, 255]], [[172, 150, 150], [180, 255, 255]]],
        "ring": [[[70, 150, 150], [80, 255, 255]], [[170, 100, 150], [180, 255, 255]], [[0, 100, 150], [5, 255, 255]]],
        "text_white": [[0, 0, 215], [180, 40, 255]],
        "text_orange": [[8, 120, 220], [22, 255, 255]],
        "text_red": [[[0, 140, 180], [7, 255, 255]], [[173, 140, 180], [180, 255, 255]]],
        "text_violet": [[116, 90, 200], [135, 255, 255]],
    },
    "cursor_rows": 0.9,              # 一列里这么大比例的行是白的才算游标（条里的白色装饰没这么高）
    "zone_rows": 0.3,                # 一列里这么大比例的行是蓝才算蓝区（蓝区带斜纹）
    "solid_rows": 0.7,               # 黄区、墨团、牙口：整列差不多都是该色
    "cursor_width": [1, 14],         # 720p 下游标只有一两个像素宽
    "cursor_halo": 6,                # 游标两侧这么宽的光晕里色区认不准：不算断口，这里的边缘也不拿来量（安卓上要 12）
    "zone_gap": 6,                   # 同色两段之间没被挡住的过渡列不超过这么多，就接成一段
    "zone_min": 6,
    "ring_share": 0.03,              # 圆圈里这么大比例是它的亮绿（或红）就算在：数字一直在，亮的那段环随时间变短
    "text_white": 0.012,             # 字区里白色至少占这么多才去分是什么字
    "text_glow": 0.003,              # 字的光晕色至少占这么多
    "text_plain": 0.03,              # 只有白、没有光晕：白色占到这么多算 MISS
    "unknown_dist": 60,              # 一列的平均颜色离条槽底色这么远、又不是任何认得的东西，算不明
    "unknown_min": 8,                # 不明的列连成这么宽才算数
    # 运动模型
    "fit_window": 0.6,               # 速度与边缘只用本回合最近这么多秒里的帧
    "fit_frames": 12,                # 且最多这么多帧（取帧快的端一样看满这段时间；每帧 0.17 秒的端是 4 帧）
    "cursor_noise": 4.0,             # 单帧游标位置的不确定量 px 的起步值；之后按实际残差更新
    "pixel_err": 2.0,
    "carry_err": 0.15,               # 沿用上一个速度、又没有近几回合的变动量可参考时，按速度的这个比例算误差
    "track_tol": 12.0,               # 游标离模型这么多像素以内算跟上了
    "still_time": 0.09,              # 游标在同一个位置待满这么久才算停着（更短的多半是同一帧画面被取了两次）
    "fail_lag": 0.1,                 # 蓝区收没后这么久出 FAIL
    # 时序
    "tap_lag": 0.06,                 # delay 起步值里的点击耗时
    "delay_range": [0.0, 0.8],
    "delay_keep": 9,                 # delay 与它的抖动用最近这么多次命中来算（太少的话抖动估不稳）
    "delay_warm": 3,                 # 实测不到这么多次算冷启动：只打蓝区正中
    "delay_trust": 0.04,             # 反推落点时刻时模型自己可能差这么多秒以上，这次就不当 delay 的实测
    "cold_after": 3,                 # 连着这么多个回合因为余量留不出而没出手，下一击退回冷启动重新量；0 表示不退
    "act_lead": 0.005,               # 算完到真正提交之间留的一点时间
    "commit_slack": 0.01,            # 离提交还剩「取一帧的时间 + 这么多」以上就再看一眼
    "hit_pause": 0.5,                # 命中后停顿的起步值；之后取量到的最小值
    "text_wait": 3.0,                # 等判定字等到「预计落点 + 这么多倍 delay 抖动 + 字的停留 + 一帧」
    "text_for": 0.17,                # 判定字停留多久（PC 录像里 HIT、CRITICAL 都是 0.15–0.17 秒）
    # 出手
    "margin": 2.0,                   # 误差余量 = 预计落点可能偏的像素 × 这个倍数
    "k": 1.0,                        # 黄区比蓝区晚到不超过 k 个回合周期就等黄区
    "cycle_guess": 1.0,              # 回合周期没量到之前的值（秒）
    "cycle_keep": 5,
    "touch_gap": 2,                  # 黄区与蓝区相距这么多像素以内算连着
    "horizon": 4.0,                  # 蓝区不收、回合没有期限时最多往后找这么久
    "watch": False,                  # 只看不点
    "keep_taps": False,              # 把每一击出手前的那帧与出结果的那帧交给 io.sample 留着（画调试图用）
    # 结束
    "bar_wait": 4.0,                 # 开局等圆圈出现的上限
    "end_frames": 2,                 # 圆圈连续这么多帧不见算判定条消失
    "blind_seconds": 3.0,            # 连续这么久取不到图就放弃
    "max_seconds": 40.0,
    "return_limit": 2,               # 同一条鱼最多从收场链回来这么多次
    "sample_gap": 0.5,               # 同一种原因的样本最少隔这么久存一张
}


def _hsv(bgr):
    b, g, r = (bgr[..., i].astype(np.float32) for i in range(3))
    v = np.maximum(np.maximum(b, g), r)
    diff = v - np.minimum(np.minimum(b, g), r)
    safe = np.maximum(diff, 1.0)
    s = np.where(v > 0, diff * 255.0 / np.maximum(v, 1.0), 0.0)
    h = np.where(v == r, (g - b) / safe, np.where(v == g, 2.0 + (b - r) / safe, 4.0 + (r - g) / safe)) * 30.0
    h = np.where(diff > 0, np.where(h < 0, h + 180.0, h), 0.0)
    return h, s, v


def _inside(hsv, spec):
    h, s, v = hsv
    if not isinstance(spec[0][0], (int, float)):          # 几段范围取并集
        out = _inside(hsv, spec[0])
        for one in spec[1:]:
            out = out | _inside(hsv, one)
        return out
    lo, hi = spec
    return (h >= lo[0]) & (h <= hi[0]) & (s >= lo[1]) & (s <= hi[1]) & (v >= lo[2]) & (v <= hi[2])


def _runs(cols):
    edges = np.flatnonzero(np.diff(np.concatenate(([0], cols.astype(np.int8), [0]))))
    return list(zip(edges[::2].tolist(), edges[1::2].tolist()))


def _zone(cols, bridge, gap, min_width):
    """把被游标、墨团（或黄区）隔开的同色段接成一段，取含该色最多的那段。交界处允许有几列过渡色。"""
    merged = []
    for a, b in _runs(cols):
        if merged and int((~bridge[merged[-1][1]:a]).sum()) <= gap:
            merged[-1][1] = b
        else:
            merged.append([a, b])
    if not merged:
        return None
    best = max(merged, key=lambda r: int(cols[r[0]:r[1]].sum()))
    return (best[0], best[1]) if best[1] - best[0] >= min_width else None


class Look:
    """一帧里几块小图的颜色统计。认条与各技能单元共用，同一种颜色只算一次。"""

    def __init__(self, frame, cfg):
        self.frame, self.cfg = frame, cfg
        self.x0, y0, self.w, h = cfg["band"]
        self.band = frame[y0:y0 + h, self.x0:self.x0 + self.w, :3]
        self.ok = self.band.shape[0] == h and self.band.shape[1] == self.w
        self.rows = h
        self._hsv = _hsv(self.band) if self.ok else None
        self._mask = {}
        self.hidden = np.zeros(self.w, dtype=bool)       # 被挡住、底下有什么看不见的列
        self.claimed = np.zeros(self.w, dtype=bool)      # 已经有单元认领的列

    def cols(self, name, share):
        """色区带里哪些列是这种颜色（一列里至少 share 的行是）。"""
        if name not in self._mask:
            self._mask[name] = _inside(self._hsv, self.cfg["colors"][name]).sum(axis=0)
        return self._mask[name] >= max(1, int(round(self.rows * share)))

    def spans(self, cols, min_width):
        return [(self.x0 + a, self.x0 + b) for a, b in _runs(cols) if b - a >= min_width]

    def share(self, roi, names):
        """整屏上某一块里各种颜色各占多少。"""
        x, y, w, h = roi
        box = self.frame[y:y + h, x:x + w, :3]
        if box.shape[0] != h or box.shape[1] != w:
            return None
        hsv = _hsv(box)
        return {n: float(_inside(hsv, self.cfg["colors"][n]).mean()) for n in names}


_RING_CACHE = {}


def _ring_points(cx, cy, r_in, r_out):
    key = (cx, cy, r_in, r_out)
    if key not in _RING_CACHE:
        ys, xs = np.mgrid[cy - r_out:cy + r_out + 1, cx - r_out:cx + r_out + 1]
        d2 = (ys - cy) ** 2 + (xs - cx) ** 2
        keep = (d2 >= r_in * r_in) & (d2 <= r_out * r_out)
        _RING_CACHE[key] = (ys[keep], xs[keep])
    return _RING_CACHE[key]


def ring_share(frame, cfg):
    """倒计时圆圈里有多大比例是它自己的颜色。圆圈伸到画面外面时返回 0。"""
    cx, cy, r_in, r_out = cfg["ring"]
    if cy - r_out < 0 or cx - r_out < 0 or cy + r_out >= frame.shape[0] or cx + r_out >= frame.shape[1]:
        return 0.0
    ys, xs = _ring_points(cx, cy, r_in, r_out)
    return float(_inside(_hsv(frame[ys, xs, :3]), cfg["colors"]["ring"]).mean())


def read_text(look):
    """判定字是哪一类。返回 (类别或 None, 各色占比)。类别：hit / crit / miss / fail。"""
    cfg = look.cfg
    share = look.share(cfg["text"], ("text_white", "text_orange", "text_red", "text_violet"))
    if share is None:
        return None, {}
    white, orange, red, violet = (share[n] for n in ("text_white", "text_orange", "text_red", "text_violet"))
    glow = cfg["text_glow"]
    kind = None
    if white >= cfg["text_white"]:
        if violet >= glow and violet > orange + red:
            kind = "hit"                                  # 白字带蓝紫色光晕
        elif red >= glow and red > 2 * orange:
            kind = "fail"                                 # 红字
        elif orange + red >= glow:
            kind = "crit"                                 # 白字带橙红色光晕
        elif white >= cfg["text_plain"]:
            kind = "miss"                                 # 只有白
    return kind, {k[5:]: round(v, 4) for k, v in share.items()}


@dataclass
class View:
    """一帧里读到的东西。坐标是整屏 x；区间右端不含。"""

    ring: bool = False
    ring_share: float = 0.0
    cursor: float | None = None
    cursors: list = field(default_factory=list)      # 所有像游标的白色竖线
    blue: tuple | None = None
    yellow: tuple | None = None
    blue_clear: tuple = (False, False)               # 蓝区左右边缘是否看得清（没被游标、墨团挡着，也没挨着黄区）
    yellow_clear: bool = False                       # 黄区两头是否都看得清
    blocked: list = field(default_factory=list)      # 禁点区间
    unknown: list = field(default_factory=list)      # 不明的列连成的区间
    text: str | None = None
    text_share: dict = field(default_factory=dict)
    units: dict = field(default_factory=dict)        # 在场的技能单元 -> 它认到的状态

    @property
    def bar(self):
        return self.cursor is not None or self.blue is not None or self.yellow is not None


@dataclass
class Limits:
    """技能单元给出手规则加的条件。"""

    blocked: list = field(default_factory=list)      # 不许点的区间
    blue: bool = True                                # 蓝区算不算
    yellow: bool = True
    k: float | None = None                           # 临时改 k


class Unit:
    """一种技能。主循环只在这几个挂钩上问它，不认识具体技能。"""

    name = ""

    def sense(self, look):
        """认：这一帧自己在不在场。在就返回状态，不在返回 None。可以往 look.hidden / look.claimed 里登记列。"""
        return None

    def fix(self, state, view):
        """改读数：修正 view 里的游标与色区。"""

    def rule(self, state, limits):
        """改条件：往 limits 里加禁点区间、关掉某种区、临时改 k。"""

    def act(self, state, io):
        """接管动作：自己做完一串动作就返回 True，这一帧主循环不出手。"""
        return False


class Ink(Unit):
    """喷墨：墨团盖住的地方什么都看不见。色区靠没被盖住的边补全，游标靠模型推。"""

    name = "ink"

    def sense(self, look):
        cols = look.cols("ink", look.cfg["solid_rows"])
        spans = look.spans(cols, look.cfg["zone_min"])
        if not spans:
            return None
        look.hidden |= cols
        look.claimed |= cols
        return spans


class Lock(Unit):
    """锁定：蓝区变成灰色斜纹，只能打黄区。"""

    name = "lock"

    def sense(self, look):
        cols = look.cols("gray", look.cfg["zone_rows"])
        spans = look.spans(cols, look.cfg["zone_min"] * 2)
        if not spans:
            return None
        look.claimed |= cols
        return spans

    def rule(self, state, limits):
        limits.blue = False


class Teeth(Unit):
    """咬人：牙口所在的一段点了无效；它在场的 5 秒里没打中就扣 2 秒，所以哪个区先到打哪个。"""

    name = "teeth"

    def sense(self, look):
        cols = look.cols("teeth", look.cfg["solid_rows"])
        spans = look.spans(cols, look.cfg["zone_min"])
        if not spans:
            return None
        look.claimed |= cols
        return spans

    def rule(self, state, limits):
        limits.blocked.extend(state)
        limits.k = 0.0


UNITS = (Ink, Lock, Teeth)


def read_frame(frame, cfg, units=()):
    """认一帧：圆圈、判定字、色区带，再让各技能单元认自己的东西。"""
    look = Look(frame, cfg)
    view = View()
    view.ring_share = ring_share(frame, cfg)
    view.ring = view.ring_share >= cfg["ring_share"]
    view.text, view.text_share = read_text(look)
    if not look.ok:
        return view
    for unit in units:
        state = unit.sense(look)
        if state is not None:
            view.units[unit.name] = state
    _read_band(look, view)
    for unit in units:
        if unit.name in view.units:
            unit.fix(view.units[unit.name], view)
    return view


def _read_band(look, view):
    cfg, x0, w = look.cfg, look.x0, look.w
    white = look.cols("cursor", cfg["cursor_rows"])
    blue = look.cols("blue", cfg["zone_rows"])
    yellow = look.cols("yellow", cfg["solid_rows"])
    hidden = look.hidden.copy()
    lo, hi = cfg["cursor_width"]
    found = [r for r in _runs(white & ~look.claimed) if lo <= r[1] - r[0] <= hi]
    near = np.zeros(w, dtype=bool)                   # 游标和它的光晕
    for a, b in found:
        near[max(0, a - cfg["cursor_halo"]):b + cfg["cursor_halo"]] = True
    view.cursors = [x0 + (a + b - 1) / 2.0 for a, b in found]
    if found:
        a, b = max(found, key=lambda r: r[1] - r[0])
        view.cursor = x0 + (a + b - 1) / 2.0
    hidden |= near

    def clear(a, b, also=None):
        """区间两头各自看不看得清：不在条槽边上，旁边没有挡着的东西。"""
        block = hidden if also is None else hidden | also
        return (a > 0 and not block[max(0, a - 2):a + 2].any(), b < w and not block[max(0, b - 2):b + 2].any())

    yel = _zone(yellow, hidden, cfg["zone_gap"], cfg["zone_min"])
    if yel and not _crisp(look, yel, hidden):        # 特效也会有一片黄，但边缘是糊的
        yel = None
    yel_cols = np.zeros(w, dtype=bool)
    yel_near = np.zeros(w, dtype=bool)               # 黄区连同它两头的几列过渡色
    if yel:
        yel_cols[yel[0]:yel[1]] = True
        yel_near[max(0, yel[0] - cfg["zone_gap"]):yel[1] + cfg["zone_gap"]] = True
        view.yellow = (x0 + yel[0], x0 + yel[1])
        view.yellow_clear = all(clear(*yel))
    blu = _zone(blue, hidden | yel_near, cfg["zone_gap"], cfg["zone_min"])
    if blu:
        view.blue = (x0 + blu[0], x0 + blu[1])
        view.blue_clear = clear(blu[0], blu[1], yel_cols)   # 挨着黄区的那条边可能还压在黄区底下

    known = blue | yel_cols | near | hidden | look.claimed
    if blu:
        known[blu[0]:blu[1]] = True
    odd = _odd_columns(look, known)
    view.unknown = look.spans(odd, cfg["unknown_min"])


def _crisp(look, zone, hidden):
    """黄区的两头是不是齐的：边缘外两列就不再是黄。"""
    faint = look.cols("yellow", 0.25)
    a, b = zone
    left_ok = a - 3 < 0 or hidden[a - 3:a].any() or not faint[a - 3]
    right_ok = b + 2 >= look.w or hidden[b:b + 3].any() or not faint[b + 2]
    return left_ok and right_ok


def _odd_columns(look, known):
    """既不是认得的东西、颜色又明显不是条槽底色的列。底色随场景变，取没认出来的列的中位数当底色。"""
    rest = ~known
    if rest.sum() < 8:
        return np.zeros(look.w, dtype=bool)
    mean = look.band.reshape(look.rows, look.w, 3).mean(axis=0)          # 每列的平均颜色
    ground = np.median(mean[rest], axis=0)
    far = np.abs(mean - ground).max(axis=1) > look.cfg["unknown_dist"]
    return far & rest


def _fold(s, span):
    """沿路走了 s，折返后落在 [0, span] 的哪儿。"""
    m = np.mod(s, 2 * span)
    return np.where(m <= span, m, 2 * span - m)


def _line(points):
    """最小二乘直线：返回 (斜率, 时刻均值, 位置均值, Σ(t-均值)²)。"""
    t = np.array([p[0] for p in points])
    x = np.array([p[1] for p in points])
    tm, xm = t.mean(), x.mean()
    spread = float(((t - tm) ** 2).sum())
    return float(((t - tm) * (x - xm)).sum() / spread), float(tm), float(xm), spread


class Delay:
    """画面滞后与点击生效延迟之和。只在一次任务里沿用，每次命中自测一次。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.samples = []
        self.grab = 0.1                  # 近来取一帧要多久，起步值按它估

    def add(self, value):
        lo, hi = self.cfg["delay_range"]
        if lo <= value <= hi:
            self.samples = (self.samples + [value])[-self.cfg["delay_keep"]:]

    def value(self):
        return float(np.median(self.samples)) if self.samples else 0.5 * self.grab + self.cfg["tap_lag"]

    def spread(self):
        """delay 的抖动：样本偏离中位数的典型幅度。样本不到 3 个时按取帧耗时的三成——
        画面可能是取帧途中任何一刻的，均匀分布的标准差约是全长的三成。"""
        if len(self.samples) < self.cfg["delay_warm"]:
            return 0.3 * self.grab
        s = np.array(self.samples)
        return max(0.005, 1.4826 * float(np.median(np.abs(s - np.median(s)))))


class Carry:
    """上一个量到的值：新回合头一帧、或者被挡住量不出来时沿用。只在一次任务里有效。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.speed = None
        self.speeds = []                 # 近几回合各自量到的速度
        self.shrink = None               # 上一个量到的单边收缩速度（两条边里快的那条）
        self.noise = cfg["cursor_noise"]
        self.reach = 0.3                 # 出手那一刻要往后推多久（delay 加取一帧的时间），由主循环每帧更新
        self.miss = cfg["cursor_noise"]  # 实测：往后推 reach 这么久的预测，到时候和看到的位置差多少像素

    def keep(self, rnd):
        if rnd.measured:
            self.speed = rnd.v
            self.speeds = (self.speeds + [rnd.v])[-5:]
        rates = [r for r in rnd.rates() if r is not None]
        if rates and max(rates) > 1.0:
            self.shrink = max(rates)

    def speed_err(self):
        if len(self.speeds) >= 2:
            return max(self.cfg["pixel_err"], float(np.max(np.abs(np.diff(self.speeds)))))
        return self.cfg["carry_err"] * (self.speed or 0.0)

    def learn(self, residual):
        """拿「这一帧离预测差多少」更新单帧位置的不确定量。"""
        self.noise = max(1.0, 0.8 * self.noise + 0.2 * abs(residual) * 1.25)

    def check(self, error):
        """拿「reach 秒前的预测」和现在看到的位置比，更新预测偏差的典型值。"""
        self.miss = max(1.0, 0.9 * self.miss + 0.1 * abs(error) * 1.25)


@dataclass
class Choice:
    """一次选择：留痕里要能看出为什么这样选。"""

    zone: str | None = None              # 'blue' / 'yellow' / None（不点）
    t: float | None = None               # 选中的落点时刻
    x: float | None = None               # 那一刻游标的预测位置
    why: str = "none"                    # none / only_blue / only_yellow / yellow_first / worth / not_worth / no_model
    t_blue: float | None = None
    t_yellow: float | None = None
    miss_blue: str | None = None         # 够不着的原因：off / no_reach / no_margin / blocked
    miss_yellow: str | None = None
    margin_blue: float | None = None
    margin_yellow: float | None = None
    width_blue: float | None = None
    width_yellow: float | None = None
    cycle: float = 0.0
    k: float = 0.0
    left: float | None = None            # 本回合还剩多久
    cold: bool = False                   # delay 还没实测够，按冷启动选的


class Round:
    """一个回合：把每帧读到的游标与色区攒成能往后推的模型。"""

    def __init__(self, cfg, carry, delay):
        self.cfg, self.carry, self.delay = cfg, carry, delay
        self.lo, hi = cfg["turn"]
        self.span = hi - self.lo
        self.cur = []             # 最近几帧的 (时刻, 展开后的路程)
        self.hold = None          # 游标从哪个时刻起一直待在同一个位置：(时刻, 位置)
        self.lost = None          # 对不上模型的那一帧，等下一帧重新定方向
        self.v = self.v_err = None
        self.measured = False     # 速度是本回合量的，还是沿用的
        self.frames = 0
        self.t_first = None       # 本回合头一帧的时刻与游标位置
        self.x_first = None
        self.edges = ([], [])     # 左、右边缘看得清时的 (时刻, x)
        self.blue = None          # 最近一次看到的 (时刻, 左, 右, 两边看不看得清)
        self.yellow = None
        self.yellow_sure = False  # 黄区是不是完整看到过
        self.first_done = False   # 「开局到第一次稳能点中」记过没有
        self.past = []            # 过去每帧拟合出的直线 (拟合时刻, 时刻均值, 路程均值, 速度)，留着到时候核对预测
        self.tapped = False       # 本回合出过手没有
        self.starved = False      # 本回合有没有因为余量留不出而够不着

    # —— 游标 ——
    def speed(self):
        if self.v is not None:
            return self.v, self.v_err
        if self.carry.speed is not None:
            return self.carry.speed, self.carry.speed_err()
        return None, None

    def ready(self):
        return bool(self.cur) and not self.lost and self.speed()[0] is not None

    def _path(self, t):
        v = self.speed()[0]
        if len(self.cur) >= 2 and self.measured:
            _, tm, sm, _ = _line(self.cur)
            return sm + v * (t - tm)
        return self.cur[-1][1] + v * (t - self.cur[-1][0])

    def where(self, t):
        return self.lo + _fold(self._path(t), self.span)

    def blur(self, t):
        """模型推到 t 时刻，自己可能差多少秒（速度的误差 × 往后推的时长，折成时间）。"""
        v, v_err = self.speed()
        return v_err * max(0.0, t - self.cur[-1][0]) / v

    def when(self, x, near):
        """模型在 near 附近经过 x 的时刻。"""
        v, p = self.speed()[0], x - self.lo
        base = self._path(near)
        n = int(base // self.span)
        best = None
        for k in range(max(0, n - 1), n + 2):
            t = near + (k * self.span + (p if k % 2 == 0 else self.span - p) - base) / v
            if best is None or abs(t - near) < abs(best - near):
                best = t
        return best

    def start_time(self):
        """本回合游标从左端出发的时刻（按头一帧的位置倒推）。"""
        v = self.speed()[0]
        if self.t_first is None or not v:
            return self.t_first
        return self.t_first - max(0.0, self.x_first - self.lo) / v

    def add(self, view, t):
        """收一帧。返回 'still' 表示游标在原地待了一阵（停顿里，或被冻住），这时不出手。"""
        self.frames += 1
        self._zones(view, t)
        if view.cursor is None:
            self.hold = None
            return None
        p = view.cursor - self.lo
        if not self.cur:                 # 新回合头一帧：从出发点向右
            self.cur = [(t, p)]
            self.hold = (t, p)
            self.t_first, self.x_first = t, view.cursor
            return None
        v, v_err = self.speed()
        if self.hold and abs(p - self.hold[1]) <= 1.0:
            # 位置和上一帧一模一样。取帧比游戏出画面还快时，同一帧画面会被取到两次：这种不拿来量；
            # 待够一阵、又不在折返处，才算游标停着
            reach = (v or 0.0) * (t - self.hold[0])
            turning = v is not None and (p < reach or self.span - p < reach)
            return "still" if t - self.hold[0] >= self.cfg["still_time"] and not turning else None
        self.hold = (t, p)
        if v is None:                    # 没有可沿用的速度：头两帧直接量，这时还在第一程
            if p <= self.cur[0][1]:
                self.cur = [(t, p)]
                return None
            self.cur.append((t, p))
            self._refit()
            return None
        last_t, last_s = self.cur[-1]
        guess = self._path(t)
        n = int(guess // self.span)
        s = min((k * self.span + (p if k % 2 == 0 else self.span - p) for k in range(max(0, n - 1), n + 2)),
                key=lambda c: abs(c - guess))
        tol = self.cfg["track_tol"] + v_err * (t - last_t) + 3.0 * self.carry.noise
        if abs(s - guess) > tol or s < last_s - self.cfg["track_tol"]:
            if self.lost:                # 连着两帧对不上：变速了。丢掉旧帧，拿这两帧重新量
                self.past = []
                going_right = p > self.lost[1]
                self.cur = [(self.lost[0], self.lost[1] if going_right else 2 * self.span - self.lost[1]),
                            (t, p if going_right else 2 * self.span - p)]
                self.lost = None
                self._refit()
            else:
                self.lost = (t, p)
            return None
        self.lost = None
        if self.measured and len(self.cur) >= 2:
            self._check(t, s)
            if abs(s - guess) > 3.0 * self.carry.noise + v_err * (t - last_t):
                self.cur = self.cur[-1:]         # 偏得超出了抖动能解释的范围：中途变速了，只留最近一帧接着量
                self.past = []
            else:
                # 这一帧离预测差多少，里面既有这一帧自己的误差，也有拟合外推的误差；折回单帧的误差再记
                _, tm, _, spread = _line(self.cur)
                self.carry.learn((s - guess) / np.sqrt(1.0 + 1.0 / len(self.cur) + (t - tm) ** 2 / spread))
        self.cur.append((t, s))
        self._refit()
        return None

    def _check(self, t, s):
        """reach 秒前拟合的那条线，推到现在该在 s 附近：差多少记下来，余量按它定。"""
        reach = self.carry.reach
        self.past = [one for one in self.past if t - one[0] <= 2.5 * reach]
        old = [one for one in self.past if 0.7 * reach <= t - one[0] <= 1.5 * reach]
        if old:
            _, tm, sm, v = min(old, key=lambda one: abs(t - one[0] - reach))
            self.carry.check(s - (sm + v * (t - tm)))

    def _refit(self):
        cfg = self.cfg
        self.cur = [c for c in self.cur if c[0] >= self.cur[-1][0] - cfg["fit_window"]][-cfg["fit_frames"]:]
        if len(self.cur) < 2 or self.cur[-1][0] - self.cur[0][0] < 0.03:
            return
        slope, _, _, spread = _line(self.cur)
        if slope <= 0:
            return
        self.v, self.measured = slope, True
        self.v_err = float(np.hypot(self.carry.noise, cfg["pixel_err"]) / np.sqrt(spread))
        _, tm, sm, _ = _line(self.cur)
        self.past.append((self.cur[-1][0], tm, sm, slope))

    def unsure(self, ts, spread, reach):
        """预计落点可能偏多少像素：落点时刻不准、速度不准、读数不准三样合起来。

        reach 是真正出手时要往后推多久（delay 加取一帧的时间）：离得还远的落点，到出手前会再看几帧，
        所以往后推的时长最多按 reach 算，不按「从现在一路推过去」算。
        """
        v, v_err = self.speed()
        ahead = np.clip(ts - self.cur[-1][0], 0.0, reach)
        model = np.maximum(v_err * ahead, self.carry.miss)      # 拟合自己估的误差常常偏乐观，不低于实测的预测偏差
        return np.sqrt((v * spread) ** 2 + model ** 2 + self.cfg["pixel_err"] ** 2)

    # —— 色区 ——
    def _zones(self, view, t):
        if view.blue:
            self.blue = (t, view.blue[0], view.blue[1], view.blue_clear)
            for side in (0, 1):
                if view.blue_clear[side]:
                    self.edges[side].append((t, view.blue[side]))
        if view.yellow and (view.yellow_clear or not self.yellow_sure):
            self.yellow, self.yellow_sure = view.yellow, view.yellow_clear

    def _fit_edge(self, side):
        """这条边本回合量到的 (往里收的速度, 参考时刻, 参考位置)；量不出来返回 None。"""
        cfg, pts = self.cfg, self.edges[side]
        pts = [p for p in pts if p[0] >= pts[-1][0] - cfg["fit_window"]][-cfg["fit_frames"]:] if pts else []
        if len(pts) < 2 or pts[-1][0] - pts[0][0] < 0.08:
            return None
        slope, tm, xm, _ = _line(pts)
        return max(0.0, slope if side == 0 else -slope), tm, xm

    def rates(self):
        fits = [self._fit_edge(0), self._fit_edge(1)]
        return [f[0] if f else None for f in fits]

    def edges_at(self, ts):
        """两条边在 ts 时刻的位置（数组）。量不出速度的边沿用上一个值；连沿用的都没有就返回 None。"""
        if not self.blue:
            return None
        fits = [self._fit_edge(0), self._fit_edge(1)]
        known = [f[0] for f in fits if f] + ([self.carry.shrink] if self.carry.shrink is not None else [])
        spare = max(known) if known else None        # 哪条边会动事先不知道：量不出来的都当会动，取见过的最快的
        t_seen, left, right, _ = self.blue
        out = []
        for side, pos, sign in ((0, left, 1.0), (1, right, -1.0)):
            if fits[side]:
                rate, tm, xm = fits[side]
                out.append(xm + sign * rate * (ts - tm))
            elif spare is not None:
                out.append(pos + sign * spare * (ts - t_seen))
            else:
                return None
        return out

    def fail_time(self, now):
        """本回合几时判 FAIL：蓝区真实宽度（压在黄区底下的也算）收到 0 再加一点。蓝区不收就没有期限。"""
        edges = self.edges_at(np.array([now, now + 1.0]))
        if edges is None:
            return None
        width = edges[1][0] - edges[0][0]
        closing = width - (edges[1][1] - edges[0][1])
        if closing < 1.0:
            return None
        return now + max(0.0, width) / closing + self.cfg["fail_lag"]

    def changed(self, view, t):
        """不靠判定字的兜底：这一帧是不是已经换了回合（色区换了位置，或游标跳回了出发点）。"""
        if view.yellow and view.yellow_clear and self.yellow_sure:
            if abs(view.yellow[0] - self.yellow[0]) > 8 or abs(view.yellow[1] - self.yellow[1]) > 8:
                return True
        if view.blue and self.blue:      # 一个回合里蓝区边缘只会往里走
            _, left, right, clear = self.blue
            if clear[0] and view.blue_clear[0] and view.blue[0] < left - 8:
                return True
            if clear[1] and view.blue_clear[1] and view.blue[1] > right + 8:
                return True
        if view.cursor is not None and self.ready() and self.frames >= 2:
            v = self.speed()[0]
            near_start = view.cursor <= self.lo + v * 0.3
            if near_start and abs(view.cursor - float(self.where(t))) > 60:
                return True
        return False

    # —— 出手 ——
    def choose(self, now, delay, spread, limits, cycle, k, reach=0.3, cold=False):
        """按「两个最早时刻加 k 个回合周期」选。

        cold：delay 还没实测够（任务头几击）。这时最大的不确定是 delay 本身偏多少，量不出来、也就没法折成余量；
        做法是只打蓝区、瞄它的正中（两边都留得最多），余量只算量得到的那部分。打中几次有了实测再走正常规则。
        """
        cfg = self.cfg
        k = limits.k if limits.k is not None else k
        out = Choice(cycle=cycle, k=k, cold=cold)
        if not self.ready():
            out.why = "no_model"
            return out
        v = self.speed()[0]
        fail = self.fail_time(now) if limits.blue else None      # 蓝区被锁住时不收，回合没有期限
        out.left = None if fail is None else round(fail - now, 3)
        start = now + delay + cfg["act_lead"]
        end = fail if fail is not None else start + min(cfg["horizon"], 2.0 * self.span / v)
        if end <= start:
            out.miss_blue = out.miss_yellow = "no_reach"
            return out
        ts = np.arange(start, end, 0.004)
        x = self.lo + _fold(self._path(ts), self.span)
        margin = cfg["margin"] * self.unsure(ts, 0.0 if cold else spread, reach)
        free = np.ones(len(ts), dtype=bool)
        for a, b in limits.blocked:
            free &= (x <= a - margin) | (x >= b + margin)
        yellow = self.yellow if limits.yellow else None
        edges = self.edges_at(ts) if limits.blue else None

        def first(inside, fits):
            """这个区最早稳能点中的时刻；够不着就说原因。"""
            if inside is None:
                return None, "off"
            ok = fits & free
            if ok.any():
                return int(np.argmax(ok)), None
            if not inside.any():
                return None, "no_reach"
            return None, "no_margin" if not fits.any() else "blocked"

        blue_in = blue_fit = width = None
        if edges is not None:
            left, right = edges
            if yellow:                   # 黄区和蓝区连着：偏进黄区也算对，按连起来的整段算边缘
                gap = cfg["touch_gap"]
                left = np.where((yellow[0] <= left + gap) & (yellow[1] >= left - gap), np.minimum(left, yellow[0]), left)
                right = np.where((yellow[1] >= right - gap) & (yellow[0] <= right + gap), np.maximum(right, yellow[1]), right)
            alive = edges[1] > edges[0]
            blue_in = alive & (x >= left) & (x <= right)
            blue_fit = alive & (x >= left + margin) & (x <= right - margin)
            width = right - left
        yel_in = yel_fit = None
        if yellow and not cold:
            yel_in = (x >= yellow[0]) & (x <= yellow[1])
            yel_fit = (x >= yellow[0] + margin) & (x <= yellow[1] - margin)

        ib, out.miss_blue = first(blue_in, blue_fit)
        iy, out.miss_yellow = first(yel_in, yel_fit)
        if cold and ib is not None:      # 头一趟经过蓝区的那一段里，取离两边最远的那一刻
            ok = blue_fit & free
            stop = ib + int(np.argmin(ok[ib:])) if not ok[ib:].all() else len(ok)
            ib += int(np.argmax(np.minimum(x - left, right - x)[ib:stop]))
        if ib is not None:
            out.t_blue, out.margin_blue, out.width_blue = float(ts[ib]), float(margin[ib]), float(width[ib])
        if iy is not None:
            out.t_yellow, out.margin_yellow, out.width_yellow = float(ts[iy]), float(margin[iy]), float(yellow[1] - yellow[0])

        if ib is None and iy is None:
            return out
        if iy is None:
            pick, out.zone, out.why = ib, "blue", "only_blue"
        elif ib is None:
            pick, out.zone, out.why = iy, "yellow", "only_yellow"
        elif out.t_yellow <= out.t_blue:
            pick, out.zone, out.why = iy, "yellow", "yellow_first"
        elif out.t_yellow - out.t_blue < k * cycle:
            pick, out.zone, out.why = iy, "yellow", "worth"
        else:
            pick, out.zone, out.why = ib, "blue", "not_worth"
        out.t, out.x = float(ts[pick]), float(x[pick])
        return out


VERDICT = {("blue", "hit"): "ok", ("blue", "crit"): "ok", ("blue", "miss"): "bad",
           ("yellow", "crit"): "ok", ("yellow", "hit"): "near", ("yellow", "miss"): "bad"}


def _r(value, digits=3):
    return None if value is None else round(float(value), digits)


class Operator:
    """一次任务建一个；play() 管一条鱼从判定条出现到消失。delay、沿用值、回合周期在任务里跨鱼沿用。"""

    def __init__(self, cfg=None, units=None):
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.units = [u() for u in (UNITS if units is None else units)]
        self.delay = Delay(self.cfg)
        self.carry = Carry(self.cfg)
        self.pauses = []          # 近几次量到的「命中后停顿」
        self.firsts = []          # 近几回合「开局到第一次稳能点中」
        self.idle = 0             # 连着几个回合因为余量留不出而没出手
        self.returns = 0          # 这条鱼已经从收场链回来过几次

    def cycle(self):
        if self.pauses and self.firsts:
            return float(np.median(self.pauses) + np.median(self.firsts))
        return self.cfg["cycle_guess"]

    def pause(self):
        return min([self.cfg["hit_pause"]] + self.pauses)

    def play(self, io, resumed=False):
        """resumed：这次是收场链认到「判定条还在」又回来的，不是新的一条鱼。"""
        cfg = self.cfg
        begin = io.now()
        self.returns = self.returns + 1 if resumed else 0
        stats = {"frames": 0, "rounds": 0, "taps": 0, "hit": 0, "crit": 0, "miss": 0, "fail": 0, "no_text": 0,
                 "ok": 0, "near": 0, "bad": 0}
        rnd = click = pause = shown = last_text = ring_lost_at = None
        ring_seen, ring_gone = False, 0
        last_image = begin
        sampled = {}
        queue = []                                   # 这一帧里攒下的留痕，跟在帧记录后面一起写

        def flush(first=None):
            for one in ([first] if first else []) + queue:
                io.trail(one)
            queue.clear()

        def done(result):
            out = {"result": result, "seconds": round(io.now() - begin, 3), **stats, "returns": self.returns,
                   "ring_lost": _r(None if ring_lost_at is None else ring_lost_at - begin),
                   "last_text": last_text, "delay": _r(self.delay.value(), 4), "delay_spread": _r(self.delay.spread(), 4),
                   "cycle": _r(self.cycle())}
            queue.append({"k": "end", **out})
            return out

        def leave(result):
            out = done(result)
            flush()
            return out

        def sample(img, why, t):
            if t - sampled.get(why, -9.0) >= cfg["sample_gap"]:
                sampled[why] = t
                io.sample(img, why)

        def new_round():
            nonlocal rnd
            if rnd is not None:
                self.carry.keep(rnd)
                if rnd.tapped:
                    self.idle = 0
                elif rnd.starved:
                    self.idle += 1
            rnd = Round(cfg, self.carry, self.delay)
            stats["rounds"] += 1

        if self.returns > cfg["return_limit"]:       # 回来太多次：多半是圆圈认错了，不再进主循环
            img = io.grab()[0]
            if img is not None:
                io.sample(img, "gave_up")
            return leave("gave_up")

        while True:
            if io.stopping():
                return leave("stopped")
            img, t_req, t = io.grab()
            if t - begin > cfg["max_seconds"]:
                return leave("timeout")
            if img is None:
                if t - last_image > cfg["blind_seconds"]:
                    return leave("blind")
                continue
            last_image = t
            self.delay.grab += 0.3 * ((t - t_req) - self.delay.grab)
            grab_cost = self.delay.grab
            view = read_frame(img, cfg, self.units)
            stats["frames"] += 1
            if cfg["watch"]:
                sample(img, "watch", t)              # 只看不点：隔一阵留一张整帧，定位置与颜色用
            line = {"k": "f", "req": _r(t_req - begin, 4), "got": _r(t - begin, 4), "ring": _r(view.ring_share, 2),
                    "cur": _r(view.cursor, 1), "blue": view.blue, "bc": view.blue_clear, "yel": view.yellow,
                    "yc": view.yellow_clear, "text": view.text, "ts": view.text_share}
            if view.units:
                line["units"] = view.units
            if view.unknown:
                line["odd"] = view.unknown
            event = view.text if view.text != shown else None    # 字刚出现、或换了一种字，才算一次
            shown = view.text
            if view.text:
                last_text = view.text
            try:
                # —— 判定条在不在：只看圆圈 ——
                if view.ring:
                    ring_seen, ring_gone = True, 0
                elif not ring_seen:
                    if t - begin > cfg["bar_wait"]:
                        return done("no_bar")
                    continue
                else:
                    ring_gone += 1
                    if ring_gone == 1:
                        ring_lost_at = t
                    if ring_gone >= cfg["end_frames"]:
                        return done("ended")
                    if not view.bar:
                        continue

                if event == "fail":
                    stats["fail"] += 1
                    if click:                        # 这一击还没见分晓回合就结束了
                        queue.append({"k": "res", "got": line["got"], "text": "fail", "zone": click["zone"],
                                      "verdict": None, "aim_x": _r(click["x"], 1)})
                        click = None

                # —— 命中后的停顿：等游标挪窝或色区换位置 ——
                fed = False
                if pause:
                    still = view.cursor is None or abs(view.cursor - pause["x"]) <= 6
                    if still and not rnd.changed(view, t) and event != "fail" and t - pause["t"] < 3.0:
                        line["wait"] = "pause"
                        continue
                    stop_t, pause = pause["t"], None
                    new_round()
                    rnd.add(view, t)
                    fed = True
                    begun = rnd.start_time()
                    if begun is not None and 0.1 <= begun - stop_t <= 2.0:
                        self.pauses = (self.pauses + [begun - stop_t])[-cfg["cycle_keep"]:]
                        line["pause"] = _r(begun - stop_t)
                elif rnd is None or event == "fail" or rnd.changed(view, t):
                    new_round()

                # —— 上一击的结果：只看判定字 ——
                if click:
                    if event in ("hit", "crit"):
                        # 字出现的这一帧游标已经停住：它停的位置在模型上对应的时刻就是落点时刻
                        x = view.cursor if view.cursor is not None else click["x"]
                        stop_t = rnd.when(x, click["aim"]) if rnd.ready() else click["aim"]
                        measured = stop_t - click["submit"] if rnd.ready() and view.cursor is not None else None
                        trusted = measured is not None and rnd.blur(stop_t) <= cfg["delay_trust"]
                        if trusted:
                            self.delay.add(measured)
                        verdict = VERDICT[(click["zone"], event)]
                        stats[event] += 1
                        stats[verdict] += 1
                        if cfg["keep_taps"]:
                            io.sample(img, "res", {"text": event, "verdict": verdict, "x": x, "aim_x": click["x"]})
                        queue.append({"k": "res", "got": line["got"], "text": event, "zone": click["zone"],
                                      "verdict": verdict, "x": _r(x, 1), "aim_x": _r(click["x"], 1),
                                      "delay": _r(measured, 4), "used": trusted})
                        click, pause = None, {"t": stop_t, "x": x}
                        line["wait"] = "pause"
                        io.sleep_until(stop_t + self.pause() - grab_cost)   # 下一帧正好落在新回合开头
                        continue
                    if event == "miss":
                        stats["miss"] += 1
                        stats["bad"] += 1
                        if cfg["keep_taps"]:
                            io.sample(img, "res", {"text": "miss", "verdict": "bad", "aim_x": click["x"]})
                        queue.append({"k": "res", "got": line["got"], "text": "miss", "zone": click["zone"],
                                      "verdict": "bad", "aim_x": _r(click["x"], 1)})
                        click = None
                    elif t > click["until"]:
                        stats["no_text"] += 1
                        queue.append({"k": "res", "got": line["got"], "text": None, "zone": click["zone"],
                                      "verdict": None, "aim_x": _r(click["x"], 1)})
                        io.sample(img, "no_text")
                        click = None
                    else:
                        # 还没见分晓：不出第二击，但这一帧没出字、游标还在走，照常拿来修模型——
                        # 落点时刻要靠离它最近的几帧来定，才不受出手前速度估得准不准的影响
                        if not fed:
                            rnd.add(view, t)
                        line["wait"] = "text"
                        continue

                # —— 修模型 ——
                self.carry.reach = self.delay.value() + grab_cost + cfg["commit_slack"] + cfg["act_lead"]
                if not fed and rnd.add(view, t) == "still":
                    line["wait"] = "still"
                    continue
                v, v_err = rnd.speed()
                line.update({"rnd": stats["rounds"], "n": rnd.frames, "v": _r(v, 1), "ve": _r(v_err, 1),
                             "meas": rnd.measured, "shrink": [_r(r, 1) for r in rnd.rates()], "lost": bool(rnd.lost),
                             "miss": _r(self.carry.miss, 1)})

                # —— 技能单元加条件 ——
                limits = Limits()
                taken = False
                for unit in self.units:
                    if unit.name in view.units:
                        unit.rule(view.units[unit.name], limits)
                        taken = unit.act(view.units[unit.name], io) or taken
                limits.blocked.extend(view.unknown)
                if view.units or view.unknown:
                    sample(img, "skill", t)
                if taken:
                    line["wait"] = "unit"
                    continue

                # —— 选 ——
                delay, spread = self.delay.value(), self.delay.spread()
                now = io.now()
                cold = len(self.delay.samples) < cfg["delay_warm"] or 0 < cfg["cold_after"] <= self.idle
                pick = rnd.choose(now, delay, spread, limits, self.cycle(), cfg["k"],
                                  reach=delay + grab_cost + cfg["commit_slack"] + cfg["act_lead"], cold=cold)
                rnd.starved = rnd.starved or "no_margin" in (pick.miss_blue, pick.miss_yellow)
                soonest = [c for c in (pick.t_blue, pick.t_yellow) if c is not None]
                if soonest and not rnd.first_done and rnd.start_time() is not None:
                    rnd.first_done = True
                    self.firsts = (self.firsts + [max(0.0, min(soonest) - rnd.start_time())])[-cfg["cycle_keep"]:]
                submit = None if pick.t is None else pick.t - delay
                wait = submit is not None and submit - now > grab_cost + cfg["commit_slack"]
                then = "none" if pick.zone is None else "watch" if cfg["watch"] else "look" if wait else "tap"
                queue.append({"k": "pick", "at": _r(now - begin, 4), "zone": pick.zone, "why": pick.why, "then": then,
                              "t": _r(None if pick.t is None else pick.t - begin, 4), "x": _r(pick.x, 1),
                              "t_blue": _r(None if pick.t_blue is None else pick.t_blue - begin, 4),
                              "t_yel": _r(None if pick.t_yellow is None else pick.t_yellow - begin, 4),
                              "miss_blue": pick.miss_blue, "miss_yel": pick.miss_yellow,
                              "m_blue": _r(pick.margin_blue, 1), "m_yel": _r(pick.margin_yellow, 1),
                              "w_blue": _r(pick.width_blue, 1), "w_yel": _r(pick.width_yellow, 1),
                              "cycle": _r(pick.cycle), "k_cycles": pick.k, "left": _r(pick.left), "cold": pick.cold,
                              "delay": _r(delay, 4), "spread": _r(spread, 4), "blocked": limits.blocked or None})
                if then != "tap":
                    continue
                io.sleep_until(submit)
                if io.stopping():
                    return done("stopped")
                if cfg["keep_taps"]:
                    io.sample(img, "tap", {"x": pick.x, "zone": pick.zone, "why": pick.why, "blue": view.blue,
                                           "yellow": view.yellow, "cursor": view.cursor})
                t_submit, t_done, ok = io.tap()
                stats["taps"] += 1
                rnd.tapped = True
                aim = t_submit + delay
                queue.append({"k": "tap", "submit": _r(t_submit - begin, 4), "done": _r(t_done - begin, 4),
                              "ok": bool(ok), "zone": pick.zone, "aim": _r(aim - begin, 4), "x": _r(pick.x, 1)})
                if ok:
                    click = {"submit": t_submit, "aim": aim, "zone": pick.zone, "x": pick.x,
                             "until": aim + cfg["text_wait"] * spread + cfg["text_for"] + grab_cost}
                    # 判定字只停留一小会儿：让下一帧正好在它停留的正中间返回，别让两帧一前一后把它夹过去。
                    # 冷启动时 delay 不准、算不出「正中间」：一帧接一帧地取，并且隔一击错开半个字长，免得每次都夹过去
                    if not cold:
                        io.sleep_until(aim + 0.5 * cfg["text_for"] - grab_cost)
                    elif stats["taps"] % 2 == 0:
                        io.sleep_until(io.now() + 0.5 * cfg["text_for"])
            finally:
                flush(line)
