"""Small native adapter. Imported only for actual Win32 preparation."""

import ctypes as C
import ntpath
import os
import re
import time
from ctypes import wintypes as W

from .common import Cancelled, PreparationError

GAME_EXE = "browndust ii.exe"
STARTER_EXE = "browndust2starter.exe"
GAME_CLASS = "UnityWndClass"
GAME_TITLE = "BrownDust II"
WPF_ASYNCWINDOWPLACEMENT = 0x0004
WPF_RESTORETOMAXIMIZED = 0x0002
SW_SHOWNORMAL = 1
SW_SHOWMINIMIZED = 2
SW_SHOWMAXIMIZED = 3
SW_SHOWNOACTIVATE = 4
SW_SHOWMINNOACTIVE = 7
SW_SHOWNA = 8
MINIMIZED_PROPERTY = "MFABD2.MinimizedBeforeConnect"


class ProcessEntry(C.Structure):
    _fields_ = [("dwSize", W.DWORD), ("cntUsage", W.DWORD),
                ("th32ProcessID", W.DWORD), ("th32DefaultHeapID", C.c_size_t),
                ("th32ModuleID", W.DWORD), ("cntThreads", W.DWORD),
                ("th32ParentProcessID", W.DWORD), ("pcPriClassBase", W.LONG),
                ("dwFlags", W.DWORD), ("szExeFile", W.WCHAR * 260)]


class WindowPlacement(C.Structure):
    _fields_ = [("length", W.UINT), ("flags", W.UINT), ("showCmd", W.UINT),
                ("ptMinPosition", W.POINT), ("ptMaxPosition", W.POINT),
                ("rcNormalPosition", W.RECT)]


class WindowsAPI:
    def __init__(self):
        if os.name != "nt":
            raise PreparationError("PC 启动准备仅支持 Windows")
        self.user = C.WinDLL("user32", use_last_error=True)
        self.kernel = C.WinDLL("kernel32", use_last_error=True)
        self.enum_callback = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
        signatures = [
            (self.user, "EnumWindows", W.BOOL, [self.enum_callback, W.LPARAM]),
            (self.user, "IsWindow", W.BOOL, [W.HWND]),
            (self.user, "IsWindowVisible", W.BOOL, [W.HWND]),
            (self.user, "IsIconic", W.BOOL, [W.HWND]),
            (self.user, "SetPropW", W.BOOL, [W.HWND, W.LPCWSTR, W.HANDLE]),
            (self.user, "RemovePropW", W.HANDLE, [W.HWND, W.LPCWSTR]),
            (self.user, "IsZoomed", W.BOOL, [W.HWND]),
            (self.user, "GetForegroundWindow", W.HWND, []),
            (self.user, "GetWindowThreadProcessId", W.DWORD, [W.HWND, C.POINTER(W.DWORD)]),
            (self.user, "GetClassNameW", C.c_int, [W.HWND, W.LPWSTR, C.c_int]),
            (self.user, "GetWindowTextW", C.c_int, [W.HWND, W.LPWSTR, C.c_int]),
            (self.user, "GetClientRect", W.BOOL, [W.HWND, C.POINTER(W.RECT)]),
            (self.user, "GetWindowRect", W.BOOL, [W.HWND, C.POINTER(W.RECT)]),
            (self.user, "GetWindowPlacement", W.BOOL, [W.HWND, C.POINTER(WindowPlacement)]),
            (self.user, "SetWindowPlacement", W.BOOL, [W.HWND, C.POINTER(WindowPlacement)]),
            (self.user, "ShowWindowAsync", W.BOOL, [W.HWND, C.c_int]),
            (self.user, "SetWindowPos", W.BOOL, [W.HWND, W.HWND, C.c_int, C.c_int, C.c_int, C.c_int, W.UINT]),
            (self.user, "PostMessageW", W.BOOL, [W.HWND, W.UINT, W.WPARAM, W.LPARAM]),
            (self.user, "GetWindowLongW", W.LONG, [W.HWND, C.c_int]),
            (self.user, "SetWindowLongW", W.LONG, [W.HWND, C.c_int, W.LONG]),
            (self.user, "GetLayeredWindowAttributes", W.BOOL, [W.HWND, C.POINTER(W.DWORD), C.POINTER(W.BYTE), C.POINTER(W.DWORD)]),
            (self.user, "SetThreadDpiAwarenessContext", W.HANDLE, [W.HANDLE]),
            (self.kernel, "OpenProcess", W.HANDLE, [W.DWORD, W.BOOL, W.DWORD]),
            (self.kernel, "CloseHandle", W.BOOL, [W.HANDLE]),
            (self.kernel, "QueryFullProcessImageNameW", W.BOOL, [W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD)]),
            (self.kernel, "CreateToolhelp32Snapshot", W.HANDLE, [W.DWORD, W.DWORD]),
            (self.kernel, "Process32FirstW", W.BOOL, [W.HANDLE, C.POINTER(ProcessEntry)]),
            (self.kernel, "Process32NextW", W.BOOL, [W.HANDLE, C.POINTER(ProcessEntry)]),
        ]
        for dll, name, result, args in signatures:
            func = getattr(dll, name)
            func.restype, func.argtypes = result, args
        self.previous_dpi = None

    def __enter__(self):
        # Coordinate calls on this thread use physical pixels, without changing
        # the UI/controller process or the awareness of other agent threads.
        self.previous_dpi = self.user.SetThreadDpiAwarenessContext(C.c_void_p(-4))
        if not self.previous_dpi:
            raise PreparationError("无法启用物理像素坐标模式")
        return self

    def __exit__(self, *_):
        if self.previous_dpi:
            self.user.SetThreadDpiAwarenessContext(self.previous_dpi)
            self.previous_dpi = None

    def placement(self, hwnd):
        placement = WindowPlacement()
        placement.length = C.sizeof(placement)
        if not self.user.GetWindowPlacement(hwnd, C.byref(placement)):
            raise C.WinError(C.get_last_error())
        return placement

    def remember_minimized(self, hwnd):
        # pretask 和 Agent 分属两个进程。标记跟随窗口，重新连接时覆盖。
        if self.minimized(hwnd):
            self.user.SetPropW(hwnd, MINIMIZED_PROPERTY, 1)
        else:
            self.user.RemovePropW(hwnd, MINIMIZED_PROPERTY)

    def queue_placement(self, hwnd):
        placement = self.placement(hwnd)
        # 连接时 Maa 可能已将最小化窗口展开为透明、点击穿透的后台截图窗口。
        if self.user.RemovePropW(hwnd, MINIMIZED_PROPERTY) or self.pseudo_minimized(hwnd):
            if placement.showCmd == SW_SHOWMAXIMIZED:
                placement.flags |= WPF_RESTORETOMAXIMIZED
            placement.showCmd = SW_SHOWMINIMIZED
        return placement

    def restore_placement(self, hwnd, placement):
        request = WindowPlacement.from_buffer_copy(placement)
        request.flags |= WPF_ASYNCWINDOWPLACEMENT
        # SetWindowPlacement 直接展开最小化窗口或最大化时会激活游戏。
        # 先写入还原矩形，再由 ShowWindowAsync 无激活地展开。
        expand = (placement.showCmd == SW_SHOWMAXIMIZED and not self.maximized(hwnd)) or (
            placement.showCmd == SW_SHOWNORMAL and (self.minimized(hwnd) or self.maximized(hwnd)))
        if placement.showCmd == SW_SHOWMAXIMIZED:
            request.flags |= WPF_RESTORETOMAXIMIZED
        if expand or placement.showCmd == SW_SHOWMINIMIZED:
            request.showCmd = SW_SHOWMINNOACTIVE
        else:
            request.showCmd = SW_SHOWNA
        if not self.user.SetWindowPlacement(hwnd, C.byref(request)):
            raise C.WinError(C.get_last_error())
        if expand:
            self.user.ShowWindowAsync(hwnd, SW_SHOWNOACTIVATE)
        # 跨线程还原会投递到游戏窗口。确认位置后再让下一轮任务采样。
        deadline = time.monotonic() + 1
        while True:
            current = self.placement(hwnd)
            if (current.showCmd == placement.showCmd
                    and bytes(current.rcNormalPosition) == bytes(placement.rcNormalPosition)):
                return
            if time.monotonic() >= deadline:
                raise PreparationError("已请求还原，但未在 1 秒内确认窗口位置和状态")
            time.sleep(0.02)

    def _processes(self):
        snapshot = self.kernel.CreateToolhelp32Snapshot(2, 0)
        if snapshot == C.c_void_p(-1).value:
            raise C.WinError(C.get_last_error())
        processes = {}
        try:
            entry = ProcessEntry()
            entry.dwSize = C.sizeof(entry)
            more = self.kernel.Process32FirstW(snapshot, C.byref(entry))
            if not more:
                raise C.WinError(C.get_last_error())
            while more:
                processes[entry.th32ProcessID] = entry.szExeFile.lower()
                more = self.kernel.Process32NextW(snapshot, C.byref(entry))
        finally:
            self.kernel.CloseHandle(snapshot)
        return processes

    def process_path(self, pid):
        handle = self.kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ""
        try:
            buf, size = C.create_unicode_buffer(32768), W.DWORD(32768)
            if self.kernel.QueryFullProcessImageNameW(handle, 0, buf, C.byref(size)):
                return buf.value
            return ""
        finally:
            self.kernel.CloseHandle(handle)

    def window_pid(self, hwnd):
        pid = W.DWORD()
        self.user.GetWindowThreadProcessId(hwnd, C.byref(pid))
        return pid.value

    def _class(self, hwnd):
        buf = C.create_unicode_buffer(256)
        self.user.GetClassNameW(hwnd, buf, len(buf))
        return buf.value

    def _title(self, hwnd):
        buf = C.create_unicode_buffer(512)
        self.user.GetWindowTextW(hwnd, buf, len(buf))
        return buf.value

    def is_game(self, hwnd):
        return bool(self.user.IsWindow(hwnd) and self._class(hwnd) == GAME_CLASS
                    and ntpath.basename(self.process_path(self.window_pid(hwnd))).lower() == GAME_EXE)

    def scan(self):
        processes = self._processes()
        games, dialogs = [], []

        @self.enum_callback
        def collect(hwnd, _):
            if not self.user.IsWindowVisible(hwnd):
                return True
            exe = processes.get(self.window_pid(hwnd), "")
            # Match the UI's main-window filter before handing control back;
            # a transient Unity window with no final title is not connectable.
            if exe == GAME_EXE and self.is_game(hwnd) and self._title(hwnd) == GAME_TITLE:
                games.append(hwnd)
            elif exe == STARTER_EXE:
                dialogs.append(self._title(hwnd) or self._class(hwnd))
            return True

        if not self.user.EnumWindows(collect, 0):
            raise C.WinError(C.get_last_error())
        running = any(exe in (GAME_EXE, STARTER_EXE) for exe in processes.values())
        return games, running, tuple(sorted(set(dialogs)))

    def launch(self, *, check):
        import winreg
        from .pc_install import discover_installations, file_issue, select_installation

        selected = select_installation(discover_installations(check=check))
        phase = "校验官方启动入口"
        try:
            check()
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"browndust2\shell\open\command",
                                0, winreg.KEY_QUERY_VALUE) as key:
                command, kind = winreg.QueryValueEx(key, "")
            check()
            if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not isinstance(command, str):
                raise PreparationError("官方启动器注册命令不是字符串")
            match = re.match(r'^\s*(?:"([^"]+)"|(\S+))', os.path.expandvars(command))
            executable = next((part for part in match.groups() if part), "") if match else ""
            if ntpath.basename(executable).lower() != STARTER_EXE or file_issue(executable):
                raise PreparationError("官方启动器注册路径无效，请修复 PC 独立版安装")
            phase = "启动前复核游戏文件"
            check()
            issue = file_issue(selected.installation.path)
            if issue:
                raise PreparationError(issue)
            phase = "提交官方启动请求"
            check()
            os.startfile(selected.uri)
        except Cancelled:
            raise
        except (OSError, PreparationError) as exc:
            raise PreparationError("；".join([
                f"{phase}失败", *selected.diagnostics, str(exc) or type(exc).__name__])) from exc
        return selected

    def restore(self, hwnd):
        # 正常伪最小化会还原窗口并保持透明，但控制器重建或窗口消息尚未处理时，
        # 透明与 iconic 可能同时存在，所以以实际状态为准。这里只调整窗口几何状态；
        # 不改写截图控制器保存的透明度，避免与其恢复逻辑相互覆盖。
        if self.user.IsIconic(hwnd) or self.user.IsZoomed(hwnd):
            self.user.ShowWindowAsync(hwnd, 9)
            return False
        return True

    def minimized(self, hwnd):
        return bool(self.user.IsIconic(hwnd))

    def maximized(self, hwnd):
        return bool(self.user.IsZoomed(hwnd))

    def foreground(self, hwnd):
        return (self.user.GetForegroundWindow() or 0) == hwnd

    def pseudo_minimized(self, hwnd):
        style = self.user.GetWindowLongW(hwnd, -20)
        if style & 0x80020 != 0x80020:
            return False
        color, alpha, flags = W.DWORD(), W.BYTE(), W.DWORD()
        return bool(self.user.GetLayeredWindowAttributes(hwnd, C.byref(color), C.byref(alpha), C.byref(flags))
                    and flags.value & 2 and alpha.value == 0)

    def clear_pseudo_minimize(self, hwnd):
        # 只在控制器连接前调用：此时没有截图控制器持有这个窗口，透明状态只可能是
        # 上次会话的遗留。连接后再改会与框架保存的原始状态相互覆盖，见 restore()。
        # 去掉 WS_EX_LAYERED 时系统一并丢弃 alpha，不必再写 SetLayeredWindowAttributes。
        style = self.user.GetWindowLongW(hwnd, -20)
        C.set_last_error(0)
        if not self.user.SetWindowLongW(hwnd, -20, style & ~0x80020) and C.get_last_error():
            raise C.WinError(C.get_last_error())
        if self.user.GetWindowLongW(hwnd, -20) & 0x80020:
            raise PreparationError("写入后窗口仍带透明或点击穿透样式")

    def minimize(self, hwnd):
        if not self.user.IsWindow(hwnd):
            raise PreparationError("最小化前游戏窗口已失效")
        C.set_last_error(0)
        if not self.user.ShowWindowAsync(hwnd, 6):
            raise PreparationError(f"发送最小化请求失败（Windows 错误码 {C.get_last_error()}）")

    def fullscreen(self, hwnd):
        return not bool(self.user.GetWindowLongW(hwnd, -16) & 0x00C00000)

    def client_size(self, hwnd):
        rect = W.RECT()
        if not self.user.GetClientRect(hwnd, C.byref(rect)):
            raise C.WinError(C.get_last_error())
        return rect.right - rect.left, rect.bottom - rect.top

    def resize_client(self, hwnd, target):
        width, height = self.client_size(hwnd)
        rect = W.RECT()
        if not self.user.GetWindowRect(hwnd, C.byref(rect)):
            raise C.WinError(C.get_last_error())
        outer_width = rect.right - rect.left + target[0] - width
        outer_height = rect.bottom - rect.top + target[1] - height
        # Async positioning avoids blocking on the game's UI thread.
        if not self.user.SetWindowPos(hwnd, None, 0, 0, outer_width, outer_height, 0x4000 | 0x16):
            raise C.WinError(C.get_last_error())

    def exit_fullscreen(self, hwnd):
        # Unity's Alt+Enter handling; never rewrite Unity window styles.
        for msg, param in ((0x104, 1 | (0x1C << 16) | (1 << 29)),
                           (0x105, 1 | (0x1C << 16) | (1 << 29) | (3 << 30))):
            if not self.user.PostMessageW(hwnd, msg, 0x0D, param):
                raise C.WinError(C.get_last_error())
