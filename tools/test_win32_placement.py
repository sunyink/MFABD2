"""Exercise the native adapter on a disposable window, never the game."""
import ctypes as C
from ctypes import wintypes as W
import os
from pathlib import Path
import sys
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'agent'))


@unittest.skipUnless(os.name == 'nt', 'requires Windows')
class PlacementTest(unittest.TestCase):
    def setUp(self):
        from startup.win32 import WindowsAPI

        user = C.WinDLL('user32', use_last_error=True)
        user.CreateWindowExW.argtypes = [W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD,
                                        C.c_int, C.c_int, C.c_int, C.c_int,
                                        W.HWND, W.HMENU, W.HINSTANCE, W.LPVOID]
        user.CreateWindowExW.restype = W.HWND
        user.DestroyWindow.argtypes = [W.HWND]
        hwnd = user.CreateWindowExW(0, 'STATIC', 'placement test', 0x00CF0000,
                                    100, 120, 400, 300, None, None, None, None)
        self.assertTrue(hwnd)
        self.addCleanup(user.DestroyWindow, hwnd)
        self.hwnd = hwnd
        self.api = WindowsAPI()
        with self.api as api:
            self.original = api.placement(hwnd)
            self.assertTrue(api.user.SetWindowPos(hwnd, None, 250, 270, 700, 500, 0x14))
            self.assertNotEqual(bytes(api.placement(hwnd).rcNormalPosition),
                                bytes(self.original.rcNormalPosition))

    def test_restore_placement_moves_and_resizes_a_real_window(self):
        with self.api as api:
            api.restore_placement(self.hwnd, self.original)
            self.assertEqual(bytes(api.placement(self.hwnd).rcNormalPosition),
                             bytes(self.original.rcNormalPosition))

    def test_restore_times_out_while_window_thread_is_unresponsive(self):
        from startup.common import PreparationError
        from startup.win32 import WindowsAPI

        errors = []

        def restore():
            try:
                with WindowsAPI() as api:
                    api.restore_placement(self.hwnd, self.original)
            except PreparationError as exc:
                errors.append(str(exc))

        # 等待期间窗口线程不处理消息，模拟游戏卡住。
        worker = threading.Thread(target=restore, daemon=True)
        worker.start()
        worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(errors), 1)
        self.assertIn("未在 1 秒内确认", errors[0])


if __name__ == '__main__':
    unittest.main()
