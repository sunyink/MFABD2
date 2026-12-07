"""钓鱼小游戏的截图操作器：取帧、认判定条、预判、点击在同一个循环里。

只依赖 numpy，不碰 maa。取帧、点击、时钟都从 io 进来，所以能离线拿模拟器整局跑（tools/test_fishing_operator.py）。
小游戏的规律（回合、游标往返、蓝区收缩、命中后停顿）量自 2026-12-07 两段 PC 录像。

时间一律用「观测时钟」：一帧画面的时刻取它返回的那一刻。画面比真实晚多少、点击多久生效都不单独求，
只用两者之和 delay —— 想让点击落在观测时钟的 T，就在 T - delay 提交；每次命中，游标停住的位置
对应的时刻减去提交时刻就是一次 delay 的实测。

io 要提供：now() 秒、sleep_until(t)、grab() -> (图或 None, 请求时刻, 返回时刻)、
hit() -> (提交时刻, 完成时刻, 成没成)、stopping() -> bool、trail(dict)。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

DEFAULTS = {
    # 几何（1280×720）
    "band": [482, 618, 371, 26],     # 色区带 x, y, 宽, 高
    "turn": [510, 821],              # 游标折返的两端
    "start_x": 512,                  # 每回合游标的出发位置，出发后向右
    # 颜色，HSV 按 OpenCV 尺度（H 0–180）；默认取自 base 的三个 Rec_FishMinigame_*_Clr 节点
    "colors": {
        "cursor": [[0, 0, 240], [180, 30, 255]],
        "blue": [[95, 130, 250], [115, 255, 255]],
        "yellow": [[15, 40, 250], [35, 255, 255]],
        "ink": [[0, 0, 0], [180, 255, 45]],      # 特殊鱼喷的墨；夜里的条槽底色最亮的通道约 55，比它亮
    },
    "cursor_rows": 0.9,              # 一列里这么大比例的行是白的才算游标（条里的白色装饰没这么高）
    "zone_rows": 0.3,                # 一列里这么大比例的行是该色才算色区（蓝区带斜纹）
    "ink_rows": 0.7,
    "cursor_width": [2, 14],
    "cursor_halo": 4,                # 游标两侧这么宽的光晕不算色区的断口
    "zone_gap": 3,
    "zone_min": 6,
    "yellow_max": 45,                # 黄区实测 13–33 px 宽
    # 运动
    "speed_guess": 209.0,            # 游标速度的先验 px/s（录像里是 184–231）
    "speed_err": 20.0,               # 先验的不确定量
    "speed_range": [170.0, 245.0],
    "cursor_noise": 8.0,             # 单帧游标位置的不确定量 px：多半来自画面滞后的抖动（8 px 约合 36 ms）
    "shrink": 41.5,                  # 蓝区每条边往里收的速度上限 px/s
    "hit_pause": 0.5,                # 命中后游标停多久才开下一回合
    # 时序
    "delay": None,                   # 画面滞后 + 点击生效延迟 的初值（秒）；None 表示按下面两项和取帧耗时估
    "tap_lag": 0.06,                 # 估初值用：点击提交到生效
    "frame_age": 0.5,                # 估初值用：画面滞后约占取帧耗时的几成
    "delay_spread": 0.04,            # delay 的离散的初值（秒）
    "delay_trust": 2,                # 实测过这么多次才去追黄区；之前只打蓝区正中
    "delay_range": [0.0, 0.6],
    "act_lead": 0.005,               # 算完到真正提交之间留的一点时间
    "commit_slack": 0.01,            # 离提交还剩「取一帧的时间 + 这么多」以上就再看一眼
    # 取舍
    "blue_margin": 1.5,              # 瞄点离蓝区边缘至少留几倍的位置不确定量
    "yellow_margin": 1.0,
    "pixel_err": 2.0,
    "blue_aim": 0.3,                 # 瞄在可点时间窗的这个比例处（0 最早，0.5 正中）
    "blue_aim_cap": 0.15,            # 蓝区窗口很长时最多往后等这么久
    "yellow_aim": 0.5,
    "yellow_extra": 0.6,             # 黄区比蓝区晚这么多以内就等黄区
    "horizon": 2.5,
    "track_tol": 12.0,               # 游标离模型这么多像素以内算跟上了
    # 收场
    "bar_wait": 4.0,                 # 开局等判定条出现的上限
    "end_absent": 0.35,              # 判定条连续这么久看不到算结束
    "catch_gap": 0.3,                # 条消失前这么久以内有过命中，算钓上（实测最后一击后 0.15–0.18 秒条消失）
    "countdown": 15.0,               # 一条鱼的倒计时
    "blind_seconds": 3.0,            # 连续这么久取不到图就放弃
    "max_seconds": 25.0,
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


def hsv_masks(band, colors):
    """band 是 BGR 小图；按 colors 里的 HSV 上下界分出各色的像素。"""
    h, s, v = _hsv(band)
    out = {}
    for name, (lo, hi) in colors.items():
        out[name] = (h >= lo[0]) & (h <= hi[0]) & (s >= lo[1]) & (s <= hi[1]) & (v >= lo[2]) & (v <= hi[2])
    return out


def _runs(cols):
    edges = np.flatnonzero(np.diff(np.concatenate(([0], cols.astype(np.int8), [0]))))
    return list(zip(edges[::2].tolist(), edges[1::2].tolist()))


def _zone(cols, bridge, gap, min_width):
    """把被游标（或黄区）隔开的同色段接成一段，取含该色最多的那段。"""
    merged = []
    for a, b in _runs(cols):
        if merged and (a - merged[-1][1] <= gap or bridge[merged[-1][1]:a].all()):
            merged[-1][1] = b
        else:
            merged.append([a, b])
    if not merged:
        return None
    best = max(merged, key=lambda r: int(cols[r[0]:r[1]].sum()))
    return (best[0], best[1]) if best[1] - best[0] >= min_width else None


@dataclass
class View:
    """一帧里读到的判定条。坐标是整屏 x；区间右端不含。"""

    cursor: float | None = None
    blue: tuple | None = None
    yellow: tuple | None = None
    blue_clear: tuple = (False, False)   # 蓝区左右边缘是否看得清（没被游标或墨团挡着）
    yellow_clear: bool = False           # 黄区两头是否都看得清

    @property
    def present(self):
        return self.cursor is not None or self.blue is not None or self.yellow is not None


def read_bar(frame, cfg, masks=hsv_masks):
    x0, y0, w, h = cfg["band"]
    band = frame[y0:y0 + h, x0:x0 + w, :3]
    if band.shape[0] != h or band.shape[1] != w:
        return View()
    m = masks(band, cfg["colors"])
    rows = band.shape[0]

    def cols(name, share):
        return m[name].sum(axis=0) >= max(1, int(round(rows * share)))

    white, blue, yellow = cols("cursor", cfg["cursor_rows"]), cols("blue", cfg["zone_rows"]), cols("yellow", cfg["zone_rows"])
    hidden = cols("ink", cfg["ink_rows"])         # 墨团盖住的列：底下有什么看不见
    lo, hi = cfg["cursor_width"]
    found = [r for r in _runs(white) if lo <= r[1] - r[0] <= hi]
    cursor = None
    if found:
        a, b = max(found, key=lambda r: r[1] - r[0])
        cursor = x0 + (a + b - 1) / 2.0
        hidden[max(0, a - cfg["cursor_halo"]):b + cfg["cursor_halo"]] = True

    def clear(a, b):
        return (a > 0 and not hidden[max(0, a - 2):a + 2].any(), b < w and not hidden[max(0, b - 2):b + 2].any())

    yel = _zone(yellow, hidden, cfg["zone_gap"], cfg["zone_min"])
    blu = _zone(blue, hidden | yellow, cfg["zone_gap"], cfg["zone_min"])
    view = View(cursor=cursor)
    if yel and yel[1] - yel[0] <= cfg["yellow_max"]:      # 再宽就不是黄区了，是命中或 FAIL 时扫过的特效
        view.yellow = (x0 + yel[0], x0 + yel[1])
        view.yellow_clear = all(clear(*yel))
    if blu:
        view.blue = (x0 + blu[0], x0 + blu[1])
        view.blue_clear = clear(*blu)
    return view


def _fold(d, span):
    """沿路走了 d，折返后落在 [0, span] 的哪儿。"""
    m = np.mod(d, 2 * span)
    return np.where(m <= span, m, 2 * span - m)


def _slope(points):
    t = np.array([p[0] for p in points])
    x = np.array([p[1] for p in points])
    t = t - t.mean()
    return float((t * (x - x.mean())).sum() / (t * t).sum())


class Speed:
    """一条鱼的游标速度（一条鱼内不变）。

    每个回合拿首末两帧量一次：路程差 ÷ 时间差，误差与时间差成反比。各回合按时间差的平方加权，
    再和先验（录像里见到的速度范围）合在一起——刚看到两三帧时主要信先验，看得越久越信实测。
    """

    def __init__(self, cfg):
        self.cfg = cfg
        self.done = [0.0, 0.0]            # Σ 路程差×时间差、Σ 时间差²
        self.live = (0.0, 0.0)            # 当前回合的 (路程差, 时间差)

    def _weights(self):
        num, den = self.done[0] + self.live[0] * self.live[1], self.done[1] + self.live[1] ** 2
        return num, den, den / (2 * self.cfg["cursor_noise"] ** 2), 1.0 / self.cfg["speed_err"] ** 2

    def known(self):
        return self._weights()[1] >= 0.02

    def value(self):
        num, den, w, w0 = self._weights()
        lo, hi = self.cfg["speed_range"]
        v = (self.cfg["speed_guess"] * w0 + (num / den if den else 0.0) * w) / (w0 + w)
        return min(max(v, lo), hi)

    def err(self):
        _, _, w, w0 = self._weights()
        return (w0 + w) ** -0.5

    def commit(self):
        self.done = [self.done[0] + self.live[0] * self.live[1], self.done[1] + self.live[1] ** 2]
        self.live = (0.0, 0.0)


class Delay:
    """画面滞后与点击生效延迟之和。跨鱼沿用，每次命中自测一次。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.samples = []
        self.prior = cfg["delay"] if cfg["delay"] is not None else cfg["tap_lag"] + 0.05

    def add(self, value):
        lo, hi = self.cfg["delay_range"]
        if lo <= value <= hi:
            self.samples = (self.samples + [value])[-9:]

    def trusted(self):
        return len(self.samples) >= self.cfg["delay_trust"]

    def value(self):
        return float(np.median(self.samples)) if self.samples else self.prior

    def spread(self):
        if len(self.samples) < 3:
            return self.cfg["delay_spread"]
        s = np.array(self.samples)
        return max(0.008, 1.4826 * float(np.median(np.abs(s - np.median(s)))))


class Round:
    """一个回合：把每帧读到的游标与色区攒成能往后推的模型。"""

    def __init__(self, cfg, speed, delay):
        self.cfg, self.speed, self.delay = cfg, speed, delay
        self.lo, hi = cfg["turn"]
        self.span = hi - self.lo
        self.start = cfg["start_x"] - self.lo
        self.t0 = None            # 游标从出发点起步的时刻
        self.cur = []             # (时刻, 走过的路程)
        self.raw = None           # 上一帧游标的 (时刻, 位置)，判它动没动用
        self.lost = None          # 对不上模型的那一帧，等下一帧定方向
        self.edges = ([], [])     # 左、右边缘看得清时的 (时刻, x)
        self.blue = None          # 最近一次看到的 (时刻, 左, 右, 两边看不看得清)
        self.yellow = None
        self.yellow_sure = False  # 黄区是不是完整看到过

    def where(self, t):
        return self.lo + _fold(self.start + self.speed.value() * (t - self.t0), self.span)

    def when(self, x, near):
        """模型在 near 附近经过 x 的时刻。"""
        v, p = self.speed.value(), x - self.lo
        n = int((self.start + v * (near - self.t0)) // self.span)
        best = None
        for k in range(max(0, n - 1), n + 2):
            t = self.t0 + (k * self.span + (p if k % 2 == 0 else self.span - p) - self.start) / v
            if best is None or abs(t - near) < abs(best - near):
                best = t
        return best

    def _anchor(self, t, d):
        self.cur = [(t, d)]
        self.t0 = t - (d - self.start) / self.speed.value()

    def add(self, view, t):
        """收一帧。返回 'still' 表示游标连着两帧停在原地（有一击落上了）。"""
        if view.blue:
            self.blue = (t, view.blue[0], view.blue[1], view.blue_clear)
            for side in (0, 1):
                if view.blue_clear[side]:
                    self.edges[side].append((t, view.blue[side]))
        if view.yellow and (view.yellow_clear or not self.yellow_sure):
            self.yellow, self.yellow_sure = view.yellow, view.yellow_clear
        if view.cursor is None:
            self.raw = None
            return None
        p = view.cursor - self.lo
        raw, self.raw = self.raw, (t, p)
        if self.t0 is None:
            self._anchor(t, p)           # 新回合头一帧：还在第一程、向右
            return None
        v = self.speed.value()
        if raw:                          # 相邻两帧没挪窝，又不在折返处：游标停住了
            reach = v * (t - raw[0])
            turning = min(p, raw[1]) < reach or self.span - max(p, raw[1]) < reach
            if abs(p - raw[1]) <= max(1.5, 0.15 * reach) and not turning:
                return "still"
        guess = self.start + v * (t - self.t0)
        n = int(guess // self.span)
        d = min((k * self.span + (p if k % 2 == 0 else self.span - p) for k in range(max(0, n - 1), n + 2)),
                key=lambda c: abs(c - guess))
        # 容差里算上时刻的抖动：delay 的离散里就含着画面滞后的抖动
        tol = self.cfg["track_tol"] + self.speed.err() * (t - self.cur[-1][0]) + 1.5 * v * self.delay.spread()
        if abs(d - guess) > tol:
            if self.lost:
                self._anchor(t, p if p > self.lost[1] else 2 * self.span - p)   # 两帧定方向，重新对上
                self.lost = None
            else:
                self.lost = (t, p)
            return None
        self.lost = None
        self.cur.append((t, d))
        self._refit()
        return None

    def _refit(self):
        self.speed.live = (self.cur[-1][1] - self.cur[0][1], self.cur[-1][0] - self.cur[0][0])
        v = self.speed.value()
        self.t0 = float(np.mean([ti - (di - self.start) / v for ti, di in self.cur]))

    def trim(self, t):
        """丢掉 t 之后收的游标帧：那时游标可能已经停住，只是偏得还不够多、没被认出来。"""
        kept = [c for c in self.cur if c[0] <= t]
        if kept and len(kept) < len(self.cur):
            self.cur = kept
            self._refit()

    def changed(self, view, t):
        """这一帧是不是已经换了回合（色区换了位置，或游标跳回了出发点）。"""
        # 只拿看得清的边缘来比：游标或墨团挡着时，色区看上去会变短，挪开后又变长
        if view.yellow and view.yellow_clear and self.yellow_sure:
            if abs(view.yellow[0] - self.yellow[0]) > 8 or abs(view.yellow[1] - self.yellow[1]) > 8:
                return True
        if view.blue and self.blue:      # 一个回合里蓝区边缘只会往里走
            _, left, right, clear = self.blue
            if clear[0] and view.blue_clear[0] and view.blue[0] < left - 8:
                return True
            if clear[1] and view.blue_clear[1] and view.blue[1] > right + 8:
                return True
        if view.cursor is not None and self.t0 is not None:
            near_start = view.cursor <= self.cfg["start_x"] + self.speed.value() * 0.3
            if near_start and abs(view.cursor - float(self.where(t))) > 60:
                return True
        return False

    def _edges_at(self, ts):
        t_seen, left, right, _ = self.blue
        out = []
        for side, pos, sign in ((0, left, 1.0), (1, right, -1.0)):
            pts = [p for p in self.edges[side] if p[0] >= self.edges[side][-1][0] - 0.6][-4:]   # 只看最近几帧：边缘会中途换速度
            rate = self.cfg["shrink"]            # 量不到时按最快收来算，宁可把窗口估短
            if len(pts) >= 2 and pts[-1][0] - pts[0][0] >= 0.08:
                rate = min(max(sign * _slope(pts), 0.0), self.cfg["shrink"] * 1.15)
            out.append(pos + sign * rate * (ts - t_seen))
        return out

    def plan(self, now, delay, spread):
        """下一次该让点击落在什么时刻。返回 (时刻, 'blue' 或 'yellow')，没有可点的返回 None。"""
        cfg = self.cfg
        if self.t0 is None or self.lost or not self.cur:
            return None
        v = self.speed.value()
        ts = now + delay + cfg["act_lead"] + np.arange(0.0, cfg["horizon"], 0.004)
        x = self.lo + _fold(self.start + v * (ts - self.t0), self.span)
        unsure = np.sqrt((v * spread) ** 2 + (self.speed.err() * (ts - self.cur[-1][0])) ** 2 + cfg["pixel_err"] ** 2)

        def window(left, right, margin, share, cap):
            ok = (x >= left + margin * unsure) & (x <= right - margin * unsure)
            runs = _runs(ok)
            if not runs:
                return None
            a, b = runs[0]
            return float(ts[a] + min(share * (ts[b - 1] - ts[a]), cap))

        sure = self.delay.trusted()      # delay 还没实测够：只打蓝区正中，那里容得下最大的时刻误差
        blue = yellow = None
        if self.blue and now - self.blue[0] <= 0.3:
            left, right = self._edges_at(ts)
            blue = window(left, right, cfg["blue_margin"], *((cfg["blue_aim"], cfg["blue_aim_cap"]) if sure else (0.5, 9.0)))
        if self.yellow and sure:
            yellow = window(self.yellow[0], self.yellow[1], cfg["yellow_margin"], cfg["yellow_aim"], 9.0)
        if yellow is not None and (blue is None or yellow <= blue + cfg["yellow_extra"]):
            return yellow, "yellow"
        return (blue, "blue") if blue is not None else None


class Operator:
    """一个任务建一个；play() 钓一条鱼的小游戏。delay 的实测跨鱼沿用。"""

    def __init__(self, cfg=None):
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.delay = Delay(self.cfg)

    def play(self, io):
        cfg = self.cfg
        begin = io.now()
        speed = Speed(cfg)
        stats = {"frames": 0, "rounds": 0, "clicks": 0, "hit": 0, "crit": 0, "miss": 0}
        rnd = click = recent = pause = last_present = last_hit = None
        last_image = first_present = begin
        grab_cost = 0.1

        def landed(x, stop_t, submit):
            """一击落上了：记命中、记一次 delay 实测，进入定格等下一回合。"""
            nonlocal click, recent, pause, last_hit
            in_yellow = bool(rnd.yellow and rnd.yellow[0] - 2 <= x <= rnd.yellow[1] + 2)
            stats["crit" if in_yellow else "hit"] += 1
            # 只有游标看过两帧以上，「停在哪儿对应什么时刻」才算得准，才拿来当 delay 的实测
            measured = stop_t - submit if submit is not None and len(rnd.cur) >= 2 else None
            if measured is not None:
                self.delay.add(measured)
            rnd.trim(stop_t)
            click = recent = None
            last_hit, pause = stop_t, {"x": x}
            io.trail({"k": "hit", "x": x, "crit": in_yellow,
                      "delay": None if measured is None else round(measured, 4)})
            io.sleep_until(stop_t + cfg["hit_pause"] - grab_cost)   # 下一帧正好落在新回合开头

        def done(result):
            speed.commit()
            out = {"result": result, "seconds": round(io.now() - begin, 3), **stats,
                   "speed": round(speed.value(), 1) if speed.known() else None,
                   "delay": round(self.delay.value(), 4), "delay_spread": round(self.delay.spread(), 4)}
            io.trail({"k": "end", **out})
            return out

        while True:
            if io.stopping():
                return done("stopped")
            img, t_req, t = io.grab()
            if t - begin > cfg["max_seconds"]:
                return done("timeout")
            if img is None:
                if t - last_image > cfg["blind_seconds"]:
                    return done("blind")
                continue
            last_image = t
            grab_cost += 0.3 * ((t - t_req) - grab_cost)
            if cfg["delay"] is None:
                self.delay.prior = cfg["tap_lag"] + cfg["frame_age"] * grab_cost
            view = read_bar(img, cfg)
            stats["frames"] += 1
            io.trail({"k": "f", "req": round(t_req - begin, 4), "got": round(t - begin, 4),
                      "cur": view.cursor, "blue": view.blue, "yel": view.yellow})

            if not view.present:
                if last_present is None:
                    if t - begin > cfg["bar_wait"]:
                        return done("no_bar")
                elif t - last_present >= cfg["end_absent"]:
                    # 最后一击落上后约 0.15 秒条就消失，常常来不及看到游标停住：那一击瞄的时刻挨着条消失，就按落上了算
                    owner = click or recent
                    if owner and -(grab_cost + 0.15) <= last_present - owner["aim"] <= cfg["catch_gap"]:
                        last_hit = owner["aim"]
                    if last_hit is None or last_present - last_hit > cfg["catch_gap"]:
                        return done("lost")
                    # 倒计时归零时条也是这样直接消失。没点中的回合每个最多扣 1 秒；按最坏算，
                    # 倒计时还不可能走完就是钓上了，否则分不清，交给外面认收获弹窗
                    spoiled = max(0, stats["rounds"] - 1 - stats["hit"] - stats["crit"])
                    return done("caught" if last_present < first_present + cfg["countdown"] - spoiled - 0.5 else "unknown")
                continue
            if last_present is None:
                first_present = t
            last_present = t

            if pause:                              # 命中后的定格：等游标挪窝或色区换位置
                still = view.cursor is None or abs(view.cursor - pause["x"]) <= 6
                if still and not rnd.changed(view, t):
                    continue
                pause = rnd = None
            if rnd is None or rnd.changed(view, t):
                speed.commit()
                rnd, click, recent = Round(cfg, speed, self.delay), None, None
                stats["rounds"] += 1

            if click:                              # 这一击见分晓之前的帧不拿来修模型：游标可能已经停了
                verdict = self._settle(click, rnd, view, t)
                if verdict == "wait":
                    continue
                if verdict != "miss":
                    landed(view.cursor, verdict, click["submit"])
                    continue
                stats["miss"] += 1
                recent, click = click, None
                io.trail({"k": "miss", "got": round(t - begin, 4)})
            if rnd.add(view, t) == "still":
                # 游标连着两帧不动：有一击落上了，哪怕刚才已经把它当成没点中（delay 估得太偏时会这样）
                near = recent["aim"] if recent else t
                landed(view.cursor, rnd.when(view.cursor, near), recent["submit"] if recent else None)
                continue

            delay = self.delay.value()
            target = rnd.plan(io.now(), delay, self.delay.spread())
            if target is None:
                continue
            aim, kind = target
            submit = aim - delay
            if submit - io.now() > grab_cost + cfg["commit_slack"]:
                continue                           # 来得及再看一眼：重新认、重新算
            io.sleep_until(submit)
            if io.stopping():
                return done("stopped")
            t_submit, t_done, ok = io.hit()
            stats["clicks"] += 1
            io.trail({"k": "c", "submit": round(t_submit - begin, 4), "done": round(t_done - begin, 4),
                      "aim": round(t_submit + delay - begin, 4), "kind": kind, "ok": bool(ok)})
            if ok:
                click = {"submit": t_submit, "aim": t_submit + delay}

    def _settle(self, click, rnd, view, t):
        """上一击落没落上。只比相邻两帧：游标没动就是落上了（返回它停住的时刻）；过了该生效的时刻还在走就是没点中。

        不拿「游标离模型多远」来判——画面滞后一抖，单帧位置就能差出十几像素，而停住的游标两帧必然重合。
        """
        prev, click["seen"] = click.get("seen"), None
        if view.cursor is None or rnd.t0 is None:
            return "miss" if t > click["aim"] + 0.6 else "wait"
        click["seen"] = (t, view.cursor)
        if prev is None:
            return "wait"
        lo, hi = self.cfg["turn"]
        reach = rnd.speed.value() * (t - prev[0])
        moved = abs(view.cursor - prev[1])
        turning = min(view.cursor, prev[1]) - lo < reach or hi - max(view.cursor, prev[1]) < reach
        if moved <= max(1.5, 0.15 * reach):
            return "wait" if turning else rnd.when(view.cursor, click["aim"])   # 折返处来回一趟也像没动，再看一帧
        late = prev[0] > click["aim"] + 3 * self.delay.spread() + 0.05
        return "miss" if late else "wait"
