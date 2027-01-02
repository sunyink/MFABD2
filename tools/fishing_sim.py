"""钓鱼小游戏模拟器：给 agent/fishing/fishing_operator.py 离线整局跑用。

规则照 2026-12-07 两段 PC 录像量到的写：回合开始游标从左端向右匀速走、到两端折返；蓝区往里收，收没后 0.1 秒
判 FAIL 并立刻开下一回合；点在蓝区或黄区里游标停住、出 HIT 或 CRITICAL，0.5 秒后开下一回合；点在外面出 MISS、
游标照走；判定字只停留 0.17 秒左右；左边的倒计时圆圈在判定条消失前一直在。
攻略里写、录像没量到的：点空扣 1 秒；锁定（蓝区变灰、不收、只能打黄区）；牙口（那一段点了无效，5 秒内没打中扣 2 秒）。
冰冻照 2026-12 两端实跑的留痕与样本写：冰晶罩住游标、钉在原地，点够下数当场解冻、游标从原地朝原方向接着走；冻着时点不出字，
蓝区照收、照样 FAIL，换了回合冰晶还在原处；不点要好几秒才自己解开。点到只剩「1」冰晶变小（矮到伸不出条槽），解开后小冰晶连同「0」还留一小会儿
（2026-12-16 PC 实跑的样本）。认了一下之后 0.15 秒里再点不算（2026-12-18 安卓实跑）。
冻住的头半秒冰晶还没长出来：先是游标停着，再转圈、收成白团、长成白色结晶，0.54 秒才是大冰晶「3」；这期间点下去就算数，画面直接跳到「2」。
每点一下，新数字先发白 0.135 秒才有红边。命中后的停顿里到了时候，就在停顿结束那一刻、上一击停住的位置冻上，色区照常刷新（2026-12-26 安卓整段录像）。
隐形指针也照实跑的留痕写：到了时候，下一次刷新回合起游标整根看不见一两秒，别的照常（色区照收，游标照常从左端起步、照常能点中）。
龙卷与麻痹的变速、分身指针、毒海浪照 2026-12-28 安卓天空岛的留痕与录像写：从判定条出来算，歇几秒、持续几秒周而复始，和打没打中无关；
机器忙、游戏跑不满时有两种慢法：整个一起慢，或者只有游标和蓝区慢（见 SimIO 的 hitch、coast）；
点在毒海浪上，它当场消失，扣 3 秒，不出字。
反弹壁、泡泡球照 2026-12-30 安卓深渊巨口的录像写：墙没了三秒再来一道，游标碰到它，下一帧就折返、墙随即缩没；
泡泡球从判定条出来算，到点那一刻游标停在打中后的停顿里就不加距离，点在它上面就破、什么字都不出。
弗拉维亚的墨团照 2026-12-28、29 安卓的录像写：盖好几秒、跨回合不挪，边是斜的，能只遮住色区的下半截；牙口画在它上面。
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
DIMMED = (130, 217, 239)                           # 打中黄区后，停顿里它暗成这样，读不出是黄区（51 段安卓录像：亮度 255 → 239 上下）
GRAY, GRAY_DARK, TEETH, ODD = (150, 150, 150), (120, 120, 120), (40, 30, 220), (200, 60, 200)
CLONE, CLONE_TIP, PURPLE = ((236, 232, 228), (205, 200, 195)), (205, 195, 185), (160, 60, 130)   # 假游标的线（有的白得够当游标，有的不够）、它的尖头（红通道低于真的）；毒海浪的紫
ICE, ICE_DIGIT = (255, 222, 155), (40, 30, 230)    # 冰晶：亮的青蓝（色相 100）；上面数字的红边
ICE_BODY, ICE_TIP = (17, 12), (8, 9)               # 冰晶在色区带里左右各多宽；伸到条槽上方的尖顶左右各多宽（照 PC 样本）
ICE_SMALL, ICE_LINGER = 7, 0.3                     # 只剩「1」时的小冰晶左右各多宽；解开后它连同「0」再留几秒
PEEK = 0.35                                        # 隐形时出了手，中没中游标都会露面这么久（安卓 2026-12-26 五轮）
SHOW = 0.09                                        # ……是慢慢显出来的，头这么久还读不到（结果那一帧常赶上这时候）
GLARE = 0.3                                        # 点在贝壳上：那个贝壳闪没了这么久，正中亮起一道 6 px 宽的白线（真游标两三 px）
ICE_COOLDOWN, ICE_PALE = 0.15, 0.135               # 认了一下之后这么久以内再点不算；新数字先发白这么久
# 冻住后没人点的话，原位先后是什么样子、各到第几秒为止；之后是大冰晶
ICE_FORMS = ((0.075, "still"), (0.295, "swirl"), (0.365, "ball"), (0.54, "white"))
ICE_ARM = (255, 250, 110)                          # 转圈的旋臂：青白
OVER = 12                                          # 牙口的上颚、冰晶的尖顶伸到色区带上方这么多行
BORDER_RED, CURSOR_RED, SWIRL = (152, 141, 225), (140, 120, 250), (215, 210, 205)   # 龙卷：条槽边框、红色细线游标、旋涡
BORDER_VIVID = (60, 60, 230)                       # 边框红在天空岛很淡（上面那个，饱和度 95），第一片海域浓得多
SWIRL_HALF = 28
BLOT_SLANT = 30                                    # 墨团两头斜着的那一截有多宽
RING_GREEN, RING_RED, RING_DARK = (158, 255, 61), (92, 76, 182), (30, 25, 20)
GLOW = {"crit": (40, 150, 255), "hit": (255, 100, 100), "fail": (50, 40, 230), "miss": None}
DECOR = (723, 742)                 # 条里两处固定的白色装饰，比游标矮
WAVE = 42                          # 毒海浪多宽（安卓实测 51 px 上下，按 0.83 缩）
HOLD = (27, 59)                    # 绿区：一块亮绿多宽、两块正中相距多远（安卓实测 33、71.5 px，按 0.83 缩）
HOLD_NEAR = 4                      # 按下时离亮绿这么近也算按在里面（安卓 2026-12-31 离开 3–4 px 的一次照样扣了；黄区、球的判定都比画的宽 5.5 px）
HOLD_LIT, HOLD_DIM = (111, 213, 90), (50, 105, 45)
WALL, WALL_GROW, WALL_FADE = 7, 0.17, 0.22         # 反弹壁多宽（安卓实测 8–9 px，按 0.83 缩）、几秒长全、几秒缩没
WALL_BITE = 0.04                                   # 冒出来多久就会把游标弹回去：不用等长全（安卓 2026-12-31，露面 0.02–0.07 秒就弹）
BALL, BALL_REACH, BALL_GROW, BALL_FADE = 20, 25, 0.3, 0.3      # 泡泡球画出来的半径、判定的半径（实测 24.5、30 px）、几秒长全、到点后几秒散完
BALL_YOUNG, BALL_BURST = 0.6, 0.75                 # 冒出来这么多秒以内点它：算破了，到冒出后这么多秒才散
BALL_SKIN, BALL_LEAF, BALL_DIGIT = (170, 175, 100), (35, 170, 150), (40, 30, 230)       # 球身、右边那片海草叶子、数字的红边


class Game:
    """一条鱼的小游戏。时刻是游戏自己的时钟（秒）。"""

    def __init__(self, rng, t_bar=0.0, speed=209.0, hp=3, crit_power=2, fail_cost=0.67, miss_cost=1.0, seconds=15.0,
                 rounds=REAL_ROUNDS, width=(FULL, FULL), text_for=0.17, ink=False, lock=False, teeth=False,
                 odd=None, ring_flash=0.0, speed_change=None, tornado=None, hide_text=0.0, late_text=None,
                 yellow=(13, 33), freeze=None, halo=0.0, ghost=None, gleam=False, shells=None, fish_hp=None,
                 tempo=None, clones=None, wave=None, hold=0.0, blots=None, wall=None, bubble=None, fail_long=1.0, tempo_wait=1 / 60):
        """rounds 给了就每回合从里面抽一个；给 None 则自己随机摆（蓝区起始宽按 width 抽，默认就是实测的那一个宽度；会摆出游标赶不到的回合）。
        odd：条上一段认不得的东西 (左, 右)；ring_flash：点空或 FAIL 后圆圈被飞线挡住的概率；
        speed_change：(判定条出现后几秒, 倍数)，游标中途变速；
        tornado：(判定条出现后几秒起, 几秒止)，这期间条槽边框变红、游标变成套着旋涡的红线；
        hide_text：HIT、CRITICAL 的字被挡住看不见的概率（警示牌正好压在上面）；
        late_text：(哪种字, 晚几秒)，打中后本来的字看不见，过一会儿冒出一个错的（淡出的字被认错）。
        yellow：自己随机摆色区时黄区多宽（最窄, 最宽）；安卓第三章实测有只有 7–8 px 的。
        freeze：(判定条出现后几秒冻住, 要点几下, 不点的话几秒后自己解开)。正在命中后的停顿里就等停顿结束那一刻、在停住的位置冻上。
        halo：黄区的判定范围比画出来的每头宽出多少像素（实机约 4–5）。
        ghost：(判定条出现后几秒起, 一次看不见几秒, 隔几秒再来一次或 None[, 露面几秒])。到了时候，从下一次刷新回合那一刻起游标看不见；
        给了第四项，就是新回合开头先露面这么一小会儿再消失。
        tempo：(歇几秒, 持续几秒, 几倍快)，游标定时变速，变快的那几段画成龙卷；blots：(歇几秒, 持续几秒, 几团)，跨回合的墨团；clones：(歇几秒, 持续几秒, 几根)，分身指针；wave：(歇几秒, 持续几秒)，毒海浪。
        wall：(歇几秒, 没人碰的话待几秒)，反弹壁；bubble：(歇几秒, 几秒到点, 到点加几份血)，泡泡球。
        hold：一个回合换成绿区的概率。绿区的回合没有黄区；在一头按住、到另一头松开算打中，伤害双倍；在一头按住、到两头以外松开算点空，
        底下正好是蓝区的伤害照给，但不出字。两头都没按到、或者在同一头里按下又松开的，和平常点一下一样。
        fail_long：FAIL 一次扣几秒（按 fail_cost 的概率扣）。
        tempo_wait：定时的技能每一段（歇、持续）多等几秒：安卓模拟器 60 帧是一帧，2026-12-31 那台 PC 72 帧是 0。
        """
        self.rng, self.hp, self.crit_power = rng, hp, crit_power
        self.fail_cost, self.miss_cost, self.text_for, self.fail_long = fail_cost, miss_cost, text_for, fail_long
        self.ink, self.lock, self.teeth, self.odd, self.ring_flash = ink, lock, teeth, odd, ring_flash
        self.rounds, self.width, self.yellow_width = rounds, width, yellow
        self.t_bar, self.t_end = t_bar, t_bar + seconds
        self.now = t_bar
        self.speed = speed
        self.change = None if speed_change is None else (t_bar + speed_change[0], speed_change[1])
        self.tornado = None if tornado is None else (t_bar + tornado[0], t_bar + tornado[1])
        self.hide_text, self.late_text = hide_text, late_text
        self.freeze, self.halo = freeze, halo
        self.under = []
        self.shells, self.fish_hp = shells, fish_hp     # 贝壳贴图（给了就每 6 秒出三个、盖 2 秒，点在上面无效）；开局的距离
        self.shell_at = sorted(rng.choice([530.0, 585.0, 640.0, 695.0, 750.0], 3, replace=False)) if shells is not None else []
        self.gleam = gleam         # 黄区右边那一头画不画一列宽的白色反光（实机一直有，游标看不见时会被读成游标）
        self.ghost = ghost
        self.ghost_at = None if ghost is None else t_bar + ghost[0]
        self.ghost_from = self.ghost_until = None      # 游标从几时到几时看不见
        self.peek = (t_bar, t_bar)                     # 隐形时出过手，游标从几时到几时露面
        self.dimmed = False        # 上一击打中的是黄区：停顿里它是暗的
        self.glare = None          # 刚点中的贝壳：(它的左沿, 闪到几时)
        self.freeze_at = None if freeze is None else t_bar + freeze[0]
        self.ice = None            # 冻着时：[游标钉在哪, 它的路程, 还要点几下, 几时自己解开]
        self.ice_gone = None       # 刚解开：(冰晶原来在哪, 残影留到几时)
        self.ice_tap = -9.0        # 冻着时上一次算数的点击是几时
        self.ice_from = None       # 这一次几时冻上的；点过一下之后是 None（动画跳过去了）
        self.ice_pale = -9.0       # 新数字发白到几时
        self.ice_due = False       # 停顿一结束就冻上
        self.clicks = []           # 还没生效的点击时刻
        self.frozen = None         # (停住的 x, 蓝区, 解冻时刻)
        self.result = None         # 'caught' / 'lost'
        self.gone = None           # 判定条消失的时刻
        self.text = None           # (出现时刻, 哪种字)
        self.flash = None          # 圆圈被挡到几时
        self.bite = None           # 牙口：(左, 右, 出现时刻, 到期时刻)
        self.bite_at = t_bar + rng.uniform(0.3, 1.5) if teeth else None
        self.log = []              # (时刻, 'hit'/'crit'/'miss'/'fail'/'void'/'bitten')
        self.tempo_wait = tempo_wait
        self.base, self.turns = speed, []          # 定时变速：[(时刻, 从这一刻起几倍快)…]
        for on, off in self._spells(tempo):
            self.turns += [(on, tempo[2]), (off, 1.0)]
        self.fakes = [(on, off, [(float(rng.uniform(0, 2 * (HI - LO))), 1.2 * speed) for _ in range(clones[2])]) for on, off in self._spells(clones)]
        self.waves = [[on, off, float(rng.uniform(LO + 20, HI - 70))] for on, off in self._spells(wave)]
        self.tipped = bool(clones or wave)         # 画不画条上方的尖头
        self.whirls = self._spells(tempo) if tempo and tempo[2] > 1.0 else []
        self.blots = [(on, off, [(a, a + float(rng.uniform(70, 110))) for a in rng.uniform(LO - 20, HI - 60, blots[2])]) for on, off in self._spells(blots)]
        self.hold, self.green, self.pressed = hold, None, None       # 绿区这一回合在哪（左块的左沿）；上一次按下是几时
        self.wall_plan, self.wall, self.walls = wall, None, []      # 反弹壁：条上这一道 [左沿, 从几时起会弹, 几时没]；历来各道（画它长出来、缩回去用）
        self.wall_at = None if wall is None else t_bar + wall[0]     # 下一道几时开始冒出来
        self.balls = [[on, off, float(rng.uniform(LO + BALL_REACH, HI - BALL_REACH)), None] for on, off in
                      (((t_bar + bubble[0] + k * (bubble[0] + bubble[1])), t_bar + (k + 1) * (bubble[0] + bubble[1])) for k in range(8))] if bubble else []
        self.ball_cost = bubble[2] if bubble else 0.0                # 泡泡球：[冒出, 到点, 球心, 几时点破的]
        self.stalls = []                           # 游标和蓝区停着的那几段：(几时起, 多久)。计时（停顿、技能、倒计时）照走，见 SimIO 的 coast
        self._round(t_bar)

    def moved(self, t):
        """时刻 t，游标和蓝区走到了几时：停着的那几段不算。"""
        return t - sum(min(long, t - start) for start, long in self.stalls if t > start)

    def unmoved(self, m):
        """反过来：游标和蓝区走到 m 是几时。"""
        for start, long in self.stalls:
            if m <= start:
                break
            m += long
        return m

    def stall(self, stalls):
        self.stalls = stalls
        self._due()

    def _path(self, t):
        """游标到 t 走过的路程（折返展开）。"""
        t_ref, s_ref = self.ref
        return s_ref + self.speed * (self.moved(t) - self.moved(t_ref))

    def _spells(self, plan):
        """歇 plan[0] 秒、持续 plan[1] 秒，周而复始（起、止各多等 tempo_wait 秒）：[(起, 止)…]"""
        if not plan:
            return []
        long = plan[0] + plan[1] + 2 * self.tempo_wait
        return [(self.t_bar + plan[0] + k * long, self.t_bar + plan[0] + plan[1] + self.tempo_wait + k * long) for k in range(int(60 / long))]

    def bump_at(self):
        """照现在的走法，游标几时碰上条上那道反弹壁、碰上时的路程；碰不上是 None。它自己有 3 px 宽，沿一碰上就算；下一帧才折返，所以会多走进去一点。"""
        if not self.wall or self.frozen or self.ice:
            return None
        left, right, lap = self.wall[0] - 1.0 - LO, self.wall[0] + WALL + 1.0 - LO, 2 * (HI - LO)
        t0 = max(self.now, self.wall[1], self.ref[0])
        s = self._path(t0)
        x = LO + (s % lap if s % lap <= HI - LO else lap - s % lap)
        hit = (np.ceil((s - left - 5) / lap) * lap + left) if x < self.wall[0] + WALL / 2 else (np.ceil((s + right - 5) / lap) * lap - right)
        t = self.unmoved(self.moved(t0) + (hit - s) / self.speed)
        return t + 0.5 / 60 if t < self.wall[2] else None

    def ball_at(self, t):
        """这一刻的泡泡球；没有是 None。"""
        return next((one for one in self.balls if one[0] <= t < one[1] and one[3] is None), None)

    def wave_at(self, t):
        """这一刻的毒海浪；没有是 None。"""
        return next((one for one in self.waves if one[0] <= t < one[1]), None)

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

    def ends(self):
        """这一回合绿区的两块亮绿。"""
        return [(self.green + d, self.green + d + HOLD[0]) for d in (0, HOLD[1])] if self.green is not None else []

    def _set(self, t, left, right, rates, yl, yr, lock=None):
        self.green = None
        if self.hold and self.rng.random() < self.hold:
            self.green, (yl, yr) = float(self.rng.uniform(LO + 40, HI - 20 - HOLD[0] - HOLD[1])), (-500.0, -490.0)
        self.t0, self.blue0, self.rates, self.yellow = t, (left, right), rates, (yl, yr)
        self.ink_span = None
        if self.ink and self.rng.random() < 0.5:
            a = self.rng.uniform(LO + 40, HI - 140)
            self.ink_span = (a, a + self.rng.uniform(60, 110), t + 0.2, t + 2.7)
        self.locked = lock                               # (锁住的起、止时刻)：这期间蓝区变灰、不收
        if lock is None and self.lock and self.rng.random() < 0.6:
            a = t + self.rng.uniform(0.2, 0.8)
            self.locked = (a, a + 3.0)
        self._due()

    def _due(self):
        """这一回合的蓝区几时收没、出 FAIL。"""
        shrink = (self.blue0[1] - self.blue0[0]) / sum(self.rates)
        held = self.moved(self.locked[1]) - self.moved(self.locked[0]) if self.locked and self.locked[0] < self.unmoved(self.moved(self.t0) + shrink) else 0.0
        self.t_fail = self.unmoved(self.moved(self.t0) + shrink + held) + 0.1

    def _shrunk(self, t):
        """到 t 为止蓝区实际收了多久（锁住、停着的那些段不算）。"""
        held = 0.0
        if self.locked:
            held = max(0.0, self.moved(min(t, self.locked[1])) - self.moved(self.locked[0]))
        return self.moved(t) - self.moved(self.t0) - held

    def is_locked(self, t):
        return bool(self.locked and self.locked[0] <= t < self.locked[1])

    def cursor(self, t):
        if self.ice:
            return self.ice[0]
        m = self._path(t) % (2 * (HI - LO))
        return LO + (m if m <= HI - LO else 2 * (HI - LO) - m)

    def blue(self, t):
        left = self.blue0[0] + self.rates[0] * self._shrunk(t)
        right = self.blue0[1] - self.rates[1] * self._shrunk(t)
        return (left, right) if right > left else None

    # —— 推进 ——
    def press(self, t):
        """按下（松开才判定，见 click）。"""
        self.pressed = t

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
            if self.turns:
                events.append((self.turns[0][0], "turn"))
            if self.bite_at is not None and self.result is None:
                events.append((self.bite_at, "bite"))
            if self.bite:
                events.append((self.bite[3], "bitten"))
            if self.wall_at is not None and self.result is None:
                events.append((self.wall_at, "wall"))
            if self.wall:
                events.append((self.wall[2], "unwall"))
                if self.bump_at() is not None:
                    events.append((self.bump_at(), "bump"))
            due = next((one[1] for one in self.balls if one[1] > self.now and one[3] is None), None)
            if due is not None and self.result is None:
                events.append((due, "burst"))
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
                self.freeze_at = None
                if self.frozen:                          # 命中后的停顿里：等停顿结束
                    self.ice_due = True
                else:
                    self._ice(when, self.cursor(when), self._path(when))
            elif what == "melt":
                self._melt(when)
            elif what == "change":                       # 变速：从这一刻的位置接着走
                if not self.frozen and not self.ice:
                    self.ref = (when, self._path(when))
                self.speed *= self.change[1]
                self.change = None
            elif what == "turn":                         # 龙卷、麻痹：到点就换快慢，停顿里也一样
                if not self.frozen and not self.ice:
                    self.ref = (when, self._path(when))
                self.speed = self.base * self.turns.pop(0)[1]
            elif what == "wall":                         # 反弹壁冒出来
                x = float(self.rng.uniform(LO + 28, HI - 28 - WALL))
                self.wall, self.wall_at = [x, when + WALL_BITE, when + self.wall_plan[1]], None
                self.walls.append((x, when, self.wall))
            elif what in ("bump", "unwall"):             # 碰到就折返；碰了、或到点了，它就没了，再歇一阵来下一道
                if what == "bump":
                    s, lap = self._path(when), 2 * (HI - LO)
                    self.ref = (when, s + (lap - 2 * (s % lap)) if s % lap <= HI - LO else s + 2 * (lap - s % lap))
                    self.log.append((when, "bump"))
                self.wall[2], self.wall, self.wall_at = when, None, when + self.wall_plan[0]
            elif what == "burst":                        # 泡泡球到点：游标在走就加距离，停在打中后的停顿里不加
                if not self.frozen:
                    self.hp += self.ball_cost
                self.log.append((when, "burst" if not self.frozen else "spared"))
            elif what == "bite":
                a = self.rng.uniform(LO + 30, HI - 70)
                self.bite, self.bite_at = (a, a + 34.0, when, when + 5.0), None
            elif what == "bitten":                       # 牙口到期还没打中：扣 2 秒
                self.log.append((when, "bitten"))
                self.t_end -= 2.0
                self.bite = None
            elif what == "thaw":
                stopped, self.frozen = self.frozen[0], None
                self._round(when)
                if self.ice_due:
                    self.ice_due = False
                    self._ice(when, stopped, stopped - LO)
            elif what == "fail":
                self.log.append((when, "fail"))
                self.text = (when, "fail")
                self._dazzle(when)
                if self.rng.random() < self.fail_cost:
                    self.t_end -= self.fail_long
                self._round(when)
            elif what == "timeout":
                self.result, self.gone = self.result or "lost", when
            else:
                break
        self.now = max(self.now, t)

    def _dazzle(self, t):
        if self.rng.random() < self.ring_flash:
            self.flash = t + 0.12

    def covered(self, t):
        """这一刻贝壳的左沿都在哪。判定条出来 4.1 秒起，每 6 秒一回、一回 2 秒（12-26 历次留痕）。"""
        return self.shell_at if self.shells is not None and t - self.t_bar >= 4.1 and (t - self.t_bar - 4.1) % 6.0 < 2.0 else []

    def _ice(self, t, x, s):
        self.under.append(any(a <= x <= a + 40 for a in self.covered(t)))      # 每次冰冻是不是冻在贝壳底下
        """在 x（路程 s）冻住。"""
        self.ice = [x, s, self.freeze[1], t + self.freeze[2]]
        self.ice_from, self.ice_pale = t, -9.0
        self.log.append((t, "frozen"))

    def _ice_look(self, t):
        """冰晶现在的样子：(在哪, 数字, 哪一段动画——空的是红边的数字)。没有是 None。"""
        if self.ice:
            stage = "pale" if t < self.ice_pale else ""
            if self.ice_from is not None:
                stage = next((name for until, name in ICE_FORMS if t - self.ice_from < until), "")
            return self.ice[0], self.ice[2], stage
        if self.ice_gone and t < self.ice_gone[1]:
            return self.ice_gone[0], 0, ""
        return None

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
            self.ice_from, self.ice_pale = None, t + ICE_PALE
            if self.ice[2] <= 0:
                self._melt(t)
            return
        x, blue = self.cursor(t), self.blue(t)
        self.peek = (t + SHOW, t + PEEK)
        hit = next((a for a in self.covered(t) if a <= x <= a + 40), None)
        if hit is not None:                              # 点在贝壳上：无效，游标照走；字是白的「BLOCK」，和 MISS 一样没有光晕
            self.log.append((t, "block"))
            self.text, self.glare = (t, "miss"), (hit, t + GLARE)
            return
        down, here, crit = None, None, self.yellow[0] - self.halo <= x <= self.yellow[1] + self.halo
        if self.green is not None:                       # 绿区：按下时在哪一头，松开时在哪一头
            down, here = (next((i for i, (a, b) in enumerate(self.ends()) if a - near <= one <= b + near), None)
                          for one, near in ((self.cursor(self.pressed) if self.pressed is not None and self.t0 <= self.pressed <= t else -1.0, HOLD_NEAR), (x, 0)))
            crit = None not in (down, here) and down != here
        slipped = down is not None and here is None
        ball = next((one for one in self.balls if one[0] <= t < (one[1] if one[3] is None else one[3])), None)
        if ball and abs(x - ball[2]) <= BALL_REACH:      # 点在泡泡球上：它破了，游标照走，绿区没按成照扣；还没长成的，长成了才散
            if ball[3] is None:
                self.log.append((t, "pop"))
                ball[3] = t if t >= ball[0] + BALL_YOUNG else ball[0] + BALL_BURST
            if slipped or down is not None and here != down:
                self.log.append((t, "slip"))
                self.text, self.t_end = (t, "miss"), self.t_end - self.miss_cost
                self._dazzle(t)
            return
        wave = self.wave_at(t)
        if wave and wave[2] <= x <= wave[2] + WAVE:      # 点在毒海浪上：它当场没了，扣 3 秒，什么字都不出
            self.log.append((t, "wave"))
            wave[1] = t
            self.t_end -= 3.0
            self._dazzle(t)
            return
        if self.bite and self.bite[0] <= x <= self.bite[1]:
            self.log.append((t, "void"))                 # 点在牙口上：无效，什么字都不出
            return
        if self.green is not None:
            self.log.append((t, "held" if crit else "green"))
        in_blue = bool(blue and blue[0] <= x <= blue[1]) and not self.is_locked(t)
        if not crit and not in_blue:
            self.log.append((t, "miss"))
            self.text = (t, "miss")
            self.t_end -= self.miss_cost
            self._dazzle(t)
            return
        kind = "crit" if crit else "hit"
        self.log.append((t, kind))
        self.text = None if slipped or self.rng.random() < self.hide_text else (t, kind)
        if slipped:
            self.log.append((t, "slip"))
            self.t_end -= self.miss_cost
        if self.late_text:
            self.text = (t + self.late_text[1], self.late_text[0])
        self.bite = None
        self.hp -= self.crit_power if crit else 1
        self.dimmed = crit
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
                 "tornado": any(on <= t < off for on, off in self.whirls + ([self.tornado] if self.tornado else [])),
                 "blots": next((spans for on, off, spans in self.blots if on <= t < off), []),
                 "text": self.text[1] if self.text and self.text[0] <= t < self.text[0] + self.text_for else None,
                 "teeth": self.bite[:2] if self.bite else None, "yellow": self.yellow, "ink": None,
                 "ice": self._ice_look(t), "gleam": self.gleam, "shells": self.covered(t), "art": self.shells,
                 "ghost": bool(self.ghost_until is not None and self.ghost_from <= t < self.ghost_until and not self.peek[0] <= t < self.peek[1]),
                 "gray": self.is_locked(t), "tips": self.tipped, "wave": self.wave_at(t), "hold": self.ends(),
                 "red": self.speed < self.base,                 # 麻痹：游标变红
                 "clones": [LO + (m if m <= HI - LO else 2 * (HI - LO) - m) for on, off, many in self.fakes if on <= t < off
                            for m in ((s + v * (t - on)) % (2 * (HI - LO)) for s, v in many)]}
        for x, born, (_, _, gone) in self.walls:               # 反弹壁：长出来、缩回去时又窄又矮
            size = min(1.0, (min(t, gone) - born) / WALL_GROW)
            size = size if t < gone else size - (t - gone) / WALL_FADE
            if t >= born and size > 0.0:
                scene["wall"] = (x, size)
        for on, off, x, popped in self.balls:
            end = off + BALL_FADE if popped is None else popped
            if on <= t < end:
                scene["ball"] = (x, min(1.0, (t - on) / BALL_GROW, (end - t) / BALL_FADE if popped is None and t > off else 1.0), max(0, int(np.ceil(off - t))))
        if self.glare and t < self.glare[1]:
            scene.update(shells=[a for a in scene["shells"] if a != self.glare[0]], glare=self.glare[0] + 20.0)
        if self.frozen:
            scene.update(cursor=self.frozen[0], blue=self.frozen[1], dimmed=self.dimmed)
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
    band[:, a:b] = DIMMED if scene.get("dimmed") else YELLOW
    if scene.get("gleam"):
        band[:, b:b + 1] = WHITE
    if scene.get("seam"):                              # 黄区左边贴着蓝区：中间那道缝发白
        band[:, a - 1:a] = WHITE
    if scene.get("hold"):                              # 绿区：两块亮绿，中间一段半透明的暗绿
        (a, b), (c, d) = (span(*one) for one in scene["hold"])
        band[:, b:c] = (0.4 * band[:, b:c] + 0.6 * np.array(HOLD_DIM)).astype(np.uint8)
        band[:, a:b] = band[:, c:d] = HOLD_LIT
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
    if scene.get("wave"):                              # 毒海浪：紫色的底，两成五的行是白浪花
        a, b = span(scene["wave"][2], scene["wave"][2] + WAVE)
        band[:, a:b] = np.where((np.arange(h) % 4 == 0)[:, None, None], WHITE, PURPLE)
    if scene.get("wall"):                              # 反弹壁：八成的白，底色透得出来
        x, size = scene["wall"]
        a, b = span(x + WALL * (1.0 - size) / 2.0, x + WALL * (1.0 + size) / 2.0)
        r0, r1 = int(round(h * (1.0 - size) / 2.0)), int(round(h * (1.0 + size) / 2.0))
        band[r0:r1, a:b] = (0.18 * band[r0:r1, a:b] + 0.82 * 255).astype(np.uint8)
    c = int(round(scene["cursor"])) - x0
    for i, one in enumerate(scene.get("clones") or []):      # 分身：灰白的细线连一圈光晕，光晕把底下的色区染灰；上方也有尖头，没有真的亮
        k = int(round(one)) - x0
        a, b = max(0, k - 5), min(w, k + 6)
        band[:, a:b] = (0.55 * band[:, a:b] + 0.45 * np.array((150, 140, 130))).astype(np.uint8)
        band[:, max(0, k - 1):k + 2] = CLONE[i % 2]
        frame[y0 - 9:y0 - 4, x0 + max(0, k - 1):x0 + k + 2] = CLONE_TIP
    if scene.get("tips") and not scene.get("ghost"):
        frame[y0 - 9:y0 - 4, x0 + max(0, c - 1):x0 + c + 2] = WHITE
    if scene.get("ghost"):                             # 隐形指针：游标整根不画
        pass
    elif tornado:                                      # 红色细线，外面一团半透明的旋涡：盖住八成的行，底下的颜色读不出来
        band[:, max(0, c - 1):c + 1] = CURSOR_RED
        band[np.arange(h) % 5 < 4, max(0, c - SWIRL_HALF):c + SWIRL_HALF + 1] = SWIRL
    elif scene.get("red"):                             # 麻痹：游标变成一根红线
        band[:, max(0, c - 1):c + 1] = CURSOR_RED
    else:
        band[:, max(0, c - 4):c + 5] = HALO
        band[:, max(0, c - 1):c + 2] = WHITE
    if scene.get("glare"):
        a = int(round(scene["glare"])) - x0
        band[:, a - 3:a + 3] = WHITE
    ice = scene.get("ice")
    stage = ice[2] if ice and len(ice) > 2 else ""
    if stage in ("still", "swirl", "ball"):            # 冰晶还没长出来：游标停着／两侧青白的旋臂（占四成）／正中一团白
        near, far = 5, 18
        if stage == "swirl":
            arms = np.arange(h) % 5 < 2
            band[arms, max(0, c - far):max(0, c - near + 1)] = band[arms, c + near:c + far + 1] = ICE_ARM
        elif stage == "ball":
            band[8:h - 6, max(0, c - 5):c + 6] = WHITE
    elif stage == "white":                             # 白色结晶：和大冰晶一样大，一片白
        a, b = span(ice[0] - ICE_BODY[0], ice[0] + ICE_BODY[1])
        band[:, a:b] = WHITE
        a, b = span(ice[0] - ICE_TIP[0], ice[0] + ICE_TIP[1])
        frame[y0 - OVER:y0 - 2, x0 + a:x0 + b] = WHITE
    elif ice and ice[1] >= 2:                          # 冰晶罩住游标：身子在色区带里，尖顶伸到上方，正中一个红边白心的数字
        a, b = span(scene["ice"][0] - ICE_BODY[0], scene["ice"][0] + ICE_BODY[1])
        band[:, a:b] = ICE
        a, b = span(scene["ice"][0] - ICE_TIP[0], scene["ice"][0] + ICE_TIP[1])
        frame[y0 - OVER:y0 - 2, x0 + a:x0 + b] = ICE
        if stage != "pale":
            band[5:h - 5, max(0, c - 4):c + 4] = ICE_DIGIT
        band[7:h - 7, max(0, c - 2):c + 2] = WHITE
    elif ice:                             # 只剩「1」、或刚解开还留着「0」：小冰晶，矮到伸不出条槽，顶上一点红
        k = int(round(scene["ice"][0])) - x0           # 冰晶钉在原处；游标解开后已经走开了
        band[:, max(0, k - ICE_SMALL):k + ICE_SMALL] = ICE
        frame[y0 - 9:y0 - 2, x0 + max(0, k - 2):x0 + k + 2] = ICE_DIGIT
        if stage == "pale":                            # 「1」刚画出来、还发白：一团冰色，中间一道白，没有红边
            frame[y0 - 9:y0 - 2, x0 + max(0, k - 2):x0 + k + 2] = ICE
            band[:, max(0, k - 1):k + 1] = WHITE
        elif scene["ice"][1] == 1:                     # 「1」：窄窄一竖
            band[9:h - 4, max(0, k - 2):k + 2] = ICE_DIGIT
            band[11:h - 6, max(0, k - 1):k + 1] = WHITE
        else:                                          # 「0」：一圈，宽
            band[5:h - 5, max(0, k - 5):k + 6] = ICE_DIGIT
            band[7:h - 7, max(0, k - 3):k + 4] = WHITE
    if scene.get("ball"):                              # 泡泡球：盖在游标上面，底下的颜色透出两成；右边一片海草叶子，正中红边的数字
        x, size, digit = scene["ball"]
        k, r = int(round(x)) - x0, max(1, int(round(BALL * size)))
        ys, xs = np.ogrid[-OVER:h, 0:w]
        round_ = (ys - h / 2.0) ** 2 + (xs - k) ** 2 <= r * r
        box = frame[y0 - OVER:y0 + h, x0:x0 + w]
        box[round_] = (0.2 * box[round_] + 0.8 * np.array(BALL_SKIN)).astype(np.uint8)
        a, b = k + int(round(3 * size)), k + int(round(11 * size))
        band[int(h / 2 - 10 * size):int(h / 2 + 1 * size), max(0, a):max(0, b)] = BALL_LEAF
        if size >= 1.0:
            band[6:h - 6, max(0, k - 6):max(0, k + 2)] = BALL_DIGIT
            band[8:h - 8, max(0, k - 4):max(0, k)] = WHITE
    if scene["ink"]:
        a, b = span(*scene["ink"])
        band[:, a:b] = INK
    for lo, hi in scene.get("blots") or []:            # 墨团：正中整列盖住，两头往下斜着盖，越往外遮得越少；牙口画在它上面
        for i in range(max(0, int(lo) - x0), min(w, int(hi) - x0)):
            band[h - int(round(h * min(1.0, (i + x0 - lo) / BLOT_SLANT, (hi - i - x0) / BLOT_SLANT))):, i] = INK
    if scene.get("blots") and scene["teeth"]:
        a, b = span(*scene["teeth"])
        band[:, a:b] = TEETH
    for left in scene.get("shells") or []:             # 贝壳：几乎不透明，只有通高的白线（游标）和黄区透得出来，留两成五
        art = np.pad(scene["art"], ((0, 0), (3, 3), (0, 0)), "edge")         # 贴图只取了中间清楚的一截，两边各补几列才和真贝壳一样宽
        a = int(round(left)) - x0 - 1
        under = band[:, a:a + art.shape[1]].astype(np.float32)
        clear = (under.min(axis=2, keepdims=True) >= 250) | (under == np.array(YELLOW, np.float32)).all(axis=2, keepdims=True)
        under = np.where(clear, under, np.array(BG, np.float32))
        band[:, a:a + art.shape[1]] = np.clip(art + 0.25 * (under - np.array(BG, np.float32)), 0, 255)
        frame[y0 - OVER:y0 - 1, x0 + a:x0 + a + art.shape[1]] = np.median(art, axis=(0, 1))      # 贝壳比条槽高，冰晶的尖顶也盖住
    return frame


class SimIO:
    """虚拟时钟上的取帧与点击。取帧与点击的耗时、画面滞后、点击生效延迟都带抖动。"""

    def __init__(self, game, rng, grab=(0.17, 0.02), stale=0.02, tap=(0.06, 0.01), tap_block=0.055,
                 sleep_err=0.002, lose_frame=0.0, lose_tap=0.0, stop_at=None, blind_from=None, shot_at=(0.1, 0.3),
                 down=(0.025, 0.004), up=(0.006, 0.003), up_block=0.011, hitch=None, coast=False, late=None):
        """shot_at：画面是取帧这段时间里哪一刻的（占取帧耗时的比例，0 是刚请求时，1 是返回时），每帧在这区间里抽。
        lose_tap：点击没进游戏的概率。
        down、up、up_block 是「先按下、到点松开」（press）用的：按下这一步要多久、松开提交后多久生效（都是均值与抖动），松开这一步占多久。
        游戏在松开时判定，所以 tap 的生效延迟里含着按下与按住的那几段，press 的只有松开那一小段。
        hitch：机器忙时游戏一卡一卡的，(平均每秒几次, 一次最短多久, 最长多久)。卡住那一下画面和游标都停着，过后照原来的速度接着走、耽误的不补
        （2026-12-26 安卓第三轮后半段：101 上另开着一个游戏，游标平均只有平时的 78%–91% 快，一次多是错开 5–13 个像素）。
        coast：卡住的时候计时走不走。False 是整个游戏一起停（PC 2026-12-27）；True 是只有游标和蓝区停，停顿、技能、倒计时照走（安卓历来都是）。
        late：进小游戏时判定条已经出来几秒了（夜里是提竿那一层先看见的它，多半不到 0.12 秒）；None 是还没出来。"""
        self.game, self.rng, self.shot_at = game, rng, shot_at
        self.grab_cost, self.stale, self.tap_lag, self.tap_block = grab, stale, tap, tap_block
        self.down_cost, self.up_lag, self.up_block = down, up, up_block
        self.holds = []                                    # press 每次实际按住了多久（按下完成到松开提交）
        self._held = 0.0
        self.sleep_err, self.lose_frame, self.lose_tap = sleep_err, lose_frame, lose_tap
        self.stop_at, self.blind_from = stop_at, blind_from
        self.t = game.t_bar - rng.uniform(0.2, 0.6) if late is None else game.t_bar + late       # 平常是提竿到判定条出现之间
        self.frame = np.zeros((720, 1280, 3), dtype=np.uint8)
        self.lines = []
        self.samples = []
        self.true_delays = []
        self._age = 0.0
        self.stalls = []                                   # 游戏卡住的那几段：(几时起, 多久)
        t = game.t_bar
        while hitch and t < game.t_bar + 60.0:
            t += rng.exponential(1.0 / hitch[0])
            self.stalls.append((t, float(rng.uniform(*hitch[1:]))))
            t += self.stalls[-1][1]
        self.coast = coast
        if coast:
            game.stall(self.stalls)

    def played(self, t):
        """真实时刻 t，游戏自己走到了几时。"""
        return t if self.coast else t - sum(min(long, t - start) for start, long in self.stalls if t > start)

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
        return paint(self.frame, self.game.look(self.played(self.t - self._age))), t_req, self.t

    def tap(self, pos=None):
        t_submit = self.t
        lag = max(0.0, self.rng.normal(*self.tap_lag))
        if self.rng.random() >= self.lose_tap:
            self.game.press(self.played(t_submit + max(0.0, lag - 0.05)))       # 点一下是按住 50 毫秒再松开
            self.game.click(self.played(t_submit + lag))
        self.true_delays.append(lag + self._age)
        self.t += self.tap_block
        return t_submit, self.t, True

    def touch_down(self):
        """按下这一步：只花时间，游戏这时还不判定。"""
        self.t += max(0.001, self.rng.normal(*self.down_cost))
        self._held = self.t
        self.game.press(self.played(self.t))

    def touch_up(self):
        """松开：游戏这时才判定，过 up_lag 生效。"""
        self.holds.append(self.t - self._held)
        lag = max(0.0, self.rng.normal(*self.up_lag))
        if self.rng.random() >= self.lose_tap:
            self.game.click(self.played(self.t + lag))
        self.true_delays.append(lag + self._age)
        self.t += self.up_block

    def align(self):
        """挪窗口：这里没有窗口。"""

    def press(self, t_up, hold, pos=None, watch=False):
        """watch 只在录像时才有用（见 MaaIO.press），这里不录。"""
        t_down = self.t
        self.touch_down()
        t_held = self.t
        self.sleep_until(max(t_up, t_held + hold))
        t_submit = self.t
        self.touch_up()
        return t_down, t_held, t_submit, self.t, True

    def read_hp(self, image):
        self.t += 0.1
        return self.game.fish_hp

    def tell(self, fish):
        self.samples.append(fish.text())

    def trail(self, line):
        json.dumps(line)                                   # 写盘时要能写成 json：混进 numpy 的类型就在这里报出来
        self.lines.append(line)

    def sample(self, image, why, note=None):
        self.samples.append(why)
