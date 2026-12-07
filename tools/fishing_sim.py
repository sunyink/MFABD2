"""钓鱼小游戏模拟器：给 agent/utils/fishing_operator.py 离线整局跑用。

规则照 2026-12-07 两段 PC 录像量到的写（priv doc/agent/fishing_v2/evidence/2026-12-07-pc-video 与 -fail）：
回合开始游标从 x=512 向右匀速走、到两端折返；蓝区往里收，收没后 0.1 秒判 FAIL 并立刻开下一回合；
点在蓝区或黄区里游标停住，0.5 秒后开下一回合；点在外面什么都不发生；倒计时 15 秒，归零判定条消失。
没量到的地方是这里自己定的：一条鱼要几击、黄区一击顶几击、FAIL 扣秒的概率、色区怎么摆。

SimIO 用虚拟时钟，取帧耗时、画面滞后、点击生效延迟都按给定的均值与抖动抽；画面真的画成 1280×720 的图。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np

# 录像里量到的真实回合：[蓝区左, 蓝区右, 左边收速, 右边收速, 黄区左, 黄区右]。
# 这份数据不随仓库发布，用环境变量 MFABD2_FISHING_ROUNDS 指到那个 JSON；没给就是 None，Game 改成自己随机摆色区。
_ROUNDS_FILE = os.environ.get("MFABD2_FISHING_ROUNDS")
REAL_ROUNDS = json.loads(Path(_ROUNDS_FILE).read_text(encoding="utf-8"))["rounds"] if _ROUNDS_FILE else None

LO, HI, START = 510.0, 821.0, 512.0
BAND = (482, 618, 371, 26)
SHRINK = 41.5
BG = (104, 96, 57)                 # BGR
BLUE, BLUE_DARK = (255, 176, 50), (170, 110, 40)
YELLOW, WHITE, HALO, INK = (100, 215, 255), (255, 255, 255), (235, 225, 190), (20, 20, 20)
DECOR = (723, 742)                 # 条里两处固定的白色装饰，比游标矮


class Game:
    """一条鱼的小游戏。时刻是游戏自己的时钟（秒）。"""

    def __init__(self, rng, t_bar=0.0, speed=209.0, hp=3, crit_power=3, fail_cost=0.67, ink=False,
                 rounds=REAL_ROUNDS, width=(76.0, 163.0)):
        """rounds 给了就每回合从里面抽一个；给 None 则按 width 自己随机摆（会摆出游标赶不到的回合）。"""
        self.rng, self.speed, self.hp, self.crit_power = rng, speed, hp, crit_power
        self.fail_cost, self.ink, self.rounds, self.width = fail_cost, ink, rounds, width
        self.t_bar, self.t_end = t_bar, t_bar + 15.0
        self.now = t_bar
        self.clicks = []           # 还没生效的点击时刻
        self.frozen = None         # (停住的 x, 蓝区, 解冻时刻)
        self.result = None         # 'caught' / 'lost'
        self.gone = None           # 判定条消失的时刻
        self.log = []              # (时刻, 'hit'/'crit'/'miss'/'fail')
        self._round(t_bar)

    def _round(self, t):
        rng = self.rng
        if self.rounds is not None:
            left, right, rate_l, rate_r, yl, yr = self.rounds[int(rng.integers(len(self.rounds)))]
            self._set(t, left, right, [rate_l, rate_r], yl, yr)
            return
        w = rng.uniform(*self.width)
        left = rng.uniform(LO + 20, HI - 15 - w)
        yw = rng.uniform(13, 33)
        kind = rng.choice(["touch", "far", "inside"], p=[0.6, 0.25, 0.15])
        rates = [SHRINK, SHRINK]
        if kind == "inside" and w > yw + 20:
            yl = rng.uniform(left + 5, left + w - yw - 5)
        elif kind == "far":
            room_r, room_l = HI - 10 - (left + w + 40) - yw, (left - 40 - yw) - (LO + 10)
            if room_r > 0 and (room_l <= 0 or rng.random() < 0.5):
                yl = left + w + 40 + rng.uniform(0, room_r)
            elif room_l > 0:
                yl = LO + 10 + rng.uniform(0, room_l)
            else:
                yl = left + w
        else:
            right_side = rng.random() < 0.5
            yl = left + w if right_side else left - yw
            if rng.random() < 0.8:
                rates[1 if right_side else 0] = 0.0      # 贴着黄区的那条边不动
        self._set(t, left, left + w, rates, yl, yl + yw)

    def _set(self, t, left, right, rates, yl, yr):
        self.t0, self.blue0, self.rates, self.yellow = t, (left, right), rates, (yl, yr)
        self.ink_span = None
        if self.ink and self.rng.random() < 0.5:
            a = self.rng.uniform(LO + 40, HI - 140)
            self.ink_span = (a, a + self.rng.uniform(60, 110), t + 0.2, t + 2.7)
        self.t_fail = t + (right - left) / sum(rates) + 0.1

    def cursor(self, t):
        m = (START - LO + self.speed * (t - self.t0)) % (2 * (HI - LO))
        return LO + (m if m <= HI - LO else 2 * (HI - LO) - m)

    def blue(self, t):
        left = self.blue0[0] + self.rates[0] * (t - self.t0)
        right = self.blue0[1] - self.rates[1] * (t - self.t0)
        return (left, right) if right > left else None

    def click(self, t):
        self.clicks.append(t)
        self.clicks.sort()

    def advance(self, t):
        while self.gone is None or self.now < self.gone:
            events = [(self.t_end, "timeout")]
            if self.gone is not None:
                events.append((self.gone, "gone"))
            if self.clicks:
                events.append((self.clicks[0], "click"))
            if self.frozen:
                events.append((self.frozen[2], "thaw"))
            elif self.result is None:
                events.append((self.t_fail, "fail"))
            when, what = min(events)
            if when > t:
                break
            self.now = when
            if what == "click":
                self.clicks.pop(0)
                self._click(when)
            elif what == "thaw":
                self.frozen = None
                self._round(when)
            elif what == "fail":
                self.log.append((when, "fail"))
                if self.rng.random() < self.fail_cost:
                    self.t_end -= 1.0
                self._round(when)
            elif what == "timeout":
                self.result, self.gone = self.result or "lost", when
            else:
                break
        self.now = max(self.now, t)

    def _click(self, t):
        if self.frozen or self.result:
            return
        x, blue = self.cursor(t), self.blue(t)
        crit = self.yellow[0] <= x <= self.yellow[1]
        if not crit and not (blue and blue[0] <= x <= blue[1]):
            self.log.append((t, "miss"))
            return
        self.log.append((t, "crit" if crit else "hit"))
        self.hp -= self.crit_power if crit else 1
        pause = 0.75 if self.ink_span and self.ink_span[2] <= t <= self.ink_span[3] else 0.5
        self.frozen = (x, blue, t + pause)
        if self.hp <= 0:
            self.result, self.gone = "caught", t + 0.15

    def look(self, t):
        """t 时刻画面上有什么。先 advance(t)。"""
        self.advance(t)
        if t < self.t_bar or (self.gone is not None and t >= self.gone):
            return None
        if self.frozen:
            return {"cursor": self.frozen[0], "blue": self.frozen[1], "yellow": self.yellow, "ink": None}
        ink = self.ink_span[:2] if self.ink_span and self.ink_span[2] <= t <= self.ink_span[3] else None
        return {"cursor": self.cursor(t), "blue": self.blue(t), "yellow": self.yellow, "ink": ink}


def paint(frame, scene, decor=True):
    """把 look() 的结果画进整屏图的色区带。"""
    x0, y0, w, h = BAND
    band = frame[y0:y0 + h, x0:x0 + w]
    band[:] = (0, 0, 0)
    if scene is None:
        return frame
    band[:] = BG

    def span(lo, hi):
        return max(0, int(round(lo)) - x0), min(w, int(round(hi)) - x0)

    if scene["blue"]:
        a, b = span(*scene["blue"])
        if b > a:
            cols, rows = np.meshgrid(np.arange(a, b), np.arange(h))
            band[:, a:b] = np.where((((cols + rows) % 8) < 3)[..., None], BLUE_DARK, BLUE)
    a, b = span(*scene["yellow"])
    band[:, a:b] = YELLOW
    if decor:
        for x in DECOR:
            band[4:h - 4, x - x0:x - x0 + 2] = WHITE
    c = int(round(scene["cursor"])) - x0
    band[:, max(0, c - 4):c + 5] = HALO
    band[:, max(0, c - 2):c + 3] = WHITE
    if scene["ink"]:
        a, b = span(*scene["ink"])
        band[:, a:b] = INK
    return frame


class SimIO:
    """虚拟时钟上的取帧与点击。grab/hit 的耗时、画面滞后、点击生效延迟都带抖动。"""

    def __init__(self, game, rng, grab=(0.17, 0.02), stale=0.02, tap=(0.06, 0.01), tap_block=0.055,
                 sleep_err=0.002, lose_frame=0.0, stop_at=None, blind_from=None, shot_at=(0.1, 0.3)):
        """shot_at：画面是取帧这段时间里哪一刻的（占取帧耗时的比例，0 是刚请求时，1 是返回时），每帧在这区间里抽。"""
        self.game, self.rng, self.shot_at = game, rng, shot_at
        self.grab_cost, self.stale, self.tap, self.tap_block = grab, stale, tap, tap_block
        self.sleep_err, self.lose_frame, self.stop_at, self.blind_from = sleep_err, lose_frame, stop_at, blind_from
        self.t = game.t_bar - rng.uniform(0.2, 0.6)        # 提竿到判定条出现之间
        self.frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        self.lines = []
        self.true_delays = []
        self._age = 0.0

    def now(self):
        return self.t

    def sleep_until(self, t):
        if t > self.t:
            self.t = t + abs(self.rng.normal(0.0, self.sleep_err))

    def stopping(self):
        return self.stop_at is not None and self.t >= self.stop_at

    def grab(self):
        t_req = self.t
        cost = max(0.004, self.rng.normal(*self.grab_cost))
        self.t += cost
        if (self.blind_from is not None and t_req >= self.blind_from) or self.rng.random() < self.lose_frame:
            return None, t_req, self.t
        self._age = cost * (1.0 - self.rng.uniform(*self.shot_at)) + self.stale   # 取帧途中某一刻的画面，再加固定滞后
        return paint(self.frame, self.game.look(self.t - self._age)), t_req, self.t

    def hit(self):
        t_submit = self.t
        lag = max(0.0, self.rng.normal(*self.tap))
        self.game.click(t_submit + lag)
        self.true_delays.append(lag + self._age)
        self.t += self.tap_block
        return t_submit, self.t, True

    def trail(self, line):
        self.lines.append(line)
