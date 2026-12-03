"""Queue and controller notification routing without native RPC."""
from enum import Enum
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'agent'))
maa = types.ModuleType('maa')
maa.__path__ = []
agent = types.ModuleType('maa.agent')
agent.__path__ = []
server_module = types.ModuleType('maa.agent.agent_server')


class Server:
    _set_api_properties = staticmethod(lambda: None)
    context_sink = tasker_sink = controller_sink = staticmethod(lambda: lambda cls: cls)


server_module.AgentServer = Server
context = types.ModuleType('maa.context')
context.ContextEventSink = object
controller = types.ModuleType('maa.controller')
controller.ControllerEventSink = object
tasker = types.ModuleType('maa.tasker')
tasker.TaskerEventSink = object
events = types.ModuleType('maa.event_sink')
events.NotificationType = Enum('NotificationType', 'Starting Succeeded Failed')
with patch.dict(sys.modules, {'maa': maa, 'maa.agent': agent, 'maa.agent.agent_server': server_module,
                              'maa.context': context, 'maa.controller': controller,
                              'maa.tasker': tasker, 'maa.event_sink': events}):
    from startup import sink


class SinkTests(unittest.TestCase):
    def test_queue_hold_is_ignored_and_terminal_releases_task(self):
        guard = Mock()
        with patch.object(sink, 'guard', guard):
            listener = sink.StartupTaskSink()
            for name in ('MFAA_QueueHold', 'MFAA_QueueHold_123'):
                listener.on_tasker_task(None, events.NotificationType.Succeeded,
                                        types.SimpleNamespace(entry=name, uuid='u', task_id=2))
            guard.task_finished.assert_not_called()
            for status in (events.NotificationType.Succeeded, events.NotificationType.Failed):
                listener.on_tasker_task(None, status,
                                        types.SimpleNamespace(entry='Daily', uuid='u', task_id=1))
            self.assertEqual(guard.task_finished.call_count, 2)
            guard.task_finished.assert_called_with('u', 1)

    def test_only_inactive_success_uses_event_data_without_controller_rpc(self):
        guard = Mock()
        controller_proxy = Mock()
        detail = types.SimpleNamespace(action='inactive', uuid='u', info={'hwnd': 123})
        with patch.object(sink, 'guard', guard):
            listener = sink.StartupControllerSink()
            listener.on_controller_action(controller_proxy, events.NotificationType.Starting, detail)
            listener.on_controller_action(controller_proxy, events.NotificationType.Failed, detail)
            listener.on_controller_action(controller_proxy, events.NotificationType.Succeeded,
                                          types.SimpleNamespace(action='screencap', uuid='u', info={'hwnd': 123}))
            guard.controller_inactive.assert_not_called()
            listener.on_controller_action(controller_proxy, events.NotificationType.Succeeded, detail)
        guard.controller_inactive.assert_called_once_with('u', 123)
        self.assertEqual(controller_proxy.mock_calls, [])


if __name__ == '__main__':
    unittest.main()
