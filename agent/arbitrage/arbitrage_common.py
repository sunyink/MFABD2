"""套利各处共用的小件。"""

from collections import OrderedDict
import time

from utils.ocr_read import clean


class Recent(OrderedDict):
    """按任务号留存的小缓存：只留最近 16 个任务，重新写入的算最新。用法和普通字典一样。"""

    LIMIT = 16

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.move_to_end(key)
        while len(self) > self.LIMIT:
            self.popitem(last=False)


def whole(value, label, minimum=0):
    """必须是不小于 minimum 的整数（布尔、数字文字都不算），原样返回；不是就抛 ValueError。"""
    if type(value) is not int or value < minimum:
        raise ValueError(f"{label}必须是不小于{minimum}的整数")
    return value


def bare(text) -> str:
    """识别文字去空白、全角转半角；None 当空串。"""
    return clean(text or "")


def is_active(node) -> bool:
    """节点没被界面关掉、命中上限也不是 0。"""
    return node.get("enabled", True) and node.get("max_hit", 2 ** 32 - 1) != 0


def node_enabled(context, name) -> bool:
    node = context.get_node_data(name)
    if not isinstance(node, dict):
        raise ValueError(f"配置节点不可读: {name}")
    return is_active(node)


def settled(look, attempts, interval, reason):
    """连着两次看到一样的才算数，用来挡住动画中途的一闪而过。

    look 抛 ValueError 表示这一次没读清，从头数；别的异常照常往外抛。看够 attempts 次仍不稳定抛 RuntimeError，
    原因用最后一次没读清的说法，都读清了只是在变就用 reason。
    """
    previous = None
    for attempt in range(attempts):
        if attempt:
            time.sleep(interval)
        try:
            value = look()
        except ValueError as exc:
            reason, previous = str(exc), None
            continue
        if value == previous:
            return value
        previous = value
    raise RuntimeError(reason)
