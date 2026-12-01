"""从剧情卡带书架进入已选择的难度，或在章节结束后返回书架。"""
import re


def _ended_at(detail, name):
    return bool(detail and detail.status.succeeded and detail.nodes
                and detail.nodes[-1].name == name and detail.nodes[-1].completed)


def enter_chapter(context, chapter, difficulty, resume_only=False):
    # 嵌套 run_task 共享命中计数，每章分别计算开场点击次数。
    context.clear_hit_count("QuickStoryNavigation_AdvanceIntro")
    # 采集管线已维护剧情卡编号与游戏内章名的对应关系。
    collect = context.get_node_object(f"Collect_Pack_Story_{chapter}")
    mark = collect.action.param.custom_action_param["patch"]["custom_action_param"]
    title = mark["card_name"].split("_", 2)[2]
    level = "困难" if difficulty == "hard" else "极难"
    overrides = {
        "QuickStoryNavigation_ChapterTitle": {"expected": [re.escape(title) + r"[\s·.\-—]*" + level]},
        "QuickStoryNavigation_StartQuest": {"expected": ["开始" + level + "难度"]},
        "QuickStoryNavigation_Level": {"expected": [level + "难度"]},
    }
    if resume_only:
        overrides["QuickStoryNavigation_StartQuest"]["enabled"] = False
        overrides["QuickStoryNavigation_Claim"] = {"enabled": False}
    return _ended_at(context.run_task("QuickStoryNavigation_Enter", overrides), "QuickStoryNavigation_ChapterReady")


def return_to_shelf(context):
    return _ended_at(context.run_task("QuickStoryNavigation_Return"), "QuickStoryNavigation_ShelfReady")
