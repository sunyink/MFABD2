"""一轮套利的账：哪些事没做成、为什么；日期表和柜台对过几次；哪些卡带没解锁；哪些东西柜台上没有；价目表读砸过几次。

一样东西、一个阶段没做成都只影响它自己，后面照跑，所以要有一处把没做成的事攒起来，收尾时一起说。
只在内存里：阶段准备（ArbitrageStagePrepare）按任务号开账，换一个任务就清空；同一个任务里重进总入口不清。
"""

from utils import mfaalog
from utils.name_i18n import canon

MARKET_TRIES = 2        # 一轮最多扫几次价目表：一次约 5 分钟，连着读砸说明再扫也一样
CALENDAR_STRIKES = 2    # 日期表一次都没对上、却对不上这么多次，就当它过期了，这一轮不再按表出售


def _blank(task=None):
    return {"task": task, "notes": [], "market_failures": 0, "rate_hits": 0, "rate_misses": 0, "locked": set(),
            "absent": {}}


_ROUND = _blank()


def begin(task_id) -> None:
    if _ROUND["task"] != task_id:
        _ROUND.update(_blank(task_id))


def note(stage: str, text: str) -> None:
    """记一件没做成的事，当场也打一行警告。stage 写「①开局变现」这类阶段名。"""
    line = f"{stage}｜{text}" if stage else text
    mfaalog.warning(f"[Arbitrage] {line}")
    if line not in _ROUND["notes"]:
        _ROUND["notes"].append(line)


def notes() -> list[str]:
    return list(_ROUND["notes"])


def market_failed() -> None:
    _ROUND["market_failures"] += 1


def market_exhausted() -> bool:
    return _ROUND["market_failures"] >= MARKET_TRIES


def lock_card(title: str) -> None:
    """这张卡带没解锁：这一轮后面的阶段不再去。"""
    _ROUND["locked"].add(title)


def locked_cards() -> frozenset:
    return frozenset(_ROUND["locked"])


def saw_absent(name: str, day: str) -> None:
    """排好序的柜台首屏上没有这样东西：当天后面的阶段不用再去看，除非中间又做了一批。"""
    _ROUND["absent"][canon(name)] = day


def absent_names(day: str) -> frozenset:
    return frozenset(name for name, seen in _ROUND["absent"].items() if seen == day)


def dish_started(name: str | None) -> None:
    """要做这道料理了，前面见过的「没有」不再算数。没读出是哪道（None）就全都不算。"""
    if name is None:
        _ROUND["absent"].clear()
    else:
        _ROUND["absent"].pop(canon(name), None)


def rate_checked(matched: bool) -> None:
    """在柜台打开了一样东西的出售窗口，倍率和日期表对上了／没对上。"""
    _ROUND["rate_hits" if matched else "rate_misses"] += 1


def calendar_proven() -> bool:
    """日期表这一轮对上过、没错过。没对上过之前，柜台首屏没看到的不能当成没货。"""
    return _ROUND["rate_hits"] > 0 and not _ROUND["rate_misses"]


def calendar_refuted() -> bool:
    return not _ROUND["rate_hits"] and _ROUND["rate_misses"] >= CALENDAR_STRIKES
