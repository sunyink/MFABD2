"""钓鱼接到 Maa 的那一层：取帧、点击、时钟、读节点里的参数、留痕与样本落盘、调试图。不放钓鱼的逻辑。

调试图模式（各个钓鱼动作的参数 debug，写一个词就是一整套；不写用 lite）：

  模式    留痕                       样本小图（debug/fishing_operator/）          框架回显图（FishDbg_*）
  off     每条鱼、每一竿各一行摘要   不留                                        不出
  lite    全量                       没打对的那几击、技能、FAIL、放弃            不出
  taps    全量                       每一击的出手帧与结果帧、每回合头一帧        不出
  draw    全量                       同 taps，另加抛竿时抛竿键一带的每一帧        一条鱼打完后给关键帧出图

等咬钩、收场这两段是在本地读图的（fishing_see.py），哪种模式都不出图。
回显图是把留下的关键帧各用框架自带的颜色识别再过一遍、由框架画的：一帧要跑四五次识别、存十来张图，
一条技能鱼能拖六七秒，所以只在看单条鱼时用 draw，连着钓别用。

留痕 debug/custom.log.fishing_operator.jsonl.log，满 8 MB 轮转、只留一代。
"""

import json
from pathlib import Path
import time

import numpy as np
from PIL import Image

from utils import mfaalog
from .fishing_operator import DEFAULTS

CFG_NODE = "Agt_FishOperator_Cfg"
TAP_POINT = (1130, 570)          # 抛竿键；小游戏里点它就是出手
TRAIL_NAME = "custom.log.fishing_operator.jsonl.log"
TRAIL_MAX_BYTES = 8 * 1024 * 1024
DRAW_LIMIT = 12                  # 一条鱼最多给这么多帧出调试图
DEBUG_DIR = Path(__file__).resolve().parents[2] / "debug"
KEEP_DIR = DEBUG_DIR / "fishing_operator"
FULL_FRAME = ("watch", "gave_up", "lost")    # 这几种样本存整帧，别的只存色区带到字区那一条
BRIEF_KINDS = ("fish", "end", "cast", "round")

DEBUG_MODES = {
    # trail：留痕写多少；samples：样本小图留不留；keep：出手帧、结果帧留哪些；cast：抛竿键一带的帧留不留；echo：出不出框架回显图
    "off": {"trail": "brief", "samples": False, "keep": False, "cast": False, "echo": False},
    "lite": {"trail": "full", "samples": True, "keep": "bad", "cast": False, "echo": False},
    "taps": {"trail": "full", "samples": True, "keep": "all", "cast": False, "echo": False},
    "draw": {"trail": "full", "samples": True, "keep": "all", "cast": True, "echo": True},
}
DEFAULT_DEBUG = "lite"


def debug_mode(name=None):
    """调试图模式的一整套设定。名字认不得就用默认的，并在日志里说一声。"""
    if name and name not in DEBUG_MODES:
        mfaalog.warning(f"[Fishing] 调试图模式 {name!r} 不认得，按 {DEFAULT_DEBUG} 走（可选 {'／'.join(DEBUG_MODES)}）")
    return {"name": name if name in DEBUG_MODES else DEFAULT_DEBUG, **DEBUG_MODES.get(name or DEFAULT_DEBUG, DEBUG_MODES[DEFAULT_DEBUG])}


def params_of(argv, key="custom_action_param"):
    raw = getattr(argv, key, None)
    if not raw:
        return {}
    value = raw if isinstance(raw, dict) else json.loads(str(raw).strip())
    return value if isinstance(value, dict) else {}


def task_id_of(argv):
    return getattr(getattr(argv, "task_detail", None), "task_id", 0)


def node_attach(context, node):
    """节点 attach 里写的参数；读不到就是空的。"""
    try:
        return dict(getattr(context.get_node_object(node), "attach", None) or {})
    except Exception:
        return {}


def operator_config(context, node=None):
    """操作器的参数：核心的默认值，盖上节点 attach 里写的；colors 按颜色名合并。"""
    attach = node_attach(context, node or CFG_NODE)
    cfg = {**DEFAULTS, **{k: v for k, v in attach.items() if k != "colors"}}
    cfg["colors"] = {**DEFAULTS["colors"], **(attach.get("colors") or {})}
    return cfg


def stamp():
    return time.strftime("%Y%m%d_%H%M%S")


def keep_dir():
    """样本目录（没有就建）。"""
    KEEP_DIR.mkdir(parents=True, exist_ok=True)
    return KEEP_DIR


def save_png(image, name):
    """image 是 BGR。存不成只记 debug。"""
    try:
        Image.fromarray(np.ascontiguousarray(image[..., 2::-1])).save(keep_dir() / name)
    except Exception as e:
        mfaalog.debug(f"[Fishing] 样本没存成 {name}: {e!r}")


def write_trail(lines):
    """往留痕文件里追加几行。写不成只记 debug。"""
    try:
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        target = DEBUG_DIR / TRAIL_NAME
        if target.exists() and target.stat().st_size > TRAIL_MAX_BYTES:
            target.replace(target.with_name(TRAIL_NAME.replace(".jsonl.log", ".prev.jsonl.log")))
        with target.open("a", encoding="utf-8") as f:
            for line in lines:
                f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except Exception as e:
        mfaalog.debug(f"[Fishing] 留痕文件写入失败: {e!r}")


def _strip(cfg, image):
    """色区带到字区那一条。"""
    x0, y0, w, h = cfg["band"]
    tx, ty, tw, th = cfg["text"]
    top, bottom = max(0, min(y0, ty) - 6), min(image.shape[0], max(y0 + h, ty + th) + 6)
    left, right = max(0, min(x0, tx) - 6), min(image.shape[1], max(x0 + w, tx + tw) + 6)
    return image[top:bottom, left:right]


def _echo(context, name, image, roi, spec):
    """拿框架自带的 ColorMatch 在 roi 里按同一组颜色认一遍：图由框架画（绿框 roi、红框认到的），带识别号落进 vision 目录。"""
    pairs = [spec] if isinstance(spec[0][0], (int, float)) else spec
    try:
        context.run_recognition(name, image, pipeline_override={name: {
            "recognition": "ColorMatch",
            "roi": [int(v) for v in roi],
            "method": 40,
            "lower": [list(lo) for lo, _ in pairs],
            "upper": [list(hi) for _, hi in pairs],
            "count": 1,
            "connected": True,       # 红框取连成一片的最大那块：游标那一根、色区那一段，不被零星的同色点撑大
            "order_by": "Area",
        }})
    except Exception as e:
        mfaalog.debug(f"[Fishing] 调试图没出成 {name}: {e!r}")


def draw_frame(context, cfg, image, label, why, aim_x=None):
    """一帧的调试图（节点名 FishDbg_<时刻>_<序号>_<原因>_<哪样>）：绿框是操作器看的那一块，红框是框架按同一组颜色认到的。
    只画这一帧用得着的，每多画一样框架就多存两三张图：Cursor 游标、Blue 蓝区、Yellow 黄区每帧都有；
    Aim 这一击瞄的位置只有出手那帧有；Text 判定字只在出结果、没见到字、FAIL、看一眼的帧画；Ring 圆圈只在放弃、只看不点、看一眼的帧画。"""
    colors = cfg["colors"]
    cx, cy, _, r = cfg["ring"]
    _, y0, _, h = cfg["band"]
    if why in ("look", "watch", "gave_up"):              # 圆圈有三段颜色、一画就是三张：只在看它在不在的帧画
        _echo(context, f"FishDbg_{label}_Ring", image, (cx - r, cy - r, 2 * r + 1, 2 * r + 1), colors["ring"])
    _echo(context, f"FishDbg_{label}_Cursor", image, cfg["band"], colors["cursor"])
    _echo(context, f"FishDbg_{label}_Blue", image, cfg["band"], colors["blue"])
    _echo(context, f"FishDbg_{label}_Yellow", image, cfg["band"], colors["yellow"])
    if why in ("look", "res", "no_text", "fail"):
        _echo(context, f"FishDbg_{label}_Text", image, cfg["text"], colors["text_white"])
    if aim_x is not None:
        _echo(context, f"FishDbg_{label}_Aim", image, (aim_x - 3, y0 - 12, 7, h + 24), colors["cursor"])


class MaaIO:
    """核心要的那几样能力。留痕与样本先攒在内存里，一条鱼打完再落盘，免得磁盘读写挤占取帧。
    时钟用 perf_counter：Windows 上 monotonic 一格是 15.6 毫秒，量取帧时刻不够细。"""

    def __init__(self, context, cfg, tag, mode=None):
        self.tasker = context.tasker
        self.cfg, self.tag = cfg, tag
        self.mode = mode or debug_mode()
        self.tap_point = tuple(cfg.get("tap_point") or TAP_POINT)
        self.lines = []
        self.kept = []               # (原因, 整帧, 附注)

    @property
    def controller(self):
        """控制器每次用时现取，不存。Agent 子进程里每取一次 tasker.controller，框架都换一个新的代理、把上一个释放掉
        （MaaFramework 的 RemoteTasker::controller()，v5.14.3），存着的那个在别处又取过一次之后就作废了。
        2026-12-12 安卓实机：一竿开头存下控制器，抛竿时又取了一次，抛完拿开头那个去截图，请求里控制器编号是空的，
        客户端不回话，py 卡死，鱼咬钩了也没提竿。同进程跑框架时每次给的是同一个控制器，所以空跑测不出来。
        现取一次是一个进程间来回，日志里不到 1 毫秒。"""
        return self.tasker.controller

    def now(self):
        return time.perf_counter()

    def sleep_until(self, t):
        wait = t - time.perf_counter()
        if wait > 0:
            time.sleep(wait)

    def grab(self):
        t_req = time.perf_counter()
        job = self.controller.post_screencap().wait()
        image = job.get() if job.succeeded else None
        if image is None or getattr(image, "ndim", 0) != 3:
            image = None
        return image, t_req, time.perf_counter()

    def tap(self, pos=None):
        x, y = pos or self.tap_point
        t_submit = time.perf_counter()
        ok = self.controller.post_click(int(x), int(y)).wait().succeeded
        return t_submit, time.perf_counter(), ok

    def press(self, t_up, hold, pos=None):
        """先按下，至少按住 hold 秒，等到 t_up 再松开。返回 (按下提交, 按下完成, 松开提交, 松开完成, 成没成)。
        出手时刻算松开那一刻：游戏在松开时才判定（提竿是这样，用户 12-12；小游戏里是按时间对账推的，见 fishing_operator.py 的 press_hold）。
        框架的 post_click 在 Win32 上是 touch_down（里面固定等 21 毫秒才发按下）→ 睡 50 毫秒 → touch_up（一进去就发松开）：
        拆开调，按下那一步提前做完，松开只剩一次进程间来回（MaaFramework v5.14.3 的 ControllerAgent::handle_click、MessageInput）。
        按下之后框架不会自己松开；PC「抢鼠标」的两种方式按住期间还锁着真实键鼠，所以松开放在 finally 里。"""
        x, y = pos or self.tap_point
        t_down = time.perf_counter()
        ok = self.controller.post_touch_down(int(x), int(y)).wait().succeeded
        t_held = time.perf_counter()
        t_submit = t_held
        try:
            self.sleep_until(max(t_up, t_held + hold))
        finally:
            t_submit = time.perf_counter()
            ok = self.controller.post_touch_up().wait().succeeded and ok
        return t_down, t_held, t_submit, time.perf_counter(), ok

    def stopping(self):
        return bool(self.tasker.stopping)

    def trail(self, line):
        if self.mode["trail"] == "full" or line.get("k") in BRIEF_KINDS:
            self.lines.append(line)

    def sample(self, image, why, note=None):
        if self.mode["samples"]:
            self.kept.append((why, image.copy(), note))

    def draw(self, context):
        """给留着的帧出调试图。出手与结果的帧优先；只看不点时从隔一阵留的帧里匀着挑。"""
        key = [i for i, one in enumerate(self.kept) if one[0] in ("tap", "res", "no_text", "fail", "gave_up")]
        rest = [i for i, one in enumerate(self.kept) if one[0] in ("watch", "skill")]
        room = max(0, DRAW_LIMIT - len(key))
        if rest and room:
            step = max(1, -(-len(rest) // room))
            key += rest[::step][:room]
        for i in sorted(key)[:DRAW_LIMIT]:
            why, image, note = self.kept[i]
            draw_frame(context, self.cfg, image, f"{self.tag[-6:]}_{i:02d}_{why}", why, (note or {}).get("x") if why == "tap" else None)

    def flush(self, head):
        for i, (why, image, _) in enumerate(self.kept):
            save_png(image if why in FULL_FRAME else _strip(self.cfg, image), f"{self.tag}_{i:03d}_{why}.png")
        write_trail([head] + self.lines)
