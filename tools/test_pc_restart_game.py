"""PC_RestartGame 的离线检查：先试换绑再关游戏、各种失败都停队列。不碰窗口和进程。"""

import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
from startup.common import Cancelled, PreparationError


class RestartGameTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.windows = [[7]]
        self.binds = []  # 每次换绑的结果，用完默认成功
        self.relaunch = lambda api, budget: self.calls.append("重新启动")
        self.close = lambda: (self.calls.append("关游戏"), (True, "已关闭"))[1]
        modules = {name: types.ModuleType(name) for name in (
            "maa", "maa.agent", "maa.agent.agent_server", "maa.custom_action", "maa.context",
            "startup.sink", "startup.win32", "utils")}
        modules["maa.agent.agent_server"].AgentServer = types.SimpleNamespace(custom_action=lambda name: lambda cls: cls)
        modules["maa.custom_action"].CustomAction = type("CustomAction", (), {"RunArg": object})
        modules["maa.context"].Context = object
        modules["startup.sink"].guard = types.SimpleNamespace(realign=lambda context: self.calls.append("整理窗口"))
        modules["startup.win32"].GAME_CLASS, modules["startup.win32"].GAME_TITLE = "UnityWndClass", "BrownDust II"
        test = self

        class API:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return None

            def scan(self):
                return test.windows[0], True, ()

        modules["startup.win32"].WindowsAPI = API
        self.log = types.SimpleNamespace(info=Mock(), warning=Mock(), error=Mock(), debug=Mock())
        modules["utils"].mfaalog = self.log
        patcher = patch.dict(sys.modules, modules)
        patcher.start()
        self.addCleanup(patcher.stop)
        spec = importlib.util.spec_from_file_location("test_pc_window_module", ROOT / "agent/action/pc_window.py")
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.tasker = types.SimpleNamespace(stopping=False, post_stop=Mock())

    def run_action(self, name, pipeline_override):
        node = pipeline_override[name]
        self.assertEqual(node["action"], "BindTarget")
        self.calls.append(f"换绑{node['bind_timeout']}")
        ok = self.binds.pop(0) if self.binds else True
        return types.SimpleNamespace(success=ok) if ok is not None else None

    def restart(self):
        context = types.SimpleNamespace(tasker=self.tasker, run_action=self.run_action)
        with patch.object(self.module, "_find_and_close_window", self.close), \
                patch("startup.pc.relaunch", lambda api, budget: self.relaunch(api, budget)):
            return self.module.PC_RestartGame().run(context, None)

    def assert_stopped(self, reason):
        self.tasker.post_stop.assert_called_once()
        self.assertIn(reason, self.log.error.call_args.args[0])

    def test_rebind_is_tried_before_the_game_is_closed(self):
        self.assertTrue(self.restart())
        self.assertEqual(self.calls, ["换绑0", "关游戏", "重新启动", "换绑10000", "整理窗口"])
        self.tasker.post_stop.assert_not_called()

    def test_old_kernel_never_closes_the_game(self):
        # 5.x 内核不认识 BindTarget：run_action 起不来（None）或执行失败（False）。
        for result in (None, False):
            with self.subTest(result):
                self.calls.clear()
                self.tasker.post_stop.reset_mock()
                self.binds = [result]
                self.assertFalse(self.restart())
                self.assertEqual(self.calls, ["换绑0"])
                self.assert_stopped("6.0")

    def test_several_games_are_left_alone(self):
        self.windows = [[7, 8]]
        self.assertFalse(self.restart())
        self.assertEqual(self.calls, [])
        self.assert_stopped("2 个游戏窗口")

    def test_crashed_game_is_still_restarted(self):
        self.windows = [[]]
        self.assertTrue(self.restart())
        self.assertEqual(self.calls, ["关游戏", "重新启动", "换绑10000", "整理窗口"])

    def test_failures_after_closing_stop_the_queue(self):
        def launcher_stuck(api, budget):
            raise PreparationError("启动准备超时")

        self.relaunch = launcher_stuck
        self.assertFalse(self.restart())
        self.assert_stopped("启动准备超时")
        self.tasker.post_stop.reset_mock()
        self.relaunch, self.binds = lambda api, budget: None, [True, False]
        self.assertFalse(self.restart())
        self.assert_stopped("没能换绑")

    def test_user_stop_is_not_reported_as_failure(self):
        def cancelled(api, budget):
            raise Cancelled("启动准备已取消")

        self.relaunch = cancelled
        self.assertFalse(self.restart())
        self.tasker.post_stop.assert_not_called()
        self.log.error.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
