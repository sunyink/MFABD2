"""截图操作器的离线测试：认判定条、整局闭环、delay 自测、停止与取不到图。

Run: python -B -m unittest tools.test_fishing_operator -v
不用 Maa、设备和网络。整局那两组要录像里量到的真实回合，数据不在仓库里：环境变量 MFABD2_FISHING_ROUNDS 指到那份 JSON，没给就跳过。整局跑在 tools/fishing_sim.py 的虚拟时钟上，那里的游戏规则照 2026-12-07 的 PC 录像写；
通过这里只说明「在这套规则和给定延迟下」行得通，不代替实机。
"""

from pathlib import Path
import sys
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "tools"))
from utils.fishing_operator import DEFAULTS, Operator, read_bar  # noqa: E402
import fishing_sim as sim  # noqa: E402

# 取帧耗时(均值, 抖动)、画面固定滞后、点击生效延迟(均值, 抖动)，单位秒。
# shot_at 是「画面是取帧过程中哪一刻的」：没实测过，默认按靠近请求那头（0.1–0.3）；jitter 档按最坏的整段乱抽。
PROFILES = {
    "fast": dict(grab=(0.03, 0.005), stale=0.01, tap=(0.04, 0.005)),
    "pc_aug": dict(grab=(0.174, 0.02), stale=0.02, tap=(0.06, 0.01)),     # 8 月 PC 实测的截图往返
    "slow": dict(grab=(0.22, 0.05), stale=0.04, tap=(0.09, 0.03)),
    "pc_jitter": dict(grab=(0.174, 0.02), stale=0.02, tap=(0.06, 0.01), shot_at=(0.2, 0.8)),
}


def play_many(profile, count, seed, cfg=None, **game_args):
    rng = np.random.default_rng(seed)
    op = Operator(cfg)
    total = {"caught": 0, "lost": 0, "other": 0, "unknown": 0, "clicks": 0, "hit": 0, "crit": 0, "miss": 0, "fail": 0,
             "seconds": 0.0, "true_delay": []}
    for _ in range(count):
        game = sim.Game(rng, t_bar=float(rng.uniform(0, 5)), speed=float(rng.choice([186, 209, 221, 231])),
                        hp=int(rng.integers(2, 7)), **game_args)
        io = sim.SimIO(game, rng, **PROFILES[profile])
        out = op.play(io)
        game.advance(io.now() + 1.0)
        truth = game.result or "lost"
        total[truth] += 1
        if out["result"] == "unknown":          # 分不清是钓上还是倒计时走完：不算报错，另计
            total["unknown"] += 1
        elif out["result"] != truth:
            total["other"] += 1
        for key in ("clicks", "hit", "crit", "miss"):
            total[key] += out[key]
        total["fail"] += sum(1 for _, what in game.log if what == "fail")
        total["seconds"] += out["seconds"]
        total["true_delay"] += io.true_delays
    total["op"] = op
    return total


def scene(cursor, blue, yellow, ink=None):
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    return sim.paint(frame, {"cursor": cursor, "blue": blue, "yellow": yellow, "ink": ink})


class ReadBar(unittest.TestCase):
    def near(self, got, want, tol=1.6):
        self.assertIsNotNone(got)
        for a, b in zip(np.atleast_1d(got), np.atleast_1d(want)):
            self.assertAlmostEqual(float(a), float(b), delta=tol)

    def test_plain(self):
        view = read_bar(scene(560, (600, 720), (720, 745)), DEFAULTS)
        self.near(view.cursor, 560)
        self.near(view.blue, (600, 720))
        self.near(view.yellow, (720, 745))
        self.assertEqual(view.blue_clear, (True, True))        # 贴着黄区的那条边也算看得清
        self.assertTrue(view.yellow_clear)

    def test_cursor_inside_blue_does_not_split_it(self):
        view = read_bar(scene(660, (600, 720), (540, 560)), DEFAULTS)
        self.near(view.cursor, 660)
        self.near(view.blue, (600, 720))
        self.assertEqual(view.blue_clear, (True, True))

    def test_cursor_on_blue_edge_marks_it_covered(self):
        view = read_bar(scene(602, (600, 720), (760, 780)), DEFAULTS)
        self.assertFalse(view.blue_clear[0])
        self.assertTrue(view.blue_clear[1])

    def test_yellow_inside_blue(self):
        view = read_bar(scene(530, (600, 760), (650, 675)), DEFAULTS)
        self.near(view.blue, (600, 760))
        self.near(view.yellow, (650, 675))

    def test_decorations_are_not_the_cursor(self):
        view = read_bar(scene(560, (690, 780), (600, 620)), DEFAULTS)      # 两处白色装饰都压在蓝区里
        self.near(view.cursor, 560)
        self.near(view.blue, (690, 780))

    def test_ink_hides_cursor(self):
        view = read_bar(scene(640, (700, 790), (790, 810), ink=(600, 680)), DEFAULTS)
        self.assertIsNone(view.cursor)
        self.near(view.blue, (700, 790))

    def test_ink_over_an_edge_marks_it_unclear(self):
        view = read_bar(scene(530, (600, 720), (760, 780), ink=(690, 750)), DEFAULTS)
        self.near(view.blue, (600, 690))                       # 只看得到墨团左边那截
        self.assertEqual(view.blue_clear, (True, False))
        self.assertTrue(view.yellow_clear)

    def test_too_wide_yellow_is_ignored(self):
        view = read_bar(scene(530, (600, 640), (660, 760)), DEFAULTS)
        self.assertIsNone(view.yellow)

    def test_no_bar(self):
        self.assertFalse(read_bar(np.zeros((720, 1280, 3), dtype=np.uint8), DEFAULTS).present)
        self.assertFalse(read_bar(np.zeros((10, 10, 3), dtype=np.uint8), DEFAULTS).present)


NEEDS_ROUNDS = unittest.skipUnless(sim.REAL_ROUNDS, "整局测试要录像里的真实回合：用 MFABD2_FISHING_ROUNDS 指到那份 JSON")


@NEEDS_ROUNDS
class WholeFish(unittest.TestCase):
    """钓上率、点空占比的门槛比 tools/fishing_sim_report.py 跑 200 条的实际成绩低一截，留给改动后的波动。"""

    def check(self, profile, caught_share, miss_share, wrong_reports=0, count=80, **game_args):
        total = play_many(profile, count, seed=20261207, **game_args)
        self.assertLessEqual(total["other"], wrong_reports, "操作器报的结果和游戏里的结局对不上")
        self.assertGreaterEqual(total["caught"] / count, caught_share)
        self.assertLessEqual(total["miss"] / max(1, total["clicks"]), miss_share)

    def test_fast(self):
        self.check("fast", 0.98, 0.03)

    def test_pc_aug(self):
        self.check("pc_aug", 0.98, 0.06)

    def test_slow(self):
        self.check("slow", 0.93, 0.15, wrong_reports=2)

    def test_frame_age_jitter(self):
        self.check("pc_jitter", 0.97, 0.10, wrong_reports=1)

    def test_ink(self):
        self.check("pc_aug", 0.95, 0.08, wrong_reports=1, ink=True)

    def test_narrow_blue(self):
        narrow = [r for r in sim.REAL_ROUNDS if r[1] - r[0] < 100]         # 录像里蓝区起始宽度不到 100 的回合
        self.check("pc_aug", 0.95, 0.08, rounds=narrow)

    def test_made_up_rounds(self):
        self.check("pc_aug", 0.95, 0.08, wrong_reports=1, rounds=None)     # 自己随机摆的色区，含赶不到的回合

    def test_delay_learned_from_hits(self):
        for wrong in (0.02, 0.45):                                         # 初值偏小、偏大（真值约 0.22）
            total = play_many("pc_aug", 30, seed=3, cfg={"delay": wrong})
            truth = float(np.median(total["true_delay"]))
            self.assertAlmostEqual(total["op"].delay.value(), truth, delta=0.04)
            self.assertGreaterEqual(total["caught"] / 30, 0.9)

    def test_yellow_waits_until_delay_is_measured(self):
        rng = np.random.default_rng(2)
        game = sim.Game(rng, t_bar=1.0, hp=1, crit_power=1)                # 一击就上
        io = sim.SimIO(game, rng, **PROFILES["pc_aug"])
        Operator().play(io)
        first = next(line for line in io.lines if line["k"] == "c")
        self.assertEqual(first["kind"], "blue")


@NEEDS_ROUNDS
class Endings(unittest.TestCase):
    def one(self, **io_args):
        rng = np.random.default_rng(1)
        game = sim.Game(rng, t_bar=1.0, hp=50)
        io = sim.SimIO(game, rng, **PROFILES["pc_aug"], **io_args)
        return Operator().play(io), io, game

    def test_stop_ends_without_another_click(self):
        out, io, game = self.one(stop_at=4.0)
        self.assertEqual(out["result"], "stopped")
        game.advance(io.now() + 2.0)
        self.assertLess(max(t for t, what in game.log if what != "fail"), io.now() + 0.2)
        self.assertLess(io.now(), 4.6)

    def test_blind(self):
        out, io, _ = self.one(blind_from=3.0)
        self.assertEqual(out["result"], "blind")
        self.assertLess(io.now(), 3.0 + DEFAULTS["blind_seconds"] + 0.6)

    def test_lost_when_countdown_runs_out(self):
        out, _, game = self.one()                                          # 50 击才钓得上，15 秒不够
        self.assertIn(out["result"], ("lost", "unknown"))                  # 归零前刚好点中过一下时分不清，报 unknown
        self.assertEqual(game.result, "lost")

    def test_caught_is_only_claimed_when_the_countdown_cannot_have_ended(self):
        rng = np.random.default_rng(9)
        wrong = 0
        for _ in range(40):
            game = sim.Game(rng, t_bar=1.0, hp=int(rng.integers(8, 14)))   # 多半要拖到倒计时附近
            out = Operator().play(sim.SimIO(game, rng, **PROFILES["pc_aug"]))
            game.advance(30.0)
            wrong += out["result"] == "caught" and game.result != "caught"
        self.assertEqual(wrong, 0)

    def test_no_bar(self):
        rng = np.random.default_rng(1)
        game = sim.Game(rng, t_bar=60.0)
        io = sim.SimIO(game, rng, **PROFILES["pc_aug"])
        io.t = 0.0
        out = Operator().play(io)
        self.assertEqual(out["result"], "no_bar")
        self.assertEqual(out["clicks"], 0)

    def test_dropped_frames(self):
        total = None
        rng = np.random.default_rng(5)
        op, caught = Operator(), 0
        for _ in range(30):
            game = sim.Game(rng, t_bar=float(rng.uniform(0, 3)), hp=3)
            io = sim.SimIO(game, rng, lose_frame=0.2, **PROFILES["pc_aug"])
            total = op.play(io)
            caught += total["result"] == "caught"
        self.assertGreaterEqual(caught, 27)


if __name__ == "__main__":
    unittest.main()
