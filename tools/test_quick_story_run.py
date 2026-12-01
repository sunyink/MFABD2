"""Deterministic checks for batch progress and stopping during shelf scans."""
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from action import quick_story_run as story


class QuickStoryRunTest(unittest.TestCase):
    def setUp(self):
        self.context = SimpleNamespace(tasker=SimpleNamespace(stopping=False))

    def test_batch_rescans_new_difficulty_and_skips_attempted(self):
        hard = {"chapter": 1, "difficulty": "hard", "box": [0, 0, 1, 1]}
        very_hard = {**hard, "difficulty": "very_hard"}
        page = {"visible": list(range(1, 21)), "cards": [], "items": [hard]}
        completed = []

        def complete(context, item):
            completed.append(item["difficulty"])
            page["items"] = [hard, very_hard]

        with patch.object(story.navigation, "return_to_shelf", return_value=True), \
             patch.object(story, "_scan", return_value=page), \
             patch.object(story, "_run_chapter", side_effect=complete):
            self.assertTrue(story.run(self.context, "batch", 1, "hard"))
        self.assertEqual(completed, ["hard", "very_hard"])

    def test_stop_during_scan_is_not_reported_as_missing_shelf(self):
        def stop(context):
            context.tasker.stopping = True
            return None

        with patch.object(story.shelf, "scan_page", side_effect=stop):
            with self.assertRaisesRegex(story.ShelfError, "任务已停止"):
                story._scan(self.context)

    def test_stop_after_select_does_not_click(self):
        def select(*args):
            self.context.tasker.stopping = True
            return {"chapter": 1, "difficulty": "hard", "box": [0, 0, 1, 1]}

        with patch.object(story.navigation, "return_to_shelf", return_value=True), \
             patch.object(story, "_find", side_effect=select):
            with self.assertRaisesRegex(story.ShelfError, "任务已停止"):
                story.run(self.context, "batch", 1, "hard")

    def test_battle_limit_resets_and_has_failure_exit(self):
        path = Path(__file__).resolve().parents[1] / "assets/resource/pc/pipeline/QuickStory.json"
        nodes = json.loads(path.read_text(encoding="utf-8"))
        for name in ("QuickStory_Start", "QuickStory_Victory"):
            self.assertEqual(nodes[name]["custom_action"], "ClearNodeHitCount")
            self.assertEqual(nodes[name]["custom_action_param"]["node_name"], "QuickStory_Auto")
        self.assertEqual(nodes["QuickStory_Auto"]["max_hit"], 60)
        self.assertEqual(nodes["QuickStory_AutoTimeout"]["any_of"], nodes["QuickStory_Auto"]["any_of"])
        for name in ("QuickStory_AutoTimeout", "QuickStory_Defeat"):
            self.assertEqual(nodes[name]["custom_action"], "QuickStoryBattleFailed")
            self.assertEqual(nodes[name]["on_error"], [])
        self.assertFalse(story.QuickStoryBattleFailed().run(None, None))
        order = nodes["QuickStory_Dispatch"]["next"]
        self.assertLess(order.index("QuickStory_Auto"), order.index("QuickStory_AutoTimeout"))
        self.assertLess(order.index("QuickStory_AutoTimeout"), order.index("[JumpBack]AutoBattle_TabTo_Auto"))

if __name__ == "__main__":
    unittest.main()
