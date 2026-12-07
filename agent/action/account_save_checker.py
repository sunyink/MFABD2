"""Account actions: the early check for StartGame, and the multi-save task's own action."""
from maa.custom_action import CustomAction
from maa.agent.agent_server import AgentServer
from utils import mfaalog
from utils.account_sync import current_session, keep_task_account, sync_from_context


@AgentServer.custom_action("SwitchAccountCheckpoint")
class SwitchAccountCheckpointAction(CustomAction):
    def run(self, context, argv):
        return sync_from_context(context, where="SwitchAccountCheckpoint")


@AgentServer.custom_action("MultiSaveConfig")
class MultiSaveConfigAction(CustomAction):
    """任务「⚙️ 多存档」的动作：非 MFAA 客户端把本任务下发的存档号记进 Agent 进程，MFAA 报出本实例当前的存档。

    非 MFAA 客户端的选项只在这个任务里下发，本次运行后面的任务靠这里记下的号；MFAA 每个任务自己读实例配置，
    这个任务勾不勾、跑没跑都一样。永远返回成功：号码不可用时记下原因，拦截交给后面的任务。
    """

    def run(self, context, argv):
        try:
            if current_session().source == "injected":
                keep_task_account(context)
            else:
                sync_from_context(context, where="MultiSaveConfig", stop=False)
        except Exception as exc:
            mfaalog.error(f"[Account] ❌ 多存档设置读取异常：{exc}")
        return True
