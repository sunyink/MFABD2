"""Manual offline startup contract tests; Python 3.11+, no native imports."""

import importlib.abc
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace


class NoNativeImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "action" or fullname.startswith("action.") or fullname in (
            "startup.sink", "startup.win32", "maa"
        ) or fullname.startswith("maa."):
            raise AssertionError("Offline test attempted native import: " + fullname)
        return None


sys.meta_path.insert(0, NoNativeImports())
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from startup import adb, pc, guard
from startup.common import Budget, Cancelled, Prepared, PreparationError
from startup.options import PCOptions


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        if seconds < 0:
            raise AssertionError("negative sleep")
        self.now += seconds


class Job:
    def __init__(self, output=None, *, done=True, succeeded=True):
        self.output = output
        self.done = done
        self.succeeded = succeeded

    def get(self):
        if not self.done:
            raise AssertionError("read unfinished job")
        return self.output

    def wait(self):
        raise AssertionError("blocking wait is forbidden")


class Controller:
    def __init__(self, respond=None, *, kind="adb", uuid="device-1"):
        self.info = {"type": kind, "hwnd": 7}
        self.uuid = uuid
        self.respond = respond
        self.commands = []

    def post_shell(self, command, timeout):
        self.commands.append((command, timeout))
        answer = self.respond(command)
        return answer if isinstance(answer, Job) else Job(answer)


class NativeAPI:
    """Only the injected PC surface; never loads the Windows adapter."""
    def __init__(self, frames=None, *, valid=True, size=pc.TARGET):
        self.frames = list(frames or [([7], True, [])])
        self.valid = valid
        self.size = size
        self.scans = self.launches = self.resizes = 0
        self.handles = []

    def scan(self):
        self.scans += 1
        return self.frames.pop(0) if len(self.frames) > 1 else self.frames[0]

    def launch(self, *, check):
        check()
        self.launches += 1
        return SimpleNamespace(diagnostics=("选择唯一有效安装 10000002",))

    def is_game(self, hwnd):
        self.handles.append(hwnd)
        return self.valid

    def restore(self, hwnd):
        self.handles.append(hwnd)

    def fullscreen(self, hwnd):
        return False

    def minimized(self, hwnd):
        return False

    def maximized(self, hwnd):
        return False

    def pseudo_minimized(self, hwnd):
        return False

    def client_size(self, hwnd):
        return self.size

    def resize_client(self, hwnd, target):
        self.resizes += 1


class Tasker:
    def __init__(self, controller):
        self.controller = controller
        self.stopping = False
        self.stops = 0

    def post_stop(self):
        self.stops += 1
        return Job()


class Context:
    def __init__(self, controller, task_id=1):
        self.tasker = Tasker(controller)
        self.task_id = task_id

    def get_task_job(self):
        return SimpleNamespace(job_id=self.task_id)

    def get_node_object(self, name):
        if name != "StartGame_PCWindowOptions":
            raise AssertionError("Unexpected node: " + name)
        return SimpleNamespace(attach={})


class ContractTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.messages = []

    def budget(self, report=None, cancelled=lambda: False, **kwargs):
        return Budget(self.messages.append if report is None else report,
                      cancelled, clock=self.clock, sleep=self.clock.sleep, **kwargs)


class BudgetTests(ContractTest):
    def test_pause_handles_time_advancing_between_clock_reads(self):
        def advancing_clock():
            self.clock.now += 0.06
            return self.clock.now

        budget = Budget(self.messages.append, clock=advancing_clock,
                        sleep=self.clock.sleep)
        budget.pause(0.1)
        self.assertGreaterEqual(self.clock.now, budget.started + 0.1)

    def test_pause_handles_slow_cancellation_poll(self):
        def cancelled():
            self.clock.now += 0.15
            return False

        budget = self.budget(cancelled=cancelled)
        budget.pause(0.1)
        self.assertGreaterEqual(self.clock.now, 0.1)

    def test_pause_handles_slow_progress_report(self):
        def report(message):
            self.messages.append(message)
            if "已等待" in message:
                self.clock.now += 0.2

        budget = self.budget(report=report)
        self.clock.now = 30
        budget.pause(0.1)
        self.assertGreaterEqual(self.clock.now, 30.1)
        self.assertEqual(sum("已等待" in message for message in self.messages), 1)

    def test_success_report_does_not_revoke_readiness_at_deadline(self):
        budget = self.budget()
        self.clock.now = 300.1
        budget.success()
        self.assertIn("完成", self.messages[-1])

    def test_success_still_honors_cancellation(self):
        budget = self.budget(cancelled=lambda: True)
        with self.assertRaises(Cancelled):
            budget.success()

    def test_total_timeout_and_30_through_270_progress(self):
        budget = self.budget()
        with self.assertRaises(PreparationError):
            budget.pause(1000)
        self.assertEqual(self.clock.now, 300)
        progress = [int(re.search(r"已等待 (\d+) 秒", text)[1])
                    for text in self.messages if "已等待" in text]
        self.assertEqual(progress, list(range(30, 300, 30)))
        self.assertFalse(any("已等待 300" in text for text in self.messages))

    def test_phases_share_one_deadline(self):
        budget = self.budget()
        budget.pause(200)
        budget.phase = "second phase"
        with self.assertRaises(PreparationError):
            budget.pause(101)
        self.assertEqual(self.clock.now, 300)

    def test_cancel_during_pause(self):
        budget = self.budget(cancelled=lambda: self.clock.now >= 1)
        with self.assertRaises(Cancelled):
            budget.pause(300)
        self.assertLess(self.clock.now, 1.2)


class ADBTests(ContractTest):
    def test_unrelated_diagnostic_text_does_not_mask_foreground(self):
        output = "last exception: background error: not found\n" + f"mCurrentFocus=Window{{123 u0 {adb.PACKAGE}/.Main}}"
        self.assertEqual(adb.parse_foreground(output, ("mCurrentFocus=",)), adb.Foreground.GAME)
        self.assertEqual(adb.parse_foreground("mCurrentFocus=Window{123 u0 com.exception.launcher/.Main}", ("mCurrentFocus=",)), adb.Foreground.OTHER)
        self.assertEqual(adb.parse_foreground("Permission Denial: blocked\n" + output, ("mCurrentFocus=",)), adb.Foreground.UNKNOWN)

    GAME = "mCurrentFocus=Window{1 " + adb.PACKAGE + "/.MainActivity}"
    OTHER = "mCurrentFocus=Window{1 com.android.launcher/.Home}"

    def test_already_foreground_does_not_launch(self):
        controller = Controller(lambda cmd: self.GAME)
        self.assertFalse(adb.prepare(controller, self.budget()).changed)
        self.assertEqual([c for c, _ in controller.commands], ["dumpsys window windows"])

    def test_manual_foreground_after_unknown_uses_loading_branch(self):
        outputs = iter(["mCurrentFocus=null", "unknown", self.GAME])
        controller = Controller(lambda cmd: next(outputs))
        self.assertTrue(adb.prepare(controller, self.budget()).changed)
        self.assertTrue(all(cmd.startswith("dumpsys") for cmd, _ in controller.commands))

    def test_unknown_never_launches(self):
        controller = Controller(lambda cmd: "Permission Denial: inaccessible")
        with self.assertRaises(PreparationError):
            adb.prepare(controller, self.budget())
        self.assertTrue(all(c.startswith("dumpsys ") for c, _ in controller.commands))
        self.assertEqual(self.clock.now, 300)

    def test_am_then_monkey_each_once_even_if_game_never_arrives(self):
        def respond(command):
            if command.startswith("dumpsys"):
                return self.OTHER
            if command.startswith("cmd package"):
                return adb.PACKAGE + "/.MainActivity"
            return "Error: launch failed"
        controller = Controller(respond)
        with self.assertRaises(PreparationError):
            adb.prepare(controller, self.budget())
        launches = [c.split()[0] for c, _ in controller.commands
                    if c.startswith(("am ", "monkey "))]
        self.assertEqual(launches, ["am", "monkey"])
        self.assertEqual(sum(c.startswith("cmd package") for c, _ in controller.commands), 1)

    def test_resolve_failure_still_allows_monkey(self):
        launched = []
        def respond(command):
            if command.startswith("dumpsys"):
                return self.GAME if launched else self.OTHER
            if command.startswith("monkey "):
                launched.append(command)
                return "Events injected: 1"
            return "Error: unable to resolve Intent"
        controller = Controller(respond)
        self.assertTrue(adb.prepare(controller, self.budget()).changed)
        self.assertEqual(len(launched), 1)
        self.assertFalse(any(c.startswith("am ") for c, _ in controller.commands))

    def test_error_and_conflicting_foreground_are_unknown(self):
        for output in (None, "", "Error: " + self.OTHER,
                       "SecurityException " + self.GAME,
                       self.GAME + "\n" + self.OTHER,
                       "mCurrentFocus=null"):
            with self.subTest(output=output):
                self.assertEqual(adb.parse_foreground(output, ("mCurrentFocus=",)),
                                 adb.Foreground.UNKNOWN)

    def test_failed_job_output_cannot_become_other_foreground(self):
        controller = Controller(lambda cmd: Job(self.OTHER, succeeded=False))
        self.assertEqual(adb.foreground(controller, self.budget()), adb.Foreground.UNKNOWN)

    def test_activity_fallback_can_confirm_foreground(self):
        controller = Controller(lambda cmd: "Error: no window permission" if "window" in cmd
                                else "topResumedActivity=ActivityRecord{ " + adb.PACKAGE + "/.Main}")
        self.assertEqual(adb.foreground(controller, self.budget()), adb.Foreground.GAME)

    def test_unfinished_job_cannot_queue_followup(self):
        controller = Controller(lambda cmd: Job(done=False))
        with self.assertRaises(PreparationError):
            adb.prepare(controller, self.budget())
        self.assertEqual(len(controller.commands), 1)
        self.assertLessEqual(self.clock.now, 5.1)

    def test_cancellation_with_unfinished_job_does_not_queue(self):
        controller = Controller(lambda cmd: Job(done=False))
        with self.assertRaises(Cancelled):
            adb.prepare(controller, self.budget(cancelled=lambda: self.clock.now >= 0.5))
        self.assertEqual(len(controller.commands), 1)
        self.assertLess(self.clock.now, 0.7)


class PCTests(ContractTest):
    def test_minimize_exception_is_optional(self):
        api = NativeAPI()
        def fail(hwnd):
            raise OSError("minimize rejected")
        api.minimize = fail
        self.assertEqual(pc.prepare(api, self.budget(), hwnd=7,
                                    options=PCOptions(minimize=True)), Prepared())
        self.assertIn("minimize rejected", self.messages[-1])
        self.assertIn("继续任务", self.messages[-1])

    def test_confirmed_minimize_is_not_reported_as_failure(self):
        api = NativeAPI()
        api.minimize = lambda hwnd: setattr(api, "minimized", lambda hwnd: True)
        pc.prepare(api, self.budget(), hwnd=7, options=PCOptions(minimize=True))
        self.assertIn("最小化状态已确认", self.messages[-1])
        self.assertFalse(any("未确认" in message for message in self.messages))

    def test_minimize_does_not_swallow_cancellation_or_deadline(self):
        threshold = pc.GEOMETRY_STABLE_WINDOW + 0.2
        for cancelled, timeout, expected in (
            (lambda: self.clock.now >= threshold, 300, Cancelled),
            (lambda: False, threshold, PreparationError),
        ):
            with self.subTest(expected=expected):
                self.clock = Clock()
                api = NativeAPI()
                attempts = []
                api.minimize = attempts.append
                with self.assertRaises(expected):
                    pc.prepare(api, self.budget(cancelled=cancelled, timeout=timeout),
                               hwnd=7, options=PCOptions(minimize=True))
                self.assertEqual(attempts, [7])

    def test_window_lost_during_minimize_remains_fatal(self):
        api = NativeAPI()
        api.minimize = lambda hwnd: setattr(api, "valid", False)
        with self.assertRaisesRegex(PreparationError, "游戏窗口已失效"):
            pc.prepare(api, self.budget(), hwnd=7, options=PCOptions(minimize=True))

    def test_old_launcher_error_keeps_waiting_for_main_window(self):
        api = NativeAPI([([], True, ["ERROR"]), ([], True, ["ERROR"]), ([7], True, [])])
        pc.prepare(api, self.budget())
        self.assertEqual(api.launches, 0)
        self.assertEqual(api.scans, 3)
        self.assertTrue(any("ERROR" in text for text in self.messages))
        self.assertEqual(sum("本轮不发送启动请求" in text for text in self.messages), 1)

    def test_existing_process_can_disappear_before_the_only_launch(self):
        api = NativeAPI([([], True, []), ([], False, []), ([7], True, [])])
        self.assertTrue(pc.prepare(api, self.budget()).changed)
        self.assertEqual(api.launches, 1)
        self.assertEqual(sum("本轮不发送启动请求" in text for text in self.messages), 1)
        self.assertTrue(any("选择唯一有效安装 10000002" in text for text in self.messages))

    def relaunch_api(self, frames, alive=(), *, dies_when_killed=True):
        """中途重启用的替身：alive 是旧进程 41 依次的存活情况，用完后一直保持最后一个。"""
        api = NativeAPI(frames)
        states, api.killed, api.outside_job = list(alive), [], []

        def game_running(pid):
            self.assertEqual(pid, 41)
            if api.killed and dies_when_killed:
                return False
            return states.pop(0) if len(states) > 1 else bool(states and states[0])

        def launch(*, check, outside_job=False):
            api.outside_job.append(outside_job)
            return SimpleNamespace(**vars(NativeAPI.launch(api, check=check)), warning=api.warning)

        api.game_running, api.terminate, api.launch, api.warning = game_running, api.killed.append, launch, ""
        return api

    def test_relaunch_waits_for_the_old_process_and_ignores_a_resident_launcher(self):
        # 启动器一直留在后台：开队列时的准备见到它就不发启动请求，中途重启必须照发，否则白等到超时。
        api = self.relaunch_api([([], True, ["Starter"]), ([9], True, [])], [True, True, False])
        self.assertEqual(pc.relaunch(api, self.budget(), 41), 9)
        self.assertEqual((api.launches, api.killed), (1, []))
        self.assertAlmostEqual(self.clock.now, 0.5 * 2 + 2 + pc.SETTLE_AFTER_LAUNCH)

    def test_relaunch_starts_the_launcher_outside_the_agent_job(self):
        # agent 直接拉起的游戏会随 MFAA 关闭一起被结束；pretask 不在那个作业里，照旧直接拉起。
        api = self.relaunch_api([([9], True, [])])
        pc.relaunch(api, self.budget())
        self.assertEqual(api.outside_job, [True])
        api = self.relaunch_api([([], False, []), ([7], True, [])])
        pc.prepare(api, self.budget())
        self.assertEqual(api.outside_job, [False])

    def test_relaunch_passes_on_the_launcher_warning(self):
        api = self.relaunch_api([([9], True, [])])
        api.warning = "改为直接拉起"
        warnings = []
        pc.relaunch(api, self.budget(warn=warnings.append))
        self.assertEqual(warnings, ["[PC重启] 改为直接拉起"])

    def test_relaunch_kills_an_old_process_that_will_not_exit(self):
        api = self.relaunch_api([([9], True, [])], [True])
        self.assertEqual(pc.relaunch(api, self.budget(), 41), 9)
        self.assertEqual((api.killed, api.launches), ([41], 1))
        self.assertAlmostEqual(self.clock.now, pc.EXIT_WINDOW + 0.5 + pc.SETTLE_AFTER_LAUNCH)

    def test_relaunch_gives_up_soon_when_the_old_process_cannot_be_killed(self):
        api = self.relaunch_api([([9], True, [])], [True], dies_when_killed=False)
        with self.assertRaisesRegex(PreparationError, "退不掉"):
            pc.relaunch(api, self.budget(), 41)
        self.assertEqual((api.killed, api.launches), ([41], 0))
        self.assertLess(self.clock.now, 2 * pc.EXIT_WINDOW + 2)

    def test_relaunch_timeout_names_the_launcher_window(self):
        api = self.relaunch_api([([], True, ["Starter ERROR"])])
        with self.assertRaisesRegex(PreparationError, "等待新的游戏窗口（启动器窗口：Starter ERROR）"):
            pc.relaunch(api, self.budget(timeout=20))
        self.assertEqual(api.launches, 1)

    def test_relaunch_keeps_waiting_when_the_window_vanishes_before_ready(self):
        api = self.relaunch_api([([8], True, []), ([9], True, [])])
        api.is_game = lambda hwnd: hwnd == 9
        self.assertEqual(pc.relaunch(api, self.budget()), 9)
        self.assertEqual(api.launches, 1)

    def test_failed_discovery_is_not_retried(self):
        api = NativeAPI([([], False, [])])
        attempts = []
        def fail(*, check):
            check()
            attempts.append(True)
            raise PreparationError("安装记录读取不完整")
        api.launch = fail
        with self.assertRaisesRegex(PreparationError, "读取不完整"):
            pc.prepare(api, self.budget())
        self.assertEqual(attempts, [True])
        self.assertFalse(any("已调用官方启动器" in text for text in self.messages))

    def test_existing_verified_window_is_accepted_immediately(self):
        api = NativeAPI()
        pc.prepare(api, self.budget())
        self.assertEqual((api.launches, api.scans, self.clock.now), (0, 1, 0))

    def test_fullscreen_toggle_is_not_repeated_when_unresponsive(self):
        api = NativeAPI()
        api.toggles = 0
        api.fullscreen = lambda hwnd: True
        def toggle(hwnd):
            api.toggles += 1
        api.exit_fullscreen = toggle
        # 客户区尺寸本来就达标，所以卡在全屏不再是失败——但报告必须说实话。
        self.assertIsNotNone(pc.prepare(api, self.budget(), hwnd=7))
        self.assertEqual(api.toggles, 1)
        self.assertEqual(api.resizes, 0)
        self.assertLessEqual(self.clock.now, pc.RESIZE_WINDOW + 0.1)
        self.assertIn("仍为全屏", self.messages[-1])

    def test_minimized_window_is_not_accepted_until_restored(self):
        api = NativeAPI()
        api.minimized = lambda hwnd: self.clock.now < 0.4
        restores = []
        api.restore = restores.append
        pc.prepare(api, self.budget(), hwnd=7)
        self.assertEqual(restores, [7])
        self.assertGreaterEqual(self.clock.now, 0.4 + pc.GEOMETRY_STABLE_WINDOW)

    def test_fullscreen_exit_then_resize_is_verified(self):
        api = NativeAPI(size=(1920, 1080))
        api.is_fullscreen = True
        api.fullscreen = lambda hwnd: api.is_fullscreen
        api.exit_fullscreen = lambda hwnd: setattr(api, "is_fullscreen", False)
        api.resize_client = lambda hwnd, target: setattr(api, "size", target)
        pc.prepare(api, self.budget(), hwnd=7)
        self.assertFalse(api.is_fullscreen)
        self.assertEqual(api.size, (1280, 720))

    def test_never_launch_twice_while_waiting(self):
        api = NativeAPI([([], False, [])])
        with self.assertRaises(PreparationError):
            pc.prepare(api, self.budget())
        self.assertEqual(api.launches, 1)
        self.assertEqual(self.clock.now, 300)

    def test_main_window_arrives_immediately_after_launch(self):
        api = NativeAPI([([], False, []), ([7], True, [])])
        self.assertTrue(pc.prepare(api, self.budget()).changed)
        self.assertEqual((api.launches, api.scans), (1, 2))
        # 一轮 2 秒等待，加上亲手拉起后留给界面线程的就绪时间。
        self.assertGreaterEqual(self.clock.now, pc.SETTLE_AFTER_LAUNCH)
        self.assertLessEqual(self.clock.now, 2 + pc.SETTLE_AFTER_LAUNCH + 0.1)

    def test_multiple_games_are_left_to_the_client(self):
        # 多窗口交给软件自己的窗口选择 UI；pretask 只报数，不替用户决定。
        api = NativeAPI([([7, 8], True, [])])
        self.assertIsNotNone(pc.prepare(api, self.budget()))
        self.assertEqual((api.launches, api.resizes, api.handles), (0, 0, []))
        self.assertIn("2 个", self.messages[-1])

    def residue_api(self, frames=None, residue=(7,)):
        api = NativeAPI(frames)
        api.residue = set(residue)
        api.cleared = []
        api.pseudo_minimized = lambda hwnd: hwnd in api.residue
        def clear(hwnd):
            api.cleared.append(hwnd)
            api.residue.discard(hwnd)
        api.clear_pseudo_minimize = clear
        return api

    def test_residue_is_cleared_before_connection(self):
        api = self.residue_api()
        self.assertIsNotNone(pc.prepare(api, self.budget()))
        self.assertEqual((api.cleared, api.launches), ([7], 0))
        self.assertIn("已在连接前清除", self.messages[-1])

    def test_every_candidate_window_is_checked_for_residue(self):
        api = self.residue_api([([7, 8], True, [])], residue=(8,))
        pc.prepare(api, self.budget())
        self.assertEqual(api.cleared, [8])

    def test_clean_window_is_left_alone(self):
        api = self.residue_api(residue=())
        pc.prepare(api, self.budget())
        self.assertEqual(api.cleared, [])
        self.assertFalse(any("透明" in text for text in self.messages))

    def test_residue_cleanup_failure_does_not_block_startup(self):
        api = self.residue_api()
        def fail(hwnd):
            raise PreparationError("写入后窗口仍带透明或点击穿透样式")
        api.clear_pseudo_minimize = fail
        self.assertIsNotNone(pc.prepare(api, self.budget()))
        self.assertIn("清除遗留的透明与点击穿透失败", self.messages[-1])

    def test_residue_cleanup_does_not_swallow_cancellation(self):
        api = self.residue_api()
        def interrupt(hwnd):
            raise KeyboardInterrupt
        api.clear_pseudo_minimize = interrupt
        with self.assertRaises(KeyboardInterrupt):
            pc.prepare(api, self.budget())

    def test_invalid_bound_handle_never_rebinds(self):
        api = NativeAPI([([8], True, [])], valid=False)
        with self.assertRaises(PreparationError):
            pc.prepare(api, self.budget(), hwnd=7)
        self.assertEqual((api.scans, api.launches), (0, 0))
        self.assertEqual(set(api.handles), {7})

    def test_unmeasurable_size_is_bounded_and_fatal(self):
        # 量不出长宽比就无法判断识别坐标还准不准，只能停掉当前任务。
        for size in (None, (0, 0)):
            with self.subTest(size=size):
                self.clock = Clock()
                api = NativeAPI(size=size)
                with self.assertRaises(PreparationError):
                    pc.prepare(api, self.budget(), hwnd=7)
                self.assertLessEqual(self.clock.now, pc.RESIZE_WINDOW + 0.1)
                # 量不出尺寸就推不出边框，不能拿它去请求调整。
                self.assertEqual(api.resizes, 0)
                self.assertEqual(api.scans, 0)

    def test_restoring_window_is_waited_out_not_resized(self):
        # 框架施加伪最小化后的还原途中：不是 iconic，客户区却还是 0×0（实机 11-05，下个任务开头 36 ms）。
        api = NativeAPI()
        api.pseudo_minimized = lambda hwnd: True
        api.client_size = lambda hwnd: (0, 0) if self.clock.now < 0.15 else pc.TARGET
        pc.prepare(api, self.budget(), hwnd=7, options=PCOptions(minimize=True))
        self.assertEqual(api.resizes, 0)
        self.assertLess(self.clock.now, 0.5)
        self.assertIn(f"{pc._fmt(pc.TARGET)} → {pc._fmt(pc.TARGET)}（无需调整）", self.messages[-1])
        self.assertIn("最小化状态已确认", self.messages[-1])

    def test_wrong_size_but_matching_aspect_continues(self):
        # 1920×1080 与 720p 目标同为 16:9，框架按短边缩放即可，不该为此杀任务。
        api = NativeAPI(size=(1920, 1080))
        self.assertIsNotNone(pc.prepare(api, self.budget(), hwnd=7))
        self.assertLessEqual(self.clock.now, pc.RESIZE_WINDOW + 0.1)
        self.assertEqual(api.resizes, 1)
        self.assertEqual(api.scans, 0)
        self.assertTrue(any("短边" in text for text in self.messages))


class GuardTests(ContractTest):
    def test_realign_prepares_the_rebound_window_within_the_same_task(self):
        # sink 每个任务只整理首节点那一次；中途换绑后要对新窗口再来一遍，而且不再走「同一任务已做过」的短路。
        seen = []
        controller = Controller(kind="win32")
        instance = guard.StartupGuard(self.messages.append, self.messages.append, budget_factory=self.guard_budget,
                                      pc_prepare=lambda c, info, budget, options: seen.append(info["hwnd"]) or Prepared())
        context = Context(controller)
        instance.ensure(context)
        controller.info["hwnd"] = 9
        instance.ensure(context)
        instance.realign(context)
        self.assertEqual(seen, [7, 9])

    def guard_budget(self, report, cancelled, **kwargs):
        return self.budget(report, cancelled, **{k: v for k, v in kwargs.items() if k == "timeout"})

    def test_pending_resize_continues_without_minimize_and_next_task_rechecks(self):
        api = NativeAPI(size=(1920, 1080))
        attempts = []
        api.minimize = attempts.append

        def prepare(controller, info, budget, options):
            return pc.prepare(api, budget, hwnd=info["hwnd"], options=options)

        gate = self.make_guard(prepare)
        context = Context(Controller(kind="win32"))
        context.get_node_object = lambda name: SimpleNamespace(attach={"minimize": True})
        self.assertEqual(gate.ensure(context), Prepared())
        self.assertEqual(api.resizes, 1)
        self.assertEqual(attempts, [])
        # The delayed request takes effect after this task was allowed through.
        # Only the next task repeats preparation; the current task stays cached.
        api.size = (1280, 720)
        self.assertEqual(gate.ensure(context), Prepared())
        self.assertEqual(attempts, [])
        context.task_id = 2
        self.assertEqual(gate.ensure(context), Prepared())
        self.assertEqual(attempts, [7])
        self.assertEqual(context.tasker.stops, 0)
        self.assertEqual(gate.failures, {})
        self.assertEqual(self.errors, [])

    def test_unconfirmed_minimize_continues_and_next_task_retries(self):
        api = NativeAPI()
        attempts = []
        api.minimize = attempts.append
        def prepare(controller, info, budget, options):
            return pc.prepare(api, budget, hwnd=info["hwnd"], options=options)
        gate = self.make_guard(prepare)
        context = Context(Controller(kind="win32"))
        context.get_node_object = lambda name: SimpleNamespace(attach={"minimize": True})
        for task_id in (1, 1, 2):
            context.task_id = task_id
            self.assertEqual(gate.ensure(context), Prepared())
        # 每个任务只发一次请求——重发会让框架撤销自己刚设的伪最小化；task 1 的第二次
        # 调用命中去重缓存，所以总共两次。
        self.assertEqual(attempts, [7, 7])
        self.assertEqual(context.tasker.stops, 0)
        self.assertEqual(gate.failures, {})
        self.assertEqual(self.errors, [])
        self.assertEqual(sum("最小化未确认" in message for message in self.messages), 2)

    def test_identity_failure_does_not_poison_reconnection_or_other_types(self):
        gate = self.make_guard()
        class Unavailable:
            @property
            def info(self):
                raise RuntimeError()
        broken = Context(Unavailable())
        self.assertIsNone(gate.ensure(broken))
        self.assertEqual(broken.tasker.stops, 1)
        self.assertIn("RuntimeError", self.errors[-1])
        self.assertEqual(gate.ensure(Context(Controller(kind="custom"), 2)), Prepared())
        self.assertEqual(gate.ensure(Context(Controller(), 3)), Prepared())
        self.assertEqual(len(self.calls), 1)

    def make_guard(self, prepare=None):
        self.calls = []
        self.errors = []
        def prepared(*args):
            self.calls.append(args)
            return Prepared()
        return guard.StartupGuard(self.messages.append, self.errors.append,
                                  budget_factory=self.budget,
                                  adb_prepare=prepare or prepared, pc_prepare=prepare or prepared)

    def test_default_guard_bypasses_adb_without_identity_wait_or_failure_replay(self):
        gate = guard.StartupGuard(self.messages.append, self.fail, budget_factory=self.budget)
        controller = Controller(uuid=None)
        gate.failures[("adb", None)] = "previous failure"
        context = Context(controller)
        for task_id in (1, 1, 2):
            context.task_id = task_id
            self.assertEqual(gate.ensure(context), Prepared())
        self.assertEqual(controller.commands, [])
        self.assertEqual(context.tasker.stops, 0)
        self.assertEqual(gate.tasks, {})
        self.assertEqual(self.messages, [])
        self.assertEqual(self.clock.now, 0)

    def test_actual_type_bypasses_even_if_label_says_pc(self):
        gate = self.make_guard()
        for kind in ("playcover", "custom", "native_android", "", None):
            controller = Controller(kind=kind, uuid=None)
            controller.info["name"] = "PC客户端"
            context = Context(controller)
            self.assertEqual(gate.ensure(context), Prepared())
            self.assertEqual(context.tasker.stops, 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.messages, [])

    def test_actual_type_selects_pc_despite_adb_label(self):
        gate = self.make_guard()
        controller = Controller(kind="win32")
        controller.info["name"] = "Adb"
        gate.ensure(Context(controller))
        self.assertEqual(len(self.calls[0]), 4)

    def test_uuid_and_task_id_deduplicate_across_controller_objects(self):
        gate = self.make_guard()
        first = gate.ensure(Context(Controller(uuid="same"), 10))
        second = gate.ensure(Context(Controller(uuid="same"), 10))
        self.assertIs(first, second)
        self.assertEqual(len(self.calls), 1)
        gate.ensure(Context(Controller(uuid="other"), 10))
        self.assertEqual(len(self.calls), 2)

    def test_new_task_rechecks_and_explicit_task_id_is_used(self):
        gate = self.make_guard()
        context = Context(Controller(), 1)
        gate.ensure(context)
        context.task_id = 2
        gate.ensure(context)
        gate.ensure(context, task_id=3)
        gate.ensure(context, task_id=3)
        self.assertEqual(len(self.calls), 3)

    def test_failure_new_task_stops_fast_without_wait(self):
        attempts = []
        def fail(controller, budget):
            attempts.append(controller)
            budget.pause(1)
            raise PreparationError("contract failure")
        gate = self.make_guard(fail)
        context = Context(Controller())
        self.assertIsNone(gate.ensure(context))
        elapsed = self.clock.now
        context.task_id = 2
        self.assertIsNone(gate.ensure(context))
        self.assertEqual(len(attempts), 1)
        self.assertEqual(self.clock.now, elapsed)
        self.assertEqual(context.tasker.stops, 2)
        self.assertTrue(all("contract failure" in error for error in self.errors))

    def test_cancel_stops_without_poisoning_next_task(self):
        def prepare(controller, budget):
            budget.check()
            return Prepared()
        gate = self.make_guard(prepare)
        context = Context(Controller())
        context.tasker.stopping = True
        self.assertIsNone(gate.ensure(context))
        self.assertEqual(context.tasker.stops, 1)
        context.tasker.stopping = False
        context.task_id = 2
        self.assertEqual(gate.ensure(context), Prepared())
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
