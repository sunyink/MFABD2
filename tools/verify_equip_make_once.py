"""装备制作「一次任务只敲一次」的回归：真实资源与内核，内存截图，不连接游戏。

起因（#637）：Equip_EquipMake 点「制作」后 next 是 [关闭X, 自己]。结果弹窗的 X 某一轮没认出来、
「制作」又还读得到时就自环再敲，没有上限，实测一路敲到背包满（约 2000 件最低级装备）。
修复是给 Equip_EquipMake 加 max_hit: 1：

- X 漏识别时不再自环，等 timeout 后落到默认 on_error（Global_Null）结束，走不到 Equip_Daily_End，
  不打完成标记，下次任务再试；
- 正常路径不变：Equip_EquipMakeBack 用 Or 借 Equip_EquipMake 的识别，次数用完后仍能命中；
- max_hit 按顶层任务计，每次任务（新的一天、强制重跑）都能敲一次。

OCR 与模板识别换成 DirectHit 或纯黑画面，只测接线，不测识别本身。base 与 base+pc 各跑一遍。

运行：python -B tools/verify_equip_make_once.py -v
"""

from pathlib import Path
import tempfile
import threading
import unittest

import numpy as np
from maa.controller import CustomController
from maa.define import LoggingLevelEnum
from maa.resource import Resource
from maa.tasker import Tasker

ROOT = Path(__file__).resolve().parents[1]
BUNDLES = {
    "base": [ROOT / "assets/resource/base"],
    "pc": [ROOT / "assets/resource/base", ROOT / "assets/resource/pc"],
}
ENTRY = "Equip_EquipSelect"
MAKE = "Equip_EquipMake"
CLOSE = "Equip_EquipMakeClose"
BACK = "Equip_EquipMakeBack"
TO_GUI = "Equip_ToEquipGui"
DEFAULT_ON_ERROR = "Global_Null"  # base/default_pipeline.json
WATCHDOG_S = 15
NO_WAIT = {"pre_delay": 0, "post_delay": 0, "post_wait_freezes": 0}

# 「制作」一直读得到；X 用真实模板匹配，纯黑画面上永远认不到。走到 Equip_ToEquipGui 就结束。
CLOSE_MISSED = {
    ENTRY: {"recognition": "DirectHit", "action": "DoNothing", **NO_WAIT},
    MAKE: {"recognition": "DirectHit", "timeout": 1000, **NO_WAIT},
    CLOSE: NO_WAIT,
    BACK: NO_WAIT,
    TO_GUI: {"recognition": "DirectHit", "action": "DoNothing", "next": [], **NO_WAIT},
}
CLOSE_SHOWN = {**CLOSE_MISSED, CLOSE: {"recognition": "DirectHit", **NO_WAIT}}


class BlackScreen(CustomController):
    def __init__(self):
        super().__init__()
        self.frame = np.zeros((720, 1280, 3), dtype=np.uint8)

    def connect(self): return True
    def request_uuid(self): return "equip-make-once-offline"
    def get_features(self): return 0
    def start_app(self, *args): return True
    def stop_app(self, *args): return True
    def screencap(self): return self.frame
    def swipe(self, *args): return True
    def touch_down(self, *args): return True
    def touch_move(self, *args): return True
    def touch_up(self, *args): return True
    def click_key(self, *args): return True
    def input_text(self, *args): return True
    def key_down(self, *args): return True
    def key_up(self, *args): return True
    def click(self, *args): return True


class EquipMakeOnceTests(unittest.TestCase):
    def test_close_missed_crafts_once(self):
        for bundle in BUNDLES:
            with self.subTest(bundle):
                (names, timed_out), = self.run_tasks(bundle, CLOSE_MISSED, 1)
                self.assertEqual(names.count(MAKE), 1)
                self.assertFalse(timed_out)
                self.assertEqual(names, [ENTRY, MAKE, DEFAULT_ON_ERROR])

    def test_normal_path_goes_back_after_craft(self):
        for bundle in BUNDLES:
            with self.subTest(bundle):
                (names, timed_out), = self.run_tasks(bundle, CLOSE_SHOWN, 1)
                self.assertFalse(timed_out)
                # BACK 借的是 MAKE 的识别；MAKE 的次数此时已用完，BACK 仍须命中
                self.assertEqual(names, [ENTRY, MAKE, CLOSE, BACK, TO_GUI])

    def test_each_task_crafts_once(self):
        runs = self.run_tasks("base", CLOSE_MISSED, 2)
        for names, timed_out in runs:
            self.assertEqual(names.count(MAKE), 1)
            self.assertFalse(timed_out)

    def run_tasks(self, bundle, overrides, count):
        """同一 Resource、同一 Tasker 上从 ENTRY 依次跑 count 个任务。"""
        results = []
        # MaaFramework keeps its log handle open until process exit on Windows.
        with tempfile.TemporaryDirectory(prefix="mfabd2-equip-", ignore_cleanup_errors=True) as directory:
            Tasker.set_log_dir(directory)
            Tasker.set_stdout_level(LoggingLevelEnum.Off)
            Tasker.set_save_draw(False)
            Tasker.set_save_on_error(False)
            resource = Resource()
            controller = BlackScreen()
            tasker = Tasker()
            try:
                for path in BUNDLES[bundle]:
                    self.assertTrue(resource.post_bundle(path).wait().succeeded)
                self.assertTrue(resource.override_pipeline(overrides))
                self.assertTrue(controller.post_connection().wait().succeeded)
                self.assertTrue(tasker.bind(resource, controller))
                for _ in range(count):
                    results.append(self.run_once(tasker))
                return results
            finally:
                tasker.post_stop().wait()
                del tasker
                resource.clear()
                Tasker.set_log_dir("")

    def run_once(self, tasker):
        # 自环没被限住时会一直敲，看门狗停掉后交给断言报错
        fired = threading.Event()
        watchdog = threading.Timer(WATCHDOG_S, lambda: (fired.set(), tasker.post_stop()))
        watchdog.start()
        try:
            detail = tasker.post_task(ENTRY).wait().get()
            self.assertIsNotNone(detail)
            assert detail
            names = [node.name for node in detail.nodes if node and node.name]
            return names, fired.is_set()
        finally:
            watchdog.cancel()


if __name__ == "__main__":
    unittest.main()
