"""由卡池清单重出无限抽抽乐的卡池选项（人工维护脚本，CI 不调用）。

输入：
    agent/data/inf_gacha_pools.json      各期卡池：标题、起止日期、池内 5★ 服装编号
    agent/data/inf_gacha_costumes.json   服装表（名字取简体「角色 - 服装」）
输出：
    assets/tasks/InfGacha.json           原地改写：只替换生成的卡池部分，手写的任务说明与公用选项（停止条件、
                                         最多读几页、运行方式）原样保留；主 interface.json 经 "import" 引入它

每期卡池一个开关（④ 卡池 · 标题（起止日期）），打开后逐件列出池内 5★：选择「不要 / 想要 / 必出」。
选中后往 Agt_InfGacha_Rule 的 attach 写一个键 pick_<服装编号>（值 want / must）；attach 第一层键会合并，
所以一百多个选项各写各的键、互不覆盖。读法见 agent/utils/inf_gacha_read.py 的 Rule.from_attach。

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
PICK_PREFIX = "无限抽抽乐-选服装-"     # 卡池里的逐件选择，后接 <卡池键>-<服装编号>


def generated(name: str) -> bool:
    return name.startswith(POOL_PREFIX) or name.startswith(PICK_PREFIX)


def pick_option(costume: dict) -> dict:
    def case(name: str, value: str | None) -> dict:
        if value is None:
            return {"name": name}
        return {"name": name, "pipeline_override": {RULE_NODE: {"attach": {f"pick_{costume['id']}": value}}}}

    return {
        "type": "select",
        "label": f"{costume['char_cn']} - {costume['costume_cn']}",
        "default_case": "不要",
        "cases": [case("不要", None), case("想要", "want"), case("必出", "must")],
    }


def pool_option(pool: dict, picks: list) -> dict:
    period = f"{pool['start'].replace('-', '.')} ~ {pool['end'].replace('-', '.')}"
    return {
        "type": "switch",
        "label": f"④ 卡池 · {pool['title']}（{period}）",
        "description": f"打开后逐件列出这期池内的 5★ 服装（{len(picks)} 件），选「想要」或「必出」，其余都算不要。<br>"
                       "池内清单按实跑观测整理；当期 Pickup 与限定服装不在无限池里。只打开当前在开的那一期。",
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
