"""Regression tests for StartGame abnormal-battle recovery popup handling.

Run static checks (stdlib only):
    python -m unittest discover -s tools -p test_startgame_abnormal_battle.py

Run with native MaaFramework (and optional OCR model replay):
    python -X utf8 tools/test_startgame_abnormal_battle.py -v
    # Optional env var when OCR models live outside assets/resource/base/model/ocr:
    #   MFABD2_OCR_DIR=/path/to/model/ocr
"""

from __future__ import annotations

import gc
import json
import os
from pathlib import Path
import re
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
RESOURCE = ROOT / "assets/resource"

CHECK_NODE = "StartGame_AbnormalBattle_Check"
CANCEL_NODE = "StartGame_AbnormalBattle_Cancel"
JUMPBACK_CHECK = f"[JumpBack]{CHECK_NODE}"

PREFIX_RE = re.compile(r"^(?:\[[^\]]+\])+")


def strip_prefix(ref: str) -> str:
    return PREFIX_RE.sub("", ref) if isinstance(ref, str) else ""


def walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_dicts(child)


def load_pack_files(pack: str) -> dict[str, dict]:
    nodes: dict[str, dict] = {}
    pipeline_dir = RESOURCE / pack / "pipeline"
    if not pipeline_dir.is_dir():
        return nodes
    for path in sorted(pipeline_dir.glob("*.json")):
        if path.name.startswith("."):
            continue
        nodes.update(json.loads(path.read_text(encoding="utf-8")))
    return nodes


def merge_packs(*packs: str) -> dict[str, dict]:
    merged: dict[str, dict] = {}
    for pack in packs:
        for name, body in load_pack_files(pack).items():
            if name in merged and isinstance(merged[name], dict) and isinstance(body, dict):
                merged[name] = {**merged[name], **body}
            else:
                merged[name] = dict(body) if isinstance(body, dict) else body
    return merged


def match_ocr_spec(spec: dict, text: str) -> bool:
    for pattern, replacement in spec.get("replace", []):
        text = re.sub(pattern, replacement, text)
    expected = spec["expected"]
    if isinstance(expected, str):
        expected = [expected]
    return any(re.search(pattern, text) for pattern in expected)


class AbnormalBattleStaticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base_sg = json.loads((RESOURCE / "base/pipeline/StartGame.json").read_text(encoding="utf-8"))
        cls.pc_sg = json.loads((RESOURCE / "pc/pipeline/StartGame.json").read_text(encoding="utf-8"))
        cls.android_sg = json.loads((RESOURCE / "android_native/pipeline/StartGame.json").read_text(encoding="utf-8"))
        cls.base_gl = json.loads((RESOURCE / "base/pipeline/Global.json").read_text(encoding="utf-8"))
        cls.pc_gl = json.loads((RESOURCE / "pc/pipeline/Global.json").read_text(encoding="utf-8"))

        cls.stacks = {
            "base": merge_packs("base"),
            "pc": merge_packs("base", "pc"),
            "playcover": merge_packs("base", "playcover"),
            "android_native": merge_packs("base", "android_native"),
        }

    def _assert_mounted(
        self,
        nodes: dict[str, dict],
        node_name: str,
        field_name: str,
        *,
        after: tuple[str, ...] = (),
        before: tuple[str, ...] = (),
        stack_label: str = "",
    ) -> None:
        entries = nodes[node_name][field_name]
        matches = [i for i, item in enumerate(entries) if strip_prefix(item) == CHECK_NODE]
        self.assertEqual(len(matches), 1, f"{stack_label}:{node_name}.{field_name} matches={matches}")
        pos = matches[0]
        self.assertEqual(
            entries[pos],
            JUMPBACK_CHECK,
            f"{stack_label}:{node_name}.{field_name} must use [JumpBack] prefix",
        )
        for idx, item in enumerate(entries):
            name = strip_prefix(item)
            if name in after:
                self.assertGreater(
                    pos,
                    idx,
                    f"{stack_label}:{node_name}.{field_name}: {JUMPBACK_CHECK}({pos}) must follow {item}({idx})",
                )
            if name in before:
                self.assertLess(
                    pos,
                    idx,
                    f"{stack_label}:{node_name}.{field_name}: {JUMPBACK_CHECK}({pos}) must precede {item}({idx})",
                )

    def test_node_definitions_and_strict_left_cancel_roi(self):
        self.assertIn(CHECK_NODE, self.base_sg)
        self.assertIn(CANCEL_NODE, self.base_sg)
        self.assertNotIn(CHECK_NODE, self.pc_sg)
        self.assertNotIn(CANCEL_NODE, self.pc_sg)

        check = self.base_sg[CHECK_NODE]
        cancel = self.base_sg[CANCEL_NODE]

        self.assertEqual(check["recognition"], "And")
        self.assertEqual(check["max_hit"], 5)
        self.assertEqual(check["action"], "DoNothing")
        self.assertEqual(check["next"], [CANCEL_NODE])
        # Explicit Global_Null fallback prevents [JumpBack] race from aborting parent task.
        self.assertEqual(check["on_error"], ["Global_Null"])

        all_of = check["all_of"]
        self.assertEqual(len(all_of), 2)
        text_sub, btn_sub = all_of

        # Text ROI stays above the button row (y_max <= 390).
        tx, ty, tw, th = text_sub["roi"]
        self.assertLessEqual(ty + th, 390)
        self.assertTrue(tx <= 542 and tx + tw >= 726)

        # Cancel ROI stays strictly left of x=640 so it can never touch the right "继续" button (x=678).
        bx, by, bw, bh = btn_sub["roi"]
        self.assertLess(bx + bw, 640)
        self.assertTrue(bx <= 565 and bx + bw >= 599)
        self.assertTrue(by <= 407 and by + bh >= 428)

        self.assertEqual(cancel["recognition"], "OCR")
        self.assertEqual(cancel["roi"], btn_sub["roi"])
        self.assertEqual(cancel["expected"], ["^取消$"])
        self.assertEqual(cancel["action"], "Click")
        self.assertEqual(cancel["next"], [])
        self.assertEqual(cancel["on_error"], [])

    def test_expected_patterns_match_sc_tc_and_reject_unrelated_popups(self):
        text_sub, btn_sub = self.base_sg[CHECK_NODE]["all_of"]
        cancel = self.base_sg[CANCEL_NODE]

        for text in (
            "恢复异常战斗",
            "恢 复 异 常 战 斗",
            "恢復異常戰鬥",
            "发现结束时发生错误的战斗。",
            "發現結束時發生錯誤的戰鬥。",
        ):
            with self.subTest(positive_text=text):
                self.assertTrue(match_ocr_spec(text_sub, text))

        for text in (
            "将下载游戏所需数据。",
            "下載遊戲所需資料。",
            "是否消耗金币购买该道具？",
            "与服务器断开连接",
            "确认",
            "继续",
        ):
            with self.subTest(negative_text=text):
                self.assertFalse(match_ocr_spec(text_sub, text))

        for spec in (btn_sub, cancel):
            self.assertTrue(match_ocr_spec(spec, "取消"))
            self.assertTrue(match_ocr_spec(spec, " 取 消 "))
            for bad in ("继续", "繼續", "确认", "確認", "取消战斗", "不要取消"):
                with self.subTest(negative_btn=bad):
                    self.assertFalse(match_ocr_spec(spec, bad))

    def test_all_overlay_stacks_mount_and_preserve_order(self):
        common_rules = (
            (
                "StartGame_RunApp",
                "next",
                ("StartGame_TouchStart",),
                ("Global_ToHomePage_Enter", "Global_ToSandBox_Enter", "Global_WaitingForLoading"),
            ),
            (
                "StartGame_RunApp_Shell",
                "next",
                ("StartGame_TouchStart",),
                ("Global_ToHomePage_Enter", "Global_ToSandBox_Enter", "Global_WaitingForLoading"),
            ),
            (
                "StartGame_TouchStart",
                "next",
                ("StartGame_TouchStart",),
                ("StartGame_MainMsgBox_Remove", "StartGame_BackMapPage"),
            ),
            (
                "StartGame_MainMsgBox_Remove",
                "next",
                ("StartGame_MainMsgBox_Clean",),
                ("StartGame_BackMapPage2", "Global_ToHomePage", "StartGame_BackMapPageOG"),
            ),
            (
                "StartGame_SandPlayPage",
                "next",
                (),
                ("Setup_Entry4", "StartGame_MainMsgBox_Remove", "StartGame_BackMapPage"),
            ),
            (
                "StartGame_BackMapPageOG",
                "next",
                (),
                ("StartGame_FinBackMapPage", "StartGame_BackMapPage", "PVP_PVPMes"),
            ),
            (
                "Global_ToHomePage_Round",
                "next",
                ("Global_ToHomePage_Arrived", "StartGame_7dAD_Check"),
                ("Global_ToHomePage_Reset",),
            ),
            (
                "Global_ToHomePage_Reset",
                "next",
                ("Global_ToHomePage_Arrived",),
                ("Global_ToHomePage_Reset", "Global_BackPageHub_Once"),
            ),
            (
                "Global_ToSandBox_Round",
                "on_error",
                (),
                ("PVP_PVPMes", "Global_ToSandBox_AllNot"),
            ),
            (
                "Global_ToSandBox_Reset",
                "on_error",
                (),
                ("PVP_PVPMes", "Global_ToSandBox_AllNot"),
            ),
        )

        for label, nodes in self.stacks.items():
            for node_name, field_name, after, before in common_rules:
                self._assert_mounted(nodes, node_name, field_name, after=after, before=before, stack_label=label)
            # 回主页这一轮的 next 里已经挂了它，on_error 不再重复挂（同一目标不得两边都写，b5cfefc4）。
            on_error = [strip_prefix(x) for x in nodes["Global_ToHomePage_Round"]["on_error"]]
            self.assertNotIn(CHECK_NODE, on_error, label)

        # ADB / PlayCover running-app probe entry
        for label in ("base", "playcover"):
            self._assert_mounted(
                self.stacks[label],
                "StartGame_Check_App_Alive",
                "next",
                after=("StartGame_TouchStart",),
                before=("Global_ToHomePage_Enter", "Global_ToSandBox_Enter", "Global_Null"),
                stack_label=label,
            )

        # PC dedicated entry & synced Global_ToHomePage_Round.next
        self._assert_mounted(
            self.stacks["pc"],
            "StartGame_Check_Win32_SetSize",
            "next",
            after=("StartGame_TouchStart",),
            before=("StartGame_SandPlayPage", "StartGame_MainMsgBox_Remove"),
            stack_label="pc",
        )
        self._assert_mounted(
            self.stacks["pc"],
            "Global_ToHomePage_Round",
            "next",
            after=("Global_ToHomePage_Arrived", "StartGame_7dAD_Check", "Global_ToHomePage_TapScreen_PC"),
            before=("Global_ToHomePage_Reset",),
            stack_label="pc",
        )

    def test_pc_layer_avoids_redundant_overrides_and_keeps_hit_budget(self):
        # Nodes not overridden in pc must inherit cleanly from base.
        for name in (
            "StartGame_TouchStart",
            "StartGame_MainMsgBox_Remove",
            "StartGame_SandPlayPage",
            "StartGame_BackMapPageOG",
        ):
            self.assertNotIn("next", self.pc_sg.get(name, {}), name)

        self.assertNotIn("on_error", self.pc_gl.get("Global_ToHomePage_Round", {}))
        for name in (
            "Global_ToHomePage",
            "Global_ToHomePage_Reset",
            "Global_ToSandBox",
            "Global_ToSandBox_Round",
            "Global_ToSandBox_Reset",
        ):
            self.assertNotIn(name, self.pc_gl, name)

        # Keep max_hit: 5 fuse intact instead of resetting it on Global_ToHomePage entry.
        cleared = self.base_gl["Global_ToHomePage"]["custom_action_param"]["node_name"]
        self.assertNotIn(CHECK_NODE, cleared)

    def test_android_native_overlay_compatibility(self):
        self.assertEqual(set(self.android_sg), {"StartGame_Check_App_Alive", "StartGame_RunApp"})
        self.assertNotIn("next", self.android_sg["StartGame_RunApp"])

    def test_no_dangling_references_in_startgame_and_global_across_packs(self):
        target_files = ("StartGame.json", "Global.json")
        for label, packs in (
            ("base", ("base",)),
            ("pc", ("base", "pc")),
            ("playcover", ("base", "playcover")),
            ("android_native", ("base", "android_native")),
        ):
            merged = self.stacks[label]
            watched: set[str] = set()
            for pack in packs:
                for fname in target_files:
                    fp = RESOURCE / pack / "pipeline" / fname
                    if fp.is_file():
                        watched.update(json.loads(fp.read_text(encoding="utf-8")).keys())

            dangling: list[str] = []
            for node_name in sorted(watched):
                for item in walk_dicts(merged[node_name]):
                    for key in ("next", "on_error", "any_of", "all_of"):
                        refs = item.get(key, [])
                        if isinstance(refs, str):
                            refs = [refs]
                        for ref in refs:
                            if not isinstance(ref, str) or ref.startswith("[Anchor]"):
                                continue
                            target = strip_prefix(ref)
                            if target not in merged:
                                dangling.append(f"{label}:{node_name}.{key} -> {target}")
            self.assertEqual(dangling, [], f"Dangling references: {dangling}")


def _find_ocr_model_dir() -> Path | None:
    candidates = []
    if env_dir := os.environ.get("MFABD2_OCR_DIR"):
        candidates.append(Path(env_dir))
    candidates.extend([
        RESOURCE / "base/model/ocr",
        ROOT / "assets/MaaCommonAssets/OCR/ppocr_v5/zh_cn",
        ROOT / "assets/MaaCommonAssets/OCR/ppocr_v4/zh_cn",
    ])
    for path in candidates:
        if path.is_dir() and (path / "det.onnx").is_file() and (path / "rec.onnx").is_file():
            return path
    return None


def _find_cjk_fonts() -> tuple[Path | None, Path | None]:
    sc_candidates = (
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        Path("/System/Library/Fonts/PingFang.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
    )
    tc_candidates = (
        Path(r"C:\Windows\Fonts\msjh.ttc"),
        Path("/System/Library/Fonts/PingFang.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
    )
    sc = next((p for p in sc_candidates if p.is_file()), None)
    tc = next((p for p in tc_candidates if p.is_file()), sc)
    return sc, tc


try:
    import numpy as np
    from PIL import Image, ImageDraw, ImageFont
    from maa.controller import CustomController
    from maa.custom_action import CustomAction
    from maa.custom_recognition import CustomRecognition
    from maa.library import Library
    from maa.resource import Resource
    from maa.tasker import Tasker
    from maa.toolkit import Toolkit

    HAS_MAA = True
except Exception:
    HAS_MAA = False


if HAS_MAA:

    class _RejectAllController(CustomController):
        def __init__(self):
            super().__init__()
            self.input_requests = 0

        def connect(self):
            return True

        def request_uuid(self):
            return "abnormal-battle-reject-only"

        def screencap(self):
            return np.zeros((720, 1280, 3), dtype=np.uint8)

        def reject(self, *args):
            self.input_requests += 1
            return False

        start_app = stop_app = click = swipe = touch_down = touch_move = touch_up = reject
        click_key = input_text = key_down = key_up = scroll = relative_move = reject

    class _ScriptedPopupController(CustomController):
        def __init__(self, frames: list[np.ndarray], *, advance_zones: list[tuple[int, int, int, int]]):
            super().__init__()
            self.frames = frames
            self.advance_zones = advance_zones
            self.frame_idx = 0
            self.clicks: list[tuple[int, int]] = []
            self.rejected_ops: list[tuple] = []

        def connect(self):
            return True

        def request_uuid(self):
            return "abnormal-battle-scripted-sim"

        def screencap(self):
            return self.frames[min(self.frame_idx, len(self.frames) - 1)]

        def _record_click(self, x: int, y: int) -> bool:
            self.clicks.append((int(x), int(y)))
            if self.frame_idx < len(self.advance_zones):
                x1, y1, x2, y2 = self.advance_zones[self.frame_idx]
                if x1 <= x <= x2 and y1 <= y <= y2:
                    self.frame_idx = min(self.frame_idx + 1, len(self.frames) - 1)
            return True

        def click(self, x: int, y: int) -> bool:
            return self._record_click(x, y)

        def touch_down(self, contact: int, x: int, y: int, pressure: int) -> bool:
            return self._record_click(x, y)

        def touch_up(self, contact: int) -> bool:
            return True

        def reject(self, *args):
            self.rejected_ops.append(args)
            return False

        start_app = stop_app = swipe = touch_move = reject
        click_key = input_text = key_down = key_up = scroll = relative_move = reject

    class _NoOpClearHitCount(CustomAction):
        def run(self, context, argv):
            return True

    class _OfflineNotRecognition(CustomRecognition):
        def analyze(self, context, argv):
            raw = getattr(argv, "custom_recognition_param", None)
            params = raw if isinstance(raw, dict) else json.loads(str(raw or "{}"))
            target = params["node"]
            reco = context.run_recognition(target, argv.image, {target: {"inverse": False}})
            if reco and reco.hit:
                return CustomRecognition.AnalyzeResult(box=None, detail={"target_hit": target})
            return CustomRecognition.AnalyzeResult(box=(0, 0, 0, 0), detail={"target_miss": target})

    class _RecognitionInspector(CustomAction):
        def __init__(self):
            super().__init__()
            self.frame: np.ndarray | None = None
            self.nodes: tuple[str, ...] = ()
            self.results: dict[str, dict] = {}

        def run(self, context, argv):
            self.results = {}
            for name in self.nodes:
                r = context.clone().run_recognition(name, self.frame)
                self.results[name] = {
                    "hit": bool(r and r.hit),
                    "box": tuple(r.box) if (r and r.hit and r.box is not None) else None,
                }
            return True

    def _synthesize_homepage_rgb(font_path: Path) -> Image.Image:
        """Render a clean synthetic 1280x720 homepage frame with bright '抽抽乐' at [86, 671]."""
        im = Image.new("RGB", (1280, 720), (26, 30, 42))
        draw = ImageDraw.Draw(im)
        # Bright white "抽抽乐" inside Rec_HomePage_GA_Ocr / Rec_HomePage_GA_Clr ROI [79, 660, 82, 30]
        draw.text((112, 675), "抽抽乐", fill=(250, 250, 250), font=ImageFont.truetype(str(font_path), 19), anchor="mm")
        return im

    def _synthesize_modal_bgr(
        base_rgb_img: Image.Image,
        *,
        title: str,
        body1: str,
        body2: str,
        left_btn: str | None,
        right_btn: str | None,
        dim_factor: float = 0.35,
        font_path: Path,
    ) -> np.ndarray:
        """Render a 1280x720 BattleResumePopupUI-layout modal aligned to live OCR boxes."""
        arr = (np.asarray(base_rgb_img.convert("RGB"), dtype=np.float32) * dim_factor).astype(np.uint8)
        im = Image.fromarray(arr)
        draw = ImageDraw.Draw(im)

        draw.rounded_rectangle([468, 268, 812, 456], radius=8, fill=(28, 30, 36), outline=(95, 92, 85), width=2)
        f_title = ImageFont.truetype(str(font_path), 20)
        f_body = ImageFont.truetype(str(font_path), 15)
        f_btn = ImageFont.truetype(str(font_path), 17)

        if title:
            draw.text((638, 304), title, fill=(245, 245, 245), font=f_title, anchor="mm")
        if body1:
            draw.text((634, 341), body1, fill=(225, 225, 225), font=f_body, anchor="mm")
        if body2:
            draw.text((635, 367), body2, fill=(225, 225, 225), font=f_body, anchor="mm")

        if left_btn is not None:
            draw.rounded_rectangle([532, 398, 632, 438], radius=6, fill=(65, 68, 76), outline=(140, 140, 145), width=1)
            draw.text((582, 418), left_btn, fill=(245, 245, 245), font=f_btn, anchor="mm")
        if right_btn is not None:
            draw.rounded_rectangle([647, 398, 747, 438], radius=6, fill=(175, 130, 45), outline=(230, 195, 110), width=1)
            draw.text((697, 418), right_btn, fill=(255, 255, 255), font=f_btn, anchor="mm")

        return np.asarray(im)[:, :, ::-1].copy()


@unittest.skipUnless(HAS_MAA, "Requires maa, numpy, and Pillow")
class AbnormalBattleNativeMaaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._log_dir = tempfile.TemporaryDirectory(prefix="ab_battle_maa_logs_", ignore_cleanup_errors=True)
        cls._ocr_bundle_dir = None
        if binary_path := os.environ.get("MAAFW_BINARY_PATH"):
            Library.open(Path(binary_path))
        Toolkit.init_option(
            Path(cls._log_dir.name),
            {"logging": False, "stdout_level": 0, "save_on_error": False, "save_draw": False},
        )

        cls.ocr_dir = _find_ocr_model_dir()
        cls.font_sc, cls.font_tc = _find_cjk_fonts()

        cls.resource = Resource()
        for layer in ("base", "pc"):
            assert cls.resource.post_bundle(RESOURCE / layer).wait().succeeded, layer
        if cls.ocr_dir is not None and cls.ocr_dir != (RESOURCE / "base/model/ocr"):
            # Mount external OCR model dir into a temporary Maa bundle overlay without mutating repo.
            cls._ocr_bundle_dir = tempfile.TemporaryDirectory(prefix="ab_battle_ocr_bundle_")
            ocr_target = Path(cls._ocr_bundle_dir.name) / "model/ocr"
            ocr_target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.symlink(cls.ocr_dir, ocr_target, target_is_directory=True)
            except OSError:
                import shutil
                shutil.copytree(cls.ocr_dir, ocr_target)
            assert cls.resource.post_bundle(Path(cls._ocr_bundle_dir.name)).wait().succeeded

        assert cls.resource.register_custom_action("ClearNodeHitCount", _NoOpClearHitCount())
        assert cls.resource.register_custom_recognition("NotRecognition", _OfflineNotRecognition())
        cls.inspector = _RecognitionInspector()
        assert cls.resource.register_custom_action("InspectAbnormalBattle", cls.inspector)

        if cls.font_sc is not None:
            cls.home_rgb = _synthesize_homepage_rgb(cls.font_sc)
            cls.clean_home_bgr = np.asarray(cls.home_rgb)[:, :, ::-1].copy()
            cls.popup_sc_bgr = _synthesize_modal_bgr(
                cls.home_rgb,
                title="恢复异常战斗",
                body1="发现结束时发生错误的战斗。",
                body2="是否继续？",
                left_btn="取消",
                right_btn="继续",
                font_path=cls.font_sc,
            )
            cls.popup_tc_bgr = _synthesize_modal_bgr(
                cls.home_rgb,
                title="恢復異常戰鬥",
                body1="發現結束時發生錯誤的戰鬥。",
                body2="是否繼續？",
                left_btn="取消",
                right_btn="繼續",
                font_path=cls.font_tc or cls.font_sc,
            )
            cls.popup_body_only_bgr = _synthesize_modal_bgr(
                cls.home_rgb,
                title="系统提示",
                body1="发现结束时发生错误的战斗。",
                body2="是否继续？",
                left_btn="取消",
                right_btn="继续",
                font_path=cls.font_sc,
            )

    @classmethod
    def tearDownClass(cls):
        cls.inspector = None
        cls.resource = None
        gc.collect()
        if cls._ocr_bundle_dir is not None:
            cls._ocr_bundle_dir.cleanup()
        cls._log_dir.cleanup()

    def _require_ocr_and_font(self):
        if self.ocr_dir is None:
            self.skipTest("OCR models not available (set MFABD2_OCR_DIR or restore assets/MaaCommonAssets)")
        if self.font_sc is None:
            self.skipTest("CJK font not available for synthetic frame rendering")

    def _inspect_frame(self, frame_bgr: np.ndarray, nodes: tuple[str, ...]) -> dict[str, dict]:
        ctrl = _RejectAllController()
        self.assertTrue(ctrl.post_connection().wait().succeeded)
        tasker = Tasker()
        self.assertTrue(tasker.bind(self.resource, ctrl))
        self.inspector.frame = frame_bgr
        self.inspector.nodes = nodes
        entry = {
            "test_inspect_abnormal_battle_entry": {
                "recognition": "DirectHit",
                "action": "Custom",
                "custom_action": "InspectAbnormalBattle",
                "pre_delay": 0,
                "post_delay": 0,
                "next": [],
                "on_error": [],
            }
        }
        self.assertTrue(tasker.post_task("test_inspect_abnormal_battle_entry", entry).wait().succeeded)
        self.assertEqual(ctrl.input_requests, 0)
        return dict(self.inspector.results)

    def _fast_overrides(self, extra: dict | None = None) -> dict:
        base = {
            CHECK_NODE: {"post_delay": 0, "timeout": 2000},
            CANCEL_NODE: {"post_delay": 0, "timeout": 2000},
            "StartGame_MainMsgBox_Remove": {"post_delay": 0},
            "StartGame_MainMsgBox_Clean": {"next": [], "on_error": []},
            "Global_ToHomePage_Round": {"timeout": 1500, "post_delay": 0},
            "Global_ToSandBox_Round": {"timeout": 500, "post_delay": 0},
        }
        if extra:
            for k, v in extra.items():
                merged = dict(base.get(k, {}))
                merged.update(v)
                base[k] = merged
        return base

    def _run_e2e(
        self,
        entry_node: str,
        frames: list[np.ndarray],
        advance_zones: list[tuple[int, int, int, int]],
        overrides: dict,
    ) -> tuple[bool, list[str], list[tuple[int, int]]]:
        ctrl = _ScriptedPopupController(frames, advance_zones=advance_zones)
        self.assertTrue(ctrl.post_connection().wait().succeeded)
        tasker = Tasker()
        self.assertTrue(tasker.bind(self.resource, ctrl))
        job = tasker.post_task(entry_node, overrides).wait()
        detail = tasker.get_task_detail(job.job_id)
        node_names = [n.name for n in detail.nodes] if detail else []
        self.assertEqual(ctrl.rejected_ops, [])
        return bool(job.succeeded), node_names, list(ctrl.clicks)

    def test_native_resource_bundle_load_all_stacks(self):
        for label, layers in (
            ("base", ("base",)),
            ("pc", ("base", "pc")),
            ("playcover", ("base", "playcover")),
            ("android_native", ("base", "android_native")),
        ):
            with self.subTest(stack=label):
                res = Resource()
                for layer in layers:
                    self.assertTrue(res.post_bundle(RESOURCE / layer).wait().succeeded, layer)
                check_data = res.get_node_data(CHECK_NODE)
                cancel_data = res.get_node_data(CANCEL_NODE)
                self.assertIsNotNone(check_data)
                self.assertIsNotNone(cancel_data)
                self.assertEqual([n["name"] for n in check_data["on_error"]], ["Global_Null"])

    def test_native_ocr_positive_and_negative_frames(self):
        self._require_ocr_and_font()
        nodes = (CHECK_NODE, CANCEL_NODE, "Rec_HomePage_GA_Ocr", "Rec_HomePage_GA_Clr")
        for label, frame in (
            ("SC", self.popup_sc_bgr),
            ("TC", self.popup_tc_bgr),
            ("BodyOnlyFallback", self.popup_body_only_bgr),
        ):
            with self.subTest(case=label):
                out = self._inspect_frame(frame, nodes)
                self.assertTrue(out[CHECK_NODE]["hit"], f"{label}: Check missed")
                self.assertTrue(out[CANCEL_NODE]["hit"], f"{label}: Cancel missed")
                bx, by, bw, bh = out[CANCEL_NODE]["box"]
                cx, cy = bx + bw / 2.0, by + bh / 2.0
                self.assertTrue(545 <= cx <= 615, f"{label}: cx={cx}")
                self.assertTrue(395 <= cy <= 440, f"{label}: cy={cy}")
                self.assertLess(bx + bw, 640, f"{label}: Cancel box crossed x=640")
                self.assertTrue(out["Rec_HomePage_GA_Ocr"]["hit"])
                self.assertFalse(out["Rec_HomePage_GA_Clr"]["hit"])

        negatives = {
            "clean_homepage": self.clean_home_bgr,
            "download_modal": _synthesize_modal_bgr(
                self.home_rgb,
                title="下载通知",
                body1="将下载游戏所需数据。",
                body2="大小：120MB",
                left_btn="取消",
                right_btn="下载",
                font_path=self.font_sc,
            ),
            "shop_confirm_modal": _synthesize_modal_bgr(
                self.home_rgb,
                title="确认购买",
                body1="是否消耗金币购买该道具？",
                body2="",
                left_btn="取消",
                right_btn="确认",
                font_path=self.font_sc,
            ),
            "missing_cancel_button": _synthesize_modal_bgr(
                self.home_rgb,
                title="恢复异常战斗",
                body1="发现结束时发生错误的战斗。",
                body2="是否继续？",
                left_btn=None,
                right_btn="继续",
                font_path=self.font_sc,
            ),
            "cancel_on_right_only": _synthesize_modal_bgr(
                self.home_rgb,
                title="恢复异常战斗",
                body1="发现结束时发生错误的战斗。",
                body2="是否继续？",
                left_btn="继续",
                right_btn="取消",
                font_path=self.font_sc,
            ),
        }
        for label, frame in negatives.items():
            with self.subTest(negative=label):
                out = self._inspect_frame(frame, (CHECK_NODE,))
                self.assertFalse(out[CHECK_NODE]["hit"], f"False positive on {label}")

    def test_native_e2e_startup_and_global_recovery(self):
        self._require_ocr_and_font()

        # 1. StartGame_Check_Win32_SetSize (PC entry) -> Cancel -> Clean
        ok, nodes, clicks = self._run_e2e(
            "StartGame_Check_Win32_SetSize",
            [self.popup_tc_bgr, self.clean_home_bgr],
            [(532, 398, 632, 438)],
            self._fast_overrides(),
        )
        self.assertTrue(ok, f"nodes={nodes}, clicks={clicks}")
        self.assertIn(CHECK_NODE, nodes)
        self.assertIn(CANCEL_NODE, nodes)
        self.assertIn("StartGame_MainMsgBox_Clean", nodes)
        self.assertNotIn("StartGame_BackMapPage2", nodes)
        self.assertTrue(532 <= clicks[0][0] <= 632 and 398 <= clicks[0][1] <= 438, clicks)

        # 2. StartGame_MainMsgBox_Remove -> JumpBack Check -> Cancel -> Clean
        ok, nodes, clicks = self._run_e2e(
            "StartGame_MainMsgBox_Remove",
            [self.popup_sc_bgr, self.clean_home_bgr],
            [(532, 398, 632, 438)],
            self._fast_overrides(),
        )
        self.assertTrue(ok, f"nodes={nodes}, clicks={clicks}")
        self.assertEqual(nodes, ["StartGame_MainMsgBox_Remove", CHECK_NODE, CANCEL_NODE, "StartGame_MainMsgBox_Clean"])

        # 3. Global_ToHomePage -> Round -> JumpBack Check -> Cancel -> Arrived
        ok, nodes, clicks = self._run_e2e(
            "Global_ToHomePage",
            [self.popup_sc_bgr, self.clean_home_bgr],
            [(532, 398, 632, 438)],
            self._fast_overrides(),
        )
        self.assertTrue(ok, f"nodes={nodes}, clicks={clicks}")
        # Arrived 之后认一次竞技场后台结算图标（PVP_BgDone_Open）；干净主页上没有图标，
        # 这一轮 next 落空（无名节点）后由默认 on_error 的 Global_Null 退栈。
        self.assertEqual(
            nodes,
            [
                "Global_ToHomePage",
                "Global_ToHomePage_Round",
                CHECK_NODE,
                CANCEL_NODE,
                "Global_ToHomePage_Arrived",
                "",
                "Global_Null",
            ],
        )
        self.assertEqual(len(clicks), 1)
        self.assertTrue(532 <= clicks[0][0] <= 632 and 398 <= clicks[0][1] <= 438, clicks)

        # 4. Global_ToSandBox.on_error beats PVP_PVPMes even when right button says "确认"
        black_bg = Image.new("RGB", (1280, 720), (15, 15, 18))
        adversarial = _synthesize_modal_bgr(
            black_bg,
            title="恢复异常战斗",
            body1="发现结束时发生错误的战斗。",
            body2="是否继续？",
            left_btn="取消",
            right_btn="确认",
            dim_factor=1.0,
            font_path=self.font_sc,
        )
        ok, nodes, clicks = self._run_e2e(
            "Global_ToSandBox",
            [adversarial, self.clean_home_bgr],
            [(532, 398, 632, 438)],
            self._fast_overrides({
                "Global_ToSandBox_Enter": {"recognition": "And", "all_of": ["Global_ToHomePage_Enter"]},
            }),
        )
        self.assertTrue(ok, f"nodes={nodes}, clicks={clicks}")
        self.assertIn(CHECK_NODE, nodes)
        self.assertIn(CANCEL_NODE, nodes)
        self.assertIn("Global_ToSandBox_Arrived", nodes)
        self.assertNotIn("PVP_PVPMes", nodes)
        self.assertEqual(len(clicks), 1)
        self.assertTrue(532 <= clicks[0][0] <= 632 and 398 <= clicks[0][1] <= 438, clicks)

    def test_native_e2e_jumpback_race_popup_vanishes_before_cancel(self):
        self._require_ocr_and_font()
        popup = self.popup_sc_bgr
        clean = self.clean_home_bgr

        class _RacingPopupController(CustomController):
            def __init__(self):
                super().__init__()
                self.sc_count = 0
                self.clicks: list[tuple[int, int]] = []
                self.rejected_ops: list[tuple] = []

            def connect(self):
                return True

            def request_uuid(self):
                return "abnormal-battle-race-sim"

            def screencap(self):
                self.sc_count += 1
                return popup if self.sc_count <= 2 else clean

            def click(self, x: int, y: int) -> bool:
                self.clicks.append((int(x), int(y)))
                return True

            def touch_down(self, contact: int, x: int, y: int, pressure: int) -> bool:
                self.clicks.append((int(x), int(y)))
                return True

            def touch_up(self, contact: int) -> bool:
                return True

            def reject(self, *args):
                self.rejected_ops.append(args)
                return False

            start_app = stop_app = swipe = touch_move = reject
            click_key = input_text = key_down = key_up = scroll = relative_move = reject

        ctrl = _RacingPopupController()
        self.assertTrue(ctrl.post_connection().wait().succeeded)
        tasker = Tasker()
        self.assertTrue(tasker.bind(self.resource, ctrl))
        overrides = self._fast_overrides({
            CHECK_NODE: {"post_delay": 0, "timeout": 300},
            CANCEL_NODE: {"post_delay": 0, "timeout": 300},
        })
        job = tasker.post_task("StartGame_MainMsgBox_Remove", overrides).wait()
        detail = tasker.get_task_detail(job.job_id)
        nodes = [n.name for n in detail.nodes] if detail else []

        self.assertEqual(ctrl.rejected_ops, [])
        self.assertTrue(job.succeeded, f"nodes={nodes}, clicks={ctrl.clicks}")
        self.assertIn(CHECK_NODE, nodes)
        self.assertIn("Global_Null", nodes)
        self.assertIn("StartGame_MainMsgBox_Clean", nodes)
        self.assertNotIn(CANCEL_NODE, nodes)
        self.assertEqual(ctrl.clicks, [(60, 460)])


if HAS_MAA:

    class _RealClearHitCount(CustomAction):
        """ClearNodeHitCount 的离线真实现：与 agent/action/clear_node_hit_count.py 一样调 context.clear_hit_count。"""

        def run(self, context, argv):
            raw = argv.custom_action_param
            params = raw if isinstance(raw, dict) else json.loads(str(raw))
            names = params["node_name"]
            for name in [names] if isinstance(names, str) else names:
                context.clear_hit_count(name)
            return True


@unittest.skipUnless(HAS_MAA, "Requires maa, numpy, and Pillow")
class GlobalResetCapNativeTests(unittest.TestCase):
    """回主页 / 回箱庭的轮数上限：调用方在回不到的画面上反复重进，连续 N 轮后重启（每任务 2 次），再不行停任务。

    计数用真实的命中计数清零；重启（Global_Null_Panic）换成什么都不做的桩，只看它被走到几次。
    """

    CALLER = "test_reset_cap_caller"
    KICK = "test_reset_cap_kick"
    ALLNOT_ZONE = (128, 31, 143, 46)  # Global_ToSandBox_AllNot 点 [133,36,5,5]
    KICK_ZONE = (5, 5, 15, 15)

    @classmethod
    def setUpClass(cls):
        cls._log_dir = tempfile.TemporaryDirectory(prefix="reset_cap_maa_logs_", ignore_cleanup_errors=True)
        if binary_path := os.environ.get("MAAFW_BINARY_PATH"):
            Library.open(Path(binary_path))
        Toolkit.init_option(
            Path(cls._log_dir.name),
            {"logging": False, "stdout_level": 0, "save_on_error": False, "save_draw": False},
        )
        cls.ocr_ready = (RESOURCE / "base/model/ocr/det.onnx").is_file()
        cls.font_sc, _ = _find_cjk_fonts()
        cls.resources = {}
        cls.merged = {}
        for label, layers in (("base", ("base",)), ("pc", ("base", "pc"))):
            res = Resource()
            for layer in layers:
                assert res.post_bundle(RESOURCE / layer).wait().succeeded, layer
            assert res.register_custom_action("ClearNodeHitCount", _RealClearHitCount())
            assert res.register_custom_recognition("NotRecognition", _OfflineNotRecognition())
            cls.resources[label] = res
            cls.merged[label] = merge_packs(*layers)
        # 中灰空白帧：纯黑会被 Global_WaitingForLoading 的大块黑色判成转场画面，回箱庭那一轮就一直等加载。
        cls.blank = np.full((720, 1280, 3), 60, dtype=np.uint8)
        if cls.font_sc is not None:
            cls.home = np.asarray(_synthesize_homepage_rgb(cls.font_sc))[:, :, ::-1].copy()

    @classmethod
    def tearDownClass(cls):
        cls.resources = None
        gc.collect()
        cls._log_dir.cleanup()

    def setUp(self):
        if not self.ocr_ready or self.font_sc is None:
            self.skipTest("OCR model or CJK font not available")

    def _overrides(self, stack: str, entry: str, *, stub_panic: bool) -> dict:
        # 一轮里挂的弹窗处理（[JumpBack]）与计数无关，空白帧上也都认不到；
        # 它们多是大范围 OCR，每个 0.3~0.4 秒，留着一条用例要跑几分钟，所以关掉。AllNot 是本用例让每轮收尾的那一项，保留。
        overrides = {}
        for round_name in ("Global_ToHomePage_Round", "Global_ToSandBox_Round"):
            node = self.merged[stack][round_name]
            for ref in node.get("next", []) + node.get("on_error", []):
                name = strip_prefix(ref)
                if ref.startswith("[JumpBack]") and name != "Global_ToSandBox_AllNot":
                    overrides[name] = {"enabled": False}
        overrides |= {
            self.CALLER: {
                "recognition": "DirectHit",
                "pre_delay": 0,
                "post_delay": 0,
                "timeout": 300,
                "next": [f"[JumpBack]{entry}", self.KICK],
            },
            self.KICK: {
                "recognition": "DirectHit",
                "max_hit": 1,
                "pre_delay": 0,
                "action": "Click",
                "target": [10, 10, 1, 1],
                "post_delay": 0,
                "next": [self.CALLER],
            },
            "Global_ToHomePage_Round": {"timeout": 200},
            "Global_ToSandBox_Round": {"timeout": 200},
            "Global_ToSandBox_AllNot": {"post_delay": 0},
        }
        if stub_panic:
            overrides["Global_Null_Panic"] = {
                "enabled": True,
                "action": "DoNothing",
                "pre_delay": 0,
                "post_delay": 0,
                "next": [],
            }
        return overrides

    def _run(self, stack: str, entry: str, frames, zones, *, stub_panic: bool) -> list[str]:
        ctrl = _ScriptedPopupController(frames, advance_zones=zones)
        self.assertTrue(ctrl.post_connection().wait().succeeded)
        tasker = Tasker()
        self.assertTrue(tasker.bind(self.resources[stack], ctrl))
        job = tasker.post_task(self.CALLER, self._overrides(stack, entry, stub_panic=stub_panic)).wait()
        detail = tasker.get_task_detail(job.job_id)
        self.assertEqual(ctrl.rejected_ops, [])
        return [n.name for n in detail.nodes] if detail else []

    @staticmethod
    def _watch(nodes: list[str], prefix: str) -> list[str]:
        short = {
            f"{prefix}_Round": "Round",
            f"{prefix}_Arrived": "Arrived",
            f"{prefix}_Restart": "Restart",
            f"{prefix}_Stuck": "Stuck",
            "Global_Null_Panic": "Panic",
        }
        return [short[n] for n in nodes if n in short]

    def test_homepage_cap_restarts_twice_then_stops_and_arrival_clears(self):
        # 前 3 轮回不到主页（每轮 AllNot 点 3 下就换下一帧），第 9 下之后变成干净主页 → Arrived 清零；
        # 调用方再点一下（KICK）回到空白帧，之后一直回不到：4 轮 → 重启，共 2 次，再 4 轮 → 停。
        # 用 pc 包：合成主页的白字只有一百来个像素，过得了 pc 的 Rec_HomePage_GA_Clr（count 50），过不了 base 的 120。
        # pc 禁用了 Panic，这里用桩把它重新打开，走重启那条路。
        frames = [self.blank] * 9 + [self.home, self.blank]
        zones = [self.ALLNOT_ZONE] * 9 + [self.KICK_ZONE]
        nodes = self._run("pc", "Global_ToHomePage", frames, zones, stub_panic=True)
        expected = ["Round"] * 3 + ["Arrived"] + (["Round"] * 4 + ["Restart", "Panic"]) * 2 + ["Round"] * 4 + ["Stuck"]
        self.assertEqual(self._watch(nodes, "Global_ToHomePage"), expected, nodes)
        self.assertEqual(nodes[-1], "Global_ToHomePage_Stuck")

    def test_homepage_cap_on_pc_skips_restart(self):
        # PC 包禁用了 Panic：4 轮后 Restart 只清计数，直接落到 Stuck。
        nodes = self._run("pc", "Global_ToHomePage", [self.blank], [], stub_panic=False)
        self.assertEqual(self._watch(nodes, "Global_ToHomePage"), ["Round"] * 4 + ["Restart", "Stuck"], nodes)
        self.assertNotIn("Global_Null_Panic", nodes)

    def test_sandbox_cap_restarts_twice_then_stops(self):
        nodes = self._run("base", "Global_ToSandBox", [self.blank], [], stub_panic=True)
        expected = (["Round"] * 3 + ["Restart", "Panic"]) * 2 + ["Round"] * 3 + ["Stuck"]
        self.assertEqual(self._watch(nodes, "Global_ToSandBox"), expected, nodes)
        self.assertEqual(nodes[-1], "Global_ToSandBox_Stuck")


if __name__ == "__main__":
    unittest.main(verbosity=2)
