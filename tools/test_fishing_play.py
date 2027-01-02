"""钓鱼操作器接到 Maa 的那一层（agent/fishing/ 下的 fishing_io、fishing_play_act、fishing_cast 与 FishingCast 动作）的离线测试。

Run: python -B -m unittest tools.test_fishing_play -v
不用 Maa、设备和网络：maa 的几个模块用桩顶替，控制器接在 tools/fishing_sim.py 的模拟器上，时钟也是模拟器的。
只验这一层自己的事——取帧与点击怎么转给控制器、节点里的参数怎么盖到默认值上、留痕与样本落没落盘、操作器在任务里留不留得住。
"""

import importlib
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "tools"))
from fishing import fishing_operator  # noqa: E402
import fishing_sim as sim  # noqa: E402

PC = dict(grab=(0.174, 0.02), stale=0.02, tap=(0.06, 0.01))
Image.init()          # 先把图片格式登记好：下面换模块表的时候 PIL 不能是半初始化的


class Job:
    def __init__(self, value, ok=True):
        self.value, self.succeeded = value, ok

    def wait(self):
        return self

    def get(self):
        return self.value


class Controller:
    """把控制器的截图与点击接到模拟器上。"""

    def __init__(self, io):
        self.io, self.clicks, self.downs, self.ups = io, [], [], 0
        self.log = []                # 按下、移动、松开各在几时

    def post_screencap(self):
        image = self.io.grab()[0]
        return Job(image, image is not None)

    def post_click(self, x, y):
        self.clicks.append((x, y))
        self.io.tap()
        return Job(None)

    def post_touch_down(self, x, y):
        self.downs.append((x, y))
        self.log.append(("down", self.io.t, (x, y)))
        self.io.touch_down()
        return Job(None)

    def post_touch_move(self, x, y):
        self.log.append(("move", self.io.t, (x, y)))
        return Job(None)

    def post_touch_up(self):
        self.ups += 1
        self.log.append(("up", self.io.t, None))
        self.io.touch_up()
        return Job(None)


class AgentTasker:
    """照 Agent 子进程里的样子交控制器：每取一次 controller 给一个新代理，上一个随即作废（MaaFramework 的
    RemoteTasker::controller() 每次重建代理、释放旧的，v5.14.3）。存着旧代理再用就报错。
    2026-12-12 实机：一竿开头存下的控制器，抛竿时又取了一次，抛完截图用的还是开头那个，请求里控制器编号是空的，py 卡死。
    同进程跑框架时每次给的都是同一个控制器，真框架空跑也测不出来。"""

    def __init__(self, controller):
        self.real, self.stopping, self.proxy = controller, False, None

    @property
    def controller(self):
        if self.proxy is not None:
            self.proxy.dead = True
        self.proxy = ControllerProxy(self.real)
        return self.proxy


class ControllerProxy:
    def __init__(self, real):
        self.real, self.dead = real, False

    def __getattr__(self, name):
        if self.dead:
            raise RuntimeError(f"拿作废的控制器代理调 {name}：之后又取过一次 tasker.controller")
        return getattr(self.real, name)


class Clock:
    """顶替动作模块里的 time：走模拟器的虚拟时钟。"""

    def __init__(self):
        self.io = None

    def perf_counter(self):
        return self.io.now()

    def sleep(self, seconds):
        self.io.sleep_until(self.io.now() + seconds)

    def time(self):
        return 1765000000.0 + self.io.now()

    def strftime(self, fmt):
        return f"t{int(self.io.now() * 1000):07d}"

    def monotonic(self):
        return self.io.now()


def load_fishing(log):
    """在 maa 与 utils 的桩底下把 agent/fishing/ 里接框架的几个模块重新导入一遍，返回 {模块短名: 模块}。
    每次都是新的模块对象：任务的账、操作器这些模块级的状态不会从上一个测试带过来。"""
    names = ("maa", "maa.agent", "maa.agent.agent_server", "maa.context", "maa.custom_action", "utils")
    modules = {name: types.ModuleType(name) for name in names}
    modules["maa.agent.agent_server"].AgentServer = types.SimpleNamespace(custom_action=lambda name: lambda cls: cls)
    modules["maa.context"].Context = object
    modules["maa.custom_action"].CustomAction = type("CustomAction", (), {"RunArg": object})
    modules["utils"].mfaalog = log
    loaded = {}
    with patch.dict(sys.modules, modules):
        for short in ("io", "cast", "session", "see", "play_act", "round_act"):
            loaded[short] = importlib.import_module(f"fishing.fishing_{short}")
    return loaded


class FishingPlayTests(unittest.TestCase):
    def setUp(self):
        self.log = types.SimpleNamespace(info=lambda m: None, warning=lambda m: None, error=self.fail, debug=lambda m: None)
        self.mods = load_fishing(self.log)
        self.io, self.play, self.casting, self.rounds = (self.mods[n] for n in ("io", "play_act", "cast", "round_act"))
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.io.DEBUG_DIR = Path(self.dir.name)
        self.io.KEEP_DIR = Path(self.dir.name) / "fishing_operator"
        self.clock = Clock()
        for module in self.mods.values():
            if hasattr(module, "time"):
                module.time = self.clock
        self.rng = np.random.default_rng(3)
        self.attach = {}

    def fish(self, hp=2, **game_args):
        """摆好一条鱼，返回 (context, 控制器, 游戏)。"""
        game = sim.Game(self.rng, t_bar=1.0, hp=hp, rounds=None, **game_args)
        io = sim.SimIO(game, self.rng, **PC)
        self.clock.io = io
        controller = Controller(io)
        tasker = AgentTasker(controller)
        self.asked, self.echoes = [], []

        def node(name):
            self.asked.append(name)
            return types.SimpleNamespace(attach=self.attach)

        def recognize(name, image, pipeline_override=None):
            self.echoes.append((name, image.shape, pipeline_override[name]))

        context = types.SimpleNamespace(tasker=tasker, get_node_object=node, run_recognition=recognize)
        return context, controller, game

    def argv(self, task_id=7, **params):
        return types.SimpleNamespace(custom_action_param=json.dumps(params), task_detail=types.SimpleNamespace(task_id=task_id))

    def trail(self):
        path = self.io.DEBUG_DIR / self.io.TRAIL_NAME
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def cast_frame(self, share):
        """抛竿键一带的画面：蓄力弧从起点填到 share。"""
        cfg = self.casting.CAST_DEFAULTS
        cx, cy, r, a0, a1 = cfg["arc"]
        image = np.zeros((720, 1280, 3), dtype=np.uint8)
        image[:] = (160, 150, 60)
        for i, a in enumerate(np.arange(a0, a1 + 0.5, 0.25)):
            lit = i < share * ((a1 - a0) / 0.25 + 1)
            for rr in np.arange(r - 8, r + 8.5, 0.5):
                x, y = int(round(cx + rr * np.cos(np.radians(a)))), int(round(cy + rr * np.sin(np.radians(a))))
                image[y, x] = (30, 230, 120) if lit else (90, 80, 40)     # 填上的绿（BGR）、没填的暗青
        return image

    def cast(self, shares, **params):
        """按住期间每取一帧，蓄力条走到 shares 里的下一格。返回 (动作的返回值, 按下抬起的记录, 取了几帧)。"""
        frames, events = iter(shares), []
        game = sim.Game(self.rng, t_bar=1.0, rounds=None)
        self.clock.io = sim.SimIO(game, self.rng, **PC)
        taken = []

        def screencap():
            self.clock.io.sleep_until(self.clock.io.now() + 0.02)
            share = next(frames, shares[-1])
            taken.append(share)
            return Job(None, False) if share is None else Job(self.cast_frame(share))         # None：这一下截图失败

        controller = types.SimpleNamespace(post_touch_down=lambda x, y: (events.append(("down", x, y)), Job(None))[1],
                                           post_touch_up=lambda: (events.append(("up",)), Job(None))[1], post_screencap=screencap)
        context = types.SimpleNamespace(tasker=AgentTasker(controller),
                                        get_node_object=lambda name: types.SimpleNamespace(attach=self.attach))
        return self.rounds.FishingCastAction().run(context, self.argv(**params)), events, taken

    def test_cast_level_reads_how_full_the_arc_is(self):
        for share in (0.0, 0.3, 0.62, 1.0):
            self.assertAlmostEqual(self.casting.cast_level(self.cast_frame(share), self.casting.CAST_DEFAULTS), share, delta=0.02)

    def last_cast(self):
        return [line for line in self.trail() if line["k"] == "cast"][-1]

    def test_cast_taps_by_default(self):
        ok, events, taken = self.cast([0.1, 0.2])
        self.assertTrue(ok)
        self.assertEqual(events, [("down", 1130, 570), ("up",)])
        self.assertEqual(taken, [])                                               # 轻点：不看蓄力条

    def test_cast_lets_go_just_before_the_arc_is_full(self):
        """蓄力条 0.4 秒就涨满、到顶立刻回落：等看到涨满再松，生效时已经落下去了。所以正在涨、再过 lead 秒就到时就松。"""
        ok, events, taken = self.cast([0.0, 0.0, 0.1, 0.25, 0.4, 0.55, 0.7, 0.85, 1.0, 0.9, 0.7], level=1.0)
        self.assertEqual((events[0][0], events[-1][0], len(events)), ("down", "up", 2))
        cast = self.last_cast()
        self.assertEqual(cast["want"], 1.0)
        self.assertGreaterEqual(cast["got"], 0.7)                                 # 松手那一帧还没到顶
        self.assertLess(cast["got"], 0.96)
        self.assertGreaterEqual(cast["got"] + cast["rate"] * cast["lead"], 0.96)  # 但按涨速算，生效时到了
        self.assertTrue(cast["after"])                                            # 松手后接着看了一阵

    def test_cast_does_not_let_go_on_the_way_down(self):
        missed = [0.0, 0.3, 0.6, 0.55, 0.4, 0.1, 0.0, 0.0, 0.2, 0.5, 0.8, 1.0]     # 头一趟没等到快满就开始回落（漏了几帧）
        ok, events, taken = self.cast(missed, level=1.0)
        levels = [v for _, v in self.last_cast()["curve"]]
        self.assertGreaterEqual(len(levels), 11)                                   # 回落时不松，等第二趟快涨满
        self.assertGreaterEqual(levels[-1], 0.8)

    def test_cast_setting_registered_for_the_task_is_used_by_later_casts(self):
        ok, events, taken = self.cast([0.5], set={"level": 1.0})
        self.assertEqual((ok, events), (True, []))                                # 只登记，不抛
        ok, events, taken = self.cast([0.2, 0.5, 0.8, 0.9, 0.9])                   # 没写 level：用登记的 1.0
        self.assertTrue(self.last_cast()["curve"])
        ok, events, taken = self.cast([0.2, 0.5], task_id=8)                       # 别的任务不受影响
        self.assertEqual(taken, [])

    def test_cast_lets_go_when_the_arc_never_rises(self):
        """背包满了（或正赶上转场）按不上：弧一直不涨。以前按满 6 秒才松，「背包已满」那行字早没了；现在 1 秒没动就松。"""
        ok, events, taken = self.cast([0.0] * 400, level=1.0)
        cast = self.last_cast()
        self.assertTrue(ok)
        self.assertEqual(events[-1], ("up",))
        self.assertTrue(cast.get("dead"))
        self.assertLess(cast["held"], 1.6)
        self.assertLess(len(taken), 120)
        ok, events, taken = self.cast([0.0, 0.0, 0.1, 0.25, 0.4, 0.55, 0.7, 0.85, 1.0, 0.9, 0.7], level=1.0)
        self.assertNotIn("dead", self.last_cast())                                # 正常涨起来的不受影响
        # 12-16 PC：没按上，但开头两帧有团蓝光落在弧的起头、读成 0.064。「一点没涨」不成立，又按满了 6 秒
        ok, events, taken = self.cast([0.0, 0.064, 0.064] + [0.0] * 400, level=1.0)
        cast = self.last_cast()
        self.assertTrue(cast.get("dead"))
        self.assertLess(cast["held"], 1.6)

    def test_cast_lets_go_when_the_arc_vanishes(self):
        ok, events, taken = self.cast([0.3, 0.6] + [0.0] * 80, level=1.0)          # 弧不见了：游戏自己抛出去了，0.6 秒后松手
        self.assertLess(len(self.last_cast()["curve"]), 45)
        self.assertEqual(events[-1], ("up",))

    def test_cast_lets_go_when_no_picture_comes(self):
        """按住时一直取不到图：看不见蓄力弧，1 秒就松，别按满 6 秒。竿可能已经抛出去了，所以不算「没按上」，留给等咬钩那一步照画面认。"""
        for shares in ([None] * 400, [0.0, 0.1, 0.25] + [None] * 400):
            ok, events, taken = self.cast(shares, level=1.0)
            cast = self.last_cast()
            self.assertEqual((ok, events[-1], cast.get("unseen"), cast.get("dead")), (True, ("up",), True, None))
            self.assertLess(cast["held"], 1.6)
        said = []
        self.log.info = said.append
        self.cast([None] * 400, level=1.0)
        self.assertTrue(any("取不到图" in text for text in said), said)
        ok, events, taken = self.cast([0.0, None, 0.1, 0.25, None, None, 0.4, 0.55, 0.7, 0.85, 1.0, 0.9, 0.7], level=1.0)
        cast = self.last_cast()
        self.assertNotIn("unseen", cast)                                          # 零星丢几帧不算，照常蓄满
        self.assertGreaterEqual(cast["got"], 0.7)

    def test_cast_keeps_the_frames_when_asked(self):
        self.cast([0.2, 0.5, 0.8, 1.0], level=1.0, keep=True)
        self.assertGreaterEqual(len(list(self.io.KEEP_DIR.glob("cast_*.png"))), 3)

    def test_plays_one_fish_and_writes_the_trail(self):
        context, controller, game = self.fish()
        self.assertTrue(self.play.FishingOperatorAction().run(context, self.argv()))
        lines = self.trail()
        self.assertEqual((lines[0]["k"], lines[0]["task"], lines[0]["watch"]), ("fish", 7, False))
        self.assertNotIn("ctrl", lines[0])                                      # 桩控制器不报信息：不记，也不出错
        self.assertEqual((lines[-1]["k"], lines[-1]["result"]), ("end", "ended"))
        self.assertEqual(len(controller.clicks), lines[-1]["taps"])
        self.assertGreater(lines[-1]["taps"], 0)
        self.assertEqual(set(controller.clicks), {self.io.TAP_POINT})
        self.assertIsNotNone(game.gone)
        self.assertEqual(set(self.asked), {"Agt_FishOperator_Cfg", "Agt_FishRound_Cfg"})
        self.assertEqual(self.echoes, [])                                       # 没要调试图就不多跑识别

    def test_an_odd_type_in_the_trail_does_not_cut_it_short(self):
        """留痕里混进 numpy 的类型：换成普通的数接着写，后面的行不受牵连（2026-12-29 安卓 27 条鱼的留痕断在这上面）。"""
        self.io.write_trail([{"k": "res", "used": np.bool_(True), "n": np.int64(3), "x": np.array([1.5, 2.0]), "who": self.io.KEEP_DIR}, {"k": "end"}])
        first, last = self.trail()
        self.assertEqual((first["used"], first["n"], first["x"], first["who"]), (True, 3, [1.5, 2.0], str(self.io.KEEP_DIR)))
        self.assertEqual(last, {"k": "end"})

    def test_press_hold_goes_down_then_up_instead_of_clicking(self):
        """节点里写了 press_hold：每一击是 touch_down、按住、touch_up，不走框架的点击。"""
        self.attach = {"press_hold": 0.05}
        context, controller, game = self.fish()
        self.assertTrue(self.play.FishingOperatorAction().run(context, self.argv()))
        lines = self.trail()
        end = lines[-1]
        self.assertEqual((end["k"], end["result"]), ("end", "ended"))
        self.assertGreater(end["taps"], 0)
        self.assertEqual(controller.clicks, [])
        self.assertEqual((len(controller.downs), controller.ups), (end["taps"], end["taps"]))
        self.assertEqual(set(controller.downs), {self.io.TAP_POINT})
        taps = [line for line in lines if line["k"] == "tap"]
        self.assertTrue(all(line["submit"] - line["held"] >= 0.05 - 2e-4 for line in taps))     # 留痕里看得出按住了多久
        self.assertIsNotNone(game.gone)

    def test_the_line_of_a_fish_says_how_many_presses_were_refused(self):
        """框架报没按下去的（PC 上没有管理员权限、前台又是管理员窗口时全被拒），收尾那句说得出有几下；原来只看得见出手数对不上。"""
        for hold, post in ((0.05, "post_touch_down"), (None, "post_click")):
            for refused in (0, 3):
                self.attach, told = {"press_hold": hold}, []
                self.log.debug = told.append
                context, controller, _ = self.fish(hp=6)
                works, turns = getattr(controller, post), iter([False] * refused)
                setattr(controller, post, lambda x, y: works(x, y) if next(turns, True) else Job(None, False))
                self.assertTrue(self.play.FishingOperatorAction().run(context, self.argv()))
                line, = (text for text in told if "回合，出手" in text)
                self.assertEqual(("没按下去" in line, "没按下去 3 下" in line), (refused > 0, refused > 0), (hold, line))

    def test_a_long_press_keeps_looking_until_it_lets_go(self):
        """绿区要按住四分之一秒：在录像的话这一段正是要看的，按住的时候接着取帧，到点松开；取帧出了错也要松开。
        不录像就不取帧，取一帧要 0.17 秒的机器录着像也不因此松晚。"""
        context, controller, _ = self.fish()
        self.clock.io.grab_cost = (0.017, 0.001)
        reel = {"frames": [], "req": [], "got": [], "box": None, "begin": None}
        io = self.io.MaaIO(context, self.io.operator_config(context), "t", reel=reel)
        until = io.now() + 0.3
        t_down, t_held, t_up, _, ok = io.press(until, 0.0, watch=True)
        self.assertTrue(ok)
        self.assertAlmostEqual(t_up, until, delta=0.01)
        self.assertGreaterEqual(len([t for t in reel["got"] if t_held <= t <= t_up]), 10)
        self.assertEqual((len(controller.downs), controller.ups), (1, 1))
        self.clock.io.grab_cost = (0.17, 0.02)
        seen, until = len(reel["got"]), io.now() + 0.25
        self.assertAlmostEqual(io.press(until, 0.0, watch=True)[2], until, delta=0.01)
        self.assertEqual(len(reel["got"]), seen + 1)

        def boom():
            raise RuntimeError("停")

        io.grab = boom
        with self.assertRaises(RuntimeError):
            io.press(io.now() + 1.0, 0.0, watch=True)
        self.assertEqual((len(controller.downs), controller.ups), (3, 3))
        io.reel, until = None, io.now() + 0.25
        self.assertAlmostEqual(io.press(until, 0.0, watch=True)[2], until, delta=0.01)      # 没在录像：一帧都没取，不然就炸了

    def test_the_hold_zone_is_pressed_at_both_ends_unless_switched_off(self):
        """绿区按住松开：两端的节点里都开着（PC 不另写，沿用安卓的），正式任务不录像也照样按；关掉就一次都不按。"""
        from fishing import fishing_species
        base, pc = (json.loads((ROOT / f"assets/resource/{pack}/pipeline/Fishing.json").read_text(encoding="utf-8"))[self.io.CFG_NODE]["attach"]
                    for pack in ("base", "pc"))
        night = types.SimpleNamespace(time=lambda: 3600.0 * 9 + 2400)                # 布兰什只在夜里出
        for task, attach, opened in ((7, {**base, **pc}, True), (8, {**base, **pc, "hold_try": False}, False)):       # 模拟器的画面是 PC 的几何
            self.attach = attach
            context, controller, game = self.fish(hp=9999, seconds=22.3, fish_hp=6200, speed=0.75 * 1.06 * (sim.HI - sim.LO), width=(108, 108),
                                                  yellow=(18, 20), hold=0.5, miss_cost=1.7)
            self.clock.io.grab_cost = (0.03, 0.003)
            context.run_recognition = lambda name, image: types.SimpleNamespace(all_results=[types.SimpleNamespace(text="6200CM")])
            with patch.object(fishing_species, "time", night):
                self.assertTrue(self.play.FishingOperatorAction().run(context, self.argv(task_id=task)))
            fish = [line for line in self.trail() if line["k"] == "end"][-1]
            held = [what for _, what in game.log].count("held")
            self.assertEqual((fish["holds"] > 0, held > 0), (opened, opened), (fish, held))
            self.assertGreaterEqual(held, fish["holds"] - 1)

    def test_balls_are_popped_at_both_ends_unless_switched_off(self):
        """顺路点破泡泡球：两端的节点里都开着（PC 不另写，沿用安卓的），正式任务不录像也照样点，点的都破；关掉就只是让开它。"""
        from fishing import fishing_species
        base, pc = (json.loads((ROOT / f"assets/resource/{pack}/pipeline/Fishing.json").read_text(encoding="utf-8"))[self.io.CFG_NODE]["attach"]
                    for pack in ("base", "pc"))
        night = types.SimpleNamespace(time=lambda: 3600.0 * 9 + 2400)                # 桶眼鱼只在夜里出
        for task, attach, opened in ((7, {**base, **pc}, True), (8, {**base, **pc, "bubble_pop": False}, False)):   # 模拟器的画面是 PC 的几何
            self.attach = attach
            context, controller, game = self.fish(hp=9999, seconds=22.3, fish_hp=2600, speed=0.98 * 1.06 * (sim.HI - sim.LO), bubble=(2.0, 5.0, 1.1))
            self.clock.io.grab_cost = (0.03, 0.003)
            context.run_recognition = lambda name, image: types.SimpleNamespace(all_results=[types.SimpleNamespace(text="2600CM")])
            with patch.object(fishing_species, "time", night):
                self.assertTrue(self.play.FishingOperatorAction().run(context, self.argv(task_id=task)))
            fish = [line for line in self.trail() if line["k"] == "end"][-1]
            popped = [what for _, what in game.log].count("pop")
            self.assertEqual((fish["balls"] > 0, popped > 0), (opened, opened), (fish, popped))
            self.assertEqual(fish["balls_ok"], fish["balls"])

    def test_what_is_still_on_trial_is_only_on_at_the_sample_entry(self):
        """压着球按绿区：两端的节点里都不开，只有收技能样本的入口登记了它。「先把窗口对到鼠标底下再按」试完了：PC 的节点里开着，只对挪窗口的点法生效。"""
        load = lambda pack, name: json.loads((ROOT / f"assets/resource/{pack}/pipeline/{name}.json").read_text(encoding="utf-8"))
        for pack in ("base", "pc"):
            attach = load(pack, "Fishing")[self.io.CFG_NODE]["attach"]
            self.assertFalse(attach.get("hold_ball", False), pack)
            self.assertEqual(attach.get("mouse_follow"), {"base": None, "pc": 0.15}[pack])
        trial = {"hold_ball": [True]}
        self.assertEqual(load("base", "Test")["test_fishing_loop_skill_hold"]["custom_action_param"]["plan"], trial)
        self.assertNotIn("test_fishing_loop_skill_hold", load("pc", "Test"))
        for method, moves in ((256, True), (32, False)):                                         # 「PC客户端」挪窗口、「PC客户端(Cursor)」挪光标
            context, controller, _ = self.fish()
            controller.info = {"mouse_method": method}
            self.attach = load("pc", "Fishing")[self.io.CFG_NODE]["attach"]
            self.assertTrue(self.play.FishingOperatorAction().run(context, self.argv()))
            self.assertEqual(set(controller.downs), {tuple(self.attach["tap_point"])})
            self.assertEqual("move" in [what for what, _, _ in controller.log], moves)

    def test_how_far_the_mouse_moved_during_a_press_is_noted(self):
        """PC 上按住的时候真实鼠标挪了多远，记在出手那一行（查这一击早没早打用）；没挪、问不到的不记。"""
        for where, moved in (([(10, 10), (40, 6)], [30, -4]), ([(10, 10), (10, 10)], None), ([None, None], None)):
            self.attach = {"press_hold": 0.05}
            context, _, _ = self.fish()
            spots = iter(where * 500)
            with patch.object(self.io, "mouse_at", lambda: next(spots)):
                self.assertTrue(self.play.FishingOperatorAction().run(context, self.argv()))
            taps = [line for line in self.trail() if line["k"] == "tap"]
            self.assertEqual(taps[-1].get("mouse"), moved)
            self.assertEqual(taps[-1].get("jump"), None)                                           # 每一击按下时鼠标都在老地方：窗口不用挪
        with patch.object(self.io, "ctypes", types.SimpleNamespace(c_long=int)):                   # 安卓上没有 windll
            self.assertIsNone(self.io.mouse_at())

    def test_the_window_is_lined_up_under_the_mouse_before_and_during_a_press(self):
        """PC「挪窗口」的点法：开了 mouse_follow，按下之前先对一次（只移动、不按下），按住的时候一直跟着对，松开不因此晚。没开的、抢鼠标的点法都不发移动。"""
        for method, early, moves in ((256, 0.15, True), (128, 0.15, True), (32, 0.15, False), (256, None, False)):
            self.attach = {"press_hold": 0.05, "mouse_follow": early}
            context, controller, _ = self.fish(hp=9)
            self.clock.io.grab_cost = (0.03, 0.003)
            controller.info = {"mouse_method": method}
            self.assertTrue(self.play.FishingOperatorAction().run(context, self.argv()))
            log = controller.log
            self.assertEqual("move" in [what for what, _, _ in log], moves, (method, early))
            if not moves:
                continue
            ahead = []
            for i, (what, t, at) in enumerate(log):
                if what == "down":
                    self.assertEqual((log[i - 1][0], log[i - 1][2]), ("move", at))                 # 前一步就是对准，对的是同一个点
                    ahead.append(max(t - when for kind, when, _ in log if kind == "move" and 0 <= t - when < 0.2))
                    until = next(j for j in range(i, len(log)) if log[j][0] == "up")
                    self.assertGreaterEqual(until - i, 4)                                          # 按住五十毫秒，中间对了三次以上
                    self.assertGreater(log[until][1] - log[until - 1][1], 0.004)                   # 快松开时不再挪
            self.assertGreaterEqual(float(np.median(ahead)), 0.03)                                 # 头一次对准离按下隔着两帧以上，窗口早挪到位了
            self.assertLess(max(line["submit"] - line["want"] for line in self.trail() if line["k"] == "tap"), 0.02)

    def test_how_far_the_window_has_to_jump_is_noted(self):
        """按下时窗口要挪多远才对得准，记在出手那一行：上一击之后鼠标挪到了别处，这一下就要挪。"""
        self.attach = {"press_hold": 0.05}
        context, _, _ = self.fish(hp=9)
        where = iter([(500, 500), (500, 500)] + [(800, 420)] * 500)                               # 头一击按下、松开都在老地方，之后挪走了
        with patch.object(self.io, "mouse_at", lambda: next(where)):
            self.assertTrue(self.play.FishingOperatorAction().run(context, self.argv()))
        taps = [line for line in self.trail() if line["k"] == "tap"]
        self.assertGreater(len(taps), 2)
        self.assertEqual([line.get("jump") for line in taps[:3]], [None, [300, -80], None])

    def test_press_lets_go_even_when_the_wait_blows_up(self):
        """按下之后框架不会自己松开（PC 抢鼠标的方式按住期间还锁着真实键鼠）：等的那一下出了错也要松开。"""
        context, controller, _ = self.fish()
        io = self.io.MaaIO(context, self.io.operator_config(context), "t")

        def boom(t):
            raise RuntimeError("停")

        io.sleep_until = boom
        with self.assertRaises(RuntimeError):
            io.press(io.now() + 1.0, 0.05)
        self.assertEqual((len(controller.downs), controller.ups), (1, 1))

    def test_each_fish_is_not_reported_to_the_user_but_the_task_is_summed_up(self):
        """每条鱼的那行诊断只进日志文件；给用户的是整个任务合起来的一句，取帧偏慢时另提一句。"""
        said = []
        self.log.info = said.append
        for _ in range(2):
            context, _, _ = self.fish()
            self.assertTrue(self.play.FishingOperatorAction().run(context, self.argv()))
        self.assertFalse([text for text in said if "回合，出手" in text])
        ends = [line for line in self.trail() if line["k"] == "end"]
        note, hint = self.play.health_note(7)
        self.assertIn(f"小游戏 2 条：出手 {sum(line['taps'] for line in ends)} 击", note)
        self.assertIn(f"瞄黄区 {sum(line['yel'] for line in ends)} 击", note)
        self.assertIn("截一帧", note)
        self.assertIn("换回窗口模式", hint)                  # 这个测试档位取一帧要 174 毫秒
        self.assertIn("点了没反应 ", note)
        self.assertEqual(self.play.health_note(8), ("", ""))     # 别的任务没打过鱼

    def test_no_hint_when_frames_come_fast(self):
        context, _, _ = self.fish()
        self.clock.io.grab_cost = (0.03, 0.004)
        self.assertTrue(self.play.FishingOperatorAction().run(context, self.argv()))
        note, hint = self.play.health_note(7)
        self.assertTrue(note)
        self.assertEqual(hint, "")

    def test_the_delay_told_at_the_end_is_the_usual_one(self):
        """收尾那句的出手延迟是各条鱼的中位，不是最后一条的（2026-12-26 最后一条正赶上卡顿，报成了 167±66）。"""
        context, _, _ = self.fish()
        self.clock.io.grab_cost = (0.03, 0.004)
        self.assertTrue(self.play.FishingOperatorAction().run(context, self.argv()))
        self.play._HEALTH[7]["delays"] = [(0.125, 0.014), (0.127, 0.016), (0.126, 0.015), (0.130, 0.013), (0.167, 0.066)]
        self.assertIn("出手延迟 127±15 毫秒", self.play.health_note(7)[0])

    def test_a_stuttering_game_is_pointed_out(self):
        """游戏跑不满（另开着别的游戏）的鱼到三条，收尾时说一声。"""
        context, _, _ = self.fish()
        self.clock.io.grab_cost = (0.03, 0.004)
        self.assertTrue(self.play.FishingOperatorAction().run(context, self.argv()))
        for paces, said in (([1.0, 0.99, 0.87, 0.86], ""), ([1.0, 0.88, 0.87, 0.80], "有 3 条鱼是在游戏卡顿时打的（只跑到平时的 87%）")):
            self.play._HEALTH[7]["paces"] = paces
            hint = self.play.health_note(7)[1]
            self.assertIn(said, hint) if said else self.assertEqual(hint, "")

    def test_node_attach_overrides_defaults(self):
        self.attach = {"tap_point": [100, 200], "margin": 1.5, "colors": {"ink": [[0, 0, 0], [180, 255, 30]]}}
        context, controller, _ = self.fish()
        self.play.FishingOperatorAction().run(context, self.argv())
        self.assertEqual(set(controller.clicks), {(100, 200)})
        cfg = self.play._OPERATORS[7].cfg
        self.assertEqual(cfg["margin"], 1.5)
        self.assertEqual(cfg["colors"]["ink"], [[0, 0, 0], [180, 255, 30]])
        self.assertEqual(cfg["colors"]["blue"], fishing_operator.DEFAULTS["colors"]["blue"])     # 没写的颜色还在

    def test_operator_lives_for_the_task(self):
        action = self.play.FishingOperatorAction()
        for _ in range(3):
            action.run(self.fish(hp=3)[0], self.argv(task_id=7))
        first = self.play._OPERATORS[7]
        self.assertGreaterEqual(len(first.delay.samples), 3)                    # delay 的实测跨鱼攒着
        action.run(self.fish()[0], self.argv(task_id=8))
        self.assertEqual(list(self.play._OPERATORS), [8])                     # 换了任务：从头量
        self.assertLess(len(self.play._OPERATORS[8].delay.samples), len(first.delay.samples))

    def test_plan_rotates_a_parameter_fish_by_fish(self):
        action = self.play.FishingOperatorAction()
        context, controller, _ = self.fish()
        self.assertTrue(action.run(context, self.argv(plan={"teeth_k": [0.0, None]})))
        self.assertEqual(controller.clicks, [])                                 # 登记计划那一下不打鱼
        seen = []
        for resumed in (False, False, True, False):
            context, _, _ = self.fish()
            action.run(context, self.argv(resumed=resumed))
            seen.append(self.play._OPERATORS[7].cfg["teeth_k"])
        self.assertEqual(seen, [0.0, None, None, 0.0])                           # 回来接着打的那次不算新的一条鱼
        heads = [line for line in self.trail() if line["k"] == "fish"]
        self.assertEqual([h["arm"] for h in heads], [{"teeth_k": 0.0}, {"teeth_k": None}, {"teeth_k": None}, {"teeth_k": 0.0}])
        context, _, _ = self.fish()
        action.run(context, self.argv(task_id=8))                                # 换了任务：没有计划，照节点里写的
        self.assertEqual(self.play._OPERATORS[8].cfg["teeth_k"], 0.0)
        self.assertNotIn("arm", [line for line in self.trail() if line["k"] == "fish"][-1])

    def test_a_rotated_parameter_reaches_every_part_of_the_operator(self):
        """delay、沿用值两个部件拿着自己的那份参数：轮换时也要跟着换，头一条鱼就得是头一组。不然留痕写着换了，打的时候其实没换。"""
        action, real, seen = self.play.FishingOperatorAction(), self.play.Operator.play, []

        def play(operator, io, **how):
            operator.delay.samples = []                                         # 没有实测时用的才是起步值
            seen.append((operator.delay.value(), operator.carry.cfg["speed_gate"]))
            return real(operator, io, **how)

        action.run(self.fish()[0], self.argv(plan={"delay_start": [0.2, 0.4], "speed_gate": [2.0, 5.0]}))
        with patch.object(self.play.Operator, "play", play):
            for _ in range(3):
                action.run(self.fish()[0], self.argv())
        self.assertEqual(seen, [(0.2, 2.0), (0.4, 5.0), (0.2, 2.0)])
        self.assertEqual([line["arm"]["delay_start"] for line in self.trail() if line["k"] == "fish"], [0.2, 0.4, 0.2])

    def test_watch_only(self):
        context, controller, _ = self.fish(hp=50)
        self.assertTrue(self.play.FishingOperatorAction().run(context, self.argv(watch=True)))
        self.assertEqual(controller.clicks, [])
        self.assertTrue(self.trail()[0]["watch"])
        shots = sorted(self.io.KEEP_DIR.glob("*_watch.png"))
        self.assertGreater(len(shots), 10)                                      # 隔一阵留一张整帧

    def test_coming_back_too_often_gives_up(self):
        action = self.play.FishingOperatorAction()
        action.run(self.fish()[0], self.argv())
        for _ in range(2):
            action.run(self.fish()[0], self.argv(resumed=True))
        context, controller, _ = self.fish()
        self.assertTrue(action.run(context, self.argv(resumed=True)))
        self.assertEqual(controller.clicks, [])
        self.assertEqual(self.trail()[-1]["result"], "gave_up")
        self.assertTrue(list(self.io.KEEP_DIR.glob("*_gave_up.png")))

    def test_draw_replays_key_frames_through_builtin_recognition(self):
        context, controller, _ = self.fish(hp=3)
        self.play.FishingOperatorAction().run(context, self.argv(debug="draw"))
        taps = len(controller.clicks)
        names = [name for name, _, _ in self.echoes]
        self.assertTrue(all(name.startswith("FishDbg_") for name in names))
        self.assertEqual(sum(name.endswith("_Aim") for name in names), min(taps, sum("_tap_" in n and n.endswith("_Cursor") for n in names)))
        self.assertGreaterEqual(sum("_res_" in name and name.endswith("_Text") for name in names), 1)
        self.assertFalse(any("_tap_" in name and name.endswith("_Text") for name in names))      # 出手帧不画判定字
        self.assertFalse(any(name.endswith("_Ring") for name in names))                         # 出手帧、结果帧不画圆圈
        frames = {name.rsplit("_", 1)[0] for name in names}
        self.assertLessEqual(len(frames), self.io.DRAW_LIMIT)
        for name, shape, node in self.echoes:
            self.assertEqual(shape, (720, 1280, 3))                             # 给的是整帧，坐标才对得上
            self.assertEqual((node["recognition"], node["method"]), ("ColorMatch", 40))
            self.assertEqual(len(node["lower"]), len(node["upper"]))
            self.assertEqual(len(node["roi"]), 4)
        strips = list(self.io.KEEP_DIR.glob("*_tap.png"))
        self.assertEqual(len(strips), taps)

    def test_by_default_only_the_taps_that_went_wrong_are_kept(self):
        context, controller, _ = self.fish(hp=3)
        self.play.FishingOperatorAction().run(context, self.argv())
        self.assertGreater(len(controller.clicks), 0)
        self.assertEqual(self.echoes, [])                                        # 不出回显
        res = [line for line in self.trail() if line["k"] == "res"]
        wrong = sum(1 for line in res if line["verdict"] != "ok")
        self.assertEqual(len(list(self.io.KEEP_DIR.glob("*_tap.png"))), wrong)   # 打对的那些出手帧、结果帧都不留
        self.assertEqual(self.play._OPERATORS[7].cfg["keep_taps"], "bad")
        context, _, _ = self.fish(hp=3)
        self.play.FishingOperatorAction().run(context, self.argv(debug="taps"))
        self.assertEqual(self.play._OPERATORS[7].cfg["keep_taps"], "all")

    def test_debug_off_keeps_no_pictures_and_one_line_per_fish(self):
        context, controller, _ = self.fish(hp=3)
        self.play.FishingOperatorAction().run(context, self.argv(debug="off"))
        self.assertGreater(len(controller.clicks), 0)
        self.assertEqual(self.echoes, [])
        self.assertFalse(self.io.KEEP_DIR.exists() and list(self.io.KEEP_DIR.glob("*.png")))    # 一张样本都不留
        self.assertEqual([line["k"] for line in self.trail()], ["fish", "end"])                 # 留痕只剩这条鱼的头和尾
        self.assertFalse(self.play._OPERATORS[7].cfg["keep_taps"])

    def test_unknown_debug_mode_falls_back_and_says_so(self):
        said = []
        self.log.warning = said.append
        context, _, _ = self.fish(hp=3)
        self.play.FishingOperatorAction().run(context, self.argv(debug="everything"))
        self.assertEqual(self.play._OPERATORS[7].cfg["keep_taps"], "bad")                       # 按 lite 走
        self.assertTrue(any("everything" in text for text in said))

    def test_draw_in_watch_mode_picks_a_few_frames(self):
        context, _, _ = self.fish(hp=50)
        self.play.FishingOperatorAction().run(context, self.argv(watch=True, debug="draw"))
        frames = {name.rsplit("_", 1)[0] for name, _, _ in self.echoes}
        self.assertTrue(6 <= len(frames) <= self.io.DRAW_LIMIT, len(frames))     # 从隔一阵留的帧里匀着挑，不超过上限
        ring = next(node for name, _, node in self.echoes if name.endswith("_Ring"))
        self.assertEqual(len(ring["lower"]), 3)                                 # 圆圈是三段颜色范围；只看不点的帧照画
        self.assertFalse(any(name.endswith("_Aim") for name, _, _ in self.echoes))

    def test_look(self):
        said = []
        self.log.info = said.append
        context, controller, _ = self.fish(hp=50)
        self.assertTrue(self.play.FishingLookAction().run(context, self.argv()))
        self.assertEqual(controller.clicks, [])
        self.assertEqual([name.rsplit("_", 1)[1] for name, _, _ in self.echoes], ["Ring", "Cursor", "Blue", "Yellow", "Text"])
        self.assertIn("圆圈在", said[-1])
        self.assertTrue(list(self.io.KEEP_DIR.glob("*_look.png")))

    def test_stop_returns_false(self):
        context, _, _ = self.fish(hp=50)
        context.tasker.stopping = True
        self.assertFalse(self.play.FishingOperatorAction().run(context, self.argv()))

    def test_record(self):
        context, controller, _ = self.fish(hp=50)
        self.assertTrue(self.play.FishingRecordAction().run(context, self.argv(seconds=3, crop=[400, 500, 500, 200])))
        self.assertEqual(controller.clicks, [])
        saved = np.load(next(self.io.KEEP_DIR.glob("record_*.npz")))
        self.assertEqual(saved["frames"].shape[1:], (200, 500, 3))
        self.assertEqual(len(saved["frames"]), len(saved["t_got"]))
        self.assertGreater(len(saved["frames"]), 10)
        self.assertTrue(np.all(saved["t_got"] > saved["t_req"]))
        self.assertTrue(list(self.io.KEEP_DIR.glob("record_*_full_000.png")))


if __name__ == "__main__":
    unittest.main()
