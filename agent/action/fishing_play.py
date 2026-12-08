"""钓鱼小游戏的截图操作器接到 Maa 上的那一层：取帧、点击、时钟、留痕与样本落盘。

怎么认、怎么选都在 utils/fishing_operator.py 里，这里不放逻辑。两个动作：

FishingOperator：管一条鱼从判定条出现到消失。custom_action_param（都可省）：
  cfg      存参数的节点名，它的 attach 盖在核心的默认值上（位置、颜色、k、余量倍数、tap_point……）。默认 Fishing_Operator_Cfg
  resumed  true 表示这次是收场链认到「判定条还在」又回来的，不是新的一条鱼
  watch    true 只看不点
返回值：用户停止时 false，其余 true——结果只写留痕，外面按画面接着走。

FishingRecord：只录不点。连着取帧，把每帧的请求、返回时刻和画面存成一个 npz，定各端的位置与颜色、量取帧耗时用。
  seconds 录多久（默认 18）；max_frames 最多多少帧（默认 220）；crop 只留哪一块 [x, y, 宽, 高]（默认整屏下半）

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
from utils.fishing_operator import DEFAULTS, Operator

CFG_NODE = "Fishing_Operator_Cfg"
TAP_POINT = (1130, 570)          # 抛竿键；小游戏里点它就是出手
TRAIL_NAME = "custom.log.fishing_operator.jsonl.log"
TRAIL_MAX_BYTES = 8 * 1024 * 1024
DEBUG_DIR = Path(__file__).resolve().parents[2] / "debug"
KEEP_DIR = DEBUG_DIR / "fishing_operator"

_OPERATORS = {}                  # 任务号 → 这次任务的操作器：delay、沿用值、回合周期在任务里跨鱼沿用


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


class MaaIO:
    """核心要的那几样能力。留痕与样本先攒在内存里，一条鱼打完再落盘，免得磁盘读写挤占取帧。
    时钟用 perf_counter：Windows 上 monotonic 一格是 15.6 毫秒，量取帧时刻不够细。"""

    def __init__(self, context, cfg, tag):
        self.tasker = context.tasker
        self.controller = context.tasker.controller
        self.cfg, self.tag = cfg, tag
        self.tap_point = tuple(cfg.get("tap_point") or TAP_POINT)
        self.lines = []
        self.kept = []               # (文件名, 图)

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

    def sample(self, image, why):
        """技能中、没见到字：只留色区带到字区那一条；只看不点与放弃：留整帧。"""
        name = f"{self.tag}_{len(self.kept):03d}_{why}.png"
        if why in ("watch", "gave_up"):
            self.kept.append((name, image.copy()))
            return
        x0, y0, w, h = self.cfg["band"]
        tx, ty, tw, th = self.cfg["text"]
        top, bottom = max(0, min(y0, ty) - 6), min(image.shape[0], max(y0 + h, ty + th) + 6)
        left, right = max(0, min(x0, tx) - 6), min(image.shape[1], max(x0 + w, tx + tw) + 6)
        self.kept.append((name, image[top:bottom, left:right].copy()))

    def flush(self, head):
        for name, image in self.kept:
            _save_png(image, name)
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


@AgentServer.custom_action("FishingOperator")
class FishingOperatorAction(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            params = _params(argv)
            cfg = _config(context, str(params.get("cfg") or CFG_NODE))
            cfg["watch"] = bool(params.get("watch", cfg.get("watch", False)))
            task_id = _task_id(argv)
            if task_id not in _OPERATORS:
                _OPERATORS.clear()
                _OPERATORS[task_id] = Operator(cfg)
            operator = _OPERATORS[task_id]
            operator.cfg = cfg
            tag = _stamp()
            io = MaaIO(context, cfg, tag)
            out = operator.play(io, resumed=bool(params.get("resumed", False)))
            io.flush({"k": "fish", "tag": tag, "task": task_id, "watch": cfg["watch"], "at": time.time()})
        except Exception as e:
            mfaalog.error(f"[Fishing] 小游戏出错: {e!r}")
            return True              # 交给外面按画面接着走
        mfaalog.debug(f"[Fishing] {out}")
        return out["result"] != "stopped"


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
