"""刷精炼粉末：读库存 → 求解器出方案 → 操作器按「配方 × 等级 × 件数」批次在制作页逐批制作、强化、自动分解。

EquipPowderPlan（任务入口用）：在箱庭读顶栏金币与天赋神药、仓检五种装备制作材料，按用户设置求方案并写进日志；
执行方式为演练或执行时接着交给操作器。EquipPowderRun（测试用）：直接按给定批次执行。

操作器每批：回选择页 → 页签 → N 装图标 → 制作页核对装备名 → 强化设置弹窗 → 勾自动分解 → 设目标等级与件数
→ 核对「总计 N 件」与报价（件数 × 每件期望价）→ 读金币与神药 → 点「强化」→ 结果框核对件数 → 核对扣数。
只做本批新制作的装备，背包里已有的不动。核对不过就取消弹窗、停下；点了「强化」却没等到结果框时不重点。
"""

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from maa.agent.agent_server import AgentServer
from maa.context import Context
from maa.custom_action import CustomAction

from utils import mfaalog
from utils.equip_data import (
    BATCH_MAX, GOLD_BY_LEVEL, MAX_LEVEL, MIN_LEVEL, MODE_LEVELS, POWDER_BY_LEVEL, RECIPE_BY_KEY,
)
from utils.equip_plan import build_powder_plan

from .bag_scan import run_bag_scan
from .currency_read import read_currency

OPERATOR_CONFIG = "Agt_EquipPowder_Operator"
USER_CONFIG = "Agt_EquipPowder_Config"
# 仓检按简中名找；求解器的材料键 → 仓检名。
MATERIAL_NAMES = {"leather": "普通皮革", "cloth": "普通布料", "peat": "泥炭", "wood": "原木", "iron": "铁矿石"}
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
        batches = build_powder_plan(params["request"])["plan"]["batches"]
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


class PowderOperator:
    def __init__(self, context, config, dry_run):
        self.context = context
        self.config = config
        self.dry_run = dry_run
        self.read_attempts = int(config.get("read_attempts", 3))
        self.read_interval = int(config.get("read_interval_ms", 150)) / 1000
        self.max_adjustments = int(config.get("max_adjustments", 60))
        self.adjustments = 0
        self.on_page = None             # 当前开着哪个配方的制作页
        self.popup_open = False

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
        """连续两张截图结论一致才算数。"""
        previous = None
        for attempt in range(self.read_attempts):
            if attempt:
                time.sleep(self.read_interval)
            value = self.recognize(node, self.capture()).hit
            if value == previous:
                return value
            previous = value
        return previous

    def number(self, node, parse=None):
        """连续两张截图读到同一个数才接受。"""
        previous, reason = None, f"{node} 没读到数"
        for attempt in range(self.read_attempts):
            if attempt:
                time.sleep(self.read_interval)
            texts = self.texts(node, self.capture())
            try:
                value = parse(texts) if parse else _single(texts, node)
            except ValueError as exc:
                previous, reason = None, str(exc)
                continue
            if value == previous:
                return value
            previous = value
        raise StopRun(reason if previous is None else f"{node} 读数不稳定")

    def click(self, node, x=None):
        self.check_running()
        if self.adjustments >= self.max_adjustments:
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
        self.check_running()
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
        if not self.popup_open:
            return
        self.popup_open = False
        self.click("Agt_EquipPowder_Cancel")
        if self.hit("EquipPowder_Settings_Popup"):
            raise StopRun("强化设置弹窗没关掉")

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
        self.click("Agt_EquipPowder_Count_Max")
        maximum = current = self.read_count()
        if maximum < count:
            raise StopRun(f"制作数量最多只能到 {maximum}，本批要 {count}（材料、神药或金币不够）")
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
            if fine_clicks(count - value) <= 2 or probes == 3:
                return value
            x += round((count - value) * per)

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
        gold0 = self.number("Agt_EquipPowder_Gold_Ocr")
        tonic0 = self.number("Agt_EquipPowder_Tonic_Ocr")
        hits = self.task("EquipPowder_Confirm")
        if "EquipPowder_Confirm" not in hits:
            self.cancel()
            raise StopRun("没点上弹窗的「强化」")
        self.popup_open = False
        if "EquipPowder_Result" not in hits:
            raise StopRun("点了「强化」没等到结果框，本批结果不明；不重做，停在这里等人看")
        made = _numbers(self.texts("Agt_EquipPowder_Result_Ocr", self.capture()))
        gold1 = self.number("Agt_EquipPowder_Gold_Ocr")
        tonic1 = self.number("Agt_EquipPowder_Tonic_Ocr")
        if "EquipPowder_Result_Close" not in self.task("EquipPowder_Result_Close"):
            raise StopRun("结果框没关掉")
        spent_tonic = count * RECIPE_BY_KEY[recipe].tonic
        problems = []
        if len(made) < 3 or any(n != count for n in made):
            problems.append(f"结果框件数 {made}，应全为 {count}")
        if gold0 - gold1 != quote:
            problems.append(f"金币扣了 {gold0 - gold1}，报价 {quote}")
        if tonic0 - tonic1 != spent_tonic:
            problems.append(f"神药扣了 {tonic0 - tonic1}，应为 {spent_tonic}")
        if problems:
            raise StopRun("本批已执行，但核对不上：" + "；".join(problems))
        return {"gold": quote, "tonic": spent_tonic, "powder": count * POWDER_BY_LEVEL[level]}

    def run(self, batches):
        total = {"batches": 0, "items": 0, "gold": 0, "tonic": 0, "powder": 0}
        for index, batch in enumerate(batches, 1):
            recipe, level, count = batch["recipe"], batch["level"], batch["count"]
            label = f"第{index}/{len(batches)}批 {RECIPE_BY_KEY[recipe].name} +{level} × {count}"
            self.adjustments = 0
            self.open_recipe(recipe)
            self.open_popup()
            try:
                self.ensure_auto()
                self.set_level(level)
                self.set_count(count)
                quote = self.check_quote(level, count)
            except Exception:
                self.cancel()
                raise
            if self.dry_run:
                self.cancel()
                trail("batch", dry_run=True, index=index, recipe=recipe, level=level, count=count, quote=quote)
                mfaalog.info(f"[EquipPowder] 演练 {label}：设置与报价 {quote} 都对，已取消")
                continue
            done = self.execute(recipe, level, count, quote)
            trail("batch", dry_run=False, index=index, recipe=recipe, level=level, count=count, quote=quote, **done)
            total["batches"] += 1
            total["items"] += count
            for key in ("gold", "tonic", "powder"):
                total[key] += done[key]
            mfaalog.info(f"[EquipPowder] {label} 完成：金币 -{done['gold']}，神药 -{done['tonic']}，"
                         f"精炼粉末约 +{done['powder']}")
        return total


def _single(texts, node):
    numbers = _numbers(texts)
    if len(numbers) != 1:
        raise ValueError(f"{node} 没有唯一读数: {texts!r}")
    return numbers[0]


def _total(texts):
    """「总计2000件装备……」里件前的数。"""
    match = re.search(r"(\d+)\s*件", "".join(texts))
    if not match:
        raise ValueError(f"没读到总计件数: {texts!r}")
    return int(match[1])


def _attach(context, node):
    config = getattr(context.get_node_object(node), "attach", None)
    if not config:
        raise ValueError(f"{node} 缺少 attach 配置")
    return dict(config)


def operate(context, batches, dry_run):
    config = _attach(context, OPERATOR_CONFIG)
    mfaalog.info(f"[EquipPowder] {'演练' if dry_run else '开始执行'}：共 {len(batches)} 批、"
                 f"{sum(b['count'] for b in batches):,} 件")
    total = PowderOperator(context, config, dry_run).run(batches)
    if dry_run:
        mfaalog.info(f"[EquipPowder] 演练完成：{len(batches)} 批的设置与报价都核对通过，未消耗")
    else:
        mfaalog.info(f"[EquipPowder] 完成 {total['batches']} 批 {total['items']:,} 件：金币 -{total['gold']:,}，"
                     f"神药 -{total['tonic']:,}，精炼粉末约 +{total['powder']:,}")


def read_stock(context):
    """仓检五种装备制作材料（会先核对账号，扫完原路回箱庭），再读箱庭顶栏的金币与天赋神药。
    读不到的项不按 0 算，直接停。"""
    record = run_bag_scan(context, label="刷粉", targets=list(MATERIAL_NAMES.values()), scope="C",
                          note="EquipPowder")
    if not record.get("executed"):
        raise StopRun(f"仓检没能执行：{record.get('error')}")
    if not record.get("returned"):
        raise StopRun("仓检后没能正常返回，页面位置未知")
    currency = read_currency(context, diamond_detail=False)
    if currency["gold"] is None or currency["tonic"] is None:
        raise StopRun("顶栏的金币或天赋神药没读到")
    quantities, absent = record.get("quantities") or {}, set(record.get("absent") or ())
    stock = {}
    for key, name in MATERIAL_NAMES.items():
        if name in quantities:
            stock[key] = quantities[name]
        elif name in absent:
            stock[key] = 0
        else:
            raise StopRun(f"仓检没读到 {name}（未知不按 0 算）")
    stock.update(gold=currency["gold"], tonic=currency["tonic"])
    return stock


def plan_request(stock, config, *, buy_tonic=False):
    mode = config.get("mode")
    if mode not in MODE_LEVELS:
        raise ValueError(f"档位设置不对: {mode!r}")
    return {"schema_version": 3, "stock": stock, "mode": mode, "level": int(config.get("level")),
            "reserve": {"gold": int(config.get("gold_reserve")), "wood": int(config.get("wood_reserve")),
                        "tonic": int(config.get("tonic_reserve"))},
            "buy_tonic": buy_tonic}


_HINTS = {
    "try_deep": lambda h: "材料都做完了、金币还有富余：可以改用「尽量多粉」",
    "raise_level": lambda h: f"材料都做完了、金币还有富余：可以调高到 +{h['level']}",
    "rest_next_time": lambda h: f"金币用到保留量，还剩 {h['items']:,} 件的材料留到下次接着做",
    "lower_level": lambda h: f"想这次多拿粉可以调低到 +{h['level']}",
}


def report_plan(stock, result, bought):
    """方案写进日志：库存、件数与等级、花费、档内对照、调档提示，以及能买神药时会怎样。"""
    req, plan = result["request"], result["plan"]
    mfaalog.info(f"[EquipPowder] 库存：金币 {stock['gold']:,}、天赋神药 {stock['tonic']:,}、"
                 + "、".join(f"{MATERIAL_NAMES[k]} {stock[k]:,}" for k in MATERIAL_NAMES)
                 + f"；保留：金币 {req['reserve']['gold']:,}、原木 {req['reserve']['wood']:,}、神药 {req['reserve']['tonic']:,}")
    levels = "；".join(f"{'3' if g == 'three' else '5'} 药件 " + "、".join(f"+{e['level']} × {e['count']:,}"
                                                                       for e in plan["levels"][g])
                      for g in ("three", "five") if plan["levels"][g])
    mfaalog.info(f"[EquipPowder] 方案（{MODE_NAMES[req['mode']]} +{req['level']}）：{levels or '一件也不做'}；"
                 f"精炼粉末约 {plan['powder']:,}，花金币 {plan['gold']['spent']:,}，用神药 {plan['tonic']['used']:,}"
                 + (f"，每颗粉 {plan['cost_per_powder']} 金（神药按 45 计）" if plan["cost_per_powder"] else "")
                 + f"；停在：{STOP_NAMES[plan['stopped_by']]}；共 {len(plan['batches'])} 批")
    trail("plan", stock=stock, request=req, plan={k: v for k, v in plan.items() if k != "batches"},
          batches=len(plan["batches"]), compare=result["compare"], hints=result["hints"],
          with_tonic_purchase={"powder": bought["plan"]["powder"], "purchased": bought["plan"]["tonic"]["purchased"]})
    mfaalog.info("[EquipPowder] 档内对照：" + " | ".join(
        f"+{row['level']} 粉 {row['powder']:,}、金币 {row['gold_spent']:,}" for row in result["compare"]))
    for hint in result["hints"]:
        mfaalog.info(f"[EquipPowder] 提示：{_HINTS[hint['code']](hint)}")
    if bought["plan"]["powder"] > plan["powder"]:
        extra = bought["plan"]
        mfaalog.info(f"[EquipPowder] 若能按 45 金买神药（C4 声望良好）：粉约 {extra['powder']:,}（多 "
                     f"{extra['powder'] - plan['powder']:,}），要买 {extra['tonic']['purchased']:,} 瓶；本任务还不会买药")


@AgentServer.custom_action("EquipPowderPlan")
class EquipPowderPlan(CustomAction):
    """任务主体：读库存 → 求方案 → 按执行方式只出方案 / 演练 / 执行。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            config = _attach(context, USER_CONFIG)
            run_mode = config.get("run", "plan")
            if run_mode not in RUN_MODES:
                raise ValueError(f"执行方式设置不对: {run_mode!r}")
            stock = read_stock(context)
            result = build_powder_plan(plan_request(stock, config))
            report_plan(stock, result, build_powder_plan(plan_request(stock, config, buy_tonic=True)))
            batches = result["plan"]["batches"]
            if run_mode == "plan" or not batches:
                return True
            operate(context, [{k: b[k] for k in ("recipe", "level", "count")} for b in batches],
                    dry_run=run_mode == "dry_run")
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
