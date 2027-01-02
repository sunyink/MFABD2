"""一竿：抛竿 → 等咬钩 → 提竿 → 小游戏 → 收场，回到待机为止。正式任务的钓鱼循环每转一圈调一次 FishingRound。

为什么这一整段收在一个动作里：等咬钩、收场都要连着看几十上百帧。挂成节点让框架去认的话，调试模式下每认一次存一张图，
一条鱼上百张（2026-12 之前的测试入口就是这样）。这里只向控制器要截图、在本地读图（fishing_see.py），不出图；
要留什么图由 debug 这个参数定（fishing_io.py 的调试图模式）。位置、模板、门槛、各个时限仍写在节点里，这里只读。

和管路怎么衔接：
  管路给进来的  画面在钓点上（待机、线在水里、判定条在、弹窗没关都认，从认到的那一步接着做）
  交回管路的    动作返回 true，画面回到待机；这一竿的结局记在这次任务的账上（fishing_session.py）。
                下一步去哪也在这里定：平常什么都不设，管路照静态的 next 再钓一竿；要拐出去时把锚点 FishLoop_Detour
                指到该去的节点（分派口 Fishing_Loop 的 next 头一项就是它），四种情形——
                  stop    截止条件到了（开钓前、每钓完一竿各问一遍）    → 收尾
                  nobite  这一竿一直没咬钩，或竿没抛出去（含人站在船中间） → 往船边挪一步再钓
                  ashore  人被送回码头了（一片海域最多待 6 小时）        → 从入口重新走一遍，回到原来的海域接着钓
                  stuck   连着几竿走不完                                → 停下
                各去哪个节点写在 Agt_FishRound_Cfg 的 detour 里；被指到的节点自己负责把锚点清掉。
                不用识别节点来分路：自定义识别每问一次，调试模式下框架也存一张图（实测每条鱼多 4 张）。
  用到的节点    Agt_FishRound_Cfg 的 attach 存参数：待机、咬钩各借哪个节点的识别；背包满了走哪个节点卖鱼
                （那个节点的识别是卖鱼组件的入口，这里在本地帧上先认到，再从它开始跑一遍卖鱼链）。
                Agt_FishStop_Cfg 的 attach 存截止条件：count／minutes／level／coins，0 是不设；
                level、coins 要读数，读数用哪个节点写在 level_read、coins_read 里（没写就不读，那一条等于没设）。

FishingRound 的 custom_action_param（都可省）：
  debug  调试图模式 off／lite／taps／draw／reel。不写用 lite；这次任务登记过的优先
  watch  true 只看不点（校位置用，鱼会跑）
  cfg    操作器的参数节点，默认 Agt_FishOperator_Cfg
  set    只登记、不钓：{"debug": "taps", "level": 1.0} 之后这次任务里每一竿都照这个来（level 是抛竿力度，0 轻点、1 蓄满）；
         再写 "folder": "一个词"，这次任务的资料就单放一个文件夹；"reels": "skill" 换一种录像留法、"reels_each": 15 录像留够就不再留（都见 fishing_io.py）；
         "stop": {"minutes": 60} 这次任务的截止条件，写了的几条盖过 Agt_FishStop_Cfg（{"count": 0, "minutes": 0} 就是一直钓）

FishingCast：只抛一竿，不等咬钩（量蓄力条用）。level 抛竿力度；max_ms 最多按住多久；keep true 把抛竿键一带的每一帧存成小图；
  set 同上，只登记。
FishingReport：在日志里报这次任务钓了多少。

一竿的结局见 fishing_session.py。每一竿在留痕里记一行 k=round，抛竿另记一行 k=cast。
mfaalog 只进控制台、不落盘，所以出了错（含小游戏出错）那一行带 err（异常原文），有警告带 warn。
"""

import time

from maa.agent.agent_server import AgentServer
from maa.context import Context
from maa.custom_action import CustomAction

from utils import mfaalog
from .fishing_cast import CAST_DEFAULTS, CAST_NODE, NO_PRESS, cast_crop, cast_note, cast_once
from .fishing_io import debug_mode, enter_task, node_attach, open_folder, operator_config, params_of, save_png, save_reel, stamp, task_id_of, write_trail
from .fishing_play_act import health_note, play_fish
from .fishing_see import Seer
from .fishing_session import DONE, limit_of, parse_number, session, stop_reason
from .fishing_species import SKILL_NAMES, parse_spot, table

ROUND_NODE = "Agt_FishRound_Cfg"
STOP_NODE = "Agt_FishStop_Cfg"
DETOUR_ANCHOR = "FishLoop_Detour"            # 钓鱼循环分派口 next 头一项消费的锚点
BACK_ANCHOR = "FishSpot_Back"                # 码头「开始钓鱼」点完以后去哪片海域：被送回码头时指到原来那片的进场节点
STOP_DEFAULTS = {"count": 0, "minutes": 0, "level": 0, "coins": 0, "level_read": "", "coins_read": ""}
ROUND_DEFAULTS = {
    "packs": ["base"],                       # 当前加载的资源包，覆盖包排前面：找模板图用（覆盖包在自己的同名节点里把自己加到前头）
    "standby": "Fishing_Already_Setsail",    # 待机：借这个节点的模板、识别区、门槛（抛竿键上的鱼钩）
    "bite": "Detect_Took_Bait",              # 咬钩：借这个节点的（鱼标上方的感叹号）
    "line": "Fishing_Entry_LineOut",         # 线在水里（任务开始前就抛出去了，抛竿键上是水花图标）：借这个节点的。写空就不认，走 recover
    "bite_boxes": [],                        # 咬钩的辅助判据：抛竿键外那圈白环 12 点左右的两个小框 [[x, y, 宽, 高], [x, y, 宽, 高]]（fishing_see.py）。不写就只认感叹号
    "rehook_after": 1.0,                     # 提竿按下去这么久判定条还没出来、咬钩的记号（感叹号或白环）还在：再按一下
    "rehook_max": 1,                         # ……最多再按几下。白环约 2.4 秒才缩完，再按一下还来得及
    "spot": "Rec_FishSpot_Name_Ocr",         # 待机画面左上角的海域名用哪个节点认：每个任务认出一次为止（被送回码头以后重认），好知道会钓上哪些鱼。写空就不认，照钓到的鱼推
    "spot_max": 3,                           # ……最多认这么多次，还认不出就算了
    "bag_full": "SellFish_BagFull",          # 背包满了：这个节点的识别认「背包已满」那行字，认到就从它开始跑卖鱼链。写空就不管背包
    "dismiss": [640, 360],                   # 收场时点哪：跳上鱼动画、关收获与升级弹窗。点这里不会抛竿
    "poll": 0.06,                            # 等咬钩、收场时每看一眼之后歇多久（秒）。感叹号只亮不到 1 秒
    "void_after": 1.5,                       # 抛竿键上的鱼钩连着亮这么久：竿没抛出去（刚抛出去时鱼钩也会再亮 0.2–2 秒）
    "hook_lit": 185,                         # 竿没抛出去时抛竿键图标的亮度不到这么多：键是灰的，人站在船中间，按多少下都没用，直接去挪（亮 228 以上，灰 137）
    "bite_wait": 30.0,                       # 等咬钩最多这么久
    "probe_max": 3,                          # 一竿里最多补按几下抛竿键
    "full_looks": 3,                         # 每补按一下之后看几眼有没有「背包已满」（经框架的文字识别，只在补按之后才看）
    "full_gap": 0.35,                        # ……每隔这么久看一眼
    "hook_max": 2,                           # 提竿之后判定条没出来（没提上，线还在水里）：最多再等这么多回咬钩
    "escape_window": 1.0,                    # 判定条没了之后这么久以内自己回到待机：鱼跑了。过了这么久才开始点屏幕，点回待机的算钓上
    "dismiss_gap": 0.4,                      # 收场时每隔这么久点一下
    "dismiss_max": 12,                       # ……最多点这么多下，之后只看不点。钓上的 628 竿里 619 竿点 2–4 下、最多 8 下；认不出的画面不一定是游戏的，别一直点
    "settle_max": 20.0,                      # 收场最多这么久，还回不到待机就算认不出画面
    "line_after": 6.0,                       # 收场过了这么久、抛竿键上却是水花：倒计时走完那一瞬间，最后一击按在了刚变回来的抛竿键上，又抛了一竿
                                             # （2026-12-31 PC 687 条里 2 次，各空等 20 秒、记成认不出画面）。鱼没钓上，线留给下一竿接着等。正常收场最长 4.2 秒
    "sell_back": 4.0,                        # 卖完鱼之后等这么久回到待机
    "sold_by": ["SellFish_Sold", "SellFish_Step2_NoFish"],   # 卖鱼链走过其中一个才算卖了：卖成了，或者店里显示「没有可出售的道具」（包已经清空）。写空就只看回没回到待机
    "ashore": [],                            # 画面认不出来时再拿这几个节点各认一次，认到哪个都算人被送回码头了。写空就不问
    "spots": {},                             # 被送回码头以后，各片海域（鱼表里的编号）走哪个节点回去；没写的、没认出在哪片的，照界面选的去
    "stuck_after": 3,                        # 连着这么多竿没走完（没抛出去、没咬钩、认不出画面、出错）就报 stuck，别再试了
    # 要拐出钓鱼循环时各去哪个节点（见文件头）。某一项写空，那种情形就不拐、照常再钓一竿
    "detour": {"stop": "Fishing_End", "nobite": "Fishing_Round_NoBite", "ashore": "Fishing_Round_Ashore", "stuck": "Fishing_Round_Stuck"},
}
MOVE = ("nobite", "void", "inboard")          # 这几种结局：挪一步再钓（detour 的 nobite）
OUTCOME_NAMES = {"caught": "钓上了", "escaped": "鱼跑了", "sold": "背包满了，卖了一次鱼", "unsold": "背包满了，没卖成", "void": "竿没抛出去", "nobite": "一直没咬钩",
                 "inboard": "站在船中间，抛不了竿", "ashore": "被送回码头了",
                 "lost": "画面认不出来", "error": "出错了", "stuck": "连着几竿走不完，停下"}


class Round:
    """一竿从头到尾。只在 run() 里推进；每一步看画面都是本地读图。"""

    def __init__(self, context, task_id, params):
        self.context, self.task_id, self.params = context, task_id, params
        self.tasker = context.tasker
        self.sess = session(task_id)
        self.cfg = {**ROUND_DEFAULTS, **node_attach(context, ROUND_NODE)}
        self.op_cfg = operator_config(context, params.get("cfg"))
        self.cast_cfg = {**CAST_DEFAULTS, **node_attach(context, CAST_NODE)}
        self.mode = debug_mode(self.sess.settings.get("debug") or params.get("debug"))
        if self.sess.settings.get("reels") == "skill" and self.mode["keep"]:
            self.mode["keep"] = "bad"        # 连着钓几小时用的：要看的鱼有整段录像，普通鱼只留没打对的那几击
        self.watch = bool(params.get("watch", False))
        self.point = [int(v) for v in self.cast_cfg["point"]]
        self.warned = []
        self.errors = []                     # 这一竿出的错（带异常原文）：mfaalog 只进控制台，这里记进留痕那一行的 err
        self.see = Seer(context, self.cfg, self.op_cfg, warn=self.warn)
        self.tag = stamp()
        self.line = {"k": "round", "tag": self.tag, "task": task_id, "at": time.time(), "debug": self.mode["name"], "steps": []}
        self.last_image = None
        self.taps = 0                        # 最近一次等回待机时点了几下屏幕（没点出去的不算）
        self.bite_by = ""                    # 最近一次认到咬钩凭的是什么：mark 感叹号／ring 白环
        self.fish = ""                       # 这一竿是哪种鱼（认不出是空的）
        self.skills = None                   # 它会什么技能（没认准是哪种鱼是 None）
        self.reels = [] if self.mode["reel"] else None       # 这一竿小游戏的录像，一段一份（判定条又冒出来接着打的另算一段）

    # ---- 手脚 ----

    @property
    def controller(self):
        """控制器每次用时现取，不存（为什么见 fishing_io.py 的 MaaIO.controller）。"""
        return self.tasker.controller

    def warn(self, text):
        if text not in self.warned:
            self.warned.append(text)
            mfaalog.warning(f"[Fishing] {text}")

    def oops(self, what, e):
        text = f"{what}: {e!r}"
        self.errors.append(text)
        mfaalog.error(f"[Fishing] {text}")

    def stopping(self):
        return bool(self.tasker.stopping)

    def grab(self):
        job = self.controller.post_screencap().wait()
        image = job.get() if job.succeeded else None
        if image is None or getattr(image, "ndim", 0) != 3:
            return None
        self.last_image = image
        return image

    def tap(self, point):
        return self.controller.post_click(int(point[0]), int(point[1])).wait().succeeded

    def press(self, point):
        """按住再松：抛竿键上的按动（补按、提竿、收线）都用它，按多久与抛竿的轻点相同（Agt_FishCast_Cfg 的 tap_ms）。
        框架默认的点击按得太短，抛竿键不认：12-12 两端实测管路 Click 抛不出竿、补按在待机画面上点了也没抛出去，按住 100 毫秒以上就认。
        判定条是松手那一刻才出来的（用户 12-12），提竿按久一点没有坏处。"""
        x, y = int(point[0]), int(point[1])
        if not self.controller.post_touch_down(x, y).wait().succeeded:
            return False
        try:
            time.sleep(float(self.cast_cfg["tap_ms"]) / 1000.0)
        finally:
            self.controller.post_touch_up().wait()
        return True

    def step(self, name, **more):
        self.line["steps"].append({"s": name, "t": round(time.time() - self.line["at"], 2), **more})

    def stop_reason(self):
        """截止条件到了哪一条（一句话）；都没到返回空。等级、钓鱼币设了又配了读数节点的，先在当前画面上读一遍。"""
        limits = {**STOP_DEFAULTS, **node_attach(self.context, STOP_NODE), **(self.sess.settings.get("stop") or {})}
        image = None
        for by in ("level", "coins"):
            node = limits.get(f"{by}_read")
            if limit_of(limits.get(by)) <= 0 or not node:
                continue
            image = self.grab() if image is None else image
            if image is None:
                break
            try:
                detail = self.context.run_recognition(str(node), image)
            except Exception as e:
                mfaalog.debug(f"[Fishing] 读数节点 {node} 出错: {e!r}")
                continue
            if detail is not None and detail.hit:
                value = parse_number(getattr(detail.best_result, "text", ""))
                if value is not None:
                    self.sess.readings[by] = value
        return stop_reason(self.sess, limits)

    def detour(self, why):
        """下一步不再钓一竿，拐到 why 对应的节点去。返回拐成了没有（没配去处、锚点没设上都算没拐成）。"""
        node = (self.cfg.get("detour") or {}).get(why)
        if not node:
            return False
        try:
            return bool(self.context.set_anchor(DETOUR_ANCHOR, str(node)))
        except Exception as e:
            self.oops(f"锚点 {DETOUR_ANCHOR} 没设上（要去 {node}）", e)
            return False

    # ---- 各段 ----

    def first_look(self):
        """进来时画面在哪一步。返回 "cast"（待机，可以抛）／"bar"（判定条在）／"bite"（正咬钩）／"line"（线在水里，等咬钩就行）／"lost"／"stopped"。"""
        begin = time.perf_counter()
        image = self.grab()
        while image is None and time.perf_counter() - begin < 2.0 and not self.stopping():
            time.sleep(self.cfg["poll"])
            image = self.grab()
        if image is None:
            return "lost"
        if self.see.bar(image):
            return "bar"
        if self.see.has("standby", image):
            return "cast"
        self.bite_by = self.see.bite(image)
        if self.bite_by:
            return "bite"
        if self.see.has("line", image):
            self.step("line")                # 任务开始前竿就抛出去了（抛竿键上是水花图标）：不点屏幕，直接等咬钩
            return "line"
        self.step("recover")                 # 都不是：上一竿的弹窗没关完之类。点着屏幕等它回到认得的画面
        seen = self.until_standby(tapping_from=0.0, also_bite=True)
        return "cast" if seen == "standby" else seen

    def cast(self):
        """抛一竿。返回抛竿的记录；抛竿键按不下去返回 None。"""
        shots = [] if self.mode["cast"] else None
        info = cast_once(self.tasker, self.cast_cfg, self.sess.settings.get("level"), shots)
        if info is None:
            self.warn(NO_PRESS)
            return None
        note = cast_note(info)
        if note:
            mfaalog.info(f"[Fishing] {note}")
        for i, shot in enumerate(shots or []):
            save_png(shot, f"cast_{self.tag}_{i:02d}.png")
        write_trail([info])
        self.step("cast", want=info["want"], held=info["held"], **{key: True for key in ("dead", "unseen") if info.get(key)})
        return info

    def wait_bite(self, pressed, check_full, lit=True):
        """抛竿键按下之后（或认到线在水里之后，lit=False）一直看到出结果：
          bite／bar  咬钩了／判定条已经在了。感叹号一眼就算；只凭白环的要连着两眼都在（头一眼先记下）
          void       抛竿键上的鱼钩连着亮了 void_after 秒：竿没抛出去，或者线没了（整点切昼夜的转场会把线收掉）
          full       补按之后认到「背包已满」（check_full 时才看）
          nobite     等了 bite_wait 秒没咬钩
          stopped    用户停止"""
        cfg = self.cfg
        hook_since, looks = (pressed if lit else None), 0   # 按下那一刻鱼钩是亮着的；线本来就在水里时不是
        ring = None                                         # 白环头一眼：(几时看到的, 抛竿键那一块的图)。下一眼还在才算咬钩
        while not self.stopping():
            image = self.grab()
            now = time.perf_counter()
            if image is not None:
                if self.see.bar(image):
                    return "bar"
                by = self.see.bite(image)
                if by == "ring" and ring is None:
                    # 白环头一眼先不算：抛竿后一秒多有一道只亮一帧的青色反光扫过抛竿键左上，正好凑出「左段白、右段不白」
                    # （2026-12-16 PC：5 竿因此提了空竿，蓄满的线被收回，再补按出去的是轻点）。真白环两秒多才缩完，歇一下再看还在。
                    ring, by = (now, cast_crop(image, self.cast_cfg).copy()), ""
                elif ring is not None:
                    if self.mode["samples"]:                 # 留一张头一眼的图：成了的记 ring，一闪就没的记 glint
                        save_png(ring[1], f"{self.tag}_{'ring' if by else 'glint'}.png")
                    if not by:
                        self.step("glint", seen=round(now - ring[0], 2))
                    ring = None
                if by:
                    self.bite_by = by
                    return "bite"
                if self.see.has("standby", image):
                    hook_since = now if hook_since is None else hook_since
                    if check_full and looks < cfg["full_looks"] and now - pressed >= cfg["full_gap"] * (looks + 1):
                        looks += 1
                        if self.bag_full(image):
                            return "full"
                    if now - hook_since >= cfg["void_after"]:
                        return "void"
                else:
                    hook_since = None
            if now - pressed >= cfg["bite_wait"]:
                return "nobite"
            time.sleep(cfg["poll"])
        return "stopped"

    def inboard(self):
        """竿没抛出去之后看一眼：抛竿键是不是灰的（人站在船中间，够不着船边）。
        只在这里看、不在每竿开头看：这时抛竿键已经连着亮了一阵，收场后界面淡入的那段暗不会被当成灰。"""
        image = self.grab()
        level = None if image is None else self.see.hook_level(image)
        if level is None or level >= self.cfg["hook_lit"]:
            return False
        self.step("inboard", level=round(level))
        if self.mode["samples"]:
            save_png(cast_crop(image, self.cast_cfg), f"{self.tag}_inboard.png")
        return True

    def know_spot(self):
        """进了海域还没认出是哪片的话，在这张待机图上认一次左上角的名字。认一次约 0.1 秒，认出一次就不再认，被送回码头以后才重认。"""
        node, sess = self.cfg.get("spot"), self.sess
        if not node or sess.spot_read or sess.spot_looks >= self.cfg["spot_max"] or self.last_image is None:
            return
        sess.spot_looks += 1
        try:
            detail = self.context.run_recognition(node, self.last_image)
            text = "".join(getattr(one, "text", "") for one in (getattr(detail, "all_results", None) or []))
            spot, name = parse_spot(text, table()["maps"])
        except Exception as e:
            mfaalog.debug(f"[Fishing] 认海域名出错: {e!r}")
            return
        self.line["spot"] = {"map": spot, "text": text}
        if spot:
            sess.spot, sess.spot_read = spot, True
            mfaalog.info(f"[Fishing] 在{name}钓")
        elif sess.spot_looks >= self.cfg["spot_max"]:
            mfaalog.debug(f"[Fishing] 左上角的海域名认不出来（最后认到 {text!r}），{'还当在原来那片' if sess.spot else '照钓到的鱼推'}")

    def bag_full(self, image):
        """这一帧上有没有「背包已满」那行字。用的是卖鱼组件入口节点自己的识别（文字识别，经框架）。"""
        node = self.cfg.get("bag_full")
        if not node:
            return False
        try:
            detail = self.context.run_recognition(node, image)
        except Exception as e:
            mfaalog.debug(f"[Fishing] 认背包满出错: {e!r}")
            return False
        return bool(detail is not None and detail.hit)

    def sell(self):
        """背包满了：从卖鱼组件的入口节点开始跑一遍卖鱼链。入口的识别刚在本地帧上认到过（那行字只留一两秒，等框架再认一遍可能已经没了），
        所以这一遍让它直接放行。丢点击、画面慢都由卖鱼链自己重来（SellFish_Hub，有次数上限），这里只看结果：
        走过 sold_by 里任何一个、又回到待机的算 sold；回到了待机、却一个都没走过的算 unsold（店没进去、剩下的鱼都锁着），和没走完的竿一起数，
        连着几回就停（2026-12-31 PC 窗口中途缩小，店一直没进去，每回都记成卖了，空转 59 竿）；回不到待机算 lost。"""
        node = self.cfg["bag_full"]
        try:
            detail = self.context.run_task(node, {node: {"recognition": "DirectHit"}})
        except Exception as e:
            self.oops("卖鱼链出错", e)
            detail = None
        names = [n.name for n in (getattr(detail, "nodes", None) or []) if getattr(n, "name", "")]
        self.step("sell", nodes=names)
        if self.until_standby(tapping_from=None, limit=self.cfg["sell_back"]) != "standby":
            self.warn(f"卖鱼链走完没回到待机（走过的节点：{names}）")
            return "lost"
        sold_by = self.cfg["sold_by"]
        sold_by = [sold_by] if isinstance(sold_by, str) and sold_by else sold_by
        if sold_by and not any(one in names for one in sold_by):
            self.warn(f"背包满了，却没卖成（走过的节点：{names}）")
            return "unsold"
        return "sold"

    def ashore(self):
        """画面认不出来时再问一句：人是不是被送回码头了。在一片海域待满 6 小时，游戏就把人送回码头、弹一句提示，这一竿没有收场
        （2026-12-31 PC：连着三竿认不出画面，停了）。经框架各认一次（文字识别），只在认不出画面时才问。"""
        for node in self.cfg["ashore"] if self.last_image is not None else []:
            try:
                detail = self.context.run_recognition(str(node), self.last_image)
            except Exception as e:
                mfaalog.debug(f"[Fishing] 认码头出错（{node}）: {e!r}")
                continue
            if detail is not None and detail.hit:
                self.step("ashore", by=node)
                return True
        return False

    def way_back(self):
        """从码头该回哪片海域：锚点 BACK_ANCHOR 指到原来那片的进场节点。没认出在哪片、那片没配的清空，照界面选的去。
        进去以后再认一次海域名：浅岸、寒霜海峡一直没点中会照默认的启航，去的不一定是原来那片。认不出来就还当在原来那片。"""
        node = str((self.cfg["spots"] or {}).get(str(self.sess.spot), ""))
        self.sess.spot_read, self.sess.spot_looks = False, 0
        try:
            if not self.context.set_anchor(BACK_ANCHOR, node):
                self.oops(f"锚点 {BACK_ANCHOR} 没设上（要去 {node}）", None)
        except Exception as e:
            self.oops(f"锚点 {BACK_ANCHOR} 没设上（要去 {node}）", e)

    def reel_in(self):
        """一直没咬钩：按一下抛竿键把线收回来，回到待机。"""
        self.press(self.point)
        self.step("reel")
        self.until_standby(tapping_from=None, limit=3.0)

    def hook(self):
        """提竿：按一下抛竿键。按下去 rehook_after 秒判定条还没出来、咬钩的记号（感叹号或白环，和等咬钩同一个判据）还在，
        就再按，最多再按 rehook_max 下（用户 12-12：白环条件复用）。白环约 2.4 秒才缩完，感叹号只亮 0.85 秒。
        返回 bar（判定条出来了）／gone（记号没了：多半提上了、判定条还在路上，也可能鱼走了，交给小游戏去等）／stopped。
        留痕的 hook 一步记 by（凭什么认的咬钩）、bar 或 gone（按下后多久），再按的那几下记 rehook。"""
        cfg = self.cfg
        for n in range(1 + max(0, int(cfg["rehook_max"]))):
            self.press(self.point)
            pressed = time.perf_counter()
            self.step("hook" if n == 0 else "rehook", by=self.bite_by)
            while not self.stopping():
                image = self.grab()
                now = time.perf_counter()
                if image is not None:
                    if self.see.bar(image):
                        self.line["steps"][-1]["bar"] = round(now - pressed, 2)
                        return "bar"
                    by = self.see.bite(image)
                    if not by:
                        self.line["steps"][-1]["gone"] = round(now - pressed, 2)
                        return "gone"
                    self.bite_by = by
                if now - pressed >= cfg["rehook_after"]:
                    break
                time.sleep(cfg["poll"])
            else:
                return "stopped"
        self.line["steps"][-1]["still"] = True      # 按满了记号还在：交给小游戏去等判定条，等不到就接着等下一回咬钩
        return "gone"

    def play(self, resumed, hooked=False):
        out = play_fish(self.context, self.task_id, self.mode, self.params.get("cfg"), resumed=resumed, watch=self.watch, reels=self.reels,
                        here=self.sess.spot, hooked=hooked)
        result = out["result"]
        if out.get("err") and out["err"] not in self.errors:
            self.errors.append(out["err"])   # 判定条还在会回去接着打，同样的错只记一次
        self.fish = out.get("species") or self.fish
        self.skills = self.skills if out.get("skills") is None else out["skills"]
        self.step("play", result=result, **({"resumed": True} if resumed else {}))
        return result

    def keep_reels(self, outcome):
        """这一竿走完了（多半已经回到待机），定录像留不留：带冰冻的、盲打过的、没钓上的留，普通钓上的丢掉。
        没钓上的一律留，防的是冰冻压根没认出来——那正是最要查的一种。压缩写盘要几秒，所以放在这里、不放在小游戏里。
        这次任务登记了 reels=skill 的换一种留法（为什么见 fishing_io.py）：会技能的、没认准是哪种鱼的、没打完的、没钓上的。
        登记了 reels_each 的，每种理由留够这么多条鱼就不再留；一条鱼占着几种，有一种没留够就还留。"""
        reels, self.reels = [r for r in self.reels or [] if r["frames"] and r["result"] != "no_bar"], None
        lost = ["没钓上"] if outcome not in ("caught", "stopped") else []
        why = [text for text, hit in (("冰冻", any("freeze" in r["units"] for r in reels)), ("盲打", any(r["blind"] for r in reels))) if hit] + lost
        if self.sess.settings.get("reels") == "skill":
            why = ["没认准是哪种鱼"] if self.skills is None else [SKILL_NAMES.get(s, s) for s in self.skills]
            why += (["没打完"] if any(r["result"] != "ended" for r in reels) else []) + lost
        if not why or not reels:
            return
        each, kept = int(limit_of(self.sess.settings.get("reels_each"))), self.sess.reels
        if each and all(kept.get(text, 0) >= each for text in why):
            self.step("reel", why=why, full=True)
            return
        saved = [(reel, name) for reel, name in ((reel, save_reel(reel)) for reel in reels) if name]
        if not saved:
            return                               # 一段都没存成（save_reel 已经报过）：不占名额
        for text in why:
            kept[text] = kept.get(text, 0) + 1
        said = "、".join(f"{text} {kept[text]}/{each}" if each else text for text in why)
        for reel, name in saved:
            count, cut = len(reel["frames"]), reel["cut"]
            self.step("reel", file=name, frames=count, why=why, **({"cut": cut} if cut else {}))
            mfaalog.info(f"[Fishing] {'画面只留下前面一段' if cut else '整段画面留下了'}（{said}）：{count} 帧，{name}"
                         + (f"；录满了，后面 {cut} 帧没录" if cut else ""))

    def until_standby(self, tapping_from, limit=None, also_bite=False, line_after=None):
        """看到回到待机为止。tapping_from：过了这么多秒还没回来就开始点屏幕（None 是只看不点）。
        line_after：过了这么多秒，抛竿键上是水花（线在水里）也算有了着落。
        返回 "standby"／"bar"（判定条又在了）／"bite"／"line"／"lost"（到时限还没回来）／"stopped"；self.taps 是点了几下。"""
        cfg = self.cfg
        limit = cfg["settle_max"] if limit is None else limit
        begin, last_tap, tries, self.taps = time.perf_counter(), None, 0, 0
        while not self.stopping():
            image = self.grab()
            now = time.perf_counter()
            if image is not None:
                if self.see.bar(image):
                    return "bar"
                if self.see.has("standby", image):
                    return "standby"
                if also_bite:
                    self.bite_by = self.see.bite(image)
                    if self.bite_by:
                        return "bite"
                if line_after is not None and now - begin >= line_after and self.see.has("line", image):
                    return "line"
            if now - begin >= limit:
                return "lost"
            due = last_tap is None or now - last_tap >= cfg["dismiss_gap"]
            # 取不到图时不点：settle 凭点没点过分钓上和跑了，鱼跑了又正好取不到图的话，瞎点一下就成了钓上
            if image is not None and tapping_from is not None and now - begin >= tapping_from and due and tries < cfg["dismiss_max"]:
                tries += 1
                self.taps += bool(self.tap(cfg["dismiss"]))
                last_tap = time.perf_counter()
            time.sleep(cfg["poll"])
        return "stopped"

    def settle(self):
        """判定条没了之后：escape_window 秒内自己回到待机的是鱼跑了；过了才开始点屏幕、点回待机的是钓上了。
        判定条又冒出来（操作器提前返回了）就回去接着打；同一条鱼回去太多次，操作器自己会放弃，这里就干等它消失。"""
        begin = time.perf_counter()
        while True:
            seen = self.until_standby(tapping_from=self.cfg["escape_window"], line_after=self.cfg["line_after"])
            if seen == "bar":
                if self.play(resumed=True) == "stopped":
                    return "stopped"
                if time.perf_counter() - begin >= 3 * self.cfg["settle_max"]:
                    seen = "lost"
                else:
                    time.sleep(self.cfg["poll"])
                    continue
            self.step("settle", seen=seen, taps=self.taps, seconds=round(time.perf_counter() - begin, 2))
            if seen == "standby":
                return "caught" if self.taps > 0 else "escaped"
            return "escaped" if seen == "line" else seen                      # 其余是 lost／stopped

    def run(self):
        seen = self.first_look()
        if seen in ("lost", "stopped"):
            return seen
        probes = hooks = 0
        if seen == "cast":
            self.know_spot()
            info = self.cast()
            if info is None:
                return "void"
            seen = "void" if info.get("dead") else self.wait_bite(time.perf_counter(), False)
        elif seen == "line":
            seen = self.wait_bite(time.perf_counter(), False, lit=False)
        while True:
            if seen == "void":
                if self.inboard():
                    return "inboard"         # 不补按了：交回管路去挪
                if probes >= self.cfg["probe_max"]:
                    return "void"
                probes += 1                  # 补按一下（轻点）：没满的话这一下就是正常抛竿；满了会再弹一行「背包已满」
                self.press(self.point)
                self.step("probe", n=probes)
                seen = self.wait_bite(time.perf_counter(), True)
            elif seen == "full":
                return self.sell()
            elif seen == "nobite":
                self.reel_in()
                return "nobite"
            elif seen == "stopped":
                return "stopped"
            else:                            # bite／bar
                if seen == "bite" and self.hook() == "stopped":
                    return "stopped"
                result = self.play(resumed=False, hooked=seen == "bite")     # bar 是一看就已经在了，不知道打到第几回合
                if result == "stopped":
                    return "stopped"
                if result == "no_bar" and hooks < self.cfg["hook_max"]:
                    hooks += 1               # 判定条没出来：没提上，线多半还在水里，接着等咬钩
                    seen = self.wait_bite(time.perf_counter(), False)
                    continue
                return self.settle()


@AgentServer.custom_action("FishingRound")
class FishingRoundAction(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            params = params_of(argv)
        except Exception as e:
            mfaalog.error(f"[Fishing] FishingRound 的参数读不了: {e!r}")
            params = {}
        task_id = task_id_of(argv)
        enter_task(task_id)
        sess = session(task_id)
        if isinstance(params.get("set"), dict):
            sess.settings.update(params["set"])
            mfaalog.info(f"[Fishing] 这次任务的设定：{sess.settings}")
            if params["set"].get("folder"):
                try:
                    mfaalog.info(f"[Fishing] 这次任务的资料放在 {open_folder(context, task_id, params['set']['folder'], sess.settings)}")
                except Exception as e:
                    mfaalog.error(f"[Fishing] 资料文件夹没建成: {e!r}")
                    return False                     # 就是来收资料的：放不下就别钓了
            return True
        one, stuck_after, errors = None, ROUND_DEFAULTS["stuck_after"], []
        try:
            one = Round(context, task_id, params)
            stuck_after, errors = one.cfg["stuck_after"], one.errors
            reason = one.stop_reason()               # 开钓前先问一遍：已经到了就不抛这一竿
            if reason:
                mfaalog.info(f"[Fishing] 截止：{reason}")
                return one.detour("stop")            # 拐不出去就让动作失败：宁可停在这里，也不要空转
            outcome = one.run()
            if outcome == "lost" and one.ashore():
                outcome = "ashore"
        except Exception as e:
            errors.append(f"这一竿出错: {e!r}")
            mfaalog.error(f"[Fishing] {errors[-1]}")
            outcome = "error"
        if one is not None:
            one.keep_reels(outcome)
        if outcome == "stopped":
            return False
        if one is not None and outcome in ("lost", "ashore") and one.mode["samples"] and one.last_image is not None:
            save_png(one.last_image, f"{one.tag}_{outcome}.png")     # 认不出的画面留一张整帧
        told = sess.note(outcome, stuck_after)
        mfaalog.info(f"[Fishing] 第 {sess.rounds} 竿：{OUTCOME_NAMES.get(outcome, outcome)}{' ' + one.fish if one is not None and one.fish and outcome in ('caught', 'escaped') else ''}"
                     + (f"；{OUTCOME_NAMES['stuck']}" if told == "stuck" else "")
                     + f"（累计钓上 {sess.caught}、跑了 {sess.escaped}）")
        route = "stuck" if told == "stuck" else "nobite" if outcome in MOVE else "ashore" if outcome == "ashore" else ""
        if one is not None:
            try:
                reason = one.stop_reason() if outcome in DONE else ""    # 钓完（或卖完）再问一遍
            except Exception as e:
                one.oops("问截止条件出错", e)
                reason = ""
            if reason and not route:
                mfaalog.info(f"[Fishing] 截止：{reason}")
                route = "stop"
            if route == "ashore":
                one.way_back()
            turned = one.detour(route) if route else True
            write_trail([{**one.line, "outcome": outcome, "told": told, "route": route,
                          "caught": sess.caught, "escaped": sess.escaped, "sold": sess.sold,
                          **({"err": errors} if errors else {}), **({"warn": one.warned} if one.warned else {})}])
            if route in ("stop", "stuck") and not turned:
                mfaalog.error(f"[Fishing] 该停了（{route}）却拐不出钓鱼循环，就地结束")
                return False
        else:                                # 一竿还没摆起来就出错了：留痕里也记一行，带上原文
            write_trail([{"k": "round", "task": task_id, "at": time.time(), "outcome": outcome, "told": told, "err": errors}])
            if told == "stuck":
                return False
        return True


@AgentServer.custom_action("FishingCast")
class FishingCastAction(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            params = params_of(argv)
            enter_task(task_id_of(argv))
            sess = session(task_id_of(argv))
            if isinstance(params.get("set"), dict):
                sess.settings.update(params["set"])
                mfaalog.info(f"[Fishing] 这次任务的设定：{sess.settings}")
                return True
            cfg = {**CAST_DEFAULTS, **node_attach(context, CAST_NODE), **({"max_ms": params["max_ms"]} if "max_ms" in params else {})}
            shots, tag = ([] if params.get("keep") else None), stamp()
            info = cast_once(context.tasker, cfg, params.get("level", sess.settings.get("level")), shots)
            if info is None:
                mfaalog.info(f"[Fishing] {NO_PRESS}")
                return False
            note = cast_note(info)
            if note:
                mfaalog.info(f"[Fishing] {note}")
            for i, shot in enumerate(shots or []):
                save_png(shot, f"cast_{tag}_{i:02d}.png")
            write_trail([info])
            return not context.tasker.stopping
        except Exception as e:
            mfaalog.error(f"[Fishing] 抛竿出错: {e!r}")
            return False


@AgentServer.custom_action("FishingReport")
class FishingReportAction(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            task_id = task_id_of(argv)
            mfaalog.info(f"[Fishing] 钓鱼结束：{session(task_id).summary()}")
            note, hint = health_note(task_id)        # 小游戏打得怎样：整个任务合起来报一句，不逐条鱼报
            if note:
                mfaalog.info(f"[Fishing] {note}")
            if hint:
                mfaalog.warning(f"[Fishing] {hint}")
        except Exception as e:
            mfaalog.error(f"[Fishing] 报数出错: {e!r}")
        return True
