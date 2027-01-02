"""刷粉买天赋神药：先进 C4 看声望笑脸，再在 C4 的商人那里按调用方给的瓶数分单买（每单最多 99999），单价必须是 45。

C4 声望平时是白脸（普通），神药 50；做完一个每周探索变绿脸（良好）30 天，商店九折、神药 45。所以先跑 WeeklyBoard_Entry：
它进 C4 看笑脸，绿脸直接打标退出，白脸就去布告栏接一个 C4 任务做完。拿到绿脸后在 C4 寻路到商人进店；走不到时
Arbitrage_Replenish_EnsureShop 会回卡带 5 的商人兜底（折扣跟柜台走，任何商人选 C4 柜台都是 45）。
瓶数由调用方给（刷粉方案的 plan.tonic.purchased），这里不另算。每单走套利的精确购买 execute_buy（选柜台、按名字找商品、
MIN 读单价、调数、点「购买」、按金币差核对）。拿不到绿脸、或绿脸时单价仍不是 45 就停；点了「购买」却核不上的单不重买，停下等人看。
"""

from arbitrage.arbitrage_precise_act import execute_buy
from arbitrage.arbitrage_replenish_act import ensure_shop
from utils import mfaalog

from .currency_read import read_bar_stable

# 砍价要花神药，神药又不吃砍价折扣，所以走不砍价的入口。
SHOP_ENTRY = "Arbitrage_Merchant_NoDiscount_Entry"
TO_MERCHANT = "Arbitrage_Sandplay_QuickMove"
# 回箱庭：刷粉的回箱庭入口——成就横幅在就先等它走，在箱庭但顶栏还读不了就每秒再看（之后都要读顶栏，横幅会挡住它）。
# 两个等待节点的 max_hit 在整个任务里累计，每次调用之前清零。
TO_SANDBOX = "EquipPowder_ToSandBox"
ACHIEVEMENT, TOPBAR_WAIT = "EquipPowder_Achievement_Wait", "EquipPowder_TopBar_Wait"
WEEKLY_ENTRY = "WeeklyBoard_Entry"
WEEKLY_GOOD = "WeeklyBoard_RepGood"
WEEKLY_REWARD = "WeeklyBoard_Reward"        # 每周探索的完成页：命中过说明做完了一个，奖励已入库
DEFAULTS = {"item_name": "天赋神药", "shop_name": "大逃脱", "price": 45, "order_max": 99999}
_KEPT = ("status", "unit_price", "selected", "actual_quantity", "actual_spent", "gold", "gold_after",
         "owned", "owned_after", "reason")


def to_sandbox(context):
    """回箱庭并等顶栏读得了，再往下读顶栏（刷粉与买药共用这一份）。返回跑过的节点名。"""
    for node in (ACHIEVEMENT, TOPBAR_WAIT):
        context.clear_hit_count(node)
    detail = context.run_task(TO_SANDBOX)
    return set() if detail is None else {node.name for node in detail.nodes if node.name}


class TonicStop(RuntimeError):
    """买药做不下去；discount 为真表示 C4 的九折没拿到。"""

    def __init__(self, message, discount=False):
        super().__init__(message)
        self.discount = discount


def shop_config(config=None) -> dict:
    """买药用的柜台、单价与每单上限：节点 Agt_EquipPowder_Operator.attach.tonic_shop 盖在 DEFAULTS 上。
    刷粉求方案时的神药单价也从这里取，两边是同一个数。"""
    return {**DEFAULTS, **(config or {})}


class TonicBuyer:
    def __init__(self, context, config=None):
        self.context = context
        self.config = shop_config(config)
        self.in_shop = False
        self.summary = None
        self.rewarded = False           # 这次看脸时做完过一个每周探索（奖励已入库）

    # ---------- 页面 ----------
    def check_running(self):
        if self.context.tasker.stopping:
            raise TonicStop("任务已停止")

    def run(self, entry, override=None):
        self.check_running()
        detail = self.context.run_task(entry, override or {})
        return set() if detail is None else {node.name for node in detail.nodes if node.name}

    def enter_shop(self, at_merchant=False):
        """进商店列表。at_merchant：先在当前箱庭（C4）寻路到商人；走不到也没关系，进店那步会回卡带 5 的商人。"""
        self.check_running()
        local = self.context.clone()
        if not local.set_anchor("Replenish_ShopEntry", SHOP_ENTRY):
            raise TonicStop("进店入口设置失败")
        if at_merchant:
            local.run_task(TO_MERCHANT)
        try:
            ensure_shop(local)
        except RuntimeError as exc:
            raise TonicStop(f"没能进商店：{exc}") from exc
        self.in_shop = True

    def leave_shop(self):
        self.in_shop = False
        self.check_running()
        to_sandbox(self.context)

    def weekly(self, check_only=False):
        """跑一次 WeeklyBoard_Entry（进 C4 看笑脸，白脸就做一个每周探索）；认到绿色笑脸（它在那里打标）才算良好。
        check_only（演练用）：到布告栏旁只再看一次笑脸，不开布告栏、不接任务——接任务会用掉本周次数。"""
        self.in_shop = False
        override = {"WeeklyBoard_Board_Arrive": {"next": [WEEKLY_GOOD]}} if check_only else None
        hits = self.run(WEEKLY_ENTRY, override)
        self.rewarded = self.rewarded or WEEKLY_REWARD in hits
        return WEEKLY_GOOD in hits

    def order(self, request):
        return execute_buy(self.context, request)

    def read_bar(self):
        """箱庭顶栏的金币与神药，连续两次一样才算数；读不到返回 None。买完之后的复核用：截图失败也只返回 None，
        不让已成交的单因为复核出错而没进账（PR #621 机审）。"""
        try:
            record = read_bar_stable(self.context)
        except RuntimeError as exc:
            mfaalog.warning(f"[EquipTonic] 读顶栏出错：{exc}")
            return None
        return None if record is None else {"gold": record["gold"], "tonic": record["tonic"]}

    # ---------- 买 ----------
    def buy(self, quantity, *, dry_run, gold_budget, owned=None):
        """买 quantity 瓶。gold_budget：这次最多能花的金币（金币扣掉保留量）；owned：进店前的神药数，真买时
        用来核对购买页的「拥有」。返回 bought / spent / owned（买完的神药数）/ orders / weekly / simulated / bar。
        中途停下时调用方从 self.summary 取已成交的数；点了「购买」核不上的那一单在 summary["unsure"]。"""
        price, order_max = self.config["price"], self.config["order_max"]
        summary = {"bought": 0, "spent": 0, "owned": owned, "orders": [], "weekly": False, "simulated": 0,
                   "bar": None}
        self.summary = summary          # 中途停下时调用方从这里拿已下的单留痕
        if quantity <= 0:
            return summary
        if quantity * price > gold_budget:
            raise TonicStop(f"买 {quantity:,} 瓶要 {quantity * price:,} 金，金币扣掉保留量只有 {gold_budget:,}")
        if not self.weekly(check_only=dry_run):
            if dry_run:
                mfaalog.warning(f"[EquipTonic] 演练：C4 是白脸，执行时会先去布告栏做一个每周探索把脸刷绿再买；"
                                f"演练不接任务、不进店，{quantity:,} 瓶按买到记")
                summary["simulated"] = quantity
                return summary
            raise TonicStop("没拿到 C4 良好声望（本周布告栏次数用完、没接到 C4 任务，或任务没做完），神药不打折，不买",
                            discount=True)
        summary["weekly"] = True
        self.enter_shop(at_merchant=True)
        try:
            remaining = quantity
            while remaining > 0:
                target = min(remaining, order_max)
                request = {"item_name": self.config["item_name"], "shop_name": self.config["shop_name"],
                           "target": target, "max_unit_price": price, "budget": target * price, "dry_run": dry_run}
                if summary["owned"] is not None and not dry_run:
                    request["expected_owned"] = summary["owned"]
                result = self.order(request)
                status, reason = result.get("status"), result.get("reason") or ""
                summary["orders"].append({key: result.get(key) for key in _KEPT})
                if status == "prepared":
                    # 演练：头一单调好数、核对完就取消；其余各单设置一样，只记数不再重复
                    summary["simulated"] = remaining
                    mfaalog.info(f"[EquipTonic] 演练：第 1 单 {target:,} 瓶调好数、单价 {result.get('unit_price')}，"
                                 f"已取消；共 {quantity:,} 瓶按买到记")
                    break
                if status in ("confirmed", "partial"):
                    amount, spent = result["actual_quantity"], result["actual_spent"]
                    summary["bought"] += amount
                    summary["spent"] += spent
                    summary["owned"] = result["owned_after"]
                    remaining -= amount
                    mfaalog.info(f"[EquipTonic] 买到 {amount:,} 瓶，金币 -{spent:,}；神药现有 {summary['owned']:,}"
                                 + (f"，还要买 {remaining:,}" if remaining else ""))
                    if remaining and result.get("return_ok") is False:
                        self.enter_shop()
                    continue
                unit = result.get("unit_price")
                if status == "skipped" and type(unit) is int and unit > price:
                    raise TonicStop(f"C4 笑脸是绿的，神药单价却是 {unit}，不是 {price}", discount=True)
                if status == "unknown":
                    # 这一单买没买成说不准：记下单子的瓶数与金额，调用方据此在结束记录里标「说不准」（同强化的 made.unsure）
                    summary["unsure"] = {"bottles": target, "gold": target * price}
                    raise TonicStop("点了「购买」但金币核不上，这一单买没买成说不准；不重买，停在这里等人看"
                                    + (f"（{reason}）" if reason else ""))
                raise TonicStop(f"这一单没买（{status}）" + (f"：{reason}" if reason else ""))
        finally:
            if self.in_shop:
                self.leave_shop()
        if summary["bought"]:
            summary["bar"] = self.read_bar()
            bar = summary["bar"]
            if bar is None:
                mfaalog.warning("[EquipTonic] 买完回箱庭没读到顶栏的金币与神药，没能复核")
            elif bar["tonic"] != summary["owned"]:
                mfaalog.warning(f"[EquipTonic] 顶栏神药 {bar['tonic']:,}，按购买页算应为 {summary['owned']:,}")
        return summary
