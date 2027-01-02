"""一次钓鱼任务的账：钓上几条、跑了几条、卖了几次、用了多久、上一竿是什么结局；截止条件怎么判。

账按任务号分桶：换了任务就是一本新账（周常里钓 3 条和之后单独跑的自动钓鱼互不相干）。
只有纯逻辑，不碰 maa；读数（等级、钓鱼币）由 FishingRound 读好了放进来。

截止条件四种，任一到了就停：count 钓上的条数／minutes 钓了多少分钟／level 钓鱼等级／coins 钓鱼币。
数填 0、不填、填的不是数都当没设；四个都没设就一直钓。钓鱼币要卖了鱼才涨，所以 coins 那条每卖一次鱼才会变。

一竿的结局：
  caught   钓上了        escaped  鱼跑了        sold  背包满了，卖了一次鱼（这一竿没钓）
  void     竿没抛出去    nobite   一直没咬钩    lost  画面认不出来    error  代码出错
  inboard  竿没抛出去，抛竿键是灰的：人站在船中间，够不着船边（头一回进钓点、转场之后会这样）
  unsold   背包满了，去卖却没卖成
  ashore   人被送回码头了（在一片海域待满 6 小时）：回去接着钓，不算没走完。回去以后一条都没打完又被送回来的才算
  stuck    没走完的结局（上面第二行起，除了 ashore）连着出现到上限：别再试了。它只对外报，不单独记数。刚卖完又满的 sold 也算在里面：链走完了，鱼其实没卖掉
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
import time

DONE = ("caught", "escaped", "sold")
_SESSIONS = {}


@dataclass
class Session:
    task_id: int
    started: float = field(default_factory=lambda: time.monotonic())     # 头一竿之前建账的那一刻
    rounds: int = 0                  # 走了多少竿
    caught: int = 0
    escaped: int = 0
    sold: int = 0
    streak: int = 0                  # 连着多少竿没走完
    last: str = ""                   # 上一竿对外报的结局
    settings: dict = field(default_factory=dict)     # 这次任务登记的设定：debug（调试图模式）、level（抛竿力度）
    readings: dict = field(default_factory=dict)     # 最近读到的等级、钓鱼币
    spot: int | None = None          # 在哪片海域钓（鱼表里的编号），待机时从画面左上角读的；没读到是 None
    spot_read: bool = False          # 这一趟进来以后读到过没有。被送回码头再回去要重读（那之前 spot 还是原来那片）
    spot_looks: int = 0              # 这一趟读过几次了
    ashore_at: int = -1              # 上回被送回码头时已经打完几条鱼
    reels: dict = field(default_factory=dict)        # 录像留了多少条鱼，按留下的理由分开数（登记了 reels_each 才看）

    def note(self, outcome, stuck_after):
        """记下这一竿的结局，返回对外报的结局。"""
        self.rounds += 1
        if outcome in DONE:
            setattr(self, outcome, getattr(self, outcome) + 1)
        done = self.caught + self.escaped
        if outcome in DONE and not outcome == self.last == "sold":
            self.streak = 0
        elif outcome == "ashore" and done > self.ashore_at:
            self.streak, self.ashore_at = 0, done
        else:
            self.streak += 1
            if stuck_after and self.streak >= stuck_after:
                outcome = "stuck"
        self.last = outcome
        return outcome

    def minutes(self, now=None):
        return ((time.monotonic() if now is None else now) - self.started) / 60.0

    def summary(self, now=None):
        text = f"钓上 {self.caught} 条、跑了 {self.escaped} 条，卖鱼 {self.sold} 次，用时 {self.minutes(now):.1f} 分钟"
        extra = [f"{name} {self.readings[key]}" for key, name in (("level", "钓鱼等级"), ("coins", "钓鱼币")) if key in self.readings]
        return text + ("，" + "、".join(extra) if extra else "")


def session(task_id):
    """这个任务的账；换了任务号就把旧的丢掉。"""
    if task_id not in _SESSIONS:
        _SESSIONS.clear()
        _SESSIONS[task_id] = Session(task_id)
    return _SESSIONS[task_id]


def limit_of(raw):
    """截止条件的数：填 0、不填、填的不是数，都当没设。"""
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 0.0
    return value if value > 0 else 0.0


def reached(sess, by, raw, now=None):
    """这一条截止条件到了没有。返回 (到没到, 给用户看的一句话)。没设（0）就是没到。"""
    limit = limit_of(raw)
    if limit <= 0:
        return False, ""
    if by == "count":
        return sess.caught >= limit, f"钓上 {sess.caught} 条，到了目标 {limit:g} 条"
    if by == "minutes":
        spent = sess.minutes(now)
        return spent >= limit, f"钓了 {spent:.1f} 分钟，到了时限 {limit:g} 分钟"
    if by in ("level", "coins"):
        name = "钓鱼等级" if by == "level" else "钓鱼币"
        value = sess.readings.get(by)
        return value is not None and value >= limit, f"{name} {value}，到了目标 {limit:g}"
    return False, ""


def stop_reason(sess, limits, now=None):
    """四条截止条件里头一条到了的那句话；都没到返回空字符串。limits 是 {count, minutes, level, coins}。"""
    for by in ("count", "minutes", "level", "coins"):
        hit, text = reached(sess, by, limits.get(by), now)
        if hit:
            return text
    return ""


def parse_number(text):
    """从认到的字里取第一个数：「Lv.9」→ 9，「5,528」→ 5528。取不出来返回 None。"""
    found = re.search(r"\d[\d,，]*", str(text or ""))
    if not found:
        return None
    digits = re.sub(r"[,，]", "", found.group(0))
    return int(digits) if digits else None
