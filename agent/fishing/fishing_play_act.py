"""钓鱼小游戏这一段的三个动作：只管判定条出现到消失。怎么认、怎么选都在 fishing_operator.py 里，这里不放逻辑。

正式任务不直接用这里的动作，用 FishingRound（fishing_round_act.py）：它管整整一竿，打鱼那一段调的是这里的 play_fish。
这三个动作留给测试入口与对比试验。

FishingOperator：管一条鱼从判定条出现到消失。custom_action_param（都可省）：
  cfg      存参数的节点名，它的 attach 盖在核心的默认值上（位置、颜色、k、余量倍数、tap_point……）。默认 Agt_FishOperator_Cfg
  resumed  true 表示这次是认到「判定条还在」又回来的，不是新的一条鱼
  watch    true 只看不点
  debug    调试图模式 off／lite／taps／draw，见 fishing_io.py。不写用 lite
  plan     实机对比用。{参数名: [值, 值…]}：只登记、不打鱼；这次任务里之后每条新鱼把这个参数轮换成下一个值，
           用的是哪个值记在留痕那条鱼的 arm 里。例：{"teeth_k": [0.0, null]}
返回值：用户停止时 false，其余 true——结果只写留痕，外面按画面接着走。

FishingLook：看一眼。等判定条出现（最多 wait 秒，默认 6），取一帧，报出操作器认到了什么，并出这一帧的调试图。
  校各端的位置与颜色用；不点击。参数 cfg 同上。

FishingRecord：只录不点。连着取帧，把每帧的请求、返回时刻和画面存成一个 npz，量取帧耗时用。
  seconds 录多久（默认 18）；max_frames 最多多少帧（默认 220）；crop 只留哪一块 [x, y, 宽, 高]（默认整屏下半）
"""

import time

from maa.agent.agent_server import AgentServer
from maa.context import Context
from maa.custom_action import CustomAction
import numpy as np

from utils import mfaalog
from .fishing_io import MaaIO, debug_mode, draw_frame, keep_dir, operator_config, params_of, save_png, stamp, task_id_of
from .fishing_operator import DEFAULTS, UNITS, Operator, read_frame

_OPERATORS = {}                  # 任务号 → 这次任务的操作器：delay、沿用值、回合周期在任务里跨鱼沿用
_PLANS = {}                      # 任务号 → 对比计划 {参数名: [轮流用的值]}
_FISH = {}                       # 任务号 → 这次任务已经开打了几条鱼


def plan_fish(task_id, plan):
    """登记对比计划：之后每条新鱼把这些参数轮换成下一个值。"""
    _PLANS.clear()
    _FISH.clear()
    _PLANS[task_id] = {k: list(v) for k, v in plan.items() if isinstance(v, list) and v}
    mfaalog.info(f"[Fishing] 对比计划（一条鱼换一次）：{_PLANS[task_id]}")


def _yellow_note(out):
    """日志里提一句这条鱼的黄区是哪一档打的。"""
    name = {"wide": "宽", "narrow": "窄", "thin": "细", "backed": "挨蓝区"}.get(out.get("ytier"))
    if not name:
        return ""
    width = "" if out.get("yw") is None else f" {out['yw']:g}px"
    aimed = f"，正中 {out['squeezed']} 中 {out['squeezed_ok']}" if out.get("squeezed") else ""
    dropped = f"，降档 {out['ydrop']}" if out.get("ydrop") else ""
    return f"｜黄区 {name}{width}{aimed}{dropped}"


def play_fish(context, task_id, mode, cfg_node=None, resumed=False, watch=None):
    """打一条鱼：判定条出现到消失。返回操作器给的结果（result 见 fishing_operator.py）；
    出错时只有 result="error" 与 err（异常原文，给调用方记进留痕），日志已经记了。"""
    try:
        cfg = operator_config(context, cfg_node)
        cfg["watch"] = bool(cfg.get("watch", False) if watch is None else watch)
        cfg["keep_taps"] = mode["keep"]
        if task_id not in _OPERATORS:
            _OPERATORS.clear()
            _OPERATORS[task_id] = Operator(cfg)
        if not resumed:
            _FISH[task_id] = _FISH.get(task_id, 0) + 1
        arm = {k: v[(_FISH.get(task_id, 1) - 1) % len(v)] for k, v in _PLANS.get(task_id, {}).items()}
        cfg.update(arm)
        operator = _OPERATORS[task_id]
        operator.cfg = cfg
        tag = stamp()
        io = MaaIO(context, cfg, tag, mode)
        out = operator.play(io, resumed=resumed)
        if mode["echo"]:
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
        return {"result": "error", "err": f"小游戏出错: {e!r}"}
    mfaalog.debug(f"[Fishing] {out}")
    mfaalog.info(f"[Fishing] {out['result']}：{out['rounds']} 回合，出手 {out['taps']}（对 {out['ok']}／偏 {out['near']}／错 {out['bad']}"
                 f"，没见到字 {out['no_text']}，按游标停住算打中 {out.get('by_stop', 0)}），FAIL {out['fail']}，delay {out['delay']}±{out['delay_spread']}"
                 + _yellow_note(out)
                 + (f"｜这条用的 {arm}" if arm else ""))
    return out


@AgentServer.custom_action("FishingOperator")
class FishingOperatorAction(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            params = params_of(argv)
        except Exception as e:
            mfaalog.error(f"[Fishing] FishingOperator 的参数读不了: {e!r}")
            return True
        task_id = task_id_of(argv)
        if isinstance(params.get("plan"), dict):
            plan_fish(task_id, params["plan"])
            return True
        out = play_fish(context, task_id, debug_mode(params.get("debug")), params.get("cfg"),
                        resumed=bool(params.get("resumed", False)), watch=params.get("watch"))
        return out["result"] != "stopped"                    # 出错也交给外面按画面接着走


@AgentServer.custom_action("FishingLook")
class FishingLookAction(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            params = params_of(argv)
            cfg = operator_config(context, params.get("cfg"))
            io = MaaIO(context, cfg, stamp())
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
            if image is None or view is None:
                mfaalog.error("[Fishing] 看一眼：取不到图")
                return True
            draw_frame(context, cfg, image, f"{io.tag[-6:]}_look", "look")
            save_png(image, f"{io.tag}_look.png")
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
            params = params_of(argv)
            seconds = float(params.get("seconds", 18))
            limit = int(params.get("max_frames", 220))
            x, y, w, h = params.get("crop") or (0, 360, 1280, 360)
            io = MaaIO(context, dict(DEFAULTS), stamp())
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
            np.savez_compressed(keep_dir() / f"record_{io.tag}.npz", frames=np.array(frames), t_req=np.array(t_req),
                                t_got=np.array(t_got), crop=np.array([x, y, w, h]), wall=np.array([time.time()]))
            for index, image in full:
                save_png(image, f"record_{io.tag}_full_{index:03d}.png")
            mfaalog.info(f"[Fishing] 录了 {len(frames)} 帧，{t_got[-1] if t_got else 0:.1f} 秒")
        except Exception as e:
            mfaalog.error(f"[Fishing] 录帧出错: {e!r}")
        return True
