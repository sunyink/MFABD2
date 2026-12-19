"""钓鱼小游戏模拟器：给 agent/fishing/fishing_operator.py 离线整局跑用。

规则照 2026-12-07 两段 PC 录像量到的写：回合开始游标从左端向右匀速走、到两端折返；蓝区往里收，收没后 0.1 秒
判 FAIL 并立刻开下一回合；点在蓝区或黄区里游标停住、出 HIT 或 CRITICAL，0.5 秒后开下一回合；点在外面出 MISS、
游标照走；判定字只停留 0.17 秒左右；左边的倒计时圆圈在判定条消失前一直在。
攻略里写、录像没量到的：点空扣 1 秒；锁定（蓝区变灰、不收、只能打黄区）；牙口（那一段点了无效，5 秒内没打中扣 2 秒）。
冰冻照 2026-12 两端实跑的留痕与样本写：冰晶罩住游标、钉在原地，点够下数当场解冻、游标从原地朝原方向接着走；冻着时点不出字，
蓝区照收、照样 FAIL，换了回合冰晶还在原处；不点要好几秒才自己解开。点到只剩「1」冰晶变小（矮到伸不出条槽），解开后小冰晶连同「0」还留一小会儿
（2026-12-16 PC 实跑的样本）。认了一下之后 0.15 秒里再点不算；数字从 2 变 1 时冰晶先碎开闪 80 毫秒，这期间没有数字（2026-12-18 安卓实跑）。
隐形指针也照实跑的留痕写：到了时候，下一次刷新回合起游标整根看不见一两秒，别的照常（色区照收，游标照常从左端起步、照常能点中）。
这里自己定的：一条鱼要几击、FAIL 扣秒的概率、色区怎么摆、各种东西画成什么颜色。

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
RING = (446, 611, 39)              # 圆心 x, y, 半径
TEXT = (560, 528, 160, 28)
SHRINK = 41.5
FULL = 180.0                       # 回合开始时蓝区的宽（PC；安卓 216）。黄区画在它上面，盖住的部分看不见
# 颜色都是 BGR
BG = (104, 96, 57)
BLUE, BLUE_DARK = (255, 176, 50), (255, 150, 20)
YELLOW, WHITE, HALO, INK = (100, 215, 255), (255, 255, 255), (150, 180, 190), (20, 20, 20)
GRAY, GRAY_DARK, TEETH, ODD = (150, 150, 150), (120, 120, 120), (40, 30, 220), (200, 60, 200)
ICE, ICE_DIGIT = (255, 222, 155), (40, 30, 230)    # 冰晶：亮的青蓝（色相 100）；上面数字的红边
ICE_BODY, ICE_TIP = (17, 12), (8, 9)               # 冰晶在色区带里左右各多宽；伸到条槽上方的尖顶左右各多宽（照 PC 样本）
ICE_SMALL, ICE_LINGER = 7, 0.3                     # 只剩「1」时的小冰晶左右各多宽；解开后它连同「0」再留几秒
ICE_COOLDOWN, ICE_FLASH = 0.15, 0.08               # 认了一下之后这么久以内再点不算；变小时碎开闪这么久
OVER = 12                                          # 牙口的上颚、冰晶的尖顶伸到色区带上方这么多行
BORDER_RED, CURSOR_RED, SWIRL = (60, 60, 230), (140, 120, 250), (215, 210, 205)     # 龙卷：条槽边框、红色细线游标、旋涡
SWIRL_HALF = 28
RING_GREEN, RING_RED, RING_DARK = (158, 255, 61), (92, 76, 182), (30, 25, 20)
GLOW = {"crit": (40, 150, 255), "hit": (255, 100, 100), "fail": (50, 40, 230), "miss": None}
DECOR = (723, 742)                 # 条里两处固定的白色装饰，比游标矮


class Game:
    """一条鱼的小游戏。时刻是游戏自己的时钟（秒）。"""

    def __init__(self, rng, t_bar=0.0, speed=209.0, hp=3, crit_power=2, fail_cost=0.67, miss_cost=1.0, seconds=15.0,
                 rounds=REAL_ROUNDS, width=(FULL, FULL), text_for=0.17, ink=False, lock=False, teeth=False,
                 odd=None, ring_flash=0.0, speed_change=None, tornado=None, hide_text=0.0, late_text=None,
                 yellow=(13, 33), freeze=None, halo=0.0, ghost=None):
        """rounds 给了就每回合从里面抽一个；给 None 则自己随机摆（蓝区起始宽按 width 抽，默认就是实测的那一个宽度；会摆出游标赶不到的回合）。
        odd：条上一段认不得的东西 (左, 右)；ring_flash：点空或 FAIL 后圆圈被飞线挡住的概率；
        speed_change：(判定条出现后几秒, 倍数)，游标中途变速；
        tornado：(判定条出现后几秒起, 几秒止)，这期间条槽边框变红、游标变成套着旋涡的红线；
        hide_text：HIT、CRITICAL 的字被挡住看不见的概率（警示牌正好压在上面）；
        late_text：(哪种字, 晚几秒)，打中后本来的字看不见，过一会儿冒出一个错的（淡出的字被认错）。
        yellow：自己随机摆色区时黄区多宽（最窄, 最宽）；安卓第三章实测有只有 7–8 px 的。
        freeze：(判定条出现后几秒冻住, 要点几下, 不点的话几秒后自己解开)。正在命中后的停顿里就等新回合开始再冻。
        halo：黄区的判定范围比画出来的每头宽出多少像素（实机约 4–5）。
        ghost：(判定条出现后几秒起, 一次看不见几秒, 隔几秒再来一次或 None[, 露面几秒])。到了时候，从下一次刷新回合那一刻起游标看不见；
        给了第四项，就是新回合开头先露面这么一小会儿再消失。
        """
        self.rng, self.hp, self.crit_power = rng, hp, crit_power
        self.fail_cost, self.miss_cost, self.text_for = fail_cost, miss_cost, text_for
        self.ink, self.lock, self.teeth, self.odd, self.ring_flash = ink, lock, teeth, odd, ring_flash
        self.rounds, self.width, self.yellow_width = rounds, width, yellow
        self.t_bar, self.t_end = t_bar, t_bar + seconds
        self.now = t_bar
        self.speed = speed
        self.change = None if speed_change is None else (t_bar + speed_change[0], speed_change[1])
        self.tornado = None if tornado is None else (t_bar + tornado[0], t_bar + tornado[1])
        self.hide_text, self.late_text = hide_text, late_text
        self.freeze, self.halo = freeze, halo
        self.ghost = ghost
        self.ghost_at = None if ghost is None else t_bar + ghost[0]
        self.ghost_from = self.ghost_until = None      # 游标从几时到几时看不见
        self.freeze_at = None if freeze is None else t_bar + freeze[0]
        self.ice = None            # 冻着时：[游标钉在哪, 它的路程, 还要点几下, 几时自己解开]
        self.ice_gone = None       # 刚解开：(冰晶原来在哪, 残影留到几时)
        self.ice_tap = -9.0        # 冻着时上一次算数的点击是几时
        self.ice_flash = -9.0      # 冰晶碎开闪到几时
        self.clicks = []           # 还没生效的点击时刻
        self.frozen = None         # (停住的 x, 蓝区, 解冻时刻)
        self.result = None         # 'caught' / 'lost'
        self.gone = None           # 判定条消失的时刻
        self.text = None           # (出现时刻, 哪种字)
        self.flash = None          # 圆圈被挡到几时
        self.bite = None           # 牙口：(左, 右, 出现时刻, 到期时刻)
        self.bite_at = t_bar + rng.uniform(0.3, 1.5) if teeth else None
        self.log = []              # (时刻, 'hit'/'crit'/'miss'/'fail'/'void'/'bitten')
        self._round(t_bar)

    # —— 回合 ——
    def _round(self, t):
        rng = self.rng
        if self.ghost_at is not None and t >= self.ghost_at and t > self.t_bar:
            self.ghost_from = t + (self.ghost[3] if len(self.ghost) > 3 else 0.0)
            self.ghost_until = self.ghost_from + self.ghost[1]
            self.ghost_at = None if self.ghost[2] is None else self.ghost_at + self.ghost[2]
            self.log.append((t, "ghost"))
        self.ref = (t, START - LO)                     # 游标：从这个时刻、这个路程起按当前速度走
        if self.rounds is not None:
            left, right, rate_l, rate_r, yl, yr = self.rounds[int(rng.integers(len(self.rounds)))]
            # 录像里量的是看得见的那一段：挨着黄区、量出来「不动」的那条边其实钻在黄区底下，照样在收。
            # 这种回合按起始宽度把它补回去。两边都量到在动的是开打一会儿之后才量的，中点不变、宽度也补回起始的那么宽
            # （实测：同一条鱼每回合蓝区起始一样宽）
            if min(rate_l, rate_r) < 0.5 * SHRINK:
                if rate_l > rate_r:
                    right = left + FULL
                else:
                    left = right - FULL
            else:
                left, right = (left + right - FULL) / 2.0, (left + right + FULL) / 2.0
            self._set(t, left, right, [SHRINK, SHRINK], yl, yr)
            return
        w = rng.uniform(*self.width)
        left = rng.uniform(LO + 20, HI - 15 - w)
        yw = rng.uniform(*self.yellow_width)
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
        else:                                            # 黄区压在蓝区的一条边上：那条边在黄区底下，看不见
            right_side = rng.random() < 0.5
            over = rng.uniform(0.0, yw)
            yl = left + w - over if right_side else left - yw + over
        self._set(t, left, left + w, rates, yl, yl + yw)

    def _set(self, t, left, right, rates, yl, yr, lock=None):
        self.t0, self.blue0, self.rates, self.yellow = t, (left, right), rates, (yl, yr)
        self.ink_span = None
        if self.ink and self.rng.random() < 0.5:
            a = self.rng.uniform(LO + 40, HI - 140)
            self.ink_span = (a, a + self.rng.uniform(60, 110), t + 0.2, t + 2.7)
        self.locked = lock                               # (锁住的起、止时刻)：这期间蓝区变灰、不收
        if lock is None and self.lock and self.rng.random() < 0.6:
            a = t + self.rng.uniform(0.2, 0.8)
            self.locked = (a, a + 3.0)
        shrink = (right - left) / sum(rates)
        held = self.locked[1] - self.locked[0] if self.locked and self.locked[0] < t + shrink else 0.0
        self.t_fail = t + shrink + held + 0.1

    def _shrunk(self, t):
        """到 t 为止蓝区实际收了多久（锁住的那段不算）。"""
        held = 0.0
        if self.locked:
            held = max(0.0, min(t, self.locked[1]) - self.locked[0])
        return t - self.t0 - held

    def is_locked(self, t):
        return bool(self.locked and self.locked[0] <= t < self.locked[1])

    def cursor(self, t):
        if self.ice:
            return self.ice[0]
        t_ref, s_ref = self.ref
        m = (s_ref + self.speed * (t - t_ref)) % (2 * (HI - LO))
        return LO + (m if m <= HI - LO else 2 * (HI - LO) - m)

    def blue(self, t):
        left = self.blue0[0] + self.rates[0] * self._shrunk(t)
        right = self.blue0[1] - self.rates[1] * self._shrunk(t)
        return (left, right) if right > left else None

    # —— 推进 ——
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
            if self.change:
                events.append((self.change[0], "change"))
            if self.bite_at is not None and self.result is None:
                events.append((self.bite_at, "bite"))
            if self.bite:
                events.append((self.bite[3], "bitten"))
            if self.freeze_at is not None and self.result is None:
                events.append((self.freeze_at, "freeze"))
            if self.ice:
                events.append((self.ice[3], "melt"))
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
            elif what == "freeze":
                if self.frozen:                          # 命中后的停顿里：等新回合开始再冻
                    self.freeze_at = self.frozen[2] + 0.05
                else:
                    t_ref, s_ref = self.ref
                    self.ice = [self.cursor(when), s_ref + self.speed * (when - t_ref), self.freeze[1], when + self.freeze[2]]
                    self.log.append((when, "frozen"))
                    self.freeze_at = None
            elif what == "melt":
                self._melt(when)
            elif what == "change":                       # 变速：从这一刻的位置接着走
                if not self.frozen and not self.ice:
                    t_ref, s_ref = self.ref
                    self.ref = (when, s_ref + self.speed * (when - t_ref))
                self.speed *= self.change[1]
                self.change = None
            elif what == "bite":
                a = self.rng.uniform(LO + 30, HI - 70)
                self.bite, self.bite_at = (a, a + 34.0, when, when + 5.0), None
            elif what == "bitten":                       # 牙口到期还没打中：扣 2 秒
                self.log.append((when, "bitten"))
                self.t_end -= 2.0
                self.bite = None
            elif what == "thaw":
                self.frozen = None
                self._round(when)
            elif what == "fail":
                self.log.append((when, "fail"))
                self.text = (when, "fail")
                self._dazzle(when)
                if self.rng.random() < self.fail_cost:
                    self.t_end -= 1.0
                self._round(when)
            elif what == "timeout":
                self.result, self.gone = self.result or "lost", when
            else:
                break
        self.now = max(self.now, t)

    def _dazzle(self, t):
        if self.rng.random() < self.ring_flash:
            self.flash = t + 0.12

    def _melt(self, t):
        """解冻：游标从钉住的地方朝原来的方向接着走。"""
        self.ice_gone = (self.ice[0], t + ICE_LINGER)
        self.ref, self.ice = (t, self.ice[1]), None
        self.log.append((t, "melted"))

    def _click(self, t):
        if self.frozen or self.result:
            return
        if self.ice:                                     # 冻着：点一下数字减一，什么字都不出；点够了当场解冻
            if t - self.ice_tap < ICE_COOLDOWN:
                self.log.append((t, "ice_ignored"))      # 离上一下太近：不算
                return
            self.log.append((t, "ice"))
            self.ice_tap = t
            self.ice[2] -= 1
            if self.ice[2] == 1:
                self.ice_flash = t + ICE_FLASH
            if self.ice[2] <= 0:
                self._melt(t)
            return
        x, blue = self.cursor(t), self.blue(t)
        if self.bite and self.bite[0] <= x <= self.bite[1]:
            self.log.append((t, "void"))                 # 点在牙口上：无效，什么字都不出
            return
        crit = self.yellow[0] - self.halo <= x <= self.yellow[1] + self.halo
        in_blue = bool(blue and blue[0] <= x <= blue[1]) and not self.is_locked(t)
        if not crit and not in_blue:
            self.log.append((t, "miss"))
            self.text = (t, "miss")
            self.t_end -= self.miss_cost
            self._dazzle(t)
            return
        kind = "crit" if crit else "hit"
        self.log.append((t, kind))
        self.text = None if self.rng.random() < self.hide_text else (t, kind)
        if self.late_text:
            self.text = (t + self.late_text[1], self.late_text[0])
        self.bite = None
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
        scene = {"ring": not (self.flash and t < self.flash), "left": self.t_end - t, "odd": self.odd,
                 "tornado": bool(self.tornado and self.tornado[0] <= t < self.tornado[1]),
                 "text": self.text[1] if self.text and self.text[0] <= t < self.text[0] + self.text_for else None,
                 "teeth": self.bite[:2] if self.bite else None, "yellow": self.yellow, "ink": None,
                 "ice": ((self.ice[0], self.ice[2], t < self.ice_flash) if self.ice
                         else (self.ice_gone[0], 0, False) if self.ice_gone and t < self.ice_gone[1] else None),
                 "ghost": bool(self.ghost_until is not None and self.ghost_from <= t < self.ghost_until),
                 "gray": self.is_locked(t)}
        if self.frozen:
            scene.update(cursor=self.frozen[0], blue=self.frozen[1])
        else:
            scene.update(cursor=self.cursor(t), blue=self.blue(t))
            if self.ink_span and self.ink_span[2] <= t <= self.ink_span[3]:
                scene["ink"] = self.ink_span[:2]
        return scene


_YS, _XS = np.mgrid[RING[1] - RING[2]:RING[1] + RING[2] + 1, RING[0] - RING[2]:RING[0] + RING[2] + 1]
_D2 = (_YS - RING[1]) ** 2 + (_XS - RING[0]) ** 2
_ANGLE = np.mod(np.arctan2(_XS - RING[0], RING[1] - _YS), 2 * np.pi)          # 从正上方顺时针


def _paint_ring(frame, scene, seconds=15.0):
    box = frame[_YS[0, 0]:_YS[-1, 0] + 1, _XS[0, 0]:_XS[0, -1] + 1]
    box[:] = (0, 0, 0)
    if scene is None or not scene["ring"]:
        return
    share = min(1.0, max(0.0, scene["left"] / seconds))
    color = RING_RED if scene["left"] <= 3.0 else RING_GREEN
    box[_D2 <= RING[2] ** 2] = RING_DARK
    box[(_D2 >= 31 ** 2) & (_D2 <= 36 ** 2) & (_ANGLE <= share * 2 * np.pi)] = color
    c = RING[2]
    box[c - 8:c + 8, c - 8:c + 8] = color              # 中间的数字


def _paint_text(frame, scene):
    x, y, w, h = TEXT
    box = frame[y:y + h, x:x + w]
    box[:] = (0, 0, 0)
    kind = scene and scene["text"]
    if not kind:
        return
    if kind == "fail":
        box[8:22, 50:110] = GLOW["fail"]
        box[12:18, 60:100] = WHITE
        return
    a, b = {"crit": (20, 140), "hit": (62, 98), "miss": (58, 102)}[kind]      # 字有多宽：CRITICAL 八个字母，伸到字区两翼
    box[10:24, a:b] = WHITE
    if GLOW[kind]:
        box[24:28, a:b] = GLOW[kind]


def paint(frame, scene, decor=True):
    """把 look() 的结果画进整屏图：圆圈、判定字、色区带。"""
    _paint_ring(frame, scene)
    _paint_text(frame, scene)
    x0, y0, w, h = BAND
    band = frame[y0:y0 + h, x0:x0 + w]
    band[:] = (0, 0, 0)
    frame[y0 - OVER:y0 - 1, x0:x0 + w] = (0, 0, 0)     # 条槽上边框那几行
    if scene is None:
        return frame
    band[:] = BG
    tornado = scene.get("tornado")
    if tornado:
        frame[y0 - 5:y0 - 3, x0 + 8:x0 + w - 8] = BORDER_RED

    def span(lo, hi):
        return max(0, int(round(lo)) - x0), min(w, int(round(hi)) - x0)

    if scene["blue"]:
        a, b = span(*scene["blue"])
        if b > a:
            cols, rows = np.meshgrid(np.arange(a, b), np.arange(h))
            stripe = (((cols + rows) % 8) < 3)[..., None]
            band[:, a:b] = np.where(stripe, GRAY_DARK, GRAY) if scene["gray"] else np.where(stripe, BLUE_DARK, BLUE)
    a, b = span(*scene["yellow"])
    band[:, a:b] = YELLOW
    if decor:
        for x in DECOR:
            band[4:h - 4, x - x0:x - x0 + 2] = WHITE
    if scene["odd"]:
        a, b = span(*scene["odd"])
        band[:, a:b] = ODD
    if scene["teeth"]:
        a, b = span(*scene["teeth"])
        band[:, a:b] = TEETH
        frame[y0 - OVER:y0 - 2, x0 + a:x0 + b] = WHITE   # 上颚那排白牙伸到条槽上方
    c = int(round(scene["cursor"])) - x0
    if scene.get("ghost"):                             # 隐形指针：游标整根不画
        pass
    elif tornado:                                      # 红色细线，外面一团半透明的旋涡：盖住八成的行，底下的颜色读不出来
        band[:, max(0, c - 1):c + 1] = CURSOR_RED
        band[np.arange(h) % 5 < 4, max(0, c - SWIRL_HALF):c + SWIRL_HALF + 1] = SWIRL
    else:
        band[:, max(0, c - 4):c + 5] = HALO
        band[:, max(0, c - 1):c + 2] = WHITE
    if scene.get("ice") and scene["ice"][1] >= 2:      # 冰晶罩住游标：身子在色区带里，尖顶伸到上方，正中一个红边白心的数字
        a, b = span(scene["ice"][0] - ICE_BODY[0], scene["ice"][0] + ICE_BODY[1])
        band[:, a:b] = ICE
        a, b = span(scene["ice"][0] - ICE_TIP[0], scene["ice"][0] + ICE_TIP[1])
        frame[y0 - OVER:y0 - 2, x0 + a:x0 + b] = ICE
        band[5:h - 5, max(0, c - 4):c + 4] = ICE_DIGIT
        band[7:h - 7, max(0, c - 2):c + 2] = WHITE
    elif scene.get("ice"):                             # 只剩「1」、或刚解开还留着「0」：小冰晶，矮到伸不出条槽，顶上一点红
        k = int(round(scene["ice"][0])) - x0           # 冰晶钉在原处；游标解开后已经走开了
        band[:, max(0, k - ICE_SMALL):k + ICE_SMALL] = ICE
        frame[y0 - 9:y0 - 2, x0 + max(0, k - 2):x0 + k + 2] = ICE_DIGIT
        if len(scene["ice"]) > 2 and scene["ice"][2]:  # 正碎开：一团冰色，没有数字，中间一道白
            frame[y0 - 9:y0 - 2, x0 + max(0, k - 2):x0 + k + 2] = ICE
            band[:, max(0, k - 1):k + 1] = WHITE
        elif scene["ice"][1] == 1:                     # 「1」：窄窄一竖
            band[9:h - 4, max(0, k - 2):k + 2] = ICE_DIGIT
            band[11:h - 6, max(0, k - 1):k + 1] = WHITE
        else:                                          # 「0」：一圈，宽
            band[5:h - 5, max(0, k - 5):k + 6] = ICE_DIGIT
            band[7:h - 7, max(0, k - 3):k + 4] = WHITE
    if scene["ink"]:
        a, b = span(*scene["ink"])
        band[:, a:b] = INK
    return frame


class SimIO:
    """虚拟时钟上的取帧与点击。取帧与点击的耗时、画面滞后、点击生效延迟都带抖动。"""

    def __init__(self, game, rng, grab=(0.17, 0.02), stale=0.02, tap=(0.06, 0.01), tap_block=0.055,
                 sleep_err=0.002, lose_frame=0.0, lose_tap=0.0, stop_at=None, blind_from=None, shot_at=(0.1, 0.3),
                 down=(0.025, 0.004), up=(0.006, 0.003), up_block=0.011):
        """shot_at：画面是取帧这段时间里哪一刻的（占取帧耗时的比例，0 是刚请求时，1 是返回时），每帧在这区间里抽。
        lose_tap：点击没进游戏的概率。
        down、up、up_block 是「先按下、到点松开」（press）用的：按下这一步要多久、松开提交后多久生效（都是均值与抖动），松开这一步占多久。
        游戏在松开时判定，所以 tap 的生效延迟里含着按下与按住的那几段，press 的只有松开那一小段。"""
        self.game, self.rng, self.shot_at = game, rng, shot_at
        self.grab_cost, self.stale, self.tap_lag, self.tap_block = grab, stale, tap, tap_block
        self.down_cost, self.up_lag, self.up_block = down, up, up_block
        self.holds = []                                    # press 每次实际按住了多久（按下完成到松开提交）
        self._held = 0.0
        self.sleep_err, self.lose_frame, self.lose_tap = sleep_err, lose_frame, lose_tap
        self.stop_at, self.blind_from = stop_at, blind_from
        self.t = game.t_bar - rng.uniform(0.2, 0.6)        # 提竿到判定条出现之间
        self.frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        self.lines = []
        self.samples = []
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

    def tap(self, pos=None):
        t_submit = self.t
        lag = max(0.0, self.rng.normal(*self.tap_lag))
        if self.rng.random() >= self.lose_tap:
            self.game.click(t_submit + lag)
        self.true_delays.append(lag + self._age)
        self.t += self.tap_block
        return t_submit, self.t, True

    def touch_down(self):
        """按下这一步：只花时间，游戏这时还不判定。"""
        self.t += max(0.001, self.rng.normal(*self.down_cost))
        self._held = self.t

    def touch_up(self):
        """松开：游戏这时才判定，过 up_lag 生效。"""
        self.holds.append(self.t - self._held)
        lag = max(0.0, self.rng.normal(*self.up_lag))
        if self.rng.random() >= self.lose_tap:
            self.game.click(self.t + lag)
        self.true_delays.append(lag + self._age)
        self.t += self.up_block

    def press(self, t_up, hold, pos=None):
        t_down = self.t
        self.touch_down()
        t_held = self.t
        self.sleep_until(max(t_up, t_held + hold))
        t_submit = self.t
        self.touch_up()
        return t_down, t_held, t_submit, self.t, True

    def trail(self, line):
        self.lines.append(line)

    def sample(self, image, why, note=None):
        self.samples.append(why)
