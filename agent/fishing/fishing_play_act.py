"""钓鱼小游戏这一段的三个动作：只管判定条出现到消失。怎么认、怎么选都在 fishing_operator.py 里，这里不放逻辑。

正式任务不直接用这里的动作，用 FishingRound（fishing_round_act.py）：它管整整一竿，打鱼那一段调的是这里的 play_fish。
这三个动作留给测试入口与对比试验。

FishingOperator：管一条鱼从判定条出现到消失。custom_action_param（都可省）：
  cfg      存参数的节点名，它的 attach 盖在核心的默认值上（位置、颜色、k、余量倍数、tap_point……）。默认 Agt_FishOperator_Cfg
  resumed  true 表示这次是认到「判定条还在」又回来的，不是新的一条鱼
  watch    true 只看不点
  debug    调试图模式 off／lite／taps／draw／reel，见 fishing_io.py。不写用 lite（reel 的录像由 FishingRound 存，这里用等于 taps）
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
from .fishing_io import MaaIO, debug_mode, draw_frame, enter_task, keep_dir, operator_config, params_of, save_png, stamp, task_id_of
from .fishing_operator import DEFAULTS, UNITS, Operator, read_frame
from .fishing_species import Book

_OPERATORS = {}                  # 任务号 → 这次任务的操作器：delay、沿用值、回合周期在任务里跨鱼沿用
_PLANS = {}                      # 任务号 → 对比计划 {参数名: [轮流用的值]}
_FISH = {}                       # 任务号 → 这次任务已经开打了几条鱼
_HEALTH = {}                     # 任务号 → 这次任务小游戏合起来的数：出手与结果、取一帧要多久。任务收尾时报一句，不逐条鱼报
SLOW_GRAB = 0.05                 # 取一帧（各条鱼的中位）超过这么久算偏慢。PC 窗口模式实测 25–32 毫秒，开着全屏 68 毫秒（2026-12-12）
SLOW_PACE = 0.95                 # 游戏跑得不到平时的这么多算卡顿。平时差不到 2%；另开着一个游戏时 78%–91%（2026-12-26 安卓）


def plan_fish(task_id, plan):
    """登记对比计划：之后每条新鱼把这些参数轮换成下一个值。"""
    _PLANS.clear()
    _FISH.clear()
    _PLANS[task_id] = {k: list(v) for k, v in plan.items() if isinstance(v, list) and v}
    mfaalog.info(f"[Fishing] 对比计划（一条鱼换一次）：{_PLANS[task_id]}")


def _tally(task_id, operator, out, resumed):
    """把这条鱼的数记进这次任务的账。"""
    if task_id not in _HEALTH:
        _HEALTH.clear()
        _HEALTH[task_id] = {"fish": 0, "taps": 0, "yel": 0, "yel_crit": 0, "miss": 0, "fail": 0, "no_text": 0, "grabs": [], "paces": [], "delays": []}
    tally = _HEALTH[task_id]
    tally["fish"] += not resumed and out["result"] != "no_bar"        # 提了竿判定条却没出来的不算：接着等咬钩，还会再来一次
    for key in ("taps", "yel", "yel_crit", "miss", "fail", "no_text"):
        tally[key] += out.get(key, 0)
    if out.get("frames"):
        tally["grabs"].append(operator.delay.grab)
    if operator.carry.paces:                             # 认出了鱼才量得到
        tally["paces"].append(operator.carry.pace())
    if out.get("taps"):
        tally["delays"].append((out["delay"], out["delay_spread"]))


def health_note(task_id):
    """这次任务小游戏打得怎样的一句话，和取帧偏慢、游戏卡顿时的提示。没出过手两样都是空。"""
    tally = _HEALTH.get(task_id)
    if not tally or not tally["taps"]:
        return "", ""
    grab = float(np.median(tally["grabs"])) if tally["grabs"] else None
    delay, spread = np.median(tally["delays"], axis=0) * 1000        # 各条鱼的中位：只看最后一条的话，正赶上卡顿就吓人一跳
    text = (f"小游戏 {tally['fish']} 条：出手 {tally['taps']} 击（瞄黄区 {tally['yel']} 击，出 CRITICAL {tally['yel_crit']} 击），"
            f"点空 {tally['miss']}、FAIL {tally['fail']}、点了没反应 {tally['no_text']}"
            + (f"；截一帧 {grab * 1000:.0f} 毫秒" if grab is not None else "")
            + f"，出手延迟 {delay:.0f}±{spread:.0f} 毫秒")
    hints = []
    slow = [pace for pace in tally["paces"] if pace < SLOW_PACE]
    if len(slow) >= 3:
        hints.append(f"有 {len(slow)} 条鱼是在游戏卡顿时打的（只跑到平时的 {float(np.median(slow)) * 100:.0f}%），多半是电脑上别的程序占着资源，黄区会打得少一些")
    if grab is not None and grab >= SLOW_GRAB:
        hints.append(f"截一帧要 {grab * 1000:.0f} 毫秒，偏慢，小游戏的落点会跟着偏。PC 客户端开着全屏时会这样（窗口模式一般 25–32 毫秒），"
                     "请换回窗口模式；模拟器上多半是机器正忙")
    return text, "；".join(hints)


def _yellow_note(out):
    """日志里提一句这条鱼的黄区是哪一档打的。"""
    name = {"wide": "宽", "narrow": "窄", "thin": "细", "backed": "挨蓝区"}.get(out.get("ytier"))
    if not name:
        return ""
    width = "" if out.get("yw") is None else f" {out['yw']:g}px"
    aimed = f"，正中 {out['squeezed']} 中 {out['squeezed_ok']}" if out.get("squeezed") else ""
    dropped = (f"，降档 {out['ydrop']}" if out.get("ydrop") else "") + (f"，外沿少算 {out['outer']} 级" if out.get("outer") else "")
    return f"｜黄区 {name}{width}{aimed}{dropped}"


def _units_seen(lines):
    """留痕的帧行里认到过哪些技能。"""
    return sorted({name for line in lines if line.get("k") == "f" for name in line.get("units", ())})


def play_fish(context, task_id, mode, cfg_node=None, resumed=False, watch=None, reels=None, here=None, hooked=False):
    """打一条鱼：判定条出现到消失。返回操作器给的结果（result 见 fishing_operator.py）；
    出错时只有 result="error" 与 err（异常原文，给调用方记进留痕），日志已经记了。
    reels：给一个列表就把这一段的每一帧录进去（往里添一段），留不留、几时写盘由调用方定。
    here：人在哪片海域（鱼表里的编号），不知道是 None。
    hooked：刚提的竿、眼看着判定条出来的（见 Operator.play）。"""
    io = None
    try:
        cfg = operator_config(context, cfg_node)
        cfg["watch"] = bool(cfg.get("watch", False) if watch is None else watch)
        cfg["keep_taps"] = mode["keep"]
        if not resumed:
            _FISH[task_id] = _FISH.get(task_id, 0) + 1
        arm = {k: v[(_FISH.get(task_id, 1) - 1) % len(v)] for k, v in _PLANS.get(task_id, {}).items()}
        cfg.update(arm)
        if task_id not in _OPERATORS:
            _OPERATORS.clear()
            _OPERATORS[task_id] = Operator(cfg, book=Book())
        operator = _OPERATORS[task_id]
        operator.cfg.update(cfg)             # 改在原来那份上，别换成新的：操作器里的 Delay、Carry 拿的也是那一份，换掉的话它们还照头一条鱼的参数算
        book = operator.book
        if here and book.here != here:
            book.settle(here)
        tag = stamp()
        reel = None
        if reels is not None:
            reel = {"tag": tag, "frames": [], "req": [], "got": [], "box": None, "begin": None, "cut": 0, "units": [], "blind": 0, "result": "error"}
            reels.append(reel)                               # 先挂上再打：中途出错，录到的那些帧也还在
        io = MaaIO(context, cfg, tag, mode, reel)
        out = operator.play(io, resumed=resumed, hooked=hooked)
        if reel is not None:
            reel.update(units=_units_seen(io.lines), blind=out.get("blind", 0), result=out["result"])
        out["species"] = operator.fish.text() if operator.fish else ""
        known = operator.fish is not None and operator.fish.sure
        out["skills"] = sorted(operator.fish.skills) if known else None      # 会什么技能；没认准是哪种鱼是 None
        if out.get("tempo") == "off" and operator.tempo_bad == 2:
            mfaalog.warning(f"[Fishing] 连着两条鱼的变速时刻和鱼表对不上，游戏可能改过数值：先改回边看边量，过 {cfg['tempo_rest']} 条会变速的鱼再试")
        _tally(task_id, operator, out, resumed)
        if mode["echo"]:
            io.draw(context)
        head = {"k": "fish", "tag": tag, "task": task_id, "watch": cfg["watch"], "at": time.time(), "spot": book.here}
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
        if io is not None and io.reel is not None:           # 录像模式：出错之前的留痕与样本也写下来，不然录到的帧没有东西可对
            io.reel["units"] = _units_seen(io.lines)
            io.flush({"k": "fish", "tag": io.tag, "task": task_id, "at": time.time(), "err": repr(e)})
        return {"result": "error", "err": f"小游戏出错: {e!r}"}
    mfaalog.debug(f"[Fishing] {out}")
    # 每条鱼的这一行是诊断用的，只进日志文件（任务开了调试显示才上界面）；给用户看的是任务收尾时 health_note 的那一句
    mfaalog.debug(f"[Fishing] {out['result']}：{out['rounds']} 回合，出手 {out['taps']}（对 {out['ok']}／偏 {out['near']}／错 {out['bad']}"
                 f"，没见到字 {out['no_text']}，按游标停住算打中 {out.get('by_stop', 0)}），FAIL {out['fail']}，delay {out['delay']}±{out['delay_spread']}"
                 + (f"｜没按下去 {io.refused} 下，系统或输入方式不让按" if io.refused else "")
                 + _yellow_note(out)
                 + (f"｜冰冻，解冻点了 {out['unit_taps']} 下" if out.get("unit_taps") else "")
                 + (f"｜隐形指针，盲打 {out['blind']} 击" if out.get("blind") else "")
                 + (f"｜绿区按住松开 {out['holds']} 次，CRITICAL {out['holds_ok']}" if out.get("holds") else "")
                 + (f"（其中 {out['overs']} 次左边那块压着泡泡球，成 {out['overs_ok']}）" if out.get("overs") else "")
                 + (f"｜碰了反弹壁 {out['bumps']} 次" if out.get("bumps") else "")
                 + (f"｜点泡泡球 {out['balls']} 下，破 {out['balls_ok']}" if out.get("balls") else "")
                 + {"on": f"｜变速照时刻表（每段多等 {1000 * (out.get('beat') or 0):.0f} 毫秒）", "off": "｜变速时刻表对不上，改回现量", "slow": "｜游戏整个慢了，变速改回现量"}.get(out.get("tempo"), "")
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
        enter_task(task_id)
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
            enter_task(task_id_of(argv))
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
            enter_task(task_id_of(argv))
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
