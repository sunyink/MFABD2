"""钓鱼操作器接到 Maa 的那一层（agent/action/fishing_play.py）的离线测试。

Run: python -B -m unittest tools.test_fishing_play -v
不用 Maa、设备和网络：maa 的几个模块用桩顶替，控制器接在 tools/fishing_sim.py 的模拟器上，时钟也是模拟器的。
只验这一层自己的事——取帧与点击怎么转给控制器、节点里的参数怎么盖到默认值上、留痕与样本落没落盘、操作器在任务里留不留得住。
"""

import importlib.util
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
from utils import fishing_operator  # noqa: E402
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
        self.io, self.clicks = io, []

    def post_screencap(self):
        image = self.io.grab()[0]
        return Job(image, image is not None)

    def post_click(self, x, y):
        self.clicks.append((x, y))
        self.io.tap()
        return Job(None)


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


class FishingPlayTests(unittest.TestCase):
    def setUp(self):
        modules = {name: types.ModuleType(name) for name in ("maa", "maa.agent", "maa.agent.agent_server", "maa.context",
                                                             "maa.custom_action", "utils")}
        modules["maa.agent.agent_server"].AgentServer = types.SimpleNamespace(custom_action=lambda name: lambda cls: cls)
        modules["maa.context"].Context = object
        modules["maa.custom_action"].CustomAction = type("CustomAction", (), {"RunArg": object})
        self.log = types.SimpleNamespace(info=lambda m: None, error=self.fail, debug=lambda m: None)
        modules["utils"].mfaalog = self.log
        modules["utils.fishing_operator"] = fishing_operator
        with patch.dict(sys.modules, modules):
            spec = importlib.util.spec_from_file_location("test_fishing_play_module", ROOT / "agent/action/fishing_play.py")
            self.module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.module)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.module.DEBUG_DIR = Path(self.dir.name)
        self.module.KEEP_DIR = Path(self.dir.name) / "fishing_operator"
        self.module.time = self.clock = Clock()
        self.rng = np.random.default_rng(3)
        self.attach = {}

    def fish(self, hp=2, **game_args):
        """摆好一条鱼，返回 (context, 控制器, 游戏)。"""
        game = sim.Game(self.rng, t_bar=1.0, hp=hp, rounds=None, **game_args)
        io = sim.SimIO(game, self.rng, **PC)
        self.clock.io = io
        controller = Controller(io)
        tasker = types.SimpleNamespace(controller=controller, stopping=False)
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
        path = self.module.DEBUG_DIR / self.module.TRAIL_NAME
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def test_plays_one_fish_and_writes_the_trail(self):
        context, controller, game = self.fish()
        self.assertTrue(self.module.FishingOperatorAction().run(context, self.argv()))
        lines = self.trail()
        self.assertEqual((lines[0]["k"], lines[0]["task"], lines[0]["watch"]), ("fish", 7, False))
        self.assertEqual((lines[-1]["k"], lines[-1]["result"]), ("end", "ended"))
        self.assertEqual(len(controller.clicks), lines[-1]["taps"])
        self.assertGreater(lines[-1]["taps"], 0)
        self.assertEqual(set(controller.clicks), {self.module.TAP_POINT})
        self.assertIsNotNone(game.gone)
        self.assertEqual(set(self.asked), {"Agt_FishOperator_Cfg"})
        self.assertEqual(self.echoes, [])                                       # 没要调试图就不多跑识别

    def test_node_attach_overrides_defaults(self):
        self.attach = {"tap_point": [100, 200], "margin": 1.5, "colors": {"ink": [[0, 0, 0], [180, 255, 30]]}}
        context, controller, _ = self.fish()
        self.module.FishingOperatorAction().run(context, self.argv())
        self.assertEqual(set(controller.clicks), {(100, 200)})
        cfg = self.module._OPERATORS[7].cfg
        self.assertEqual(cfg["margin"], 1.5)
        self.assertEqual(cfg["colors"]["ink"], [[0, 0, 0], [180, 255, 30]])
        self.assertEqual(cfg["colors"]["blue"], fishing_operator.DEFAULTS["colors"]["blue"])     # 没写的颜色还在

    def test_operator_lives_for_the_task(self):
        action = self.module.FishingOperatorAction()
        for _ in range(3):
            action.run(self.fish(hp=3)[0], self.argv(task_id=7))
        first = self.module._OPERATORS[7]
        self.assertGreaterEqual(len(first.delay.samples), 3)                    # delay 的实测跨鱼攒着
        action.run(self.fish()[0], self.argv(task_id=8))
        self.assertEqual(list(self.module._OPERATORS), [8])                     # 换了任务：从头量
        self.assertLess(len(self.module._OPERATORS[8].delay.samples), len(first.delay.samples))

    def test_watch_only(self):
        context, controller, _ = self.fish(hp=50)
        self.assertTrue(self.module.FishingOperatorAction().run(context, self.argv(watch=True)))
        self.assertEqual(controller.clicks, [])
        self.assertTrue(self.trail()[0]["watch"])
        shots = sorted(self.module.KEEP_DIR.glob("*_watch.png"))
        self.assertGreater(len(shots), 10)                                      # 隔一阵留一张整帧

    def test_coming_back_too_often_gives_up(self):
        action = self.module.FishingOperatorAction()
        action.run(self.fish()[0], self.argv())
        for _ in range(2):
            action.run(self.fish()[0], self.argv(resumed=True))
        context, controller, _ = self.fish()
        self.assertTrue(action.run(context, self.argv(resumed=True)))
        self.assertEqual(controller.clicks, [])
        self.assertEqual(self.trail()[-1]["result"], "gave_up")
        self.assertTrue(list(self.module.KEEP_DIR.glob("*_gave_up.png")))

    def test_draw_replays_key_frames_through_builtin_recognition(self):
        context, controller, _ = self.fish(hp=3)
        self.module.FishingOperatorAction().run(context, self.argv(draw=True))
        taps = len(controller.clicks)
        names = [name for name, _, _ in self.echoes]
        self.assertTrue(all(name.startswith("FishDbg_") for name in names))
        self.assertEqual(sum(name.endswith("_Aim") for name in names), min(taps, sum("_tap_" in n and n.endswith("_Ring") for n in names)))
        self.assertGreaterEqual(sum("_res_" in name and name.endswith("_Text") for name in names), 1)
        frames = {name.rsplit("_", 1)[0] for name in names}
        self.assertLessEqual(len(frames), self.module.DRAW_LIMIT)
        for name, shape, node in self.echoes:
            self.assertEqual(shape, (720, 1280, 3))                             # 给的是整帧，坐标才对得上
            self.assertEqual((node["recognition"], node["method"]), ("ColorMatch", 40))
            self.assertEqual(len(node["lower"]), len(node["upper"]))
            self.assertEqual(len(node["roi"]), 4)
        ring = next(node for name, _, node in self.echoes if name.endswith("_Ring"))
        self.assertEqual(len(ring["lower"]), 3)                                 # 圆圈是三段颜色范围
        strips = list(self.module.KEEP_DIR.glob("*_tap.png"))
        self.assertEqual(len(strips), taps)

    def test_draw_in_watch_mode_picks_a_few_frames(self):
        context, _, _ = self.fish(hp=50)
        self.module.FishingOperatorAction().run(context, self.argv(watch=True, draw=True))
        frames = {name.rsplit("_", 1)[0] for name, _, _ in self.echoes}
        self.assertTrue(6 <= len(frames) <= self.module.DRAW_LIMIT, len(frames))     # 从隔一阵留的帧里匀着挑，不超过上限
        self.assertFalse(any(name.endswith("_Aim") for name, _, _ in self.echoes))

    def test_look(self):
        said = []
        self.log.info = said.append
        context, controller, _ = self.fish(hp=50)
        self.assertTrue(self.module.FishingLookAction().run(context, self.argv()))
        self.assertEqual(controller.clicks, [])
        self.assertEqual([name.rsplit("_", 1)[1] for name, _, _ in self.echoes], ["Ring", "Cursor", "Blue", "Yellow", "Text"])
        self.assertIn("圆圈在", said[-1])
        self.assertTrue(list(self.module.KEEP_DIR.glob("*_look.png")))

    def test_stop_returns_false(self):
        context, _, _ = self.fish(hp=50)
        context.tasker.stopping = True
        self.assertFalse(self.module.FishingOperatorAction().run(context, self.argv()))

    def test_record(self):
        context, controller, _ = self.fish(hp=50)
        self.assertTrue(self.module.FishingRecordAction().run(context, self.argv(seconds=3, crop=[400, 500, 500, 200])))
        self.assertEqual(controller.clicks, [])
        saved = np.load(next(self.module.KEEP_DIR.glob("record_*.npz")))
        self.assertEqual(saved["frames"].shape[1:], (200, 500, 3))
        self.assertEqual(len(saved["frames"]), len(saved["t_got"]))
        self.assertGreater(len(saved["frames"]), 10)
        self.assertTrue(np.all(saved["t_got"] > saved["t_req"]))
        self.assertTrue(list(self.module.KEEP_DIR.glob("record_*_full_000.png")))


if __name__ == "__main__":
    unittest.main()
