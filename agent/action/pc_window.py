"""PC 端窗口相关的 Custom Action：关闭棕色尘埃2 PC 客户端（替代 ADB StopApp）、任务中途重启它。

窗口尺寸、退出全屏与最小化不在这里：统一由任务首节点的 startup sink
（agent/startup/pc.py）按「PC 窗口分辨率」选项处理，中途重启后也调它再整理一遍。

仅在 Windows 平台有效，其他平台直接跳过。
"""

import sys
import time
from maa.agent.agent_server import AgentServer
from maa.custom_action import CustomAction
from maa.context import Context
from utils import mfaalog

# 游戏窗口类名（Win32 controller 里配置的 class_regex）
WINDOW_CLASS = "UnityWndClass"
# 游戏窗口标题子串。UnityWndClass 是所有 Unity 游戏共用的类名，
# 只按类名匹配会误抓同时在跑的其他 Unity 游戏（实测抓到过 Steam 游戏，
# resize 顶不动 4K 全屏窗口而误报"游戏锁定分辨率"；StopApp 则会误杀）。
WINDOW_TITLE = "BrownDust"


def _find_game_hwnd():
    """枚举顶层窗口，返回首个 类名+标题 都匹配且可见的游戏窗口 hwnd（找不到返回 HWND(0)，falsy）。

    仅 win32。
    """
    import ctypes
    import ctypes.wintypes

    user32 = ctypes.windll.user32
    found = ctypes.wintypes.HWND(0)

    def enum_callback(hwnd, lparam):
        nonlocal found
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, buf, 256)
        if buf.value == WINDOW_CLASS and user32.IsWindowVisible(hwnd):
            title_buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, title_buf, 256)
            if WINDOW_TITLE in title_buf.value:
                found = hwnd
                return False  # 停止枚举
        return True

    WNDENUMPROC = ctypes.WINFUNCTYPE(
        ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM
    )
    user32.EnumWindows(WNDENUMPROC(enum_callback), 0)
    return found


def _find_and_close_window() -> tuple[bool, str]:
    """
    查找棕色尘埃2 PC客户端窗口并关闭。

    ADB 的 StopApp 在 Win32 控制器无对应动作，这里用窗口/进程 API 替代：
    优先 WM_CLOSE 优雅关闭，2.5s 未消失则按 PID 强杀（对齐 StopApp 硬关语义）。

    Returns:
        (success: bool, message: str)
    """
    if sys.platform != "win32":
        return True, "非Windows平台，跳过关闭游戏"

    try:
        import ctypes
        import ctypes.wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        # 显式声明返回/参数类型，避免 64 位下句柄被截断
        kernel32.OpenProcess.restype = ctypes.wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [
            ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD
        ]
        kernel32.TerminateProcess.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.UINT]
        kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
        user32.GetWindowThreadProcessId.argtypes = [
            ctypes.wintypes.HWND, ctypes.POINTER(ctypes.wintypes.DWORD)
        ]

        hwnd = _find_game_hwnd()
        if not hwnd:
            return True, f"未找到 '{WINDOW_CLASS}'+标题含'{WINDOW_TITLE}' 游戏窗口，游戏可能已关闭，跳过"

        title_buf = ctypes.create_unicode_buffer(256)
        user32.GetWindowTextW(hwnd, title_buf, 256)
        title = title_buf.value

        # 1) 优雅关闭：发 WM_CLOSE 后轮询窗口是否消失（秒关早退，最长 2.5s，不做固定阻塞）
        WM_CLOSE = 0x0010
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        deadline = time.time() + 2.5
        while time.time() < deadline:
            time.sleep(0.1)
            if not _find_game_hwnd():
                return True, f"窗口 '{title}' 已通过 WM_CLOSE 关闭"

        # 2) 强杀兜底
        pid = ctypes.wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return False, f"窗口 '{title}' 未响应 WM_CLOSE 且拿不到 PID，无法强关"

        PROCESS_TERMINATE = 0x0001
        h_proc = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid.value)
        if not h_proc:
            err = ctypes.GetLastError()
            return False, f"OpenProcess 失败(pid={pid.value}, err={err})"
        try:
            ok = kernel32.TerminateProcess(h_proc, 0)
        finally:
            kernel32.CloseHandle(h_proc)
        if not ok:
            err = ctypes.GetLastError()
            return False, f"TerminateProcess 失败(pid={pid.value}, err={err})"

        time.sleep(0.5)
        return True, f"窗口 '{title}' 未响应 WM_CLOSE，已强制结束进程(pid={pid.value})"

    except ImportError as e:
        return False, f"缺少依赖: {e}"
    except Exception as e:
        return False, f"关闭游戏窗口时发生异常: {e}"


@AgentServer.custom_action("PC_StopApp")
class PC_StopApp(CustomAction):
    """
    关闭棕色尘埃2 PC客户端窗口（替代 ADB StopApp）。

    pipeline 用法:
        {
            "action": "Custom",
            "custom_action": "PC_StopApp"
        }

    优雅 WM_CLOSE 优先，2.5s 未关则按 PID 强杀；游戏已关时 no-op 成功。
    """

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        success, message = _find_and_close_window()
        if success:
            print(f"[PC_StopApp] ✅ {message}")
        else:
            print(f"[PC_StopApp] ❌ {message}")
        return success


REBIND_NODE = "PC_RestartGame_Rebind"


def _rebind(context: Context, timeout_ms: int) -> bool:
    """让控制器换到现在的游戏窗口；本来就绑着它时框架直接返回成功，同时开着几个游戏窗口时失败。

    BindTarget 是 MaaFw 6.0 的动作。写进资源 JSON 的话，5.x 内核会整个资源包加载失败，
    所以只在这里临时覆盖出来。
    """
    from startup.win32 import GAME_CLASS, GAME_TITLE

    detail = context.run_action(REBIND_NODE, pipeline_override={REBIND_NODE: {
        "action": "BindTarget",
        "win32": {"class_regex": f"^{GAME_CLASS}$", "window_regex": f"^{GAME_TITLE}$"},
        "bind_timeout": timeout_ms,
        "pre_delay": 0,
        "post_delay": 0,
    }})
    return bool(detail and detail.success)


@AgentServer.custom_action("PC_RestartGame")
class PC_RestartGame(CustomAction):
    """
    任务中途重启 PC 游戏，并让控制器换到新窗口（PC 上替代 ADB 的 StopApp + StartApp）。

    pipeline 用法:
        {
            "action": "Custom",
            "custom_action": "PC_RestartGame"
        }

    成功后游戏停在启动画面，登录流程由节点的 next 接着走。
    失败时停掉整个队列：绑着的窗口已经没了，后面的任务也跑不了。
    """

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        from startup.common import Cancelled

        try:
            self._restart(context)
            return True
        except Cancelled:
            mfaalog.info("[PC重启] 收到停止请求，已中断")
        except Exception as exc:
            mfaalog.error(f"[PC重启] {str(exc) or type(exc).__name__}；已停止整个队列。"
                          "请手动重开游戏再点一次开始，会从没做完的任务接着跑")
            context.tasker.post_stop()
        return False

    @staticmethod
    def _restart(context: Context) -> None:
        from startup.common import Budget, PreparationError
        from startup.pc import relaunch
        from startup.sink import guard
        from startup.win32 import WindowsAPI

        with WindowsAPI() as api:
            old_pid = 0
            # 先试换绑再关游戏：换不了绑还把游戏关掉，只会更糟。游戏已经闪退（没有窗口）时没什么可试的。
            if windows := api.scan()[0]:
                if len(windows) > 1:
                    raise PreparationError(f"同时开着 {len(windows)} 个游戏窗口，不知道该重启哪个")
                if not _rebind(context, 0):
                    raise PreparationError("当前 MaaFramework 不能在任务中途更换窗口（需要 6.0 以上）")
                old_pid = api.window_pid(windows[0])  # 窗口一关就查不到了
            closed, message = _find_and_close_window()
            if not closed:
                raise PreparationError(message)
            mfaalog.info(f"[PC重启] {message}")
            # 启动器可能要先更新程序，沿用启动准备的 5 分钟预算。
            budget = Budget(mfaalog.info, lambda: context.tasker.stopping, warn=mfaalog.warning)
            relaunch(api, budget, old_pid)
            if not _rebind(context, 10000):
                raise PreparationError("新的游戏窗口已经出现，但没能换绑过去")
            budget.success()
        guard.realign(context)
        mfaalog.info("[PC重启] 已换到新的游戏窗口，接着走登录流程")


@AgentServer.custom_action("PC_StopQueue")
class PC_StopQueue(CustomAction):
    """停掉整个队列；框架自带的 StopTask 只停当前任务。为什么停，由节点的 focus 告诉用户。"""

    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        context.tasker.post_stop()
        return True
