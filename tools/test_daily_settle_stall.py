"""每日结算等待条卡死：有界等待、重启、重做一次、再不行停任务。

静态检查只用标准库：
    python -m unittest discover -s tools -p test_daily_settle_stall.py
真跑 MaaFramework（要 maafw、numpy、Pillow 和 assets/resource/base/model/ocr 里的 OCR 模型）：
    python -X utf8 tools/test_daily_settle_stall.py -v

画面是合成的，重启换成桩（只把画面拨回结算页），不碰设备和游戏。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESOURCE = ROOT / "assets/resource"


def load_pack(name: str) -> dict[str, dict]:
    nodes = {}
    for path in sorted((RESOURCE / name / "pipeline").rglob("*.json")):
        if not path.name.startswith("."):
            nodes.update(json.loads(path.read_text(encoding="utf-8")))
    return nodes


BASE, PC = load_pack("base"), load_pack("pc")


class SettleStallStaticTests(unittest.TestCase):
    def test_wait_is_bounded_to_about_a_minute(self):
        node = BASE["DailySettle_Running"]
        # 每圈 = post_delay + 约 0.2 秒截图识别；正常最长 12.6 秒，留几倍余量又别让人干等。
        seconds = node["max_hit"] * (node["post_delay"] / 1000 + 0.2)
        self.assertTrue(45 <= seconds <= 90, seconds)
        self.assertEqual(node["next"][:2], ["DailySettle_Running", "DailySettle_Running_Out"])

    def test_wait_text_survives_the_error_box(self):
        # 三次卡死里 OCR 实际读到的写法；错误框的感叹号盖住「每」，文字断成两截。
        patterns = [re.compile(p) for p in BASE["DailySettle_Running"]["expected"]]
        for texts in (["正在進行每日結算", "MIN"], ["正在進行", "日結算。"], ["正在进行", "日结算"], ["进行", "日结算"]):
            self.assertTrue(any(p.search(t) for p in patterns for t in texts), texts)

    def test_redo_is_limited_by_open(self):
        self.assertEqual(BASE["DailySettle_Open"]["max_hit"], 2)
        cleared = BASE["DailySettle_Restart"]["custom_action_param"]["node_name"]
        self.assertIn("DailySettle_Running", cleared)
        self.assertNotIn("DailySettle_Open", cleared)

    def test_pc_uses_its_own_restart(self):
        self.assertFalse(PC["Global_Null_Panic"]["enabled"])
        self.assertEqual(PC["DailySettle_Restart"]["next"], ["Global_RestartGame_PC", "DailySettle_Stuck"])
        self.assertEqual(PC["Global_RestartGame_PC"]["custom_action"], "PC_RestartGame")

    def test_black_screen_after_pc_restart_cannot_wait_forever(self):
        # [JumpBack] 每退栈回来一次，Global_RestartGame_PC 的 timeout 都重新计；等画面的候选没有次数上限就永远等不完。
        candidates = PC["Global_RestartGame_PC"]["next"]
        self.assertNotIn("[JumpBack]Global_WaitingForLoading", candidates)
        self.assertEqual(candidates[-2:], ["[JumpBack]Global_RestartGame_PC_Loading", "Global_RestartGame_PC_Stuck"])
        wait, stuck = PC["Global_RestartGame_PC_Loading"], PC["Global_RestartGame_PC_Stuck"]
        self.assertTrue(60 <= wait["max_hit"] * wait["post_delay"] / 1000 <= 180)
        self.assertEqual((stuck["recognition"], stuck["any_of"]), (wait["recognition"], wait["any_of"]))
        self.assertEqual(stuck["custom_action"], "PC_StopQueue")

    def test_no_pack_contains_bind_target(self):
        # BindTarget 是 MaaFw 6.0 的动作，5.x 内核读到会整包加载失败，只能在 agent 里临时覆盖。
        for pack in ("base", "pc", "playcover", "android_native"):
            for name, node in load_pack(pack).items():
                self.assertNotEqual(node.get("action") if isinstance(node, dict) else None, "BindTarget", name)


try:
    import numpy as np
    from maa.controller import CustomController
    from maa.custom_action import CustomAction
    from maa.library import Library
    from maa.resource import Resource
    from maa.tasker import Tasker
    from maa.toolkit import Toolkit
    from PIL import Image, ImageDraw, ImageFont

    HAS_MAA = True
except Exception:
    HAS_MAA = False

FONT = next((p for p in (Path(r"C:\Windows\Fonts\msyh.ttc"), Path("/System/Library/Fonts/PingFang.ttc"),
                         Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
                         Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc")) if p.is_file()), None)
OCR_READY = (RESOURCE / "base/model/ocr/det.onnx").is_file()

if HAS_MAA:
    WHITE, GREY = (246, 246, 246), (104, 106, 110)  # GREY 落在 Sub_Ocr_Unable_Clr 的范围里

    def frame(*texts, bars=()):
        """texts: (x, y, 字号, 颜色, 文字)；bars: (x1, y1, x2, y2, 颜色)，先画。返回 BGR。"""
        image = Image.new("RGB", (1280, 720), (18, 22, 30))
        draw = ImageDraw.Draw(image)
        for x1, y1, x2, y2, color in bars:
            draw.rectangle((x1, y1, x2, y2), fill=color)
        for x, y, size, color, text in texts:
            draw.text((x, y), text, font=ImageFont.truetype(str(FONT), size), fill=color)
        return np.asarray(image)[:, :, ::-1].copy()

    class SettleController(CustomController):
        """结算页的假设备：点「一键进行」出等待条；stays 依次给每次等待条停留的截图次数，None 是卡死。"""

        def __init__(self, stays):
            super().__init__()
            dark = (20, 22, 26)
            self.frames = {
                "page": frame((960, 660, 20, dark, "一键进行"), bars=[(880, 650, 1130, 695, WHITE)]),
                "wait": frame((560, 242, 18, WHITE, "正在进行每日结算。"), (900, 660, 20, dark, "一键进行"),
                              (1090, 660, 20, dark, "停止"),
                              bars=[(880, 650, 1030, 695, GREY), (1040, 650, 1190, 695, WHITE)]),
                # 错误框盖住「每」，并把右边的「停止」压暗成灰色：按钮栏看上去和做完时一样。
                "error": frame((560, 242, 18, WHITE, "正在进行"), (652, 242, 18, WHITE, "日结算。"),
                               (500, 330, 18, WHITE, "任务重置超时。error:112003"), (900, 660, 20, dark, "一键进行"),
                               bars=[(880, 650, 1130, 695, GREY)]),
                "reward": frame((560, 600, 20, WHITE, "点击画面即可返回")),
                "done": frame((960, 660, 20, dark, "一键进行"), bars=[(880, 650, 1130, 695, GREY)]),
            }
            self.stays, self.state, self.shots = list(stays), "page", 0

        def restart(self):
            self.state = "page"

        def connect(self):
            return True

        def request_uuid(self):
            return "daily-settle-stall-sim"

        def screencap(self):
            if self.state == "wait":
                self.shots += 1
                if self.stay is None:
                    return self.frames["wait" if self.shots <= 2 else "error"]
                if self.shots > self.stay:
                    self.state = "reward"
            return self.frames[self.state]

        def click(self, x, y):
            if self.state == "page":
                self.state, self.shots, self.stay = "wait", 0, self.stays.pop(0)
            elif self.state == "reward":
                self.state = "done"
            return True

        def touch_down(self, contact, x, y, pressure):
            return self.click(x, y)

        def touch_up(self, contact):
            return True

        def reject(self, *args):
            return False

        start_app = stop_app = swipe = touch_move = reject
        click_key = input_text = key_down = key_up = scroll = relative_move = reject

    class ClearHits(CustomAction):
        """与 agent/action/clear_node_hit_count.py 一样调 context.clear_hit_count。"""

        def run(self, context, argv):
            raw = argv.custom_action_param
            for name in (raw if isinstance(raw, dict) else json.loads(raw))["node_name"]:
                context.clear_hit_count(name)
            return True

    class FakeRestart(CustomAction):
        controller = None

        def run(self, context, argv):
            self.controller.restart()
            return True


@unittest.skipUnless(HAS_MAA and FONT and OCR_READY, "Requires maafw, numpy, Pillow, a CJK font and the OCR model")
class SettleStallNativeTests(unittest.TestCase):
    WAITS = 4  # 测试里把 50 圈压到 4 圈

    @classmethod
    def setUpClass(cls):
        cls.logs = tempfile.TemporaryDirectory(prefix="settle_stall_logs_", ignore_cleanup_errors=True)
        if binary_path := os.environ.get("MAAFW_BINARY_PATH"):
            Library.open(Path(binary_path))
        Toolkit.init_option(Path(cls.logs.name), {"logging": False, "stdout_level": 0, "save_on_error": False, "save_draw": False})
        cls.resources = {}
        for label, packs in (("ADB", ("base",)), ("PC", ("base", "pc"))):
            resource = cls.resources[label] = Resource()
            for pack in packs:
                assert resource.post_bundle(RESOURCE / pack).wait().succeeded, pack
            resource.register_custom_action("ClearNodeHitCount", ClearHits())
            resource.register_custom_action("FakeRestart", FakeRestart())

    @classmethod
    def tearDownClass(cls):
        cls.resources = None
        cls.logs.cleanup()

    def run_flow(self, label, stays, *, can_restart=True):
        controller = FakeRestart.controller = SettleController(stays)
        self.assertTrue(controller.post_connection().wait().succeeded)
        tasker = Tasker()
        self.assertTrue(tasker.bind(self.resources[label], controller))
        quick = {"pre_delay": 0, "post_delay": 0}
        restart = {**quick, "enabled": can_restart, "action": "Custom", "custom_action": "FakeRestart", "next": []}
        job = tasker.post_task("test_settle_caller", {
            "test_settle_caller": {**quick, "next": ["DailySettle_Open"]},
            "DailySettle_Open": {"next": ["DailySettle_Run"]},  # 只测一键进行之后，开页与填次数跳过
            "DailySettle_Run": {"post_delay": 0, "timeout": 3000},
            "DailySettle_Running": {"post_delay": 0, "max_hit": self.WAITS, "timeout": 3000},
            "DailySettle_Reward": {"post_delay": 0},
            "DailySettle_Challenge_Open": {"next": []},
            "Global_Null_Panic" if label == "ADB" else "Global_RestartGame_PC": restart,
        }).wait()
        names = [node.name for node in tasker.get_task_detail(job.job_id).nodes]
        short = {"Global_Null_Panic": "重启", "Global_RestartGame_PC": "重启"}
        return [short.get(n, n.removeprefix("DailySettle_")) for n in names if n != "test_settle_caller"]

    def each(self):
        for label in ("ADB", "PC"):
            with self.subTest(label):
                yield label

    STALL = ["Run"] + ["Running"] * WAITS + ["Running_Out", "Restart"]
    FINISH = ["Run", "Running", "Running", "Running", "Reward", "Done", "Challenge_Open"]

    def test_normal_run_never_restarts(self):
        for label in self.each():
            self.assertEqual(self.run_flow(label, [3]), ["Open", *self.FINISH])

    def test_stall_restarts_then_finishes_the_settlement(self):
        # 卡死期间画面一直盖着错误框、按钮栏像做完了一样：不能走进 Done。
        for label in self.each():
            self.assertEqual(self.run_flow(label, [None, 3]), ["Open", *self.STALL, "重启", "Open", *self.FINISH])

    def test_second_stall_restarts_again_then_gives_up(self):
        for label in self.each():
            self.assertEqual(self.run_flow(label, [None, None]),
                             ["Open", *self.STALL, "重启", "Open", *self.STALL, "重启", "Stuck"])

    def test_without_restart_it_stops_at_once(self):
        for label in self.each():
            self.assertEqual(self.run_flow(label, [None], can_restart=False), ["Open", *self.STALL, "Stuck"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
