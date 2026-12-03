"""从剧情卡带书架调度快速剧情挑战。"""

from maa.agent.agent_server import AgentServer
from maa.custom_action import CustomAction

from utils import mfaalog
from . import quick_story_navigation as navigation
from . import quick_story_shelf as shelf


class ShelfError(RuntimeError):
    pass


def _scan(context):
    if context.tasker.stopping:
        raise ShelfError("任务已停止")
    page = shelf.scan_page(context)
    if context.tasker.stopping:
        raise ShelfError("任务已停止")
    if page is None or not page["visible"]:
        raise ShelfError("请打开游戏卡珍藏集，将“剧情游戏卡”一行移到画面内再启动")
    return page


def _move(context, direction, page):
    positions = {c["chapter"]: c["box"][0] for c in page["cards"]}
    for retry in (False, True):
        if context.tasker.stopping or not shelf.swipe_shelf(context, direction, page["cards"], retry):
            raise ShelfError("书架滑动失败或任务已停止")
        page = _scan(context)
        current = {c["chapter"]: c["box"][0] for c in page["cards"]}
        if current.keys() != positions.keys() or any(abs(x - positions[n]) > 5 for n, x in current.items()):
            return page
    raise ShelfError(f"连续两次拖动后书架仍未移动，当前可见章节：{page['visible']}")

def _matching_item(page, attempted, target):
    for item in page["items"]:
        key = (item["chapter"], item["difficulty"])
        if key not in attempted and (target is None or key == target):
            return item
    if target is not None:
        chapter, difficulty = target
        # 红标签指向其他难度时不点击，避免领取错误的挑战。
        if any(item["chapter"] == chapter for item in page["items"]):
            raise ShelfError(f"第 {chapter} 章当前开放的难度与选择不符")
        for card in page["cards"]:
            if card["chapter"] == chapter:
                return {"chapter": chapter, "difficulty": difficulty,
                        "box": card["box"], "from_card": True}
    return None


def _find(context, attempted, target):
    page = _scan(context)
    # 指定目标只需找到对应卡带，无须先扫描完整书架。
    if target is not None:
        item = _matching_item(page, attempted, target)
        if item is not None:
            return item
    for _ in range(25):
        if 1 in page["visible"]:
            break
        next_page = _move(context, "right", page)
        if target is not None:
            item = _matching_item(next_page, attempted, target)
            if item is not None:
                return item
        page = next_page
    else:
        raise ShelfError("未能确认书架起点")

    visible = set()
    for _ in range(25):
        visible.update(page["visible"])
        item = _matching_item(page, attempted, target)
        if item is not None:
            return item
        if 20 in visible:
            missing = set(range(1, 21)) - visible
            if missing:
                raise ShelfError("书架章节未完整识别，无法确认扫描完成：" +
                                 ", ".join(map(str, sorted(missing))))
            return None
        next_page = _move(context, "left", page)
        page = next_page
    raise ShelfError("未能确认书架终点")


def _run_chapter(context, item):
    if context.tasker.stopping:
        raise ShelfError("任务已停止")
    chapter, difficulty = item["chapter"], item["difficulty"]
    x, y, w, h = item["box"]
    if not context.tasker.controller.post_click(x + w // 2, y + h // 2).wait().succeeded:
        raise ShelfError("点击挑战标签失败")
    if item.get("from_card"):
        entered = navigation.enter_chapter(context, chapter, difficulty, resume_only=True)
    else:
        entered = navigation.enter_chapter(context, chapter, difficulty)
    if not entered:
        raise ShelfError("指定章节和难度不可用，或无法确认当前挑战")
    detail = context.run_task("QuickStory_Start")
    if (detail is None or not detail.status.succeeded or not detail.nodes
            or detail.nodes[-1].name != "QuickStory_Complete"
            or not detail.nodes[-1].completed):
        raise ShelfError("挑战未确认通关，停止任务")
    if not navigation.return_to_shelf(context):
        raise ShelfError("通关后未能返回剧情书架")


def run(context, mode, chapter, difficulty):
    if context.tasker.stopping:
        raise ShelfError("任务已停止")
    if not navigation.return_to_shelf(context):
        raise ShelfError("未能自动进入书架，请打开游戏卡珍藏集并显示“剧情游戏卡”一行后再启动")
    target = (chapter, difficulty) if mode == "single" else None
    attempted = set()
    while True:
        item = _find(context, attempted, target)
        if item is None:
            if target is not None:
                raise ShelfError(f"未找到第 {chapter} 章的指定难度")
            mfaalog.info(f"[快速剧情] 本轮完成 {len(attempted)} 项挑战")
            return True
        key = (item["chapter"], item["difficulty"])
        attempted.add(key)
        level = "困难" if key[1] == "hard" else "极难"
        mfaalog.info(f"[快速剧情] 开始第 {key[0]} 章{level}")
        _run_chapter(context, item)
        if target is not None:
            return True


@AgentServer.custom_action("QuickStoryRun")
class QuickStoryRun(CustomAction):
    def run(self, context, argv):
        if context.tasker.controller.info.get("type") != "win32":
            mfaalog.warning("[快速剧情] 书架挑战仅支持 PC 客户端")
            return False
        mode = context.get_node_object("QuickStoryRun_Mode").attach["mode"]
        chapter = context.get_node_object("QuickStoryRun_Chapter").attach["chapter"]
        difficulty = context.get_node_object("QuickStoryRun_Difficulty").attach["difficulty"]
        try:
            return run(context, mode, int(chapter), difficulty)
        except ShelfError as exc:
            mfaalog.warning(f"[快速剧情] {exc}")
            return False


@AgentServer.custom_action("QuickStoryBattleFailed")
class QuickStoryBattleFailed(CustomAction):
    def run(self, context, argv):
        return False
