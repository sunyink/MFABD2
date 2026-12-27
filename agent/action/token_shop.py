"""代币商店兑换里 pipeline 做不了的两处算术：主页面商店定购买数量（两档共用）、月末窗口；
外加给库存记账读主页面商店的代币余额（进店、离店各一次）。

别的判断（认商品、买得起买不起、翻页、停下）都在 pipeline 里，见 TokenShop.json。
"""

import calendar
import json
import re
import time
from datetime import datetime, timezone

from maa.agent.agent_server import AgentServer
from maa.custom_action import CustomAction
from maa.custom_recognition import CustomRecognition

from arbitrage.arbitrage_precise_act import parse_available
from arbitrage.arbitrage_quantity_act import QuantityAdjuster
from recognition.counter import TAG_STORE
from utils import ledger_config, mfaalog, task_journal
from utils.account_sync import current_session, sync_from_context
from utils.ocr_read import GROUPED, clean, grouped_int
from utils.inventory_store import save_token_balance, utc_now


# 读数与调数用哪些节点，写在这个数据节点的 attach 里（PC 覆盖包改它的 slider_range）。
_CONFIG = "Agt_TokenShop_Quantity"


def spare_target(balance, reserve, unit, maximum):
    """余量档买几个：买完后余额不低于保留量，且不超过弹窗 MAX 给的数。"""
    if unit < 1 or maximum < 1:
        raise ValueError(f"单价或 MAX 选量无效: {unit}, {maximum}")
    return max(0, min(maximum, (balance - reserve) // unit))


def total_from(text, quantity):
    """从「16個 3,600」这样的一行里取总价，数量已知。OCR 偶尔漏掉「个」字，读成「163.600」（PC 11-22 实测），
    照样按已知数量拆开；中间的代币图标若被读成一个符号也放过。拆不出、或总价不能被数量整除，返回 None。"""
    digits = re.sub(r"[,.，．]", "", clean(text))
    match = re.fullmatch(str(quantity) + r"[个個]?[^0-9]?([0-9]+)\+?", digits)
    if not match:
        return None
    total = int(match[1])
    return total if total and total % quantity == 0 else None


def balance_from(result):
    """主页面商店右上角的代币余额（Agt_TokenShop_Balance_Ocr 的识别结果）→ 数；读不到返回 None。
    数字左边的代币图标偶尔被读成一个数字，所以只取最右边那个完整的数。"""
    items = (getattr(result, "filtered_results", None) or []) if result is not None and result.hit else []
    found = []
    for item in items:
        text = clean(item.get("text", "") if isinstance(item, dict) else getattr(item, "text", ""))
        box = item.get("box") if isinstance(item, dict) else getattr(item, "box", None)
        if box is not None and re.fullmatch(GROUPED, text):
            found.append((box[0] + box[2], grouped_int(text)))
    return max(found)[1] if found else None


def days_left_in_month(now):
    """本月含今天在内还剩几天。按游戏日算：09:00 KST 换日，正好是 UTC 日期。"""
    day = datetime.fromtimestamp(now, timezone.utc).date()
    return calendar.monthrange(day.year, day.month)[1] - day.day + 1


class _Adjuster(QuantityAdjuster):
    """借套利的数量控件操作与复读（购买弹窗是同一个组件）；名称、行情那些套利专有的核对不走。"""

    def __init__(self, context, config):
        super().__init__(context, config, {"item_name": "代币商店商品", "reserve": 0})

    def total(self, quantity):
        """白字整行报价里的总价。数量已另读（选量那一处），这里只认「数量 + 个 + 总价」，「个」字被漏读也认；
        连续两次一致才算。买不起时总价是红字，被白字过滤掉，读不到，返回 None。"""
        previous = None
        for attempt in range(self.read_attempts):
            if attempt:
                time.sleep(self.read_interval)
            image = self.capture()
            result = self.recognize("cost_node", image)
            items = (getattr(result, "filtered_results", None) or []) if result.hit else []
            texts = [item.get("text", "") if isinstance(item, dict) else getattr(item, "text", "") for item in items]
            value = total_from(texts[0], quantity) if len(texts) == 1 else None
            if value is not None and value == previous:
                return value
            previous = value
        return None

    def balance(self, image):
        """右上角余额，见 balance_from。"""
        value = balance_from(self.recognize("balance_node", image))
        if value is None:
            raise ValueError(f"未读到余额: {self.config['balance_node']}")
        return value

    def settle_quantity(self, reserve):
        self.check_running()
        image = self.capture()
        available = parse_available(self.texts("available_node", image))
        # 保留量为 0（必买档）时 MAX 给的数就是要买的数：不用读余额与总价，少两处会读错的地方。
        # 一个都买不起时 MAX 停在 1 个、「购买」是灰的，由 pipeline 看按钮处理。
        balance = self.balance(image) if reserve else None
        self.action("max_node")
        maximum = self.read()
        if not 1 <= maximum <= available:
            raise RuntimeError(f"MAX 后的选量{maximum}不在 1～可购买{available} 之内")
        if balance is None:
            return {"status": "ready", "selected": maximum, "available": available}
        total = self.total(maximum)
        if total is None:
            return {"status": "poor", "balance": balance, "available": available,
                    "reason": "总价不是白字或读不到，按买不起 1 个处理"}
        if total % maximum or total > balance:
            raise RuntimeError(f"MAX 后的读数对不上: 选量{maximum}、总价{total}、可购买{available}、余额{balance}")
        unit = total // maximum
        target = spare_target(balance, reserve, unit, maximum)
        if not target:
            return {"status": "reserved", "balance": balance, "unit": unit, "available": available,
                    "reason": "买 1 个就会低于保留量"}
        if target < maximum:
            self.adjust(target, maximum, max_selected=maximum)
            if self.read() != target or self.total(target) != target * unit:
                raise RuntimeError(f"调到 {target} 个后的数量或总价核对失败")
        return {"status": "ready", "selected": target, "unit": unit, "total": target * unit,
                "balance": balance, "available": available}


@AgentServer.custom_action("TokenShopQuantity")
class TokenShopQuantity(CustomAction):
    """主页面商店定购买数量。购买弹窗已开；保留量取本节点 attach.reserve（必买档 0，余量档是玩家填的数）。

    点 MAX 后游戏给的是「限购剩余」与「余额够买几个」里小的那个；一个都买不起时停在 1 个、总价变红（用户 11-22 实测）。
    返回 True：数量已调好，后面由 pipeline 点「购买」。只买得了一部分（余额或保留量卡住，没买到限购剩余）时
    顺手打开停下标记——这家店买完这一件就不再往后试，等下次。
    返回 False：一个都不能买，或读数核对不上；由节点的 on_error 关弹窗并让这家店停下（读错时宁可少买，用户 11-22 同意）。
    """

    def run(self, context, argv):
        try:
            reserve = (context.get_node_object(argv.node_name).attach or {}).get("reserve")
            if isinstance(reserve, str) and reserve.strip().isdigit():
                reserve = int(reserve)
            if type(reserve) is not int or reserve < 0:
                raise ValueError(f"保留量应为非负整数: {reserve!r}")
            config = dict(context.get_node_object(_CONFIG).attach or {})
            result = _Adjuster(context, config).settle_quantity(reserve)
            mfaalog.info(f"[TokenShop] {argv.node_name} 保留量{reserve}: {result}")
            if result["status"] != "ready":
                return False
            if result["selected"] < result["available"]:
                TAG_STORE[config["halt_tag"]] = -1
            return True
        except Exception as exc:
            mfaalog.warning(f"[TokenShop] {argv.node_name} 定数量失败，这家店停下: {exc}")
            return False


# 任务号 → 这个任务最近一次进的（店名, 进店节点名）。离店节点九家共用：店名取它，子页签拿进店节点的识别核
_ENTERED: dict = {}


@AgentServer.custom_action("TokenShopBalance")
class TokenShopBalance(CustomAction):
    """主页面商店进店、离店各读一次右上角的代币余额，记成凭证，报表「商店兑换」一节据此列每家店花掉多少
    （代币商店接入计划 §2.4：按店名叫、不读代币名；赛季活动商店不记）。

    参数 {"phase": "enter", "shop": "金线"}（挂在各家 _InShop 上）／ {"phase": "leave"}（九家共用的离店节点，
    店名取本任务最近一次进的店）。离店时先用进店那个节点的识别（子页签文字加亮色）核一遍还在不在这家店：
    回顶时切去别家没切回来，画面上是别家的余额，记成这家的离店余额会算错花掉多少——不在就把离店余额记空。
    只在库存记账开着、账号确认过时读。永远返回 True：读不到只记日志，不打断兑换。
    """

    def run(self, context, argv):
        try:
            raw = argv.custom_action_param
            params = raw if isinstance(raw, dict) else json.loads(str(raw or "{}"))
            phase, task_id = params.get("phase"), argv.task_detail.task_id
            tab = None
            if phase == "enter":
                shop = str(params.get("shop") or "")
                _ENTERED.clear()   # 只留当前任务：任务号单调递增、不复用，旧的用不着
                _ENTERED[task_id] = (shop, argv.node_name)
            elif phase == "leave":
                shop, tab = _ENTERED.get(task_id) or (None, None)
            else:
                raise ValueError(f"参数 phase 不对：{phase!r}")
            if not shop:
                mfaalog.warning(f"[TokenShop] ⚠️ 代币余额（{phase}）：不知道是哪家店，不记")
                return True
            if not ledger_config.ledger_options(current_session())["scan"]:
                return True
            if not sync_from_context(context, where="TokenShopBalance", stop=False):
                mfaalog.warning(f"[TokenShop] ⚠️ 账号未确认，{shop}的代币余额不记")
                return True
            image = context.tasker.controller.post_screencap().wait().get()
            if image is None or not getattr(image, "size", 0):
                raise RuntimeError("截图失败")
            elsewhere = bool(tab) and not getattr(context.run_recognition(tab, image), "hit", False)
            if elsewhere:
                balance = None
            else:
                attach = getattr(context.get_node_object(_CONFIG), "attach", None) or {}
                balance = balance_from(context.run_recognition(attach.get("balance_node", "Agt_TokenShop_Balance_Ocr"), image))
            saved = save_token_balance({"shop": shop, "phase": phase, "balance": balance, "at": utc_now(),
                                        "session": task_journal.SESSION,
                                        "task": {"entry": getattr(argv.task_detail, "entry", None), "task_id": task_id}})
            (mfaalog.info if balance is not None else mfaalog.warning)(
                f"[TokenShop] {'⚠️ ' if balance is None else ''}{shop}{'进店' if phase == 'enter' else '离店'}代币余额 "
                + (f"{balance:,}" if balance is not None else f"不记：子页签不是{shop}" if elsewhere else "没读到")
                + ("" if saved else "（⚠️ 存档未写入）"))
        except Exception as exc:
            mfaalog.warning(f"[TokenShop] ⚠️ 代币余额没记成（不影响兑换）：{exc}")
        return True


@AgentServer.custom_recognition("TokenShopMonthEnd")
class TokenShopMonthEnd(CustomRecognition):
    """月末窗口：本月含今天在内还剩不超过 days 天才命中。参数 {"days": 5}。"""

    def analyze(self, context, argv):
        try:
            raw = argv.custom_recognition_param
            days = (raw if isinstance(raw, dict) else json.loads(str(raw)))["days"]
            if type(days) is not int or days < 1:
                raise ValueError(f"days 应为正整数: {days!r}")
            left = days_left_in_month(time.time())
            if left > days:
                return None
            return CustomRecognition.AnalyzeResult(box=(0, 0, 0, 0), detail={"days_left": left, "window": days})
        except Exception as exc:
            mfaalog.warning(f"[TokenShop] 月末窗口判断失败，按没到处理: {exc}")
            return None
