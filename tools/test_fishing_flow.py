"""钓鱼一竿的流程（agent/fishing/ 的 fishing_round_act、fishing_see、fishing_session）的离线测试。

Run: python -B -m unittest tools.test_fishing_flow -v
不用 Maa、设备和网络：maa 用桩顶替；画面来自下面的 Boat——船上的一竿从待机到收场，判定条那一段交给 tools/fishing_sim.py。
待机的鱼钩、咬钩的感叹号用的是仓库里的真模板图（base/image），识别区与门槛照 base 节点的写法。
验的是：一竿各种结局走不走得通、交回管路时账记得对不对、该拐出钓鱼循环时锚点指得对不对、等咬钩与收场是不是真的没经框架识别、本地算的模板分数对不对。
"""

import json
from pathlib import Path
import re
import sys
import tempfile
import types
import unittest

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "tools"))
import fishing_sim as sim  # noqa: E402
from test_fishing_play import AgentTasker, Job, load_fishing  # noqa: E402

IMAGES = ROOT / "assets/resource/base/image"
HOOK_AT, BANG_AT = (1090, 520), (630, 190)       # 鱼钩、感叹号贴在哪（各自的识别区里）
CAST, CENTER = (1130, 570), (640, 360)
RING = (1135, 570, 87.5)                         # 咬钩白环（安卓 12-12 量的）
BOXES = [[1125, 481, 9, 4], [1137, 481, 9, 4]]   # 认白环看的两个小框：12 点左、右各一个，横跨环线（用户 12-12 的原设计，base 节点里也是这两个）
RING_SECONDS = 2.4                               # 白环从满圈缩完要多久
NODES = {                                        # get_node_data 给的就是这种嵌套（2026-12-11 拿真框架加载 base 包读过）
    "Fishing_Already_Setsail": {"recognition": {"type": "TemplateMatch", "param": {
        "roi": [1057, 483, 162, 175], "roi_offset": [0, 0, 0, 0], "template": ["Fishhook.png"], "threshold": [0.7], "green_mask": True, "method": 5}}},
    "Detect_Took_Bait": {"recognition": {"type": "TemplateMatch", "param": {
        "roi": [612, 163, 54, 116], "roi_offset": [0, 0, 0, 0], "template": ["Fishing_took_bait_GE.png"], "threshold": [0.6], "green_mask": True, "method": 5}}},
    "Fishing_Entry_LineOut": {"recognition": {"type": "TemplateMatch", "param": {
        "roi": [1057, 483, 162, 175], "roi_offset": [0, 0, 0, 0], "template": ["Fish/LineOut.png"], "threshold": [0.7], "green_mask": True, "method": 5}}},
}
SPLASH_AT = (1095, 525)                          # 线在水里时抛竿键上的水花图标贴在哪


def pipeline(pack):
    return json.loads((ROOT / f"assets/resource/{pack}/pipeline/Fishing.json").read_text(encoding="utf-8"))


def interface():
    """界面定义的主文件（钓鱼的任务和选项都在里面）；里头有跨行的字符串，要放宽了读。"""
    return json.loads((ROOT / "assets/interface.json").read_text(encoding="utf-8"), strict=False)


def template(name):
    """模板图（BGR）与它不是绿幕的像素。"""
    bgr = np.array(Image.open(IMAGES / name).convert("RGB"))[..., ::-1]
    used = ~((bgr[..., 0] == 0) & (bgr[..., 1] == 255) & (bgr[..., 2] == 0))
    return bgr, used


def paste(frame, at, name):
    bgr, used = template(name)
    x, y = at
    frame[y:y + bgr.shape[0], x:x + bgr.shape[1]][used] = bgr[used]


def paint_ring(frame, left, ring=RING):
    """咬钩白环：还剩 left 成（1 是满圈），从 12 点往逆时针方向那一段还在（游戏里是从 12 点顺时针往回缩）。"""
    cx, cy, r = ring
    for a in np.arange(270.0 - 360.0 * left, 270.0 + 0.25, 0.25):
        for rr in (r - 1.5, r - 0.5, r + 0.5, r + 1.5):
            frame[int(round(cy + rr * np.sin(np.radians(a)))), int(round(cx + rr * np.cos(np.radians(a))))] = 255


class Boat:
    """船上的一竿：standby 待机 → line 线在水里 → bite 咬钩 → bar 判定条（fishing_sim 的一条鱼）→ popup 收获弹窗 → standby。
    时钟是虚拟的：取一帧、点一下、睡一会儿都往前走。"""

    def __init__(self, rng, hp=1, seconds=15.0, bite_after=2.0, popup_taps=2, swallow=0, full=False, bites=True, start="standby",
                 mark=True, ring=False, bite_for=0.88, glint=None, inboard=0, freeze=None, mark_stays=False, slip=False):
        self.rng, self.hp, self.seconds = rng, hp, seconds
        self.bite_after, self.popup_taps, self.swallow, self.full, self.bites = bite_after, popup_taps, swallow, full, bites
        self.mark, self.ring = mark, ring    # 咬钩时画不画感叹号、白环
        self.bite_for = bite_for             # 一次咬钩能提竿的时长（感叹号亮 0.88 秒；白环约 2.4 秒）
        self.glint = list(glint) if glint else None      # [线出去后几秒, 几帧]：那时起连着几帧，抛竿键左上有一道反光凑出白环的样子
        self.inboard = inboard               # 人离船边还有几步（0 是就在船边）：不在船边时抛竿键是灰的，按了抛不出去
        self.freeze = freeze                 # 鱼带冰冻：同 fishing_sim.Game 的 freeze
        self.mark_stays = mark_stays         # 夜里：提竿之后感叹号一直亮到判定条出来
        self.slip = slip                     # 鱼跑掉的那一瞬间，最后一击正好按在刚变回来的抛竿键上：又抛了一竿
        self.t, self.state = 0.0, start
        self.t_line = self.t_bite = 0.0
        self.popup_left = popup_taps
        self.toast_until = -1.0              # 「背包已满」那行字亮到几时
        self.game, self.fish = None, []      # 这一竿的鱼；所有鱼的结局
        self.clicks = []
        self.base = rng.integers(30, 90, size=(720, 1280, 3), dtype=np.uint8)

    def tick(self):
        if self.state == "line" and self.bites and self.t >= self.t_line + self.bite_after:
            self.state, self.t_bite = "bite", self.t
        elif self.state == "bite" and self.t >= self.t_bite + self.bite_for:
            self.state, self.t_line = "line", self.t                 # 没提竿：感叹号没了，线还在水里
        elif self.state == "bar":
            self.game.advance(self.t)
            if self.game.gone is not None and self.t >= self.game.gone:
                self.fish.append(self.game.result)
                self.state, self.popup_left = ("popup" if self.game.result == "caught" else "standby"), self.popup_taps
                if self.slip and self.state == "standby":
                    self.state, self.t_line = "line", self.t

    def step(self, seconds):
        self.t += seconds
        self.tick()

    def frame(self):
        frame = self.base.copy()
        if self.state == "bar":
            sim.paint(frame, self.game.look(self.t))
            if self.mark_stays and self.t < self.game.t_bar:
                paste(frame, BANG_AT, "Fishing_took_bait_GE.png")
        elif self.state == "standby":
            paste(frame, HOOK_AT, "Fishhook.png")
            if self.inboard > 0:                                     # 灰键：图案不变，亮度六成（2026-12-26 实测 231 → 137）
                key = frame[HOOK_AT[1]:HOOK_AT[1] + 95, HOOK_AT[0]:HOOK_AT[0] + 91]
                key[:] = (key * 0.595).astype(np.uint8)
        elif self.state == "line":
            paste(frame, SPLASH_AT, "Fish/LineOut.png")
            if self.glint and self.glint[1] > 0 and self.t >= self.t_line + self.glint[0]:
                self.glint[1] -= 1
                paint_ring(frame, 0.7)
        elif self.state == "bite":
            paste(frame, SPLASH_AT, "Fish/LineOut.png")
            if self.mark:
                paste(frame, BANG_AT, "Fishing_took_bait_GE.png")
            if self.ring:
                paint_ring(frame, max(0.0, 1.0 - (self.t - self.t_bite) / RING_SECONDS))
        return frame

    def press_cast(self):
        if self.state == "standby":
            if self.inboard > 0:
                pass                                                 # 弹「当前位置无法抛竿」，竿没出去
            elif self.full:
                self.toast_until = self.t + 1.5                      # 背包满：抛不出去，弹一行字
            elif self.swallow > 0:
                self.swallow -= 1                                    # 这一下被吞了（转场）
            else:
                self.state, self.t_line = "line", self.t
        elif self.state == "bite":
            self.state = "bar"
            self.game = sim.Game(self.rng, t_bar=self.t + 0.3, hp=self.hp, seconds=self.seconds, rounds=None, freeze=self.freeze)
        elif self.state == "bar":
            self.game.click(self.t)
        elif self.state == "line":
            self.state = "standby"                                   # 没咬钩时按抛竿键：收线

    def click(self, x, y):
        self.tick()
        self.clicks.append((x, y))
        if (x, y) == CAST:
            self.press_cast()
        elif self.state == "popup":
            self.popup_left -= 1
            if self.popup_left <= 0:
                self.state = "standby"


class BoatController:
    info = {"stub": True}

    def __init__(self, boat):
        self.boat = boat

    def post_screencap(self):
        self.boat.step(0.03)
        return Job(self.boat.frame())

    def post_click(self, x, y):
        self.boat.click(x, y)
        self.boat.step(0.05)
        return Job(None)

    def post_touch_down(self, x, y):
        self.boat.click(x, y)
        return Job(None)

    def post_touch_up(self):
        return Job(None)


class BoatClock:
    def __init__(self):
        self.boat = None

    def perf_counter(self):
        return self.boat.t

    def monotonic(self):
        return self.boat.t

    def sleep(self, seconds):
        self.boat.step(max(0.0, seconds))

    def time(self):
        return 1765000000.0 + self.boat.t

    def strftime(self, fmt):
        return f"t{int(self.boat.t * 1000):07d}"


class FlowCase(unittest.TestCase):
    def setUp(self):
        self.said = []
        self.log = types.SimpleNamespace(info=self.said.append, warning=self.said.append, error=self.fail, debug=lambda m: None)
        self.mods = load_fishing(self.log)
        self.io, self.rounds, self.sessions, self.see = (self.mods[n] for n in ("io", "round_act", "session", "see"))
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.io.DEBUG_DIR = Path(self.dir.name)
        self.io.KEEP_DIR = Path(self.dir.name) / "fishing_operator"
        self.clock = BoatClock()
        for module in self.mods.values():
            if hasattr(module, "time"):
                module.time = self.clock
        self.rng = np.random.default_rng(5)
        self.attach = {}
        self.sold = ("SellFish_Start", "SellFish_ActionButt_Ck", "SellFish_Sold", "SellFish_End", "SellFish_Left")       # 卖鱼链走过哪些节点

    def world(self, **boat_args):
        """摆好一条船，返回 (context, boat)。"""
        boat = Boat(self.rng, **boat_args)
        self.clock.boat = boat
        self.recognized, self.tasks, self.anchors = [], [], []
        self.texts = {}                                              # 读数节点认到的字

        self.hp = getattr(self, "hp", "")                            # 开局的距离认成什么字；一条鱼只认一次，不算在 recognized 里
        self.spot, self.spot_looks = getattr(self, "spot", ""), 0    # 待机画面左上角认成什么字、认了几次；也不算在 recognized 里

        def recognize(name, image, pipeline_override=None):
            if name == "Rec_FishMinigame_Hp_Ocr":
                return types.SimpleNamespace(hit=bool(self.hp), all_results=[types.SimpleNamespace(text=self.hp)])
            if name == "Rec_FishSpot_Name_Ocr":
                self.spot_looks += 1
                return types.SimpleNamespace(hit=bool(self.spot), all_results=[types.SimpleNamespace(text=one) for one in self.spot.split()])
            self.recognized.append(name)
            if name == "SellFish_BagFull":
                return types.SimpleNamespace(hit=boat.toast_until > boat.t, best_result=None)
            return types.SimpleNamespace(hit=name in self.texts, best_result=types.SimpleNamespace(text=self.texts.get(name)))

        def run_task(entry, pipeline_override=None):
            self.tasks.append((entry, pipeline_override))
            boat.full = not {"SellFish_Sold", "SellFish_Step2_NoFish"} & set(self.sold)      # 卖完了
            boat.step(6.0)
            return types.SimpleNamespace(nodes=[types.SimpleNamespace(name=n) for n in (entry, *self.sold)])

        tasker = AgentTasker(BoatController(boat))
        def set_anchor(name, node):
            self.anchors.append((name, node))
            return True

        context = types.SimpleNamespace(tasker=tasker, get_node_object=lambda name: types.SimpleNamespace(attach=self.attach.get(name, {})),
                                        get_node_data=lambda name: NODES.get(name), run_recognition=recognize, run_task=run_task,
                                        set_anchor=set_anchor)
        return context, boat

    def argv(self, task_id=7, **params):
        return types.SimpleNamespace(custom_action_param=json.dumps(params), task_detail=types.SimpleNamespace(task_id=task_id))

    def round(self, context, task_id=7, **params):
        return self.rounds.FishingRoundAction().run(context, self.argv(task_id=task_id, **params))

    def trail(self, kind=None):
        path = self.io.DEBUG_DIR / self.io.TRAIL_NAME
        lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []
        return [line for line in lines if kind is None or line["k"] == kind]

    def account(self):
        return self.sessions.session(7)


class RoundTests(FlowCase):
    def test_a_round_catches_a_fish_and_hands_back_at_standby(self):
        context, boat = self.world()
        self.assertTrue(self.round(context))
        self.assertEqual((boat.state, boat.fish), ("standby", ["caught"]))
        account = self.account()
        self.assertEqual((account.last, account.caught, account.escaped, account.rounds), ("caught", 1, 0, 1))
        self.assertEqual(boat.clicks[0], CAST)                                   # 头一下是抛竿
        self.assertEqual(boat.clicks.count(CENTER), boat.popup_taps)             # 收场点到弹窗关掉为止，回到待机就不再点
        self.assertEqual(self.recognized, [])                                    # 等咬钩、收场都没经框架识别：调试模式下不出图
        self.assertEqual((self.tasks, self.anchors), ([], []))                   # 平常不设锚点：管路照静态的 next 再钓一竿
        line = self.trail("round")[-1]
        self.assertEqual((line["outcome"], line["told"], line["route"], line["caught"]), ("caught", "caught", "", 1))
        self.assertEqual([s["s"] for s in line["steps"]], ["cast", "hook", "play", "settle"])
        self.assertEqual(self.trail("cast")[-1]["want"], 0.0)                    # 没登记力度：轻点

    def test_the_species_is_told_with_the_round(self):
        """认出是哪种鱼：稀有的当场报一句，收竿那句和留痕都带鱼名；认不出就和原来一样。"""
        self.hp = "1180CM"
        context, boat = self.world()
        self.round(context)
        self.assertTrue(any("这条是" in text and "1180CM" in text for text in self.said))
        self.assertTrue(any("钓上了 " in text and "1180CM" in text for text in self.said), self.said)
        self.assertEqual([line["hp"] for line in self.trail("end")], [1180])
        self.said.clear()
        self.hp = "？？"
        self.round(context)
        self.assertFalse(any("CM" in text for text in self.said))

    def test_the_sea_is_read_once_at_standby_and_names_the_first_fish(self):
        """左上角的海域名：头一次待机时认，认出来就不再认；头一条鱼就报得出名字。"""
        self.spot, self.hp = "冰霜海峽 變更", "580CM"
        context, _ = self.world(hp=3)
        self.assertTrue(self.round(context))
        self.assertIn("[Fishing] 在寒霜海峡钓", self.said)
        self.assertTrue(any("钓上了 柳叶鱼／北太平洋海星（580CM）" in text for text in self.said), self.said)
        self.assertEqual((self.account().spot, self.spot_looks), (3, 1))
        self.assertTrue(self.round(context))
        self.assertEqual(self.spot_looks, 1)
        self.assertEqual([line["spot"] for line in self.trail("fish")], [3, 3])
        self.assertEqual([line.get("spot") for line in self.trail("round")], [{"map": 3, "text": "冰霜海峽變更"}, None])

    def test_a_sea_that_cannot_be_read_is_given_up_after_three_looks(self):
        self.spot = "變更"
        context, _ = self.world()
        for _ in range(5):
            self.assertTrue(self.round(context))
        self.assertEqual((self.account().spot, self.spot_looks), (None, 3))
        self.assertFalse(any("在" in text and "钓" in text and "海" in text for text in self.said))

    def test_reading_the_sea_can_be_switched_off(self):
        self.attach["Agt_FishRound_Cfg"] = {"spot": ""}
        context, _ = self.world()
        self.assertTrue(self.round(context))
        self.assertEqual(self.spot_looks, 0)

    def test_a_fish_that_gets_away_is_not_counted(self):
        context, boat = self.world(hp=500, seconds=2.5)                          # 打不完，倒计时走完鱼就跑
        self.assertTrue(self.round(context))
        self.assertEqual((boat.state, boat.fish), ("standby", ["lost"]))
        account = self.account()
        self.assertEqual((account.last, account.caught, account.escaped), ("escaped", 0, 1))
        self.assertNotIn(CENTER, boat.clicks)                                    # 自己回到待机的：一下都不用点

    def test_a_fish_that_gets_away_is_not_counted_even_when_the_picture_comes_late(self):
        """收场时有一阵取不到图，或者点击没送出去、界面又回来得慢：鱼照样是跑了，不能因为「点过屏幕」算成钓上。"""
        play = self.rounds.play_fish
        for trouble in ("no_picture", "refused"):
            context, boat = self.world(hp=500, seconds=2.5)
            real, look, gone = context.tasker.real, boat.frame, []

            def played(*args, **kwargs):
                out = play(*args, **kwargs)
                gone.append(boat.t)                                             # 小游戏交还了，接着是收场
                return out

            def late():
                return bool(gone) and boat.t - gone[0] < 1.6

            self.rounds.play_fish = played
            if trouble == "no_picture":
                grab = real.post_screencap
                real.post_screencap = lambda: (lambda job: Job(None, False) if late() else job)(grab())
            else:
                boat.frame = lambda: boat.base.copy() if late() else look()     # 鱼钩图标慢慢才亮
                real.post_click = lambda x, y: (boat.step(0.05), Job(None, False))[1]
            (self.io.DEBUG_DIR / self.io.TRAIL_NAME).unlink(missing_ok=True)
            self.assertTrue(self.round(context, task_id=30 + len(trouble)))
            account = self.sessions.session(30 + len(trouble))
            self.assertEqual((trouble, boat.fish, account.last, account.caught), (trouble, ["lost"], "escaped", 0))
            self.assertEqual(self.trail("round")[-1]["steps"][-1]["taps"], 0)
            self.assertNotIn(CENTER, boat.clicks)

    def test_watch_only_never_strikes(self):
        context, boat = self.world(seconds=2.0)
        self.assertTrue(self.round(context, watch=True))
        self.assertEqual(boat.clicks, [CAST, CAST])                              # 只有抛竿和提竿那两下
        self.assertEqual(self.account().last, "escaped")

    def test_the_minigame_is_told_whether_the_bar_was_seen_to_come_out(self):
        """刚提的竿，哪怕是提竿那一层先看见的判定条（夜里），小游戏也要知道这是第一回合；一开始条就在的不知道打到第几回合了。"""
        real, told = self.rounds.play_fish, []

        def spy(*args, **kwargs):
            out = real(*args, **kwargs)
            frames = [line for line in self.trail("f") if line["got"] == min(one["got"] for one in self.trail("f"))]
            told.append((kwargs["hooked"], frames[-1]["ring"] > 0.03))
            return out

        self.rounds.play_fish = spy
        for boat_args in ({}, {"mark_stays": True}, {"start": "bar"}):
            context, boat = self.world(**boat_args)
            if boat.state == "bar":                                              # 任务开跑时已经在小游戏里
                boat.game = sim.Game(self.rng, t_bar=-0.5, hp=1, seconds=15.0, rounds=None)
            (self.io.DEBUG_DIR / self.io.TRAIL_NAME).unlink(missing_ok=True)
            self.assertTrue(self.round(context))
        self.assertEqual(told, [(True, False), (True, True), (False, True)])

    def test_bag_full_runs_the_sell_chain_from_its_entry_node(self):
        context, boat = self.world(full=True)
        self.assertTrue(self.round(context))
        self.assertEqual(self.account().last, "sold")
        self.assertEqual((self.account().sold, self.account().caught), (1, 0))
        self.assertEqual(self.tasks, [("SellFish_BagFull", {"SellFish_BagFull": {"recognition": "DirectHit"}})])
        self.assertEqual(set(self.recognized), {"SellFish_BagFull"})             # 只有补按之后才看背包满，看的是入口节点自己的识别
        self.assertLessEqual(len(self.recognized), 3)
        self.assertEqual(boat.clicks, [CAST, CAST])                              # 抛竿一下、补按一下
        self.assertTrue(self.round(context))                                     # 卖完下一竿照常钓
        self.assertEqual((self.account().last, boat.fish), ("caught", ["caught"]))

    def test_a_sale_that_did_not_go_through_is_not_a_sale(self):
        """回到了待机，却没看到卖成的凭据：不算卖了，连着三回就停（2026-12-31 PC 空转了 59 竿）。
        点过「确认」不算凭据：那一下可能丢了，鱼还全选着（2026-12-31 PC、2027-01-01 两端试过）。"""
        for task, sold in enumerate((("Global_Null",), ("SellFish_Start", "SellFish_ActionButt_Ck", "SellFish_End", "SellFish_Left"), ("SellFish_Start", "SellFish_NonePicked", "SellFish_AllLocked", "SellFish_End", "SellFish_Left")), 20):
            self.sold = sold
            context, _ = self.world(full=True)
            for told in ("unsold", "unsold", "stuck"):
                self.assertTrue(self.round(context, task_id=task))
                account = self.sessions.session(task)
                self.assertEqual((account.last, account.sold), (told, 0), sold)
            self.assertEqual(self.anchors, [("FishLoop_Detour", "Fishing_Round_Stuck")])
        self.assertTrue(any("没卖成" in text for text in self.said))

    def test_an_empty_shop_counts_as_sold(self):
        """店里写着「没有可出售的道具」就是包清掉了：画面慢，卖成的那一眼没赶上，回头重进店才看到，也算卖了。"""
        self.sold = ("SellFish_Start", "SellFish_ActionButt_Ck", "SellFish_Hub", "SellFish_Shop", "SellFish_Step2_NoFish", "SellFish_End", "SellFish_Left")
        context, _ = self.world(full=True)
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, self.account().sold), ("sold", 1))

    def test_bag_full_is_ignored_when_no_sell_entry_is_configured(self):
        self.attach = {"Agt_FishRound_Cfg": {"bag_full": ""}}
        context, boat = self.world(full=True)
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, self.tasks, self.recognized), ("void", [], []))

    def test_a_swallowed_cast_is_pressed_again(self):
        context, boat = self.world(swallow=1)                                    # 头一下被转场吞了
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, boat.fish), ("caught", ["caught"]))
        self.assertEqual([s["s"] for s in self.trail("round")[-1]["steps"]][:2], ["cast", "probe"])
        self.assertEqual(self.tasks, [])                                         # 没认到背包满：不卖

    def test_a_cast_that_never_goes_out_gives_up_after_a_few_presses(self):
        context, boat = self.world(swallow=99)
        self.assertTrue(self.round(context))
        self.assertEqual(self.account().last, "void")
        self.assertEqual(boat.clicks.count(CAST), 1 + self.rounds.ROUND_DEFAULTS["probe_max"])
        self.assertEqual(self.anchors, [("FishLoop_Detour", "Fishing_Round_NoBite")])
        self.assertEqual(self.account().streak, 1)
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, self.account().streak), ("void", 2))
        self.assertEqual(self.anchors[-1], ("FishLoop_Detour", "Fishing_Round_NoBite"))
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, self.account().streak, self.account().caught), ("stuck", 3, 0))
        self.assertEqual(self.anchors[-1], ("FishLoop_Detour", "Fishing_Round_Stuck"))
        line = self.trail("round")[-1]
        self.assertEqual((line["outcome"], line["route"]), ("void", "stuck"))

    def test_a_cast_key_that_will_not_go_down_points_at_admin_rights(self):
        """抛竿键按不下去：提示要说到「没有管理员权限」，不能只怪输入方式（2027-01-01 PC，前台是管理员身份开的窗口）。"""
        context, boat = self.world()
        context.tasker.real.post_touch_down = lambda x, y: Job(None, False)
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, boat.clicks), ("void", []))
        warn, = self.trail("round")[-1]["warn"]
        self.assertIn("没有管理员权限", warn)
        self.assertIn(f"[Fishing] {warn}", self.said)

    def test_a_grey_cast_key_goes_straight_to_the_move_without_pressing_again(self):
        context, boat = self.world(inboard=1)                                    # 人站在船中间
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, self.account().streak), ("inboard", 1))
        self.assertEqual(boat.clicks, [CAST])                                    # 只有抛竿那一下，没有补按
        self.assertEqual(self.recognized, [])                                    # 也没去认背包满
        self.assertEqual(self.anchors, [("FishLoop_Detour", "Fishing_Round_NoBite")])
        line = self.trail("round")[-1]
        self.assertEqual((line["outcome"], line["route"], [s["s"] for s in line["steps"]]), ("inboard", "nobite", ["cast", "inboard"]))
        self.assertEqual(len(list(self.io.KEEP_DIR.rglob("*_inboard.png"))), 1)  # 留一张抛竿键的小图，各端灰键的样子靠它攒
        boat.inboard = 0                                                         # 管路挪了一步，到船边了
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, self.account().streak, boat.fish), ("caught", 0, ["caught"]))

    def test_a_key_that_stays_grey_stops_after_three_rounds(self):
        context, boat = self.world(inboard=9)
        for _ in range(3):
            self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, boat.clicks), ("stuck", [CAST] * 3))
        self.assertEqual([node for _, node in self.anchors], ["Fishing_Round_NoBite"] * 2 + ["Fishing_Round_Stuck"])

    def test_a_charged_cast_on_a_grey_key_also_goes_to_the_move(self):
        self.attach = {"Agt_FishCast_Cfg": {"level": 1.0}}
        context, boat = self.world(inboard=1)
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, boat.clicks), ("inboard", [CAST]))

    def test_no_bite_reels_in_and_three_bad_rounds_in_a_row_are_stuck(self):
        self.attach = {"Agt_FishRound_Cfg": {"bite_wait": 4}}
        context, boat = self.world(bites=False)
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, boat.state), ("nobite", "standby"))    # 收了线，回到待机
        self.assertEqual(self.anchors, [("FishLoop_Detour", "Fishing_Round_NoBite")])  # 拐去挪一步
        self.round(context)
        self.assertEqual(self.account().last, "nobite")
        self.round(context)
        self.assertEqual(self.account().last, "stuck")                           # 第三竿还是没咬钩：对外报 stuck
        self.assertEqual(self.anchors[-1], ("FishLoop_Detour", "Fishing_Round_Stuck"))
        line = self.trail("round")[-1]
        self.assertEqual((line["outcome"], line["route"]), ("nobite", "stuck"))  # 留痕里这一竿本来的结局还在
        self.assertTrue(any("停下" in text for text in self.said))

    def test_stuck_with_nowhere_to_go_fails_the_action_instead_of_spinning(self):
        self.attach = {"Agt_FishRound_Cfg": {"bite_wait": 4, "stuck_after": 1, "detour": {}}}
        context, boat = self.world(bites=False)
        self.log.error = self.said.append
        self.assertFalse(self.round(context))
        self.assertEqual(self.anchors, [])

    def test_a_good_round_clears_the_bad_streak(self):
        self.attach = {"Agt_FishRound_Cfg": {"bite_wait": 4}}
        context, boat = self.world(bites=False)
        self.round(context)
        self.round(context)
        boat.bites = True
        self.round(context)
        self.assertEqual((self.account().last, self.account().streak), ("caught", 0))

    def test_a_missed_hook_keeps_waiting_for_the_next_bite(self):
        context, boat = self.world()
        original, missed = boat.press_cast, []

        def press():                                                             # 头一次提竿没提上
            if boat.state == "bite" and not missed:
                missed.append(boat.t)
                return
            original()

        boat.press_cast = press
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, boat.fish), ("caught", ["caught"]))
        steps = [s["s"] for s in self.trail("round")[-1]["steps"]]
        self.assertEqual(steps.count("hook"), 2)
        told = self.mods["play_act"].health_note(7)[0]
        self.assertTrue(told.startswith("小游戏 1 条："), told)                   # 没提上的那一回没进小游戏，不算一条

    def test_an_error_mid_round_is_written_to_the_trail_with_its_text(self):
        context, boat = self.world()
        self.log.error = self.said.append

        real, presses = context.tasker.real.post_touch_down, []

        def broken(x, y):
            presses.append((x, y))
            if len(presses) > 1:
                raise RuntimeError("按不下去")
            return real(x, y)

        context.tasker.real.post_touch_down = broken                            # 抛竿那一下好的，咬钩后提竿那一下出错
        self.assertTrue(self.round(context))                                     # 出错不让动作失败：管路接着钓下一竿
        line = self.trail("round")[-1]
        self.assertEqual((line["outcome"], self.account().last), ("error", "error"))
        self.assertEqual(len(line["err"]), 1)
        self.assertIn("按不下去", line["err"][0])                               # 控制台那句原文，留痕里也有
        self.assertEqual([s["s"] for s in line["steps"]], ["cast"])

    def test_an_error_before_the_round_is_set_up_still_leaves_a_trail_line(self):
        self.attach = {"Agt_FishCast_Cfg": {"point": ["x", 570]}}
        context, boat = self.world()
        self.log.error = self.said.append
        self.assertTrue(self.round(context))
        line = self.trail("round")[-1]
        self.assertEqual((line["outcome"], line["task"]), ("error", 7))
        self.assertIn("ValueError", line["err"][0])
        self.assertEqual(boat.clicks, [])

    def test_an_error_in_the_minigame_is_written_to_the_trail(self):
        context, boat = self.world()
        self.log.error = self.said.append
        play = self.mods["play_act"]                                            # 每个测试都是新导入的模块，换掉不用还原

        class Broken(play.MaaIO):
            def grab(self):
                raise RuntimeError("取不到帧")

        play.MaaIO = Broken
        self.round(context)
        line = self.trail("round")[-1]
        self.assertEqual(line["steps"][2]["result"], "error")
        self.assertEqual(len(line["err"]), 1)                                    # 判定条还在会回去接着打，同样的错只记一次
        self.assertIn("取不到帧", line["err"][0])

    def test_a_popup_left_on_screen_is_tapped_away_before_casting(self):
        context, boat = self.world(start="popup")
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, boat.fish), ("caught", ["caught"]))
        self.assertEqual(self.trail("round")[-1]["steps"][0]["s"], "recover")

    def test_a_round_that_starts_with_the_line_out_waits_for_the_bite_without_tapping(self):
        context, boat = self.world(start="line")                                # 任务开始前竿就抛出去了
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, boat.fish), ("caught", ["caught"]))
        steps = [s["s"] for s in self.trail("round")[-1]["steps"]]
        self.assertEqual(steps, ["line", "hook", "play", "settle"])
        self.assertEqual(boat.clicks[0], CAST)                                   # 头一下就是提竿：没去点屏幕中间

    def test_without_a_line_node_the_line_out_falls_back_to_tapping(self):
        self.attach = {"Agt_FishRound_Cfg": {"line": ""}}
        context, boat = self.world(start="line")
        self.assertTrue(self.round(context))
        self.assertEqual(self.trail("round")[-1]["steps"][0]["s"], "recover")
        self.assertEqual(boat.clicks[0], CENTER)

    def test_a_bar_already_on_screen_is_played_without_casting(self):
        context, boat = self.world(start="bite")
        boat.t_bite = 0.0
        boat.press_cast()                                                        # 已经提了竿，判定条马上出来
        boat.clicks.clear()
        boat.step(0.6)
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, boat.fish), ("caught", ["caught"]))
        self.assertEqual([s["s"] for s in self.trail("round")[-1]["steps"]], ["play", "settle"])

    def test_a_screen_that_never_comes_back_is_lost_and_keeps_a_full_frame(self):
        self.attach = {"Agt_FishRound_Cfg": {"settle_max": 3}}
        context, boat = self.world(start="popup", popup_taps=10 ** 6)
        self.assertTrue(self.round(context))
        self.assertEqual(self.account().last, "lost")
        self.assertTrue(list(self.io.KEEP_DIR.glob("*_lost.png")))

    def test_a_last_shot_that_casts_again_is_not_a_strange_screen(self):
        """倒计时走完那一瞬间，最后一击按在了刚变回来的抛竿键上：线在水里，鱼没钓上；不空等 20 秒，线留给下一竿（2026-12-31 PC 2 次）。"""
        context, boat = self.world(hp=500, seconds=2.5, slip=True)
        self.assertTrue(self.round(context))
        settle = self.trail("round")[-1]["steps"][-1]
        self.assertEqual((self.account().last, self.account().streak, settle["seen"]), ("escaped", 0, "line"))
        self.assertLess(settle["seconds"], 8.0)
        boat.slip, boat.hp, boat.seconds = False, 1, 15.0
        self.assertTrue(self.round(context))
        steps = [one["s"] for one in self.trail("round")[-1]["steps"]]
        self.assertEqual(self.account().last, "caught")
        self.assertFalse({"cast", "recover"} & set(steps), steps)

    def test_a_strange_screen_is_not_tapped_forever(self):
        """认不出的画面不一定是游戏的（2026-12-27 弹出来的是账号的登录确认页）：点满 dismiss_max 下就只看不点。"""
        self.attach = {"Agt_FishRound_Cfg": {"settle_max": 12}}
        context, boat = self.world(start="popup", popup_taps=10 ** 6)
        self.assertTrue(self.round(context))
        self.assertEqual(self.account().last, "lost")
        self.assertEqual(boat.clicks.count(CENTER), 12)

    def test_stop_returns_false_and_records_nothing(self):
        context, boat = self.world()
        context.tasker.stopping = True
        self.assertFalse(self.round(context))
        self.assertEqual(self.account().rounds, 0)

    def test_settings_registered_for_the_task_apply_to_later_rounds(self):
        context, boat = self.world()
        self.assertTrue(self.round(context, set={"debug": "off", "level": 0.0}))
        self.assertEqual((boat.clicks, self.account().rounds), ([], 0))          # 只登记，不钓
        self.round(context, debug="draw")                                        # 节点里写的是 draw，登记过的 off 优先
        self.assertEqual(self.trail("round")[-1]["debug"], "off")
        self.assertEqual(self.recognized, [])
        self.assertFalse(list(self.io.KEEP_DIR.glob("*.png")) if self.io.KEEP_DIR.exists() else [])

    def test_draw_mode_echoes_frames_through_the_framework_only_after_the_fish(self):
        context, boat = self.world()
        self.round(context, debug="draw")
        self.assertTrue(self.recognized)
        self.assertTrue(all(name.startswith("FishDbg_") for name in self.recognized))

    def test_missing_template_falls_back_to_framework_recognition_and_says_so(self):
        self.attach = {"Agt_FishRound_Cfg": {"packs": ["no_such_pack"], "settle_max": 1}}
        context, boat = self.world()
        self.round(context)
        self.assertIn("Fishing_Already_Setsail", self.recognized)                # 本地算不了：改用框架识别
        self.assertTrue(any("Fishing_Already_Setsail" in text and "框架识别" in text for text in self.said))


class ReelTests(FlowCase):
    """录像模式（debug=reel）与单开的资料文件夹：等少见的技能用的，碰上一次就要能查到底。"""

    def register(self, context, **more):
        self.assertTrue(self.round(context, set={"debug": "reel", "folder": "freeze", **more}))
        return next(self.io.KEEP_DIR.glob("*_freeze"))

    def lines(self, folder, kind):
        found = [json.loads(line) for line in (folder / "trail.jsonl").read_text(encoding="utf-8").splitlines()]
        return [line for line in found if line["k"] == kind]

    def test_a_frozen_fish_leaves_every_frame_in_the_folder_of_the_task(self):
        self.attach = {"Agt_FishStop_Cfg": {"count": 9}}
        context, boat = self.world(hp=3, freeze=(1.0, 3, 5.0))
        folder = self.register(context)
        self.assertEqual(boat.clicks, [])                                        # 只登记，不钓
        about = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        self.assertEqual((about["cfg"]["Agt_FishStop_Cfg"], about["ctrl"], about["settings"]["debug"]), ({"count": 9}, {"stub": True}, "reel"))
        self.assertTrue(self.round(context))
        self.assertEqual(boat.fish, ["caught"])                                  # 钓上了也留：带冰冻
        saved = np.load(next(folder.glob("*_reel.npz")))
        frames = self.lines(folder, "f")
        self.assertTrue(any("freeze" in line.get("units", {}) for line in frames))
        self.assertEqual(len(saved["frames"]), len(frames))                      # 一帧不少，和留痕逐帧对得上
        np.testing.assert_allclose(saved["t_req"], [line["req"] for line in frames], atol=1e-4)
        np.testing.assert_allclose(saved["t_got"], [line["got"] for line in frames], atol=1e-4)
        left, top, right, bottom = saved["box"]
        self.assertEqual(saved["frames"].shape[1:], (bottom - top, right - left, 3))
        step = self.lines(folder, "round")[-1]["steps"][-1]
        self.assertEqual((step["s"], step["frames"], step["why"]), ("reel", len(frames), ["冰冻"]))
        self.assertTrue(list(folder.glob("*_tap.png")))                          # 每一击的小图也在同一个文件夹
        self.assertEqual(self.trail(), [])                                       # 平常那份留痕一个字没写

    def test_the_picture_saved_is_the_picture_seen(self):
        context, boat = self.world(hp=3, freeze=(1.0, 3, 5.0))
        seen, look = [], boat.frame
        boat.frame = lambda: (seen.append((boat.state, look())), seen[-1][1])[1]
        folder = self.register(context)
        self.round(context)
        saved = np.load(next(folder.glob("*_reel.npz")))
        left, top, right, bottom = saved["box"]
        strips = [frame[top:bottom, left:right] for _, frame in seen]
        count = len(saved["frames"])                                             # 判定条出来前有好几帧一样，位置要整段都对得上才算
        self.assertTrue(any(all(np.array_equal(a, b) for a, b in zip(strips[i:i + count], saved["frames"]))
                            for i in range(len(strips) - count + 1)))

    def test_a_plain_catch_is_dropped_and_a_lost_fish_is_kept(self):
        context, boat = self.world()
        folder = self.register(context)
        self.round(context)
        self.assertEqual((boat.fish, list(folder.glob("*_reel.npz"))), (["caught"], []))
        boat.hp, boat.seconds = 500, 2.5
        self.round(context)
        self.assertEqual((boat.fish[-1], len(list(folder.glob("*_reel.npz")))), ("lost", 1))
        self.assertEqual(self.lines(folder, "round")[-1]["steps"][-1]["why"], ["没钓上"])

    def test_collecting_skills_keeps_the_fish_that_have_them(self):
        """reels=skill：会技能的钓上也留，没认准的、没钓上的留，普通鱼钓上了不留。"""
        self.spot, self.hp = "天空島變更", "4,600CM"                             # 雷鳗鱼：昼夜都有，会麻痹
        context, boat = self.world()
        self.assertTrue(self.round(context, set={"debug": "reel", "folder": "skill", "reels": "skill"}))
        folder = next(self.io.KEEP_DIR.glob("*_skill"))
        kept = lambda: len(list(folder.glob("*_reel.npz")))
        self.round(context)
        self.assertEqual((boat.fish, kept(), self.lines(folder, "round")[-1]["steps"][-1]["why"]), (["caught"], 1, ["麻痹"]))
        self.hp = "2,600CM"                                                       # 天空岛的普通鱼
        self.round(context)
        self.assertEqual((boat.fish[-1], kept()), ("caught", 1))
        boat.hp, boat.seconds = 500, 2.5
        self.round(context)
        self.assertEqual((boat.fish[-1], kept(), self.lines(folder, "round")[-1]["steps"][-1]["why"]), ("lost", 2, ["没钓上"]))
        self.hp = "看不清"
        self.round(context)
        self.assertEqual((boat.fish[-1], kept(), self.lines(folder, "round")[-1]["steps"][-1]["why"]), ("lost", 3, ["没认准是哪种鱼", "没钓上"]))

    def test_enough_reels_of_a_skill_and_no_more(self):
        """reels_each：每种技能留够就不再留，别的技能照留；没钓上的单算一种，技能的名额满了也还留。普通鱼每一击的小图也不留。"""
        self.spot, self.hp = "天空島變更", "4,600CM"                             # 雷鳗鱼：麻痹
        said = []
        self.log.info = said.append
        context, boat = self.world()
        self.round(context, set={"debug": "reel", "folder": "skill", "reels": "skill", "reels_each": 2, "stop": {"count": 0, "minutes": 0}})
        folder = next(self.io.KEEP_DIR.glob("*_skill"))
        kept = lambda: len(list(folder.glob("*_reel.npz")))
        for count in (1, 2, 2):
            self.round(context)
            self.assertEqual(kept(), count)
        self.assertTrue(any("麻痹 2/2" in text for text in said))
        step = self.lines(folder, "round")[-1]["steps"][-1]
        self.assertEqual((step["s"], step["why"], step["full"]), ("reel", ["麻痹"], True))
        self.hp = "看不清"                                                        # 另一种理由另外数
        self.round(context)
        self.assertEqual((boat.fish, kept()), (["caught"] * 4, 3))
        self.assertEqual(list(folder.glob("*_tap.png")), [])
        self.hp, boat.hp, boat.seconds = "4,600CM", 500, 2.5
        for count in (4, 5, 5):
            self.round(context)
            self.assertEqual((boat.fish[-1], kept()), ("lost", count))

    def test_a_reel_that_could_not_be_saved_does_not_use_up_the_quota(self):
        self.spot, self.hp = "天空島變更", "4,600CM"                             # 雷鳗鱼：麻痹
        context, _ = self.world()
        self.round(context, set={"debug": "reel", "folder": "skill", "reels": "skill", "reels_each": 1, "stop": {"count": 0, "minutes": 0}})
        folder, save = next(self.io.KEEP_DIR.glob("*_skill")), self.rounds.save_reel
        self.rounds.save_reel = lambda reel: ""                                  # 写盘失败
        self.round(context)
        self.assertEqual(self.account().reels, {})
        self.rounds.save_reel = save
        self.round(context)
        self.assertEqual((self.account().reels, len(list(folder.glob("*_reel.npz")))), ({"麻痹": 1}, 1))

    def test_a_reel_that_ran_full_says_how_much_is_missing(self):
        self.io.REEL_MAX = 30
        context, boat = self.world(hp=3, freeze=(1.0, 3, 5.0))
        folder = self.register(context)
        self.assertTrue(self.round(context))
        frames, saved = self.lines(folder, "f"), np.load(next(folder.glob("*_reel.npz")))
        self.assertGreater(len(frames), 30)
        self.assertEqual((len(saved["frames"]), int(saved["cut"])), (30, len(frames) - 30))
        step = self.lines(folder, "round")[-1]["steps"][-1]
        self.assertEqual((step["frames"], step["cut"]), (30, len(frames) - 30))
        self.assertTrue(any(f"后面 {len(frames) - 30} 帧没录" in text for text in self.said), self.said)
        self.assertFalse(any("整段画面留下了" in text for text in self.said))

    def test_an_error_in_the_middle_still_leaves_the_frames_and_the_trail(self):
        errors = []
        self.log.error = errors.append
        context, boat = self.world(hp=500, seconds=4.0)
        folder = self.register(context)
        real, count = self.mods["play_act"].MaaIO.stopping, [0]

        def stopping(io):
            count[0] += 1
            if count[0] == 60:
                raise RuntimeError("半路坏了")
            return real(io)

        self.mods["play_act"].MaaIO.stopping = stopping
        self.round(context)
        self.assertTrue(errors)
        broken = next(line for line in self.lines(folder, "fish") if "err" in line)
        self.assertIn("半路坏了", broken["err"])
        saved = np.load(folder / f"{broken['tag']}_reel.npz")
        self.assertGreater(len(saved["frames"]), 10)

    def test_stopping_by_hand_keeps_what_was_frozen(self):
        context, boat = self.world(hp=30, freeze=(1.0, 3, 5.0))
        folder = self.register(context)
        advance = boat.step

        def step(seconds):
            advance(seconds)
            if boat.state == "bar" and any(what == "melted" for _, what in boat.game.log):
                context.tasker.stopping = True                                   # 解冻之后用户按了停止

        boat.step = step
        self.assertFalse(self.round(context))
        self.assertEqual(len(list(folder.glob("*_reel.npz"))), 1)

    def test_the_next_task_goes_back_to_the_usual_place(self):
        context, _ = self.world()
        folder = self.register(context)
        self.round(context, task_id=8)
        self.assertEqual(len(self.trail("round")), 1)
        self.assertFalse((folder / "trail.jsonl").exists())
        self.assertTrue(self.io.keep_dir() == self.io.KEEP_DIR)


class RingTests(FlowCase):
    """咬钩的辅助判据：抛竿键外的白环（fishing_see.Seer.ring／bite）。"""

    def hook_by(self):
        return [s.get("by") for s in self.trail("round")[-1]["steps"] if s["s"] == "hook"]

    def seer(self, boxes=BOXES):
        context = types.SimpleNamespace(get_node_data=lambda name: NODES.get(name), run_recognition=None)
        cfg = {"standby": "Fishing_Already_Setsail", "bite": "Detect_Took_Bait", "packs": ["base"], "bite_boxes": list(boxes or [])}
        return self.see.Seer(context, cfg, {})

    def test_a_bite_seen_only_by_the_ring_is_still_hooked(self):
        self.attach = {"Agt_FishRound_Cfg": {"bite_boxes": BOXES}}
        context, boat = self.world(mark=False, ring=True)                       # 感叹号没认到（云、背景）
        self.assertTrue(self.round(context))
        self.assertEqual((boat.state, boat.fish), ("standby", ["caught"]))
        self.assertEqual(self.hook_by(), ["ring"])

    def test_a_one_frame_glint_after_the_cast_is_not_a_bite(self):
        """抛竿后一秒多，一道只亮一帧的反光扫过抛竿键左上，凑出「左段白、右段不白」（2026-12-16 PC：5 竿因此提了空竿、线被收回）。
        白环头一眼不算，下一眼还在才算咬钩；一闪就没的留一张抛竿键那一块的图。"""
        self.attach = {"Agt_FishRound_Cfg": {"bite_boxes": BOXES}}
        context, boat = self.world(glint=(1.4, 1), bite_after=3.0)
        self.assertTrue(self.round(context))
        self.assertEqual((boat.state, boat.fish), ("standby", ["caught"]))
        steps = self.trail("round")[-1]["steps"]
        self.assertEqual([s["s"] for s in steps if s["s"] in ("glint", "hook", "probe")], ["glint", "hook"])   # 没提空竿，也没补按
        self.assertEqual(self.hook_by(), ["mark"])
        self.assertEqual(len(list(self.io.KEEP_DIR.glob("*_glint.png"))), 1)

    def test_a_ring_that_stays_is_hooked_on_the_second_look(self):
        self.attach = {"Agt_FishRound_Cfg": {"bite_boxes": BOXES}}
        context, boat = self.world(mark=False, ring=True, bite_for=RING_SECONDS)
        self.assertTrue(self.round(context))
        self.assertEqual(self.hook_by(), ["ring"])
        hook = next(s for s in self.trail("round")[-1]["steps"] if s["s"] == "hook")
        self.assertNotIn("glint", [s["s"] for s in self.trail("round")[-1]["steps"]])
        self.assertLess(hook["t"], 2.0 + 0.5)                                    # 咬钩（抛出去 2 秒）之后半秒内就提了：多看一眼不耽误
        self.assertEqual(len(list(self.io.KEEP_DIR.glob("*_ring.png"))), 1)     # 凭白环提竿的留一张图

    def test_the_mark_is_named_when_both_are_there(self):
        self.attach = {"Agt_FishRound_Cfg": {"bite_boxes": BOXES}}
        context, boat = self.world(ring=True)
        self.round(context)
        self.assertEqual(self.hook_by(), ["mark"])

    def test_without_a_configured_place_the_ring_is_ignored(self):
        self.attach = {"Agt_FishRound_Cfg": {"bite_wait": 4}}
        context, boat = self.world(mark=False, ring=True)
        self.round(context)
        self.assertEqual(self.account().last, "nobite")

    def test_ring_shapes(self):
        see, blank = self.seer(), np.full((720, 1280, 3), 60, np.uint8)
        frame = blank.copy()
        self.assertFalse(see.ring(frame))                                        # 没有环
        paint_ring(frame, 1.0)
        self.assertFalse(see.ring(frame))                                        # 刚出现的满圈：右段也白，等下一帧
        frame = blank.copy()
        paint_ring(frame, 0.7)
        self.assertTrue(see.ring(frame))                                         # 缩了三成：左白右不白
        frame = blank.copy()
        paint_ring(frame, 0.01)
        self.assertFalse(see.ring(frame))                                        # 快缩完了：只剩 12 点左边三四度，左框也不够白
        frame = blank.copy()
        frame[440:520, 1000:1280] = 255                                          # 整片发白（云海）：两侧都白，不算
        self.assertFalse(see.ring(frame))
        self.assertFalse(self.seer(boxes=None).ring(frame))

    def test_a_cyan_glint_is_not_the_white_ring(self):
        """白环是纯白（253–255）。抛竿后扫过抛竿键左上的那道反光发青：(R, G, B) = (234–241, 255, 255)，三个通道过得了 230、过不了 245。"""
        see, frame = self.seer(), np.full((720, 1280, 3), 60, np.uint8)
        paint_ring(frame, 0.7)
        self.assertTrue(see.ring(frame))
        frame[frame.min(axis=2) == 255] = (255, 255, 238)                        # BGR：同一段弧，换成反光的颜色
        self.assertFalse(see.ring(frame))
        loose = self.see.Seer(types.SimpleNamespace(get_node_data=lambda name: NODES.get(name), run_recognition=None),
                              {"standby": "Fishing_Already_Setsail", "bite": "Detect_Took_Bait", "bite_boxes": BOXES, "ring_white": 230}, {})
        self.assertTrue(loose.ring(frame))                                       # 原来的门槛会认

    def test_white_far_left_of_twelve_is_not_the_ring(self):
        """只看 12 点左右紧挨着的两个小框：12 点左边 10°–20° 那一带亮了（沿弧取点那版的左段就伸到那里，12-16 PC 的反光正扫过那一带），小框里没有，不算。"""
        see, frame = self.seer(), np.full((720, 1280, 3), 60, np.uint8)
        cx, cy, r = RING
        for a in np.arange(250.0, 262.0, 0.25):
            for rr in (r - 1.5, r - 0.5, r + 0.5, r + 1.5):
                frame[int(round(cy + rr * np.sin(np.radians(a)))), int(round(cx + rr * np.cos(np.radians(a))))] = 255
        self.assertFalse(see.ring(frame))

    def test_ring_thresholds_can_be_set_on_the_node(self):
        frame = np.full((720, 1280, 3), 60, np.uint8)
        paint_ring(frame, 1.0)
        self.assertFalse(self.seer().ring(frame))
        context = types.SimpleNamespace(get_node_data=lambda name: NODES.get(name), run_recognition=None)
        cfg = {"standby": "Fishing_Already_Setsail", "bite": "Detect_Took_Bait", "bite_boxes": BOXES, "ring_dark": 1.0}
        self.assertTrue(self.see.Seer(context, cfg, {}).ring(frame))            # 右段放宽到全白也算：满圈那一帧就认

    def test_a_hook_that_did_not_take_is_pressed_again_while_the_ring_is_still_there(self):
        self.attach = {"Agt_FishRound_Cfg": {"bite_boxes": BOXES}}
        context, boat = self.world(ring=True, bite_for=RING_SECONDS)
        original, missed = boat.press_cast, []

        def press():                                                             # 头一下提竿没按上
            if boat.state == "bite" and not missed:
                missed.append(boat.t)
                return
            original()

        boat.press_cast = press
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, boat.fish), ("caught", ["caught"]))
        steps = self.trail("round")[-1]["steps"]
        self.assertEqual([s["s"] for s in steps if s["s"] in ("hook", "rehook", "play")], ["hook", "rehook", "play"])
        self.assertNotIn("still", steps[[s["s"] for s in steps].index("rehook")])

    def test_a_ring_on_the_standby_screen_is_not_a_bite(self):
        see, frame = self.seer(), np.full((720, 1280, 3), 60, np.uint8)
        paint_ring(frame, 0.7)
        self.assertEqual(see.bite(frame), "ring")
        paste(frame, HOOK_AT, "Fishhook.png")                                    # 抛竿键上的鱼钩还亮着：是待机，不是咬钩
        self.assertEqual(see.bite(frame), "")


class StopTests(FlowCase):
    def stop(self, **limits):
        self.attach = {"Agt_FishStop_Cfg": limits}

    def test_count_stops_after_the_fish_that_reaches_it(self):
        self.stop(count=2)
        context, boat = self.world()
        self.round(context)
        self.assertEqual(self.anchors, [])
        self.round(context)
        self.assertEqual(self.anchors, [("FishLoop_Detour", "Fishing_End")])     # 第二条钓上：拐去收尾
        self.assertEqual(self.trail("round")[-1]["route"], "stop")
        self.assertEqual(sum("截止" in text for text in self.said), 1)
        clicks = len(boat.clicks)
        self.assertTrue(self.round(context))                                     # 万一又被叫到：开钓前就问出来了，不抛竿
        self.assertEqual((len(boat.clicks), self.account().rounds, self.anchors[-1]), (clicks, 2, ("FishLoop_Detour", "Fishing_End")))

    def test_count_from_interface_may_arrive_as_text(self):
        self.stop(count="1", minutes="0")
        context, boat = self.world()
        self.round(context)
        self.assertEqual(self.anchors, [("FishLoop_Detour", "Fishing_End")])

    def test_minutes_stops_before_casting(self):
        self.stop(minutes=30)
        context, boat = self.world()
        self.round(context)
        self.assertEqual(self.anchors, [])
        boat.step(31 * 60)
        clicks = len(boat.clicks)
        self.assertTrue(self.round(context))
        self.assertEqual((self.anchors, len(boat.clicks)), ([("FishLoop_Detour", "Fishing_End")], clicks))
        self.assertTrue(any("分钟" in text and "截止" in text for text in self.said))

    def test_limits_registered_for_the_task_win(self):
        """测试入口自己带截止条件：写了的盖过节点里的，没写的照旧。"""
        self.attach = {"Agt_FishStop_Cfg": {"count": 1}}
        context, boat = self.world()
        self.round(context, set={"stop": {"count": 0, "minutes": 1}})
        self.assertTrue(self.round(context))
        self.assertEqual((boat.fish, self.anchors), (["caught"], []))                    # 节点里写的 1 条到了，不算
        boat.step(70.0)
        self.assertTrue(self.round(context))
        self.assertEqual(self.anchors, [("FishLoop_Detour", "Fishing_End")])

    def test_zero_or_missing_limits_never_stop(self):
        context, boat = self.world()
        for limits in ({}, dict(count=0, minutes=0, level=0, coins=0), dict(count="0", minutes="", level=None, coins="abc"), dict(count=-5)):
            self.stop(**limits)
            self.round(context)
            boat.step(10 ** 5)
        self.assertEqual((self.anchors, self.account().caught), ([], 4))

    def test_level_and_coins_are_read_through_their_nodes(self):
        context, boat = self.world()
        self.texts = {"Fishing_Level_Ocr": "Lv.9", "Fishing_Coin_Ocr": "5,528"}
        self.stop(level=10, level_read="Fishing_Level_Ocr", coins=6000, coins_read="Fishing_Coin_Ocr")
        self.round(context)
        self.assertEqual((self.anchors, self.account().caught), ([], 1))         # 都还没到：照钓
        self.assertEqual(self.account().readings, {"level": 9, "coins": 5528})
        self.assertIn("钓鱼等级 9、钓鱼币 5528", self.account().summary())
        self.texts["Fishing_Coin_Ocr"] = "6,010"
        clicks = len(boat.clicks)
        self.round(context)
        self.assertEqual((self.anchors, len(boat.clicks)), ([("FishLoop_Detour", "Fishing_End")], clicks))
        self.assertTrue(any("钓鱼币 6010" in text for text in self.said))

    def test_a_limit_without_a_reading_node_or_without_a_reading_never_stops(self):
        context, boat = self.world()
        self.texts = {"Fishing_Coin_Ocr": "99,999"}
        self.stop(coins=5000)                                                    # 没配读数节点：等于没设
        self.round(context)
        self.stop(coins=5000, coins_read="No_Such_Node")                         # 配了但读不到
        self.round(context)
        self.assertEqual((self.anchors, self.account().caught), ([], 2))
        self.assertEqual(self.recognized.count("Fishing_Coin_Ocr"), 0)

    def test_stop_with_nowhere_to_go_fails_the_action(self):
        self.attach = {"Agt_FishStop_Cfg": {"count": 1}, "Agt_FishRound_Cfg": {"detour": {"stop": ""}}}
        context, boat = self.world()
        self.log.error = self.said.append
        self.assertFalse(self.round(context))                                    # 该停了却没处去：动作失败，不空转
        self.assertEqual(self.account().caught, 1)

    def test_another_task_starts_a_fresh_account(self):
        self.stop(count=1)
        context, boat = self.world()
        self.round(context)
        self.assertEqual(self.account().caught, 1)
        self.anchors.clear()
        self.round(context, task_id=8)                                           # 另一个任务：从 0 数起，照钓
        self.assertEqual(self.sessions.session(8).caught, 1)
        self.assertEqual(boat.fish, ["caught", "caught"])

    def test_report_says_how_it_went(self):
        context, boat = self.world()
        self.round(context)
        self.rounds.FishingReportAction().run(context, self.argv())
        self.assertTrue(any("钓上 1 条" in text and "钓鱼结束" in text for text in self.said))
        self.assertFalse(any("回合，出手" in text for text in self.said))       # 每条鱼的诊断行不上界面


class AshoreTests(FlowCase):
    """在一片海域待满 6 小时，游戏把人送回码头：认出来，指好回去的路，账接着算（2026-12-31 PC 停在了那个弹窗上）。"""

    def setUp(self):
        super().setUp()
        self.attach = {"Agt_FishRound_Cfg": {**pipeline("base")["Agt_FishRound_Cfg"]["attach"], "settle_max": 2}}

    def ashore(self, boat, *seen):
        """船没了：怎么点都回不到待机；seen 是这时候哪几个节点认得到。"""
        boat.state, boat.popup_left = "popup", 10 ** 6
        self.texts.update({name: "" for name in seen})
        self.anchors.clear()

    def test_sent_ashore_the_way_back_leads_to_the_same_sea(self):
        self.spot = "深淵岔口 更改"
        context, boat = self.world()
        self.assertTrue(self.round(context))                                     # 头一竿认出了在哪片海域
        self.ashore(boat, "Fishing_TimeUp", "Fishing_InMap")
        self.assertTrue(self.round(context))
        self.assertEqual(self.anchors, [("FishSpot_Back", "Fishing_EnterFishingSpot_Abyss"), ("FishLoop_Detour", "Fishing_Round_Ashore")])
        line = self.trail("round")[-1]
        self.assertEqual((line["outcome"], line["told"], line["route"], line["steps"][-1]["by"]), ("ashore", "ashore", "ashore", "Fishing_TimeUp"))
        self.assertEqual((self.account().streak, self.account().caught), (0, 1))
        self.assertTrue(list(self.io.KEEP_DIR.glob("*_ashore.png")))             # 没见过的画面留一张整帧
        boat.state = "standby"                                                   # 管路把人送回去了
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, self.account().caught), ("caught", 2))

    def test_back_from_the_dock_the_sea_is_read_again(self):
        """选海域一直没点中时会照默认的启航：回去以后重认一次，不能还当在原来那片。认不出来的话，就还当在原来那片。"""
        for task, (now, want) in enumerate((("冰霜海峽 更改", 3), ("看不清", 4)), 40):
            self.spot = "深淵岔口 更改"
            context, boat = self.world()
            self.assertTrue(self.round(context, task_id=task))
            account = self.sessions.session(task)
            self.assertEqual(account.spot, 4)
            self.ashore(boat, "Fishing_TimeUp")
            self.assertTrue(self.round(context, task_id=task))
            self.assertEqual(self.anchors[0], ("FishSpot_Back", "Fishing_EnterFishingSpot_Abyss"))
            boat.state, self.spot, looks = "standby", now, self.spot_looks
            (self.io.DEBUG_DIR / self.io.TRAIL_NAME).unlink(missing_ok=True)
            self.assertTrue(self.round(context, task_id=task))
            self.assertEqual((account.last, account.spot, self.spot_looks - looks), ("caught", want, 1))
            self.assertEqual([line["spot"] for line in self.trail("fish")], [want])      # 认鱼也换到了那片

    def test_the_dock_counts_even_when_the_popup_is_already_closed(self):
        context, boat = self.world()
        self.ashore(boat, "Fishing_InMap")
        self.assertTrue(self.round(context))
        self.assertEqual(self.account().last, "ashore")
        self.assertEqual(self.anchors, [("FishSpot_Back", ""), ("FishLoop_Detour", "Fishing_Round_Ashore")])     # 不知道原来在哪片：照界面选的去

    def test_any_other_screen_is_still_lost(self):
        context, boat = self.world()
        self.ashore(boat)
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, self.account().streak, self.anchors), ("lost", 1, []))
        self.assertEqual(self.recognized, ["Fishing_TimeUp", "Fishing_InMap"])   # 只在认不出画面之后才问，各问一次
        self.recognized.clear()
        self.attach["Agt_FishRound_Cfg"]["ashore"] = []
        self.assertTrue(self.round(context))
        self.assertEqual((self.account().last, self.recognized), ("lost", []))

    def test_being_sent_ashore_again_and_again_is_stuck(self):
        """回去以后一条都没打完又被送回来，连着三回就停，别一直来回跑。"""
        context, boat = self.world()
        self.ashore(boat, "Fishing_TimeUp")
        for told in ("ashore", "ashore", "ashore", "stuck"):
            self.assertTrue(self.round(context))
            self.assertEqual(self.account().last, told)
        self.assertEqual(self.anchors[-1], ("FishLoop_Detour", "Fishing_Round_Stuck"))


class SpotNodeTests(unittest.TestCase):
    """选海域页那几个节点：排错了次序、漏核对，就会隔着弹窗一直点，或者去错海域。"""

    def setUp(self):
        self.base, self.pc = pipeline("base"), pipeline("pc")
        self.cfg = self.base["Agt_FishRound_Cfg"]["attach"]
        self.maps = json.loads((ROOT / "agent/data/fish_table.json").read_text(encoding="utf-8"))["maps"]

    def test_every_sea_has_its_own_way_back_and_every_detour_clears_the_anchor(self):
        self.assertEqual(set(self.cfg["spots"]), set(self.maps))
        self.assertEqual(len(set(self.cfg["spots"].values())), len(self.maps))
        for name in (*self.cfg["spots"].values(), *self.cfg["ashore"], *self.cfg["detour"].values()):
            self.assertIn(name, self.base)
        for name in self.cfg["detour"].values():
            self.assertEqual(self.base[name]["anchor"], {"FishLoop_Detour": ""}, name)

    def test_popups_are_looked_for_before_the_button_behind_them(self):
        entry = self.base["Fishing_Entry"]["next"]
        self.assertLess(entry.index("[JumpBack]Fishing_TimeUp"), entry.index("Fishing_InMap"))
        sail = self.base["Fishing_SetSail"]["next"]
        self.assertLess(sail.index("[JumpBack]Fishing_SetSail_LowLevel"), sail.index("Fishing_SetSail"))
        self.assertEqual(self.base["Fishing_InMap"]["next"], ["Fishing_InMap", "[Anchor]FishSpot_Back", "Fishing_MapNavigate"])
        for name in ("Fishing_TimeUp", "Fishing_InMap", "Fishing_SetSail"):      # 会一直重点的，都有死循环闸
            self.assertGreaterEqual(self.base[name]["max_hit"], 20, name)

    def test_the_seas_on_the_left_are_checked_by_name_before_setting_sail(self):
        """拖地图 → 点名牌上的字 → 右栏标题对上才出航；没对上从头再来，次数有限，最后宁可不去也不去错。"""
        for number, key in (("4", "Abyss"), ("5", "Atlantis"), ("7", "Sky")):
            enter = f"Fishing_EnterFishingSpot_{key}"
            drag, pick, check = self.base[enter], self.base[f"{enter}_Pick"], self.base[f"{enter}_Ck"]
            self.assertEqual((self.cfg["spots"][number], drag["action"], drag["next"]), (enter, "Swipe", [f"{enter}_Pick"]))
            self.assertGreaterEqual(drag["end_hold"], 300)                       # 到头停一下再松手，不让地图滑出去
            self.assertGreater(drag["end"][0], drag["begin"][0])                 # 手指往右上拖，地图才停到左下角
            self.assertLess(drag["end"][1], drag["begin"][1])
            self.assertTrue(8 <= drag["max_hit"] <= 20)                          # 有界，但要熬得过一阵丢点击：PC 实测连丢过 4 下、约 20 秒，给 3 回时没选中过
            self.assertEqual((pick["next"], pick["on_error"]), ([f"{enter}_Ck", "Fishing_SpotLocked"], [enter, "Fishing_SpotMiss"]))
            self.assertEqual((check["next"], check["custom_action"], check["custom_action_param"]), (["Fishing_SetSail"], "ClearNodeHitCount", {"node_name": enter}))
            for pack, right in ((self.base, 830), (self.pc, 905)):               # 点在地图上，没点到右栏去
                name, icon = pack[f"{enter}_Pick"]["any_of"]
                self.assertEqual((name["recognition"], icon["recognition"]), ("OCR", "DirectHit"))       # 先认字；读不出来才点图标
                for x, y, w, h in (name["roi"], icon["roi"]):
                    self.assertTrue(0 < x and x + w < right and 0 < y and y + h < 640, (key, right))
                self.assertLessEqual(name["roi"][2] * name["roi"][3], 100 * 30)  # 灰字要框紧：PC 的「亞特蘭蒂斯」放到 110×32 就读不出来
                self.assertEqual(self.named(name["expected"]), {number})
            self.assertEqual(self.named(check["expected"]), {number})            # 只认得出这一片
            for words in (check["expected"], self.base[f"{enter}_Pick"]["any_of"][0]["expected"]):
                self.assertTrue(all(any(re.search(one, name) for one in words) for name in self.maps[number]), key)      # 简繁都认得

    def named(self, words):
        return {n for n, names in self.maps.items() for name in names if any(re.search(one, name) for one in words)}

    def test_a_locked_sea_stops_there_and_never_buys_the_permit(self):
        """没解锁的海域右下是「购买进入许可证」，同一个位置、要花钱：认出来就报一声停下，不点任何东西。"""
        node = self.base["Fishing_SpotLocked"]
        self.assertEqual((node["custom_action"], "next" in node, "target" in node), ("FishingReport", False, False))
        self.assertTrue(all(any(re.search(one, text) for one in node["expected"]) for text in ("未解锁", "未解鎖")))
        for pack in (self.base, {**self.base, **{k: {**self.base.get(k, {}), **v} for k, v in self.pc.items()}}):
            for text in ("购买进入许可证2500", "購買進入許可證20000", "入許可證10"):
                self.assertFalse(any(re.search(one, text) for one in pack["Fishing_SetSail"]["expected"]), text)
        for key in ("Shallow", "Frost", "Abyss_Pick", "Atlantis_Pick", "Sky_Pick"):
            self.assertIn("Fishing_SpotLocked", self.base[f"Fishing_EnterFishingSpot_{key}"]["next"], key)

    def test_the_menu_offers_every_sea_and_each_choice_goes_to_its_own(self):
        """界面「钓鱼地点」：六片都在、名字是官方名、各去各的；和被送回码头后走的是同一组节点。"""
        cases = interface()["option"]["钓鱼地点"]["cases"]
        number = {names[0]: n for n, names in self.maps.items()}
        self.assertEqual([c["name"] for c in cases], list(number))
        for case in cases:
            self.assertEqual(case["pipeline_override"], {"Fishing_MapNavigate": {"next": [self.cfg["spots"][number[case["name"]]]]}}, case["name"])
            self.assertTrue(case["label"].startswith(case["name"]), case["label"])

    def test_the_seas_in_plain_sight_are_checked_too_but_never_blocked(self):
        """浅岸、寒霜海峡：点了没选中就再点，不然会去默认的烟波湖；一直对不上照旧出航，别把原来走得通的卡住。"""
        for number, key in (("2", "Shallow"), ("3", "Frost")):
            enter = f"Fishing_EnterFishingSpot_{key}"
            self.assertEqual((self.cfg["spots"][number], self.base[enter]["next"]), (enter, [f"{enter}_Ck", "Fishing_SpotLocked", enter, "Fishing_SetSail"]))
            self.assertTrue(10 <= self.base[enter]["max_hit"] <= 20)            # 一回约 1.5 秒；PC 一阵丢点击实测有 25 秒，原来 5 回只熬 7 秒，会去错到烟波湖
            check = self.base[f"{enter}_Ck"]
            self.assertEqual((check["next"], check["custom_action_param"]), (["Fishing_SetSail"], {"node_name": enter}))
            named = {n for n, names in self.maps.items() for name in names if any(re.search(one, name) for one in check["expected"])}
            self.assertEqual(named, {number})
            self.assertTrue(all(any(re.search(one, name) for one in check["expected"]) for name in self.maps[number]))


class SellNodeTests(unittest.TestCase):
    """卖鱼链：哪一下点击丢了都接得回来，次数有限，最后总能回到船上。整条链带丢点击、慢画面的推演在 priv 的 verify/sell_chain。"""

    STEPS = ("SellFish_Start", "SellFish_Shop", "SellFish_SellModOn", "SellFish_SwichAll", "SellFish_ActionButt", "SellFish_ActionButt_Ck")

    def setUp(self):
        self.base = pipeline("base")
        self.sell = {k: v for k, v in self.base.items() if k.startswith("SellFish_")}

    def test_a_step_that_gets_nowhere_is_picked_up_from_where_the_screen_is(self):
        """每一步只往前走；没等到下一步就去 Hub 看现在停在哪。不许自己重点自己：画面其实已经变了时，会点到别的键上。"""
        for name in self.STEPS:
            node = self.sell[name]
            self.assertEqual(node["on_error"][0], "SellFish_Hub", name)
            self.assertNotIn(name, node["next"])
            self.assertTrue(2000 <= node["timeout"] <= 10000, name)              # 默认的 20 秒太久
            self.assertNotIn("max_hit", node, name)                              # 同一个任务里要卖好几次，次数只数在 Hub 上
        hub = self.sell["SellFish_Hub"]
        self.assertEqual(set(hub["next"]), {*self.STEPS} - {"SellFish_SellModOn"})       # 每种画面都有人接（有没有鱼由 Shop 分）
        self.assertTrue(3 <= hub["max_hit"] <= 20)
        self.assertEqual(self.sell["SellFish_Left"]["custom_action_param"]["node_name"], [n for n, d in self.sell.items() if "max_hit" in d])
        self.assertNotIn("next", self.sell["SellFish_Left"])                     # 链尾：退回调用方

    def test_what_shows_through_a_popup_is_looked_for_after_the_popup(self):
        """确认框后面变暗的店名、返回键照样认得到：先认到返回键就会把框点掉，鱼一条没卖、人还在店里。"""
        order = self.sell["SellFish_Hub"]["next"]
        self.assertEqual(order[0], "SellFish_ActionButt_Ck")
        self.assertLess(order.index("SellFish_SwichAll"), order.index("SellFish_ActionButt"))        # 后者开关关着也认得到：排反了就一直不去点全选
        self.assertGreater(order.index("SellFish_Shop"), max(order.index(n) for n in ("SellFish_ActionButt", "SellFish_SwichAll")))
        self.assertEqual(self.sell["SellFish_ActionButt_Ck"]["next"], ["SellFish_Sold"])
        for name, node in self.sell.items():
            if "SellFish_End" in node.get("next", []):
                self.assertIn(name, ("SellFish_Sold", "SellFish_Step2_NoFish", "SellFish_AllLocked"))

    def test_locked_fish_are_told_from_a_lost_click_by_what_the_game_answers(self):
        """剩下的鱼全锁着时「全选」点不开，也没有任何提示，看着和点丢了一样：原来绕满 10 圈、75 秒才离店（2027-01-01 安卓实机）。
        改成开没开都点 ✓，看游戏回不回「请选择道具后重新尝试」。光数 3 回不够：2027-01-02 PC 上两条都没锁，点全选 3 下都丢、点 ✓ 3 下都送到了；
        所以还要看头一条鱼的卡片是不是盖着锁（左上角灰度：锁着 116，没锁 200，选中 138，两端实机量的）。"""
        ok, none, locked = (self.sell[f"SellFish_{n}"] for n in ("ActionButt", "NonePicked", "AllLocked"))
        self.assertEqual(self.sell["SellFish_SwichAll"]["next"], ["SellFish_ActionButt"])
        for pack in (self.base, pipeline("pc")):
            self.assertEqual(pack["SellFish_ActionButt"]["any_of"][1:], ["SellFish_SwichAll"])       # 开关关着也点
        self.assertEqual(ok["next"], ["SellFish_ActionButt_Ck", "SellFish_NonePicked", "SellFish_AllLocked"])
        self.assertEqual((none["max_hit"], none["next"]), (2, ["SellFish_SwichAll", "SellFish_ActionButt"]))
        self.assertEqual(locked["next"], ["SellFish_End"])
        for pack in (self.base, pipeline("pc")):
            said, card = pack["SellFish_AllLocked"]["all_of"]
            self.assertEqual((said, card["recognition"], card["method"]), ("SellFish_NonePicked", "ColorMatch", 6))
            self.assertTrue(card["lower"][0] < 110 and 121 < card["upper"][0] < 136, card)         # 锁着的认，没锁的、选中的都不认
            self.assertTrue(0.3 < card["count"] / (card["roi"][2] * card["roi"][3]) < 0.7, card)
        self.assertLessEqual(ok["post_delay"], 1500)                             # 那句话点下 2.6 秒后就没了，得在这之前看两眼

    def test_the_confirm_key_is_not_mistaken_for_the_line_above_it(self):
        """「……是否确认出售所有所选道具？」那行安卓下沿在 y 405：识别区切进去半截，会读成「确认售……」，点到字上去（2027-01-01 离线碰到过）。"""
        node = self.sell["SellFish_ActionButt_Ck"]
        self.assertGreaterEqual(node["roi"][1], 410)
        for text, hit in (("确认", True), ("確認", True), ("确认售月开远道", False), ("是否确认出售所有所选道具？", False)):
            self.assertEqual(any(re.search(one, text) for one in node["expected"]), hit, text)

    def test_every_sale_ends_off_the_shop_and_no_route_is_listed_twice(self):
        for name, node in self.sell.items():
            self.assertFalse(set(node.get("next", [])) & set(node.get("on_error", [])), name)         # 项目规矩：next 与 on_error 不指同一个目标
            for one in node.get("next", []) + node.get("on_error", []):
                self.assertTrue(one in self.base or one == "Global_Null", one)
        for name in self.STEPS[1:] + ("SellFish_Hub",):                          # 次数用完：离店
            self.assertIn("SellFish_End", self.sell[name]["on_error"], name)
        for pack in ("pc", "playcover"):                                         # 覆盖包只换位置、模板、文字，不改走法
            for name, node in pipeline(pack).items():
                if name.startswith("SellFish_"):
                    self.assertFalse({"next", "on_error", "max_hit", "timeout"} & set(node), (pack, name))
        from_py = load_fishing(types.SimpleNamespace())["round_act"].ROUND_DEFAULTS["sold_by"]
        self.assertTrue(from_py and set(from_py) <= set(self.sell))

    def test_the_shop_texts_are_read_in_both_scripts(self):
        for name, texts, others in (("SellFish_Step2_NoFish", ("没有可出售的道具。", "沒有可販售的道具。"), ("販售所有選定的道具？", "请选择要出售的道具。")),
                                    ("SellFish_NonePicked", ("请选择道具后重新尝试。", "請選擇道具後重新嘗試。"), ("请选择要出售的道具。", "請選擇欲販售的道具。"))):
            words = self.sell[name]["expected"]
            self.assertTrue(all(any(re.search(one, text) for one in words) for text in texts), name)
            self.assertFalse(any(re.search(one, text) for one in words for text in others), name)


class PackTests(unittest.TestCase):
    """各端走的是不是同一条钓鱼循环。覆盖包里抄一份 next，base 一改它就成了旧快照，框架也不报错：
    iOS 2027-01-02 迁过来之前就是这样，入口每改一次都要跟着手抄一次。"""

    OVERLAYS = ("pc", "playcover")

    def setUp(self):
        self.base = pipeline("base")

    def merged(self, pack):
        return {**self.base, **{k: {**self.base.get(k, {}), **v} for k, v in (pipeline(pack) if pack else {}).items()}}

    def test_every_pack_walks_the_same_loop(self):
        """覆盖包只许换位置、模板、门槛、颜色、文字和参数，走哪一步、点几下、等多久都照 base。"""
        allowed = {"desc", "roi", "target", "template", "threshold", "green_mask", "expected", "recognition", "any_of", "all_of", "method", "lower", "upper", "count", "attach"}
        for pack in self.OVERLAYS:
            for name, node in pipeline(pack).items():
                self.assertIn(name, self.base, (pack, name))                     # base 里没有的，就是没人接的孤儿
                self.assertLessEqual(set(node), allowed, (pack, name))
                self.assertEqual(node.get("recognition", self.base[name].get("recognition")), self.base[name].get("recognition"), (pack, name))
        for pack in (None, *self.OVERLAYS):
            nodes = self.merged(pack)
            self.assertEqual(nodes["Fishing_Start"]["next"][-1], "Fishing_Loop", pack)
            acts = {n["custom_action"] for n in nodes.values() if n.get("custom_action", "").startswith(("Fishing", "HoldCast"))}
            self.assertEqual(acts, {"FishingRound", "FishingReport"}, pack)      # 正式流程只用这两个动作

    def test_ios_tells_standby_by_the_hook_and_keeps_what_was_measured_there(self):
        """iOS 的钓鱼界面和安卓一样，只有这几处的认法照友军在真机上量的另写（PR #449），别的都跟 base。"""
        ios = pipeline("playcover")
        self.assertEqual(set(ios), {"Rec_Fishing_UI_Tpl", "SellFish_Start", "SellFish_Shop", "SellFish_SwichAll"})
        self.assertEqual(ios["SellFish_Start"]["any_of"], ["Fishing_Already_Setsail"])      # 卖鱼图标有没有只差 0.03 分，认不准
        self.assertTrue(0.303 < ios["Rec_Fishing_UI_Tpl"]["threshold"] < 0.68)              # 夜里最低 0.680，商店页 0.303
        self.assertTrue({"商店", "钓鱼包", "釣魚背包"} <= set(ios["SellFish_Shop"]["expected"]))
        off = ios["SellFish_SwichAll"]
        self.assertEqual(off["method"], 4)                                                  # base 是 HSV：不写明就把 RGB 当 HSV 解
        for rgb, hit in (((253, 253, 253), True), ((181, 215, 255), False)):                # iOS 实测：关着、开着
            self.assertEqual(all(lo <= v <= hi for v, lo, hi in zip(rgb, off["lower"], off["upper"])), hit, rgb)


class SeeTests(unittest.TestCase):
    def setUp(self):
        self.see = load_fishing(types.SimpleNamespace(info=print, warning=print, error=print, debug=lambda m: None))["see"]
        self.rng = np.random.default_rng(11)

    def brute(self, patch, bgr, used):
        """照定义老老实实算一遍：模板、窗口各自按通道减掉掩码内的均值，再求归一化相关。"""
        h, w = used.shape
        t = bgr.astype(np.float64)
        t = (t - (t * used[..., None]).sum(axis=(0, 1)) / used.sum()) * used[..., None]
        out = np.zeros((patch.shape[0] - h + 1, patch.shape[1] - w + 1))
        for row in range(out.shape[0]):
            for col in range(out.shape[1]):
                win = patch[row:row + h, col:col + w].astype(np.float64)
                win = (win - (win * used[..., None]).sum(axis=(0, 1)) / used.sum()) * used[..., None]
                bottom = np.sqrt((win ** 2).sum() * (t ** 2).sum())
                out[row, col] = (win * t).sum() / bottom if bottom > 0 else 0.0
        return out

    def test_scores_match_the_definition_with_and_without_a_mask(self):
        for green in (False, True):
            bgr = self.rng.integers(0, 256, size=(9, 7, 3), dtype=np.uint8)
            if green:
                bgr[self.rng.random((9, 7)) < 0.4] = (0, 255, 0)
            used = ~((bgr[..., 0] == 0) & (bgr[..., 1] == 255) & (bgr[..., 2] == 0)) if green else np.ones((9, 7), dtype=bool)
            patch = self.rng.integers(0, 256, size=(23, 31, 3), dtype=np.uint8)
            patch[5:14, 11:18][used] = bgr[used]                                 # 贴一份上去：这里该是满分
            got = self.see.Template(bgr, green).scores(patch)
            np.testing.assert_allclose(got, self.brute(patch, bgr, used), atol=1e-9)
            self.assertAlmostEqual(float(got[5, 11]), 1.0, places=9)
            self.assertEqual(np.unravel_index(int(np.argmax(got)), got.shape), (5, 11))

    def test_flat_windows_score_zero_and_small_patches_are_refused(self):
        bgr = self.rng.integers(0, 256, size=(6, 6, 3), dtype=np.uint8)
        one = self.see.Template(bgr)
        self.assertTrue(np.all(one.scores(np.full((12, 12, 3), 77, dtype=np.uint8)) == 0.0))
        self.assertIsNone(one.scores(np.zeros((5, 12, 3), dtype=np.uint8)))

    def test_base_nodes_find_the_real_templates_where_they_are_pasted(self):
        frame = self.rng.integers(30, 90, size=(720, 1280, 3), dtype=np.uint8)
        hook, why = self.see.read_spec(NODES["Fishing_Already_Setsail"], ("base",))
        bang, _ = self.see.read_spec(NODES["Detect_Took_Bait"], ("base",))
        self.assertIsNone(why)
        self.assertFalse(hook.best(frame)[2] or bang.best(frame)[2])             # 什么都没贴：都认不到
        paste(frame, HOOK_AT, "Fishhook.png")
        paste(frame, BANG_AT, "Fishing_took_bait_GE.png")
        score, box, ok = hook.best(frame)
        self.assertTrue(ok)
        self.assertGreater(score, 0.99)
        self.assertEqual(box, [*HOOK_AT, 91, 95])
        score, box, ok = bang.best(frame)
        self.assertEqual((ok, box), (True, [*BANG_AT, 17, 49]))

    def test_nodes_that_cannot_be_matched_locally_say_why(self):
        cases = [
            (None, "读不到"),
            ({"recognition": {"type": "OCR", "param": {}}}, "OCR"),
            ({"recognition": {"type": "TemplateMatch", "param": {"roi": "Some_Node", "template": ["Fishhook.png"]}}}, "识别区"),
            ({"recognition": {"type": "TemplateMatch", "param": {"roi": [0, 0, 9, 9], "template": ["Fishhook.png"], "method": 10001}}}, "算法"),
            ({"recognition": {"type": "TemplateMatch", "param": {"roi": [0, 0, 9, 9], "template": ["No_Such.png"]}}}, "找不到"),
            ({"recognition": {"type": "TemplateMatch", "param": {"roi": [0, 0, 9, 9], "roi_offset": [0, 4, 0, 0], "template": ["Fishhook.png"]}}}, "偏移"),
        ]
        for data, word in cases:
            spec, why = self.see.read_spec(data, ("base",))
            self.assertIsNone(spec)
            self.assertIn(word, why)
        flat, why = self.see.read_spec({"recognition": "TemplateMatch", "roi": [1057, 483, 162, 175], "template": "Fishhook.png",
                                        "green_mask": True}, ("base",))          # 扁平写法也认；门槛没写用 0.7
        self.assertEqual((why, flat.thresholds), (None, [0.7]))

    def test_a_grey_cast_key_still_matches_but_is_darker(self):
        """真截图上裁的抛竿键（tools/fixtures/fishing_cast_key，识别区那一块）：灰的照样认成待机，靠图标的亮度分得开。"""
        folder = ROOT / "tools/fixtures/fishing_cast_key"
        spec_of = lambda name, packs: self.see.read_spec({"recognition": "TemplateMatch", "roi": [1057, 483, 162, 175], "template": name,
                                                          "green_mask": True}, packs)[0]
        adb, pc = spec_of("Fishhook.png", ("base",)), spec_of("Fishhook_PC.png", ("pc", "base"))
        for name, spec, low, high in (("adb_grey", adb, 130, 145), ("adb_lit", adb, 220, 240), ("adb_lit_bagfull", adb, 220, 240), ("pc_lit", pc, 220, 240)):
            frame = np.zeros((720, 1280, 3), dtype=np.uint8)
            frame[483:658, 1057:1219] = np.array(Image.open(folder / f"{name}.png").convert("RGB"))[..., ::-1]
            self.assertGreater(spec.best(frame)[0], 0.95, name)
            self.assertTrue(low <= spec.level(frame) <= high, (name, spec.level(frame)))
        self.assertIsNone(adb.level(np.zeros((720, 1280, 3), dtype=np.uint8)))    # 没在待机：不给亮度

    def test_overlay_pack_is_searched_first(self):
        with tempfile.TemporaryDirectory() as root:
            for pack in ("base", "pc"):
                (Path(root) / pack / "image").mkdir(parents=True)
                Image.new("RGB", (4, 4), (10, 20, 30)).save(Path(root) / pack / "image" / "same.png")
            Image.new("RGB", (4, 4)).save(Path(root) / "base" / "image" / "only_base.png")
            self.see._RESOURCE_DIRS = (Path(root),)
            self.assertEqual(self.see.find_image("same.png", ("pc", "base")).parts[-3], "pc")
            self.assertEqual(self.see.find_image("same.png", ("base",)).parts[-3], "base")
            self.assertEqual(self.see.find_image("only_base.png", ("pc", "base")).parts[-3], "base")
            self.assertIsNone(self.see.find_image("nowhere.png", ("pc", "base")))


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.sessions = load_fishing(types.SimpleNamespace(info=print, warning=print, error=print, debug=lambda m: None))["session"]

    def test_parse_number(self):
        for text, value in (("Lv.9", 9), ("5,528", 5528), ("１２", 12), ("759/1208", 759), ("12，345 枚", 12345), ("", None), (None, None), ("abc", None)):
            self.assertEqual(self.sessions.parse_number(text), value, text)

    def test_note_counts_and_reports_stuck(self):
        one = self.sessions.Session(1, started=0.0)
        self.assertEqual(self.sessions.stop_reason(one, {"count": 1}), "")
        self.assertEqual([one.note(o, 3) for o in ("caught", "escaped", "void", "lost", "sold", "error", "nobite")],
                         ["caught", "escaped", "void", "lost", "sold", "error", "nobite"])
        self.assertEqual((one.caught, one.escaped, one.sold, one.rounds, one.streak), (1, 1, 1, 7, 2))
        self.assertEqual(one.note("void", 3), "stuck")
        self.assertEqual(one.note("void", 0), "void")                            # 上限写 0：不报 stuck
        again = self.sessions.Session(2, started=0.0)                            # 刚卖完又满了：链走完了，鱼其实没卖掉，也算没走完
        self.assertEqual([again.note("sold", 3) for _ in range(4)], ["sold", "sold", "sold", "stuck"])
        self.assertEqual([again.note(o, 3) for o in ("caught", "sold", "caught", "sold")] + [again.streak], ["caught", "sold", "caught", "sold", 0])
        dock = self.sessions.Session(3, started=0.0)                             # 被送回码头不算没走完，前面攒的也清掉；一条都没打完又被送回来的才算
        self.assertEqual([dock.note(o, 3) for o in ("void", "void", "ashore", "inboard", "inboard", "caught", "ashore", "ashore", "ashore", "ashore")],
                         ["void", "void", "ashore", "inboard", "inboard", "caught", "ashore", "ashore", "ashore", "stuck"])
        self.assertIn("钓上 1 条、跑了 1 条，卖鱼 1 次", one.summary(now=90.0))
        self.assertIn("钓上 1 条", self.sessions.stop_reason(one, {"count": 1, "minutes": 1}, now=30.0))        # 两条里先到的那条
        self.assertIn("分钟", self.sessions.stop_reason(one, {"count": 0, "minutes": 1}, now=90.0))
        self.assertEqual(self.sessions.stop_reason(one, {"count": 0, "minutes": 0}, now=10 ** 9), "")


if __name__ == "__main__":
    unittest.main()
