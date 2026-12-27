"""一轮套利的账：哪些事没做成、为什么；价目表这一轮读砸过几次。

一样东西、一个阶段没做成都只影响它自己，后面照跑，所以要有一处把没做成的事攒起来，收尾时一起说。
只在内存里：阶段准备（ArbitrageStagePrepare）按任务号开账，换一个任务就清空；同一个任务里重进总入口不清。
"""

from utils import mfaalog

MARKET_TRIES = 2        # 一轮最多扫几次价目表：一次约 5 分钟，连着读砸说明再扫也一样
_ROUND = {"task": None, "notes": [], "market_failures": 0}


def begin(task_id) -> None:
    if _ROUND["task"] != task_id:
        _ROUND.update(task=task_id, notes=[], market_failures=0)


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
