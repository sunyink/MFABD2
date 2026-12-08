"""截图操作器的离线测试：认画面、运动模型、出手的选择表、整局闭环、结束与回来次数上限。

Run: python -B -m unittest tools.test_fishing_operator -v
不用 Maa、设备和网络。整局那几组要录像里量到的真实回合，数据不在仓库里：环境变量 MFABD2_FISHING_ROUNDS 指到那份 JSON，没给就跳过。
整局跑在 tools/fishing_sim.py 的虚拟时钟上，那里的游戏规则照 2026-12-07 的 PC 录像与攻略写；
通过这里只说明「在这套规则和给定延迟下」行得通，不代替实机。
"""

import json
from pathlib import Path
import sys
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "tools"))
from utils.fishing_operator import (DEFAULTS, UNITS, Carry, Delay, Limits, Operator, Round, View,  # noqa: E402
                                    read_frame)
import fishing_sim as sim  # noqa: E402

# 取帧耗时(均值, 抖动)、画面固定滞后、点击生效延迟(均值, 抖动)，单位秒。
# shot_at 是「画面是取帧过程中哪一刻的」：没实测过，默认按靠近请求那头（0.1–0.3）；jitter 档按最坏的整段乱抽。
PROFILES = {
    "fast": dict(grab=(0.03, 0.005), stale=0.01, tap=(0.04, 0.005)),
    "pc_aug": dict(grab=(0.174, 0.02), stale=0.02, tap=(0.06, 0.01)),     # 8 月 PC 实测的截图往返
    "slow": dict(grab=(0.22, 0.05), stale=0.04, tap=(0.09, 0.03)),
    "pc_jitter": dict(grab=(0.174, 0.02), stale=0.02, tap=(0.06, 0.01), shot_at=(0.2, 0.8)),
}
KEYS = ("taps", "hit", "crit", "miss", "fail", "no_text", "ok", "near", "bad", "rounds")


def play_many(profile, count, seed, cfg=None, io_args=None, **game_args):
    """连着钓 count 条。返回各项合计、每条的结果、最后的操作器、全部留痕。"""
    rng = np.random.default_rng(seed)
    op = Operator(cfg)
    total = {k: 0 for k in KEYS}
    total.update(caught=0, lost=0, early=0, seconds=0.0, results=[], true_delay=[], lines=[], logs=[], samples=[])
    for _ in range(count):
        game = sim.Game(rng, t_bar=float(rng.uniform(0, 5)), speed=float(rng.choice([186, 209, 221, 231])),
                        hp=int(rng.integers(2, 7)), **game_args)
        io = sim.SimIO(game, rng, **PROFILES[profile], **(io_args or {}))
        out = op.play(io)
        if out["result"] == "ended" and (game.gone is None or io.now() < game.gone):
            total["early"] += 1                     # 判定条还在就报了结束
        game.advance(io.now() + 1.0)
        for k in KEYS:
            total[k] += out[k]
        total[game.result or "lost"] += 1
        total["seconds"] += out["seconds"]
        total["results"].append(out["result"])
        total["true_delay"] += io.true_delays
        total["lines"] += io.lines
        total["logs"].append(game.log)
        total["samples"] += io.samples
    total["op"] = op
    return total


def scene(cursor=600.0, blue=(650, 760), yellow=(760, 785), **more):
    """画一帧。more 里可以给 ink / teeth / odd（区间）、gray、text、ring、left。"""
    what = {"ring": True, "left": 12.0, "odd": None, "text": None, "teeth": None, "ink": None, "gray": False,
            "cursor": cursor, "blue": blue, "yellow": yellow, **more}
    return sim.paint(np.zeros((720, 1280, 3), dtype=np.uint8), what)


def read(image):
    return read_frame(image, DEFAULTS, [u() for u in UNITS])


class ReadFrame(unittest.TestCase):
    def near(self, got, want, tol=2):
        self.assertIsNotNone(got)
        for g, w in zip(got, want):
            self.assertAlmostEqual(g, w, delta=tol)

    def test_plain(self):
        view = read(scene())
        self.assertTrue(view.ring)
        self.assertAlmostEqual(view.cursor, 600, delta=1.5)
        self.near(view.blue, (650, 760))
        self.near(view.yellow, (760, 785))
        self.assertEqual(view.unknown, [])
        self.assertEqual(view.units, {})

    def test_cursor_inside_blue_does_not_split_it(self):
        view = read(scene(cursor=700))
        self.near(view.blue, (650, 760))
        self.assertAlmostEqual(view.cursor, 700, delta=1.5)

    def test_edge_next_to_yellow_is_unclear(self):
        view = read(scene())                                    # 黄区贴着蓝区右边
        self.assertEqual(view.blue_clear, (True, False))
        self.assertEqual(read(scene(yellow=(790, 815))).blue_clear, (True, True))

    def test_yellow_inside_blue(self):
        view = read(scene(blue=(620, 780), yellow=(690, 715)))
        self.near(view.blue, (620, 780))
        self.near(view.yellow, (690, 715))

    def test_blue_hidden_under_yellow_reads_as_no_blue(self):
        view = read(scene(blue=(695, 710), yellow=(690, 715)))
        self.assertIsNone(view.blue)
        self.near(view.yellow, (690, 715))

    def test_wide_yellow_is_still_yellow(self):
        self.near(read(scene(yellow=(770, 820))).yellow, (770, 820))

    def test_fuzzy_yellow_is_not_a_zone(self):
        image = scene(yellow=(0, 0))
        x0, y0, _, h = sim.BAND
        for i in range(40):                                     # 一片黄，两头是慢慢淡出去的
            rows = int(h * min(1.0, (i + 1) / 12.0, (40 - i) / 12.0))
            image[y0:y0 + rows, 560 - x0 + x0 + i] = sim.YELLOW
        self.assertIsNone(read(image).yellow)

    def test_decor_is_neither_cursor_nor_unknown(self):
        view = read(scene(cursor=560, blue=(580, 640), yellow=(640, 660)))
        self.assertAlmostEqual(view.cursor, 560, delta=1.5)
        self.assertEqual(view.unknown, [])

    def test_ring(self):
        self.assertFalse(read(sim.paint(np.zeros((720, 1280, 3), dtype=np.uint8), None)).ring)
        self.assertTrue(read(scene(left=14.5)).ring)
        self.assertTrue(read(scene(left=0.4)).ring)             # 快到时间：亮的那段环几乎没了，还变红
        self.assertFalse(read(scene(ring=False)).ring)

    def test_text(self):
        for kind in ("hit", "crit", "miss", "fail"):
            self.assertEqual(read(scene(text=kind)).text, kind)
        self.assertIsNone(read(scene()).text)

    def test_ink_hides_what_is_under_it(self):
        view = read(scene(cursor=640, blue=(700, 790), yellow=(790, 810), ink=(600, 680)))
        self.assertIn("ink", view.units)
        self.assertIsNone(view.cursor)
        self.near(view.blue, (700, 790))
        view = read(scene(cursor=530, blue=(600, 720), yellow=(760, 780), ink=(690, 750)))
        self.near(view.blue, (600, 690))                        # 只看得到墨团左边那截
        self.assertEqual(view.blue_clear, (True, False))
        self.assertEqual(view.unknown, [])

    def test_lock(self):
        view = read(scene(gray=True))
        self.assertIn("lock", view.units)
        self.assertIsNone(view.blue)
        self.near(view.yellow, (760, 785))
        self.assertEqual(view.unknown, [])

    def test_teeth(self):
        view = read(scene(teeth=(700, 734)))
        self.near(view.units["teeth"][0], (700, 734))
        self.assertEqual(view.unknown, [])

    def test_unknown_columns(self):
        view = read(scene(blue=(650, 700), yellow=(700, 720), odd=(740, 790)))
        self.assertEqual(len(view.unknown), 1)
        self.near(view.unknown[0], (740, 790))

    def test_no_bar(self):
        view = read(np.zeros((720, 1280, 3), dtype=np.uint8))
        self.assertFalse(view.bar or view.ring)
        self.assertFalse(read(np.zeros((10, 10, 3), dtype=np.uint8)).bar)


def model(x0=520.0, speed=200.0, blue=(640.0, 760.0), rates=(0.0, 40.0), yellow=(770.0, 802.0), frames=4, dt=0.1,
          clear=(True, True), carry=None):
    """喂几帧，造一个回合的模型：游标从 x0 向右走，蓝区两条边各按 rates 往里收。最后一帧在 (frames-1)*dt。"""
    cfg = dict(DEFAULTS)
    delay = Delay(cfg)
    rnd = Round(cfg, carry or Carry(cfg), delay)
    for i in range(frames):
        t = i * dt
        view = View(ring=True, cursor=x0 + speed * t, yellow=yellow, yellow_clear=True)
        if blue:
            view.blue, view.blue_clear = (blue[0] + rates[0] * t, blue[1] - rates[1] * t), clear
        rnd.add(view, t)
    return rnd, (frames - 1) * dt


def pick(rnd, now, limits=None, spread=0.01, cycle=1.0, k=1.0):
    return rnd.choose(now, 0.1, spread, limits or Limits(), cycle, k)


class Choose(unittest.TestCase):
    """出手的选择表。游标 200 px/s，最后一帧在 x=580；蓝区 640–760，黄区默认在它右边 770–802。"""

    def test_wait_for_yellow_when_it_is_soon_enough(self):
        out = pick(*model())
        self.assertEqual((out.zone, out.why), ("yellow", "worth"))
        self.assertLess(out.t_blue, out.t_yellow)
        self.assertLess(out.t_yellow - out.t_blue, 1.0)
        self.assertAlmostEqual(out.x, 770 + out.margin_yellow, delta=2)

    def test_take_blue_when_yellow_is_too_late(self):
        out = pick(*model(), cycle=0.5)                         # 黄区晚 0.6 秒多，只值半个 0.5 秒的周期
        self.assertEqual((out.zone, out.why), ("blue", "not_worth"))
        self.assertAlmostEqual(out.t, out.t_blue)

    def test_k_scales_the_wait(self):
        self.assertEqual(pick(*model(), cycle=0.5, k=2.0).zone, "yellow")
        self.assertEqual(pick(*model(), k=0.5).zone, "blue")

    def test_yellow_first(self):
        out = pick(*model(yellow=(600.0, 625.0)))
        self.assertEqual((out.zone, out.why), ("yellow", "yellow_first"))

    def test_only_blue(self):
        out = pick(*model(yellow=None))
        self.assertEqual((out.zone, out.why, out.miss_yellow), ("blue", "only_blue", "off"))

    def test_locked_blue_leaves_only_yellow(self):
        out = pick(*model(), limits=Limits(blue=False))
        self.assertEqual((out.zone, out.why, out.miss_blue), ("yellow", "only_yellow", "off"))
        self.assertIsNone(out.left)                             # 锁住时蓝区不收，回合没有期限

    def test_nothing_reachable_means_no_tap(self):
        out = pick(*model(blue=(640.0, 650.0), rates=(0.0, 0.0), yellow=(700.0, 708.0)))
        self.assertIsNone(out.zone)
        self.assertEqual((out.miss_blue, out.miss_yellow), ("no_margin", "no_margin"))

    def test_cursor_cannot_get_there_in_time(self):
        out = pick(*model(blue=(640.0, 700.0), rates=(40.0, 40.0), yellow=(300.0, 320.0), frames=7))
        self.assertEqual(out.miss_yellow, "no_reach")

    def test_blocked_span_is_never_aimed_at(self):
        out = pick(*model(), limits=Limits(blocked=[(630, 800)]))
        self.assertIsNone(out.zone)
        self.assertEqual((out.miss_blue, out.miss_yellow), ("blocked", "blocked"))
        out = pick(*model(), limits=Limits(blocked=[(630, 700)]))
        self.assertGreaterEqual(out.x, 700 + min(out.margin_blue or 99, out.margin_yellow or 99) - 1)

    def test_unit_can_force_k(self):
        out = pick(*model(), limits=Limits(k=0.0))              # 牙口在场：哪个先到打哪个
        self.assertEqual((out.zone, out.k), ("blue", 0.0))

    def test_touching_yellow_counts_as_part_of_blue(self):
        out = pick(*model(rates=(0.0, 0.0), yellow=(760.0, 790.0)))
        self.assertAlmostEqual(out.width_blue, 150, delta=3)
        apart = pick(*model(rates=(0.0, 0.0), yellow=(775.0, 800.0)))
        self.assertAlmostEqual(apart.width_blue, 120, delta=3)

    def test_margin_follows_jitter(self):
        calm, shaky = pick(*model()), pick(*model(), spread=0.08)
        self.assertGreater(shaky.margin_blue, 2 * calm.margin_blue)
        self.assertEqual((shaky.zone, shaky.miss_yellow), ("blue", "no_margin"))

    def test_round_lasts_until_the_true_width_is_gone(self):
        rnd, now = model(blue=(600.0, 760.0), rates=(40.0, 40.0), yellow=(660.0, 700.0))
        self.assertAlmostEqual(pick(rnd, now).left, (160 - 80 * now) / 80 + 0.1, delta=0.03)

    def test_no_model_no_tap(self):
        out = pick(*model(frames=1))                            # 只有一帧、又没有可沿用的速度
        self.assertEqual((out.zone, out.why), (None, "no_model"))


class Model(unittest.TestCase):
    def test_speed_is_measured_in_this_round(self):
        rnd, _ = model(speed=231.0)
        self.assertTrue(rnd.measured)
        self.assertAlmostEqual(rnd.speed()[0], 231.0, delta=1.0)

    def test_single_frame_borrows_the_last_speed(self):
        carry = Carry(dict(DEFAULTS))
        first, _ = model(speed=186.0, carry=carry)
        carry.keep(first)
        rnd, now = model(frames=1, carry=carry)
        self.assertFalse(rnd.measured)
        self.assertAlmostEqual(rnd.speed()[0], 186.0, delta=1.0)
        self.assertGreater(rnd.speed()[1], first.speed()[1])    # 沿用的没有现量的准
        self.assertAlmostEqual(float(rnd.where(now + 0.5)), 520 + 93, delta=2)

    def test_only_recent_frames_count(self):
        rnd, now = model(frames=12)
        self.assertGreaterEqual(rnd.cur[0][0], now - DEFAULTS["fit_window"] - 1e-9)
        self.assertLessEqual(len(rnd.cur), DEFAULTS["fit_frames"])

    def test_speed_change_is_picked_up_in_two_frames(self):
        rnd, t = model(speed=200.0)
        x = 580.0
        for _ in range(3):                                      # 突然加速到 320
            t, x = t + 0.1, x + 32.0
            rnd.add(View(ring=True, cursor=x), t)
        self.assertFalse(rnd.lost)
        self.assertAlmostEqual(rnd.speed()[0], 320.0, delta=5.0)
        self.assertAlmostEqual(float(rnd.where(t + 0.2)), x + 64, delta=4)

    def test_turns_around_at_the_ends(self):
        rnd, t = model(x0=700.0, speed=200.0, blue=None, yellow=None, frames=5)   # 最后在 780，再走 41 到头
        self.assertAlmostEqual(float(rnd.where(t + 0.4)), 821 - (80 - 41), delta=2)

    def test_still_cursor(self):
        rnd, t = model()
        self.assertIsNone(rnd.add(View(ring=True, cursor=600.0), t + 0.1))
        self.assertEqual(rnd.add(View(ring=True, cursor=600.0), t + 0.2), "still")

    def test_repeated_frame_is_not_a_stop(self):
        rnd, t = model()                                        # 取帧比游戏出画面快：同一帧画面被取到两次
        self.assertIsNone(rnd.add(View(ring=True, cursor=586.0), t + 0.03))
        frames = len(rnd.cur)
        self.assertIsNone(rnd.add(View(ring=True, cursor=586.0), t + 0.06))
        self.assertEqual(len(rnd.cur), frames)                  # 重复的那帧不拿来量
        self.assertIsNone(rnd.add(View(ring=True, cursor=598.0), t + 0.09))

    def test_edge_that_slid_under_yellow_keeps_moving(self):
        rnd, t = model(blue=(600.0, 760.0), rates=(40.0, 40.0), yellow=(700.0, 730.0), frames=5)
        for _ in range(3):                                      # 右边钻到黄区底下：读数停在黄区边上，标成看不清
            t += 0.1
            rnd.add(View(ring=True, cursor=560 + 200 * t, blue=(600 + 40 * t, 700.0), blue_clear=(True, False),
                         yellow=(700.0, 730.0), yellow_clear=True), t)
        left, right = rnd.edges_at(np.array([t]))
        self.assertAlmostEqual(float(right[0]), 760 - 40 * t, delta=3)
        self.assertAlmostEqual(float(left[0]), 600 + 40 * t, delta=3)

    def test_unmeasured_edge_is_assumed_to_shrink(self):
        rnd, t = model(rates=(40.0, 0.0), clear=(True, False))  # 右边一直看不清：按见过的最快速度往里收
        left, right = rnd.edges_at(np.array([t + 1.0]))
        self.assertAlmostEqual(float(right[0]), 760 - 40, delta=4)

    def test_new_round_is_noticed_without_text(self):
        rnd, t = model()
        moved = View(ring=True, cursor=515.0, blue=(560.0, 700.0), blue_clear=(True, True), yellow=(700.0, 720.0),
                     yellow_clear=True)
        self.assertTrue(rnd.changed(moved, t + 0.1))
        same = View(ring=True, cursor=600.0, blue=(640.0, 756.0), blue_clear=(True, True), yellow=(770.0, 802.0),
                    yellow_clear=True)
        self.assertFalse(rnd.changed(same, t + 0.1))


NEEDS_ROUNDS = unittest.skipUnless(sim.REAL_ROUNDS, "整局测试要录像里的真实回合：用 MFABD2_FISHING_ROUNDS 指到那份 JSON")


@NEEDS_ROUNDS
class WholeFish(unittest.TestCase):
    """门槛比 tools/fishing_sim_report.py 跑 200 条的实际成绩低一截，留给改动后的波动。"""

    def check(self, profile, caught, bad, unseen=0.05, count=60, **more):
        total = play_many(profile, count, seed=20261207, **more)
        self.assertEqual(set(total["results"]), {"ended"})
        self.assertEqual(total["early"], 0, "判定条还在就报了结束")
        self.assertGreaterEqual(total["caught"] / count, caught)
        self.assertLessEqual(total["bad"] / max(1, total["taps"]), bad)
        self.assertLessEqual(total["no_text"] / max(1, total["taps"]), unseen)
        return total

    def test_fast(self):
        total = self.check("fast", 0.97, 0.05, unseen=0.08)
        self.assertGreater(total["crit"], 0.2 * (total["hit"] + total["crit"]))    # 抖动小，黄区够得着

    def test_pc_aug(self):
        self.check("pc_aug", 0.93, 0.05)

    def test_frame_age_jitter(self):
        self.check("pc_jitter", 0.65, 0.06, unseen=0.12)

    def test_slow(self):
        self.check("slow", 0.15, 0.1, unseen=0.25)              # 抖动大：余量常留不出，少点、不乱点

    def test_keeps_tapping_after_a_bad_spell(self):
        op = Operator()
        op.delay.samples = [0.1, 0.5, 0.2, 0.6, 0.3]            # 一串乱掉的 delay 实测：抖动估得极大，余量留不出
        rng = np.random.default_rng(11)
        taps = 0
        for _ in range(6):
            game = sim.Game(rng, t_bar=1.0, hp=4)
            io = sim.SimIO(game, rng, **PROFILES["pc_aug"])
            taps += op.play(io)["taps"]
        self.assertGreater(taps, 6)                             # 空转几个回合后退回冷启动，重新量，不会一直不点
        self.assertLess(op.delay.spread(), 0.08)

    def test_made_up_rounds(self):
        self.check("pc_aug", 0.85, 0.08, rounds=None)           # 自己随机摆的色区，含赶不到的回合

    def test_ink(self):
        self.check("pc_aug", 0.8, 0.08, ink=True)

    def test_lock(self):
        total = self.check("pc_aug", 0.5, 0.3, lock=True)        # 锁定在出手后才开始的那几击会落在灰区上
        self.assertIn("skill", total["samples"])

    def test_teeth(self):
        total = self.check("pc_aug", 0.85, 0.08, teeth=True)
        void = sum(what == "void" for log in total["logs"] for _, what in log)
        self.assertLessEqual(void, 0.03 * total["taps"])        # 点在牙口上的只该是出手后牙口才冒出来的那几击
        forced = [line for line in total["lines"] if line["k"] == "pick" and line["blocked"]]
        self.assertTrue(forced)
        self.assertEqual({line["k_cycles"] for line in forced}, {0.0})

    def test_unknown_span_is_avoided(self):
        total = self.check("pc_aug", 0.25, 0.1, odd=(640.0, 700.0))
        for line in total["lines"]:
            if line["k"] == "tap":
                self.assertFalse(636 <= line["x"] <= 704, line)

    def test_ring_hidden_for_a_frame_is_not_the_end(self):
        self.check("pc_aug", 0.75, 0.1, ring_flash=1.0, rounds=None)

    def test_speed_change_mid_fish(self):
        self.check("pc_aug", 0.7, 0.12, speed_change=(1.5, 1.5))

    def test_delay_is_learned_from_hits(self):
        total = play_many("pc_aug", 30, seed=3)
        self.assertAlmostEqual(total["op"].delay.value(), float(np.median(total["true_delay"])), delta=0.04)
        self.assertLess(total["op"].delay.spread(), 0.08)

    def test_lost_taps_do_not_hang(self):
        total = play_many("pc_aug", 5, seed=5, io_args={"lose_tap": 1.0})
        self.assertEqual(set(total["results"]), {"ended"})
        self.assertGreaterEqual(total["no_text"], total["taps"] - 5)       # 每条鱼最后一击可能来不及等到期限
        self.assertIn("no_text", total["samples"])

    def test_unreadable_text_does_not_hang(self):
        total = play_many("pc_aug", 8, seed=6, text_for=0.0)    # 字一帧都看不到：靠不认字的兜底往下走
        self.assertEqual(set(total["results"]), {"ended"})
        self.assertEqual(total["early"], 0)
        self.assertGreater(total["caught"], 0)

    def test_watch_only_never_taps(self):
        total = play_many("pc_aug", 3, seed=7, cfg={"watch": True})
        self.assertEqual((total["taps"], total["caught"]), (0, 0))
        self.assertEqual(set(total["results"]), {"ended"})
        self.assertTrue(any(line["k"] == "pick" and line["then"] == "watch" for line in total["lines"]))

    def test_trail_explains_every_choice(self):
        total = play_many("pc_aug", 6, seed=8)
        json.dumps(total["lines"])                              # 留痕要能原样写成 JSON
        picks = [line for line in total["lines"] if line["k"] == "pick"]
        for key in ("zone", "why", "then", "t_blue", "t_yel", "m_blue", "m_yel", "w_blue", "w_yel", "cycle", "k_cycles",
                    "miss_blue", "miss_yel", "left", "delay", "spread"):
            self.assertTrue(all(key in line for line in picks), key)
        taps = [line for line in total["lines"] if line["k"] == "tap"]
        results = [line for line in total["lines"] if line["k"] == "res"]
        self.assertEqual(len(taps), len(results))
        self.assertTrue(all(line["verdict"] in ("ok", "near", "bad", None) for line in results))
        frames = [line for line in total["lines"] if line["k"] == "f"]
        self.assertTrue(all("req" in line and "got" in line and "ring" in line for line in frames))


@NEEDS_ROUNDS
class Endings(unittest.TestCase):
    def one(self, cfg=None, resumed=False, op=None, hp=50, **io_args):
        rng = np.random.default_rng(1)
        game = sim.Game(rng, t_bar=1.0, hp=hp)
        io = sim.SimIO(game, rng, **PROFILES["pc_aug"], **io_args)
        return (op or Operator(cfg)).play(io, resumed=resumed), io, game

    def test_bar_gone_after_time_runs_out(self):
        out, io, game = self.one()
        self.assertEqual(out["result"], "ended")
        self.assertEqual(game.result, "lost")
        self.assertGreaterEqual(io.now(), game.gone)

    def test_stopped(self):
        out, io, _ = self.one(stop_at=3.0)
        self.assertEqual(out["result"], "stopped")
        self.assertLess(io.now(), 3.6)

    def test_blind(self):
        self.assertEqual(self.one(blind_from=2.0)[0]["result"], "blind")

    def test_lost_frames_are_survivable(self):
        self.assertEqual(self.one(lose_frame=0.2, hp=3)[0]["result"], "ended")

    def test_no_bar(self):
        rng = np.random.default_rng(1)
        game = sim.Game(rng, t_bar=60.0)
        io = sim.SimIO(game, rng, **PROFILES["pc_aug"])
        io.t = 0.0                                              # 判定条要到一分钟后才出现
        out = Operator().play(io)
        self.assertEqual(out["result"], "no_bar")

    def test_timeout(self):
        self.assertEqual(self.one(cfg={"max_seconds": 5.0})[0]["result"], "timeout")

    def test_coming_back_is_limited_per_fish(self):
        op = Operator()
        self.assertEqual(self.one(op=op, hp=3)[0]["result"], "ended")
        for _ in range(DEFAULTS["return_limit"]):               # 收场链认到判定条还在，回来两次：照常打
            self.assertEqual(self.one(op=op, hp=3, resumed=True)[0]["result"], "ended")
        out, io, _ = self.one(op=op, hp=3, resumed=True)        # 第三次：不进主循环，存样本
        self.assertEqual((out["result"], out["taps"]), ("gave_up", 0))
        self.assertEqual(io.samples, ["gave_up"])
        self.assertEqual(self.one(op=op, hp=3)[0]["result"], "ended")   # 新的一条鱼：次数清零


if __name__ == "__main__":
    unittest.main()
