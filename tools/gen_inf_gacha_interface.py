"""由卡池清单重出无限抽抽乐的卡池选项（人工维护脚本，CI 不调用）。

输入：
    agent/data/inf_gacha_pools.json      各期卡池：标题、起止日期、池内 5★ 服装编号
    agent/data/inf_gacha_costumes.json   服装表（名字取简体「角色 - 服装」）
输出：
    assets/tasks/InfGacha.json           原地改写：只替换生成的卡池部分，手写的任务说明与公用选项（停止条件、
                                         最多读几页、运行方式）原样保留；主 interface.json 经 "import" 引入它

每期卡池一个开关（④ 卡池 · 标题（起止日期）），打开后逐件列出池内 5★，每件是一个多选项（checkbox），两个按钮「想要」「必出」：
都不按 = 不要；只按一个 = 它本来的意思；两个都按 = 必出。用多选不用下拉，是因为一百多件每件点两下太累（用户 12-06）。
按下的按钮往 Agt_InfGacha_Rule 的 attach 写一个键 pick_<服装编号>（值 want / must）。两个都按时，客户端按 cases 的书写顺序
依次追加覆盖（MFAAvalonia OptionParameterMerger），MaaFW 逐条应用、后者为准，所以「必出」必须写在「想要」后面。
attach 第一层键会合并，一百多个选项各写各的键、互不覆盖。读法见 agent/utils/inf_gacha_read.py 的 Rule.from_attach。

用法：
    python tools/gen_inf_gacha_interface.py
    改完跑 node tools/format-json.cjs assets/tasks/InfGacha.json，再跑 scripts/verify_release_interface.py。
"""

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
TASK_FILE = ROOT / "assets" / "tasks" / "InfGacha.json"
POOLS = ROOT / "agent" / "data" / "inf_gacha_pools.json"
COSTUMES = ROOT / "agent" / "data" / "inf_gacha_costumes.json"
TASK_NAME = "[半自动]无限抽抽乐"
RULE_NODE = "Agt_InfGacha_Rule"
POOL_PREFIX = "无限抽抽乐-卡池-"       # 卡池开关
PICK_PREFIX = "无限抽抽乐-勾服装-"     # 卡池里的逐件选择，后接 <卡池键>-<服装编号>
LEGACY_PREFIXES = ("无限抽抽乐-选服装-",)  # 旧版下拉（select）的名字，重出时一并清掉；换名免得客户端存的下拉值套到多选项上


def generated(name: str) -> bool:
    return name.startswith((POOL_PREFIX, PICK_PREFIX) + LEGACY_PREFIXES)


def pick_option(costume: dict) -> dict:
    def case(name: str, value: str) -> dict:
        return {"name": name, "pipeline_override": {RULE_NODE: {"attach": {f"pick_{costume['id']}": value}}}}

    # 不写 default_case：多选项没有默认值时一个都不按，即「不要」。「必出」排在后面，两个都按时它覆盖「想要」。
    return {
        "type": "checkbox",
        "label": f"{costume['char_cn']} - {costume['costume_cn']}",
        "cases": [case("想要", "want"), case("必出", "must")],
    }


def pool_option(pool: dict, picks: list) -> dict:
    period = f"{pool['start'].replace('-', '.')} ~ {pool['end'].replace('-', '.')}"
    return {
        "type": "switch",
        "label": f"④ 卡池 · {pool['title']}（{period}）",
        # 纯文字、用 \n 分行：客户端直接显示在标题下；带 <br> 等标记会被收进问号气泡。
        "description": f"只打开当前在开的那一期。池内 {len(picks)} 件 5★ 服装逐件按「想要」或「必出」，"
                       "都不按算不要、都按算必出。\n"
                       "池内清单按实跑观测整理；当期 Pickup 与限定服装不在无限池里。",
        "default_case": "No",
        "cases": [{"name": "No"}, {"name": "Yes", "option": picks}],
    }


def main() -> int:
    task_file = json.loads(TASK_FILE.read_text(encoding="utf-8"))
    pools = json.loads(POOLS.read_text(encoding="utf-8"))["pools"]
    costumes = {c["id"]: c for c in json.loads(COSTUMES.read_text(encoding="utf-8"))["costumes"]}

    options = {name: body for name, body in task_file["option"].items() if not generated(name)}
    pool_names = []
    for pool in sorted(pools, key=lambda p: p["start"], reverse=True):
        missing = [cid for cid in pool["costumes"] if cid not in costumes]
        if missing:
            print(f"卡池 {pool['key']} 有服装表里没有的编号：{missing}，不落盘")
            return 1
        picks = []
        for cid in sorted(pool["costumes"]):
            name = f"{PICK_PREFIX}{pool['key']}-{cid}"
            options[name] = pick_option(costumes[cid])
            picks.append(name)
        name = POOL_PREFIX + pool["key"]
        options[name] = pool_option(pool, picks)
        pool_names.append(name)

    task = next(t for t in task_file["task"] if t["name"] == TASK_NAME)
    task["option"] = [n for n in task["option"] if not generated(n)] + pool_names
    task_file["option"] = options
    TASK_FILE.write_text(json.dumps(task_file, ensure_ascii=False, indent=4) + "\n", encoding="utf-8")
    picks = sum(1 for n in options if n.startswith(PICK_PREFIX))
    print(f"卡池 {len(pool_names)} 期、逐件选择 {picks} 项；公用选项 {len(options) - picks - len(pool_names)} 个原样保留")
    return 0


if __name__ == "__main__":
    sys.exit(main())
