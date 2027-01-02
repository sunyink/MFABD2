"""钓鱼接到 Maa 的那一层：取帧、点击、时钟、读节点里的参数、留痕与样本落盘、调试图。不放钓鱼的逻辑。

调试图模式（各个钓鱼动作的参数 debug，写一个词就是一整套；不写用 lite）：

  模式    留痕                       样本小图（debug/fishing_operator/）          框架回显图（FishDbg_*）
  off     每条鱼、每一竿各一行摘要   不留                                        不出
  lite    全量                       没打对的那几击、技能、FAIL、放弃            不出
  taps    全量                       每一击的出手帧与结果帧、每回合头一帧        不出
  draw    全量                       同 taps，另加抛竿时抛竿键一带的每一帧        一条鱼打完后给关键帧出图
  reel    全量                       同 taps，另把小游戏里的每一帧整段录下来        不出

等咬钩、收场这两段是在本地读图的（fishing_see.py），哪种模式都不出图。
回显图是把留下的关键帧各用框架自带的颜色识别再过一遍、由框架画的：一帧要跑四五次识别、存十来张图，
一条技能鱼能拖六七秒，所以只在看单条鱼时用 draw，连着钓别用。

留痕 debug/custom.log.fishing_operator.jsonl.log，满 8 MB 轮转、只留一代。

reel 是等少见的技能用的（2026-12-26 为冰冻加）：小图隔半秒才一张，冰晶变小那 80 毫秒没有一张图，事后查不了。
一条鱼的每一帧先攒在内存里，回到待机才定留不留、才写盘，不占出手的时间：带冰冻的、盲打过的、没钓上的留成
<时刻>_reel.npz，普通钓上的丢掉。npz 里 frames 是色区带到字区那一条（BGR），box 是它在整屏上的 [左, 上, 右, 下]，
t_req／t_got 与留痕帧行（k=f）的 req／got 同一个起点、逐帧对得上；cut 是录满 REEL_MAX 帧之后没录的帧数，平常是 0。
FishingRound 的 set 里再写 "reels": "skill" 就换一种留法：会技能的、没认准是哪种鱼的、没打完的、没钓上的留，别的都丢——
给还没适配过的海域收技能样本用。那儿的普通鱼也多半钓不上，不配下面的 reels_each，一小时要存好几 GB。
这种留法是连着钓几小时用的，小图也跟着少留：同 lite，只留没打对的那几击与技能的（每一击都留的话一小时上万张）。
再写 "reels_each": 15，每种理由（一种技能、没认准、没打完、没钓上各算一种）留够 15 条鱼就不再留。一段约 30 MB，不设就一直留。
没钓上的单算一种：技能的名额早满了，跑掉的那条也还留得下来（2026-12-31 深渊巨口两轮只跑了一条，偏偏没留）。

资料文件夹：FishingRound 的 set 里写 folder（一个词），这次任务的留痕、样本、录像就都放进
debug/fishing_operator/<开始时刻>_<folder>/，留痕叫 trail.jsonl、不轮转，另有一份 run.json 记当时的代码版本与参数。
换了任务自动回到平常的位置。
"""

import ctypes
import json
from pathlib import Path
import time

import numpy as np
from PIL import Image

from utils import mfaalog
from .fishing_operator import DEFAULTS
from .fishing_see import find_image
from .fishing_species import pick_hp

CFG_NODE = "Agt_FishOperator_Cfg"
HP_NODE = "Rec_FishMinigame_Hp_Ocr"      # 开局时鱼的距离「xxxCM」在哪、怎么认
TAP_POINT = (1130, 570)          # 抛竿键；小游戏里点它就是出手
TRAIL_NAME = "custom.log.fishing_operator.jsonl.log"
TRAIL_MAX_BYTES = 8 * 1024 * 1024
DRAW_LIMIT = 12                  # 一条鱼最多给这么多帧出调试图
DEBUG_DIR = Path(__file__).resolve().parents[2] / "debug"
KEEP_DIR = DEBUG_DIR / "fishing_operator"
WINDOW_MOVES = (128, 256)         # 「挪窗口」的两种点法（MaaWin32InputMethod 的 SendMessageWithWindowPos、PostMessageWithWindowPos）
REEL_MAX = 1500                  # 一段最多录这么多帧（一帧约 0.2 MB，封顶约 300 MB 内存；一条鱼十几秒是五六百帧）
FULL_FRAME = ("watch", "gave_up", "lost")    # 这几种样本存整帧，别的只存色区带到字区那一条
BRIEF_KINDS = ("fish", "end", "cast", "round")

DEBUG_MODES = {
    # trail：留痕写多少；samples：样本小图留不留；keep：出手帧、结果帧留哪些；cast：抛竿键一带的帧留不留；echo：出不出框架回显图；
    # reel：小游戏里的每一帧录不录
    "off": {"trail": "brief", "samples": False, "keep": False, "cast": False, "echo": False, "reel": False},
    "lite": {"trail": "full", "samples": True, "keep": "bad", "cast": False, "echo": False, "reel": False},
    "taps": {"trail": "full", "samples": True, "keep": "all", "cast": False, "echo": False, "reel": False},
    "draw": {"trail": "full", "samples": True, "keep": "all", "cast": True, "echo": True, "reel": False},
    "reel": {"trail": "full", "samples": True, "keep": "all", "cast": False, "echo": False, "reel": True},
}
DEFAULT_DEBUG = "lite"
_ART = {}
_FOLDER = {"task": None, "name": None}      # 这次任务的资料文件夹（见文件头）；name 是 None 就放平常的位置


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
    cfg["shell_art"] = load_art(cfg["shell_art"], node_attach(context, "Agt_FishRound_Cfg").get("packs") or ["base"])
    return cfg


def load_art(name, packs):
    """贝壳贴图：节点里写图片名，这里换成数组（BGR）。没写、找不到就是 None（不看贝壳底下）。"""
    path = find_image(name, packs) if name else None
    if path is None:
        return None
    if path not in _ART:
        _ART[path] = np.array(Image.open(path).convert("RGB"), np.float32)[..., ::-1]
    return _ART[path]


def stamp():
    return time.strftime("%Y%m%d_%H%M%S")


def mouse_at():
    """真实鼠标在屏幕哪儿；不是 Windows、远程桌面断开时问不到，是 None。"""
    try:
        point = (ctypes.c_long * 2)()
        return tuple(point) if ctypes.windll.user32.GetCursorPos(ctypes.byref(point)) else None
    except Exception:
        return None


def enter_task(task_id):
    """每个会写资料的动作开头叫一声：换了任务，上一个任务的资料文件夹就作废。"""
    if _FOLDER["task"] != task_id:
        _FOLDER.update(task=task_id, name=None)


def open_folder(context, task_id, name, settings):
    """给这次任务单开一个资料文件夹，并记下当时的代码版本与参数（run.json）。返回文件夹。"""
    _FOLDER.update(task=task_id, name=f"{stamp()}_{name}")
    folder = keep_dir()
    about = {"task": task_id, "at": time.time(), "settings": settings, "commit": code_version(),
             "cfg": {node: node_attach(context, node) for node in ("Agt_FishOperator_Cfg", "Agt_FishRound_Cfg", "Agt_FishCast_Cfg", "Agt_FishStop_Cfg")}}
    try:
        about["ctrl"] = context.tasker.controller.info
    except Exception as e:
        mfaalog.debug(f"[Fishing] 控制器信息读不了: {e!r}")
    try:
        (folder / "run.json").write_text(json.dumps(about, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    except Exception as e:
        mfaalog.warning(f"[Fishing] run.json 没存成: {e!r}")
    return folder


def code_version():
    """仓库现在检出的提交（只读 .git 里的文件，不跑 git）。发布包里没有 .git，返回空。工作区里没提交的改动看不出来。"""
    try:
        git = DEBUG_DIR.parent / ".git"
        head = (git / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref: "):
            return head
        ref = head[5:]
        loose = git / ref
        if loose.exists():
            return f"{loose.read_text(encoding='utf-8').strip()} {ref}"
        for line in (git / "packed-refs").read_text(encoding="utf-8").splitlines():
            if line.endswith(" " + ref):
                return line
    except OSError:
        pass
    return ""


def keep_dir():
    """样本目录（没有就建）。这次任务单开了资料文件夹就是那一个。"""
    folder = KEEP_DIR / _FOLDER["name"] if _FOLDER["name"] else KEEP_DIR
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def save_png(image, name):
    """image 是 BGR。存不成只记 debug。"""
    try:
        Image.fromarray(np.ascontiguousarray(image[..., 2::-1])).save(keep_dir() / name)
    except Exception as e:
        mfaalog.debug(f"[Fishing] 样本没存成 {name}: {e!r}")


def _plain(value):
    """json 不认得的类型（多半是 numpy 的数）换成普通的，换不了的写成文字：不然一个字段就断掉这一整批。
    2026-12-29 安卓天空岛这样丢了 27 条鱼的后半段。"""
    return value.tolist() if hasattr(value, "tolist") else str(value)


def write_trail(lines):
    """往留痕文件里追加几行。写不成只记 debug。"""
    try:
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        target = keep_dir() / "trail.jsonl" if _FOLDER["name"] else DEBUG_DIR / TRAIL_NAME
        if not _FOLDER["name"] and target.exists() and target.stat().st_size > TRAIL_MAX_BYTES:
            target.replace(target.with_name(TRAIL_NAME.replace(".jsonl.log", ".prev.jsonl.log")))
        with target.open("a", encoding="utf-8") as f:
            for line in lines:
                f.write(json.dumps(line, ensure_ascii=False, default=_plain) + "\n")
    except Exception as e:
        mfaalog.debug(f"[Fishing] 留痕文件写入失败: {e!r}")


def _strip_box(cfg, shape):
    """色区带到字区那一条在整屏上的 (左, 上, 右, 下)。"""
    x0, y0, w, h = cfg["band"]
    tx, ty, tw, th = cfg["text"]
    return (max(0, min(x0, tx) - 6), max(0, min(y0, ty) - 6),
            min(shape[1], max(x0 + w, tx + tw) + 6), min(shape[0], max(y0 + h, ty + th) + 6))


def _strip(cfg, image):
    """色区带到字区那一条。"""
    left, top, right, bottom = _strip_box(cfg, image.shape)
    return image[top:bottom, left:right]


def save_reel(reel):
    """一段录像写成 npz。返回文件名；没存成返回空。"""
    try:
        name = f"{reel['tag']}_reel.npz"
        np.savez_compressed(keep_dir() / name, frames=np.array(reel["frames"]), box=np.array(reel["box"]), cut=np.array(reel["cut"]),
                            t_req=np.array(reel["req"]) - reel["begin"], t_got=np.array(reel["got"]) - reel["begin"])
        return name
    except Exception as e:
        mfaalog.warning(f"[Fishing] 整段画面没存成 {reel['tag']}: {e!r}")
        return ""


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

    def __init__(self, context, cfg, tag, mode=None, reel=None):
        self.context, self.tasker = context, context.tasker
        self.reel = reel             # 录像往哪攒：{"frames", "req", "got", "box", "begin", …}；None 是不录
        self.cfg, self.tag = cfg, tag
        self.mode = mode or debug_mode()
        self.tap_point = tuple(cfg.get("tap_point") or TAP_POINT)
        self.lines = []
        self.kept = []               # (原因, 整帧, 附注)
        self.moved = None            # 最近一次按下到松开，真实鼠标挪了多远 (右, 下)；没挪、问不到是 None
        self.jump = None             # 最近一次按下时，窗口要比上一回对准时挪多远 (右, 下)；不用挪、头一回、问不到是 None
        self.at = None               # 上一回对准时窗口该在哪（真实鼠标的位置减出手点）
        self.follow = None           # 用的是不是「挪窗口」的点法、又开了 mouse_follow；头一次用到时才问控制器
        self.refused = 0             # 有几下框架报没按下去（PC 上多半是没有管理员权限，见 fishing_cast.py 的 NO_PRESS）。和「点了没反应」是两回事：那种框架报成功

    @property
    def controller(self):
        """控制器每次用时现取，不存。Agent 子进程里每取一次 tasker.controller，框架都换一个新的代理、把上一个释放掉
        （MaaFramework 的 RemoteTasker::controller()，v5.14.3），存着的那个在别处又取过一次之后就作废了。
        2026-12-12 安卓实机：一竿开头存下控制器，抛竿时又取了一次，抛完拿开头那个去截图，请求里控制器编号是空的，
        客户端不回话，py 卡死，鱼咬钩了也没提竿。同进程跑框架时每次给的是同一个控制器，所以空跑测不出来。
        现取一次是一个进程间来回，日志里不到 1 毫秒。"""
        return self.tasker.controller

    def now(self):
        t = time.perf_counter()
        if self.reel is not None and self.reel["begin"] is None:
            self.reel["begin"] = t   # 操作器头一次问的时刻就是留痕的零点（Operator.play 的 begin）：录像照它算，两边逐帧对得上
        return t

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
        t_got = time.perf_counter()
        if image is not None and self.reel is not None and len(self.reel["frames"]) >= REEL_MAX:
            self.reel["cut"] += 1
        elif image is not None and self.reel is not None:
            self.reel["box"] = _strip_box(self.cfg, image.shape)
            self.reel["frames"].append(_strip(self.cfg, image).copy())
            self.reel["req"].append(t_req)
            self.reel["got"].append(t_got)
        return image, t_req, t_got

    def tap(self, pos=None):
        x, y = pos or self.tap_point
        t_submit = time.perf_counter()
        ok = self.controller.post_click(int(x), int(y)).wait().succeeded
        self.refused += not ok
        return t_submit, time.perf_counter(), ok

    def aim(self, x, y):
        """记下这一回要把窗口对到哪，返回比上一回要挪多远。"""
        mouse = mouse_at()
        last, self.at = self.at, (mouse[0] - x, mouse[1] - y) if mouse else None
        jump = (self.at[0] - last[0], self.at[1] - last[1]) if self.at and last else None
        return mouse, jump if jump and any(jump) else None

    def follows(self):
        """要不要自己把窗口对到鼠标底下。只有「挪窗口」的点法才行：抢鼠标的那几种一发移动就真把鼠标挪走了，不还回去。"""
        if self.follow is None:
            try:
                self.follow = bool(self.cfg.get("mouse_follow")) and (self.controller.info or {}).get("mouse_method") in WINDOW_MOVES
            except Exception as e:
                mfaalog.debug(f"[Fishing] 控制器用的哪种点法读不了: {e!r}")
                self.follow = False
        return self.follow

    def align(self, pos=None):
        """不按下，只把游戏窗口挪到真实鼠标底下、对准出手点（框架的 touch_move：挪窗口，再告诉游戏鼠标在哪）。"""
        if self.follows():
            x, y = pos or self.tap_point
            self.aim(x, y)
            self.controller.post_touch_move(int(x), int(y)).wait()

    def press(self, t_up, hold, pos=None, watch=False):
        """先按下，至少按住 hold 秒，等到 t_up 再松开。返回 (按下提交, 按下完成, 松开提交, 松开完成, 成没成)。
        watch：在录像的话，按住的时候接着取帧（只进录像，不认）。不录像就不取：取了没处放，取一帧慢的机器还会因此松晚
        （2026-12-30 模拟绿区，一帧 170 毫秒：接着取帧的 63 次只成 7 次，不取的 77 次全成）。
        出手时刻算松开那一刻：游戏在松开时才判定（提竿是这样，用户 12-12；小游戏里是按时间对账推的，见 fishing_operator.py 的 press_hold）。
        框架的 post_click 在 Win32 上是 touch_down（里面固定等 21 毫秒才发按下）→ 睡 50 毫秒 → touch_up（一进去就发松开）：
        拆开调，按下那一步提前做完，松开只剩一次进程间来回（MaaFramework v5.14.3 的 ControllerAgent::handle_click、MessageInput）。
        按下之后框架不会自己松开；PC「抢鼠标」的两种方式按住期间还锁着真实键鼠，所以松开放在 finally 里。"""
        x, y = pos or self.tap_point
        # PC 上游戏按真实鼠标的位置认点击，「挪窗口」的点法只在按下时对准一次。按下时窗口要挪多远、按住时鼠标又挪了多远，都记下来：
        # 要挪的那一击多半会早打（2026-12-31 PC）；安卓不相干
        mouse, self.jump = (None, None) if self.cfg.get("press_hold") is None else self.aim(x, y)
        t_down = time.perf_counter()
        ok = self.controller.post_touch_down(int(x), int(y)).wait().succeeded
        t_held = time.perf_counter()
        t_submit = t_held
        try:
            t_up, t, cost = max(t_up, t_held + hold), t_held, 0.0
            while watch and self.reel is not None and t_up - t > max(0.03, 2.0 * cost):      # 剩下的时间够再取一帧才取，别耽误松开
                _, t_req, t = self.grab()
                cost = t - t_req
                self.align((x, y))
            while self.follows() and t_up - time.perf_counter() > 0.015:       # 快松开时就别再挪了，免得松晚
                self.align((x, y))
                time.sleep(0.005)
            self.sleep_until(t_up)
        finally:
            t_submit = time.perf_counter()
            ok = self.controller.post_touch_up().wait().succeeded and ok
            self.refused += not ok
        t_done, now = time.perf_counter(), mouse and mouse_at()
        self.moved = (now[0] - mouse[0], now[1] - mouse[1]) if now and now != mouse else None
        return t_down, t_held, t_submit, t_done, ok

    def read_hp(self, image):
        """开局那一帧上鱼的距离（CM）。文字识别，经框架；认不出返回 None。"""
        try:
            detail = self.context.run_recognition(HP_NODE, image)
            texts = [getattr(one, "text", "") for one in (getattr(detail, "all_results", None) or [])]
        except Exception as e:
            mfaalog.debug(f"[Fishing] 读鱼的距离出错: {e!r}")
            return None
        return pick_hp(texts)

    def tell(self, fish):
        """认出是哪种鱼了：稀有、传说的当场报，普通的等收竿那一句再带。"""
        (mfaalog.info if fish.special else mfaalog.debug)(f"[Fishing] 这条是 {fish.text()}")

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
