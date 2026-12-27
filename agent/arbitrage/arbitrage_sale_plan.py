"""出售安排：每样东西去哪张卡带、按什么顺序走。纯计算，不碰游戏。

一个目标是 {"name", "reserve", "counters": [(卡带标题, 倍率), …]}。
"""

from .arbitrage_catalog import card_index


def assign(targets, locked=frozenset()) -> dict:
    """{商品: (卡带标题, 倍率)}。能去的卡带都没解锁的不在里面。

    尽量少跑柜台：只有一张可去的先定下来；其余能并到已经要去的那张就并过去，
    并不过去的挑能顺带最多东西的一张，再相同就挑列表里靠上的。
    """
    options = {t["name"]: [pair for pair in t["counters"] if pair[0] not in locked] for t in targets}
    options = {name: pairs for name, pairs in options.items() if pairs}
    chosen = {}
    for name in sorted(options, key=lambda name: len(options[name])):       # 排序稳定：选择少的先定
        used = {card for card, _ in chosen.values()}
        waiting = [pairs for other, pairs in options.items() if other not in chosen]

        def worth(pair):
            shared = sum(any(card == pair[0] for card, _ in pairs) for pairs in waiting)
            return pair[0] not in used, -shared, card_index(pair[0])

        chosen[name] = min(options[name], key=worth)
    return chosen


def next_stop(targets, locked=frozenset(), at=None):
    """接下来卖哪样：(目标, 卡带标题, 倍率, 能不能接着往下找)；一样都去不了返回 None。

    按柜台列表从上到下走。at 是列表现在停在第几张，往下还有要去的就接着找，不必先滑回顶上；
    走过头了或不知道停在哪，就从头来。
    """
    chosen = assign(targets, locked)
    stops = sorted((t for t in targets if t["name"] in chosen), key=lambda t: card_index(chosen[t["name"]][0]))
    if not stops:
        return None
    ahead = [t for t in stops if at is not None and card_index(chosen[t["name"]][0]) >= at]
    target = (ahead or stops)[0]
    return target, *chosen[target["name"]], bool(ahead)
