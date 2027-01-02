"""Small native adapter. Imported only for actual Win32 preparation."""

import ctypes as C
import ntpath
import os
import re
import subprocess
from ctypes import wintypes as W
from dataclasses import replace

from .common import Cancelled, PreparationError

GAME_EXE = "browndust ii.exe"
STARTER_EXE = "browndust2starter.exe"
GAME_CLASS = "UnityWndClass"
GAME_TITLE = "BrownDust II"


class ProcessEntry(C.Structure):
    _fields_ = [("dwSize", W.DWORD), ("cntUsage", W.DWORD),
                ("th32ProcessID", W.DWORD), ("th32DefaultHeapID", C.c_size_t),
                ("th32ModuleID", W.DWORD), ("cntThreads", W.DWORD),
                ("th32ParentProcessID", W.DWORD), ("pcPriClassBase", W.LONG),
                ("dwFlags", W.DWORD), ("szExeFile", W.WCHAR * 260)]


def start_outside_job(executable, uri):
    """托 WMI（Windows 自带的管理服务）打开启动器，没打开就抛异常。

    MFAA 把 agent 放进一个「关闭即结束」、不许脱离的作业，agent 直接拉起的程序也落在里面：
    关掉 MFAA、或再点一次开始，启动器和游戏会跟着被结束。WMI 代开的程序不在作业里，
    用户、会话、桌面都和直接拉起时一样。
    """
    # 系统目录向 Windows 要，不从环境变量拼：MFAA 常以管理员身份运行，别让外面的变量决定去跑哪个程序。
    system = C.create_unicode_buffer(260)
    if not C.WinDLL("kernel32", use_last_error=True).GetSystemDirectoryW(system, len(system)):
        raise C.WinError(C.get_last_error())
    shell = ntpath.join(system.value, r"WindowsPowerShell\v1.0\powershell.exe")
    script = ("$ErrorActionPreference = 'Stop'; "
              "$result = Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
              "-Arguments @{CommandLine = $env:BD2_COMMAND; CurrentDirectory = $env:BD2_FOLDER}; "
              "exit $result.ReturnValue")
    try:
        # 路径可能带中文，经环境变量传，免得命令行按代码页转乱。
        done = subprocess.run(  # nosec
            [shell, "-NoProfile", "-NonInteractive", "-Command", script],
            env={**os.environ, "BD2_COMMAND": f'"{executable}" "{uri}"', "BD2_FOLDER": ntpath.dirname(executable)},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=30)
    except subprocess.TimeoutExpired:
        raise OSError("等了 30 秒没有回应") from None
    if done.returncode:
        raise OSError(f"WMI 返回 {done.returncode}")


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
            (self.user, "IsZoomed", W.BOOL, [W.HWND]),
            (self.user, "GetForegroundWindow", W.HWND, []),
            (self.user, "GetWindowThreadProcessId", W.DWORD, [W.HWND, C.POINTER(W.DWORD)]),
            (self.user, "GetClassNameW", C.c_int, [W.HWND, W.LPWSTR, C.c_int]),
            (self.user, "GetWindowTextW", C.c_int, [W.HWND, W.LPWSTR, C.c_int]),
            (self.user, "GetClientRect", W.BOOL, [W.HWND, C.POINTER(W.RECT)]),
            (self.user, "GetWindowRect", W.BOOL, [W.HWND, C.POINTER(W.RECT)]),
            (self.user, "ShowWindowAsync", W.BOOL, [W.HWND, C.c_int]),
            (self.user, "SetWindowPos", W.BOOL, [W.HWND, W.HWND, C.c_int, C.c_int, C.c_int, C.c_int, W.UINT]),
            (self.user, "PostMessageW", W.BOOL, [W.HWND, W.UINT, W.WPARAM, W.LPARAM]),
            (self.user, "GetWindowLongW", W.LONG, [W.HWND, C.c_int]),
            (self.user, "SetWindowLongW", W.LONG, [W.HWND, C.c_int, W.LONG]),
            (self.user, "GetLayeredWindowAttributes", W.BOOL, [W.HWND, C.POINTER(W.DWORD), C.POINTER(W.BYTE), C.POINTER(W.DWORD)]),
            (self.user, "SetThreadDpiAwarenessContext", W.HANDLE, [W.HANDLE]),
            (self.kernel, "OpenProcess", W.HANDLE, [W.DWORD, W.BOOL, W.DWORD]),
            (self.kernel, "TerminateProcess", W.BOOL, [W.HANDLE, W.UINT]),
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

    def game_running(self, pid):
        """这个游戏进程还在不在，不管它有没有窗口。"""
        return self._processes().get(pid) == GAME_EXE

    def terminate(self, pid):
        """强制结束进程；成没成由调用方再看 game_running。"""
        handle = self.kernel.OpenProcess(1, False, pid)
        if handle:
            self.kernel.TerminateProcess(handle, 0)
            self.kernel.CloseHandle(handle)

    def launch(self, *, check, outside_job=False):
        """拉起官方启动器。outside_job 给 agent 进程用（见 start_outside_job），不成就照旧直接拉起，并在 warning 里说明。"""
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
            match = re.match(r'^\s*(?:"([^"]+)"|(\S+))(.*)', os.path.expandvars(command), re.S)
            executable, arguments = (match[1] or match[2], match[3].strip()) if match else ("", "")
            if ntpath.basename(executable).lower() != STARTER_EXE or file_issue(executable):
                raise PreparationError("官方启动器注册路径无效，请修复 PC 独立版安装")
            phase = "启动前复核游戏文件"
            check()
            issue = file_issue(selected.installation.path)
            if issue:
                raise PreparationError(issue)
            phase = "提交官方启动请求"
            check()
            if outside_job:
                try:
                    # 不照搬注册表里的整段命令，只认「启动器 + 启动地址」这一种写法。
                    if arguments not in ('"%1"', "%1"):
                        raise OSError(f"注册命令带有别的参数：{arguments}")
                    start_outside_job(executable, selected.uri)
                    return selected
                except OSError as exc:
                    # 杀毒软件可能拦，精简过的系统可能没有 WMI；重启本身不该因此失败。
                    selected = replace(selected, warning=(
                        f"没能通过 WMI 拉起启动器（{exc}），改为直接拉起；这次关掉 MFAA 或再点开始时，游戏会一起被关"))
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
