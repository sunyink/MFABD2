"""认鱼：开局距离（CM）加昼夜，查鱼表（agent/data/fish_table.json，取自游戏的静态表），知道是哪种鱼、会什么技能。只有纯逻辑，不碰 maa。

昼夜按现实时间：每小时前 30 分钟白天、后 30 分钟夜晚（游戏的 FishingTimeTable）。离切换不到一分钟的两边都算。
人在哪片海域不用告诉它：一次任务里见过的鱼都在的那几片，就是可能的海域，钓两三条就定下来了；对不上时重新来过。
查不到（读不出、表里没有）就是不认识，返回 None，操作器照旧所有技能都防着。
2026-12-26 安卓冰霜海峡两轮 215 条：30 条技能鱼的技能与表全对上，其余没有技能（evidence/2026-12-26-fish-id）。
"""

from __future__ import annotations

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


class Book:
    """一次任务一本：记着可能在哪几片海域。"""

    def __init__(self, fish=None):
        self.fish = json.loads(TABLE.read_text(encoding="utf-8"))["fish"] if fish is None else fish
        self.maps = None

    def look(self, hp, now=None):
        """开局距离 hp 的是哪种鱼；now 是时间戳（秒），不给就是现在。"""
        second = (time.time() if now is None else now) % 3600
        half = 1 if second < 1800 else 2
        near = min(second % 1800, 1800 - second % 1800) < SWITCH_MARGIN
        found = [f for f in self.fish if f["hp"] == hp and (near or f["time"] in (0, half))]
        if not found:
            return None
        here = {f["map"] for f in found}
        self.maps = (self.maps & here if self.maps else here) or here
        found = [f for f in found if f["map"] in self.maps]
        return Species(hp, tuple(dict.fromkeys(f["name"] for f in found)), frozenset(s for f in found for s in f["skills"]),
                       len(self.maps) == 1 and any(f["grade"] > 1 for f in found), len(self.maps) == 1)
