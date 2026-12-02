"""刷精炼粉末：读库存 → 求解器出方案 → 操作器按「配方 × 等级 × 件数」批次在制作页逐批制作、强化、自动分解。

EquipPowderPlan（任务入口用）：在箱庭读顶栏金币与天赋神药、仓检五种装备制作材料，按用户设置求方案并写进日志；
执行方式为演练或执行时接着交给操作器。EquipPowderRun（测试用）：直接按给定批次执行。

操作器每批：回选择页 → 页签 → N 装图标 → 制作页核对装备名 → 强化设置弹窗 → 勾自动分解 → 设目标等级与件数
→ 核对「总计 N 件」与报价（件数 × 每件期望价）→ 读金币与神药 → 点「强化」→ 结果框核对件数 → 核对扣数。
只做本批新制作的装备，背包里已有的不动。核对不过就取消弹窗、停下；点了「强化」却没等到结果框时不重点。
结果框一出来就把这一批记进做掉的数，之后哪一步核对不过停下，结束记录里也有它。
点「强化」前按实读金币核对保留量，开不开米饭补给都查。
补给的量开工时由方案定下，不再重算，每项至多去一趟：
- 神药：第一批之前先进 C4 看声望笑脸（白脸当场做一个每周探索），拿不到绿脸就在动用任何东西之前停下；
  然后先用库存做，做到库存不够下一批、或全部做完时，一趟去 C4 买齐（equip_tonic）；
- 狩猎（开了米饭补给）：做到第一次缺金币或原木的那一批，把这一项排的次数一趟打满，打完核米饭；
  原木读详情弹窗、金币回箱庭读顶栏，到账按实读算。

前后读数（不看库存记账开没开，一律存档）：开始读一次五种材料、精炼粉末与顶栏；执行方式为「执行」时做完回箱庭再读一次。
执行的那次另存两条 powder_run：动手前一条（开始读数是哪次盘点、方案摘要），做完或中途停下时一条（实际做掉、买进、
打到的数，结束读数是哪次盘点；中途停下不补读）。记账报表凭它把这一段单列成「刷粉」，推荐档位凭它扣掉刷粉自己的进出。

推荐档位（只写进日志，不改用户选的）：本账号有相隔一周以上的库存历史时，按每周净进的金币与材料给一个建议（utils/equip_history.py
取历史线、utils/equip_plan.recommend 出建议）；历史不够或算不出就写明原因。
"""

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from maa.agent.agent_server import AgentServer
from maa.context import Context
from maa.custom_action import CustomAction

from utils import equip_history, inventory_report_output, mfaalog, task_journal
from utils.equip_data import (
    BATCH_MAX, GOLD_BY_LEVEL, MATERIALS as MATERIALS_ORDER, MAX_LEVEL, MIN_LEVEL, MODE_LEVELS, POWDER_BY_LEVEL,
    RECIPE_BY_KEY,
)
from utils.equip_plan import KNOWN_RECIPES, build_powder_plan, recommend
from utils.inventory_ledger import build_ledger
from utils.inventory_store import get_events, save_currency_reading, save_powder_run, utc_now
from utils.persistent_store import PersistentStore

from .bag_scan import run_bag_scan
from .currency_read import read_bar_stable
from .equip_tonic import ACHIEVEMENT, TonicBuyer, TonicStop, shop_config, to_sandbox
from .ledger_point import ledger_on, read_top_bar, refresh_report

OPERATOR_CONFIG = "Agt_EquipPowder_Operator"
USER_CONFIG = "Agt_EquipPowder_Config"
# 回箱庭走 equip_tonic.to_sandbox（成就横幅在就先等它走，顶栏读得了才退）。「到了」的判据：入口命中里有这两个之一——
# 顶栏读得了（TOPBAR_READY），或等满了顶栏仍读不了、但人确实在箱庭（IN_SANDBOX）。
TO_SANDBOX, IN_SANDBOX, TOPBAR_READY = "EquipPowder_ToSandBox", "Global_ToSandBox_Enter", "EquipPowder_TopBar_Ready"


def in_sandbox(hits) -> bool:
    return bool({IN_SANDBOX, TOPBAR_READY} & set(hits))


# 仓检按简中名找；求解器的材料键 → 仓检名。
MATERIAL_NAMES = {"leather": "普通皮革", "cloth": "普通布料", "peat": "泥炭", "wood": "原木", "iron": "铁矿石"}
# 前后读数：五种材料在扫描类型 C，精炼粉末在 B；一趟按名单找，找齐就停。粉只为记下这次实际得了多少，读不到不拦方案。
POWDER_NAME = "精炼粉末"
READ_TARGETS = [*MATERIAL_NAMES.values(), POWDER_NAME]
READ_SCOPE = ["B", "C"]
OPEN_LABEL, CLOSE_LABEL = "刷粉开始", "刷粉结束"
# 推荐档位看这几样的每周进账：求解器的键 → 账里的名字。
INCOME_NAMES = {"gold": "金币", **MATERIAL_NAMES}
MODE_NAMES = {"conserve": "温存金币", "deep": "尽量多粉"}
STOP_NAMES = {"cash": "金币用到保留量", "tonic": "库存神药用到保留量", "materials": "材料做完",
              "level": "+4 档按设计不做 5 药件"}
RUN_MODES = ("plan", "dry_run", "execute")
# 留痕：GUI 控制台的日志不落盘，方案与每批结果追加到这里；文件名以 custom.log 开头，MFAA 导出日志包时一并收走。
TRAIL_NAME = "custom.log.equip_powder.jsonl.log"
TRAIL_MAX_BYTES = 2_000_000


def trail(event, **fields):
    """留痕写不成只记 debug，不影响刷粉本身。"""
    try:
        directory = Path(__file__).resolve().parents[2] / "debug"
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / TRAIL_NAME
        if target.exists() and target.stat().st_size > TRAIL_MAX_BYTES:
            target.replace(target.with_name(TRAIL_NAME.replace(".jsonl.log", ".prev.jsonl.log")))
        line = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event, **fields}
        with target.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except Exception as exc:
        mfaalog.debug(f"[EquipPowder] 留痕写入失败: {exc!r}")

_LEVEL_ANCHORS = {1: "Agt_EquipPowder_Level_Min", 3: "Agt_EquipPowder_Level_3", 6: "Agt_EquipPowder_Level_6",
                  9: "Agt_EquipPowder_Level_Max"}


class StopRun(RuntimeError):
    """这一批做不下去；消息给用户看。"""


class DiscountOff(StopRun):
    """方案要买神药，但 C4 声望拿不到良好、单价不是 45：整个任务停下。"""


def tonic_stop(exc):
    return (DiscountOff if exc.discount else StopRun)(str(exc))


def parse_request(raw, recipes):
    """custom_action_param → (批次列表, dry_run)。批次直接给，或给求解请求 request 现算。"""
    params = raw if isinstance(raw, dict) else json.loads(str(raw or "{}"))
    if not isinstance(params, dict) or set(params) - {"batches", "request", "dry_run"}:
        raise ValueError("参数只能含 batches、request、dry_run")
    dry_run = params.get("dry_run", True)
    if type(dry_run) is not bool:
        raise ValueError("dry_run 必须是 true 或 false")
    if params.get("request") is not None:
        if params.get("batches"):
            raise ValueError("batches 与 request 只能给一个")
        plan = build_powder_plan(params["request"])["plan"]
        farm = plan.get("farm") or {}
        if plan["tonic"]["purchased"] or farm.get("gold_runs") or farm.get("wood_runs"):
            # 这里只按批次做：要狩猎或买药的方案照批次做，会先用掉现货、到缺的那批才停
            raise ValueError("这份方案要狩猎或买神药，测试入口不做补给；请走任务主体 EquipPowderPlan，"
                             "或在 request 里关掉买药、不给 farm")
        batches = plan["batches"]
    else:
        batches = params.get("batches") or []
    if not isinstance(batches, list):
        raise ValueError("batches 必须是列表")
    clean = []
    for batch in batches:
        if not isinstance(batch, dict):
            raise ValueError(f"批次格式不对: {batch!r}")
        recipe, level, count = batch.get("recipe"), batch.get("level"), batch.get("count")
        if recipe not in recipes or recipe not in RECIPE_BY_KEY:
            raise ValueError(f"不认识的配方: {recipe!r}")
        if type(level) is not int or not MIN_LEVEL <= level <= MAX_LEVEL:
            raise ValueError(f"目标等级要在 {MIN_LEVEL}～{MAX_LEVEL}: {level!r}")
        if type(count) is not int or not 1 <= count <= BATCH_MAX:
            raise ValueError(f"每批件数要在 1～{BATCH_MAX}: {count!r}")
        clean.append({"recipe": recipe, "level": level, "count": count})
    return clean, dry_run


def fine_clicks(diff):
    """从当前数量差 diff 用 ±100 与 ±1 走到目标最少要点几下。"""
    return min(abs(m) + abs(diff - 100 * m) for m in (diff // 100, -(-diff // 100)))


def _numbers(texts):
    return [int(n) for n in re.findall(r"\d+", "".join(texts))]


def batch_cost(recipe, level, count, quote) -> dict:
    """一批按报价与配方该花的金币、神药、各材料，与该得的粉。"""
    spec = RECIPE_BY_KEY[recipe]
    return {"recipe": recipe, "level": level, "count": count, "gold": quote, "tonic": count * spec.tonic,
            "powder": count * POWDER_BY_LEVEL[level],
            "materials": {MATERIAL_NAMES[key]: count * amount
                          for key, amount in zip(MATERIALS_ORDER, spec.materials) if amount}}


class PowderOperator:
    def __init__(self, context, config, dry_run, gold_reserve, supply=None):
        """gold_reserve：金币保留量。每批点「强化」前按实读金币核对，扣掉保留量不够报价就停（开不开米饭补给都查）。
        supply：方案排了狩猎时给——预计的金币与原木、两者的保留量、每次狩猎的产出、排了几次。
        每批开始前按预计库存检查，第一次缺的时候把方案排的次数一趟打满。
        tonic：方案要买神药时由 plan_tonic 设——预计的神药与金币、还要买几瓶。"""
        self.context = context
        self.config = config
        self.dry_run = dry_run
        self.gold_reserve = gold_reserve
        self.read_attempts = int(config.get("read_attempts", 3))
        self.read_interval = int(config.get("read_interval_ms", 150)) / 1000
        self.max_adjustments = int(config.get("max_adjustments", 60))
        self.adjustments = 0
        self.on_page = None             # 当前开着哪个配方的制作页
        self.popup_open = False
        self.supply = supply
        self.hunter = Hunter(self)
        self.tonic = None
        self.buyer = None
        # 真做掉的数留在实例上：中途停下时存摘要也拿得到。演练不记。
        self.total = {"batches": 0, "items": 0, "gold": 0, "tonic": 0, "powder": 0,
                      "materials": dict.fromkeys(MATERIAL_NAMES.values(), 0)}
        self.unsure = None              # 点了「强化」却没等到结果框的那一批：做没做成说不准，不算进 total
        self.hunted = {}                # 打过的狩猎：{"gold" | "wood": {"runs", "rice", "got"}}
        self.discount_seen = False      # 要买药时：C4 笑脸看过了（任务主体在留开始记录之前先看，run 就不再看）

    def plan_tonic(self, stock, to_buy):
        """方案开工时定下要买 to_buy 瓶；这个数之后不再重算。"""
        self.tonic = {"stock": stock["tonic"], "gold": stock["gold"], "to_buy": to_buy, "bought": 0, "spent": 0}
        self.buyer = TonicBuyer(self.context, self.config.get("tonic_shop"))

    # ---------- 基础 ----------
    def check_running(self):
        if self.context.tasker.stopping:
            raise StopRun("任务已停止")

    def capture(self):
        self.check_running()
        image = self.context.tasker.controller.post_screencap().wait().get()
        if image is None or not image.size:
            raise StopRun("截图失败")
        return image

    def recognize(self, node, image):
        result = self.context.run_recognition(node, image)
        if result is None:
            raise RuntimeError(f"识别未执行: {node}")
        return result

    def texts(self, node, image):
        result = self.recognize(node, image)
        if not result.hit:
            return []
        items = getattr(result, "filtered_results", None) or getattr(result, "all_results", None) or []
        return [item.get("text", "") if isinstance(item, dict) else getattr(item, "text", "") for item in items]

    def hit(self, node):
        """连续两张截图结论一致才算数；读满 read_attempts 张都没有相邻两张一致就停，不拿最后一张当结论
        （判双倍、勾自动分解都靠它，真 / 假 / 真时取哪个都可能做错事）。"""
        previous = None
        for attempt in range(self.read_attempts):
            if attempt:
                time.sleep(self.read_interval)
            value = self.recognize(node, self.capture()).hit
            if value == previous:
                return value
            previous = value
        raise StopRun(f"{node} 认得到认不到来回变，连读 {self.read_attempts} 张没有相邻两张一致")

    def sub_texts(self, node, image):
        """And 节点每项子识别过滤后的文字，按 all_of 的顺序；没命中返回空。"""
        result = self.recognize(node, image)
        if not result.hit or not isinstance(result.raw_detail, list):
            return []
        return [[item.get("text", "") for item in ((sub.get("detail") or {}).get("filtered") or [])]
                for sub in result.raw_detail]

    def number(self, node, parse=None, subs=False) -> Any:
        """连续两张截图读到同一个数才接受。subs：节点是 And，交给 parse 的是各子识别的文字。"""
        previous, reason = None, f"{node} 没读到数"
        for attempt in range(self.read_attempts):
            if attempt:
                time.sleep(self.read_interval)
            image = self.capture()
            texts = self.sub_texts(node, image) if subs else self.texts(node, image)
            try:
                value = parse(texts) if parse else _single(texts, node)
            except ValueError as exc:
                previous, reason = None, str(exc)
                continue
            if value == previous:
                return value
            previous = value
        raise StopRun(reason if previous is None else f"{node} 读数不稳定")

    def click(self, node, x=None, *, capped=True):
        """capped：受本批点按上限约束。取消弹窗那一下不受：调数点满了也得关得上。"""
        self.check_running()
        if capped and self.adjustments >= self.max_adjustments:
            raise StopRun("本批点按次数超过上限")
        override = {}
        if x is not None:
            target = list(self.context.get_node_object(node).action.param.target)
            target[0] = x
            override = {node: {"target": target}}
        result = self.context.run_action(node, pipeline_override=override)
        self.adjustments += 1
        if result is None or not result.success:
            raise StopRun(f"点击失败: {node}")

    def task(self, entry):
        """调起一条链，返回命中过的节点名。成就横幅那个等待节点的 max_hit 在整个任务里累计，每条链之前都清零：
        哪条链回跳到它（读右上、点「强化」、选 9 号狩猎场），都从头有 15 次。"""
        self.check_running()
        self.context.clear_hit_count(ACHIEVEMENT)
        detail = self.context.run_task(entry)
        return set() if detail is None else {node.name for node in detail.nodes if node.name}

    # ---------- 页面 ----------
    def open_recipe(self, recipe):
        spec = self.config["recipes"][recipe]
        if self.on_page == recipe and self.hit("EquipPowder_CraftPage"):
            self.check_name(recipe)
            return
        self.on_page = None
        self.context.clear_hit_count("EquipPowder_CraftPage_Back")   # 它的 max_hit 在整个任务里累计，每次导航前清零
        self.task("EquipPowder_Open")
        if not self.hit("EquipPowder_SelectPage"):
            raise StopRun("没能回到装备制作的选择页")
        # 页签是开关式的：上次选中的页签返回后仍选中，再点一下反而回到「全部」，所以找不到图标就再点一次。
        for _ in range(2):
            if spec["tab"] not in self.task(spec["tab"]):
                raise StopRun(f"选择页没点上页签 {spec['tab']}")
            if "EquipPowder_CraftPage" in self.task(spec["item"]):
                break
        else:
            raise StopRun(f"没找到 N 装 {RECIPE_BY_KEY[recipe].name}，或没进到它的制作页")
        self.check_name(recipe)
        self.on_page = recipe

    def check_name(self, recipe):
        text = "".join(self.texts("Agt_EquipPowder_CraftName_Ocr", self.capture()))
        if not any(name in text for name in self.config["recipes"][recipe]["names"]):
            raise StopRun(f"制作页的装备名对不上：要 {RECIPE_BY_KEY[recipe].name}，读到「{text}」")

    def open_popup(self):
        if "EquipPowder_Settings_Popup" not in self.task("EquipPowder_Settings_Open"):
            raise StopRun("强化设置弹窗没打开")
        self.popup_open = True

    def cancel(self):
        """取消强化设置弹窗；确认关掉了才清标记。"""
        if not self.popup_open:
            return
        self.click("Agt_EquipPowder_Cancel", capped=False)
        if self.hit("EquipPowder_Settings_Popup"):
            raise StopRun("强化设置弹窗没关掉")
        self.popup_open = False

    # ---------- 弹窗里的设置 ----------
    def ensure_auto(self):
        for _ in range(3):
            if self.hit("Agt_EquipPowder_AutoOn_Ocr"):
                return
            self.click("Agt_EquipPowder_AutoToggle")
        if not self.hit("Agt_EquipPowder_AutoOn_Ocr"):
            raise StopRun("没能勾上自动分解")

    def read_level(self):
        value = self.number("Agt_EquipPowder_Level_Ocr")
        if not MIN_LEVEL <= value <= MAX_LEVEL:
            raise StopRun(f"目标强化值读数越界: {value}")
        return value

    def set_level(self, level):
        current = self.read_level()
        anchor = min(_LEVEL_ANCHORS, key=lambda a: (abs(a - level), a))
        if abs(anchor - level) < abs(current - level):
            self.click(_LEVEL_ANCHORS[anchor])
            current = self.read_level()
        while current != level:
            before = current
            self.click("Agt_EquipPowder_Level_Plus" if level > current else "Agt_EquipPowder_Level_Minus")
            current = self.read_level()
            if abs(level - current) >= abs(level - before):
                raise StopRun(f"目标强化值调不过去: {before}→{current}，要 {level}")
        return current

    def read_count(self, maximum=BATCH_MAX):
        value = self.number("Agt_EquipPowder_Count_Ocr")
        if not 1 <= value <= maximum:
            raise StopRun(f"制作数量读数越界: {value}")
        return value

    def set_count(self, count):
        """设好件数，返回弹窗里读到的件数。演练里游戏给的上限不够这一批时不停：演练的狩猎、买药只记账、
        没真到账，靠补给才够的批次在游戏里本来就做不满，按上限设好、照样核对设置与报价。"""
        self.click("Agt_EquipPowder_Count_Max")
        maximum = current = self.read_count()
        if maximum < count:
            if not self.dry_run:
                raise StopRun(f"制作数量最多只能到 {maximum}，本批要 {count}（材料、神药或金币不够）")
            mfaalog.info(f"[EquipPowder] 演练：游戏里这批最多做 {maximum:,} 件，方案要 {count:,}——演练的补给只记账、"
                         "没真到账（方案没排补给的话，就是真的不够）；按上限设好、照样核对")
            count = maximum
        if fine_clicks(count - current) > 1 + fine_clicks(count - 1):
            self.click("Agt_EquipPowder_Count_Min")
            current = self.read_count(maximum)
        if fine_clicks(count - current) > 4 and maximum > 1:
            current = self.slide(count, maximum)
        while current != count:
            before, diff = current, count - current
            step = min((diff // 100, -(-diff // 100)), key=lambda m: abs(m) + abs(diff - 100 * m))
            if step:
                self.click("Agt_EquipPowder_Count_Plus100" if step > 0 else "Agt_EquipPowder_Count_Minus100")
            else:
                self.click("Agt_EquipPowder_Count_Plus" if diff > 0 else "Agt_EquipPowder_Count_Minus")
            current = self.read_count(maximum)
            if fine_clicks(count - current) >= fine_clicks(count - before):
                raise StopRun(f"制作数量调不过去: {before}→{current}，要 {count}")
        return current

    def slide(self, count, maximum):
        """点滑条粗调：按 1～MAX 线性插值落点，读回来按偏差再修，最多点 3 下，剩下的交给 ±100、±1。"""
        left, right = self.context.get_node_object("Agt_EquipPowder_Count_Slider").attach["range"]
        per = (right - left) / (maximum - 1)
        x, probes = left + round((count - 1) * per), 0
        while True:
            x = min(max(x, left), right)
            self.click("Agt_EquipPowder_Count_Slider", x)
            value = self.read_count(maximum)
            probes += 1
            step = round((count - value) * per)
            if fine_clicks(count - value) <= 2 or probes == 3 or not step:     # 差不到一像素，再点也在原地
                return value
            x += step

    def bar(self) -> tuple[int, int]:
        """右上的（金币, 神药）。读之前先过 EquipPowder_Bar_Wait：成就横幅在就等它走（回跳防御），右上四项都认得到才往下，
        最长 15 秒——不靠认出横幅也等得到。读不到或读不稳（结果框刚出来时数字还在滚）就整个再来一回，还不行才停。
        强化弹窗里、结果框上、演练都走这里（12-02 PC 实跑：横幅没认出来、盖住金币图标约 3 秒，原先读半秒就停了）。"""
        for attempt in range(2):
            self.task("EquipPowder_Bar_Wait")
            try:
                return self.number("Agt_EquipPowder_Bar_Ocr", _bar, subs=True)
            except StopRun:
                if attempt:
                    raise
        raise AssertionError("unreachable")

    def check_quote(self, level, count):
        total = self.number("Agt_EquipPowder_Total_Ocr", _total)
        quote = self.number("Agt_EquipPowder_Quote_Ocr")
        level_now, count_now = self.read_level(), self.read_count()
        if (level_now, count_now, total) != (level, count, count):
            raise StopRun(f"弹窗设置对不上：等级 {level_now}、数量 {count_now}、总计 {total}，要 +{level} × {count}")
        if quote != count * GOLD_BY_LEVEL[level]:
            raise StopRun(f"报价 {quote} 不等于 {count} × {GOLD_BY_LEVEL[level]}")
        return quote

    # ---------- 执行 ----------
    def execute(self, recipe, level, count, quote):
        gold0, tonic0 = self.bar()
        if self.tonic:
            if tonic0 != self.tonic["stock"]:
                mfaalog.info(f"[EquipPowder] 神药实读 {tonic0:,}，预计 {self.tonic['stock']:,}，按实读")
            self.tonic.update(stock=tonic0, gold=gold0)
        if self.supply and gold0 != self.supply["gold"]:
            mfaalog.info(f"[EquipPowder] 金币实读 {gold0:,}，预计 {self.supply['gold']:,}，按实读")
            self.supply["gold"] = gold0
        if gold0 - self.gold_reserve < quote:
            self.cancel()
            raise StopRun(f"金币 {gold0:,} 扣掉保留量 {self.gold_reserve:,} 后不够本批报价 {quote:,}")
        hits = self.task("EquipPowder_Confirm")
        if "EquipPowder_Confirm" not in hits:
            self.cancel()
            raise StopRun("没点上弹窗的「强化」")
        self.popup_open = False
        cost = batch_cost(recipe, level, count, quote)
        if "EquipPowder_Result" not in hits:
            self.unsure = cost      # 做没做成说不准：不算进做掉的数，记下来让算账的一方知道这一批悬着
            raise StopRun("点了「强化」没等到结果框，本批结果不明；不重做，停在这里等人看")
        # 结果框出来了，这一批已经做了：先记进做掉的数，后面哪一步核对不过停下，结束记录里也有它
        self.book(recipe, count, cost)
        made = _numbers(self.texts("Agt_EquipPowder_Result_Ocr", self.capture()))
        gold1, tonic1 = self.bar()
        if "EquipPowder_Result_Close" not in self.task("EquipPowder_Result_Close"):
            raise StopRun("本批已执行，但结果框没关掉")
        problems = []
        if len(made) < 3 or any(n != count for n in made):
            problems.append(f"结果框件数 {made}，应全为 {count}")
        if gold0 - gold1 != quote:
            problems.append(f"金币扣了 {gold0 - gold1}，报价 {quote}")
        if tonic0 - tonic1 != cost["tonic"]:
            problems.append(f"神药扣了 {tonic0 - tonic1}，应为 {cost['tonic']}")
        if problems:
            raise StopRun("本批已执行，但核对不上：" + "；".join(problems))
        return {key: cost[key] for key in ("gold", "tonic", "powder")}

    def book(self, recipe, count, cost):
        """记下真做掉的一批：预计库存（补给、买药按它判缺）与这次做掉的总数。"""
        self.consume(recipe, count, cost["gold"])
        total = self.total
        total["batches"] += 1
        total["items"] += count
        for key in ("gold", "tonic", "powder"):
            total[key] += cost[key]
        for name, amount in cost["materials"].items():
            total["materials"][name] += amount

    # ---------- 补给：第一次缺时一趟打满 ----------
    def ensure_supply(self, recipe, level, count):
        """这一批的金币或原木不够时去打；一打就把方案排的次数全打完，不按缺口分趟。"""
        if not self.supply:
            return
        self.cover({"gold": count * GOLD_BY_LEVEL[level],
                    "wood": count * RECIPE_BY_KEY[recipe].materials[MATERIALS_ORDER.index("wood")]})

    def cover(self, needs):
        """needs 里的金币或原木扣掉保留量后不够时，把方案排的这一项次数一趟打满（每项至多去一趟）。
        游戏一次弹窗里按每 20 次一轮打完，打完由 Hunter 核米饭与原木的总数。"""
        supply, farm = self.supply, self.supply["farm"]
        for target in ("gold", "wood"):
            if needs.get(target, 0) <= 0:      # 这一批不用的不查：库存低于保留量也与它无关
                continue
            short = needs[target] - (supply[target] - supply["reserve"][target])
            if short <= 0:
                continue
            runs = supply["runs"][target]
            if not runs or runs * farm[target] < short:
                raise StopRun(f"{'金币' if target == 'gold' else '原木'}差 {short:,}，方案剩下的狩猎次数"
                              f" {runs} 补不上")
            got = self.hunter.farm(target, runs)
            supply["runs"][target] = 0
            supply[target] += got
            self.on_page = None

    # ---------- 神药：先用库存，不够或做完时一趟买齐 ----------
    def ensure_tonic(self, recipe, count):
        """库存神药（保留量也先用着）不够这一批时，把方案定下要买的一次买齐。"""
        tonic = self.tonic
        if tonic and tonic["to_buy"] and tonic["stock"] < count * RECIPE_BY_KEY[recipe].tonic:
            self.buy_tonic(f"神药 {tonic['stock']:,} 不够这一批的 {count * RECIPE_BY_KEY[recipe].tonic:,}")

    def buy_tonic(self, why):
        tonic = self.tonic
        quantity, price = tonic["to_buy"], self.buyer.config["price"]
        if self.supply:
            self.cover({"gold": quantity * price})      # 方案排的打金币还没打够时，先补上买药的钱
            tonic["gold"] = self.supply["gold"]
        mfaalog.info(f"[EquipPowder] {why}：去 C4 买方案定下的神药 {quantity:,} 瓶（{quantity * price:,} 金）")
        self.on_page = None
        try:
            got = self.buyer.buy(quantity, dry_run=self.dry_run, gold_budget=tonic["gold"] - self.gold_reserve,
                                 owned=tonic["stock"])
        except Exception as exc:
            # 停下之前已经买成的几单照记（不论停在哪种错上）；点了「购买」核不上的那一单记进 unsure，结束记录据此把
            # 买药的金币当作算不出
            partial = self.buyer.summary or {}
            tonic.update(bought=tonic["bought"] + (partial.get("bought") or 0),
                         spent=tonic["spent"] + (partial.get("spent") or 0))
            if partial.get("unsure"):
                tonic["unsure"] = dict(partial["unsure"])
            trail("tonic", dry_run=self.dry_run, quantity=quantity, why=why,
                  stop=str(exc) if isinstance(exc, TonicStop) else repr(exc), orders=partial.get("orders"))
            if isinstance(exc, TonicStop):
                raise tonic_stop(exc) from exc
            raise
        trail("tonic", dry_run=self.dry_run, quantity=quantity, why=why,
              **{k: got[k] for k in ("bought", "spent", "simulated", "weekly", "bar", "orders")})
        amount = got["bought"] + got["simulated"]
        spent = got["spent"] + got["simulated"] * price
        tonic.update(to_buy=quantity - amount, bought=tonic["bought"] + amount, spent=tonic["spent"] + spent,
                     stock=tonic["stock"] + amount, gold=tonic["gold"] - spent)
        if self.supply:
            self.supply["gold"] -= spent
        if got["bar"]:
            if (got["bar"]["gold"], got["bar"]["tonic"]) != (tonic["gold"], tonic["stock"]):
                mfaalog.info(f"[EquipPowder] 买药后顶栏：金币 {got['bar']['gold']:,}、神药 {got['bar']['tonic']:,}，按实读")
            tonic.update(gold=got["bar"]["gold"], stock=got["bar"]["tonic"])
            if self.supply:
                self.supply["gold"] = got["bar"]["gold"]
        if tonic["to_buy"]:
            raise StopRun(f"方案要买 {quantity:,} 瓶，只买到 {amount:,}")

    def consume(self, recipe, count, quote):
        if self.supply:
            self.supply["gold"] -= quote
            self.supply["wood"] -= count * RECIPE_BY_KEY[recipe].materials[MATERIALS_ORDER.index("wood")]
        if self.tonic:
            self.tonic["gold"] -= quote
            self.tonic["stock"] -= count * RECIPE_BY_KEY[recipe].tonic

    def summary(self) -> dict:
        """这次到现在真做掉、买进、打到的数（演练不算），存进 powder_run 的结束那条。
        点了「强化」没等到结果框的那一批不算进做掉的数，放在 made.unsure：算账的一方据此知道这次有一批悬着。
        买药同理：点了「购买」核不上的那一单不算进买进的数，放在 tonic_bought.unsure。"""
        bought = self.tonic if self.tonic and not self.dry_run else {"bought": 0, "spent": 0}
        made = {**self.total, "materials": dict(self.total["materials"])}
        if self.unsure:
            made["unsure"] = {**self.unsure, "materials": dict(self.unsure["materials"])}
        tonic_bought = {"bottles": bought["bought"], "gold": bought["spent"]}
        if bought.get("unsure"):
            tonic_bought["unsure"] = dict(bought["unsure"])
        return {"made": made, "tonic_bought": tonic_bought,
                "hunts": {target: dict(row) for target, row in self.hunted.items()}}

    def check_discount(self):
        """方案要买神药时，第一批之前先进 C4 看声望笑脸：白脸就当场做一个每周探索刷绿（演练只看、不接任务）。
        拿不到绿脸就在动用任何东西之前停下——不然库存神药连同保留量先被用掉，到买药那一步才发现不打折。
        买药的时机不变：还是先用库存做，到时候一趟买齐。"""
        self.on_page = None
        try:
            good = self.buyer.weekly(check_only=self.dry_run)
        except TonicStop as exc:
            raise tonic_stop(exc) from exc
        if not good and not self.dry_run:
            raise DiscountOff("方案要买神药，但没拿到 C4 良好声望（本周布告栏次数用完、没接到 C4 任务，或任务没做完）；"
                              "还没动用任何东西，整个任务停下")
        self.discount_seen = True
        if good:
            mfaalog.info("[EquipPowder] C4 声望良好，神药按九折买；先用库存做，到时候一趟买齐")
        else:
            mfaalog.warning("[EquipPowder] 演练：C4 是白脸，执行时会在第一批之前先去布告栏做一个每周探索把脸刷绿")

    def run(self, batches):
        if self.tonic and self.tonic["to_buy"] and not self.discount_seen:
            self.check_discount()
        for index, batch in enumerate(batches, 1):
            recipe, level, count = batch["recipe"], batch["level"], batch["count"]
            label = f"第{index}/{len(batches)}批 {RECIPE_BY_KEY[recipe].name} +{level} × {count}"
            self.adjustments = 0
            self.ensure_tonic(recipe, count)
            self.ensure_supply(recipe, level, count)
            self.open_recipe(recipe)
            self.open_popup()
            try:
                self.ensure_auto()
                self.set_level(level)
                shown = self.set_count(count)           # 真执行时一定等于 count；演练可能按游戏的上限设
                quote = self.check_quote(level, shown)
            except Exception:
                try:
                    self.cancel()
                except Exception as cleanup:        # 关不上弹窗只记一笔，停下的原因仍报原来那个
                    mfaalog.warning(f"[EquipPowder] 停下前没关掉强化设置弹窗：{cleanup}")
                raise
            if self.dry_run:
                try:
                    gold, tonic = self.bar()            # 执行时点「强化」前后都要读这一栏，演练也读一次
                finally:
                    self.cancel()
                # 演练也按方案的件数记账，好让后面的批次照样在缺时触发补给
                self.consume(recipe, count, count * GOLD_BY_LEVEL[level])
                trail("batch", dry_run=True, index=index, recipe=recipe, level=level, count=count, shown=shown,
                      quote=quote, bar={"gold": gold, "tonic": tonic})
                mfaalog.info(f"[EquipPowder] 演练 {label}：设置与报价 {quote} 都对"
                             + ("" if shown == count else f"（按游戏上限 {shown:,} 件核的）")
                             + f"，右上读到金币 {gold:,}、神药 {tonic:,}，已取消")
                continue
            done = self.execute(recipe, level, count, quote)       # 记进做掉的数在它里面：结果框一出来就记
            trail("batch", dry_run=False, index=index, recipe=recipe, level=level, count=count, quote=quote, **done)
            mfaalog.info(f"[EquipPowder] {label} 完成：金币 -{done['gold']}，神药 -{done['tonic']}，"
                         f"精炼粉末约 +{done['powder']}")
        if self.tonic and self.tonic["to_buy"]:
            self.buy_tonic("各批都做完了")
        return self.total


class DoubleOff(StopRun):
    """方案要打金币，但今天哥布林遗迹不是双倍：按规则整个任务停下。"""


def _hunt_clicks(diff):
    """从当前次数差 diff 用 ±10 与 ±1 走到目标最少要点几下。"""
    return min(abs(m) + abs(diff - 10 * m) for m in (diff // 10, -(-diff // 10)))


class Hunter:
    """快速狩猎补给：用储备米饭打原木（第 9 号狩猎场）或双倍金币（哥布林遗迹）。

    打开弹窗时由 pipeline 关掉「仅使用免费米饭」（EquipPowder_Hunt_Popup 之后）。游戏当日记住开关状态，
    日常快速狩猎在点 MAX 前自己把它打开（Battle.json 的 QuickHunt_FreeOn_*），这里打完不再复原。
    """

    def __init__(self, op):
        self.op = op

    def open_map(self):
        for node in ("EquipPowder_Hunt_Enter", "EquipPowder_Hunt_ToNine"):
            self.op.context.clear_hit_count(node)
        self.op.task("EquipPowder_Hunt_Open")
        if not self.op.hit("EquipPowder_Hunt_Map"):
            raise StopRun("没能进到快速狩猎的大地图")

    def read_rice(self):
        """储备米饭（说明弹窗「拥有 N 个」）与免费米饭（胶囊「当前/上限」）。"""
        self.open_map()
        free_text = "".join(self.op.texts("Agt_EquipPowder_Rice_Free_Ocr", self.op.capture()))
        free = re.search(r"(\d+)\s*/\s*(\d+)", free_text)
        if "EquipPowder_Rice_Popup" not in self.op.task("EquipPowder_Rice_Detail"):
            raise StopRun("米饭说明没打开")
        try:
            stored = self.op.number("Agt_EquipPowder_Rice_Owned_Ocr", _owned)
        finally:
            self.op.click("Agt_EquipPowder_Hunt_DetailClose")
        return {"stored": stored, "free": int(free[1]) if free else None}

    def gold_double(self):
        self.open_map()
        if "EquipPowder_Hunt_GoldReady" not in self.op.task("EquipPowder_Hunt_Gold"):
            raise StopRun("没选上哥布林遗迹，或奖励角标没加载")
        return self.op.hit("Agt_EquipPowder_Hunt_Double")

    def select(self, target):
        if target == "gold":
            if not self.gold_double():
                raise DoubleOff("今天哥布林遗迹不是双倍金币，按规则不打金币，整个任务停下")
        else:
            self.open_map()
            self.op.task("EquipPowder_Hunt_Wood")
            if not self.op.hit("EquipPowder_Hunt_NineSelected"):
                raise StopRun("没选上第 9 号狩猎场「守山人休息处」")

    def gold_now(self, when):
        """回箱庭（大地图经主界面回去）读顶栏金币，连续两次一致才算；读不到返回 None，不拦狩猎。"""
        self.op.check_running()
        if not in_sandbox(to_sandbox(self.op.context)):
            mfaalog.warning(f"[EquipPowder] {when}没回到箱庭，顶栏金币没读")
            return None
        record = read_bar_stable(self.op.context)
        if record is None:
            mfaalog.warning(f"[EquipPowder] {when}箱庭顶栏的金币没读稳")
            return None
        return record["gold"]

    def read_wood(self):
        """选中 9 号狩猎场后点奖励里的原木图标，读详情弹窗的「拥有 N 个」（同背包详情）。"""
        if "EquipPowder_Hunt_WoodDetail_Popup" not in self.op.task("EquipPowder_Hunt_WoodDetail"):
            raise StopRun("原木详情没打开")
        try:
            return self.op.number("Rec_BagScan_Quantity_Ocr", _owned)
        finally:
            self.op.click("Agt_EquipPowder_Hunt_DetailClose")

    def open_popup(self):
        """打开快速狩猎弹窗，pipeline 接着把「仅使用免费米饭」关掉（关不掉就不打）。"""
        hits = self.op.task("EquipPowder_Hunt_Popup_Open")
        if "EquipPowder_Hunt_Popup" not in hits:
            raise StopRun("快速狩猎弹窗没打开")
        if "EquipPowder_Hunt_FreeOff_Ok" not in hits:
            self.cancel()
            raise StopRun("没能关掉「仅使用免费米饭」")

    def cancel(self):
        self.op.task("EquipPowder_Hunt_Cancel")
        if self.op.hit("EquipPowder_Hunt_Popup"):
            raise StopRun("快速狩猎弹窗没关掉")

    BUTTONS = "Agt_EquipPowder_Hunt_Buttons_Ocr"

    def layout(self):
        """弹窗里按 MIN 那一行推位置的参数（±1 的 x、行偏移、滑条两端），在 BUTTONS 节点的 attach。"""
        return self.op.context.get_node_object(self.BUTTONS).attach

    def buttons(self):
        """当场认 MIN / -10 / +10 / MAX 的位置；±1 与滑条按这一行与 layout() 推。"""
        layout = self.layout()
        result = self.op.recognize(self.BUTTONS, self.op.capture())
        found = {}
        for item in (getattr(result, "all_results", None) or []) if result.hit else []:
            text = re.sub(r"\s+", "", getattr(item, "text", "") or "").upper()
            box = getattr(item, "box", None)
            if box is None:
                continue
            x, y, w, h = (box.x, box.y, box.w, box.h) if hasattr(box, "x") else tuple(box)
            if text in ("MIN", "-10", "+10", "MAX"):
                found[text] = (x + w // 2, y + h // 2)
        if set(found) != {"MIN", "-10", "+10", "MAX"}:
            raise StopRun(f"快速狩猎的次数按钮没认全: {sorted(found)}")
        row = found["MIN"][1] + layout["step_dy"]
        found["-1"], found["+1"] = (layout["minus_x"], row), (layout["plus_x"], row)
        found["slider_y"] = row
        return found

    def press(self, key):
        point = self.buttons()[key]
        self._tap_at(point)

    def _tap_at(self, point):
        self.op.check_running()
        node = "Agt_EquipPowder_Hunt_Tap"
        result = self.op.context.run_action(node, pipeline_override={node: {"target": [point[0], point[1]]}})
        self.op.adjustments += 1
        if result is None or not result.success:
            raise StopRun("快速狩猎弹窗点击失败")

    def read_runs(self, maximum=None):
        runs = self.op.number("Agt_EquipPowder_Hunt_Count_Ocr", _times)
        if runs < 1 or (maximum and runs > maximum):
            raise StopRun(f"快速狩猎次数读数越界: {runs}")
        return runs

    def set_runs(self, runs):
        self.press("MAX")
        maximum = current = self.read_runs()
        if maximum < runs:
            raise StopRun(f"储备米饭只够打 {maximum} 次，要打 {runs} 次")
        if _hunt_clicks(runs - current) > 1 + _hunt_clicks(runs - 1):
            self.press("MIN")
            current = self.read_runs(maximum)
        if _hunt_clicks(runs - current) > 4 and maximum > 1:
            left, right = self.layout()["slider_range"]
            per = (right - left) / (maximum - 1)
            x = left + round((runs - 1) * per)
            for _ in range(3):
                x = min(max(x, left), right)
                self._tap_at((x, self.buttons()["slider_y"]))
                current = self.read_runs(maximum)
                step = round((runs - current) * per)
                if _hunt_clicks(runs - current) <= 2 or not step:     # 差不到一像素，再点也在原地
                    break
                x += step
        while current != runs:
            before, diff = current, runs - current
            step = min((diff // 10, -(-diff // 10)), key=lambda m: abs(m) + abs(diff - 10 * m))
            self.press(("+10" if step > 0 else "-10") if step else ("+1" if diff > 0 else "-1"))
            current = self.read_runs(maximum)
            # ±10 会取整到十位（1 → 10，不是 11），所以只要求离目标更近，不要求正好走 10 格
            if abs(runs - current) >= abs(runs - before):
                raise StopRun(f"快速狩猎次数调不过去: {before}→{current}，要 {runs}")
        return current

    def farm(self, target, runs):
        """打 runs 次，返回到账的金币或原木：原木按原木详情前后实读；金币按打之前、打完各回箱庭读一次顶栏
        （产出跟账号解锁的难度走，不一定是每次 44,000）。金币读不全时先按每次固定产出估着返回，只给后面判缺用；
        存档里到账留空、估算另记 estimate，算账的一方按到账不确定处理（用户 12-01：不按每次 44,000 记）。"""
        farm = self.op.supply["farm"]
        name = "金币" if target == "gold" else "原木"
        gold_before = self.gold_now("打金币之前") if target == "gold" and not self.op.dry_run else None
        self.select(target)
        wood_before = self.read_wood() if target == "wood" else None
        rice_before = self.read_rice()["stored"]
        self.select(target)                     # 读米饭弹窗可能挪了选中，回来再确认一次
        self.op.adjustments = 0
        self.open_popup()
        try:
            self.set_runs(runs)
            cost = self.op.number("Agt_EquipPowder_Hunt_Cost_Ocr")
            if cost != runs * farm["rice_per_run"]:
                raise StopRun(f"「狩猎」按钮上的米饭 {cost} 不等于 {runs} × {farm['rice_per_run']}")
        except Exception:
            self.cancel()
            raise
        if self.op.dry_run:
            self.cancel()
            trail("farm", dry_run=True, target=target, runs=runs, rice=cost)
            mfaalog.info(f"[EquipPowder] 演练：打{name} {runs} 次（米饭 {cost}）设置都对，已取消")
            return runs * farm[target]
        hits = self.op.task("EquipPowder_Hunt_Go")
        if "EquipPowder_Hunt_Go" not in hits:
            self.cancel()
            raise StopRun("没点上「狩猎」")
        # 到账先留空，读到实数才填：中途停下、或读不到只能估的，算账的一方都按「到账不确定」处理，不拿估算当实数
        self.op.hunted[target] = {"runs": runs, "rice": cost, "got": None}
        if "EquipPowder_Hunt_Reward" not in hits:
            raise StopRun("点了「狩猎」没等到奖励页，米饭花没花不确定；不重做，停在这里等人看")
        rice_after = self.read_rice()["stored"]
        got, estimated = runs * farm[target], False
        notes = []
        if rice_before - rice_after != cost:
            notes.append(f"储备米饭少了 {rice_before - rice_after}，应为 {cost}")
        if target == "wood":
            self.select("wood")
            got = self.read_wood() - wood_before
            if got != runs * farm["wood"]:
                notes.append(f"原木多了 {got}，预计 {runs * farm['wood']}")
        else:
            gold_after = self.gold_now("打完金币")
            if gold_before is None or gold_after is None:
                estimated = True
                notes.append(f"打之前或打完的顶栏金币没读到：先按每次 {farm['gold']:,} 估着判缺，记账记作到账不确定")
            else:
                got = gold_after - gold_before
                if got != runs * farm["gold"]:
                    notes.append(f"金币多了 {got:,}，预计 {runs * farm['gold']:,}（按实读算）")
        for note in notes:
            mfaalog.warning(f"[EquipPowder] 狩猎核对：{note}")
        row = self.op.hunted[target]
        if estimated:
            row["estimate"] = got       # got 仍留空
        else:
            row["got"] = got
        trail("farm", dry_run=False, target=target, runs=runs, rice=cost, got=row["got"], estimate=row.get("estimate"),
              notes=notes)
        mfaalog.info(f"[EquipPowder] 打{name} {runs} 次：米饭 -{cost}，{name} {'约 ' if estimated else ''}+{got:,}")
        return got


def _owned(texts):
    """「拥有13,196个」→ 13196；同一行后面的「+」图标等杂字不影响。"""
    match = re.search(r"(?:[拥擁]有|持有)\s*([0-9][0-9,，.]*)\s*[个個]", "".join(texts))
    if not match:
        raise ValueError(f"详情没读到「拥有 N 个」: {texts!r}")
    return int(re.sub(r"\D", "", match[1]))


def _times(texts):
    match = re.search(r"(\d+)\s*次", "".join(texts))
    if not match:
        raise ValueError(f"没读到狩猎次数: {texts!r}")
    return int(match[1])


def _single(texts, node):
    numbers = _numbers(texts)
    if len(numbers) != 1:
        raise ValueError(f"{node} 没有唯一读数: {texts!r}")
    return numbers[0]


def _bar(subs):
    """Agt_EquipPowder_Bar_Ocr 的四项：神药图标、金币、神药、金币图标。"""
    if len(subs) != 4:
        raise ValueError(f"右上没读全（可能被挡住）: {subs!r}")
    return _single(subs[1], "金币"), _single(subs[2], "神药")


def _total(texts):
    """「强化共2000件装备」里的件数；繁中写作「強化共2000個裝備」。"""
    match = re.search(r"(\d+)\s*[件個个]", "".join(texts))
    if not match:
        raise ValueError(f"没读到总计件数: {texts!r}")
    return int(match[1])


def _attach(context, node):
    config = getattr(context.get_node_object(node), "attach", None)
    if not config:
        raise ValueError(f"{node} 缺少 attach 配置")
    return dict(config)


def _gold_reserve(context):
    """金币保留量取刷粉的用户设置（测试入口也按它核对）。"""
    return int(_attach(context, USER_CONFIG).get("gold_reserve"))


def operate(context, batches, dry_run, operator=None):
    operator = operator or PowderOperator(context, _attach(context, OPERATOR_CONFIG), dry_run, _gold_reserve(context))
    mfaalog.info(f"[EquipPowder] {'演练' if dry_run else '开始执行'}：共 {len(batches)} 批、"
                 f"{sum(b['count'] for b in batches):,} 件")
    total = operator.run(batches)
    bought = operator.tonic or {"bought": 0, "spent": 0}
    if dry_run:
        mfaalog.info(f"[EquipPowder] 演练完成：{len(batches)} 批的设置与报价都核对通过，未消耗"
                     + (f"；买药 {bought['bought']:,} 瓶只调了数" if bought["bought"] else ""))
    else:
        mfaalog.info(f"[EquipPowder] 完成 {total['batches']} 批 {total['items']:,} 件：金币 -{total['gold']:,}，"
                     f"神药 -{total['tonic']:,}，精炼粉末约 +{total['powder']:,}"
                     + (f"；买神药 {bought['bought']:,} 瓶，金币 -{bought['spent']:,}" if bought["bought"] else ""))


def _keep_bar(currency, label, scan_id):
    """顶栏读数挂在这次盘点名下存档；存不成只提醒，不拦刷粉。"""
    try:
        if not save_currency_reading({**currency, "label": label, "scan_id": scan_id}):
            mfaalog.warning(f"[EquipPowder] ⚠️ {label}：顶栏读数没写进存档")
    except Exception as exc:
        mfaalog.warning(f"[EquipPowder] ⚠️ {label}：顶栏读数没存成：{exc}")


def _counted(record) -> dict:
    """一次盘点里读到的数（判 0 的记 0）；没读准的不在里面。"""
    return {**dict.fromkeys(record.get("absent") or (), 0), **(record.get("quantities") or {})}


def read_stock(context):
    """刷粉开始的读数：仓检五种装备制作材料与精炼粉末（会先核对账号，扫完原路回箱庭），再读箱庭顶栏的金币与天赋神药。
    顶栏要连续两次读到同样的数才算：方案的保留量、要买几瓶神药都按它定。
    盘点与顶栏读数都存档，不看库存记账开没开。材料与两样货币读不到不按 0 算，直接停；精炼粉末读不到不拦。
    返回（求解器用的库存，这次读数 {"scan_id", "powder"}）。"""
    record = run_bag_scan(context, label=OPEN_LABEL, targets=READ_TARGETS, scope=READ_SCOPE, note="EquipPowder")
    if not record.get("executed"):
        raise StopRun(f"仓检没能执行：{record.get('error')}")
    if not record.get("returned"):
        raise StopRun("仓检后没能正常返回，页面位置未知")
    to_sandbox(context)          # 人已在箱庭：成就横幅在就先等它走、等顶栏读得了，再读
    currency = read_bar_stable(context)
    if currency is None:
        raise StopRun("顶栏的金币或天赋神药没读到，或连读几次对不上")
    _keep_bar(currency, OPEN_LABEL, record["scan_id"])
    counted = _counted(record)
    stock = {}
    for key, name in MATERIAL_NAMES.items():
        if name not in counted:
            raise StopRun(f"仓检没读到 {name}（未知不按 0 算）")
        stock[key] = counted[name]
    stock.update(gold=currency["gold"], tonic=currency["tonic"])
    return stock, {"scan_id": record["scan_id"], "powder": counted.get(POWDER_NAME)}


def read_closing(context):
    """执行做完后的读数：回箱庭，再盘一次五种材料与精炼粉末、读一次顶栏（读不全会换地方再读），都存档。
    这是任务的最后一步，什么读不到都不算刷粉失败：返回 {"scan_id", "counted", "gold", "tonic"}，盘点没执行返回 None。"""
    if context.tasker.stopping:
        return None
    # 最后一步若是买药，这时已在箱庭：Global_ToSandBox 只在「不在箱庭」时命中，拿它当入口会干等它的超时，所以走模块的包装
    if not in_sandbox(to_sandbox(context.clone())):
        mfaalog.warning(f"[EquipPowder] ⚠️ {CLOSE_LABEL}：回箱庭没成功，照样试着盘")
    record = run_bag_scan(context, label=CLOSE_LABEL, targets=READ_TARGETS, scope=READ_SCOPE, note="EquipPowder")
    if not record.get("executed"):
        mfaalog.warning(f"[EquipPowder] ⚠️ {CLOSE_LABEL}：仓检没能执行（{record.get('error')}），这次没有结束读数")
        return None
    currency, _ = read_top_bar(context, CLOSE_LABEL, here=bool(record.get("returned")))
    if currency is not None:
        _keep_bar(currency, CLOSE_LABEL, record["scan_id"])
    return {"scan_id": record["scan_id"], "counted": _counted(record),
            "gold": (currency or {}).get("gold"), "tonic": (currency or {}).get("tonic")}


def _shown(value) -> str:
    return "没读到" if value is None else f"{value:,}"


def _change(before, after) -> str:
    if before is None or after is None:
        return "没读全"
    return f"{after - before:+,}"


class PowderRun:
    """执行的那一次在存档里留的两条 powder_run：动手消耗之前一条，做完或中途停下时一条。存不成只提醒。"""

    def __init__(self, argv, stock, opening, result):
        detail = argv.task_detail
        self.task = {"entry": getattr(detail, "entry", None) or "", "task_id": detail.task_id}
        task_journal.note(detail.task_id, quiet=False)     # 从这里起真动库存，记账要把这个任务当作干过活
        self.run_id = uuid4().hex
        self.stock, self.opening = stock, opening
        plan, request = result["plan"], result["request"]
        farm = plan.get("farm") or {}
        self.begin = {"phase": "begin", "at": utc_now(), "ledger": ledger_on(), "scan_id": opening["scan_id"],
                      "setting": {"mode": request["mode"], "level": request["level"]},
                      "plan": {"batches": len(plan["batches"]), "items": sum(b["count"] for b in plan["batches"]),
                               "powder": plan["powder"], "gold": plan["gold"]["upgrade"], "tonic": plan["tonic"]["used"],
                               "tonic_to_buy": plan["tonic"]["purchased"], "gold_runs": farm.get("gold_runs", 0),
                               "wood_runs": farm.get("wood_runs", 0)}}
        self.begun = self._save(self.begin)

    def _save(self, fields) -> bool:
        """fields 里给了 at 就用它（补写开始那条时沿用当初的时刻），没给按现在。"""
        try:
            if save_powder_run({"run": self.run_id, "at": utc_now(), "session": task_journal.SESSION,
                                "task": self.task, **fields}):
                return True
            mfaalog.warning(f"[EquipPowder] ⚠️ 这次刷粉的{'开始' if fields['phase'] == 'begin' else '结束'}记录没写进存档")
        except Exception as exc:
            mfaalog.warning(f"[EquipPowder] ⚠️ 这次刷粉的记录没存成：{exc}")
        return False

    def finish(self, context, operator, outcome, reason=None):
        """做完：读结束读数、存结束那条、把前后对比写进日志、重出记账报表。中途停下：只存结束那条，页面不动。"""
        if not self.begun:
            # 开始那条当初没写成：先补上（时刻沿用当初的）。只剩结束那条的，记账配不成一行，这次会在统计里整次消失
            self.begun = self._save(self.begin)
        closing = None
        if outcome == "done":
            try:
                closing = read_closing(context)
            except Exception as exc:
                mfaalog.warning(f"[EquipPowder] ⚠️ {CLOSE_LABEL}：读数出错（{exc}），这次没有结束读数")
        self._save({"phase": "end", "outcome": outcome, "reason": reason,
                    "scan_id": closing["scan_id"] if closing else None, **operator.summary()})
        if closing:
            before = {**{name: self.stock[key] for key, name in MATERIAL_NAMES.items()},
                      POWDER_NAME: self.opening["powder"], "金币": self.stock["gold"], "天赋神药": self.stock["tonic"]}
            after = {**closing["counted"], "金币": closing["gold"], "天赋神药": closing["tonic"]}
            mfaalog.info("[EquipPowder] 前后读数：" + "、".join(
                f"{name} {_shown(before.get(name))} → {_shown(after.get(name))}（{_change(before.get(name), after.get(name))}）"
                for name in (POWDER_NAME, "金币", "天赋神药", *MATERIAL_NAMES.values())))
            trail("readings", run=self.run_id, before=before, after=after)
        try:
            refresh_report("刷粉" + ("结束" if outcome == "done" else "停下"))
        except Exception as exc:
            mfaalog.warning(f"[EquipPowder] ⚠️ 记账报表没出成（不影响刷粉）：{exc}")


RESERVE_KEYS = {"gold": "gold_reserve", "wood": "wood_reserve", "tonic": "tonic_reserve", "rice": "rice_reserve"}
RESERVE_NAMES = {"gold": "金币", "wood": "原木", "tonic": "天赋神药", "rice": "储备米饭"}


def plan_request(stock, config, recipes, *, farm=None, buy_tonic=False, tonic_price=None):
    """recipes：方案可以用的配方。只给操作器配方表里有的，求解器就排不出做不了的装备。
    保留量高于开工时的库存，就按当时库存全部保留（用户 12-01）：求解器与操作器都从这份请求取保留量，两边一致。
    tonic_price：买药用的单价（equip_tonic.shop_config），给了就让求解器按同一个数排现金；不给按求解器的默认 45。"""
    mode = config.get("mode")
    if mode not in MODE_LEVELS:
        raise ValueError(f"档位设置不对: {mode!r}")
    reserve = {key: int(config.get(RESERVE_KEYS[key])) for key in ("gold", "wood", "tonic")}    # 缺设置就报错，不当 0
    if farm is not None:
        reserve["rice"] = int(config.get("rice_reserve", 0))
    request = {"schema_version": 3, "stock": stock, "mode": mode, "level": int(config.get("level")),
               "reserve": {key: min(value, stock[key]) for key, value in reserve.items()},
               "buy_tonic": buy_tonic, "recipes": [key for key in KNOWN_RECIPES if key in recipes]}
    if farm is not None:
        request["farm"] = farm
    if tonic_price is not None:
        request["tonic_price"] = int(tonic_price)
    return request


def report_capped(config, request):
    """日志里说一声哪几样的保留量高于库存、这次按库存全部保留。"""
    for key, kept in request["reserve"].items():
        configured = int(config.get(RESERVE_KEYS[key], 0))
        if configured > kept:
            mfaalog.info(f"[EquipPowder] {RESERVE_NAMES[key]}保留量 {configured:,} 高于现有 {kept:,}，"
                         "这次按现有的全部保留、不动它")


_HINTS = {
    "try_deep": lambda h: "材料都做完了、金币还有富余：可以改用「尽量多粉」",
    "raise_level": lambda h: f"材料都做完了、金币还有富余：可以调高到 +{h['level']}",
    "rest_next_time": lambda h: f"金币用到保留量，还剩 {h['items']:,} 件的材料留到下次接着做",
    "lower_level": lambda h: f"想这次多拿粉可以调低到 +{h['level']}",
}


def report_leftover(plan):
    """余料写进日志：剩多少、还配不配得成件、方案离算得出的上限差多少粉。"""
    left, rest = plan["left"], plan["remaining"]
    if left["three"] + left["five"] == 0:
        why = "按现在的规则已经配不成一件"
    elif plan["stopped_by"] in ("materials", "level"):
        why = f"还够做 5 药件 {left['five']:,}，这一档不做"
    else:
        why = f"还够做 3 药件 {left['three']:,}、5 药件 {left['five']:,}，留到下次"
    mfaalog.info("[EquipPowder] 余料：" + "、".join(f"{MATERIAL_NAMES[k]} {rest[k]:,}" for k in MATERIAL_NAMES)
                 + f"；{why}。粉的上限 {plan['powder_bound']:,}（材料与次数能拆零头时），"
                 f"方案比它少 {plan['powder_bound'] - plan['powder']:,}")


def report_plan(stock, result, other):
    """方案写进日志：库存、件数与等级、花费、档内对照、调档提示，以及买不买神药的另一种做法会怎样。"""
    req, plan = result["request"], result["plan"]
    mfaalog.info(f"[EquipPowder] 库存：金币 {stock['gold']:,}、天赋神药 {stock['tonic']:,}、"
                 + "、".join(f"{MATERIAL_NAMES[k]} {stock[k]:,}" for k in MATERIAL_NAMES)
                 + f"；保留：金币 {req['reserve']['gold']:,}、原木 {req['reserve']['wood']:,}、神药 {req['reserve']['tonic']:,}")
    levels = "；".join(f"{'3' if g == 'three' else '5'} 药件 " + "、".join(f"+{e['level']} × {e['count']:,}"
                                                                       for e in plan["levels"][g])
                      for g in ("three", "five") if plan["levels"][g])
    mfaalog.info(f"[EquipPowder] 方案（{MODE_NAMES[req['mode']]} +{req['level']}）：{levels or '一件也不做'}；"
                 f"精炼粉末约 {plan['powder']:,}，花金币 {plan['gold']['spent']:,}，用神药 {plan['tonic']['used']:,}"
                 + (f"，每颗粉 {plan['cost_per_powder']} 金（神药按 {req['tonic_price']} 计）" if plan["cost_per_powder"] else "")
                 + f"；停在：{STOP_NAMES[plan['stopped_by']]}；共 {len(plan['batches'])} 批")
    trail("plan", stock=stock, request=req, plan={k: v for k, v in plan.items() if k != "batches"},
          batches=len(plan["batches"]), compare=result["compare"], hints=result["hints"],
          other={"buy_tonic": other["request"]["buy_tonic"], "powder": other["plan"]["powder"],
                 "purchased": other["plan"]["tonic"]["purchased"]})
    if plan["tonic"]["purchased"]:
        mfaalog.info(f"[EquipPowder] 神药：要买 {plan['tonic']['purchased']:,} 瓶（{plan['gold']['tonic']:,} 金，"
                     f"C4 声望九折价 {plan['tonic']['price']}）。先用库存做，做到库存不够的那一批或全部做完时，"
                     "一趟去 C4 买齐（C4 白脸时先做一个每周探索把脸刷绿）")
    if plan.get("farm"):
        farm = plan["farm"]
        mfaalog.info(f"[EquipPowder] 米饭：储备 {stock['rice']:,}（保留 {req['reserve']['rice']:,}）；排了打金币 "
                     f"{farm['gold_runs']} 次、打原木 {farm['wood_runs']} 次，共 {farm['rice']:,} 碗；"
                     "做到第一次缺的那一批时，把这一项排的次数一趟打满")
    report_leftover(plan)
    mfaalog.info("[EquipPowder] 档内对照：" + " | ".join(
        f"+{row['level']} 粉 {row['powder']:,}、金币 {row['gold_spent']:,}" for row in result["compare"]))
    for hint in result["hints"]:
        mfaalog.info(f"[EquipPowder] 提示：{_HINTS[hint['code']](hint)}")
    alt = other["plan"]
    if req["buy_tonic"] and alt["powder"] < plan["powder"]:
        mfaalog.info(f"[EquipPowder] 若不买神药、只用库存：粉约 {alt['powder']:,}（少 {plan['powder'] - alt['powder']:,}）")
    elif not req["buy_tonic"] and alt["powder"] > plan["powder"]:
        mfaalog.info(f"[EquipPowder] 若打开「④ 神药不够时买」：粉约 {alt['powder']:,}（多 "
                     f"{alt['powder'] - plan['powder']:,}），要买 {alt['tonic']['purchased']:,} 瓶")


def income_history(stock, now):
    """本账号每周净进多少金币与材料（equip_history.weekly_income 的结果）。历史线取库存记账定稿日表的期末余额与凭证
    （没有定稿表的日子从凭证做账取），退路是刷粉自己存下的前后读数；最远往前看 MAX_DAYS 天。"""
    folder, account = getattr(PersistentStore, "CONFIG_DIR", None), PersistentStore._current_account_id
    if folder is None:
        raise RuntimeError("存档目录还没定下来")
    since = equip_history.day_of(now - (equip_history.MAX_DAYS + 1) * equip_history.DAY)
    vouchers = inventory_report_output.load_vouchers(folder, account, since=since, hot=get_events())
    balances = inventory_report_output.final_balances(folder, account, since=since)
    scans = equip_history.powder_scans(vouchers)
    return equip_history.weekly_income(
        now, stock, INCOME_NAMES, equip_history.daily_points(balances, build_ledger(vouchers)),
        equip_history.powder_points(scans), equip_history.powder_runs(vouchers, scans))


def _weeks_text(weeks) -> str:
    return "做不完" if weeks is None else "现在就够" if not weeks else f"约 {weeks:g} 周"


def advice_lines(income, advice, request) -> list:
    """推荐档位写进日志的两行：建议，与它的依据（起止、周数、每周净进、富余倍数、各级存货做完要多久）。"""
    weekly, suggest = income["weekly"], advice["suggest"]
    same = (suggest["mode"], suggest["level"]) == (request["mode"], request["level"])
    first = (f"推荐档位：{MODE_NAMES[suggest['mode']]} +{suggest['level']}"
             + ("，与你选的一致" if same else f"（你选的是{MODE_NAMES[request['mode']]} +{request['level']}，不会替你改）"))
    if weekly["gold"] <= 0:
        first += "；这段时间金币" + ("净减少" if weekly["gold"] < 0 else "没有净进")
    sources = {item["source"] for item in income["items"].values()}
    where = "日常记账的期末数" if sources == {"daily"} else "刷粉自己的前后读数" if sources == {"powder"} \
        else "日常记账的期末数，缺的用刷粉自己的读数"
    ratio = advice["surplus_ratio"]
    second = (f"依据 {equip_history.day_of(income['since'])[5:]} 起 {income['weeks']:.1f} 周的库存历史（{where}）："
              f"每周净进金币 {weekly['gold']:,}；每周新进 "
              + "、".join(f"{MATERIAL_NAMES[key]} {weekly[key]:,}" for key in MATERIAL_NAMES)
              + ("；每周没有新进材料" if ratio is None else f"；金币是每周新进材料做到 +5 所需的 {ratio:g} 倍")
              + "；存货做完："
              + "、".join(f"+{level} {_weeks_text(advice['weeks_to_clear'][str(level)])}" for level in MODE_LEVELS["deep"])
              # 推荐一律按「缺的神药买来」算（规则如此）；这次关着买神药时写明，免得与方案停在神药上对不上
              + ("" if request.get("buy_tonic", True) else "（缺的神药都按买来算，这次关着买神药）"))
    return [first, second]


def report_advice(stock, request, now=None):
    """推荐档位：有相隔一周以上的库存历史才给；历史不够、或中间有一次刷粉算不出花了多少，就写明原因。
    只写日志，不改用户选的档位；出什么错都不拦方案。"""
    try:
        now = time.time() if now is None else now
        income = income_history(stock, now)
        if not income["ok"]:
            names = "、".join(income["names"])
            if income["reason"] == "short":
                age = "还没有更早的读数" if income["at"] is None else f"最早的在 {(now - income['at']) / equip_history.DAY:.0f} 天前"
                why = (f"{names}还没有相隔 {equip_history.MIN_DAYS} 天以上的读数（{age}）。先按你选的档位做；"
                       "开着库存记账跑日常、或隔一周再刷粉时就有了")
            else:
                why = (f"{equip_history.day_of(income['at'])[5:]} 那次刷粉的记录不全（没留下结束记录，或狩猎、强化、买药有一步"
                       f"做没做成说不准），这段时间它在{names}上花掉多少算不出")
            trail("advice", ok=False, reason=income["reason"], names=income["names"])
            mfaalog.info(f"[EquipPowder] 这次不给推荐档位：{why}")
            return
        weekly = income["weekly"]
        advice = recommend(request, max(0, weekly["gold"]), {key: max(0, weekly[key]) for key in MATERIAL_NAMES})
        trail("advice", ok=True, weekly=weekly, weeks=round(income["weeks"], 2),
              items={key: {k: item[k] for k in ("from", "to", "spent", "source")} | {"from_day": equip_history.day_of(item["from_at"])}
                     for key, item in income["items"].items()},
              surplus_ratio=advice["surplus_ratio"], weeks_to_clear=advice["weeks_to_clear"], suggest=advice["suggest"])
        for line in advice_lines(income, advice, request):
            mfaalog.info(f"[EquipPowder] {line}")
    except Exception as exc:
        mfaalog.warning(f"[EquipPowder] 推荐档位没算成（不影响方案）：{exc}")


@AgentServer.custom_action("EquipPowderPlan")
class EquipPowderPlan(CustomAction):
    """任务主体：读库存 → 求方案 → 按执行方式只出方案 / 演练 / 执行。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            # 动手消耗之前，这个任务不算动过库存：只出方案、演练、开工前就停下的，库存记账都不把它当成没接记账的任务。
            # 执行从留下开始那条记录起改回来（PowderRun）。
            task_journal.note(argv.task_detail.task_id, quiet=True)
            config = _attach(context, USER_CONFIG)
            run_mode = config.get("run", "plan")
            if run_mode not in RUN_MODES:
                raise ValueError(f"执行方式设置不对: {run_mode!r}")
            stock, opening = read_stock(context)
            op_config = _attach(context, OPERATOR_CONFIG)
            operator = PowderOperator(context, op_config, dry_run=run_mode == "dry_run",
                                      gold_reserve=int(config.get("gold_reserve")))
            farm = None
            if config.get("rice"):
                rice = operator.hunter.read_rice()
                stock["rice"] = rice["stored"]
                farm = dict(op_config["farm"])
                mfaalog.info(f"[EquipPowder] 米饭：储备 {rice['stored']:,}、免费 {rice['free']}")
            buy = config.get("buy_tonic", True)
            if type(buy) is not bool:
                raise ValueError(f"买神药设置不对: {buy!r}")
            recipes = list(op_config["recipes"])
            price = shop_config(op_config.get("tonic_shop"))["price"]       # 求解器与买药用同一个单价
            request = plan_request(stock, config, recipes, farm=farm, buy_tonic=buy, tonic_price=price)
            report_capped(config, request)
            operator.gold_reserve = request["reserve"]["gold"]
            result = build_powder_plan(request)
            report_plan(stock, result, build_powder_plan(
                plan_request(stock, config, recipes, farm=farm, buy_tonic=not buy, tonic_price=price)))
            report_advice(stock, request)
            plan = result["plan"]
            for key in (k for k in KNOWN_RECIPES if k not in recipes):      # 操作器还做不了的配方：只报能多得多少
                more = build_powder_plan(plan_request(stock, config, recipes + [key], farm=farm, buy_tonic=buy,
                                                      tonic_price=price))["plan"]
                if more["powder"] > plan["powder"]:
                    mfaalog.info(f"[EquipPowder] 若能做{RECIPE_BY_KEY[key].name}：粉约 {more['powder']:,}"
                                 f"（多 {more['powder'] - plan['powder']:,}）；操作器还没有它的配方，这次不做")
            if farm and plan["farm"]["gold_runs"]:      # 方案要打金币才去看双倍
                if not operator.hunter.gold_double():
                    raise DoubleOff(f"方案要打金币 {plan['farm']['gold_runs']} 次，但今天哥布林遗迹不是双倍；"
                                    "按规则整个任务停下")
                mfaalog.info("[EquipPowder] 今天哥布林遗迹是双倍金币")
            if run_mode == "plan" or not plan["batches"]:
                return True
            if farm:
                operator.supply = {"gold": stock["gold"], "wood": stock["wood"],
                                   "reserve": {"gold": result["request"]["reserve"]["gold"],
                                               "wood": result["request"]["reserve"]["wood"]},
                                   "farm": farm, "runs": {"gold": plan["farm"]["gold_runs"],
                                                          "wood": plan["farm"]["wood_runs"]}}
            if plan["tonic"]["purchased"]:
                operator.plan_tonic(stock, plan["tonic"]["purchased"])
            batches = [{k: b[k] for k in ("recipe", "level", "count")} for b in plan["batches"]]
            if run_mode != "execute":
                operate(context, batches, dry_run=True, operator=operator)
                return True
            if operator.tonic:
                # 看 C4 笑脸排在开始记录之前：只看了脸就停的，这次不算刷粉（任务行仍是 quiet、不留记录）；
                # 当场做完过一个每周探索、奖励已入库的才留一次 0 批的记录（用户 12-02）
                try:
                    operator.check_discount()
                except Exception as exc:
                    if operator.buyer.rewarded:
                        PowderRun(argv, stock, opening, result).finish(
                            context, operator, "stopped" if isinstance(exc, StopRun) else "error", str(exc))
                    raise
            run = PowderRun(argv, stock, opening, result)       # 从这里开始真消耗：先留开始那条
            try:
                operate(context, batches, dry_run=False, operator=operator)
            except StopRun as exc:
                run.finish(context, operator, "stopped", str(exc))
                raise
            except Exception as exc:
                run.finish(context, operator, "error", repr(exc))
                raise
            run.finish(context, operator, "done")
            return True
        except StopRun as exc:
            trail("stop", reason=str(exc))
            mfaalog.warning(f"[EquipPowder] 停下：{exc}")
            return False
        except Exception as exc:
            trail("error", reason=repr(exc))
            mfaalog.error(f"[EquipPowder] 出错：{exc}")
            return False


@AgentServer.custom_action("EquipPowderRun")
class EquipPowderRun(CustomAction):
    """测试用：直接按 custom_action_param 给的批次（或求解请求）执行。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            config = _attach(context, OPERATOR_CONFIG)
            batches, dry_run = parse_request(argv.custom_action_param, config["recipes"])
            if not batches:
                mfaalog.info("[EquipPowder] 没有要做的批次")
                return True
            operate(context, batches, dry_run)
            return True
        except StopRun as exc:
            trail("stop", reason=str(exc))
            mfaalog.warning(f"[EquipPowder] 停下：{exc}")
            return False
        except Exception as exc:
            trail("error", reason=repr(exc))
            mfaalog.error(f"[EquipPowder] 出错：{exc}")
            return False


@AgentServer.custom_action("EquipPowderFarm")
class EquipPowderFarm(CustomAction):
    """测试用：直接打 custom_action_param 给的次数（target：wood / gold；runs；dry_run 默认真，只设好不打）。
    每次产出按操作器配置；打完核储备米饭与原木的总数，与刷粉里的补给是同一段代码。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            raw = argv.custom_action_param
            params = raw if isinstance(raw, dict) else json.loads(str(raw or "{}"))
            if not isinstance(params, dict) or set(params) - {"target", "runs", "dry_run"}:
                raise ValueError("参数只能含 target、runs、dry_run")
            target, runs, dry_run = params.get("target"), params.get("runs"), params.get("dry_run", True)
            if target not in ("wood", "gold") or type(runs) is not int or runs < 1 or type(dry_run) is not bool:
                raise ValueError("target 要是 wood 或 gold，runs 要是正整数，dry_run 要是 true 或 false")
            operator = PowderOperator(context, _attach(context, OPERATOR_CONFIG), dry_run, _gold_reserve(context))
            operator.supply = {"farm": dict(operator.config["farm"])}
            got = operator.hunter.farm(target, runs)
            mfaalog.info(f"[EquipPowder] 狩猎测试：{'演练' if dry_run else '打了'} {runs} 次，到账 {got:,}")
            return True
        except StopRun as exc:
            trail("stop", reason=str(exc))
            mfaalog.warning(f"[EquipPowder] 停下：{exc}")
            return False
        except Exception as exc:
            trail("error", reason=repr(exc))
            mfaalog.error(f"[EquipPowder] 出错：{exc}")
            return False


@AgentServer.custom_action("EquipPowderBuyTonic")
class EquipPowderBuyTonic(CustomAction):
    """测试用：回箱庭读顶栏，直接买 custom_action_param 给的瓶数（quantity；dry_run 默认真，只调数不点购买）。
    金币保留量按刷粉设置。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            raw = argv.custom_action_param
            params = raw if isinstance(raw, dict) else json.loads(str(raw or "{}"))
            if not isinstance(params, dict) or set(params) - {"quantity", "dry_run"}:
                raise ValueError("参数只能含 quantity、dry_run")
            quantity, dry_run = params.get("quantity"), params.get("dry_run", True)
            if type(quantity) is not int or quantity < 1 or type(dry_run) is not bool:
                raise ValueError("quantity 要是正整数，dry_run 要是 true 或 false")
            reserve = _gold_reserve(context)
            buyer = TonicBuyer(context, _attach(context, OPERATOR_CONFIG).get("tonic_shop"))
            to_sandbox(context)
            bar = buyer.read_bar()
            if bar is None:
                raise StopRun("箱庭顶栏的金币或神药没读到")
            try:
                got = buyer.buy(quantity, dry_run=dry_run, gold_budget=bar["gold"] - min(reserve, bar["gold"]),
                                owned=bar["tonic"])
            except TonicStop as exc:
                trail("tonic", test=True, dry_run=dry_run, quantity=quantity, before=bar, stop=str(exc),
                      orders=(buyer.summary or {}).get("orders"))
                raise tonic_stop(exc) from exc
            trail("tonic", test=True, dry_run=dry_run, quantity=quantity, before=bar,
                  **{k: got[k] for k in ("bought", "spent", "simulated", "weekly", "bar", "orders")})
            mfaalog.info(f"[EquipPowder] 买药测试：买到 {got['bought']:,} 瓶、金币 -{got['spent']:,}"
                         + (f"；演练 {got['simulated']:,} 瓶" if got["simulated"] else "")
                         + (f"；买后顶栏 金币 {got['bar']['gold']:,}、神药 {got['bar']['tonic']:,}" if got["bar"] else ""))
            return True
        except StopRun as exc:
            trail("stop", reason=str(exc))
            mfaalog.warning(f"[EquipPowder] 停下：{exc}")
            return False
        except Exception as exc:
            trail("error", reason=repr(exc))
            mfaalog.error(f"[EquipPowder] 出错：{exc}")
            return False
