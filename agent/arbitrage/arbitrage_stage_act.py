"""套利收尾小结：把这一轮没做成的事一起说一遍。"""

from maa.agent.agent_server import AgentServer
from maa.custom_action import CustomAction

from utils import mfaalog
from . import arbitrage_round


@AgentServer.custom_action("ArbitrageRunSummary")
class ArbitrageRunSummary(CustomAction):
    """只打日志，恒为成功。

    py 里没做成的事当场就记了账；pipeline 自己走掉的出口由本节点的 attach 说明，不必在那些节点上挂动作：
      reached      {节点名: [阶段名, 说明]}            走到过这个节点＝这件事没做成
      must_reach   {入口节点: [收尾节点, 阶段名, 说明]}  进过入口却没到过收尾＝半路退栈了
    """

    def run(self, context, argv):
        try:
            rules = context.get_node_object(argv.node_name).attach
            visited = {node.name for node in argv.task_detail.nodes}
            for node, (stage, text) in rules.get("reached", {}).items():
                if node in visited:
                    arbitrage_round.note(stage, text)
            for entry, (end, stage, text) in rules.get("must_reach", {}).items():
                if entry in visited and end not in visited:
                    arbitrage_round.note(stage, text)
        except Exception as exc:
            mfaalog.warning(f"[Arbitrage] 小结没能核对各阶段走到哪：{exc}")
        lines = sorted(arbitrage_round.notes(), key=lambda line: line[:1])      # ①②③④⑤ 按阶段归在一起
        if lines:
            mfaalog.warning(f"[Arbitrage] 本轮小结：{len(lines)} 件事没做成，其余照常\n" + "\n".join(f"· {line}" for line in lines))
        else:
            mfaalog.info("[Arbitrage] 本轮小结：没有记到没做成的事")
        return True
