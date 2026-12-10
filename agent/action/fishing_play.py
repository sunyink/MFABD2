"""钓鱼小游戏的截图操作器接到 Maa 上的那一层：取帧、点击、时钟、留痕与样本落盘、调试图。

怎么认、怎么选都在 utils/fishing_operator.py 里，这里不放逻辑。三个动作：

FishingOperator：管一条鱼从判定条出现到消失。custom_action_param（都可省）：
  cfg      存参数的节点名，它的 attach 盖在核心的默认值上（位置、颜色、k、余量倍数、tap_point……）。默认 Agt_FishOperator_Cfg
  resumed  true 表示这次是收场链认到「判定条还在」又回来的，不是新的一条鱼
  watch    true 只看不点
  draw     true 出调试图：一条鱼打完后，把每一击出手前的那帧、出结果的那帧（只看不点时是隔一阵留的帧）
           各用框架自带的颜色识别再过一遍，图由框架画、落在它的 vision 目录里，调试工具里直接看得到。
           一帧要跑四五次识别、存十来张图，一条技能鱼能拖六七秒：只在看单条鱼时开，连着钓别开
  keep     出手帧、结果帧的样本小图留哪些："all" 每一击都留，另加每个回合头一帧（看这一回合色区怎么摆的）；"bad" 只留没打对的（偏、错、没见到字、回合先结束）；"none" 不留。
           不写时 draw 开着就是 "all"，否则 "bad"。技能、FAIL、放弃这几种样本不归它管，照留
  plan     实机对比用。{参数名: [值, 值…]}：只登记、不打鱼；这次任务里之后每条新鱼把这个参数轮换成下一个值，
           用的是哪个值记在留痕那条鱼的 arm 里。例：{"teeth_k": [0.0, null]}
返回值：用户停止时 false，其余 true——结果只写留痕，外面按画面接着走。

FishingCast：抛一竿。按住抛竿键，看按钮左边那道蓄力弧填到几成，到了就松手（越满越容易遇到难钓的鱼）；level 0 就是轻点一下。
  level    0 轻点，1 蓄满（中间的成数也行，但只这两种在用）。不写就用这次任务登记的，再没有就用节点 Agt_FishCast_Cfg 里的（默认 0）
  max_ms   最多按住多久（默认 6000）
  keep     true 把按住期间与松手后每一帧抛竿键一带存成小图（debug/fishing_operator/cast_*），校位置、看蓄力条怎么走用
  set      只登记、不抛竿：{"level": 1.0} 之后这次任务里每一竿都照这个蓄力
  位置与颜色（抛竿键、蓄力弧的圆心半径角度、填上的颜色）在 Agt_FishCast_Cfg 的 attach 里，各端各写。
  蓄力条按下约 0.2 秒后开始涨、0.4 秒涨满、到顶立刻回落（安卓实测），所以不等看到涨满：正在涨、再过 lead 秒就到时就松手。
  按下 dead 秒（默认 1）弧还一点没涨，就是这一竿没按上（背包满了、正赶上转场）：松手，留痕那一行带 dead。
  每一竿在留痕里记一行 k=cast：要几成、松手那一帧读到几成、按了多久、按住时与松手后的蓄力曲线。

FishingLook：看一眼。等判定条出现（最多 wait 秒，默认 6），取一帧，报出操作器认到了什么，并出这一帧的调试图。
  校各端的位置与颜色用；不点击。参数 cfg 同上。

FishingRecord：只录不点。连着取帧，把每帧的请求、返回时刻和画面存成一个 npz，量取帧耗时用。
  seconds 录多久（默认 18）；max_frames 最多多少帧（默认 220）；crop 只留哪一块 [x, y, 宽, 高]（默认整屏下半）

调试图（节点名 FishDbg_<时刻>_<序号>_<原因>_<哪样>）：绿框是操作器看的那一块，红框是框架按同一组颜色认到的。
  Cursor 游标、Blue 蓝区、Yellow 黄区每帧都有；Aim 这一击瞄的位置只有出手那帧有（绿框就是瞄点）；
  Text 判定字（只认白色）只在出结果、没见到字、FAIL、看一眼的帧画；Ring 圆圈只在放弃、只看不点、看一眼的帧画。

留痕 debug/custom.log.fishing_operator.jsonl.log；样本与录像在 debug/fishing_operator/。
"""

import json
from pathlib import Path
import time

from maa.agent.agent_server import AgentServer
from maa.context import Context
from maa.custom_action import CustomAction
import numpy as np
from PIL import Image

from utils import mfaalog
from utils.fishing_operator import DEFAULTS, UNITS, Operator, _hsv, _inside, read_frame

CFG_NODE = "Agt_FishOperator_Cfg"
TAP_POINT = (1130, 570)          # 抛竿键；小游戏里点它就是出手
TRAIL_NAME = "custom.log.fishing_operator.jsonl.log"
TRAIL_MAX_BYTES = 8 * 1024 * 1024
DRAW_LIMIT = 12                  # 一条鱼最多给这么多帧出调试图
DEBUG_DIR = Path(__file__).resolve().parents[2] / "debug"
KEEP_DIR = DEBUG_DIR / "fishing_operator"
FULL_FRAME = ("watch", "gave_up")    # 这几种样本存整帧，别的只存色区带到字区那一条

_OPERATORS = {}                  # 任务号 → 这次任务的操作器：delay、沿用值、回合周期在任务里跨鱼沿用
_PLANS = {}                      # 任务号 → 对比计划 {参数名: [轮流用的值]}
_FISH = {}                       # 任务号 → 这次任务已经开打了几条鱼
_CAST = {}                       # 任务号 → 这次任务登记的抛竿设定（蓄到几成）

CAST_NODE = "Agt_FishCast_Cfg"
CAST_DEFAULTS = {
    "point": [1130, 570],                            # 抛竿键
    # 蓄力弧：圆心 x, y，中线半径，起、止角度（屏幕坐标，0 向右、90 向下：从左下顺时针绕到右上）。安卓 12-09 夜的截图上量的
    "arc": [1138.5, 570.0, 110.7, 154.0, 294.0],
    # 填上的那一截是亮的（绿到尖上的黄再到发白，亮度 229 以上），没填的是暗青（亮度 100 上下）。只看亮度：中途它是什么颜色没有样本
    "fill": [[0, 0, 200], [180, 255, 255]],
    "level": 0.0,                                    # 0 轻点一下，1 蓄满
    "full": 0.96,                                    # 读数到这么多就算满（尖上读不到 1）
    "rate": 2.5,                                     # 蓄力条每秒涨多少的起步值（实测 0.4 秒从空到满）；这一竿里量得出来就用量到的
    # 松手到游戏认到大约要这么久：预计这么久之后涨到要的成数，现在就松。12-09 夜 30 竿按 0.08 松，蓄力条定在 0.90–1.0（半数 0.94），所以再晚一点
    "lead": 0.06,
    "gone": 0.6,                                     # 涨起来过之后读数连着这么久是 0：弧不见了（游戏自己把竿抛出去了），松手
    # 按下这么久弧还一点没涨：这一竿没按上（背包满了、正赶上切昼夜的转场），松手，别按满 max_ms。
    # 正常 0.2 秒就开始涨。12-10 背包满时每一竿都按满了 6 秒，松手时「背包已满」那行字早没了，认不到
    "dead": 1.0,
    "after": 0.3,                                    # 松手之后再看这么久，记下蓄力条停在哪
    "tap_ms": 100,
    "max_ms": 6000,
}


def _params(argv):
    raw = argv.custom_action_param
    if not raw:
        return {}
    value = raw if isinstance(raw, dict) else json.loads(str(raw).strip())
    return value if isinstance(value, dict) else {}


def _task_id(argv):
    return getattr(getattr(argv, "task_detail", None), "task_id", 0)


def _config(context, node):
    """核心的默认值，盖上节点 attach 里写的；colors 按颜色名合并。"""
    try:
        attach = dict(getattr(context.get_node_object(node), "attach", None) or {})
    except Exception:
        attach = {}
    cfg = {**DEFAULTS, **{k: v for k, v in attach.items() if k != "colors"}}
    cfg["colors"] = {**DEFAULTS["colors"], **(attach.get("colors") or {})}
    return cfg


def _stamp():
    return time.strftime("%Y%m%d_%H%M%S")


def _save_png(image, name):
    """image 是 BGR。存不成只记 debug。"""
    try:
        KEEP_DIR.mkdir(parents=True, exist_ok=True)
        Image.fromarray(np.ascontiguousarray(image[..., 2::-1])).save(KEEP_DIR / name)
    except Exception as e:
        mfaalog.debug(f"[Fishing] 样本没存成 {name}: {e!r}")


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


def _draw(context, cfg, image, label, why, aim_x=None):
    """一帧的调试图。只画这一帧用得着的：每多画一样，框架就多存两三张图。"""
    colors = cfg["colors"]
    cx, cy, _, r = cfg["ring"]
    x0, y0, w, h = cfg["band"]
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

    def __init__(self, context, cfg, tag):
        self.tasker = context.tasker
        self.controller = context.tasker.controller
        self.cfg, self.tag = cfg, tag
        self.tap_point = tuple(cfg.get("tap_point") or TAP_POINT)
        self.lines = []
        self.kept = []               # (原因, 整帧, 附注)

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

    def stopping(self):
        return bool(self.tasker.stopping)

    def trail(self, line):
        self.lines.append(line)

    def sample(self, image, why, note=None):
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
            _draw(context, self.cfg, image, f"{self.tag[-6:]}_{i:02d}_{why}", why, (note or {}).get("x") if why == "tap" else None)

    def flush(self, head):
        for i, (why, image, _) in enumerate(self.kept):
            _save_png(image if why in FULL_FRAME else _strip(self.cfg, image), f"{self.tag}_{i:03d}_{why}.png")
        try:
            DEBUG_DIR.mkdir(parents=True, exist_ok=True)
            target = DEBUG_DIR / TRAIL_NAME
            if target.exists() and target.stat().st_size > TRAIL_MAX_BYTES:
                target.replace(target.with_name(TRAIL_NAME.replace(".jsonl.log", ".prev.jsonl.log")))
            with target.open("a", encoding="utf-8") as f:
                for line in [head] + self.lines:
                    f.write(json.dumps(line, ensure_ascii=False) + "\n")
        except Exception as e:
            mfaalog.debug(f"[Fishing] 留痕文件写入失败: {e!r}")


def _yellow_note(out):
    """日志里提一句这条鱼的黄区是哪一档打的。"""
    name = {"wide": "宽", "narrow": "窄", "thin": "细", "backed": "挨蓝区"}.get(out.get("ytier"))
    if not name:
        return ""
    width = "" if out.get("yw") is None else f" {out['yw']:g}px"
    aimed = f"，正中 {out['squeezed']} 中 {out['squeezed_ok']}" if out.get("squeezed") else ""
    dropped = f"，降档 {out['ydrop']}" if out.get("ydrop") else ""
    return f"｜黄区 {name}{width}{aimed}{dropped}"


@AgentServer.custom_action("FishingOperator")
class FishingOperatorAction(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            params = _params(argv)
            task_id = _task_id(argv)
            if isinstance(params.get("plan"), dict):
                _PLANS.clear()
                _FISH.clear()
                _PLANS[task_id] = {k: list(v) for k, v in params["plan"].items() if isinstance(v, list) and v}
                mfaalog.info(f"[Fishing] 对比计划（一条鱼换一次）：{_PLANS[task_id]}")
                return True
            cfg = _config(context, str(params.get("cfg") or CFG_NODE))
            cfg["watch"] = bool(params.get("watch", cfg.get("watch", False)))
            draw = bool(params.get("draw", False))
            keep = str(params.get("keep") or ("all" if draw else "bad"))
            cfg["keep_taps"] = keep if keep in ("all", "bad") else False
            resumed = bool(params.get("resumed", False))
            if task_id not in _OPERATORS:
                _OPERATORS.clear()
                _OPERATORS[task_id] = Operator(cfg)
            if not resumed:
                _FISH[task_id] = _FISH.get(task_id, 0) + 1
            arm = {k: v[(_FISH.get(task_id, 1) - 1) % len(v)] for k, v in _PLANS.get(task_id, {}).items()}
            cfg.update(arm)
            operator = _OPERATORS[task_id]
            operator.cfg = cfg
            tag = _stamp()
            io = MaaIO(context, cfg, tag)
            out = operator.play(io, resumed=resumed)
            if draw:
                io.draw(context)
            head = {"k": "fish", "tag": tag, "task": task_id, "watch": cfg["watch"], "at": time.time()}
            if arm:
                head["arm"] = arm
            if not resumed and _FISH.get(task_id) == 1:      # 任务头一条鱼：记一下控制器报的信息（截图、点击用的是哪种方式）
                try:
                    head["ctrl"] = context.tasker.controller.info
                except Exception:
                    pass
            io.flush(head)
        except Exception as e:
            mfaalog.error(f"[Fishing] 小游戏出错: {e!r}")
            return True              # 交给外面按画面接着走
        mfaalog.debug(f"[Fishing] {out}")
        mfaalog.info(f"[Fishing] {out['result']}：{out['rounds']} 回合，出手 {out['taps']}（对 {out['ok']}／偏 {out['near']}／错 {out['bad']}"
                     f"，没见到字 {out['no_text']}，按游标停住算打中 {out.get('by_stop', 0)}），FAIL {out['fail']}，delay {out['delay']}±{out['delay_spread']}"
                     + _yellow_note(out)
                     + (f"｜这条用的 {arm}" if arm else ""))
        return out["result"] != "stopped"


def cast_level(image, cfg):
    """蓄力弧填到几成：沿弧的中线每 1 度取一点，找最远的亮点（它连同前面 4 点里至少亮 3 点才算，免得被零星的亮点骗）。"""
    cx, cy, r, a0, a1 = cfg["arc"]
    angles = np.radians(np.arange(a0, a1 + 0.5, 1.0))
    xs = np.rint(cx + r * np.cos(angles)).astype(int)
    ys = np.rint(cy + r * np.sin(angles)).astype(int)
    h, w = image.shape[:2]
    if xs.min() < 0 or ys.min() < 0 or xs.max() >= w or ys.max() >= h:
        return 0.0
    on = _inside(_hsv(image[ys, xs, :3].reshape(1, -1, 3)), cfg["fill"]).reshape(-1)
    near = np.convolve(on.astype(int), np.ones(5, dtype=int))[:len(on)]
    tips = np.flatnonzero(on & (near >= 3))
    return (int(tips[-1]) + 1) / float(len(on)) if len(tips) else 0.0


def _cast_crop(image, cfg):
    """抛竿键连同蓄力弧那一块。"""
    cx, cy, r = (int(v) for v in cfg["arc"][:3])
    h, w = image.shape[:2]
    return image[max(0, cy - r - 30):min(h, cy + r + 30), max(0, cx - r - 30):min(w, cx + r + 30)]


@AgentServer.custom_action("FishingCast")
class FishingCastAction(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        params = _params(argv)
        task_id = _task_id(argv)
        if isinstance(params.get("set"), dict):
            _CAST.clear()
            _CAST[task_id] = dict(params["set"])
            mfaalog.info(f"[Fishing] 这次任务的抛竿设定：{_CAST[task_id]}")
            return True
        try:
            attach = dict(getattr(context.get_node_object(CAST_NODE), "attach", None) or {})
        except Exception:
            attach = {}
        cfg = {**CAST_DEFAULTS, **attach, **_CAST.get(task_id, {}), **{k: params[k] for k in ("level", "max_ms") if k in params}}
        level = max(0.0, min(float(cfg["level"]), 1.0))
        want = min(level, float(cfg["full"]))
        keep, tag = bool(params.get("keep")), _stamp()
        tasker, controller = context.tasker, context.tasker.controller
        x, y = (int(v) for v in cfg["point"])
        curve, after, shots = [], [], []
        peak, zero_since, prev, rise, rate = 0.0, None, 0.0, None, float(cfg["rate"])
        dead = False

        def look(into, t0):
            job = controller.post_screencap().wait()
            image = job.get() if job.succeeded else None
            if image is None or getattr(image, "ndim", 0) != 3:
                return None
            now = cast_level(image, cfg)
            into.append([round(time.perf_counter() - t0, 3), round(now, 3)])
            if keep and len(shots) < 80:
                shots.append(_cast_crop(image, cfg).copy())
            return now

        t0 = time.perf_counter()
        if not controller.post_touch_down(x, y).wait().succeeded:
            mfaalog.info("[Fishing] 抛竿键按不下去（这种输入方式可能不支持按住）")
            return False
        try:
            if level <= 0.0:
                time.sleep(cfg["tap_ms"] / 1000.0)
            while level > 0.0 and time.perf_counter() - t0 < cfg["max_ms"] / 1000.0 and not tasker.stopping:
                now = look(curve, t0)
                if now is None:
                    continue
                t = curve[-1][0]
                peak = max(peak, now)
                zero_since = (t if zero_since is None else zero_since) if now <= 0.0 else None
                rising = now > 0.0 and now >= prev
                if not rising:
                    rise = None                      # 在回落（或还没开始）：这一趟不松，等下一趟涨上来
                elif rise is None:
                    rise = (t, now)
                elif t - rise[0] >= 0.05 and now > rise[1]:
                    rate = min(5.0, max(1.0, (now - rise[1]) / (t - rise[0])))    # 这一趟涨得多快
                prev = now
                if rising and now + rate * cfg["lead"] >= want:
                    break                            # 再过 lead 秒就到了：现在松，生效时正好
                if peak >= 0.3 and zero_since is not None and t - zero_since >= cfg["gone"]:
                    break                            # 弧不见了
                if peak <= 0.0 and t >= cfg["dead"]:
                    dead = True
                    break                            # 弧一直没涨：没按上
        finally:
            controller.post_touch_up().wait()
        held = time.perf_counter() - t0
        while level > 0.0 and time.perf_counter() - t0 - held < cfg["after"] and not tasker.stopping:
            look(after, t0)
        got = curve[-1][1] if curve else 0.0
        settled = after[-1][1] if after else None    # 松手后蓄力条会定住：最后读到的就是游戏认的那个力度
        if dead:
            mfaalog.info(f"[Fishing] 抛竿：按了 {held:.2f} 秒蓄力条一点没涨，松手（这一竿没按上：背包满了，或正赶上转场）")
        elif level > 0.0:
            mfaalog.info(f"[Fishing] 抛竿（蓄到 {level:g}）：松手那一帧读到 {got:.2f}，蓄力条定在 {settled}；按了 {held:.2f} 秒，看了 {len(curve)} 帧")
        for i, shot in enumerate(shots):
            _save_png(shot, f"cast_{tag}_{i:02d}.png")
        MaaIO(context, {}, tag).flush({"k": "cast", "at": time.time(), "want": level, "got": got, "settled": settled, "peak": round(peak, 3),
                                       "held": round(held, 3), "rate": round(rate, 2), "lead": cfg["lead"], "curve": curve, "after": after,
                                       **({"dead": True} if dead else {})})
        return not tasker.stopping


@AgentServer.custom_action("FishingLook")
class FishingLookAction(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            params = _params(argv)
            cfg = _config(context, str(params.get("cfg") or CFG_NODE))
            io = MaaIO(context, cfg, _stamp())
            units = [u() for u in UNITS]
            begin = time.perf_counter()
            image = view = None
            while time.perf_counter() - begin < float(params.get("wait", 6)) and not io.stopping():
                frame = io.grab()[0]
                if frame is None:
                    continue
                image, view = frame.copy(), read_frame(frame, cfg, units)
                if view.ring:
                    break
            if image is None:
                mfaalog.error("[Fishing] 看一眼：取不到图")
                return True
            _draw(context, cfg, image, f"{io.tag[-6:]}_look", "look")
            _save_png(image, f"{io.tag}_look.png")
            mfaalog.info(f"[Fishing] 看一眼：圆圈{'在' if view.ring else '不在'}（占比 {view.ring_share:.2f}，门槛 {cfg['ring_share']}）"
                         f" 游标 {view.cursor} 蓝区 {view.blue} 黄区 {view.yellow} 判定字 {view.text} {view.text_share}"
                         f" 不明的列 {view.unknown} 技能 {list(view.units)}")
        except Exception as e:
            mfaalog.error(f"[Fishing] 看一眼出错: {e!r}")
        return True


@AgentServer.custom_action("FishingRecord")
class FishingRecordAction(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            params = _params(argv)
            seconds = float(params.get("seconds", 18))
            limit = int(params.get("max_frames", 220))
            x, y, w, h = params.get("crop") or (0, 360, 1280, 360)
            io = MaaIO(context, dict(DEFAULTS), _stamp())
            frames, t_req, t_got, full = [], [], [], []
            begin = time.perf_counter()
            while time.perf_counter() - begin < seconds and len(frames) < limit and not io.stopping():
                image, a, b = io.grab()
                if image is None:
                    continue
                frames.append(image[y:y + h, x:x + w].copy())
                t_req.append(a - begin)
                t_got.append(b - begin)
                if len(frames) % 25 == 1:                    # 每隔一阵留一张整帧
                    full.append((len(frames) - 1, image.copy()))
            KEEP_DIR.mkdir(parents=True, exist_ok=True)
            np.savez_compressed(KEEP_DIR / f"record_{io.tag}.npz", frames=np.array(frames), t_req=np.array(t_req),
                                t_got=np.array(t_got), crop=np.array([x, y, w, h]), wall=np.array([time.time()]))
            for index, image in full:
                _save_png(image, f"record_{io.tag}_full_{index:03d}.png")
            mfaalog.info(f"[Fishing] 录了 {len(frames)} 帧，{t_got[-1] if t_got else 0:.1f} 秒")
        except Exception as e:
            mfaalog.error(f"[Fishing] 录帧出错: {e!r}")
        return True
