"""认鱼：开局距离（CM）加昼夜，查鱼表（agent/data/fish_table.json，取自游戏的静态表），知道是哪种鱼、会什么技能、游标多快、几时变速。
也认海域：待机画面左上角「更改」左边写着它的名字。只有纯逻辑，不碰 maa。

昼夜按现实时间：每小时前 30 分钟白天、后 30 分钟夜晚（游戏的 FishingTimeTable）。离切换不到一分钟的两边都算。
待机画面左上角的表盘不用来判昼夜：指针和电脑时钟一分不差，彩色的那半却会过时没换（2026-12-08 PC 的截图：第 54 分、天是黑的，彩色的还是白天那半）。
海域读到了（Book 的 here）就只在那一片里认。没读到时靠推：一次任务里见过的鱼都在的那几片，就是可能的海域，钓两三条就定下来了；对不上时重新来过。
查不到（读不出、表里没有）就是不认识，返回 None，操作器照旧所有技能都防着。
2026-12-26 安卓寒霜海峡三轮 266 条：技能鱼的技能与表全对上，其余没有技能（evidence/2026-12-26-fish-id）。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path
import re
import time

TABLE = Path(__file__).resolve().parents[1] / "data" / "fish_table.json"
SKILL_NAMES = {"ink": "喷墨", "lock": "锁定", "shell": "贝壳", "freeze": "冰冻", "teeth": "咬人", "tornado": "龙卷", "blind": "隐形指针", "slow": "麻痹",
               "bubble": "泡泡球", "noweak": "黄区消失", "clones": "分身指针", "wave": "毒海浪", "hold": "绿区", "wall": "反弹壁"}
SWITCH_MARGIN = 60                       # 离半点、整点这么多秒以内，昼夜两边的鱼都算


@dataclass(frozen=True)
class Species:
    hp: int
    names: tuple                         # 可能是哪几种（同一片海域里也有同血量的）
    skills: frozenset                    # 可能会的技能（几种合在一起）
    special: bool                        # 稀有、传说（海域定下来了才算数）
    sure: bool                           # 海域定下来了没有：没定时别的海域同血量的鱼也混在里面，只拿来防技能，不报名字
    speed: float | None = None           # 游标多快（鱼表的 speed）；几种鱼不一样快就是 None
    tempo: tuple | None = None           # 会让游标变速的技能：(歇几秒, 持续几秒, 变成几倍快)；不会、或几种鱼不一样是 None

    def text(self):
        """给人看的一句：七鳃鳗（1180CM，会冰冻）。普通鱼同血量的常有两种，分不出就都写上；海域没定只写血量。"""
        if not self.sure:
            return f"{self.hp}CM"
        can = "、".join(SKILL_NAMES.get(s, s) for s in sorted(self.skills))
        return f"{'／'.join(self.names[:3])}（{self.hp}CM{'，会' + can if can else ''}）"


def parse_hp(text):
    """「1,180CM」→ 1180。文字识别常把开头的 5 认成 S、0 认成 O。认不出返回 None。"""
    text = str(text or "").upper().replace(",", "").replace(" ", "").replace("S", "5").replace("O", "0")
    found = re.search(r"(\d{2,5})C", text)
    return int(found.group(1)) if found else None


def pick_hp(texts):
    """文字识别认到的几段字里，哪一段是距离。逐段看，不先接起来：血条上偶尔有一道竖着的亮纹，会被单独认成一个「1」，
    接起来 1500 就成了 11500（2026-12-26 安卓 106 条里 2 条）。没有哪一段自己像的，才接起来再试（数字和「CM」被拆成两段）。"""
    texts = [str(text or "") for text in texts]
    return next((hp for hp in map(parse_hp, texts) if hp), None) or parse_hp("".join(texts))


def table():
    """鱼表：{"maps": {编号: (官方名…)}, "fish": [...]}。"""
    data = json.loads(TABLE.read_text(encoding="utf-8"))
    return {"maps": {int(k): tuple(v) for k, v in data["maps"].items()}, "fish": data["fish"]}


def parse_spot(text, maps):
    """待机画面左上角认到的字里写的是哪片海域。返回 (编号, 官方名)；认不出是 (None, "")。
    六个名字简繁各一套，彼此只有「海」一个字相同：认对一半以上的字就够分，认错一两个字也认得出来。"""
    text = str(text or "")
    best = max(((sum(ch in text for ch in name) / len(name), number, names[0]) for number, names in maps.items() for name in names), default=(0, None, ""))
    return best[1:] if best[0] >= 0.5 else (None, "")


class Book:
    """一次任务一本：记着人在哪片海域（here 是读到的那一片，没读到是 None）、没读到时可能在哪几片。"""

    def __init__(self, fish=None, here=None):
        self.fish = table()["fish"] if fish is None else fish
        self.here = here
        self.maps = {here} if here else None

    def settle(self, here):
        """知道人在哪片海域了：之前照钓到的鱼推的作废。"""
        self.here, self.maps = here, {here}

    def look(self, hp, now=None):
        """开局距离 hp 的是哪种鱼；now 是时间戳（秒），不给就是现在。"""
        second = (time.time() if now is None else now) % 3600
        half = 1 if second < 1800 else 2
        near = min(second % 1800, 1800 - second % 1800) < SWITCH_MARGIN
        found = [f for f in self.fish if f["hp"] == hp and (near or f["time"] in (0, half)) and self.here in (None, f["map"])]
        if not found:
            return None
        if not self.here:
            here = {f["map"] for f in found}
            self.maps = (self.maps & here if self.maps else here) or here
            found = [f for f in found if f["map"] in self.maps]
        speeds = {f["speed"] for f in found}
        tempos = {tuple(f.get("tempo") or ()) for f in found}
        return Species(hp, tuple(dict.fromkeys(f["name"] for f in found)), frozenset(s for f in found for s in f["skills"]),
                       len(self.maps) == 1 and any(f["grade"] > 1 for f in found), len(self.maps) == 1,
                       speeds.pop() if len(speeds) == 1 else None,
                       (tempos.pop() or None) if len(tempos) == 1 else None)

    def usual(self):
        """还没认出是哪条鱼时，游标该多快：(这片海域普通鱼的 speed, 别的鱼最多差多少)。海域没定是 None。"""
        if not self.maps or len(self.maps) > 1:
            return None
        fish = [f for f in self.fish if f["map"] in self.maps]
        most = Counter(f["speed"] for f in fish).most_common(1)[0][0]
        return most, max(abs(f["speed"] - most) for f in fish)
