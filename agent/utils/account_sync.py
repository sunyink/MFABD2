"""Select an account once per root Context task, without Tasker event delivery.

The client decides where the account comes from, never whichever value happens
to be present. MFAA's instance file owns the independent switch and user number,
not the task checkbox; its global options are shared across instances, so an
injected value is never read there. Android APKs intentionally use account 0.
Other clients read the value injected into the current task (VS Code MaaSupport
keeps global options per task, so every task carries it). Release interfaces put
the switch on the multi-save task, so AUTO-MAS / MXU deliver it to that task only;
its action keeps the number for the later tasks of this agent process. That is
safe only while one agent process serves one instance's run: AUTO-MAS and MXU start
a new agent per run, other clients are trusted by decision, not verified.
Running from source (dev mode) falls back to account 0 when nothing is injected
or kept, so a single node can be debugged; release packages still block.
Business callbacks must synchronize before accessing PersistentStore, including
cached task decisions.
"""
from collections import OrderedDict
import os
from pathlib import Path
from threading import RLock

from . import mfaalog as logger
from .instance_account_config import (
    INJECT_NODE, AccountSelection, STOP_ENTRY, parse_injected_account, read_instance_account,
)
from .persistent_store import PersistentStore

MFAA_CLIENT = "MFAAvalonia"


def account_source(android: bool, instance_id: str, client: str) -> str:
    if android:
        return "android"
    # MFAA without an instance ID stays on its own path, so the error names the real cause.
    if instance_id or client == MFAA_CLIENT:
        return "mfaa"
    return "injected"


class AccountSession:
    def __init__(self, project_root: Path, instance_id: str, *, android=False, injected=False,
                 client="", store=PersistentStore, dev_default=False):
        self.project_root = Path(project_root)
        self.instance_id = instance_id
        self.source = "android" if android else "injected" if injected else "mfaa"
        self.client = client
        self.store = store
        self.dev_default = dev_default and self.source == "injected"
        self._choices = OrderedDict()
        self._reported = set()
        self._lock = RLock()
        self._kept = None  # injected clients: what the multi-save task delivered last, valid or not

    @property
    def source_label(self) -> str:
        if self.source == "injected":
            return f"任务注入（{self.client or '未知客户端'}）"
        return "Android 单档" if self.source == "android" else "MFAA 实例设置"

    def _select(self, context) -> AccountSelection:
        if self.source == "android":
            return AccountSelection("0", False)
        if self.source == "injected":
            node = context.get_node_object(INJECT_NODE)
            if node is None:
                return AccountSelection(reason=f"缺少节点 {INJECT_NODE}，请更新 base 资源")
            attach = node.attach
            if isinstance(attach, dict) and attach.get("account_id") in (None, ""):
                with self._lock:
                    kept = self._kept
                if kept is not None:
                    return kept if kept.valid else AccountSelection(
                        reason=f"「⚙️ 多存档」下发的存档号不可用：{kept.reason}")
                if self.dev_default:
                    # e.g. VS Code debugging from a single node, where no account is injected.
                    logger.warning("[Account] 本任务没有下发存档号；源码运行（dev）按 0 号档继续，发布包仍会拦截")
                    return AccountSelection("0")
                return AccountSelection(reason=f"还没有收到存档号：请勾选任务「⚙️ 多存档」并排在队列最前"
                                               f"（当前客户端 {self.client or '未知'} 不是 MFAA，存档号由该任务下发）")
            return parse_injected_account(attach)
        return read_instance_account(self.project_root, self.instance_id)

    def keep_task_account(self, context) -> AccountSelection | None:
        """Task「⚙️ 多存档」: keep the number it delivered for later tasks of this agent process.

        Injected clients only; MFAA reads its instance file and Android is fixed. Each run
        replaces the kept choice, an unusable or unreadable one included, so later tasks block
        instead of falling back to an older number. Tasks that already selected keep their account.
        """
        if self.source != "injected":
            return None
        try:
            node = context.get_node_object(INJECT_NODE)
            attach = None if node is None else node.attach
            if node is None:
                selection = AccountSelection(reason=f"缺少节点 {INJECT_NODE}，请更新 base 资源")
            elif isinstance(attach, dict) and attach.get("account_id") in (None, ""):
                selection = AccountSelection(reason="没有收到存档号，客户端没有下发这个任务的选项")
            else:
                selection = parse_injected_account(attach)
        except Exception as exc:
            selection = AccountSelection(reason=f"读取本任务下发的存档号失败：{exc}")
        with self._lock:
            self._kept = selection
        if selection.valid:
            logger.info(f"[Account] ⚙️ 多存档：本次运行后续任务使用存档 {selection.account_id}"
                        f"（{self.client or '未知客户端'}）")
        else:
            logger.error(f"[Account] ⚙️ 多存档：{selection.reason}；本次运行后续任务会被拦下")
        return selection

    def sync(self, context, where="", *, stop=True) -> bool:
        """stop=False: an optional feature asks; a missing account blocks the store but leaves the task running."""
        key = None
        try:
            job_id = context.get_task_job().job_id
            if type(job_id) is not int or job_id <= 0:
                raise ValueError("无有效根任务 ID")
            key = (self.instance_id if self.source == "mfaa" else self.source, job_id)
            with self._lock:
                if key not in self._choices:
                    self._choices[key] = self._select(context)
                selection = self._choices[key]
                self._choices.move_to_end(key)
                while len(self._choices) > 128:
                    expired, _ = self._choices.popitem(last=False)
                    self._reported.discard((expired, "ready"))
                    self._reported.discard((expired, "blocked"))
                if selection.valid:
                    if not self.store.is_bound(key, selection.account_id):
                        self.store.bind_account(selection.account_id, key)
                    if (key, "ready") not in self._reported:
                        # An injection carries only the number, not the switch state.
                        mode = {True: "Yes", False: "No"}.get(selection.enabled, "-")
                        logger.info(f"[Account] 实例={self.instance_id or '-'} task={job_id} "
                                    f"启用多存档={mode} 存档={selection.account_id} 来源={self.source_label}")
                        self._reported.add((key, "ready"))
                    return True
                reason = selection.reason
                self.store.block_account(key)
        except Exception as exc:
            reason = f"账号初始化失败：{exc}"
            with self._lock:
                if key is not None:
                    self._choices[key] = AccountSelection(reason=reason)
                self.store.block_account(key)
        with self._lock:
            if (key, "blocked") not in self._reported:
                logger.error(f"[Account] {reason}；已禁止本任务读写账号存档 ({where})")
                self._reported.add((key, "blocked"))
        if not stop:
            return False
        # Stop this root Context, including recognition fallback candidates.
        try:
            result = context.run_action(STOP_ENTRY)
            if result is None or not result.success:
                logger.error("[Account] 当前任务停止动作失败；账号存档仍保持封锁")
        except Exception as exc:
            logger.error(f"[Account] 无法停止当前任务；账号存档仍保持封锁：{exc}")
        return False


_session = None


def configure_account_session(project_root: Path, *, android=False, dev=False, instance_id=None, client=None):
    global _session
    identity = os.environ.get("MFA_INSTANCE_ID", "").strip() if instance_id is None else instance_id
    client = os.environ.get("PI_CLIENT_NAME", "").strip() if client is None else client
    source = account_source(android, identity, client)
    _session = AccountSession(project_root, identity, android=source == "android",
                              injected=source == "injected", client=client, dev_default=dev)
    PersistentStore.block_account()
    fallback = "（dev：未下发时用 0 号档）" if _session.dev_default else ""
    logger.info(f"[Account] 客户端={client or '-'} 选档来源={_session.source_label}{fallback}")


def sync_from_context(context, where: str = "", *, stop: bool = True) -> bool:
    if _session is None:
        # Missing identity never silently means Android or the default account;
        # an injected client without a value is blocked the same way.
        configure_account_session(Path(__file__).resolve().parents[2])
    return _session.sync(context, where, stop=stop)


def keep_task_account(context):
    """Action of task「⚙️ 多存档」; returns the kept choice, or None outside injected clients."""
    return current_session().keep_task_account(context)


def current_session():
    """The configured session (source, project root, instance id), creating it like sync_from_context does."""
    if _session is None:
        configure_account_session(Path(__file__).resolve().parents[2])
    return _session
