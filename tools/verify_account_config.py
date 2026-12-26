"""Instance selection/storage regression tests. All files live in temporary dirs."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "agent")]
from utils.instance_account_config import (
    ACCOUNT_INPUT, ACCOUNT_OPTION, INJECT_NODE, STOP_ENTRY, SWITCH_OPTION, TASK_ENTRY,
    OptionDefaults, defaults_from_interface, parse_instance_account, read_instance_account,
)
from utils.account_sync import AccountSession, account_source
from utils.persistent_store import AccountNotReadyError, PersistentStore, SharedStore
from utils.runtime_environment import StoragePolicy


def config(number="1", index=0, checked=True):
    return {"TaskItems": [{"name": "renamed by user", "entry": TASK_ENTRY, "default_check": checked,
                           "option": [{"name": SWITCH_OPTION, "index": index, "sub_options": [
                               {"name": ACCOUNT_OPTION, "data": {ACCOUNT_INPUT: number}}]}]}]}


INTERFACE = {"option": {
    SWITCH_OPTION: {"type": "switch", "default_case": "Yes",
                    "cases": [{"name": "Yes", "option": [ACCOUNT_OPTION]}, {"name": "No"}]},
    ACCOUNT_OPTION: {"type": "input", "inputs": [{"name": ACCOUNT_INPUT, "default": "0", "verify": "^[0-9]+$"}]},
}}


def layered(option):
    return {"TaskItems": [{"name": "多存档", "entry": TASK_ENTRY, "option": [option]}]}


def interface_with(switch=None, account=None):
    document = deepcopy(INTERFACE)
    document["option"][SWITCH_OPTION].update(switch or {})
    document["option"][ACCOUNT_OPTION].update(account or {})
    return document


def store_type():
    return type("TestStore", (PersistentStore,), {
        "_initialized": False, "_storage_policy": None, "_directory_initialized": False,
        "_account_ready": False, "_bound_task_key": None, "_mounted_account_id": None,
        "_current_account_id": None, "_sanitized_account_id": None, "_degraded_readonly": False,
        "CONFIG_DIR": None, "FILE_PATH": None, "BACKUP_PATH": None,
    })


class Context:
    def __init__(self, job, attach=None):
        self.job = job
        self.attach = attach
        self.stops = []

    def get_task_job(self):
        return SimpleNamespace(job_id=self.job)

    def get_node_object(self, name):
        if name != INJECT_NODE or self.attach is None:
            return None
        return SimpleNamespace(attach=self.attach)

    def run_action(self, name):
        self.stops.append(name)
        return SimpleNamespace(success=True)


class ConfigTests(unittest.TestCase):
    def test_upstream_serializer_fixtures(self):
        # These option trees were emitted by MFAA's unmodified converter.
        folder = ROOT / "tools/fixtures/account_config"
        for name, expected in (("yes-unchecked", "001"), ("no-checked", "0"), ("yes-halfchecked", "2")):
            data = json.loads((folder / f"mfaa-{name}.json").read_text(encoding="utf-8-sig"))
            self.assertEqual(parse_instance_account(data).account_id, expected)

    def test_task_selection_and_name_do_not_select_account(self):
        for state in (True, False, None, "invalid-but-not-an-account-field"):
            self.assertEqual(parse_instance_account(config("001", checked=state)).account_id, "001")
        document = config("9")
        del document["TaskItems"][0]["default_check"]
        self.assertEqual(parse_instance_account(document).account_id, "9")

    def test_switch_no_ignores_hidden_input(self):
        for value in (None, "", "garbage", "123"):
            result = parse_instance_account(config(value, index=1))
            self.assertEqual((result.account_id, result.enabled), ("0", False))
        document = config(index=1)
        del document["TaskItems"][0]["option"][0]["sub_options"]
        self.assertEqual(parse_instance_account(document).account_id, "0")

    def test_yes_requires_ascii_digits_and_keeps_leading_zeroes(self):
        for value in ("0", "1", "001", "12345678901234567890"):
            self.assertEqual(parse_instance_account(config(value)).account_id, value)
        for value in ("", None, 1, True, " 1", "1 ", "-1", "1.0", "１２", "\0null"):
            with self.subTest(value=value):
                self.assertFalse(parse_instance_account(config(value)).valid)

    def test_invalid_or_missing_case_never_means_no(self):
        for index in (None, True, False, "1", -1, 2):
            self.assertFalse(parse_instance_account(config(index=index)).valid)

    def test_missing_task_and_invalid_structure(self):
        for document in (None, {}, {"TaskItems": []}, {"TaskItems": "bad"}):
            self.assertFalse(parse_instance_account(document).valid)
        document = config()
        document["TaskItems"][0]["entry"] = "Env_AccountSave_Switch"
        self.assertFalse(parse_instance_account(document).valid)

    def test_duplicate_task_and_option_conflicts(self):
        document = config("2")
        document["TaskItems"] *= 2
        self.assertEqual(parse_instance_account(document).account_id, "2")
        document = config("2")
        document["TaskItems"] += config("3")["TaskItems"]
        self.assertFalse(parse_instance_account(document).valid)
        document = config("0", index=1)
        document["TaskItems"] += config("0", index=0)["TaskItems"]
        self.assertFalse(parse_instance_account(document).valid)
        document = config("1")
        document["TaskItems"][0]["option"] += config("2")["TaskItems"][0]["option"]
        self.assertFalse(parse_instance_account(document).valid)
        document = config("1")
        children = document["TaskItems"][0]["option"][0]["sub_options"]
        children.append({"name": ACCOUNT_OPTION, "data": {ACCOUNT_INPUT: "2"}})
        self.assertFalse(parse_instance_account(document).valid)


class LayeredConfigTests(unittest.TestCase):
    """Newer MFAA stores only values that differ from the interface default."""

    def setUp(self):
        self.defaults = defaults_from_interface(INTERFACE)

    def result(self, option, defaults="interface"):
        selection = parse_instance_account(layered(option), self.defaults if defaults == "interface" else defaults)
        return selection.account_id, selection.enabled

    def test_unset_values_follow_the_interface_default(self):
        for option in ({"name": SWITCH_OPTION},
                       {"name": SWITCH_OPTION, "sub_options": []},
                       {"name": SWITCH_OPTION, "sub_options": [{"name": ACCOUNT_OPTION}]},
                       {"name": SWITCH_OPTION, "sub_options": [{"name": ACCOUNT_OPTION, "data": {}}]},
                       {"name": SWITCH_OPTION, "sub_options": [{"name": ACCOUNT_OPTION, "data": {ACCOUNT_INPUT: None}}]}):
            with self.subTest(option=option):
                self.assertEqual(self.result(option), ("0", True))
                # Without the interface an unset value is never guessed.
                self.assertFalse(parse_instance_account(layered(option)).valid)

    def test_saved_name_wins_over_index_and_must_exist(self):
        self.assertEqual(self.result({"name": SWITCH_OPTION, "index": 1, "selected_case": "No"}), ("0", False))
        self.assertEqual(self.result({"name": SWITCH_OPTION, "index": 1, "selected_case": "No"}, None), ("0", False))
        stale_index = {"name": SWITCH_OPTION, "index": 1, "selected_case": "Yes",
                       "sub_options": [{"name": ACCOUNT_OPTION, "data": {ACCOUNT_INPUT: "5"}}]}
        self.assertEqual(self.result(stale_index), ("5", True))
        for value in ("Maybe", "", 0, True):
            with self.subTest(value=value):
                self.assertFalse(parse_instance_account(
                    layered({"name": SWITCH_OPTION, "index": 0, "selected_case": value}), self.defaults).valid)

    def test_saved_number_overrides_the_default_and_is_still_checked(self):
        def number(data):
            return {"name": SWITCH_OPTION, "sub_options": [{"name": ACCOUNT_OPTION, "data": data}]}
        self.assertEqual(self.result(number({ACCOUNT_INPUT: "007"})), ("007", True))
        for data in ({ACCOUNT_INPUT: ""}, {ACCOUNT_INPUT: "x"}, {ACCOUNT_INPUT: 1}, "garbage", []):
            with self.subTest(data=data):
                self.assertFalse(parse_instance_account(layered(number(data)), self.defaults).valid)

    def test_interface_default_rules_match_mfaa(self):
        unset = {"name": SWITCH_OPTION}
        self.assertEqual(self.result(unset, defaults_from_interface(interface_with({"default_case": "No"}))), ("0", False))
        undeclared = interface_with()
        del undeclared["option"][SWITCH_OPTION]["default_case"]
        self.assertEqual(self.result(unset, defaults_from_interface(undeclared)), ("0", True))
        broken = defaults_from_interface(interface_with({"default_case": "Maybe"}))
        self.assertIsNone(broken.switch)
        self.assertFalse(parse_instance_account(layered(unset), broken).valid)
        self.assertEqual(self.result({"name": SWITCH_OPTION, "index": 1}, broken), ("0", False))
        no_number = defaults_from_interface(interface_with(account={"inputs": [{"name": ACCOUNT_INPUT}]}))
        self.assertFalse(parse_instance_account(layered(unset), no_number).valid)
        numeric = interface_with(account={"inputs": [{"name": ACCOUNT_INPUT, "default": 3}]})
        self.assertEqual(defaults_from_interface(numeric).account, "3")
        duplicated = interface_with({"cases": [{"name": "Yes"}, {"name": "Yes"}]})
        for document in (None, {}, {"option": {}}, duplicated, interface_with(account={"inputs": []})):
            with self.subTest(document=document):
                self.assertIsNone(defaults_from_interface(document))

    def test_layered_client_fixtures(self):
        # Emitted by MFAAvalonia 85e03214 (option default layering) during the 2026-11-04 trial.
        folder = ROOT / "tools/fixtures/account_config"
        for name, expected in (("layered-default", ("0", True)), ("layered-no", ("0", False))):
            data = json.loads((folder / f"mfaa-{name}.json").read_text(encoding="utf-8-sig"))
            selection = parse_instance_account(data, self.defaults)
            self.assertEqual((selection.account_id, selection.enabled), expected)
        unset = json.loads((folder / "mfaa-layered-default.json").read_text(encoding="utf-8-sig"))
        self.assertFalse(parse_instance_account(unset).valid)


class FileAndSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.folder = self.root / "config/instances"
        self.folder.mkdir(parents=True)
        self.store = store_type()
        self.store.configure_storage(StoragePolicy(self.root / "save"))
        self.session = AccountSession(self.root, "A", store=self.store)
        self.patches = [patch("utils.account_sync.logger.info"), patch("utils.account_sync.logger.error"),
                        patch("utils.persistent_store.logger.info"), patch("utils.persistent_store.logger.warning")]
        for mock in self.patches:
            mock.start()
            self.addCleanup(mock.stop)

    def write(self, number="1", *, index=0, instance="A", checked=True):
        (self.folder / f"{instance}.json").write_text(
            json.dumps(config(number, index, checked)), encoding="utf-8-sig")

    def test_default_instance_and_path_safety(self):
        self.write("3", instance="default")
        self.assertEqual(read_instance_account(self.root, "default").account_id, "3")
        for identity in ("", "..", "../A", "..\\A", "A/B", "A:C"):
            self.assertFalse(read_instance_account(self.root, identity, attempts=1).valid)

    def test_unset_values_read_the_interface_next_to_the_config(self):
        (self.folder / "A.json").write_text(json.dumps(layered({"name": SWITCH_OPTION})), encoding="utf-8-sig")
        self.assertFalse(read_instance_account(self.root, "A", attempts=1).valid)
        (self.root / "interface.json").write_text(json.dumps(INTERFACE, ensure_ascii=False), encoding="utf-8-sig")
        self.assertEqual(read_instance_account(self.root, "A", attempts=1).account_id, "0")
        (self.root / "interface.json").write_text("{", encoding="utf-8")
        self.assertFalse(read_instance_account(self.root, "A", attempts=1).valid)

    def test_truncated_file_retries_without_writing_ui_config(self):
        self.write("7")
        original = (self.folder / "A.json").read_bytes()
        with patch.object(Path, "read_text", side_effect=["{", json.dumps(config("7"))]), \
                patch("utils.instance_account_config.time.sleep") as sleep:
            self.assertEqual(read_instance_account(self.root, "A").account_id, "7")
            sleep.assert_called_once_with(0.1)
        self.assertEqual((self.folder / "A.json").read_bytes(), original)

    def test_retry_exhaustion_is_not_default_account(self):
        self.write()
        with patch.object(Path, "read_text", return_value="{"), patch("utils.instance_account_config.time.sleep") as sleep:
            self.assertFalse(read_instance_account(self.root, "A").valid)
            self.assertEqual(sleep.call_count, 3)

    def test_root_snapshot_then_next_task_and_rebinding(self):
        self.write("1", checked=False)
        first = Context(10)
        self.assertTrue(self.session.sync(first))
        self.assertTrue(self.store.set("progress", "one"))
        self.write("2")
        self.assertTrue(self.session.sync(first))
        self.assertEqual(self.store._current_account_id, "1")
        self.store.switch_account("9")
        self.assertTrue(self.session.sync(first))
        self.assertEqual(self.store._current_account_id, "1")
        self.assertTrue(self.session.sync(Context(11)))
        self.assertEqual(self.store._current_account_id, "2")
        self.assertTrue(self.store.set("progress", "two"))
        self.assertEqual(json.loads((self.root / "save/agent_save_data_1.json").read_text())["progress"], "one")

    def test_no_and_yes_zero_both_explicitly_select_default(self):
        self.write("broken", index=1)
        self.assertTrue(self.session.sync(Context(1)))
        self.assertEqual(self.store._current_account_id, "0")
        self.write("0", index=0)
        self.assertTrue(self.session.sync(Context(2)))
        self.assertEqual(self.store._current_account_id, "0")

    def test_failure_revokes_old_account_and_pins_failure(self):
        self.write("1")
        self.assertTrue(self.session.sync(Context(1)))
        self.store.set("keep", 42)
        originals = {p.name: p.read_bytes() for p in (self.root / "save").iterdir()}
        self.write("")
        failed = Context(2)
        self.assertFalse(self.session.sync(failed))
        self.assertEqual(failed.stops, [STOP_ENTRY])
        with self.assertRaises(AccountNotReadyError): self.store.load()
        self.assertFalse(self.store.save({"overwrite": True}))
        self.assertFalse(self.store.set("overwrite", True))
        self.write("2")
        self.assertFalse(self.session.sync(failed))
        self.assertEqual({p.name: p.read_bytes() for p in (self.root / "save").iterdir()}, originals)
        self.assertTrue(self.session.sync(Context(3)))
        self.assertEqual(self.store._current_account_id, "2")

    def test_preparation_and_mounting_have_no_account_file_side_effects(self):
        self.store.prepare_directory()
        with self.assertRaises(AccountNotReadyError): self.store.get("x")
        self.assertFalse(self.store.save({}))
        self.assertEqual(list((self.root / "save").iterdir()), [])
        self.store.bind_account("0", ("A", 1))
        self.assertEqual(list((self.root / "save").iterdir()), [])

    def test_blocked_load_does_not_restore_backup(self):
        self.store.prepare_directory()
        backup = self.root / "save/agent_save_data_1.json.bak"
        backup.write_text('{"keep":1}')
        self.store.bind_account("1", ("A", 1))
        self.store.block_account(("A", 2))
        with self.assertRaises(AccountNotReadyError): self.store.load()
        self.assertFalse((self.root / "save/agent_save_data_1.json").exists())
        self.assertEqual(backup.read_text(), '{"keep":1}')

    def test_rebind_preserves_readonly_condition(self):
        self.write("1")
        self.session.sync(Context(1))
        self.store.set("keep", 42)
        self.store._degraded_readonly = True
        self.store.block_account()
        self.assertTrue(self.session.sync(Context(1)))
        self.assertTrue(self.store._degraded_readonly)
        self.assertFalse(self.store.save({"bad": 0}))

    def test_two_instances_own_separate_decisions(self):
        self.write("1", instance="A")
        self.write("2", instance="B")
        other = store_type()
        other.configure_storage(StoragePolicy(self.root / "save"))
        b = AccountSession(self.root, "B", store=other)
        self.assertTrue(self.session.sync(Context(1)))
        self.assertTrue(b.sync(Context(1)))
        self.assertEqual((self.store._current_account_id, other._current_account_id), ("1", "2"))

    def test_missing_identity_is_not_android(self):
        self.assertFalse(AccountSession(self.root, "", store=self.store).sync(Context(1)))
        with patch("utils.account_sync.read_instance_account") as read:
            self.assertTrue(AccountSession(self.root, "", android=True, store=self.store).sync(Context(2)))
            read.assert_not_called()
        self.assertEqual(self.store._current_account_id, "0")

    def test_source_follows_client_not_values(self):
        self.assertEqual(account_source(True, "A", "VsCode"), "android")
        self.assertEqual(account_source(False, "A", "VsCode"), "mfaa")
        self.assertEqual(account_source(False, "", "MFAAvalonia"), "mfaa")
        for client in ("VsCode", "MaaDebugger", ""):
            self.assertEqual(account_source(False, "", client), "injected")

    def test_mfaa_never_reads_injection(self):
        self.write("1")
        self.assertTrue(self.session.sync(Context(1, {"account_id": "9"})))
        self.assertEqual(self.store._current_account_id, "1")

    def test_injected_client_reads_its_task_and_pins_it(self):
        session = AccountSession(self.root, "", injected=True, client="VsCode", store=self.store)
        first = Context(1, {"account_id": "002"})
        self.assertTrue(session.sync(first))
        self.assertTrue(self.store.set("progress", "one"))
        first.attach = {"account_id": "3"}
        self.assertTrue(session.sync(first))
        self.assertEqual(self.store._current_account_id, "002")
        self.assertTrue(session.sync(Context(2, {"account_id": "0"})))
        self.assertEqual(self.store._current_account_id, "0")
        self.assertEqual(json.loads((self.root / "save/agent_save_data_002.json").read_text())["progress"], "one")

    def test_injected_client_never_defaults(self):
        session = AccountSession(self.root, "", injected=True, client="VsCode", store=self.store)
        cases = (None, "bad", {}, {"account_id": ""}, {"account_id": "a"}, {"account_id": 1}, {"account_id": " 1"})
        for job, attach in enumerate(cases, 1):
            with self.subTest(attach=attach):
                context = Context(job, attach)
                self.assertFalse(session.sync(context))
                self.assertEqual(context.stops, [STOP_ENTRY])
                with self.assertRaises(AccountNotReadyError): self.store.load()
                self.assertFalse(self.store.save({}))

    def injected_session(self, **kwargs):
        return AccountSession(self.root, "", injected=True, client="AUTO-MAS", store=self.store, **kwargs)

    def test_multisave_task_keeps_number_for_later_tasks(self):
        session = self.injected_session()
        self.assertEqual(session.keep_task_account(Context(1, {"account_id": "007"})).account_id, "007")
        for job, attach in ((2, {"account_id": ""}), (3, {})):
            with self.subTest(attach=attach):
                self.assertTrue(session.sync(Context(job, attach)))
                self.assertEqual(self.store._current_account_id, "007")
        self.assertTrue(self.store.set("progress", "kept"))
        self.assertEqual(json.loads((self.root / "save/agent_save_data_007.json").read_text())["progress"], "kept")

    def test_task_injection_wins_and_never_replaces_the_kept_number(self):
        session = self.injected_session()
        session.keep_task_account(Context(1, {"account_id": "7"}))
        self.assertTrue(session.sync(Context(2, {"account_id": "8"})))
        self.assertEqual(self.store._current_account_id, "8")
        self.assertTrue(session.sync(Context(3, {"account_id": ""})))
        self.assertEqual(self.store._current_account_id, "7")

    def test_tasks_before_the_multisave_task_stay_blocked(self):
        session = self.injected_session()
        early = Context(1, {"account_id": ""})
        self.assertFalse(session.sync(early))
        self.assertEqual(early.stops, [STOP_ENTRY])
        session.keep_task_account(Context(2, {"account_id": "7"}))
        self.assertFalse(session.sync(early))  # a started task keeps its decision
        self.assertTrue(session.sync(Context(3, {"account_id": ""})))
        self.assertEqual(self.store._current_account_id, "7")

    def test_unusable_number_replaces_an_older_one(self):
        session = self.injected_session()
        for job, attach in enumerate((None, "bad", {"account_id": ""}, {"account_id": "a"}, {"account_id": 1}), 2):
            with self.subTest(attach=attach):
                session.keep_task_account(Context(1, {"account_id": "7"}))
                self.assertFalse(session.keep_task_account(Context(100 + job, attach)).valid)
                later = Context(job, {"account_id": ""})
                self.assertFalse(session.sync(later))
                self.assertEqual(later.stops, [STOP_ENTRY])
                with self.assertRaises(AccountNotReadyError): self.store.load()

    def test_unreadable_delivery_replaces_an_older_one(self):
        session = self.injected_session()
        session.keep_task_account(Context(1, {"account_id": "7"}))
        broken = Context(2)

        def unreadable(name):
            raise RuntimeError("通道断开")

        broken.get_node_object = unreadable
        kept = session.keep_task_account(broken)
        self.assertFalse(kept.valid)
        self.assertIn("通道断开", kept.reason)
        later = Context(3, {"account_id": ""})
        self.assertFalse(session.sync(later))
        self.assertEqual(later.stops, [STOP_ENTRY])
        with self.assertRaises(AccountNotReadyError): self.store.load()

    def test_kept_number_overrides_the_dev_default(self):
        session = self.injected_session(dev_default=True)
        self.assertTrue(session.sync(Context(1, {"account_id": ""})))
        self.assertEqual(self.store._current_account_id, "0")
        session.keep_task_account(Context(2, {"account_id": "7"}))
        self.assertTrue(session.sync(Context(3, {})))
        self.assertEqual(self.store._current_account_id, "7")
        session.keep_task_account(Context(4, {"account_id": "bad"}))
        self.assertFalse(session.sync(Context(5, {})))

    def test_mfaa_and_android_never_keep_a_number(self):
        self.write("1")
        self.assertIsNone(self.session.keep_task_account(Context(1, {"account_id": "9"})))
        self.assertTrue(self.session.sync(Context(2)))
        self.assertEqual(self.store._current_account_id, "1")
        android = AccountSession(self.root, "", android=True, store=self.store)
        self.assertIsNone(android.keep_task_account(Context(3, {"account_id": "9"})))
        self.assertTrue(android.sync(Context(4)))
        self.assertEqual(self.store._current_account_id, "0")

    def test_invalid_root_and_stop_failure_keep_storage_locked(self):
        self.write("1")
        context = Context(0)
        context.run_action = lambda _: None
        self.assertFalse(self.session.sync(context))
        self.assertFalse(self.store.save({}))


class SharedStorageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.account = store_type()
        self.account.configure_storage(StoragePolicy(self.root))
        self.shared = type("TestSharedStore", (SharedStore,), {
            "_initialized": False, "_degraded_readonly": False,
            "CONFIG_DIR": None, "FILE_PATH": None, "BACKUP_PATH": None,
        })
        replacement = patch("utils.persistent_store.PersistentStore", self.account)
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_shared_access_before_account_selection_creates_no_account_save(self):
        backup = self.root / "agent_save_data.json.bak"
        backup.write_text('{"keep":42}', encoding="utf-8")
        self.assertTrue(self.shared.set("market", "today"))
        self.assertEqual(self.shared.get("market"), "today")
        self.assertIsNone(self.account._current_account_id)
        self.assertIsNone(self.account.FILE_PATH)
        self.assertFalse(self.account._account_ready)
        self.assertFalse(self.account._initialized)
        with self.assertRaises(AccountNotReadyError):
            self.account.load()
        self.assertFalse(self.account.save({"bad": True}))
        self.assertEqual(backup.read_text(encoding="utf-8"), '{"keep":42}')
        self.assertEqual({p.name for p in self.root.iterdir()}, {
            "agent_save_data.json.bak", "agent_shared_data.json", "agent_shared_data.json.bak",
        })

    def test_switch_and_block_isolate_inventory_but_keep_shared_market(self):
        self.assertTrue(self.shared.set("market", "today"))
        for number in ("1", "2"):
            self.account.bind_account(number, ("instance", int(number)))
            self.assertTrue(self.account.set("inventory", number))
            self.assertEqual(self.shared.get("market"), "today")
        originals = {p.name: p.read_bytes() for p in self.root.glob("agent_save_data*")}
        self.account.block_account()
        self.assertTrue(self.shared.set("market", "tomorrow"))
        self.assertFalse(self.account.set("inventory", "wrong"))
        self.assertEqual({p.name: p.read_bytes() for p in self.root.glob("agent_save_data*")}, originals)
        self.assertEqual(self.shared.get("market"), "tomorrow")
        self.account.bind_account("1", ("instance", 3))
        self.assertEqual(self.account.get("inventory"), "1")

    def test_shared_readonly_state_survives_account_switch(self):
        self.assertTrue(self.shared.set("market", "today"))
        original = self.shared.FILE_PATH.read_bytes()
        self.shared._degraded_readonly = True
        self.account.bind_account("2", ("instance", 1))
        self.assertFalse(self.shared.save({"bad": True}))
        self.assertEqual(self.shared.FILE_PATH.read_bytes(), original)


class InterfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = json.loads((ROOT / "assets/interface.json").read_text(encoding="utf-8"), strict=False)
        # The relocation rules themselves are tested in CI by scripts/verify_release_interface.py;
        # here they only produce the release shape the agent reads.
        sys.path.insert(0, str(ROOT / "scripts"))
        import release_interface
        cls.release = release_interface

    def build(self, target):
        return self.release.build(self.source, self.release.target_for(target, install=Path(tempfile.gettempdir())))

    def test_source_shape_for_per_task_clients(self):
        # MaaSupport shows global options in every task and injects them per task.
        self.assertIn(SWITCH_OPTION, self.source["global_option"])
        self.assertNotIn("option", next(t for t in self.source["task"] if t["entry"] == TASK_ENTRY))
        yes, no = self.source["option"][SWITCH_OPTION]["cases"]
        self.assertNotIn("pipeline_override", yes)
        self.assertEqual(no["pipeline_override"], {INJECT_NODE: {"attach": {"account_id": "0"}}})
        self.assertEqual(self.source["option"][ACCOUNT_OPTION]["pipeline_override"],
                         {INJECT_NODE: {"attach": {"account_id": "{%s}" % ACCOUNT_INPUT}}})
        nodes = json.loads((ROOT / "assets/resource/base/pipeline/Dummy.json").read_text(encoding="utf-8"))
        self.assertEqual((nodes[INJECT_NODE]["enabled"], nodes[INJECT_NODE]["attach"]), (False, {"account_id": ""}))

    def test_release_shape_presets_and_android_filter(self):
        before = deepcopy(self.source)
        interface = self.build("win-x64")
        self.assertEqual(self.source, before)
        task = next(t for t in interface["task"] if t["entry"] == TASK_ENTRY)
        self.assertEqual((task["name"], task["label"], task["option"]),
                         ("多存档", "⚙️ 多存档", [SWITCH_OPTION]))
        self.assertNotIn(SWITCH_OPTION, interface["global_option"])
        switch = interface["option"][SWITCH_OPTION]
        self.assertEqual([c["name"] for c in switch["cases"]], ["Yes", "No"])
        self.assertEqual(switch["default_case"], "Yes")
        self.assertEqual(switch["cases"][0]["option"], [ACCOUNT_OPTION])
        initial = json.loads((ROOT / "tools/fixtures/account_config/mfaa-initial-option.json").read_text())
        # MFAA pre-populates Index=0 when reading the PI string option list;
        # default_case cannot replace an already populated index.
        self.assertEqual(switch["cases"][initial[0]["index"]]["name"], "Yes")
        self.assertEqual(defaults_from_interface(interface), OptionDefaults(("Yes", "No"), "Yes", "0"))
        option = interface["option"][ACCOUNT_OPTION]
        # Other clients deliver the number to the multi-save task only; MFAA never reads it.
        self.assertEqual(option["pipeline_override"], {INJECT_NODE: {"attach": {"account_id": "{%s}" % ACCOUNT_INPUT}}})
        self.assertEqual(switch["cases"][1]["pipeline_override"], {INJECT_NODE: {"attach": {"account_id": "0"}}})
        self.assertEqual((option["inputs"][0]["default"], option["inputs"][0]["verify"]), ("0", "^[0-9]+$"))
        self.assertNotIn(ACCOUNT_OPTION, interface["global_option"])
        for preset in interface["preset"]:
            self.assertEqual(next(t for t in preset["task"] if t["name"] == "多存档"), {"name": "多存档", "enabled": True})
        nodes = json.loads((ROOT / "assets/resource/base/pipeline/Dummy.json").read_text(encoding="utf-8"))
        # The entry itself does nothing; its action (behind the agent-lost guard) keeps the number.
        self.assertFalse(set(nodes[TASK_ENTRY]) & {"action", "custom_action"})
        self.assertEqual(nodes[TASK_ENTRY]["next"], ["Env_AgentLost_Stop", "Env_MultiSave_Config_Apply"])
        self.assertEqual(nodes["Env_MultiSave_Config_Apply"]["custom_action"], "MultiSaveConfig")
        self.assertEqual(nodes[STOP_ENTRY]["action"], "StopTask")
        apk = self.build("android-arm64")
        self.assertEqual(self.source, before)
        self.assertFalse(any(t["entry"] == TASK_ENTRY for t in apk["task"]))
        self.assertNotIn(SWITCH_OPTION, apk["global_option"])
        self.assertNotIn(SWITCH_OPTION, apk["option"])
        self.assertNotIn(ACCOUNT_OPTION, apk["option"])
        self.assertTrue(all(t["name"] != "多存档" for p in apk["preset"] for t in p["task"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
