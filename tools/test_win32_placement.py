"""Exercise the native adapter on a disposable window, never the game."""
import ctypes as C
from ctypes import wintypes as W
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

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

    def test_background_capture_restores_minimized_without_activation(self):
        with self.api as api, patch.object(api, 'pseudo_minimized', return_value=True):
            placement = api.queue_placement(self.hwnd)
            api.restore_placement(self.hwnd, placement)
            self.assertTrue(api.minimized(self.hwnd))
            self.assertFalse(api.foreground(self.hwnd))

    def test_minimized_before_connection_is_consumed_once(self):
        from startup.win32 import SW_SHOWMINIMIZED, SW_SHOWNORMAL

        with self.api as api:
            with patch.object(api, 'minimized', return_value=True):
                api.remember_minimized(self.hwnd)
            self.assertEqual(api.queue_placement(self.hwnd).showCmd, SW_SHOWMINIMIZED)
            self.assertEqual(api.queue_placement(self.hwnd).showCmd, SW_SHOWNORMAL)

    def test_maximized_window_keeps_its_normal_rectangle(self):
        from startup.win32 import SW_SHOWMAXIMIZED

        with self.api as api:
            self.original.showCmd = SW_SHOWMAXIMIZED
            with patch.object(api.user, 'ShowWindowAsync', side_effect=api.user.ShowWindow):
                api.restore_placement(self.hwnd, self.original)
            self.assertTrue(api.maximized(self.hwnd))
            self.assertEqual(bytes(api.placement(self.hwnd).rcNormalPosition),
                             bytes(self.original.rcNormalPosition))

    def test_restore_preserves_secondary_monitor_coordinates(self):
        from startup.win32 import WindowPlacement

        for left in (-1800, 2800):
            with self.subTest(left=left), self.api as api:
                saved = api.placement(self.hwnd)
                saved.rcNormalPosition = W.RECT(left, 120, left + 800, 720)
                # 单屏测试机上系统会把屏幕外的窗口移回主屏，记录实际提交给 Win32 的坐标。
                def apply(hwnd, request):
                    rect = C.cast(request, C.POINTER(WindowPlacement)).contents.rcNormalPosition
                    self.assertEqual((rect.left, rect.top, rect.right, rect.bottom),
                                     (left, 120, left + 800, 720))
                    return True

                with patch.object(api.user, 'SetWindowPlacement', side_effect=apply), \
                        patch.object(api, 'placement', return_value=saved):
                    api.restore_placement(self.hwnd, saved)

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
