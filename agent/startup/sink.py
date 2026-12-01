"""Synchronous Context events run before the first business screenshot."""

from maa.agent.agent_server import AgentServer
from maa.context import ContextEventSink
from maa.controller import ControllerEventSink
from maa.event_sink import NotificationType
from maa.tasker import TaskerEventSink
from utils import mfaalog
from utils.queue_hold import is_queue_hold

from .guard import StartupGuard
# ADB 由普通 StartGame pipeline 启动，暂不运行公共前台探测与等待。
guard = StartupGuard(mfaalog.info, mfaalog.error, warn=mfaalog.warning)

# MaaFw 5.12.2's context-sink decorator does not initialize its ctypes binding.
# Initialize explicitly instead of depending on unrelated action import order.
AgentServer._set_api_properties()

# MFAA 的队列占位任务不是用户任务：不做启动准备，也不算一个任务结束。

@AgentServer.context_sink()
class StartupSink(ContextEventSink):
    def on_node_pipeline_node(self, context, noti_type, detail):
        if is_queue_hold(detail.name):
            return
        if noti_type == NotificationType.Starting:
            # Nested run_task events have a new task id; their cloned Context
            # still identifies the top-level task that owns this preparation.
            guard.ensure(context)


@AgentServer.tasker_sink()
class StartupTaskSink(TaskerEventSink):
    def on_tasker_task(self, tasker, noti_type, detail):
        if is_queue_hold(detail.entry):
            return
        if noti_type in (NotificationType.Succeeded, NotificationType.Failed):
            guard.task_finished(detail.uuid, detail.task_id)


@AgentServer.controller_sink()
class StartupControllerSink(ControllerEventSink):
    def on_controller_action(self, controller, noti_type, detail):
        if detail.action == 'inactive' and noti_type == NotificationType.Succeeded:
            guard.controller_inactive(detail.uuid, detail.info.get('hwnd'))
