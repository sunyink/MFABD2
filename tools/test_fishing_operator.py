"""截图操作器的离线测试：认画面、运动模型、出手的选择表、整局闭环、结束与回来次数上限。

Run: python -B -m unittest tools.test_fishing_operator -v
不用 Maa、设备和网络。整局那几组要录像里量到的真实回合，数据不在仓库里：环境变量 MFABD2_FISHING_ROUNDS 指到那份 JSON，没给就跳过。
整局跑在 tools/fishing_sim.py 的虚拟时钟上，那里的游戏规则照 2026-12-07 的 PC 录像与攻略写；
通过这里只说明「在这套规则和给定延迟下」行得通，不代替实机。
"""

import json
from pathlib import Path
import sys
import types
import unittest
import unittest.mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "tools"))
from fishing.fishing_operator import (CHANGERS, DEFAULTS, UNITS, Beat, Carry, Delay, Limits, Operator, Round, Tempo, View,  # noqa: E402
                                    read_frame)
from fishing import fishing_operator as fo  # noqa: E402
import fishing_sim as sim  # noqa: E402

# 取帧耗时(均值, 抖动)、画面固定滞后、点击生效延迟(均值, 抖动)，单位秒。
# shot_at 是「画面是取帧过程中哪一刻的」：没实测过，默认按靠近请求那头（0.1–0.3）；jitter 档按最坏的整段乱抽。
PROFILES = {
    "fast": dict(grab=(0.03, 0.005), stale=0.01, tap=(0.04, 0.005)),
    "pc_aug": dict(grab=(0.174, 0.02), stale=0.02, tap=(0.06, 0.01)),     # 8 月 PC 实测的截图往返
    "slow": dict(grab=(0.22, 0.05), stale=0.04, tap=(0.09, 0.03)),
    "pc_jitter": dict(grab=(0.174, 0.02), stale=0.02, tap=(0.06, 0.01), shot_at=(0.2, 0.8)),
    # 贴着安卓 12-10 低负载那轮配的：取帧 22 ms，delay 约 0.116 秒、抖动约 0.013 秒（fast 档比实机干净，预测偏差只有一两个像素）
    "adb": dict(grab=(0.022, 0.005), stale=0.03, tap=(0.075, 0.012), shot_at=(0.0, 1.0)),
    # 贴着 PC 2026-12-12 两轮实跑配的（PrintWindow 截图、SendMessageWithCursorPos 点击）：取帧 31 ms；点一下要 108 ms，
    # 松开在提交后 90 ms 上下、游戏那时才判定，delay 约 0.13 秒、抖动约 0.012 秒。down／up 是拆成按下、松开两步时各自的耗时与生效延迟
    "pc_1212": dict(grab=(0.031, 0.006), stale=0.02, tap=(0.105, 0.012), tap_block=0.108, shot_at=(0.3, 0.7),
                    down=(0.032, 0.006), up=(0.008, 0.003)),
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

    def paint_text(self, white, red=0, orange=0, dy=0):
        """在字区里画几块纯色：白字本体、红光晕、橙光晕各多少像素；dy 把它们整体往下挪。"""
        image = scene()
        x, y, w, h = DEFAULTS["text"]
        y += dy
        left = x + w // 2 - white // 20                                                  # 白字居中，和游戏里一样
        image[y + 6:y + 16, left:left + white // 10] = (255, 255, 255)
        image[y + 18:y + 22, x + 20:x + 20 + red // 4] = sim.GLOW["fail"]
        image[y + 22:y + 26, x + 20:x + 20 + orange // 4] = sim.GLOW["crit"]
        return read(image)

    def test_critical_with_reddish_glow_is_not_fail(self):
        self.assertEqual(self.paint_text(white=1000, red=48, orange=16).text, "crit")    # 安卓上 CRITICAL 的光晕偏红；它八个字母，伸到两翼
        self.assertEqual(self.paint_text(white=1000, red=20, orange=80).text, "crit")
        self.assertEqual(self.paint_text(white=1000, orange=16).text, "crit")            # 12-10：结果帧来得晚，光晕只剩一点——字够宽就认
        self.assertEqual(self.paint_text(white=1000).text, "miss")                       # 一点光晕都不剩的不认（水花的白光也这么宽）：靠游标停没停
        self.assertEqual(self.paint_text(white=500, red=4, orange=12).text, "miss")      # 窄窄的白字、旁边只有一点橙红（警示牌沾的）：不是 CRITICAL
        self.assertEqual(self.paint_text(white=500, red=20, orange=80).text, "crit")     # 不够宽（被警示牌遮了一半）但橙红光晕足：还是 CRITICAL
        self.assertEqual(self.paint_text(white=200, red=300).text, "fail")               # FAIL：字少、红光晕重

    def test_a_critical_half_under_the_badge_is_told_by_its_glow_and_wings(self):
        """CRITICAL 被警示牌遮了一截：白不够多，可是两翼还有字、橙红光晕也足（2026-12-29 两次这样读成 MISS、记成 BLOCK）。
        FAIL 的光晕也这么重，但四个字母只在正中；点空的字没有光晕。"""
        x, y, w, h = DEFAULTS["text"]
        side = int(round(w * (1.0 - DEFAULTS["text_core"]) / 2.0))
        def text(wing, glow, white=0.078):
            image = scene()
            image[y + 6:y + 16, x + side:x + side + int(round((white - wing) * w * h / 10))] = (255, 255, 255)       # 正中那一段
            image[y + 6:y + 16, x + side - int(round(wing * w * h / 10)):x + side] = (255, 255, 255)                  # 伸到左翼的
            image[y + 18:y + 22, x + side:x + side + int(round(glow / 2 * w * h / 4))] = sim.GLOW["fail"]
            image[y + 22:y + 26, x + side:x + side + int(round(glow / 2 * w * h / 4))] = sim.GLOW["crit"]
            return read(image).text
        self.assertEqual(text(0.0143, 0.0305), "crit")
        self.assertEqual(text(0.0385, 0.0317, white=0.0598), "crit")
        self.assertEqual(text(0.0, 0.0305), "fail")
        self.assertEqual(text(0.0143, 0.004), "miss")

    def test_fail_glow_under_the_text_counts(self):
        """FAIL 的红光晕一半在字的下方：光晕色连字区下面几行一起数。"""
        image = scene()
        x, y, w, h = DEFAULTS["text"]
        image[y + 8:y + 18, x + 65:x + 95] = (255, 255, 255)                             # 白 300 px，四个字母的量，在正中
        self.assertEqual(read(image).text, "miss")                                       # 没有光晕：只有白
        image[y + h:y + h + 3, x + 65:x + 95] = sim.GLOW["fail"]                         # 红光晕只在字区下面三行里，90 px
        view = read(image)
        self.assertEqual(view.text, "fail")
        self.assertAlmostEqual(view.text_share["red"] * w * h, 90, delta=1)

    def test_fail_and_critical_split_by_how_much_white(self):
        """同样的红光晕：字少、只在正中（四个字母）是 FAIL，字宽到两翼（八个字母）是 CRITICAL。安卓实测 FAIL 白 0.06 以下、CRITICAL 0.12 以上。"""
        x, y, w, h = DEFAULTS["text"]
        for share, want in ((0.045, "fail"), (0.06, "fail"), (0.12, "crit"), (0.18, "crit")):
            image = scene()
            rows = 10 if want == "fail" else 6                                           # CRITICAL 的字更宽：同样多的白摊得更开
            n = int(round(share * w * h / rows))
            image[y + 6:y + 6 + rows, x + w // 2 - n // 2:x + w // 2 - n // 2 + n] = (255, 255, 255)
            image[y + 18:y + 24, x + 65:x + 95] = sim.GLOW["fail"]
            self.assertEqual(read(image).text, want, share)

    def test_critical_half_hidden_by_the_badge_is_still_critical(self):
        """12-09 晚：警示牌压在 CRITICAL 的右半边，剔掉之后白色只剩四个字母那么多——可它左边伸到了两翼，FAIL 伸不到。"""
        x, y, w, h = DEFAULTS["text"]
        image = scene()
        image[y + 6:y + 14, x + 30:x + 130] = (255, 255, 255)                            # 八个字母：两边都伸出正中那一段
        image[y + 18:y + 24, x + 30:x + 130] = sim.GLOW["fail"]
        self.assertEqual(read(image).text, "crit")
        view = read(self.paint_badge(image, x + 80))                                     # 警示牌盖住右半边
        self.assertIsNotNone(view.badge)
        self.assertLess(view.text_share["white"], DEFAULTS["text_short"])
        self.assertGreaterEqual(view.text_share["wing"], DEFAULTS["text_wing"])
        self.assertEqual(view.text, "crit")

    def test_critical_mostly_hidden_by_the_badge_is_not_fail(self):
        """警示牌压住 CRITICAL 的大半，两翼只剩一两个字母：不够宽、也不够白，认不成 CRITICAL，可也不是 FAIL——FAIL 的四个字母伸不到两翼。
        当成没有光晕的白字，交给游标去核（2026-12-27 安卓、12-16 PC 各这样错过；数字照安卓那一帧：白 0.070、两翼 0.0145、红 0.0097）。"""
        x, y, w, h = DEFAULTS["text"]
        area = w * h

        def look(wing):
            image = scene()
            side = int(round(w * (1.0 - DEFAULTS["text_core"]) / 2.0))
            image[y + 4:y + 24, x + side + 4:x + side + 4 + int(round((0.070 - wing) * area / 20))] = (255, 255, 255)      # 正中的白字
            image[y + 4:y + 24, x + 10:x + 10 + int(round(wing * area / 20))] = (255, 255, 255)                            # 左翼露出来的
            image[y + 25:y + 28, x + side + 4:x + side + 4 + int(round(0.0097 * area / 3))] = sim.GLOW["fail"]
            return read(image)
        half = look(0.0145)
        self.assertAlmostEqual(half.text_share["wing"], 0.0145, delta=0.005)
        self.assertLess(half.text_share["white"], DEFAULTS["text_short"])
        self.assertGreaterEqual(half.text_share["red"], DEFAULTS["text_fail_glow"])
        self.assertEqual(half.text, "miss")
        self.assertEqual(look(0.0).text, "fail")                                         # 同样多的白、同样的红，只在正中：是 FAIL

    def test_a_speck_of_red_and_white_is_not_a_text(self):
        x, y, w, h = DEFAULTS["text"]
        image = scene()
        image[y + 8:y + 14, x + 20:x + 35] = (255, 255, 255)                             # 白 90 px：不够一个字
        image[y + 16:y + 22, x + 20:x + 50] = sim.GLOW["fail"]
        self.assertIsNone(read(image).text)

    BADGE = (20, 45, 235)                                                                # 警示牌的深红（BGR）：色相 4、饱和度 233

    def paint_badge(self, image, left):
        """在字区下半截画一块警示牌：深红的底、白色的「!!!」、一圈浅色的边。"""
        x, y, w, h = DEFAULTS["text"]
        image[y + 18:y + 58, left - 4:left + 44] = (200, 235, 250)                        # 浅色的边
        image[y + 20:y + 56, left:left + 40] = self.BADGE
        image[y + 26:y + 46, left + 10:left + 30:6] = (255, 255, 255)                     # 三根白色的竖条
        return image

    def test_skill_badge_alone_is_not_a_text(self):
        x = DEFAULTS["text"][0]
        view = read(self.paint_badge(scene(), x + 90))
        self.assertIsNone(view.text)
        self.assertIsNotNone(view.badge)
        self.assertLessEqual(view.badge[0], x + 86)
        self.assertGreaterEqual(view.badge[1], x + 134)
        self.assertEqual(view.text_share["red"], 0.0)

    def test_skill_badge_next_to_a_text_does_not_change_it(self):
        x, y, w, h = DEFAULTS["text"]
        for kind in ("hit", "crit", "miss", "fail"):
            plain = read(scene(text=kind))
            self.assertEqual(plain.text, kind)
            self.assertIsNone(plain.badge)
            for left in (x + 2, x + w - 30, x + w - 8):                                   # 贴着字区左边、右边，以及只露出一小截
                self.assertEqual(read(self.paint_badge(scene(text=kind), left)).text, kind, (kind, left))

    def test_fail_glow_is_not_a_badge(self):
        self.assertIsNone(read(scene(text="fail")).badge)                                # FAIL 的红光晕不是深红

    def test_fading_badge_stays_masked_for_a_while(self):
        """警示牌消失时淡出几帧：红还在、不够深，单看这一帧像 FAIL。前几帧认到过它，就照旧把那几列剔掉。"""
        x, y, w, h = DEFAULTS["text"]
        image = scene()
        image[y + 20:y + 56, x + 60:x + 100] = (90, 90, 230)                             # 淡出中的红：饱和度 155
        image[y + 10:y + 16, x + 65:x + 95] = (255, 255, 255)
        self.assertEqual(read(image).text, "fail")
        self.assertIsNone(read(image).badge)
        held = read_frame(image, DEFAULTS, [u() for u in UNITS], hold=(x + 50, x + 110))
        self.assertIsNone(held.text)
        self.assertEqual(read_frame(scene(text="fail"), DEFAULTS, [u() for u in UNITS], hold=(x + 2, x + 30)).text, "fail")

    def test_badge_that_moved_away_is_not_masked_any_more(self):
        """12-10 第三章：警示牌 0.4 秒前待过的那几列还在照剔，可它已经跟着鱼标挪走了，剔掉的是「HIT」的光晕，HIT 被认成了 MISS。"""
        x, y, w, h = DEFAULTS["text"]
        image = scene(text="hit")
        self.assertEqual(read(image).text, "hit")
        held = (x + 40, x + 120)                                                         # 前几帧警示牌在这儿，正是现在 HIT 所在的列
        view = read_frame(image, DEFAULTS, [u() for u in UNITS], held)
        self.assertEqual(view.text, "hit")                                               # 那几列里一点红都没有：不剔

    def test_white_label_under_the_text_is_not_a_text(self):
        self.assertIsNone(self.paint_text(white=400, dy=DEFAULTS["text"][3]).text)       # 字区下面那行「xxxCM」

    def test_ink_hides_what_is_under_it(self):
        view = read(scene(cursor=640, blue=(700, 790), yellow=(790, 810), ink=(600, 680)))
        self.assertIn("ink", view.units)
        self.assertIsNone(view.cursor)
        self.near(view.blue, (700, 790))
        view = read(scene(cursor=530, blue=(600, 720), yellow=(760, 780), ink=(690, 750)))
        self.near(view.blue, (600, 690))                        # 只看得到墨团左边那截
        self.assertEqual(view.blue_clear, (True, False))
        self.assertEqual(view.unknown, [])

    def test_yellow_half_under_ink_keeps_its_clear_edge(self):
        """黄区右半截被墨盖着：读到的只是露出来的那截，但左边那一头是看得清的。"""
        view = read(scene(cursor=530, blue=(600, 700), yellow=(760, 790), ink=(776, 840)))
        self.assertIn("ink", view.units)
        self.assertEqual(view.yellow[0], 760)
        self.assertLess(view.yellow[1], 786)
        self.assertEqual((view.yellow_edges, view.yellow_clear), ((True, False), False))
        view = read(scene(cursor=530, blue=(600, 700), yellow=(760, 790), ink=(700, 774)))   # 换成左半截被盖
        self.assertEqual(view.yellow[1], 790)
        self.assertEqual(view.yellow_edges, (False, True))

    def test_yellow_nibbled_by_the_ink_fringe_is_still_read(self):
        """墨团的毛边啃掉黄区一部分：那几列黄的行不够整列（剩下的是墨的暗色），以前整个黄区读不到（12-10 样本 34 帧里 12 帧）。"""
        frame = scene(cursor=530, blue=(600, 700), yellow=(760, 768), ink=(772, 840))
        x0, y0, _, h = DEFAULTS["band"]
        frame[y0 + 12:y0 + h, 763:772] = (60, 60, 60)            # 毛边：黄区右边几列的下半截是暗的
        view = read(frame)
        self.assertEqual(view.yellow[0], 760)
        self.assertGreaterEqual(view.yellow[1], 767)
        self.assertEqual(view.yellow_edges, (True, False))
        plain = scene(cursor=530, blue=(600, 700), yellow=(760, 768))
        plain[y0 + 12:y0 + h, 763:772] = (60, 60, 60)            # 没有墨的时候，这样的残片不认
        self.assertIsNone(read(plain).yellow)

    def test_units_are_not_asked_before_the_bar_shows_up(self):
        """判定条还没出来（圆圈不在）：水面的浪花会被认成贝壳、墨。主循环这时不让单元认。"""
        frame = scene(cursor=530, blue=(600, 700), yellow=(760, 790), ink=(640, 700), ring=False)
        self.assertIn("ink", read(frame).units)                  # 单独调用时照旧认
        view = read_frame(frame, DEFAULTS, [u() for u in UNITS], need_ring=True)
        self.assertEqual(view.units, {})
        shown = scene(cursor=530, blue=(600, 700), yellow=(760, 790), ink=(640, 700))
        self.assertIn("ink", read_frame(shown, DEFAULTS, [u() for u in UNITS], need_ring=True).units)

    def test_lock(self):
        view = read(scene(gray=True))
        self.assertIn("lock", view.units)
        self.assertIsNone(view.blue)
        self.near(view.yellow, (760, 785))
        self.assertEqual(view.unknown, [])

    def test_lock_holds_until_the_blue_comes_back(self):
        """12-09 22:58：灰块被游标盖住一截、有一帧没认到，那一帧就拿记忆里的蓝区去点了灰块。认到过就一直算到蓝区读回来。"""
        units = [u() for u in UNITS]
        locked = scene(cursor=540.0, blue=(600, 700), yellow=(740, 765), gray=True)
        self.assertIn("lock", read_frame(locked, DEFAULTS, units).units)
        x0, y0, w, h = DEFAULTS["band"]
        dim = locked.copy()
        dim[y0:y0 + h, 600:700] = (60, 55, 50)                                           # 这一帧灰块暗得认不出来，蓝区也没有
        view = read_frame(dim, DEFAULTS, units)
        self.assertEqual(view.units.get("lock"), [])
        limits = Limits()
        units[1].rule(view.units["lock"], limits)
        self.assertFalse(limits.blue)
        back = read_frame(scene(cursor=540.0, blue=(600, 700), yellow=(740, 765)), DEFAULTS, units)   # 蓝区回来了：锁定结束
        self.assertNotIn("lock", back.units)
        self.assertNotIn("lock", read_frame(dim, DEFAULTS, units).units)

    def test_cursor_glow_on_the_gray_block_is_not_teeth(self):
        """游标的光晕压在锁定的灰块上是一片淡紫，正好落在「牙口压在蓝区上」那段颜色里。带锁定时牙口只认真红。"""
        violet = (200, 120, 150)                                                         # BGR：色相 131、饱和度 102、亮度 200
        x0, y0, w, h = DEFAULTS["band"]
        image = scene(cursor=540.0, blue=(600, 760), yellow=(770, 795), gray=True)
        image[y0:y0 + h, 640:668] = violet
        view = read(image)
        self.assertIn("lock", view.units)
        self.assertNotIn("teeth", view.units)
        image = scene(cursor=540.0, blue=(600, 760), yellow=(770, 795))                   # 没锁也一样：窄窄一片紫、没有一点粉红
        image[y0:y0 + h, 640:668] = violet
        view = read(image)
        self.assertNotIn("teeth", view.units)                                            # 不是牙口（12-10：回合开头游标的光晕被认成过）
        self.assertNotIn("shell", view.units)                                            # 也不是贝壳：贝壳是整块铺满的淡紫，宽 50 多像素

    def test_shells_are_blocked_but_do_not_change_k(self):
        """12-10 第三章：条上两三个淡紫色的扇贝，以前被当成牙口（只认到一个，还套了 k=0）。"""
        violet = (235, 160, 140)                                                         # BGR：色相 114、饱和度 103、亮度 235
        x0, y0, w, h = DEFAULTS["band"]
        image = scene(cursor=520.0, blue=(650, 760), yellow=(700, 716))
        for a in (560, 680, 758):
            image[y0:y0 + h, a:a + 54] = violet
        view = read(image)
        self.assertNotIn("teeth", view.units)
        self.assertEqual(len(view.units["shell"]), 3)
        self.assertEqual(view.unknown, [])
        limits = Limits()
        for unit in (u() for u in UNITS):
            if unit.name in view.units:
                unit.rule(view.units[unit.name], limits)
        self.assertEqual(len(limits.blocked), 3)
        self.assertIsNone(limits.k)                                                      # 不像牙口那样改 k
        self.near(view.blue, (650, 760))                                                 # 被贝壳隔开的蓝区接成一段
        self.assertEqual(view.blue_clear, (True, False))                                 # 右边挨着贝壳，不算看得清

    def test_ink_edges_are_fuzzy(self):
        """墨团的边是毛的：紧挨着它的蓝区残片，那条边读到的是墨的边。以前当成看得清的边，模型以为蓝区只剩十几像素。"""
        view = read(scene(cursor=520.0, blue=(616, 760), yellow=(790, 810), ink=(635, 705)))
        self.assertIn("ink", view.units)
        self.near(view.blue, (616, 760))
        view = read(scene(cursor=520.0, blue=(616, 700), yellow=(790, 810), ink=(635, 705)))   # 只剩墨团左边一小截
        self.assertEqual(view.blue_clear, (True, False))

    def test_teeth(self):
        view = read(scene(teeth=(700, 734)))
        self.near(view.units["teeth"][0], (700, 734))
        self.assertEqual(view.unknown, [])

    def paint_teeth(self, image, a, b, over_blue=False):
        """照安卓样本画一张牙口：半透明的嘴（压在条槽上暗红，压在蓝区上透成紫），两边白牙，中间一个黄色的数字；上颚那排白牙伸到条槽上方。"""
        x0, y0, w, h = DEFAULTS["band"]
        image[y0 + 3:y0 + h - 3, a:b] = (150, 90, 160) if over_blue else (60, 40, 150)
        image[y0 - 10:y0 - 2, a + 4:b - 4] = (255, 255, 255)
        image[y0 + 3:y0 + 12, a + 4:a + 14] = (255, 255, 255)
        image[y0 + 3:y0 + 12, b - 14:b - 4] = (255, 255, 255)
        mid = (a + b) // 2
        image[y0 + 8:y0 + 20, mid - 4:mid + 4] = (120, 230, 255)
        return image

    def test_real_teeth_on_the_bar(self):
        view = read(self.paint_teeth(scene(cursor=560.0, blue=(600, 700), yellow=(700, 725)), 760, 814))
        self.near(view.units["teeth"][0], (760, 814))                                    # 白牙和数字那几列不够红，照样接成一块
        self.assertEqual(view.unknown, [])
        self.near(view.blue, (600, 700))

    def test_teeth_over_blue_keeps_the_blue_whole(self):
        """牙口压在蓝区中间：透出蓝来是紫的。蓝区两半接成一段，牙口里的白不当游标。"""
        image = self.paint_teeth(scene(cursor=560.0, blue=(600, 780), yellow=(800, 825)), 660, 714, over_blue=True)
        x0, y0, w, h = DEFAULTS["band"]
        image[y0:y0 + h, 686:688] = (255, 255, 255)                                      # 牙口里一根通高的白（像游标）
        view = read(image)
        self.near(view.units["teeth"][0], (660, 714))
        self.near(view.blue, (600, 780))
        self.assertAlmostEqual(view.cursor, 560.0, delta=1.5)
        self.assertEqual(view.unknown, [])

    def test_narrow_red_is_not_teeth(self):
        image = scene(cursor=560.0, blue=(600, 700), yellow=(700, 725))
        x0, y0, w, h = DEFAULTS["band"]
        image[y0:y0 + h, 800:806] = (60, 40, 150)                                        # 龙卷时变红的条槽边框只有几列
        self.assertNotIn("teeth", read(image).units)

    def test_red_wash_without_white_teeth_is_not_teeth(self):
        """FAIL、点空之后的红屏与橙色飞线把条槽左端染成牙口的红，但没有白牙。以前认成牙口：套上 k=0，还把游标那几列挡掉。"""
        x0, y0, w, h = DEFAULTS["band"]
        image = scene(cursor=512.0, blue=(650, 760), yellow=(700, 716))
        image[y0:y0 + h, 520:556] = (60, 40, 150)
        view = read(image)
        self.assertNotIn("teeth", view.units)
        self.assertAlmostEqual(view.cursor, 512.0, delta=1.5)
        self.assertTrue(view.unknown)                                                    # 照旧按不明的列挡掉
        image[y0 - 10:y0 - 2, 524:552] = (255, 255, 255)                                 # 上方有一排白牙：是牙口
        self.assertIn("teeth", read(image).units)

    def test_narrow_yellow_has_its_own_min_width(self):
        """寒霜海峡带贝壳的鱼：黄区够亮的芯子只有 4 px，两头各有两三列暗一些的光晕。按 6 px 筛掉之后它成了不明的列、被当成禁点区。"""
        x0, y0, w, h = DEFAULTS["band"]
        image = scene(cursor=520.0, blue=(600, 700), yellow=(760, 764))
        image[y0:y0 + h, 757:760] = image[y0:y0 + h, 764:767] = (60, 140, 170)           # 光晕：同一个色相，亮度 170
        view = read(image)
        self.assertIsNone(view.yellow)
        self.assertEqual(len(view.unknown), 1)
        view = read_frame(image, dict(DEFAULTS, yellow_min=3), [u() for u in UNITS])
        self.assertEqual(view.yellow, (760, 764))
        self.assertTrue(view.yellow_clear)
        self.assertEqual(view.unknown, [])

    def test_ice_crystal(self):
        """冰冻：冰晶罩住游标。认成冰冻（不是牙口、贝壳、不明的列），那一段登记成挡住的，游标这一帧不算数。"""
        view = read(scene(cursor=600.0, blue=(650, 760), yellow=(700, 716), ice=(600.0, 3)))
        self.assertEqual(list(view.units), ["freeze"])
        a, b = view.units["freeze"][0]
        self.assertTrue(a <= 584 and b >= 611, (a, b))
        self.assertIsNone(view.cursor)
        self.assertEqual(view.unknown, [])
        self.near(view.blue, (650, 760))
        view = read(scene(cursor=600.0, blue=(560, 700), yellow=(720, 736), ice=(600.0, 2)))   # 压在蓝区上：蓝区两半接成一段
        self.assertIn("freeze", view.units)
        self.near(view.blue, (560, 700))

    def test_crystal_shrinks_at_one_and_lingers_at_zero(self):
        """点到只剩「1」冰晶变小、矮到伸不出条槽，光靠尖顶认不到（2026-12-16 PC 实跑：点了一下就认不到，三条冰冻鱼全跑了）。
        认到过大冰晶就记下它在哪，之后在原地看（只数颜色）：窄窄一竖的红边是「1」，还冻着；一圈宽的是「0」，连着两帧都是它才算解开。"""
        units = [u() for u in UNITS]
        ice = next(u for u in units if u.name == "freeze")
        big = read_frame(scene(cursor=600.0, blue=(650, 760), yellow=(700, 716), ice=(600.0, 2)), DEFAULTS, units)
        self.assertIn("freeze", big.units)
        self.assertEqual(ice.kind, "big")
        one = scene(cursor=600.0, blue=(650, 760), yellow=(700, 716), ice=(600.0, 1))
        view = read_frame(one, DEFAULTS, units)
        self.assertIn("freeze", view.units)
        self.assertEqual(ice.kind, "one")
        self.assertIsNone(view.cursor)
        self.assertEqual(view.unknown, [])
        self.assertNotIn("freeze", read(one).units)                                      # 没见过大冰晶、不知道它在哪的，不认
        zero = scene(cursor=640.0, blue=(650, 760), yellow=(700, 716), ice=(600.0, 0))    # 解开了，游标已经走开
        view = read_frame(zero, DEFAULTS, units)
        self.assertIn("freeze", view.units)                                              # 头一眼像「0」：先不放手
        self.assertEqual(ice.kind, "zero")                                               # ……也不点
        view = read_frame(zero, DEFAULTS, units)
        self.assertNotIn("freeze", view.units)                                           # 连着第二帧还是：解开了
        self.assertAlmostEqual(view.cursor, 640.0, delta=1.5)
        self.assertNotIn("freeze", read_frame(one, DEFAULTS, units).units)               # 位置随即忘了

    def test_crystal_place_is_kept_while_the_new_digit_is_pale(self):
        """「1」刚画出来的那几帧发白、没有红边，大的小的都认不到（2026-12-18 安卓实跑：连着 4 帧；那时按「3 帧认不到就忘」，位置丢了，
        之后的「1」没人认，白冻了 2.25 秒）。位置按时间记：认不出的时候还当它冻着、占着那一段，正中那道白不当游标。"""
        units = [u() for u in UNITS]
        ice = next(u for u in units if u.name == "freeze")
        at = 3.0
        read_frame(scene(cursor=600.0, blue=(650, 760), yellow=(700, 716), ice=(600.0, 2)), DEFAULTS, units, at=at)
        pale = scene(cursor=600.0, blue=(650, 760), yellow=(700, 716), ice=(600.0, 1, "pale"))
        self.assertAlmostEqual(read(pale).cursor, 600.0, delta=1.5)                      # 不知道那儿有冰晶的话，这道白会被读成游标
        for _ in range(2 * DEFAULTS["freeze_blink"]):
            at += 0.02
            view = read_frame(pale, DEFAULTS, units, at=at)
            self.assertIn("freeze", view.units)
            self.assertEqual(ice.kind, "gap")
            self.assertTrue(ice.shrunk())                                                # 见过大冰晶、现在认不出：只差最后一下
            self.assertIsNone(view.cursor)
            self.assertEqual(view.unknown, [])
        view = read_frame(scene(cursor=600.0, blue=(650, 760), yellow=(700, 716), ice=(600.0, 1)), DEFAULTS, units, at=at + 0.02)
        self.assertIn("freeze", view.units)
        self.assertEqual(ice.kind, "one")

    def ice_scene(self, stage, number=3, **more):
        return scene(**{"cursor": 600.0, "blue": (570, 740), "yellow": (700, 716), "ice": (600.0, number, stage), **more})

    def test_swirl_is_seen_before_the_crystal(self):
        """冻住后先是游标停着转圈，半秒后才是大冰晶（2026-12-26 安卓整段录像）。转圈的头一帧就认；之后的白团、白色结晶认不出，占着位置接着等。"""
        units = [u() for u in UNITS]
        ice = next(u for u in units if u.name == "freeze")
        seen = []
        for i, stage in enumerate(("still", "swirl", "swirl", "ball", "white", "")):
            view = read_frame(self.ice_scene(stage), DEFAULTS, units, at=1.0 + 0.05 * i)
            seen.append(ice.kind if "freeze" in view.units else None)
            if i == 0:
                self.assertAlmostEqual(view.cursor, 600.0, delta=1.5)                    # 只是停着：还看不出是冰冻
            else:
                self.assertIsNone(view.cursor)
                self.assertFalse(ice.shrunk())                                           # 冰晶还没长出来，认不出也不是「1」
        self.assertEqual(seen, [None, "swirl", "swirl", "gap", "gap", "big"])

    def test_swirl_needs_a_cursor_that_stands_still(self):
        units = [u() for u in UNITS]
        for i, x in enumerate((585.0, 590.0, 595.0, 600.0)):
            view = read_frame(self.ice_scene("swirl", cursor=x), DEFAULTS, units, at=1.0 + 0.025 * i)
            self.assertNotIn("freeze", view.units)
        self.assertIn("freeze", read_frame(self.ice_scene("swirl"), DEFAULTS, units, at=1.1).units)
        # 只有一侧亮的不是：游标贴着一片亮的东西
        x0, y0, w, h = DEFAULTS["band"]
        half = self.ice_scene("swirl")
        half[y0:y0 + h, 604:622] = scene(blue=(570, 740), yellow=(700, 716))[y0:y0 + h, 604:622]
        units = [u() for u in UNITS]
        for i in range(3):
            self.assertNotIn("freeze", read_frame(half, DEFAULTS, units, at=1.0 + 0.025 * i).units)

    def test_pale_crystal_is_seen_where_the_main_loop_just_struck(self):
        """主循环碰巧先点在冰上：动画跳到大冰晶「2」，数字还发白、没有红边。刚在那儿出过手才认，别的时候、别的地方都不认。"""
        pale = self.ice_scene("pale", 2)
        for struck, known in ((None, False), ((1.0, 600.0, 612.0), True), ((1.0, 580.0, 602.0), True), ((1.0, 700.0, 720.0), False),
                              ((0.3, 600.0, 612.0), False), ((1.0, None, 612.0), False)):
            units = [u() for u in UNITS]
            ice = next(u for u in units if u.name == "freeze")
            read_frame(self.ice_scene("still"), DEFAULTS, units, at=0.98)
            if struck:
                ice.struck(*struck)
            view = read_frame(pale, DEFAULTS, units, at=1.21)
            self.assertEqual("freeze" in view.units, known, struck)
            if known:
                self.assertEqual(ice.kind, "pale")
                self.assertIsNone(view.cursor)

    def test_crystal_place_is_dropped_when_nothing_comes_back(self):
        """认不出的状态最多等 freeze_keep 秒：到时候还没再认到冰晶，就当它没了，放手。没给时刻的（单张认图）按帧数 freeze_blink 算。"""
        big = scene(cursor=600.0, blue=(650, 760), yellow=(700, 716), ice=(600.0, 2))
        one = scene(cursor=600.0, blue=(650, 760), yellow=(700, 716), ice=(600.0, 1))
        gone = scene(cursor=660.0, blue=(650, 760), yellow=(700, 716))                   # 冰晶没了，游标在别处
        units, keep = [u() for u in UNITS], DEFAULTS["freeze_keep"]
        read_frame(big, DEFAULTS, units, at=1.0)
        self.assertIn("freeze", read_frame(gone, DEFAULTS, units, at=1.0 + keep - 0.05).units)
        view = read_frame(gone, DEFAULTS, units, at=1.0 + keep + 0.05)
        self.assertNotIn("freeze", view.units)
        self.assertAlmostEqual(view.cursor, 660.0, delta=1.5)
        self.assertNotIn("freeze", read_frame(one, DEFAULTS, units, at=2.0).units)
        units = [u() for u in UNITS]
        read_frame(big, DEFAULTS, units)
        for _ in range(DEFAULTS["freeze_blink"]):
            self.assertIn("freeze", read_frame(gone, DEFAULTS, units).units)
        self.assertNotIn("freeze", read_frame(gone, DEFAULTS, units).units)

    def test_teeth_with_its_digit_is_not_a_crystal(self):
        view = read(self.paint_teeth(scene(cursor=560.0, blue=(600, 700), yellow=(700, 725)), 760, 814))
        self.assertIn("teeth", view.units)
        self.assertNotIn("freeze", view.units)

    def test_a_white_line_elsewhere_is_not_the_cursor_while_frozen(self):
        """冻住的游标在冰晶里、读不到；这时别处读到的一根白线（实机上是黄区边上那列高光）不是游标，不拿来修模型。"""
        x0, y0, w, h = DEFAULTS["band"]
        image = scene(cursor=600.0, blue=(650, 760), yellow=(700, 716), ice=(600.0, 3))
        image[y0:y0 + h, 699:700] = (255, 255, 255)
        view = read(image)
        self.assertIn("freeze", view.units)
        self.assertIsNone(view.cursor)

    def test_a_cursor_walking_elsewhere_means_the_ice_is_gone(self):
        """解冻后冰晶上的数字还留两三帧。这时别处读到一根游标、而且比上一帧挪了位置：已经解开了，这一帧不算冰冻，游标照常拿来量。
        不动的那种（黄区边上的高光）不算。"""
        x0, y0, w, h = DEFAULTS["band"]

        def walk(places, number=2, done=0):
            """冰晶在 600，别处那根白线先后在 places；每一帧还当不当它冻着。"""
            units, out = [u() for u in UNITS], []
            read_frame(scene(cursor=600.0, blue=(650, 760), yellow=(700, 716), ice=(600.0, 2)), DEFAULTS, units)
            next(u for u in units if u.name == "freeze").done = done
            for x in places:
                image = scene(cursor=600.0, blue=(650, 760), yellow=(700, 716), ice=(600.0, number))
                image[y0:y0 + h, x:x + 2] = (255, 255, 255)
                view = read_frame(image, DEFAULTS, units)
                self.assertEqual(view.cursor is None, "freeze" in view.units)
                out.append("freeze" in view.units)
            return out

        self.assertEqual(walk([630, 630, 630]), [True] * 3)              # 没动：不是游标
        self.assertEqual(walk([630, 636, 642]), [True, True, False])     # 连着两次朝同一头挪：在走，解开了
        self.assertEqual(walk([630, 636], done=3), [True, False])        # 已经点够 3 下：挪一次就算
        # 2026-12-26 安卓第 65 竿：还是「1」，黄区左右两边的高光轮流被读成游标、差 9 px，那时就放了手，挨了一个 FAIL
        self.assertEqual(walk([716, 716, 698, 716, 698], number=1, done=2), [True] * 5)

    def test_lock_loosens_the_margin(self):
        from fishing.fishing_operator import Look, Lock
        unit, limits = Lock(), Limits()
        state = unit.sense(Look(scene(gray=True), dict(DEFAULTS)))
        unit.rule(state, limits)
        self.assertEqual((limits.blue, limits.margin), (False, DEFAULTS["lock_margin"]))
        self.assertEqual(limits.squeeze, DEFAULTS["lock_squeeze"])
        unit, limits = Lock(), Limits()
        unit.rule(unit.sense(Look(scene(gray=True), dict(DEFAULTS, lock_margin=None))), limits)
        self.assertIsNone(limits.margin)

    def test_teeth_k_can_be_left_alone(self):
        from fishing.fishing_operator import Look, Teeth
        cfg = dict(DEFAULTS, teeth_k=None)
        unit, limits = Teeth(), Limits()
        state = unit.sense(Look(scene(teeth=(700, 734)), cfg))
        unit.rule(state, limits)
        self.assertIsNone(limits.k)
        self.assertEqual(len(limits.blocked), 1)

    RED_CURSOR = (106, 97, 235)                                                         # 偏粉的红（BGR）：色相 178、饱和度 150、亮度 235

    def recolor_cursor(self, image, x):
        """把 x 处那根白游标改成红的（条槽边框变红时的样子）。"""
        x0, y0, w, h = DEFAULTS["band"]
        patch = image[y0:y0 + h, x - 3:x + 4]
        patch[(patch > 200).all(axis=2)] = self.RED_CURSOR
        return image

    def test_red_cursor_is_read_when_there_is_no_white_one(self):
        image = self.recolor_cursor(scene(cursor=560.0, blue=(600, 700), yellow=(740, 765)), 560)
        view = read(image)
        self.assertAlmostEqual(view.cursor, 560.0, delta=1.5)
        self.near(view.blue, (600, 700))

    def test_white_cursor_wins_over_a_red_line(self):
        image = scene(cursor=560.0, blue=(600, 700), yellow=(740, 765))
        x0, y0, w, h = DEFAULTS["band"]
        image[y0:y0 + h, 780:782] = self.RED_CURSOR
        self.assertAlmostEqual(read(image).cursor, 560.0, delta=1.5)

    def test_red_bar_border_is_not_a_cursor(self):
        image = self.recolor_cursor(scene(cursor=560.0, blue=(600, 700), yellow=(740, 765)), 560)
        x0, y0, w, h = DEFAULTS["band"]
        image[y0:y0 + h, 556:565] = image[y0 + 2, 540]                                   # 把游标抹掉
        image[y0:y0 + h, DEFAULTS["turn"][1] + 14:DEFAULTS["turn"][1] + 17] = self.RED_CURSOR   # 条槽右头变红的竖边，在折返范围外面
        self.assertIsNone(read(image).cursor)

    def test_zone_edge_next_to_something_unknown_is_not_clear(self):
        """龙卷图标之类不认得的东西压在黄区边上：读到的这条边不一定是真的，不拿它判色区换没换位置。"""
        plain = read(scene(cursor=540.0, blue=(600, 700), yellow=(740, 765)))
        self.assertTrue(plain.yellow_clear)
        view = read(scene(cursor=540.0, blue=(600, 700), yellow=(740, 765), odd=(765, 790)))
        self.assertTrue(view.unknown)
        self.assertFalse(view.yellow_clear)
        self.assertEqual(view.blue_clear, (True, True))

    def test_blue_edge_stuck_at_yellow_is_not_clear(self):
        """12-09 夜：蓝区的边收到黄区底下，读数停在黄区边上（差两三列）。以前只查紧挨着的一两列，漏了，当成了看得清的边。"""
        view = read(scene(cursor=540.0, blue=(600, 737), yellow=(740, 765)))            # 蓝区右边离黄区 3 px
        self.assertEqual(view.blue_clear, (True, False))
        view = read(scene(cursor=540.0, blue=(600, 728), yellow=(740, 765)))            # 离开 12 px：看得清
        self.assertEqual(view.blue_clear, (True, True))

    def test_tornado(self):
        view = read(scene(cursor=560.0, blue=(600, 700), yellow=(740, 765), tornado=True))
        self.assertIn("tornado", view.units)
        self.near(view.units["tornado"][0], (560 - sim.SWIRL_HALF, 560 + sim.SWIRL_HALF + 1), tol=3)
        self.assertAlmostEqual(view.cursor, 560.0, delta=2.0)                           # 红线读不到：拿旋涡正中当游标
        self.assertTrue(view.coarse)
        self.near(view.blue, (600, 700))
        self.assertEqual(view.blue_clear, (True, True))                                 # 旋涡离蓝区还远
        self.assertEqual(view.unknown, [])

    def test_tornado_over_the_zones(self):
        view = read(scene(cursor=590.0, blue=(600, 700), yellow=(740, 765), tornado=True))   # 旋涡盖住蓝区左边那一截
        self.assertEqual(view.blue_clear, (False, True))
        view = read(scene(cursor=650.0, blue=(600, 700), yellow=(740, 765), tornado=True))   # 旋涡在蓝区中间：两截接成一段
        self.near(view.blue, (600, 700))
        self.assertEqual(view.blue_clear, (True, True))
        view = read(scene(cursor=750.0, blue=(600, 700), yellow=(740, 765), tornado=True))   # 旋涡盖住整个黄区
        self.assertAlmostEqual(view.cursor, 750.0, delta=2.0)
        self.near(view.blue, (600, 700))

    def test_swirl_half_under_the_teeth_does_not_place_the_cursor(self):
        """旋涡有一头钻到牙口底下：露出来的那截的正中不是游标。这一帧当游标没读到，由模型往前推。"""
        view = read(scene(cursor=640.0, blue=(500, 560), yellow=(760, 785), teeth=(650, 700), tornado=True))
        self.assertIn("tornado", view.units)
        self.assertIn("teeth", view.units)
        self.assertIsNone(view.cursor)
        view = read(scene(cursor=560.0, blue=(500, 520), yellow=(760, 785), teeth=(650, 700), tornado=True))   # 离牙口还远：照旧
        self.assertAlmostEqual(view.cursor, 560.0, delta=2.0)

    def test_red_line_at_the_rim_of_the_swirl_is_not_the_cursor(self):
        image = scene(cursor=560.0, blue=(600, 700), yellow=(740, 765), tornado=True)
        x0, y0, w, h = DEFAULTS["band"]
        image[y0:y0 + h, 584:586] = self.RED_CURSOR                                       # 旋涡右沿上一根通高的红线
        view = read(image)
        self.assertAlmostEqual(view.cursor, 560.0, delta=3.0)
        self.assertTrue(view.coarse)

    def test_white_blob_without_the_red_border_is_not_a_tornado(self):
        image = scene(cursor=560.0, blue=(600, 700), yellow=(740, 765), tornado=True)
        x0, y0, w, h = DEFAULTS["band"]
        image[y0 - 8:y0 - 1, x0:x0 + w] = 0                                              # 边框不红：白牙、特效也会有一片白
        self.assertNotIn("tornado", read(image).units)

    def test_red_border_before_the_swirl_shows_up(self):
        image = scene(cursor=560.0, blue=(600, 700), yellow=(740, 765))
        x0, y0, w, h = DEFAULTS["band"]
        image[y0 - 5:y0 - 3, x0 + 8:x0 + w - 8] = sim.BORDER_RED                          # 边框红了，旋涡还没出来
        view = read(image)
        self.assertEqual(view.units.get("tornado"), [])
        self.assertAlmostEqual(view.cursor, 560.0, delta=1.5)
        self.assertFalse(view.coarse)

    def test_the_border_may_be_vivid_or_pale_red(self):
        """边框的红，第一片海域浓、天空岛淡（底下透着浅蓝的水面）：都得认得。平时那几行是浅蓝白的，不算红。"""
        x0, y0, w, h = DEFAULTS["band"]
        for color, seen in ((sim.BORDER_VIVID, True), (sim.BORDER_RED, True), ((223, 200, 175), False), ((225, 110, 60), False)):
            image = scene(cursor=560.0, blue=(600, 700), yellow=(740, 765))
            image[y0 - 5:y0 - 3, x0 + 8:x0 + w - 8] = color
            self.assertEqual("tornado" in read(image).units, seen, color)

    def smear(self, image, a, b, share):
        """墨遮住 a–b 这几列下面的 share 那么多行。"""
        x0, y0, w, h = DEFAULTS["band"]
        image[y0 + int(round(h * (1.0 - share))):y0 + h, a:b] = sim.INK
        return image

    def test_an_edge_cut_by_half_covering_ink_is_not_clear(self):
        """墨团斜着盖住蓝区的下半截：剩下的蓝不够行数，蓝区在那儿断掉，离墨团正中还有四十来列。断口不是它真的边（2026-12-29 弗拉维亚）。"""
        image = self.smear(scene(cursor=520.0, blue=(560, 760), yellow=(790, 810), ink=(660, 700)), 616, 660, 0.85)
        view = read(image)
        self.near(view.blue, (560, 760), tol=3)                                          # 半遮着的那几列算挡住的：两截接成一段
        image = self.smear(scene(cursor=520.0, blue=(560, 700), yellow=(790, 810), ink=(660, 720)), 616, 660, 0.85)
        view = read(image)
        self.near(view.blue, (560, 616), tol=3)
        self.assertEqual(view.blue_clear, (True, False))
        self.assertEqual(view.unknown, [])                                               # 也不当成认不得的东西：墨不挡点击

    def test_an_edge_cut_by_ink_that_is_fading_is_not_clear(self):
        """墨团化开的那几帧已经不够黑、认不出是墨，底下的蓝却还是暗的：刚散掉这一阵，边外面不是条槽底色的不算看得清。"""
        x0, y0, w, h = DEFAULTS["band"]
        units, cfg = [u() for u in UNITS], dict(DEFAULTS)
        look = lambda image, at: read_frame(image, cfg, units, at=at)
        look(scene(cursor=520.0, blue=(560, 700), yellow=(790, 810), ink=(630, 720)), 1.0)
        fading = scene(cursor=520.0, blue=(560, 700), yellow=(790, 810))
        fading[y0:y0 + h, 630:700] = (150, 105, 45)                                      # 化到一半：暗暗的蓝，离底色还不算远
        self.assertEqual(look(fading, 1.1).blue_clear, (True, False))
        self.assertEqual(look(scene(cursor=520.0, blue=(560, 700), yellow=(790, 810)), 1.2).blue_clear, (True, True))    # 全散了，露出来的是真的边
        self.assertEqual(look(fading, 2.0).blue_clear, (True, True))                     # 早就没有墨了：照旧，只看旁边有没有挡着的
        for unit in units:
            unit.reset()
        self.assertEqual(look(fading, 1.1).blue_clear, (True, True))                     # 换了一条鱼，上一条的墨不算
        look(scene(cursor=520.0, blue=(560, 640), yellow=(755, 785), ink=(700, 770)), 5.0)
        fading = scene(cursor=520.0, blue=(560, 640), yellow=(755, 785))
        fading[y0:y0 + h, 771:785] = (72, 112, 98)                                       # 黄区也一样：化到一半是暗暗的黄
        view = look(fading, 5.1)
        self.near(view.yellow, (755, 771))
        self.assertEqual((view.yellow_edges, view.yellow_clear), ((True, False), False))

    def test_a_yellow_edge_cut_by_ink_is_not_clear(self):
        """黄区也一样；它挨着蓝区的那一头，外面是蓝的，不算脏。"""
        image = self.smear(scene(cursor=520.0, blue=(640, 730), yellow=(730, 760), ink=(790, 840)), 748, 790, 0.6)
        view = read(image)
        self.near(view.yellow, (730, 748), tol=3)
        self.assertEqual((view.yellow_edges, view.yellow_clear), ((True, False), False))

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

    def test_locked_narrow_yellow_is_aimed_at_its_middle(self):
        """12-10 第三章：墨迹＋锁定的鱼黄区只有 7–8 px，锁定时倍数放宽到 1 也留不出，整段锁定一下不点、全跑了。
        只剩黄区可打时改瞄它的正中：半宽够得上「预计偏差 × squeeze」才点。"""
        rnd, t = model(blue=None, yellow=(770.0, 778.0), frames=6)
        loose = rnd.choose(t, 0.1, 0.01, Limits(blue=False, margin=1.0), 1.0, 1.0)
        self.assertEqual((loose.zone, loose.miss_yellow), (None, "no_margin"))        # 光放宽到 1 倍：留不出
        tight = rnd.choose(t, 0.1, 0.01, Limits(blue=False, margin=1.0, squeeze=0.5), 1.0, 1.0)
        self.assertEqual((tight.zone, tight.why, tight.squeezed), ("yellow", "only_yellow", True))
        self.assertAlmostEqual(tight.x, 773.5, delta=1.0)
        self.assertTrue(0.5 <= tight.margin_y < 1.0)                                  # 留痕里记的是半宽折成的倍数
        self.assertAlmostEqual(tight.margin_yellow, 4.0)
        shaky = rnd.choose(t, 0.1, 0.06, Limits(blue=False, margin=1.0, squeeze=0.5), 1.0, 1.0)
        self.assertEqual((shaky.zone, shaky.miss_yellow, shaky.squeezed), (None, "no_margin", False))   # 抖动大：照旧不点
        unlocked = rnd.choose(t, 0.1, 0.01, Limits(margin=1.0, squeeze=0.5), 1.0, 1.0)
        self.assertFalse(unlocked.squeezed)                                           # 蓝区没锁着就不硬点
        wide, t = model(blue=None, yellow=(770.0, 800.0), frames=6)
        plenty = wide.choose(t, 0.1, 0.01, Limits(blue=False, margin=1.0, squeeze=0.5), 1.0, 1.0)
        self.assertEqual((plenty.zone, plenty.squeezed, plenty.margin_y), ("yellow", False, 1.0))   # 留得出余量的照旧

    def test_lone_narrow_yellow_is_aimed_at_its_middle_only_when_it_comes_first(self):
        """12-10 夜地图 3：黄区多是 7–8 px，孤立在蓝区外的两头都留不出余量、一律不打，只靠蓝区打不完（16 条跑了 9 条）。
        yellow_squeeze：这种黄区改瞄正中。有两三成会点空，所以只在它比蓝区先到时打，不为它放过眼前的蓝区。"""
        early, t = model(yellow=(610.0, 618.0))                  # 黄区在蓝区左边，游标先到它
        plain = pick(early, t)
        self.assertEqual((plain.zone, plain.why, plain.miss_yellow), ("blue", "only_blue", "no_margin"))
        bold = pick(early, t, limits=Limits(squeeze_yellow=0.5))
        self.assertEqual((bold.zone, bold.why, bold.squeezed, bold.tier), ("yellow", "yellow_first", True, "narrow"))
        self.assertAlmostEqual(bold.x, 613.5, delta=1.0)
        self.assertLess(bold.t, bold.t_blue)
        shaky = pick(early, t, limits=Limits(squeeze_yellow=0.5), spread=0.06)   # 抖动大，半宽够不上：照旧只打蓝区
        self.assertEqual((shaky.zone, shaky.squeezed), ("blue", False))
        late, t = model(yellow=(790.0, 798.0))                   # 黄区在蓝区右边，蓝区先到
        out = pick(late, t, limits=Limits(squeeze_yellow=0.5))
        self.assertEqual((out.zone, out.why, out.squeezed), ("blue", "not_worth", True))
        self.assertIsNotNone(out.t_yellow)                       # 留痕里看得出：黄区够得着，是没为它等
        wide, t = model(yellow=(600.0, 632.0))                   # 留得出余量的黄区照旧，不算硬点
        out = pick(wide, t, limits=Limits(squeeze_yellow=0.5))
        self.assertEqual((out.squeezed, out.tier), (False, "wide"))

    def test_yellow_can_count_wider_than_it_reads(self):
        """yellow_halo：黄区的判定范围比读到的每头宽出几个像素（实机留痕：停在读到的范围外 4 px 以内几乎全出 CRITICAL）。
        4 px 的黄区按读到的算，连瞄正中的门槛都够不上；算上宽出来的就够得上。默认 0，不算。"""
        thin, t = model(yellow=(612.0, 616.0))
        plain = pick(thin, t, limits=Limits(squeeze_yellow=0.6))
        self.assertEqual((plain.zone, plain.miss_yellow), ("blue", "no_margin"))
        thin.cfg["yellow_halo"] = 4
        bold = pick(thin, t, limits=Limits(squeeze_yellow=0.6))
        self.assertEqual((bold.zone, bold.why, bold.squeezed, bold.tier), ("yellow", "yellow_first", True, "narrow"))
        self.assertAlmostEqual(bold.x, 613.5, delta=1.0)             # 瞄的还是读到的那几列的正中
        self.assertAlmostEqual(bold.margin_yellow, 6.0)              # 半宽按宽出来的范围算：2 + 4
        self.assertEqual(pick(thin, t).zone, "blue")                 # 没开瞄正中的那一档：照旧不打
        mid, t = model(yellow=(606.0, 620.0))                        # 14 px：按读到的算留不出两头的余量，算上宽出来的留得出
        self.assertEqual(pick(mid, t).miss_yellow, "no_margin")
        mid.cfg["yellow_halo"] = 4
        out = pick(mid, t)
        self.assertEqual((out.zone, out.tier, out.squeezed), ("yellow", "wide", False))
        self.assertTrue(606.0 - 4 + out.margin_yellow <= out.x <= 620.0 + 4 - out.margin_yellow)

    def test_wide_yellow_is_aimed_deeper(self):
        """黄区宽得有富余就别贴着最靠前的边打：往里多瞄，但不越过正中；窄的黄区本来就瞄着正中，不受影响。"""
        def aim(yellow, deep, limits=None):
            rnd, t = model(yellow=yellow)
            rnd.cfg.update(yellow_halo=4, yellow_deep=deep)
            return pick(rnd, t, limits=limits or Limits(margin_yellow=1.2), spread=0.005)
        near, deep = aim((612.0, 644.0), None), aim((612.0, 644.0), 2.0)
        self.assertEqual((near.zone, near.tier, deep.zone, deep.tier), ("yellow", "wide", "yellow", "wide"))
        self.assertAlmostEqual(deep.margin_yellow / near.margin_yellow, 2.0 / 1.2, delta=0.05)     # 余量从 1.2 倍留到 2 倍
        self.assertAlmostEqual(deep.x - near.x, deep.margin_yellow - near.margin_yellow, delta=1.0)
        slim = aim((612.0, 620.0), 9.0)                              # 要留的比半宽还多：瞄正中为止
        self.assertEqual((slim.zone, slim.tier), ("yellow", "wide"))
        self.assertAlmostEqual(slim.x, 616.0, delta=1.5)
        locked = aim((612.0, 644.0), 2.0, Limits(blue=False, margin=1.0))                         # 锁定时余量放宽到 1 倍，也照样往里瞄
        self.assertAlmostEqual(locked.margin_yellow, deep.margin_yellow, delta=0.3)
        half = aim((612.0, 644.0), 2.0, Limits(margin_yellow=1.2, outer=0.5))                     # 外沿只算一半：再往里 2 px
        self.assertAlmostEqual(half.x - deep.x, 2.0, delta=1.0)

    def test_narrow_yellow_that_comes_later_can_be_waited_for(self):
        """squeeze_wait：落点够准的端，瞄正中的黄区比蓝区晚到时也按 k 个回合周期算值不值得等，和宽档一样。"""
        late, t = model(yellow=(790.0, 798.0))                   # 黄区在蓝区右边，蓝区先到
        self.assertEqual(pick(late, t, limits=Limits(squeeze_yellow=0.5)).zone, "blue")      # 默认不等
        late.cfg = {**late.cfg, "squeeze_wait": True}
        out = pick(late, t, limits=Limits(squeeze_yellow=0.5))
        self.assertEqual((out.zone, out.why, out.squeezed, out.tier), ("yellow", "worth", True, "narrow"))
        self.assertAlmostEqual(out.x, 793.5, delta=1.0)
        far = pick(late, t, limits=Limits(squeeze_yellow=0.5), cycle=0.1)    # 晚得超过 k 个回合周期：照旧打蓝区
        self.assertEqual((far.zone, far.why), ("blue", "not_worth"))

    def test_yellow_falls_into_one_of_three_tiers(self):
        """用户 12-10 夜：按黄区宽窄定三档、各用各的参数，冒险的打法封在窄的两档里。宽窄是拿半宽和预计偏差比。"""
        rnd, t = model(yellow=(610.0, 618.0))                    # 8 px，孤立在蓝区左边；预计偏差约 4.9 px，半宽是它的 0.8 倍
        tiers = {name: pick(rnd, t, limits=limits).tier for name, limits in (
            ("都不开", Limits()),
            ("窄档够得上", Limits(squeeze_yellow=0.6, squeeze_thin=0.3)),
            ("窄档够不上、细档够得上", Limits(squeeze_yellow=0.9, squeeze_thin=0.5)),
            ("两档都够不上", Limits(squeeze_yellow=0.95, squeeze_thin=0.9)),
            ("只开细档", Limits(squeeze_thin=0.5)))}
        self.assertEqual(tiers, {"都不开": None, "窄档够得上": "narrow", "窄档够不上、细档够得上": "thin", "两档都够不上": None, "只开细档": "thin"})
        inside, t = model(yellow=(690.0, 698.0))                 # 在蓝区里面的黄区：两头偏出去都是 HIT，不分档
        out = pick(inside, t, limits=Limits(squeeze_yellow=0.6, squeeze_thin=0.3))
        self.assertEqual((out.zone, out.backed, out.squeezed, out.tier), ("yellow", True, False, None))

    def test_ink_over_a_zone_does_not_forbid_the_tap(self):
        """墨只挡视线、不挡点击（用户 12-10）：墨不进禁点区；黄区看清过之后被墨盖住，照样瞄它。"""
        from fishing.fishing_operator import Ink
        limits = Limits()
        Ink().rule([(760, 810)], limits)
        self.assertEqual(limits.blocked, [])
        rnd, t = model()                                         # 黄区 770–802 看清过
        for i in range(1, 4):                                    # 之后墨团盖住黄区那一带：黄区、游标都读不到
            hidden = View(ring=True, units={"ink": [(750, 830)]})
            hidden.blue, hidden.blue_clear = (640.0, 760.0 - 40.0 * (t + 0.02 * i)), (True, False)
            rnd.add(hidden, t + 0.02 * i)
        out = pick(rnd, t + 0.06, limits=limits)
        self.assertIsNotNone(out.t_yellow)
        self.assertAlmostEqual(rnd.yellow[0], 770.0)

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

    def test_narrow_yellow_inside_blue_is_aimed_at_its_middle(self):
        """12-09 夜用户：「蓝区黄区离游标都很近，但点了蓝区」。黄区窄得留不出余量，但它两头外面都是蓝区，偏出去也只是 HIT、不会点空。"""
        rnd, now = model(blue=(600.0, 760.0), rates=(40.0, 40.0), yellow=(660.0, 674.0))
        out = pick(rnd, now)
        self.assertEqual((out.zone, out.backed), ("yellow", True))
        self.assertAlmostEqual(out.x, 667.0, delta=2.0)
        self.assertIn(out.why, ("worth", "yellow_first"))

    def test_edge_under_the_yellow_is_placed_by_this_fish_start_width(self):
        """同一条鱼每回合蓝区起始一样宽（安卓实测 188／204／220 三档）。右边从回合开头就钻在黄区底下、一直没看清：
        拿起始宽度和左边倒推中点，就知道它真实在哪、会不会从黄区另一头钻出来。"""
        cfg = dict(DEFAULTS)
        carry = Carry(cfg)
        carry.widths, carry.speed, carry.speeds = [180.0], 200.0, [200.0, 200.0]
        rnd, t = model(x0=DEFAULTS["turn"][0] + 2.0, blue=(600.0, 700.0), rates=(40.0, 0.0), yellow=(702.0, 790.0),
                       clear=(True, False), carry=carry)
        self.assertIsNone(rnd.mid)                              # 两条边没同时看清过
        self.assertAlmostEqual(rnd.middle(), 690.0, delta=2.0)  # 600 + 180 / 2
        left, right = rnd.edges_at(np.array([t]))
        self.assertAlmostEqual(float(left[0]), 600 + 40 * t, delta=2.0)
        self.assertAlmostEqual(float(right[0]), 780 - 40 * t, delta=3.0)
        carry.widths = []                                       # 这条鱼还没量到过起始宽度：只好按读到的样子推
        self.assertIsNone(rnd.middle())

    def test_narrow_yellow_on_its_own_still_needs_both_margins(self):
        rnd, now = model(blue=(600.0, 680.0), rates=(40.0, 40.0), yellow=(720.0, 734.0))     # 和蓝区隔着 40 px
        out = pick(rnd, now)
        self.assertEqual((out.zone, out.miss_yellow, out.backed), ("blue", "no_margin", False))

    def test_yellow_can_have_its_own_smaller_margin(self):
        """用户 12-09、12-10 三次提「能打黄区没打」：黄区窄，按蓝区的倍数常留不出。黄区的倍数可以单独写小一点。"""
        rnd, now = model(blue=(600.0, 680.0), rates=(40.0, 40.0), yellow=(720.0, 736.0))     # 16 px 的黄区，单独在蓝区外面
        plain = pick(rnd, now)
        self.assertEqual((plain.zone, plain.miss_yellow), ("blue", "no_margin"))
        bold = pick(rnd, now, limits=Limits(margin_yellow=1.0))
        self.assertEqual((bold.zone, bold.margin_y, bold.margin_x), ("yellow", 1.0, DEFAULTS["margin"]))
        self.assertAlmostEqual(bold.x, 728.0, delta=4.0)
        self.assertLessEqual(bold.margin_yellow, 8.0)
        locked = pick(rnd, now, limits=Limits(blue=False, margin=1.0, margin_yellow=0.5))   # 单元临时改了倍数的，跟单元的
        self.assertEqual(locked.margin_y, 1.0)

    def test_margin_follows_jitter(self):
        calm, shaky = pick(*model()), pick(*model(), spread=0.08)
        self.assertGreater(shaky.margin_blue, 2 * calm.margin_blue)
        self.assertEqual((shaky.zone, shaky.miss_yellow), ("blue", "no_margin"))

    def test_round_lasts_until_the_true_width_is_gone(self):
        rnd, now = model(blue=(600.0, 760.0), rates=(40.0, 40.0), yellow=(660.0, 700.0))
        self.assertAlmostEqual(pick(rnd, now).left, (160 - 80 * now) / 80 + 0.1, delta=0.03)

    def blind_round(self, origin=(1.0, 0.015), speeds=(220.0, 221.0, 219.0)):
        """一个一眼没见过游标的回合：这条鱼前几回合量到过速度，知道这一回合几时开始。"""
        cfg = dict(DEFAULTS)
        carry = Carry(cfg)
        carry.fish = [(v, 1.0) for v in speeds]
        carry.speed, carry.speeds = speeds[-1], list(speeds)
        rnd = Round(cfg, carry, Delay(cfg))
        rnd.origin = origin
        return rnd

    def test_unseen_cursor_is_walked_from_the_round_start(self):
        """隐形指针：这一回合一眼没见到游标。按「回合几时开始」起模型——那一刻从出发点起步，速度用这条鱼前几回合量到的。"""
        rnd = self.blind_round()
        view = View(ring=True, blue=(640.0, 760.0), blue_clear=(True, True), yellow=(700.0, 716.0), yellow_clear=True)
        rnd.add(view, 1.02)
        self.assertFalse(rnd.ready())                            # 没见过游标：原先到此为止，整回合不出手
        self.assertAlmostEqual(rnd.expect(1.5), DEFAULTS["turn"][0] + 220.0 * 0.5, delta=1.0)
        self.assertTrue(rnd.go_blind())
        self.assertTrue(rnd.ready())
        self.assertAlmostEqual(float(rnd.where(1.5)), DEFAULTS["turn"][0] + 220.0 * 0.5, delta=1.0)
        self.assertAlmostEqual(rnd.blind, 220.0 * 0.015, delta=0.1)      # 起点差 15 毫秒，折成三个多像素
        self.assertFalse(rnd.measured)                           # 这个速度不是本回合量的：不留给后面的回合
        self.assertAlmostEqual(rnd.start_time(), 1.0)

    def test_blind_margin_grows_with_the_time_walked(self):
        """看得见的时候，离得远的落点到出手前还会再看几帧，往后推的时长封顶在 reach；盲推没有新读数，推了多久算多久。"""
        rnd = self.blind_round()
        rnd.go_blind()
        near, far = rnd.unsure(np.array([1.2, 2.2]), 0.01, 0.2)
        self.assertGreater(far, near + 2.0)                      # 速度按至少差 5 px/s 算：多推 1 秒，这一份从 1 px 涨到 6 px
        seen, t = model()
        a, b = seen.unsure(np.array([t + 0.2, t + 1.2]), 0.01, 0.2)
        self.assertAlmostEqual(a, b, delta=0.01)

    def test_blind_round_takes_real_sightings_back(self):
        """盲推着，游标又露面了：位置对得上就从这一帧接着量，估出来的起点不留；之后照常。"""
        rnd = self.blind_round()
        rnd.go_blind()
        lo = DEFAULTS["turn"][0]
        for i in range(4):
            t = 1.9 + 0.03 * i
            rnd.add(View(ring=True, cursor=lo + 220.0 * (t - 1.0) + 2.0), t)     # 比推的靠右 2 px
        self.assertIsNone(rnd.blind)
        self.assertTrue(rnd.measured)
        self.assertAlmostEqual(float(rnd.where(2.2)), lo + 220.0 * 1.2 + 2.0, delta=2.0)

    def test_blind_round_far_off_is_reacquired(self):
        """露面的位置和推的差得远（起点估错了）：照「连着两帧对不上」重新量，不硬套。"""
        rnd = self.blind_round()
        rnd.go_blind()
        lo = DEFAULTS["turn"][0]
        for i in range(5):
            t = 1.9 + 0.03 * i
            rnd.add(View(ring=True, cursor=lo + 220.0 * (t - 1.0) - 60.0), t)
        self.assertIsNone(rnd.blind)
        self.assertAlmostEqual(float(rnd.where(2.02)), lo + 220.0 * 1.02 - 60.0, delta=3.0)

    def test_cursor_seen_then_gone_is_walked_from_where_it_was(self):
        """新回合开头游标露了一下就不见了（用户 12-16 担心的情形）：从见到的那几帧接着推，起点不用估。"""
        rnd = self.blind_round(origin=None)
        lo = DEFAULTS["turn"][0]
        for i in range(3):
            rnd.add(View(ring=True, cursor=lo + 4.0 + 220.0 * 0.025 * i), 1.0 + 0.025 * i)
        rnd.add(View(ring=True), 1.2)
        self.assertTrue(rnd.go_blind())
        self.assertEqual(rnd.blind, 0.0)
        self.assertAlmostEqual(float(rnd.where(1.5)), lo + 4.0 + 220.0 * 0.5, delta=3.0)

    def test_pinned_cursor_drops_the_track(self):
        """游标被冰晶钉住：之前的读数作废（模型还当它一直在走），估的起点也不算数；解开后重新看到再量，回合几时开始的照旧。"""
        rnd, t = model()
        began = rnd.start_time()
        self.assertTrue(rnd.ready())
        rnd.origin = (0.0, 0.015)
        rnd.pin()
        self.assertFalse(rnd.ready())
        self.assertIsNone(rnd.expect(t + 0.5))
        self.assertFalse(rnd.go_blind())
        for i in range(4):
            rnd.add(View(ring=True, cursor=640.0 + 200.0 * 0.03 * i), t + 1.0 + 0.03 * i)
        self.assertTrue(rnd.ready())
        self.assertAlmostEqual(float(rnd.where(t + 1.19)), 640.0 + 200.0 * 0.19, delta=3.0)
        self.assertAlmostEqual(rnd.start_time(), began, delta=0.01)

    def test_no_start_no_blind_walk(self):
        rnd = self.blind_round(origin=None)
        self.assertIsNone(rnd.expect(1.5))
        self.assertFalse(rnd.go_blind())
        self.assertFalse(rnd.ready())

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

    def test_blue_shrinks_about_a_fixed_middle(self):
        """蓝区绕着不动的中点两边同速收（12-09 夜三轮留痕核的）。一条边被旋涡盖住、读数跟着游标跑也不要紧。"""
        rnd, t = model(blue=(600.0, 760.0), rates=(40.0, 40.0), frames=3)           # 头几帧两条边都看得清：中点 680
        self.assertAlmostEqual(rnd.mid, 680.0, delta=0.5)
        for _ in range(8):
            t += 0.1
            rnd.add(View(ring=True, cursor=560 + 200 * t, blue=(600 + 150 * t, 760 - 40 * t), blue_clear=(False, True),
                         yellow=(770.0, 802.0), yellow_clear=True), t)
        left, right = rnd.edges_at(np.array([t]))
        self.assertAlmostEqual(float(right[0]), 760 - 40 * t, delta=2)
        self.assertAlmostEqual(float(left[0]), 600 + 40 * t, delta=2)
        self.assertAlmostEqual(rnd.rate(), 40.0, delta=2)
        self.assertAlmostEqual(rnd.mid, 680.0, delta=0.5)

    def test_edge_not_seen_since_the_lock_is_the_mirror_of_the_other(self):
        """中点是锁定之前定的。锁完蓝区回来，右边钻在黄区底下看不清：拿左边加中点定出右边（用户 12-09 夜提的办法）。"""
        cfg = dict(DEFAULTS)
        rnd = Round(cfg, Carry(cfg), Delay(cfg))
        for i in range(4):
            t = 0.1 * i
            rnd.add(View(ring=True, cursor=520 + 200 * t, blue=(600 + 40 * t, 760 - 40 * t), blue_clear=(True, True)), t)
        for i in range(4, 14):                                  # 锁住一秒：蓝区读不到，也不收
            rnd.add(View(ring=True), 0.1 * i)
        for i in range(14, 18):
            t = 0.1 * i
            rnd.add(View(ring=True, blue=(612 + 40 * (t - 1.4), 700.0), blue_clear=(True, False)), t)
        left, right = rnd.edges_at(np.array([t]))
        self.assertAlmostEqual(float(left[0]), 612 + 40 * (t - 1.4), delta=2)
        self.assertAlmostEqual(float(left[0] + right[0]) / 2.0, 680.0, delta=2)

    def test_cursor_resting_in_place(self):
        rnd, t = model(frames=6)                                # 200 px/s，最后在 620
        moving = View(ring=True, cursor=640.0)
        rnd.add(moving, t + 0.1)
        self.assertEqual(rnd.rested(moving, t + 0.1), 0.0)
        for i in range(2, 5):
            stopped = View(ring=True, cursor=640.0)
            rnd.add(stopped, t + 0.1 * i)
        self.assertAlmostEqual(rnd.rested(stopped, t + 0.4), 0.3, delta=0.01)
        self.assertEqual(rnd.rested(View(ring=True, cursor=655.0), t + 0.5), 0.0)       # 挪了窝
        self.assertEqual(rnd.rested(View(ring=True), t + 0.5), 0.0)                      # 读不到
        rough = View(ring=True, cursor=642.5, coarse=True)                               # 估出来的位置，差两三个像素也算没动
        self.assertGreater(rnd.rested(rough, t + 0.5), 0.3)

    def test_unmeasured_edge_is_assumed_to_shrink(self):
        rnd, t = model(rates=(40.0, 0.0), clear=(True, False))  # 右边一直看不清：按见过的最快速度往里收
        left, right = rnd.edges_at(np.array([t + 1.0]))
        self.assertAlmostEqual(float(right[0]), 760 - 40, delta=4)

    def known(self, cfg=None, wide=140.0, regular=True, speed=230.0):
        """认出了鱼：游标多快、蓝区一开始多宽都知道。"""
        carry = Carry({**DEFAULTS, "speed_blend": True, **(cfg or {})})
        carry.known, carry.sure, carry.regular, carry.speed, carry.widths = (speed, 2.3), True, regular, speed, [wide] * 3
        return carry

    def test_the_round_is_as_long_as_its_blue_was_wide(self):
        """蓝区大半被盖着、只露出二十几像素：照看得见的算马上就 FAIL 了，其实还早（2026-12-29 弗拉维亚：以为剩 0.1 秒，真的还有 0.9 秒，黄区够得着也没打）。"""
        whole = 140.0 / (DEFAULTS["blue_clock"] * 311.0) + DEFAULTS["fail_lag"]                                  # 从头收到没，再加出字
        def left(carry, told=0.0, now=0.3, x0=512.0):
            rnd = Round(carry.cfg, carry, Delay(carry.cfg))
            rnd.told = told
            for i in range(7):
                t = 0.05 * i
                rnd.add(View(ring=True, cursor=x0 + 230.0 * t, blue=(600.0 + 41.7 * t, 640.0 - 41.7 * t), blue_clear=(True, True)), t)
            return rnd, rnd.fail_time(now)
        rnd, end = left(self.known())
        self.assertAlmostEqual(end, whole, delta=0.03)
        self.assertAlmostEqual(left(self.known(), told=None)[1], whole, delta=0.03)                              # 没凭据：照游标倒推的起点算
        self.assertAlmostEqual(left(self.known(), x0=570.0)[1], whole, delta=0.03)                               # 游标读偏了几十像素，倒推的起点就差了；有凭据的不受影响
        self.assertLess(left(self.known(), told=None, x0=570.0)[1], whole - 0.2)
        self.assertAlmostEqual(left(self.known(regular=False))[1], 0.48 + DEFAULTS["fail_lag"], delta=0.03)      # 会冰冻、会隐形、没认出来的：照旧只看露出来的
        self.assertAlmostEqual(left(self.known({"blue_clock": None}))[1], 0.48 + DEFAULTS["fail_lag"], delta=0.03)
        wide = left(self.known(wide=30.0))[1]                                                                    # 记的宽度偏窄：看得见的比它长，信看得见的
        self.assertAlmostEqual(wide, 0.48 + DEFAULTS["fail_lag"], delta=0.03)

    def test_the_end_of_a_round_does_not_slide(self):
        """蓝区收没了，期限就定在那儿，不跟着「现在」往后挪：原来一直以为还剩 0.1 秒，回合都换了还出手（四轮 5 次，一次没中）。"""
        carry = self.known(wide=30.0)
        rnd = Round(carry.cfg, carry, Delay(carry.cfg))
        rnd.told = 0.0
        for i in range(8):
            t = 0.05 * i
            rnd.add(View(ring=True, cursor=512.0 + 230.0 * t, blue=(620.0 + 41.7 * t, 650.0 - 41.7 * t) if t < 0.34 else None, blue_clear=(True, True)), t)
        self.assertAlmostEqual(rnd.fail_time(0.5), rnd.fail_time(0.7), delta=0.005)
        self.assertAlmostEqual(rnd.fail_time(0.7), 0.36 + DEFAULTS["fail_lag"], delta=0.03)

    def test_a_first_reading_far_ahead_of_the_start_is_checked(self):
        """回合刚开始，头一眼读到的「游标」却在一百多像素以外：不动的是白牙，不信；真照游标的快慢在走的，下一帧就认。"""
        def feed(points, told=0.0):
            carry = self.known()
            rnd = Round(carry.cfg, carry, Delay(carry.cfg))
            rnd.origin, rnd.told = (0.0, 0.015), told
            for t, x in points:
                rnd.add(View(ring=True, cursor=x), t)
            return rnd
        still = [(0.08 + 0.02 * i, 690.0) for i in range(4)]
        self.assertEqual(feed(still).cur, [])
        self.assertTrue(feed(still, told=None).cur)                                      # 几时开始没有凭据：不核，照旧
        self.assertAlmostEqual(feed(still + [(0.16, 512.0 + 230.0 * 0.16)]).cur[-1][1], 512.0 + 230.0 * 0.16 - 510.0, delta=0.5)     # 真游标露面了：从它量起
        moving = [(0.08 + 0.02 * i, 690.0 + 230.0 * 0.02 * i) for i in range(3)]
        self.assertTrue(feed(moving).cur)

    def test_new_round_is_noticed_without_text(self):
        rnd, t = model()
        moved = View(ring=True, cursor=515.0, blue=(560.0, 700.0), blue_clear=(True, True), yellow=(700.0, 720.0),
                     yellow_clear=True)
        self.assertTrue(rnd.changed(moved))
        same = View(ring=True, cursor=600.0, blue=(640.0, 756.0), blue_clear=(True, True), yellow=(770.0, 802.0),
                    yellow_clear=True)
        self.assertFalse(rnd.changed(same))

    def fast_round(self, speed=285.0, x0=700.0, frames=30, dt=0.019, **more):
        """取帧快的端（一帧 19 毫秒）上的一个回合，上一回合留了速度。返回 (回合, 最后一帧的时刻)。"""
        cfg = dict(DEFAULTS)
        carry = Carry(cfg)
        carry.speed, carry.speeds = speed, [speed, speed]
        return model(x0=x0, speed=speed, frames=frames, dt=dt, carry=carry, **more)

    def test_cursor_hidden_for_a_while_then_seen_near_the_start_is_not_a_jump(self):
        """12-09 晚：游标往左走进牙口、被挡了 0.36 秒，从牙口左边出来时已经在出发点附近——它是走过去的，不是跳回去的。"""
        rnd, t = self.fast_round(speed=285.0, x0=560.0, frames=10)       # 最后看见它在离左端 98 px 处
        zones = dict(blue=(640.0, 760.0), blue_clear=(True, True), yellow=(770.0, 802.0), yellow_clear=True)
        near_start = View(ring=True, cursor=rnd.lo + 20.0, **zones)
        rnd.seen = 98.0                                                   # 往左走时最后一次看见的位置
        self.assertTrue(rnd.changed(near_start, t + 0.019))               # 下一帧就到了出发点：真的跳回去了
        self.assertFalse(rnd.changed(near_start, t + 0.36))               # 隔了 0.36 秒：285 px/s 走得到
        self.assertTrue(rnd.changed(near_start))                          # 不给时刻就照老样子比

    def test_speed_change_is_picked_up_when_frames_come_fast(self):
        """中途变速（龙卷）：一帧才 19 毫秒时，丢掉旧帧后头两帧拟合不出速度——不能因此一直抱着旧速度不放。"""
        rnd, t = self.fast_round(speed=250.0, x0=520.0, frames=20)
        x = 520.0 + 250.0 * t
        for i in range(1, 13):
            x += 500.0 * 0.019
            rnd.add(View(ring=True, cursor=x), t + 0.019 * i)
        self.assertTrue(rnd.measured)
        self.assertAlmostEqual(rnd.speed()[0], 500.0, delta=40.0)

    def test_round_reopened_while_the_cursor_goes_left(self):
        """回合是半路被重开的、游标正往左走：头两帧就看得出方向，接着量，过了左端折返也跟得上。"""
        cfg = dict(DEFAULTS)
        carry = Carry(cfg)
        carry.speed, carry.speeds = 285.0, [537.0, 285.0]                  # 前一个回合是龙卷：沿用的速度不敢信，对不上也不敢说
        rnd = Round(cfg, carry, Delay(cfg))
        lo, x, t, heading = rnd.lo, rnd.lo + 28.0, 0.0, -1
        for i in range(30):
            rnd.add(View(ring=True, cursor=x), t)
            t += 0.019
            x += heading * 285.0 * 0.019
            if x < lo:
                x, heading = 2 * lo - x, 1
        self.assertTrue(rnd.measured)
        self.assertAlmostEqual(rnd.speed()[0], 285.0, delta=25.0)
        self.assertAlmostEqual(float(rnd.where(t)), x, delta=6.0)

    def test_looser_margin_reaches_a_narrow_yellow(self):
        rnd, t = model(blue=None, yellow=(770.0, 790.0), frames=6)                     # 锁定：只剩 20 px 的黄区
        normal = rnd.choose(t, 0.1, 0.03, Limits(blue=False), 1.0, 1.0)
        loose = rnd.choose(t, 0.1, 0.03, Limits(blue=False, margin=1.0), 1.0, 1.0)
        self.assertEqual((normal.zone, normal.miss_yellow, normal.margin_x), (None, "no_margin", DEFAULTS["margin"]))
        self.assertEqual((loose.zone, loose.margin_x), ("yellow", 1.0))
        self.assertLess(loose.margin_yellow, 10.0)

    def test_yellow_half_under_ink_is_filled_to_this_fish_width(self):
        """盖着不等于点不到：同一条鱼黄区一样宽（实测差不到 1 px），露出一头就能把整个黄区补出来。"""
        cfg = dict(DEFAULTS)
        carry = Carry(cfg)
        first = Round(cfg, carry, Delay(cfg))
        first.add(View(ring=True, cursor=520.0, yellow=(600, 630), yellow_clear=True, yellow_edges=(True, True)), 0.0)
        self.assertEqual(carry.yellow0(), 30.0)                  # 前一个回合完整看到过：30 px
        rnd = Round(cfg, carry, Delay(cfg))
        rnd.add(View(ring=True, cursor=520.0, yellow=(760, 774), yellow_edges=(True, False)), 1.0)   # 右半截在墨下
        self.assertEqual((rnd.yellow, rnd.yellow_filled, rnd.yellow_sure), ((760, 790.0), True, False))
        rnd = Round(cfg, carry, Delay(cfg))
        rnd.add(View(ring=True, cursor=520.0, yellow=(776, 790), yellow_edges=(False, True)), 1.0)   # 左半截在墨下
        self.assertEqual((rnd.yellow, rnd.yellow_filled), ((760.0, 790), True))
        rnd.add(View(ring=True, cursor=530.0, yellow=(761, 790), yellow_clear=True, yellow_edges=(True, True)), 1.05)
        self.assertEqual((rnd.yellow, rnd.yellow_filled, rnd.yellow_sure), ((761, 790), False, True))   # 看清了就用看清的
        rnd = Round(cfg, carry, Delay(cfg))
        rnd.add(View(ring=True, cursor=520.0, yellow=(760, 774), yellow_edges=(False, False)), 2.0)  # 两头都看不清：不猜
        self.assertEqual((rnd.yellow, rnd.yellow_filled), ((760, 774), False))
        fresh = Round(cfg, Carry(cfg), Delay(cfg))
        fresh.add(View(ring=True, cursor=520.0, yellow=(760, 774), yellow_edges=(True, False)), 0.0)  # 这条鱼的宽度还不知道
        self.assertEqual((fresh.yellow, fresh.yellow_filled), ((760, 774), False))

    def test_yellow_steps_down_a_tier_after_misses_in_a_row(self):
        """连着点空就降档（用户 12-10 夜）：先撤最冒险的那一样，细 → 窄 → 黄区单独的倍数；打中一次黄区就重新数。"""
        def risks(op):
            limits = Limits()
            op.yellow_risks(limits)
            return limits.squeeze_thin, limits.squeeze_yellow, limits.margin_yellow

        op = Operator({"yellow_thin": 0.4, "yellow_squeeze": 0.6, "margin_yellow": 1.2})
        self.assertEqual(risks(op), (0.4, 0.6, 1.2))
        op.yellow_result(False)
        op.yellow_result(True)                                   # 点空一次又打中：不算连着
        op.yellow_result(False)
        self.assertEqual((op.yellow_drop, risks(op)), (0, (0.4, 0.6, 1.2)))
        op.yellow_result(False)                                  # 连着两次
        self.assertEqual((op.yellow_drop, risks(op)), (1, (None, 0.6, 1.2)))
        op.yellow_result(False)
        op.yellow_result(False)
        self.assertEqual(risks(op), (None, None, 1.2))
        op.yellow_result(False)
        op.yellow_result(False)
        self.assertEqual(risks(op), (None, None, None))
        plain = Operator({"yellow_squeeze": 0.6, "margin_yellow": 1.2})    # 没开细档：头一次降档撤的就是窄档
        plain.yellow_result(False)
        plain.yellow_result(False)
        self.assertEqual(risks(plain), (None, None, 1.2))

    def test_the_outer_edge_is_counted_less_after_a_miss(self):
        """判定外沿估多了会打在外面（用户 2026-12-28）：自认余量够却没打中黄区，一次收一级、再往里瞄；跨鱼记着，连着 3 条鱼没再打空才放回一级。"""
        def outer(op):
            limits = Limits()
            op.yellow_risks(limits)
            return limits.outer

        plain = Operator()
        plain.outer_result("wide", False)                        # 没开「往里多瞄」的端不管这个
        self.assertEqual(outer(plain), 1.0)
        op = Operator({"yellow_deep": 2.0})
        self.assertEqual(outer(op), 1.0)
        op.outer_result("narrow", False)                         # 本来就留不出余量、硬瞄正中的：打空了不怪外沿
        op.outer_result("wide", True)
        op.outer_result("wide", False, steady=False)             # 游标可能正变速、又没有时刻表可照：打空了也不怪外沿
        self.assertEqual(outer(op), 1.0)
        op.outer_result("wide", False)
        self.assertEqual(outer(op), 0.5)
        op.outer_result("wide", False)
        op.outer_result("wide", False)                           # 收到底就不再收
        self.assertEqual(outer(op), 0.0)
        seen = []
        for _ in range(8):
            op.outer_next()
            seen.append(outer(op))
        self.assertEqual(seen, [0.0, 0.0, 0.0, 0.5, 0.5, 0.5, 1.0, 1.0])
        op.outer_result("wide", False)
        op.outer_next()
        op.outer_next()
        op.outer_result("wide", False)                           # 还没攒够又打空：重新攒
        self.assertEqual([outer(op)] + [op.outer_next() or outer(op) for _ in range(4)], [0.0, 0.0, 0.0, 0.0, 0.5])

    def test_squeeze_goes_away_with_the_loosening(self):
        op = Operator()
        limits = Limits(margin=1.0, squeeze=0.5)
        self.assertTrue(op.loosened(limits, 0.1))
        self.assertEqual(limits.squeeze, 0.5)
        op.loose_misses = DEFAULTS["loose_misses"]
        self.assertFalse(op.loosened(limits, 0.5))
        self.assertEqual((limits.margin, limits.squeeze), (None, None))                # 落空够多次：一并收回

    def test_loosening_is_taken_back_after_enough_misses(self):
        op = Operator()
        self.assertFalse(op.loosened(Limits(), 0.0))                                   # 没有单元放宽
        self.assertTrue(op.loosened(Limits(margin=1.0), 0.1))
        op.loose_misses = DEFAULTS["loose_misses"]                                     # 这一段里已经落空两次
        limits = Limits(margin=1.0)
        self.assertFalse(op.loosened(limits, 0.5))
        self.assertIsNone(limits.margin)                                               # 恢复平时的倍数
        self.assertTrue(op.loosened(Limits(margin=1.0), 2.0))                          # 隔了 1 秒以上：新的一段，重新数
        self.assertEqual(op.loose_misses, 0)

    def test_pause_ends_only_when_the_round_really_restarted(self):
        """12-09 两次：停着的游标被读偏（一次差 11 px，一次把光柱当成游标），停顿被当成结束、按旧回合出了手。"""
        rnd, t = model(frames=6)
        zones = dict(blue=(640.0, 748.0), blue_clear=(True, True), yellow=(770.0, 802.0), yellow_clear=True)
        stop = 707.0
        self.assertFalse(rnd.restarted(View(ring=True, cursor=696.0, **zones), stop))
        self.assertFalse(rnd.restarted(View(ring=True, cursor=574.0, **zones), stop))
        self.assertFalse(rnd.restarted(View(ring=True, cursor=None, **zones), stop))
        self.assertFalse(rnd.restarted(View(ring=True, cursor=707.0, **zones), stop))
        self.assertTrue(rnd.restarted(View(ring=True, cursor=rnd.lo + 8.0, **zones), stop))       # 游标回到了出发点
        self.assertTrue(rnd.restarted(View(ring=True, cursor=707.0, **dict(zones, yellow=(560.0, 592.0))), stop))   # 色区换了位置
        near_start = rnd.lo + 40.0                                                                 # 停在出发点附近的那种
        self.assertTrue(rnd.restarted(View(ring=True, cursor=rnd.lo + 6.0, **zones), near_start))
        self.assertFalse(rnd.restarted(View(ring=True, cursor=near_start - 3.0, **zones), near_start))

    def test_cursor_frozen_on_the_left_is_not_a_new_round(self):
        rnd, t = model(x0=500.0, frames=4)                      # 游标走到 560 时被点中、停住；模型还在往前推
        for i in range(1, 8):
            frozen = View(ring=True, cursor=560.0, blue=(640.0, 748.0), blue_clear=(True, True), yellow=(770.0, 802.0),
                          yellow_clear=True)
            self.assertFalse(rnd.changed(frozen), i)
            self.assertFalse(rnd.changed(frozen, cursor=False), i)
        back = View(ring=True, cursor=486.0)                    # 真的跳回出发点才算
        self.assertTrue(rnd.changed(back))
        self.assertFalse(rnd.changed(back, cursor=False))

    def test_speed_from_frames_too_close_together_is_not_trusted(self):
        """12-10 龙卷那条鱼：丢了旧帧之后，三帧估出来的位置（隔 25 毫秒）量出 153、12.8 px/s，模型以为游标停在黄区里，出手点在了灰块上。
        拟合自己估的误差比速度的一半还大，就不算量到，接着用手上的值。"""
        cfg = dict(DEFAULTS)
        carry = Carry(cfg)
        carry.speed, carry.speeds = 280.0, [280.0]
        rnd = Round(cfg, carry, Delay(cfg))
        for i, x in enumerate((580.0, 584.0, 586.0)):            # 三帧挤在 50 毫秒里，位置又不准：斜率只有 60
            rnd.add(View(ring=True, cursor=x), 0.025 * i)
        self.assertFalse(rnd.measured)
        self.assertEqual(rnd.speed()[0], 280.0)                  # 沿用上一回合的
        for i in range(3, 9):                                    # 帧多了、跨的时间够了，就量出来了
            rnd.add(View(ring=True, cursor=580.0 + 280.0 * 0.025 * i), 0.025 * i)
        self.assertTrue(rnd.measured)
        self.assertAlmostEqual(rnd.speed()[0], 280.0, delta=40.0)
        first = Round(cfg, Carry(cfg), Delay(cfg))               # 任务头一个回合没有可沿用的：再粗也只能先用它
        first.add(View(ring=True, cursor=520.0), 0.0)
        first.add(View(ring=True, cursor=526.0), 0.04)
        self.assertTrue(first.measured)

    def test_units_forget_their_state_for_a_new_fish(self):
        """上一条鱼在锁定里结束：锁定单元记着「锁过」，不清的话下一条鱼开头几帧还报锁定（12-10 140331）。"""
        from fishing.fishing_operator import Lock
        op = Operator()
        lock = next(u for u in op.units if isinstance(u, Lock))
        lock.on = True
        game = sim.Game(np.random.default_rng(1), hp=1)
        op.play(sim.SimIO(game, np.random.default_rng(2), **PROFILES["fast"]))
        self.assertFalse(lock.on)

    def test_one_stray_frame_is_not_a_speed_change(self):
        rnd, t = model(frames=6)                                # 200 px/s，最后在 620
        self.assertIsNone(rnd.add(View(ring=True, cursor=620.0 + 20 + 18), t + 0.1))    # 这一帧偏了 18 px
        for i in range(2, 5):
            rnd.add(View(ring=True, cursor=620.0 + 20 * i), t + 0.1 * i)                 # 之后又回到线上
        self.assertAlmostEqual(rnd.speed()[0], 200.0, delta=6.0)
        self.assertGreaterEqual(len(rnd.cur), 4)

    def test_delay_start_value(self):
        self.assertAlmostEqual(Delay(dict(DEFAULTS, delay_start=0.12)).value(), 0.12)
        guess = Delay(dict(DEFAULTS))
        self.assertAlmostEqual(guess.value(), 0.5 * guess.grab + DEFAULTS["tap_lag"])
        guess.add(0.2)
        self.assertAlmostEqual(guess.value(), 0.2)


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
        self.check("pc_aug", 0.75, 0.08, rounds=None)           # 自己随机摆的色区，含赶不到的回合

    def test_ink(self):
        self.check("pc_aug", 0.8, 0.08, ink=True)

    def test_lock(self):
        total = self.check("pc_aug", 0.5, 0.3, lock=True)        # 锁定在出手后才开始的那几击会落在灰区上
        self.assertIn("skill", total["samples"])
        blocked = [line for line in total["lines"] if line["k"] == "res" and line["text"] == "block"]
        self.assertTrue(blocked)                                 # 那几击游戏出的是 BLOCK：记成 block，不算打错
        self.assertTrue(all(line["verdict"] is None and line["zone"] == "blue" for line in blocked))

    def test_lock_with_a_narrow_yellow(self):
        """锁定时只剩 7–8 px 的黄区（安卓第三章的墨迹＋锁定鱼）：改瞄正中能打到；关掉的话锁定里多半一下不点。"""
        game = dict(lock=True, rounds=None, yellow=(7.0, 8.5))
        off = play_many("adb", 40, seed=20261210, cfg={"lock_squeeze": None}, **game)
        on = play_many("adb", 40, seed=20261210, **game)
        squeezed = [line for line in on["lines"] if line["k"] == "pick" and line.get("squeezed") and line["then"] == "tap"]
        self.assertFalse([line for line in off["lines"] if line["k"] == "pick" and line.get("squeezed")])
        self.assertGreaterEqual(len(squeezed), 10)
        self.assertEqual(set(on["results"]), {"ended"})
        self.assertGreater(on["crit"], off["crit"])
        self.assertLess(on["seconds"], off["seconds"])           # 模拟器里点在灰块上按点空扣 1 秒（比实机严），照样更快

    def test_narrow_yellow_fish_get_more_criticals_with_the_squeeze(self):
        """整条鱼黄区都只有 7–8 px：开了 yellow_squeeze 打到的黄区更多；瞄黄区点空两次就收回，不会一路点空下去。"""
        game = dict(rounds=None, yellow=(7.0, 8.5))
        off = play_many("adb", 40, seed=20261210, **game)
        on = play_many("adb", 40, seed=20261210, cfg={"yellow_squeeze": 0.6}, **game)
        self.assertFalse([line for line in off["lines"] if line["k"] == "pick" and line.get("squeezed")])
        taps = [line for line in on["lines"] if line["k"] == "pick" and line.get("squeezed") and line["zone"] == "yellow" and line["then"] == "tap"]
        self.assertGreaterEqual(len(taps), 10)
        self.assertEqual(set(on["results"]), {"ended"})
        self.assertGreater(on["crit"], off["crit"])
        self.assertGreaterEqual(on["caught"], off["caught"] - 1)
        ends = [line for line in on["lines"] if line["k"] == "end"]
        self.assertTrue(any(line["ytier"] == "narrow" and line["squeezed"] for line in ends))   # 每条鱼的结束行里记着黄区用到哪一档
        self.assertTrue(all(line["squeezed_ok"] <= line["squeezed"] and line["ydrop"] <= 3 for line in ends))
        self.assertTrue(all(line["tier"] == "narrow" for line in taps))

    def test_four_pixel_yellow_fish(self):
        """寒霜海峡带贝壳的那几种鱼：黄区只有 4 px（模拟里判定范围每头宽出 4 px，照实机留痕）。
        读不到（最小 6 px）时一下黄区都不瞄；读得到之后，再把宽出来的范围算上，瞄黄区的多了、打得也快。"""
        game = dict(rounds=None, yellow=(3.6, 4.4), halo=4.0)
        base = {"margin": 1.5, "margin_yellow": 1.2, "yellow_squeeze": 0.6}      # 安卓节点里的那几样
        runs = [play_many("adb", 40, seed=20261216, cfg=dict(base, **more), **game)
                for more in ({}, {"yellow_min": 3}, {"yellow_min": 3, "yellow_halo": 4})]
        aimed = [sum(line["k"] == "tap" and line["zone"] == "yellow" for line in run["lines"]) for run in runs]
        self.assertEqual(aimed[0], 0)
        self.assertGreater(aimed[1], 0)
        self.assertGreater(aimed[2], 2 * aimed[1])
        self.assertGreater(runs[2]["crit"], 2 * runs[1]["crit"])
        self.assertLess(runs[2]["seconds"], 0.9 * runs[0]["seconds"])
        for run in runs:
            self.assertEqual(set(run["results"]), {"ended"})
            self.assertLessEqual(run["miss"] / max(1, run["taps"]), 0.08)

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

    def test_tornado(self):
        total = self.check("pc_aug", 0.85, 0.08, tornado=(0.8, 6.0))
        self.assertIn("skill", total["samples"])
        self.assertTrue(any(line["k"] == "f" and (line.get("units") or {}).get("tornado") for line in total["lines"]))

    def test_tornado_with_fast_frames(self):
        self.check("fast", 0.9, 0.08, unseen=0.1, tornado=(0.8, 6.0))

    def test_tornado_that_also_speeds_up(self):
        self.check("fast", 0.8, 0.12, unseen=0.1, tornado=(1.5, 6.0), speed_change=(1.5, 1.5))

    def test_hit_without_text_is_told_by_the_cursor_stopping(self):
        """字被挡住（警示牌正好压在上面）：打中了游标会停住，按这个算命中、照样登记停顿。"""
        for profile, need in (("fast", 0.9), ("pc_aug", 0.8)):
            total = play_many(profile, 30, seed=12, hide_text=1.0)
            self.assertEqual(set(total["results"]), {"ended"}, profile)
            self.assertGreaterEqual(total["caught"] / 30, need, profile)
            landed = sum(what in ("hit", "crit") for log in total["logs"] for _, what in log)
            by_stop = sum(line["k"] == "res" and line.get("by") == "stop" for line in total["lines"])
            # 每条钓上的鱼最后一击打完判定条就消失了，来不及认
            self.assertGreaterEqual(by_stop, 0.85 * (landed - total["caught"]), profile)
            self.assertEqual(total["hit"] + total["crit"], by_stop, profile)

    def test_wrong_text_while_the_cursor_rests_is_ignored(self):
        """12-09 夜：HIT 被警示牌盖住，等它挪开字已在淡出，被认成 FAIL、MISS——那时游标停着，这种字不认。"""
        for kind in ("fail", "miss"):
            total = play_many("fast", 20, seed=13, late_text=(kind, 0.2))
            real = sum(what == kind for log in total["logs"] for _, what in log)
            self.assertLessEqual(total[kind], real, kind)           # 没有多记出 FAIL、MISS：那一击已经按停住算了打中
            self.assertGreaterEqual(total["caught"] / 20, 0.9, kind)

    def test_in_a_tornado_a_miss_needs_the_cursor_to_keep_going(self):
        """龙卷里字说 MISS，游标的读数也挪了窝——可它停在新地方不动了：是读在旋涡这边、那边来回跳，不是在走（2026-12-29 一击 CRITICAL 这样记成了点空）。"""
        real = fo.read_frame
        def play(jumpy):
            hits = {"n": 0}
            def read(frame, cfg, units=(), hold=None, need_ring=False, at=None):
                view = real(frame, cfg, units, hold, need_ring, at)
                game = io.game
                if jumpy and game.frozen and view.cursor is not None:                    # 停顿里：头一帧读在这边，后面都读在那边
                    hits["n"] = hits["n"] + 1 if hits.get("at") == game.frozen[2] else 0
                    hits["at"] = game.frozen[2]
                    view.cursor += 14.0 if hits["n"] else 0.0
                return view
            fo.read_frame = read
            rng, op, out = np.random.default_rng(21), Operator(), []
            try:
                for _ in range(10):
                    io = sim.SimIO(sim.Game(rng, t_bar=1.0, hp=5, late_text=("miss", 0.0), tornado=(0.0, 60.0)), rng, **PROFILES["fast"])      # 打中了出的字都读成 MISS
                    out.append(op.play(io))
                    out[-1]["real"] = sum(what == "miss" for _, what in io.game.log)
            finally:
                fo.read_frame = real
            return sum(one["miss"] for one in out), sum(one["real"] for one in out), sum(one["by_stop"] for one in out)
        for jumpy in (False, True):
            miss, wrong, stopped = play(jumpy)
            self.assertLessEqual(miss, wrong + 1, jumpy)
            self.assertGreater(stopped, 10, jumpy)

    def test_miss_text_is_checked_against_the_cursor(self):
        """12-10 高负载：结果帧来得晚，HIT 的光晕淡了、读成 MISS。字说 MISS 时多看一帧游标：停着就是打中了。"""
        for profile in ("fast", "pc_aug"):
            total = play_many(profile, 20, seed=14, late_text=("miss", 0.0))             # 每次打中都只出「MISS」的字
            real = sum(what == "miss" for log in total["logs"] for _, what in log)
            self.assertLessEqual(total["miss"], real + 1, profile)
            self.assertGreaterEqual(total["caught"] / 20, 0.9, profile)
            self.assertTrue(any(line["k"] == "f" and line.get("text_wait") == "miss" for line in total["lines"]), profile)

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


class FakeTaps:
    """只有时钟和点击的 io：看单元自己怎么安排出手。"""

    def __init__(self):
        self.t, self.taps = 0.0, []

    def now(self):
        return self.t

    def tap(self, pos=None):
        self.taps.append(self.t)
        return self.t, self.t + 0.01, True


class FreezeUnit(unittest.TestCase):
    def unit(self, **cfg):
        from fishing.fishing_operator import Freeze
        unit = Freeze()
        unit.reset()
        unit.cfg = dict(DEFAULTS, **cfg)
        return unit

    def run_for(self, unit, io, seconds, step=0.03):
        notes = []
        end = io.t + seconds
        while io.t < end:
            notes.append(unit.act([(580, 612)], io))
            io.t += step
        return notes

    def test_two_spaced_taps_on_the_big_crystal_then_one_at_a_time(self):
        """头一眼就是大冰晶（至少还差两下）：隔 0.2 秒点两下（再密游戏不认第二下），然后等等看；还在就隔一阵补一下，补到 6 下；
        再不解就慢慢点，不一口气点到底。"""
        unit, io = self.unit(), FakeTaps()
        notes = self.run_for(unit, io, 3.5)
        self.assertTrue(all(notes))                              # 冻着的每一帧都归它，主循环不出手
        self.assertTrue(all(note["pin"] for note in notes))      # 每一帧都说游标被钉住了
        self.assertEqual(len([t for t in io.taps if t <= 0.2]), 1)    # 2026-12-18 安卓：隔 0.10、0.12 秒的第二下游戏都没算
        self.assertEqual(len([t for t in io.taps if t <= 0.3]), 2)
        self.assertEqual(len([t for t in io.taps if t <= 0.55]), 2)   # 点了两下先等等看变没变小
        self.assertEqual(len([t for t in io.taps if t <= 1.75]), 6)
        self.assertEqual(len(io.taps), 7)
        gaps = np.diff(io.taps)
        self.assertGreaterEqual(gaps[0], DEFAULTS["freeze_gap"])
        self.assertTrue((gaps[1:5] >= DEFAULTS["freeze_wait"]).all())
        self.assertGreaterEqual(gaps[5], DEFAULTS["freeze_retry"])
        self.assertEqual(notes[0], {"n": 0, "pin": True})        # 头一帧认到只记下：连着第二帧还在才动手
        self.assertEqual(notes[1]["n"], 1)
        self.assertIn("at", notes[1])
        self.assertNotIn("at", notes[2])                         # 没到间隔的那几帧只占着、不点

    def test_last_tap_waits_for_the_crystal_to_shrink(self):
        """点了两下，冰晶变小才点最后一下（没变小说明上一下还没算）；点过之后「1」还在才隔一阵补。"""
        unit, io = self.unit(), FakeTaps()
        self.run_for(unit, io, 0.5)
        self.assertEqual(len(io.taps), 2)
        unit.kind = "one"                                        # 冰晶变小了：离上一下早过了 0.2 秒，马上点
        notes = self.run_for(unit, io, 0.3)
        self.assertEqual(len(io.taps), 3)
        self.assertLess(io.taps[2], 0.55)
        self.assertTrue(all(note["one"] for note in notes))
        self.run_for(unit, io, 0.2)                              # 还是「1」：那一下没点上，补
        self.assertEqual(len(io.taps), 4)
        self.assertGreaterEqual(io.taps[3] - io.taps[2], DEFAULTS["freeze_wait"])

    def test_pale_digit_already_counts_as_the_tap_before(self):
        """「1」刚画出来还发白就点最后一下，不等它变红；点完先停手等它见分晓。过了 0.35 秒还占着、又认不出，就是没解开：补一下
        （2026-12-26 安卓第二轮后半段红边变淡，「1」一次都没认出来；那时万一最后一下没算，就再也不点了）。"""
        unit, io = self.unit(), FakeTaps()
        self.run_for(unit, io, 0.3)
        self.assertEqual(len(io.taps), 2)
        unit.kind = "gap"
        notes = self.run_for(unit, io, 0.45)
        self.assertEqual(len(io.taps), 3)
        self.assertGreaterEqual(io.taps[2] - io.taps[1], DEFAULTS["freeze_gap"])
        self.assertLess(io.taps[2] - io.taps[1], DEFAULTS["freeze_gap"] + 0.05)
        self.assertTrue(all(note["gap"] and note["pin"] for note in notes))
        self.run_for(unit, io, 0.1)
        self.assertEqual(len(io.taps), 4)
        self.assertGreaterEqual(io.taps[3] - io.taps[2], DEFAULTS["freeze_wait"])
        unit.kind = "zero"                                       # 看到「0」：停手
        self.run_for(unit, io, 1.0)
        self.assertEqual(len(io.taps), 4)

    def test_nothing_is_tapped_at_zero(self):
        unit, io = self.unit(), FakeTaps()
        unit.kind = "zero"
        self.assertTrue(all(self.run_for(unit, io, 1.0)))
        self.assertEqual(io.taps, [])

    def test_swirl_starts_at_once_and_goes_on_through_the_animation(self):
        """认到转圈，头一帧就点；第二下不等冰晶长出来，第三下等它变小。"""
        unit, io = self.unit(), FakeTaps()
        unit.kind, unit.forming = "swirl", True
        notes = self.run_for(unit, io, 0.12)
        self.assertEqual((io.taps, notes[0]["n"], notes[0]["early"]), ([0.0], 1, "swirl"))
        unit.kind = "gap"                                        # 白团、白色结晶
        self.run_for(unit, io, 0.4)
        self.assertEqual(len(io.taps), 2)
        self.assertGreaterEqual(io.taps[1], DEFAULTS["freeze_gap"])
        self.assertLess(io.taps[1], DEFAULTS["freeze_gap"] + 0.05)
        unit.kind, unit.forming = "one", False
        self.run_for(unit, io, 0.05)
        self.assertEqual(len(io.taps), 3)

    def test_the_strike_of_the_main_loop_counts_as_one(self):
        """主循环那一击落在了冰上：算一下，离它满 0.2 秒接着点，再点两下就够。很久以前的那一击不算。"""
        for ago, taps in ((0.21, 1), (0.9, 0)):
            unit, io = self.unit(), FakeTaps()
            io.t = 5.0
            unit.struck(5.0 - ago, 600.0, 610.0)
            unit.kind = "pale"
            self.run_for(unit, io, 0.02)
            self.assertEqual((unit.done, unit.taps, len(io.taps)), (taps + 1, 1, 1))
        unit, io = self.unit(), FakeTaps()
        io.t = 5.0
        unit.struck(4.9, 600.0, 610.0)                           # 才过了 0.1 秒：等满 0.2 秒再点，太密的不算数
        unit.kind = "pale"
        self.run_for(unit, io, 0.15)
        self.assertEqual(len(io.taps), 1)
        self.assertGreaterEqual(io.taps[0], 4.9 + DEFAULTS["freeze_gap"])

    def test_no_more_taps_after_the_cap_when_retry_is_off(self):
        unit, io = self.unit(freeze_retry=None), FakeTaps()
        self.run_for(unit, io, 5.0)
        self.assertEqual(len(io.taps), DEFAULTS["freeze_max"])

    def test_a_later_freeze_counts_from_scratch(self):
        unit, io = self.unit(), FakeTaps()
        self.run_for(unit, io, 0.3)
        self.assertEqual(len(io.taps), 2)
        io.t += 2.0                                              # 解冻了，过一阵又冻上
        self.run_for(unit, io, 0.3)
        self.assertEqual(len(io.taps), 4)

    def test_switched_off_or_watching_leaves_it_to_the_main_loop(self):
        for cfg in ({"freeze_taps": 0}, {"watch": True}):
            unit, io = self.unit(**cfg), FakeTaps()
            self.assertFalse(any(self.run_for(unit, io, 1.0)))
            self.assertEqual(io.taps, [])

    def test_can_wait_for_the_shells_to_go(self):
        """freeze_after 里点了名的单元还在场就先不解冻（攻略楼里「等贝壳消失再解」的打法），默认不等。"""
        x0, y0, w, h = DEFAULTS["band"]
        image = scene(cursor=600.0, blue=(650, 700), yellow=(720, 736), ice=(600.0, 3))
        image[y0:y0 + h, 740:794] = (235, 160, 140)             # 一个贝壳
        cfg = dict(DEFAULTS, freeze_after=["shell"])
        units = [u() for u in UNITS]
        view = read_frame(image, cfg, units)
        self.assertEqual(set(view.units), {"freeze", "shell"})
        unit, io = next(u for u in units if u.name == "freeze"), FakeTaps()
        notes = self.run_for(unit, io, 1.0)
        self.assertTrue(all(note.get("hold") for note in notes[1:]))
        self.assertEqual(io.taps, [])
        read_frame(scene(cursor=600.0, blue=(650, 700), yellow=(720, 736), ice=(600.0, 3)), cfg, units)   # 贝壳没了
        self.run_for(unit, io, 0.3)
        self.assertEqual(len(io.taps), 2)

    def thaw_times(self, total):
        """每次冰冻从冻上到解开隔了多久。"""
        out = []
        for log in total["logs"]:
            since = None
            for t, what in log:
                if what == "frozen":
                    since = t
                elif what == "melted" and since is not None:
                    out.append(t - since)
                    since = None
        return out

    PLAYED = {}                                              # 同样的一局只跑一回：好几项测试看的是同一局

    def play(self, profile, cfg=None, freeze=(1.2, 3, 5.0), **game):
        key = repr((profile, sorted((cfg or {}).items()), freeze, sorted(game.items())))
        if key not in self.PLAYED:
            self.PLAYED[key] = play_many(profile, 40, seed=20261215, cfg=cfg, freeze=freeze, **game)
        return self.PLAYED[key]

    LATE = {"freeze_glow": 9.0, "freeze_struck": -1.0}       # 不提早认：等大冰晶的红数字出来才动手（2026-12-26 上实机的那一版）

    def test_frozen_fish_are_thawed_at_once(self):
        """整条鱼：冻住之后马上点 3 下解开，接着照常打。不接管（freeze_taps=0）的话靠按模型盲点，要多冻一两秒、多挨 FAIL。"""
        for profile, cfg in (("adb", {}), ("pc_1212", {"press_hold": 0.05})):
            on = self.play(profile, cfg)
            off = self.play(profile, dict(cfg, freeze_taps=0))
            self.assertEqual(set(on["results"]), {"ended"})
            fast, slow = self.thaw_times(on), self.thaw_times(off)
            self.assertGreaterEqual(len(fast), 30, profile)
            self.assertLess(np.median(fast), 0.72, profile)      # 实际 0.61（安卓）、0.66（PC）
            self.assertLess(max(fast), 0.85, profile)
            self.assertGreater(np.median(slow), np.median(fast) + 0.5, profile)
            self.assertGreaterEqual(on["caught"], off["caught"], profile)
            self.assertLess(on["fail"], 0.2 * off["fail"], profile)
            self.assertLessEqual(on["bad"] / max(1, on["taps"]), 0.03, profile)
            # 解冻用的那几下记在留痕的帧行里，不算进 taps（它们不出判定字）。每次冰冻最多有一下不是单元点的：主循环先落在冰上的那一击也算
            thaws = [line["unit"]["freeze"] for line in on["lines"] if line["k"] == "f" and "freeze" in (line.get("unit") or {})]
            iced = sum(what == "ice" for log in on["logs"] for _, what in log)
            self.assertEqual(iced, 3 * len(fast), profile)
            by_unit = sum("at" in note for note in thaws)
            self.assertGreaterEqual(by_unit, iced - len(fast), profile)
            self.assertLessEqual(by_unit, iced, profile)         # 单元点的每一下都算数：没有太密不算的，也没有解开后多点出去的
            ends = [line for line in on["lines"] if line["k"] == "end"]
            self.assertEqual(sum(line["unit_taps"] for line in ends), by_unit, profile)
            self.assertGreater(sum(note.get("early") == "swirl" and note.get("n") == 1 and "at" in note for note in thaws), 0.5 * len(fast), profile)

    def test_starting_at_the_swirl_saves_time(self):
        """等大冰晶「3」的红数字出来才动手，要多冻三四百毫秒，蓝区收掉一大截，解开了也够不着（2026-12-26 安卓：10 次冰冻挨 8 个 FAIL）。
        模拟里这种做法冻住中位 1.02 秒，实机那 10 次是 0.97 秒。"""
        early, late = self.play("adb"), self.play("adb", self.LATE)
        self.assertGreater(np.median(self.thaw_times(late)), np.median(self.thaw_times(early)) + 0.3)
        self.assertLess(early["fail"], 0.4 * late["fail"])
        self.assertEqual((self.ignored(early), self.ignored(late)), (0, 0))

    def test_main_loop_strikes_on_the_ice_are_followed_up(self):
        """不看转圈（freeze_glow 调到认不到）：主循环会先落一击在冰上，点完头一帧长出冰就接着点，比等红数字快。"""
        follow = self.play("adb", {"freeze_glow": 9.0})
        late = self.play("adb", self.LATE)
        self.assertLess(np.median(self.thaw_times(follow)), np.median(self.thaw_times(late)) - 0.05)
        notes = [line["unit"]["freeze"] for line in follow["lines"] if line["k"] == "f" and "freeze" in (line.get("unit") or {})]
        self.assertGreater(sum(note.get("early") == "pale" and "at" in note for note in notes), 5)
        self.assertEqual(self.ignored(follow), 0)

    def ignored(self, total):
        """冻着时点了、游戏没算的有几下（离上一下太近）。"""
        return sum(what == "ice_ignored" for log in total["logs"] for _, what in log)

    def test_taps_closer_than_the_game_takes_are_wasted(self):
        """游戏认了一下之后约 0.15 秒里再点不算（2026-12-18 安卓两次冰冻：单元隔 0.10、0.12 秒的第二下都没算，隔 0.19 秒的算了）。
        照原来隔 0.1 秒连点，差不多每次冰冻白点一下、还多冻两百多毫秒；隔 0.2 秒就没有不算的。"""
        spaced = self.play("adb")
        dense = self.play("adb", {"freeze_gap": 0.1})
        self.assertEqual(self.ignored(spaced), 0)
        self.assertGreaterEqual(self.ignored(dense), 0.5 * len(self.thaw_times(dense)))
        self.assertLess(np.median(self.thaw_times(spaced)), np.median(self.thaw_times(dense)) - 0.05)

    def test_place_is_kept_while_the_digit_is_pale(self):
        """「1」发白的 0.135 秒里认不到：位置要是记不过这一阵（这里设成只记 0.02 秒，等于原来的「认不到就忘」），
        「1」就没人认，最后一下只能等主循环碰巧点上，多冻、多挨 FAIL。"""
        kept = self.play("adb")
        lost = self.play("adb", {"freeze_keep": 0.02})
        self.assertGreater(np.percentile(self.thaw_times(lost), 75), np.percentile(self.thaw_times(kept), 75) + 0.2)
        self.assertGreater(lost["fail"], kept["fail"] + 3)

    def test_a_lost_last_tap_is_made_up_even_when_the_one_cannot_be_read(self):
        """点击偶尔没进游戏（一成）、「1」又一直认不出（红边变淡：freeze_one 调到认不到）：照样补得上，不会一直冻着。"""
        on = play_many("adb", 40, seed=20261227, cfg={"freeze_one": [0, 0], "freeze_zero": 99}, io_args={"lose_tap": 0.1}, freeze=(1.2, 3, 5.0))
        thaw = self.thaw_times(on)
        self.assertGreaterEqual(len(thaw), 30)
        self.assertLess(np.percentile(thaw, 90), 1.6)
        self.assertLess(max(thaw), 3.0)

    def test_no_stray_tap_lands_right_after_the_thaw(self):
        """点够 3 下就停手等它解开：解冻后头 0.3 秒里不该有多点出去的一下落在色区外面（那是点空，扣 1 秒）。"""
        on = self.play("adb")
        stray = 0
        for log in on["logs"]:
            melted = [t for t, what in log if what == "melted"]
            stray += sum(1 for t, what in log if what == "miss" and any(0.0 <= t - m <= 0.3 for m in melted))
        self.assertLessEqual(stray, 1)

    def test_freeze_that_outlasts_the_round(self):
        """冻着的时候蓝区照收：FAIL 换了回合，冰晶还在原处，照样接着点、解开后照常打。"""
        on = self.play("adb", {"freeze_gap": 0.6, "freeze_wait": 0.9})        # 点得很慢，肯定跨回合
        self.assertEqual(set(on["results"]), {"ended"})
        self.assertGreaterEqual(len(self.thaw_times(on)), 30)
        self.assertGreater(on["caught"], 20)


def shell_art():
    """PC 的贝壳贴图（模拟器画的是 PC 布局）。"""
    from PIL import Image
    return np.array(Image.open(Path(__file__).resolve().parents[1] / "assets/resource/pc/image/Fish/Shell_PC.png").convert("RGB"), np.float32)[..., ::-1]


def table_speed(hp, sea=3):
    """这种鱼的游标在模拟器里该多快：照鱼表。不说是哪种鱼的用模拟器平常的 209。"""
    from fishing.fishing_species import table
    speed = next((f["speed"] for f in table()["fish"] if f["map"] == sea and f["hp"] == hp), None)
    return 209.0 if speed is None else speed * DEFAULTS["speed_unit"] * (sim.HI - sim.LO)


class KnowTheFish(unittest.TestCase):
    """认鱼（fishing_species）与看穿贝壳。"""

    DAY, NIGHT = 3600.0 * 9 + 600, 3600.0 * 9 + 2400

    def test_distance_and_time_of_day_tell_the_species(self):
        from fishing.fishing_species import Book, parse_hp, pick_hp
        self.assertEqual(Book().look(1180, self.NIGHT).speed, 0.95)                               # 鱼表里还有游标多快
        for hp, now, name, skills in ((1180, self.DAY, "裸海蝶", {"blind"}), (1180, self.NIGHT, "七鳃鳗", {"freeze"}), (1500, self.NIGHT, "石蟹", {"shell"}),
                                      (1980, self.NIGHT, "格陵兰睡鲨", {"blind", "shell"})):
            fish = Book().look(hp, now)
            self.assertIn(name, fish.names)
            self.assertEqual(fish.skills, skills)
        self.assertEqual(Book().look(1180, 3600.0 * 9 + 1790).skills, {"blind", "freeze"})      # 快到半点：昼夜两边都算
        self.assertIsNone(Book().look(1234, self.DAY))
        self.assertIsNone(Book().look(1500, self.DAY))                                            # 石蟹只在夜里
        book = Book()
        self.assertGreater(len(book.look(1740, self.DAY).names), 1)                               # 别的海域也有 1740 的普通鱼
        self.assertEqual(book.look(1740, self.DAY).text(), "1740CM")                              # 海域没定：只报血量
        book.look(1180, self.DAY)                                                                 # 钓过冰霜海峡才有的，就知道在哪了
        self.assertEqual(book.look(1740, self.DAY).skills, {"freeze", "shell", "lock"})
        self.assertEqual(book.look(1740, self.DAY).text(), "弗罗斯特（1740CM，会冰冻、锁定、贝壳）")
        self.assertEqual([parse_hp(x) for x in ("1,180CM", "S80CM", "58OCM", "CM", None, "1740cm")], [1180, 580, 580, None, None, 1740])
        # 血条上的竖亮纹会被单独认成一个「1」：逐段看，不接到距离前面（2026-12-26 安卓把 1500、580 读成了 11500、1580）
        for texts, want in ((["1", "1500CM"], 1500), (["1", "580CM"], 580), (["580CM", "1"], 580), (["1,180", "CM"], 1180), (["820CM"], 820), (["1", "CM"], None), ([], None)):
            self.assertEqual(pick_hp(texts), want, texts)

    def test_the_spot_name_on_screen_settles_the_sea_from_the_first_fish(self):
        """待机画面左上角写着海域名：读到了，头一条鱼就报得出名字（2026-12-26 第三轮头三条只报「580CM」）。"""
        from fishing.fishing_species import Book, parse_spot, table
        maps = table()["maps"]
        for text, want in (("烟波湖更改", 1), ("濃霧湖變更M", 1), ("浅岸更改", 2), ("淺海沿岸變更", 2), ("寒霜海峡更改", 3), ("冰霜海峡變更M", 3), ("天空島變更", 7),
                           ("更改", None), ("海", None), ("", None), (None, None)):
            self.assertEqual(parse_spot(text, maps)[0], want, text)
        self.assertEqual(parse_spot("冰霜海峽變更", maps)[1], "寒霜海峡")
        self.assertEqual(Book().look(580, self.DAY).text(), "580CM")                              # 没读到：浅岸白天也有 580 的
        self.assertIsNone(Book().usual())
        book = Book(here=3)
        self.assertEqual(book.look(580, self.DAY).text(), "柳叶鱼／北太平洋海星（580CM）")
        self.assertEqual(book.look(580, self.DAY).skills, frozenset())
        self.assertIsNone(book.look(2600, self.DAY))                                              # 天空岛的鱼：读错了，不认，也不挪地方
        self.assertEqual(book.look(1740, self.DAY).text(), "弗罗斯特（1740CM，会冰冻、锁定、贝壳）")
        normal, spread = book.usual()
        self.assertEqual((normal, round(spread, 3)), (0.93, 0.1))
        late = Book()
        late.look(580, self.DAY)
        late.settle(3)                                                                            # 头一竿开打之后才读到
        self.assertEqual(late.look(580, self.DAY).text(), "柳叶鱼／北太平洋海星（580CM）")

    def test_the_cursor_shows_through_a_shell(self):
        art = shell_art()
        cfg = dict(DEFAULTS, shell_art=art)
        for x in (612.0, 618.0, 625.0):
            image = scene(cursor=x, blue=(640, 760), yellow=(770, 786), shells=[600.0], art=art)
            self.assertIsNone(read_frame(image, DEFAULTS, [u() for u in UNITS]).cursor)
            view = read_frame(image, cfg, [u() for u in UNITS])
            self.assertAlmostEqual(view.cursor, x, delta=2.0)
            self.assertTrue(view.coarse)
        empty = scene(cursor=540.0, blue=(640, 760), yellow=(770, 786), shells=[600.0], art=art)
        self.assertAlmostEqual(read_frame(empty, cfg, [u() for u in UNITS]).cursor, 540.0, delta=1.5)

    def test_the_yellow_zone_under_a_shell_is_not_the_cursor(self):
        """窄黄区被贝壳盖住也透得出一条黄线，比底下的游标还亮：只有白的才是游标（2026-12-26 安卓第 68 竿）。"""
        art = shell_art()
        cfg, before = dict(DEFAULTS, shell_art=art), dict(DEFAULTS, shell_art=art, shell_white=-9.0)
        def see(cfg, **more):
            return read_frame(scene(blue=(640, 760), yellow=(612, 616), shells=[600.0, 700.0], art=art, **more), cfg, [u() for u in UNITS]).cursor
        self.assertAlmostEqual(see(before, cursor=560.0, ghost=True), 613.5, delta=2.0)           # 原先：没有游标也读出一根
        self.assertIsNone(see(cfg, cursor=560.0, ghost=True))
        self.assertAlmostEqual(see(cfg, cursor=718.0), 718.0, delta=2.0)                          # 真游标在另一个贝壳底下
        self.assertIsNone(see(cfg, cursor=560.0, ghost=True, gleam=True))                         # 黄区边上那道白的反光也不是

    def test_a_cursor_that_stops_by_itself_is_frozen_only_on_fish_that_freeze(self):
        for expect in (False, True):
            units = [u() for u in UNITS]
            ice = next(u for u in units if u.name == "freeze")
            ice.expect, ice.born = expect, -4.0                  # 判定条出来五秒了
            seen = ["freeze" in read_frame(scene(cursor=600.0, blue=(640, 760), yellow=(770, 786)), DEFAULTS, units, at=1.0 + 0.03 * i).units for i in range(5)]
            self.assertEqual(seen, [False, False, False, expect, expect])
            ice.reset()
            ice.born = -4.0
            ice.struck(0.9, 600.0, 600.0)                        # 刚出过手：是打中后的停顿
            self.assertFalse(any("freeze" in read_frame(scene(cursor=600.0, blue=(640, 760), yellow=(770, 786)), DEFAULTS, units, at=1.0 + 0.03 * i).units for i in range(20)))

    def test_a_long_pause_in_a_slow_game_is_not_a_freeze(self):
        """游戏跑得慢，打中后的停顿也拖长：照它跑多快放长门槛（2026-12-27 PC 弗罗斯特，出手后 0.93 秒还在停顿里，被当成冻住点了一下空的）。"""
        def first(pace):
            units = [u() for u in UNITS]
            ice = next(u for u in units if u.name == "freeze")
            ice.expect, ice.born, ice.game_pace = True, -4.0, pace
            ice.struck(0.9, 592.0, 600.0)
            for i in range(60):
                if "freeze" in read_frame(scene(cursor=600.0, blue=(640, 760), yellow=(770, 786)), DEFAULTS, units, at=1.0 + 0.03 * i).units:
                    return 1.0 + 0.03 * i - 0.9                                              # 出手后多久当成冻住
        self.assertAlmostEqual(first(1.0), 0.85, delta=0.031)
        self.assertAlmostEqual(first(1.02), 0.85, delta=0.031)                               # 量出来比跑满还快一点的，照跑满算
        self.assertAlmostEqual(first(0.63), 0.85 / 0.63, delta=0.031)

    def test_a_cursor_left_where_it_was_hit_is_frozen(self):
        """换了回合游标还停在上一击停的地方：一开始就冻住了，不等满 freeze_quiet（2026-12-27 弗罗斯特冻在贝壳边上，晚了 0.6 秒，
        最后一击因此落在倒计时归零的当口，没算数）。"""
        def first(renewed, xs, again=None):
            """上一击 0.9 秒出手、停在 600；1.45 秒换了回合。返回头一次当成冻住是第几帧，没有是 None。"""
            units = [u() for u in UNITS]
            ice = next(u for u in units if u.name == "freeze")
            ice.expect, ice.born = True, -4.0
            ice.struck(0.9, 592.0, 600.0)
            for i in range(15):                                                              # 停顿
                self.assertNotIn("freeze", read_frame(scene(cursor=600.0, blue=(640, 760), yellow=(770, 786)), DEFAULTS, units, at=1.0 + 0.03 * i).units)
            if renewed is not None:
                ice.renewed(renewed)
            if again is not None:
                ice.struck(again, 592.0, 600.0)
            for i, x in enumerate(xs):
                if "freeze" in read_frame(scene(cursor=x, blue=(560, 740), yellow=(770, 786)), DEFAULTS, units, at=1.45 + 0.03 * i).units:
                    return i
        self.assertEqual(first(600.0, [600.0] * 20), 0)
        self.assertGreaterEqual(first(None, [600.0] * 20), 10)                               # 不知道换了回合：等满 freeze_quiet
        self.assertIsNone(first(600.0, [514.0 + 7 * i for i in range(20)]))                  # 游标从左端走起来了
        self.assertIsNone(first(600.0, [600.0] * 20, again=1.44))                            # 又打中在同一个地方：是这一击的停顿

    def test_it_is_not_guessed_frozen_before_the_next_freeze_is_due(self):
        """冰冻是解开后歇 5 秒再来：判定条刚出来、刚解开的时候游标停住了，是游戏卡了一下，不去点（2026-12-26 安卓一条鱼多点了两下空的）。"""
        clock = types.SimpleNamespace(t=0.0, taps=0)
        def tap():
            clock.taps += 1
            return clock.t, clock.t + 0.05, True
        io = types.SimpleNamespace(now=lambda: clock.t, tap=tap)
        units = [u() for u in UNITS]
        ice = next(u for u in units if u.name == "freeze")
        ice.expect = True
        def watch(since, count, x):
            """从 since 起连着看 count 帧，游标在 x(第几帧)。返回当成冻住的有几帧。"""
            seen = 0
            for i in range(count):
                clock.t = since + 0.03 * i
                view = read_frame(scene(cursor=x(i), blue=(640, 760), yellow=(770, 786)), DEFAULTS, units, at=clock.t)
                if "freeze" in view.units:
                    seen += 1
                    ice.act(view.units["freeze"], io)
            return seen
        still, walk = (lambda i: 600.0), (lambda i: 604.0 + 7.0 * i)
        self.assertEqual(watch(0.0, 8, still), 0)                                                 # 判定条刚出来
        self.assertEqual(watch(3.0, 8, still), 0)
        self.assertGreater(watch(5.0, 8, still), 0)                                               # 到时候了
        self.assertGreater(clock.taps, 0)
        ice.forget()                                                                              # 放了手，却没见游标走起来：那几下也许没进游戏，照旧再猜
        self.assertGreater(watch(5.6, 8, still), 0)
        ice.forget()
        self.assertEqual(watch(6.0, 6, walk), 0)                                                  # 走起来了：解开了
        self.assertEqual(watch(6.6, 10, still), 0)                                                # 半秒后又停住：不是冰冻
        self.assertGreater(watch(11.3, 8, still), 0)                                              # 再过五秒：又可能是了

    def play(self, seed=20261228, **more):
        from fishing.fishing_species import Book
        book, art = Book(), shell_art()
        book.look = lambda hp, now=None, look=book.look: look(hp, self.NIGHT if hp == 1180 else self.DAY)
        total = dict(thaw=[], under=[], fail=0, miss=0, blind=0, told=[], block=0, results=set())
        rng = np.random.default_rng(seed)
        op = Operator({"press_hold": 0.05, "margin_yellow": 1.2, "shell_art": art if more.pop("through", True) else None}, book=book)
        for _ in range(24):
            game = sim.Game(rng, t_bar=float(rng.uniform(0, 5)), hp=int(rng.integers(8, 12)), shells=art, speed=table_speed(more.get("fish_hp")), **more)
            io = sim.SimIO(game, rng, **PROFILES["pc_1212"])
            out = op.play(io)
            since, nth = None, -1
            for t, what in game.log:
                since, nth = (t, nth + 1) if what == "frozen" else (since, nth)
                if what == "melted" and since is not None:
                    total["thaw"].append(t - since)
                    total["under"] += [t - since] if game.under[nth] else []
            total["fail"] += out["fail"]
            total["miss"] += sum(what == "miss" for _, what in game.log)
            total["block"] += sum(what == "block" for _, what in game.log)
            total["blind"] += out["blind"]
            total["told"] += [s for s in io.samples if "CM" in s]
            total["results"].add(out["result"])
        return total

    def test_ice_under_a_shell_is_thawed_at_once(self):
        """贝壳在场时冻住（弗罗斯特就是这样）：看穿贝壳、又知道它会冰冻，停住就点；看不穿就要等贝壳散开。"""
        game = dict(freeze=(4.6, 3, 5.0), seed=7002)             # 这个种子冻在贝壳底下的次数够多；换几个种子，除了次数别的条件也都成立
        on, off = self.play(fish_hp=1740, **game), self.play(through=False, **game)
        self.assertGreaterEqual(len(on["thaw"]), 15)
        self.assertLess(np.median(on["thaw"]), 0.75)
        self.assertLess(np.percentile(on["thaw"], 90), 1.1)
        self.assertGreaterEqual(min(len(on["under"]), len(off["under"])), 4)             # 冻在贝壳底下的
        self.assertLess(np.median(on["under"]), 0.9)
        self.assertGreater(np.median(off["under"]), np.median(on["under"]) + 0.3)
        self.assertLessEqual(on["fail"], off["fail"] + 2)
        self.assertLessEqual(on["miss"], 3)
        self.assertEqual(on["results"], {"ended"})
        self.assertEqual(len(on["told"]), 24)
        self.assertIn("1740CM", on["told"][0])
        self.assertEqual(on["blind"], 0)                         # 它没有隐形：游标看不见也不盲推

    def test_ice_half_hidden_by_a_shell_is_thawed_too(self):
        """冰贴着贝壳边、被盖住半截：尖顶、旋臂都不成样子，只露着数字，按数字也找得到（2026-12-26 安卓第五轮两条弗罗斯特这样漏掉，
        剩着「1」没人点，各白冻四秒多直到鱼跑）。这几局是从四百多局里挑的：不按数字找，那一条就一直冻到它自己解开。"""
        from fishing.fishing_species import Book
        art = shell_art()

        def thaw(seed, count, **cfg):
            """打 count 条鱼，返回最后一条头一次冰冻冻了几秒。"""
            rng, book = np.random.default_rng(seed), Book(here=3)
            book.look = lambda hp, now=None, look=book.look: look(hp, self.DAY)                  # 弗罗斯特只在白天
            op = Operator({"press_hold": 0.05, "margin_yellow": 1.2, "shell_art": art, **cfg}, book=book)
            for _ in range(count):
                game = sim.Game(rng, t_bar=float(rng.uniform(0, 5)), hp=9, rounds=None, shells=art, freeze=(4.6, 3, 5.0), fish_hp=1740, speed=table_speed(1740))
                op.play(sim.SimIO(game, rng, **PROFILES["pc_1212"]))
            since = next(t for t, what in game.log if what == "frozen")
            return next(t for t, what in game.log if what == "melted" and t > since) - since

        for seed, count in ((402, 1), (710, 1), (905, 2)):
            self.assertGreater(thaw(seed, count, freeze_figure=0), 4.0, seed)
            self.assertLess(thaw(seed, count), 1.5, seed)

    def test_it_does_not_let_go_before_enough_taps(self):
        """停住就接手，点了两下之后冰一直认不出（被贝壳盖着）：没点够三下不放手，不然剩着「1」没人点；点够了还认不出就放。"""
        io = FakeTaps()
        units = [u() for u in UNITS]
        ice = next(u for u in units if u.name == "freeze")
        ice.expect, ice.born, held = True, -6.0, []
        for i in range(45):
            io.t = 1.0 + 0.03 * i
            seen = dict(cursor=600.0) if i < 4 else dict(cursor=600.0, ghost=True)                # 停住 0.1 秒，之后什么都看不见
            view = read_frame(scene(blue=(640, 760), yellow=(770, 786), **seen), DEFAULTS, units, at=io.t)
            if "freeze" in view.units:
                held.append(io.t)
                ice.act(view.units["freeze"], io)
        self.assertEqual(len(io.taps), 3)
        self.assertGreaterEqual(io.taps[2] - io.taps[1], DEFAULTS["freeze_wait"])
        self.assertLess(held[-1], io.taps[2] + 0.1)

    def test_fish_without_skills_are_played_as_before(self):
        total = self.play(fish_hp=580, seed=3)
        self.assertEqual((total["thaw"], total["blind"], total["results"]), ([], 0, {"ended"}))


class Gleam(unittest.TestCase):
    """黄区边上的白色反光：游标看不见的时候会被读成游标（2026-12-26 安卓两轮 5 条鱼，之后整回合不出手）。"""

    def view(self, cursor, t=0.0):
        return View(ring=True, cursor=cursor, blue=(600.0, 700.0), blue_clear=(True, True), yellow=(726.0, 734.0),
                    yellow_clear=True, yellow_edges=(True, True))

    def round(self, upto):
        """游标从 512 起匀速走（每帧 5 px、20 毫秒），走到 upto。返回 (回合, 下一帧的时刻, 最后的位置)。"""
        from fishing.fishing_operator import Carry, Delay, Round
        rnd, x, t = Round(DEFAULTS, Carry(DEFAULTS), Delay(DEFAULTS)), 512.0, 0.0
        while x <= upto:
            rnd.add(self.view(x), t)
            x, t = x + 5.0, t + 0.02
        return rnd, t, x - 5.0

    def test_a_line_at_the_yellow_edge_far_from_the_model_is_not_the_cursor(self):
        rnd, t, last = self.round(653)
        for edge in (725.0, 734.0):
            self.assertTrue(rnd.gleam(self.view(edge), t, last), edge)           # 653 → 734：跳过去的
            self.assertTrue(rnd.gleam(self.view(edge), t, edge), edge)           # 之后一动不动
        self.assertFalse(rnd.gleam(self.view(715.0), t, last))                   # 不挨着黄区的不归它管，照旧由模型去核
        self.assertFalse(rnd.gleam(self.view(None), t, last))

    def test_the_real_cursor_walks_past_the_yellow_edge(self):
        rnd, t, last = self.round(720)
        for _ in range(8):
            x = last + 5.0
            self.assertFalse(rnd.gleam(self.view(x), t, last), x)
            rnd.add(self.view(x), t)
            last, t = x, t + 0.02

    def test_without_a_model_it_must_follow_from_the_frame_before(self):
        from fishing.fishing_operator import Carry, Delay, Round
        rnd = Round(DEFAULTS, Carry(DEFAULTS), Delay(DEFAULTS))
        self.assertTrue(rnd.gleam(self.view(734.0), 0.0, None))
        self.assertTrue(rnd.gleam(self.view(734.0), 0.0, 600.0))
        self.assertFalse(rnd.gleam(self.view(734.0), 0.0, 728.0))

    def test_waiting_for_the_result_it_is_compared_with_the_aim(self):
        """刚出完手：打中了游标真会停在黄区边上（离瞄的位置不远），照认；离瞄的位置太远、或出手之前就在那儿的是反光。"""
        rnd, t, last = self.round(700)
        self.assertFalse(rnd.gleam(self.view(734.0), t, 734.0, aim=730.0))
        self.assertTrue(rnd.gleam(self.view(734.0), t, 734.0, aim=660.0))
        rnd.glint = 734.0
        self.assertTrue(rnd.gleam(self.view(734.0), t, 734.0, aim=730.0))

    def test_switched_off(self):
        rnd, t, last = self.round(653)
        rnd.cfg = dict(DEFAULTS, gleam_edge=None)
        self.assertFalse(rnd.gleam(self.view(734.0), t, last))

    def test_invisible_cursor_fish_keep_striking_with_the_gleam_on(self):
        """整条鱼：游标隐形时反光一直在。不核的话它被当成游标、模型作废，隐形的回合都不出手，挨 FAIL。"""
        game = dict(ghost=(1.5, 2.2, 4.0), gleam=True)
        on = play_many("adb", 30, seed=20261226, **game)
        off = play_many("adb", 30, seed=20261226, cfg={"gleam_edge": None}, **game)
        self.assertLess(on["fail"], 0.5 * off["fail"])
        self.assertLessEqual(on["bad"] / max(1, on["taps"]), 0.05)
        self.assertTrue(any("gleam" in line for line in on["lines"]))

    def test_plain_fish_are_not_touched(self):
        """游标看得见的鱼：反光在不在都一样打，留痕里几乎不出现 gleam。"""
        on = play_many("adb", 20, seed=20261226, gleam=True)
        frames = [line for line in on["lines"] if line["k"] == "f"]
        self.assertLess(sum("gleam" in line for line in frames), 0.003 * len(frames))
        self.assertEqual(on["fail"], 0)
        self.assertEqual(on["bad"], 0)


class InvisibleCursor(unittest.TestCase):
    """隐形指针：到了时候，从刷新回合那一刻起游标整根看不见两秒多，色区照常。"""

    NODES = {"adb": {"margin": 1.5, "margin_yellow": 1.2, "yellow_squeeze": 0.6, "yellow_min": 2, "yellow_halo": 5.5,
                     "frame_at": 0.25, "fit_frames": 24, "speed_blend": True},
             "pc_1212": {"margin": 2.0, "margin_yellow": 1.2, "yellow_squeeze": 0.6, "yellow_min": 2, "yellow_halo": 4.5, "press_hold": 0.05,
                         "frame_at": 0.5, "fit_frames": 24, "speed_blend": True, "squeeze_wait": True}}

    def play(self, profile, more=None, ghost=(2.0, 2.2, 5.0), **game):
        return play_many(profile, 40, seed=20261216, cfg=dict(self.NODES[profile], **(more or {})), ghost=ghost, halo=6.0, **game)

    def blind_taps(self, total):
        """盲推着出的每一击：(瞄的哪区, 出的什么字, 那次选择)。"""
        out, armed = [], None
        for line in total["lines"]:
            if line["k"] == "pick" and line["then"] == "tap":
                armed = line
            elif line["k"] == "res" and armed:
                if armed.get("blind"):
                    out.append((armed["zone"], line["text"], armed))
                armed = None
        return out

    def test_unseen_rounds_are_played_blind(self):
        """不盲推：隐身的回合一眼没见到游标，整回合不出手、挨 FAIL。盲推：照常打，蓝区为主，黄区留得出余量才打。"""
        early = (1.0, 2.2, 4.0)                      # 这些鱼三五击就钓上：隐身早点来，样本才够
        for profile in ("adb", "pc_1212"):
            off = self.play(profile, {"blind_after": None}, ghost=early)
            on = self.play(profile, ghost=early)
            self.assertEqual(set(on["results"]), {"ended"}, profile)
            self.assertEqual(on["early"], 0, profile)
            ghosts = sum(what == "ghost" for log in off["logs"] for _, what in log)
            self.assertGreaterEqual(ghosts, 12, profile)
            self.assertGreaterEqual(off["fail"], 0.8 * ghosts, profile)          # 每次隐身差不多都挨一次 FAIL
            self.assertLessEqual(on["fail"], 0.2 * off["fail"], profile)
            taps = self.blind_taps(on)
            self.assertGreaterEqual(len(taps), 12, profile)
            self.assertFalse(self.blind_taps(off), profile)
            missed = [one for one in taps if one[1] not in ("hit", "crit")]
            self.assertLessEqual(len(missed), 0.1 * len(taps), (profile, [(z, x) for z, x, _ in missed]))
            self.assertFalse([one for one in taps if one[2].get("squeezed")], profile)   # 盲推不用瞄正中硬点的那几档
            self.assertLess(on["seconds"], off["seconds"], profile)
            ends = [line for line in on["lines"] if line["k"] == "end"]
            self.assertEqual(sum(line["blind"] for line in ends), sum(1 for line in on["lines"] if line["k"] == "pick" and line["then"] == "tap" and line.get("blind")))

    def test_narrow_yellow_is_left_alone_when_blind(self):
        """黄区只有 7–8 px 的鱼：看得见时瞄正中打它；盲推时两头的余量留不出就不碰它，打蓝区（偏出去落在蓝区里的那种除外）。"""
        on = self.play("adb", rounds=None, yellow=(7.0, 8.5))
        taps = self.blind_taps(on)
        self.assertGreaterEqual(len(taps), 12)
        self.assertGreater(sum(zone == "blue" for zone, _, _ in taps), 0.4 * len(taps))
        lone = [one for one in taps if one[0] == "yellow" and not one[2].get("backed") and one[2].get("tier") != "wide"]
        self.assertFalse(lone)
        self.assertLessEqual(sum(text not in ("hit", "crit") for _, text, _ in taps), 0.1 * len(taps))

    def test_cursor_that_peeks_and_vanishes(self):
        """刷新回合后游标露面 60 毫秒就不见：从见到的那几帧接着推（留痕里盲推那一项是 0），不用估起点。"""
        on = self.play("adb", ghost=(2.0, 2.2, 5.0, 0.06), rounds=None)       # 色区自己随机摆：有没有那份实测回合的数据都一样
        taps = self.blind_taps(on)
        self.assertGreaterEqual(len(taps), 6)
        self.assertLessEqual(sum(text not in ("hit", "crit") for _, text, _ in taps), 0.1 * len(taps))
        marks = [line["blind"] for line in on["lines"] if line["k"] == "f" and "blind" in line]
        self.assertGreater(sum(mark == 0 for mark in marks), 0.5 * len(marks))
        self.assertEqual(set(on["results"]), {"ended"})

    def test_cursor_behind_something_is_not_called_invisible(self):
        """游标只是被墨、牙口、不明的东西挡着：不算隐形，不改盲推（那些原来就有各自的办法）。"""
        for game in (dict(ink=True), dict(teeth=True), dict(odd=(520.0, 600.0))):
            total = play_many("pc_aug", 20, seed=20261216, **game)
            blind = [line for line in total["lines"] if line["k"] == "pick" and line.get("blind") and line["then"] == "tap"]
            self.assertLessEqual(len(blind), 0.03 * max(1, total["taps"]), game)


class BlueClock(unittest.TestCase):
    """会隐形的鱼（裸海蝶、格陵兰睡鲨）：看不见游标时拿蓝区当钟，照它还剩多宽算游标在哪（blue_clock）。"""

    SPEED, WIDE, MID = 0.95, 150.0, 650.0                        # 裸海蝶；它的蓝区起始宽、正中
    SPAN = DEFAULTS["turn"][1] - DEFAULTS["turn"][0]
    V = SPEED * DEFAULTS["speed_unit"] * SPAN

    def view(self, age, seen=True, clear=(True, True), cut=0.0, **more):
        """回合开始 age 秒（游戏自己的钟，卡住时不走）的一帧：读数都取整。cut：蓝区右头被遮掉多少像素。"""
        half = (self.WIDE - DEFAULTS["blue_clock"] * self.SPAN * age) / 2.0
        return View(ring=True, cursor=float(round(self.where(age))) if seen else None, blue=(round(self.MID - half), round(self.MID + half - cut)), blue_clear=clear, **more)

    def where(self, age):
        s = self.V * age % (2 * self.SPAN)
        return DEFAULTS["turn"][0] + (s if s <= self.SPAN else 2 * self.SPAN - s)

    def carry(self, ratio=None):
        """一条看得见游标打过一个回合的鱼。"""
        carry = Carry(dict(DEFAULTS, speed_blend=True))
        carry.ratio = DEFAULTS["blue_clock"] / (DEFAULTS["speed_unit"] * self.SPEED)
        carry.known, carry.sure = (self.V, 2.0), True
        rnd = Round(carry.cfg, carry, Delay(carry.cfg))
        for i in range(30):
            rnd.add(self.view(0.03 * i), 0.03 * i)
        return carry

    def unseen(self, carry, origin=(10.0, 0.015)):
        rnd = Round(carry.cfg, carry, Delay(carry.cfg))
        rnd.origin = origin
        return rnd

    def test_the_blue_zone_tells_where_an_unseen_cursor_is(self):
        """一眼没见过游标的回合：头一帧起就算得出它在哪，折返之后也对；游戏卡住时两样一起停，照样对——按时间盲推会差出几十像素。"""
        carry = self.carry()
        self.assertAlmostEqual(carry.brim(), self.WIDE, delta=1.0)
        rnd = self.unseen(carry)
        for i in range(55):
            t, age = 10.0 + 0.03 * i, 0.03 * i - (0.15 if i >= 20 else 0.0)                  # 第 20 帧起，游戏卡了 0.15 秒
            if 0.45 <= age < 0.6:
                continue
            x = rnd.by_blue(self.view(age, seen=False), t)
            self.assertAlmostEqual(x, self.where(age), delta=4.0, msg=i)
        self.assertGreater(abs(rnd.expect(t) - self.where(age)), 25.0)

    def test_one_clear_end_is_enough_once_the_middle_is_known(self):
        """右头钻到贝壳底下：断口就在贝壳边上，读着像蓝区真的边（安卓、PC 都有）。挨着贝壳的边不算看得清，按正中折算；正中没看全过就不算。"""
        shell = {"shell": [(self.MID + 40, self.MID + 82)]}
        rnd = self.unseen(self.carry())
        self.assertIsNone(rnd.by_blue(self.view(0.05, seen=False, cut=33.0, units=shell), 10.05))
        rnd = self.unseen(self.carry())
        for i in range(3):
            rnd.by_blue(self.view(0.03 * i, seen=False), 10.0 + 0.03 * i)
        for i in range(3, 8):
            age = 0.03 * i
            x = rnd.by_blue(self.view(age, seen=False, cut=self.WIDE / 2 - 37.0 - DEFAULTS["blue_clock"] * self.SPAN * age / 2, units=shell), 10.0 + age)
            self.assertAlmostEqual(x, self.where(age), delta=6.0)

    def test_a_zone_that_shrinks_faster_than_time_is_not_trusted(self):
        """被刚冒出来的贝壳遮掉一截、还没认出是贝壳：蓝区凭空窄了几十像素。收得比时间还快就是假的，那几帧不用；散开了接着用。"""
        rnd = self.unseen(self.carry())
        self.assertIsNotNone(rnd.by_blue(self.view(0.03, seen=False), 10.03))
        for age in (0.06, 0.09, 0.12):
            self.assertIsNone(rnd.by_blue(self.view(age, seen=False, cut=30.0), 10.0 + age))
        self.assertAlmostEqual(rnd.by_blue(self.view(0.15, seen=False), 10.15), self.where(0.15), delta=4.0)
        self.assertIsNone(rnd.by_blue(self.view(0.0, seen=False), 10.2))                      # 又变宽了：换了回合还没认出来

    def test_without_a_start_it_must_agree_with_a_sighting_first(self):
        rnd = self.unseen(self.carry(), origin=None)
        self.assertIsNone(rnd.by_blue(self.view(0.5, seen=False), 10.5))
        self.assertIsNotNone(rnd.by_blue(self.view(0.53), 10.53))
        self.assertAlmostEqual(rnd.by_blue(self.view(0.56, seen=False), 10.56), self.where(0.56), delta=4.0)
        rnd = self.unseen(self.carry(), origin=None)                                          # 蓝区几乎是满的：回合刚开始，不用等
        self.assertAlmostEqual(rnd.by_blue(self.view(0.04, seen=False), 10.04), self.where(0.04), delta=4.0)

    def test_only_fish_that_hide_and_do_nothing_worse_use_it(self):
        """冰冻、锁定、变速会让游标和蓝区走岔：会这些的不用。表不对、鱼认错了，各帧对不拢，也不用。"""
        from fishing.fishing_species import Book
        op, day, night = Operator({"speed_blend": True}), 3600.0 * 9 + 600, 3600.0 * 9 + 2400
        for hp, now, use in ((1180, day, True), (1180, night, False), (1180, 3600.0 * 9 + 1790, False), (1980, night, True), (580, day, False), (1740, day, False), (1500, night, False)):
            op.know(Book(here=3).look(hp, now))
            self.assertEqual(op.carry.ratio is not None, use, (hp, now))
        op.know(None)
        self.assertIsNone(op.carry.ratio)
        off = Operator({"speed_blend": True, "blue_clock": None})
        off.know(Book(here=3).look(1180, day))
        self.assertIsNone(off.carry.ratio)
        carry = self.carry()
        carry.pairs = [(wide, path * 1.4) for wide, path in carry.pairs]
        self.assertIsNone(carry.brim())

    def test_a_reading_at_the_yellow_edge_is_checked_against_it(self):
        """知道游标该在哪，黄区边上的反光一比就知道；真游标路过那儿照认。"""
        rnd = self.unseen(self.carry())
        zones = dict(yellow=(700.0, 708.0), yellow_clear=True)
        self.assertTrue(rnd.gleam(self.view(0.3, seen=False, **zones).__class__(cursor=708.0, **zones), 10.3, 700.0, clock=612.0))
        self.assertFalse(rnd.gleam(View(cursor=708.0, **zones), 10.3, None, clock=705.0))
        self.assertTrue(rnd.gleam(View(cursor=708.0, **zones), 10.3, None, aim=704.0, clock=640.0))      # 刚瞄着黄区出完手：也不会被当成停在那儿

    def play(self, hp=1180, count=14, seed=20261229, **more):
        from fishing.fishing_species import Book
        cfg = {"margin_yellow": 1.2, "yellow_squeeze": 0.6, "yellow_min": 2, "yellow_halo": 4.5, "press_hold": 0.05, "frame_at": 0.5, "fit_frames": 24, "speed_blend": True,
               "squeeze_wait": True, "shell_art": shell_art(), **more.pop("cfg", {})}
        rng, book = np.random.default_rng(seed), Book(here=3)
        book.look = lambda hp, now=None, look=book.look: look(hp, 3600.0 * 9 + (2400 if hp == 1980 else 600))
        op, total = Operator(cfg, book=book), dict(caught=0, fail=0, unseen=[], lines=[], results=set(), hidden=dict(crit=0, hit=0, miss=0))
        for _ in range(count):
            game = sim.Game(rng, t_bar=float(rng.uniform(0, 5)), hp=16, rounds=None, yellow=(5.0, 7.0), halo=5.0, ghost=(3.0, 3.0, 6.0), gleam=True, fish_hp=hp,
                            speed=table_speed(hp), shells=shell_art() if hp == 1980 else None)
            io = sim.SimIO(game, rng, **PROFILES["pc_1212"], **more)
            total["results"].add(op.play(io)["result"])
            total["caught"] += game.result == "caught"
            total["fail"] += sum(what == "fail" for _, what in game.log)
            ghosts = [t for t, what in game.log if what == "ghost"]
            for t, what in game.log:
                if what in total["hidden"] and any(g <= t <= g + 3.0 for g in ghosts):
                    total["hidden"][what] += 1
            pick = None
            for line in io.lines:
                if line["k"] == "pick" and line["then"] == "tap":
                    pick = line
                elif line["k"] == "res" and pick:
                    if pick.get("clock") or pick.get("blind"):
                        total["unseen"].append((pick["zone"], line["text"], bool(pick.get("clock"))))
                    pick = None
            total["lines"] += io.lines
        return total

    def test_hidden_rounds_are_played_as_if_seen(self):
        """裸海蝶整局：照蓝区算着打，隐形时也多半瞄黄区、一下不点空；关掉它（照旧盲推）黄区打得少。"""
        on, off = self.play(seed=52), self.play(seed=52, cfg={"blue_clock": None})
        self.assertEqual(on["results"], {"ended"})
        self.assertEqual(on["caught"], 14)
        self.assertLessEqual(on["fail"], 1)                                                    # 一百四十条鱼合起来 3 次
        clocked = [one for one in on["unseen"] if one[2]]
        self.assertGreaterEqual(len(clocked), 20)
        self.assertFalse([one for one in clocked if one[1] == "miss"])
        share = [one["hidden"]["crit"] / (one["hidden"]["crit"] + one["hidden"]["hit"]) for one in (on, off)]
        self.assertGreater(share[0], share[1] + 0.1)                                          # 四十多条鱼合起来是 0.50 对 0.31
        self.assertLessEqual(on["hidden"]["miss"], off["hidden"]["miss"])
        self.assertFalse(any("clock" in line for line in off["lines"]))
        ends = [line for line in on["lines"] if line["k"] == "end"]
        self.assertEqual(sum(line["blind"] for line in ends), sum(1 for line in on["lines"] if line["k"] == "pick" and line["then"] == "tap" and (line.get("blind") or line.get("clock"))))

    def test_hidden_rounds_with_shells(self):
        """格陵兰睡鲨：隐形又带贝壳。看得见一头就算得出；打中之后认得出换了回合，不干等。"""
        on, off = self.play(1980, count=12), self.play(1980, count=12, cfg={"blue_clock": None})
        self.assertEqual(on["results"], {"ended"})
        self.assertLessEqual(on["fail"], off["fail"])
        self.assertLessEqual(sum(text == "miss" for _, text, _ in on["unseen"]), 0.08 * len(on["unseen"]))
        self.assertLess(max(self.waits(on)), DEFAULTS["pause_max"] + 0.2)
        self.assertLess(np.percentile(self.waits(on), 90), 0.7)                               # 改之前九成要 1.3 秒、最长 2.9 秒

    def waits(self, total):
        """每次打中之后，过了多久认出新回合（秒）。"""
        out, since = [], None
        for line in total["lines"]:
            if line["k"] == "res" and line["text"] in ("hit", "crit"):
                since = line["got"]
            elif line["k"] in ("f", "end") and since is not None and ("rnd" in line or line["k"] == "end"):
                if line["k"] == "f":
                    out.append(line["got"] - since)
                since = None
        return out


class PauseAfterHit(unittest.TestCase):
    """打中后的停顿里认新回合：画面是定格的，色区变了样就是换了。数字都是 2026-12-26 安卓五轮实机的。"""

    CFG = dict(DEFAULTS, turn=[482, 856])

    def view(self, blue, clear, yellow=None, shells=(), cursor=None, unknown=()):
        return View(ring=True, cursor=cursor, blue=blue, blue_clear=clear, yellow=yellow, yellow_clear=yellow is not None, units={"shell": list(shells)} if shells else {}, unknown=list(unknown))

    def round(self, yellow=None):
        rnd = Round(self.CFG, Carry(self.CFG), Delay(self.CFG))
        rnd.yellow, rnd.yellow_sure = yellow, yellow is not None
        return rnd

    def test_a_new_round_is_noticed_without_the_cursor(self):
        """睡鲨隐形、色区的边又被贝壳盖着：原先这几次都没认出来，白等 0.6–2.6 秒。"""
        cases = (  # 停住那一帧：蓝、清不清楚、贝壳、游标；这回合的黄区 → 换了回合的头一帧
            (((743, 777), (False, True), None, [(526, 576), (693, 743)], 758.5), None, ((577, 678), (False, True), (776, 780), [(526, 578), (692, 742)])),
            (((543, 613), (True, False), (800, 803), [(613, 665), (677, 728)], 566.0), (800, 803), ((577, 676), (True, False), None, [(613, 665), (675, 728)])),
            (((656, 732), (True, False), None, [(490, 541), (732, 782)], 700.0), None, ((569, 678), (False, True), (744, 747), [(518, 568)])),
            (((657, 693), (True, False), (761, 764), [(505, 556), (693, 745)], 681.5), (761, 764), ((745, 840), (False, True), None, [(505, 556), (695, 745)])),
            (((554, 663), (True, True), (806, 809), [], 573.5), (806, 809), ((541, 658), (False, True), None, [(490, 541), (585, 637), (696, 746)])))
        for before, yellow, after in cases:
            then, now = self.view(*before), self.view(*after)
            rnd = self.round(yellow)
            self.assertFalse(rnd.restarted(now, then.cursor), after)                         # 光看游标与「往外挪」：认不出
            self.assertTrue(rnd.restarted(now, then.cursor, then), after)
            still = self.view(*before[:4])                                                   # 画面没动、只是游标看不见了
            self.assertFalse(rnd.restarted(still, then.cursor, then), before)

    def test_what_is_not_a_new_round(self):
        then = self.view((601, 667), (True, True), (720, 727), cursor=640.0)
        rnd = self.round((720, 727))
        for now in (self.view((601, 667), (True, True), (720, 727), cursor=640.0), self.view((602, 666), (True, True), (720, 727)),
                    self.view((601, 667), (True, True), None, shells=[(700, 750)]),          # 黄区不见了，是被贝壳盖着
                    self.view((802, 819), (True, True), (720, 727), cursor=640.0),           # 停顿收尾那块蓝光：游标还停在原处
                    self.view((802, 819), (False, False), (720, 727))):
            self.assertFalse(rnd.restarted(now, 640.0, then), now)
        near = self.view((601, 667), (True, True), (532, 537), cursor=537.0)                 # 黄区挪了窝：换了回合；光看左边那根反光不算
        self.assertTrue(rnd.restarted(near, 640.0, then))
        glint = self.round((532, 537))
        self.assertFalse(glint.restarted(near, 640.0, self.view((601, 667), (True, True), (532, 537), cursor=640.0)))

    def test_a_yellow_zone_that_was_just_hit_goes_dark(self):
        """打中的黄区会暗下去，整段停顿都读不到：不是换了回合（2026-12-27 裸海蝶，隐形的游标在结果那一帧还没显出来，切早了 0.1 秒，照旧色区出手点空）。"""
        rnd = self.round((624, 631))
        then = self.view((677, 777), (True, True), unknown=[(621, 637)])                     # 结果那一帧：没读到游标，黄区已经暗了
        for now in (self.view((677, 777), (True, True), cursor=635.0, unknown=[(867, 876)]), self.view((677, 777), (True, True))):
            self.assertFalse(rnd.restarted(now, 628.2, then, True), now)
            self.assertFalse(rnd.restarted(now, 590.0, then, True), now)                     # 瞄的地方离黄区远也一样
            self.assertTrue(rnd.restarted(now, 590.0, then), now)                            # 打中的不是黄区：它没了就是换了回合
        moved = self.view((654, 785), (True, True), (658, 666))
        self.assertTrue(rnd.restarted(moved, 628.2, then, True))                             # 别处冒出黄区：换了回合

    def test_a_wide_yellow_zone_half_under_the_cursor_is_the_same_zone(self):
        """宽黄区打中后游标停在它一头，只剩另一头几列露着：不是换了回合（PC 2026-12-27，640CM 的鱼，CRITICAL 因此记成了偏）。"""
        rnd = self.round((589, 602))
        blue = ((567, 682), (True, True))
        for now in (self.view(*blue, (598, 602), cursor=588.5), self.view(*blue, (598, 602)), self.view(*blue, (589, 593), cursor=602.5), self.view(*blue, (597, 602), cursor=588.0)):
            self.assertFalse(rnd.changed(now), now)
            self.assertFalse(rnd.restarted(now, 588.5), now)
            rnd._zones(now, 1.0)
            self.assertEqual(rnd.yellow, (589, 602))                                         # 记着的还是看全过的那一块
        rnd._zones(self.view(*blue, (590, 602)), 1.1)
        self.assertEqual(rnd.yellow, (590, 602))                                             # 差一两列的照常更新
        for there in ((690, 703), (598, 611), (580, 593), (575, 602)):
            self.assertTrue(rnd.changed(self.view(*blue, there)), there)                     # 有一头伸到外面去了：是另一块

    def test_a_shell_that_leaves_does_not_make_a_new_round(self):
        """蓝区的一头断在贝壳边上、却标着看得清：停顿里贝壳散了，蓝区「变宽」，不是换了回合（数字是 PC 2026-12-16 那一次的）。"""
        rnd = self.round((751, 754))
        then = self.view((657, 670), (True, True), shells=[(571, 610), (672, 713)], cursor=752.0)
        rnd._zones(then, 12.16)
        self.assertFalse(rnd.restarted(self.view((657, 685), (True, True), cursor=752.0), 752.0, then, True))
        self.assertTrue(rnd.restarted(self.view((601, 719), (True, True), (644, 648), cursor=513.0), 752.0, then, True))

    def test_a_stop_that_was_not_seen_is_only_where_it_was_aimed(self):
        """结果那一帧没读到游标，记的停点是瞄的位置，和真停的地方差得多些（实测最大 23 px）：露面之后别当成它挪了窝。"""
        rnd = self.round((720, 727))
        zones = ((640, 700), (True, True), (720, 727))
        unseen, seen = self.view(*zones), self.view(*zones, cursor=530.0)
        late = self.view(*zones, cursor=510.0)                                               # 离左端不远：按 6 px 算就成了「回到出发点」
        self.assertFalse(rnd.restarted(late, 530.0, unseen))
        self.assertTrue(rnd.resting(late, 530.0, unseen))
        self.assertTrue(rnd.restarted(late, 530.0, seen))
        self.assertTrue(rnd.restarted(self.view(*zones, cursor=490.0), 640.0, unseen))       # 真回到了出发点

    def test_only_a_frame_that_shows_the_pause_counts_as_still_paused(self):
        then = self.view((601, 667), (True, True), (720, 727), cursor=640.0)
        rnd = self.round((720, 727))
        self.assertTrue(rnd.resting(self.view((900, 901), (False, False), None, cursor=640.0), 640.0, then))
        self.assertTrue(rnd.resting(self.view((601, 667), (True, True)), 640.0, then))
        self.assertTrue(rnd.resting(self.view((640, 667), (False, False), (720, 727)), 640.0, then))
        self.assertFalse(rnd.resting(self.view((540, 667), (False, True), None, shells=[(490, 540)]), 640.0, then))      # 只有一头在原处：新回合的边收着收着会路过那儿
        self.assertFalse(rnd.resting(self.view((640, 660), (False, False), None, shells=[(600, 640), (660, 700)]), 640.0, then))

    def test_a_stop_on_a_shell_is_not_a_hit(self):
        """点在贝壳上：贝壳正中闪一道不动的白线，比真游标还宽。不当成「游标停住了＝打中」，真游标接着走、接着打（安卓五轮误当成打中 3 次）。"""
        class Missed(sim.Game):
            def _click(self, t):
                shells = self.covered(t)
                if shells and t - self.t_bar > 4.5 and not any(what == "block" for _, what in self.log):     # 贝壳出来 0.4 秒之后的头一下，落在了贝壳上
                    self.ref = (t, shells[1] + 20.0 - sim.LO)
                super()._click(t)
        art, blocks = shell_art(), 0
        for seed in range(5):
            rng = np.random.default_rng(seed)
            game = Missed(rng, t_bar=1.0, hp=10, rounds=None, shells=art, speed=209.0)
            io = sim.SimIO(game, rng, **PROFILES["pc_1212"])
            zero = io.t
            self.assertEqual(Operator({"press_hold": 0.05, "margin_yellow": 1.2, "shell_art": art}).play(io)["result"], "ended")
            first = next((t - zero for t, what in game.log if what == "block"), None)
            if first is not None:
                blocks += 1
                told = [line["text"] for line in io.lines if line["k"] == "res" and first < line["got"] < first + 0.45]
                self.assertEqual(told, ["block"], seed)
        self.assertGreaterEqual(blocks, 3)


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


class SpeedBlend(unittest.TestCase):
    """速度与这条鱼前几个回合的合并（speed_blend）：各按把握加权；差得多（变速）就只信本回合；换了鱼从头攒。"""

    def feed(self, carry, points):
        cfg = carry.cfg
        rnd = Round(cfg, carry, Delay(cfg))
        for t, x in points:
            rnd.add(View(ring=True, cursor=x), t)
        return rnd

    def carry(self, blend=True, speeds=(200.0, 200.6, 199.5), **cfg):
        carry = Carry({**DEFAULTS, "speed_blend": blend, **cfg})
        carry.speed, carry.noise = speeds[-1], 1.5               # 读数的抖动已经学到了平时的水平
        carry.fish = [(v, 4.0) for v in speeds]
        return carry

    # 头三四帧：读数带着两三个像素的出入，单看这几帧量出来是 223 px/s（真的是 200）
    ROUGH = [(0.00, 520.0), (0.03, 527.5), (0.06, 531.5), (0.09, 540.5)]

    def test_off_by_default_only_this_round_counts(self):
        self.assertFalse(DEFAULTS["speed_blend"])
        rnd = self.feed(self.carry(blend=False), self.ROUGH)
        self.assertGreater(rnd.speed()[0], 215.0)

    def test_rough_measurement_leans_on_earlier_rounds(self):
        rnd = self.feed(self.carry(), self.ROUGH)
        self.assertTrue(rnd.measured)
        self.assertAlmostEqual(rnd.speed()[0], 200.0, delta=3.0)
        self.assertGreater(rnd.raw[0], 215.0)                    # 本回合自己量到的照原样留着，留给后面的回合
        self.assertLess(rnd.speed()[1], rnd.raw[1])              # 合并之后把握比单靠本回合大

    def test_a_long_look_counts_for_more(self):
        """本回合看得越久，自己量的说话越算数（这条鱼其实是 204，前几回合量的是 200）。"""
        points = [(0.03 * i, 520.0 + 204.0 * 0.03 * i) for i in range(21)]
        short = self.feed(self.carry(), points[:4])
        half = self.feed(self.carry(), points[:12])
        full = self.feed(self.carry(fit_frames=24), points)
        self.assertLess(short.speed()[0], 200.5)
        self.assertGreater(half.speed()[0], short.speed()[0])
        self.assertGreater(full.speed()[0], 202.0)               # 看满 0.6 秒：本回合量的已经占了大头
        self.assertTrue(short.blend and half.blend and full.blend)

    def test_a_changed_speed_is_not_pulled_back(self):
        """技能让游标变速：本回合量的和前几回合差得远，只信本回合；回合结束时前面攒的作废。"""
        carry = self.carry()
        points = [(0.03 * i, 520.0 + 300.0 * 0.03 * i) for i in range(12)]
        self.assertAlmostEqual(self.feed(self.carry(), points[:3]).speed()[0], 300.0, delta=2.0)   # 第三帧就认出来，和不合并时一样快
        rnd = self.feed(carry, points)
        self.assertAlmostEqual(rnd.speed()[0], 300.0, delta=2.0)
        self.assertLess(carry.noise, 2.0)                        # 没把「模型不对」学成读数的抖动
        carry.keep(rnd)
        self.assertEqual(len(carry.fish), 1)
        self.assertAlmostEqual(carry.prior()[0], 300.0, delta=2.0)

    def test_rounds_that_agree_pile_up(self):
        carry = self.carry()
        rnd = self.feed(carry, [(0.03 * i, 520.0 + 201.0 * 0.03 * i) for i in range(12)])
        carry.keep(rnd)
        self.assertEqual(len(carry.fish), 4)
        self.assertLess(carry.prior()[1], 4.0)                   # 攒得越多把握越大，但不好于 speed_drift
        self.assertGreaterEqual(carry.prior()[1], DEFAULTS["speed_drift"])

    def test_speed_change_noticed_inside_a_round_stops_the_blending(self):
        carry = self.carry()
        points = [(0.03 * i, 520.0 + 200.0 * 0.03 * i) for i in range(8)]
        x0, t0 = points[-1][1], points[-1][0]
        points += [(t0 + 0.03 * i, x0 + 320.0 * 0.03 * i) for i in range(1, 12)]     # 第 8 帧起加速
        rnd = self.feed(carry, points)
        self.assertFalse(rnd.blend)
        self.assertAlmostEqual(rnd.speed()[0], 320.0, delta=6.0)

    def test_a_new_fish_starts_from_scratch(self):
        rng = np.random.default_rng(5)
        op = Operator({"speed_blend": True})
        for i in range(2):
            op.carry.fish = [(999.0, 1.0)]                       # 上一条鱼留下的
            game = sim.Game(rng, t_bar=1.0, hp=3)
            io = sim.SimIO(game, rng, **PROFILES["pc_1212"])
            self.assertEqual(op.play(io)["result"], "ended")
            self.assertTrue(op.carry.fish)
            self.assertTrue(all(v < 400.0 for v, _ in op.carry.fish))
            lines = [line for line in io.lines if line["k"] == "f" and "vr" in line]
            self.assertTrue(lines)                               # 留痕里带着本回合自己量到的速度

    def test_whole_fish_land_closer(self):
        """整局：取帧时刻带着出入的档位上，合并之后各击量到的 delay 贴得更近（落点更准），打法不变差。"""
        off = play_many("pc_1212", 40, seed=20261213, cfg={"frame_at": 0.5})
        on = play_many("pc_1212", 40, seed=20261213, cfg={"frame_at": 0.5, "speed_blend": True})
        self.assertEqual(set(on["results"]), {"ended"})
        self.assertLessEqual(on["bad"], off["bad"] + 2)
        self.assertGreaterEqual(on["crit"], 0.9 * off["crit"])
        self.assertLess(on["op"].delay.spread(), off["op"].delay.spread() + 0.001)


class Hitch(unittest.TestCase):
    """机器忙、游戏一卡一卡的（2026-12-26 安卓第三轮后半段）：不会变速的鱼，读数对不上只重定位置、不丢速度；速度照鱼表、照这会儿游戏跑得多快。"""

    NEW = {"margin": 1.5, "margin_yellow": 1.2, "yellow_squeeze": 0.6, "yellow_halo": 5.5, "fit_frames": 24, "speed_blend": True}
    OLD = {"margin": 1.5, "margin_yellow": 1.2, "yellow_squeeze": 0.6, "yellow_halo": 3}

    def feed(self, points, steady=True, known=(217.0, 2.0)):
        cfg = {**DEFAULTS, **self.NEW}
        carry = Carry(cfg)
        carry.known, carry.sure, carry.speed, carry.noise = known, True, known[0], 1.5
        rnd = Round(cfg, carry, Delay(cfg))
        rnd.steady = steady
        for t, x in points:
            rnd.add(View(ring=True, cursor=x), t)
        return rnd

    def stalled(self, long=0.06, speed=217.0):
        """匀速走，第 8 帧起整个往后错了 long 秒，之后照原来的速度走。"""
        return [(0.03 * i, 520.0 + speed * (0.03 * i - (long if i >= 8 else 0.0))) for i in range(16)]

    def test_a_stall_moves_the_position_and_leaves_the_speed(self):
        points = self.stalled()
        rnd = self.feed(points)
        self.assertEqual(rnd.hitches, 1)
        self.assertAlmostEqual(rnd.speed()[0], 217.0, delta=3.0)
        self.assertAlmostEqual(float(rnd.where(points[-1][0] + 0.15)), points[-1][1] + 217.0 * 0.15, delta=2.0)
        self.assertTrue(rnd.blend)

    def test_a_fish_that_changes_speed_is_still_measured_afresh(self):
        """会变速的（龙卷、麻痹，或不知道是什么鱼）：对不上照旧当变速，丢掉旧的速度。"""
        points = [(0.03 * i, 520.0 + 217.0 * 0.03 * i) for i in range(8)]
        points += [(points[7][0] + 0.03 * i, points[7][1] + 1.8 * 217.0 * 0.03 * i) for i in range(1, 8)]
        rnd = self.feed(points, steady=False)
        self.assertEqual(rnd.hitches, 0)
        self.assertAlmostEqual(rnd.speed()[0], 1.8 * 217.0, delta=12.0)

    def test_the_pace_of_the_game_is_learnt_from_whole_rounds(self):
        """游戏只跑到平时的八成五：一回合回合学下来；冻住的那一阵不算，差得离谱的不收。"""
        cfg = {**DEFAULTS, **self.NEW}
        carry = Carry(cfg)
        carry.known, carry.sure = (217.0, 2.0), True
        self.assertEqual(carry.pace(), 1.0)
        for _ in range(4):
            rnd = Round(cfg, carry, Delay(cfg))
            rnd.steady = True
            for i in range(20):
                rnd.add(View(ring=True, cursor=520.0 + 0.85 * 217.0 * 0.03 * i), 0.03 * i)
            carry.keep(rnd)
        self.assertAlmostEqual(carry.pace(), 0.85, delta=0.01)
        self.assertAlmostEqual(carry.prior()[0], 0.85 * 217.0, delta=3.0)
        frozen = Round(cfg, carry, Delay(cfg))
        frozen.steady = True
        for i in range(8):
            frozen.add(View(ring=True, cursor=520.0 + 6.0 * i), 0.03 * i)
        frozen.pin()
        self.assertIsNone(frozen.walked())
        paces = list(carry.paces)
        stuck = Round(cfg, carry, Delay(cfg))
        stuck.steady = True
        stuck.leg = [(0.1 * i, 2.0 * i) for i in range(10)]                                        # 20 px/s：被什么东西停住过
        carry.keep(stuck)
        self.assertEqual(carry.paces, paces)

    def test_one_crawling_round_is_not_the_pace_but_two_are(self):
        """单独一回合只有平时的一半快，是游标被什么停住过；连着两回合都这样，是机器真这么忙（2026-12-29 安卓有十来条鱼一直只跑到五成）。"""
        cfg = {**DEFAULTS, **self.NEW}
        carry = Carry(cfg)
        carry.known, carry.sure = (217.0, 2.0), True

        def keep(share):
            rnd = Round(cfg, carry, Delay(cfg))
            rnd.steady = True
            rnd.leg = [(0.05 * i, 217.0 * share * 0.05 * i) for i in range(12)]
            carry.keep(rnd)

        for share in (1.0, 1.0, 0.5, 1.0, 1.0):
            keep(share)
        self.assertEqual([round(p, 2) for p in carry.paces], [1.0] * 4)
        for _ in range(3):
            keep(0.5)
        self.assertEqual([round(p, 2) for p in carry.paces], [1.0] * 4 + [0.5] * 2)
        for share in (0.1, 0.1):                                                                   # 走不动：再连着几回也不是快慢
            keep(share)
        self.assertEqual([round(p, 2) for p in carry.paces], [1.0] * 4 + [0.5] * 2)

    def test_when_the_pace_wanders_this_round_is_trusted_more(self):
        """游戏一会儿快一会儿慢：前几回合的速度说明不了这一回合，几帧之内就得跟上这一回合自己的；平稳时照旧。"""
        cfg = {**DEFAULTS, **self.NEW}

        def after(paces, share, frames=10):
            carry = Carry(cfg)
            carry.known, carry.sure, carry.speed, carry.noise = (217.0, 2.0), True, 217.0, 1.5
            carry.paces, carry.fish = list(paces), [(217.0 * p, 3.0) for p in paces[-6:]]
            rnd = Round(cfg, carry, Delay(cfg))
            rnd.steady = True
            for i in range(frames):
                rnd.add(View(ring=True, cursor=520.0 + share * 217.0 * 0.04 * i), 0.04 * i)
            return carry, rnd

        steady, wander = [1.0, 0.995, 1.004, 1.0, 1.002, 0.998], [0.7, 0.95, 0.8, 0.62, 0.9, 0.78]
        carry, _ = after(steady, 1.0)
        self.assertEqual(carry.drift(), cfg["speed_drift"])
        self.assertLess(carry.prior()[1], 3.0)
        carry, rnd = after(wander, 0.65)
        self.assertGreater(carry.drift(), 15.0)
        self.assertGreater(carry.prior()[1], 15.0)
        self.assertAlmostEqual(rnd.speed()[0], 0.65 * 217.0, delta=6.0)
        carry.paces = [1.0] * 6                                                                    # 对照：还当各回合一样快，就被前几回合拉过去了
        rnd._refit()
        self.assertGreater(rnd.speed()[0], 0.65 * 217.0 + 12.0)

    def test_the_clock_slows_down_with_the_game_or_not(self):
        """游戏跑不满时，安卓的停顿、技能、倒计时照真实时间走；PC 是整个一起慢。看近几次命中后的停顿是不是个个都长。"""
        op = Operator(self.NEW)
        self.assertFalse(op.clock_slowed())
        for pace, pauses, want in ((0.7, [], False), (0.7, [0.45, 0.5, 0.47], False), (0.6, [0.8, 0.83, 0.79], True),
                                   (0.6, [0.5, 0.83, 0.79], False), (0.99, [0.8] * 3, False)):
            op.carry.paces, op.pauses = [pace] * 6, pauses
            self.assertEqual(op.clock_slowed(), want, (pace, pauses))

    def test_every_unit_is_told_the_pace_of_the_game(self):
        op = Operator({**self.NEW, "cursor_noise": 1.0})
        op.carry.paces = [0.7] * 6
        op.play(sim.SimIO(sim.Game(np.random.default_rng(1), hp=3), np.random.default_rng(2), **PROFILES["fast"]))
        self.assertEqual({unit.game_pace for unit in op.units}, {op.carry.pace()})
        self.assertLess(op.carry.pace(), 1.0)

    def test_when_the_cursor_can_change_speed(self):
        from fishing.fishing_species import Book
        night, day = 3600.0 * 9 + 2400, 3600.0 * 9 + 600
        op = Operator({"speed_blend": True}, book=Book(here=1))
        op.know(None)
        self.assertAlmostEqual(op.carry.known[0], 0.8 * 0.75 * 311, delta=0.1)                    # 还没认出来：照烟波湖的普通鱼
        self.assertFalse(op.carry.sure)
        self.assertTrue(op.steady(1.0, 0.0))                                                       # 刚出来：什么技能都还没有
        self.assertFalse(op.steady(3.0, 0.0))                                                      # 不知道是什么鱼：可能会变速
        self.assertFalse(op.steady(1.0, None))
        for hp, now, steady in ((220, night, False), (250, night, True), (55, day, True)):         # 黑鱼会龙卷；鲟鱼只会锁定
            op.know(op.book.look(hp, now))
            self.assertEqual(op.steady(9.0, 0.0), steady, hp)
            self.assertTrue(op.carry.sure)
        op.cfg = {**op.cfg, "speed_blend": False}
        self.assertFalse(op.steady(1.0, 0.0))

    def play(self, cfg, hitch, seed=20261230, count=40, book=True):
        from fishing.fishing_species import Book
        rng = np.random.default_rng(seed)
        op = Operator(cfg, book=Book(here=3) if book else None)
        if book:
            op.book.look = lambda hp, now=None, look=op.book.look: look(hp, 3600.0 * 9 + 600)
        total = {k: 0 for k in KEYS + ("yel", "yel_crit", "hitches")}
        for _ in range(count):
            game = sim.Game(rng, t_bar=float(rng.uniform(0, 5)), speed=table_speed(820), hp=int(rng.integers(8, 12)), halo=6.0, yellow=(7, 9), rounds=None, fish_hp=820)
            io = sim.SimIO(game, rng, grab=(0.03, 0.005), stale=0.0, tap=(0.075, 0.006), shot_at=(0.2, 0.4), hitch=hitch)
            out = op.play(io)
            self.assertIn(out["result"], ("ended",))
            for k in total:
                total[k] += out.get(k, 0)
        total["pace"] = op.carry.pace()
        return total

    def test_narrow_yellow_is_struck_more_when_the_game_stutters(self):
        """窄黄区、游戏每秒卡三四次：原来多半只打蓝区，现在黄区打得多、也不多点空。"""
        hitch = (3.5, 0.03, 0.055)
        old, new = self.play(self.OLD, hitch, book=False), self.play(self.NEW, hitch)
        self.assertGreater(new["yel"] / new["taps"], old["yel"] / old["taps"] + 0.05)              # 换种子差 0.09–0.21
        self.assertGreater(new["yel_crit"], 0.8 * new["yel"])
        self.assertLessEqual(new["bad"] / new["taps"], old["bad"] / old["taps"] + 0.02)
        self.assertGreater(new["hitches"], 10)
        self.assertLess(new["pace"], 0.98)                                                       # 只看最后几个回合的，换种子 0.80–0.96

    def test_a_smooth_game_runs_at_the_speed_of_the_table(self):
        new = self.play(self.NEW, None, count=20)
        self.assertAlmostEqual(new["pace"], 1.0, delta=0.015)
        self.assertLessEqual(new["hitches"], 3)
        self.assertGreater(new["yel_crit"], 0.93 * new["yel"])


class Stalls(unittest.TestCase):
    """模拟器：游戏跑不满的两种慢法。"""

    def test_only_the_cursor_and_the_blue_zone_wait(self):
        made = lambda: sim.Game(np.random.default_rng(3), hp=9999, rounds=None, width=(108, 108), seconds=20.0)
        plain, slow = made(), made()
        slow.stall([(0.2, 0.1), (0.5, 0.2)])
        for t in (0.1, 0.35, 0.45, 0.75, 0.9):
            self.assertAlmostEqual(slow.unmoved(slow.moved(t)), t, delta=1e-9)
        self.assertAlmostEqual(slow.cursor(0.9), plain.cursor(0.6), delta=1e-6)
        self.assertAlmostEqual(slow.blue(0.9)[0], plain.blue(0.6)[0], delta=1e-6)
        self.assertAlmostEqual(slow.t_fail, plain.t_fail + 0.3, delta=1e-6)
        self.assertEqual(slow.t_end, plain.t_end)                                                # 倒计时照走
        io = sim.SimIO(made(), np.random.default_rng(4), hitch=(5.0, 0.02, 0.05), coast=True)
        self.assertEqual(io.played(7.0), 7.0)
        self.assertEqual(io.game.stalls, io.stalls)
        whole = sim.SimIO(made(), np.random.default_rng(4), hitch=(5.0, 0.02, 0.05))
        self.assertLess(whole.played(7.0), 6.5)
        self.assertEqual(whole.game.stalls, [])


class Press(unittest.TestCase):
    """出手拆成「先按下、到点松开」（press_hold）。模拟器里游戏在松开时判定：点一下的生效延迟含着按下与按住那几段，
    拆开之后 delay 只剩松开那一小段。"""

    HOLD = 0.05

    def play(self, count, press=lambda i: True, seed=20261212, **cfg):
        """连着钓 count 条；press(第几条) 说这一条用不用按下松开。返回 (操作器, 各条的 io, 各条的结果)。"""
        rng = np.random.default_rng(seed)
        op = Operator(cfg)
        ios, outs = [], []
        for i in range(count):
            op.cfg = {**op.cfg, "press_hold": self.HOLD if press(i) else None}     # 和动作里一样：每条鱼换一份参数
            game = sim.Game(rng, t_bar=float(rng.uniform(0, 5)), speed=float(rng.choice([186, 209, 221, 231])),
                            hp=int(rng.integers(2, 7)))
            io = sim.SimIO(game, rng, **PROFILES["pc_1212"])
            outs.append(op.play(io))
            ios.append(io)
        return op, ios, outs

    def test_tapping_once_stays_the_default(self):
        op, ios, outs = self.play(4, press=lambda i: False)
        self.assertEqual((DEFAULTS["press_hold"], op.mode, op.lead()), (None, "tap", 0.0))
        lines = [line for io in ios for line in io.lines]
        self.assertTrue(sum(out["taps"] for out in outs))
        self.assertFalse([line for line in lines if "lead" in line or "down" in line])
        self.assertFalse([io for io in ios if io.holds])

    def test_delay_is_only_the_release(self):
        op, ios, outs = self.play(25)
        self.assertEqual({out["result"] for out in outs}, {"ended"})
        self.assertEqual(op.mode, "press")
        self.assertGreater(len(op.delay.samples), 5)
        self.assertLess(op.delay.value(), 0.07)                  # 松开到判定，加上画面滞后；点一下的是 0.14 上下
        self.assertEqual(op.delays["tap"].samples, [])           # 点一下的那一份没被这种出手的实测弄脏
        taps = sum(out["taps"] for out in outs)
        self.assertLessEqual(sum(out["bad"] for out in outs), 0.05 * taps)

    def test_holds_long_enough_and_lets_go_on_time(self):
        op, ios, _ = self.play(25)
        holds = [hold for io in ios for hold in io.holds]
        self.assertGreater(len(holds), 20)
        self.assertGreaterEqual(min(holds), self.HOLD - 1e-6)    # 按下到松开之间不比要求的短
        taps = [line for io in ios for line in io.lines if line["k"] == "tap"]
        late = np.array([line["submit"] - line["want"] for line in taps])
        self.assertGreaterEqual(late.min(), -2e-4)               # 不早松
        self.assertLess(np.percentile(late, 90), 0.006)          # 也不因为按下那一步拖长了而晚松：提前量取的是近几次里最长的
        # 决定出手时，落点不会排在「现在按下、按住、松开」来得及之前
        picks = [line for io in ios for line in io.lines if line["k"] == "pick" and line["then"] == "tap"]
        self.assertTrue(all(line["t"] - line["at"] >= line["delay"] + line["lead"] - 2e-4 for line in picks))
        self.assertGreater(op.lead(), self.HOLD + 0.02)          # 按下那一步的耗时是量出来的（模拟器里 32 ms 上下）

    def test_frame_time_can_be_taken_between_request_and_return(self):
        """画面定格在取帧途中：时刻记在请求与返回的中点，量到的 delay 就短出小半个取帧耗时；照样打得中。
        （落点准了多少不在这里验：这个档位的落点偏差是点击那一下的抖动定的，要看真实留痕的重放。）"""
        late, _, _ = self.play(25, press=lambda i: False)
        mid, ios, outs = self.play(25, press=lambda i: False, frame_at=0.5)
        self.assertEqual({out["result"] for out in outs}, {"ended"})
        self.assertGreater(late.delay.value() - mid.delay.value(), 0.004)
        frames = [line for io in ios for line in io.lines if line["k"] == "f"]
        self.assertTrue(all(line["got"] > line["req"] for line in frames))       # 留痕里记的仍是真的请求、返回时刻
        taps = sum(out["taps"] for out in outs)
        self.assertLessEqual(sum(out["bad"] for out in outs), 0.05 * taps)

    def test_each_way_of_tapping_keeps_its_own_delay(self):
        """对比试验一条鱼换一次出手方式：两种的 delay 差着七八十毫秒，混着记的话每换一次头几击都落偏。"""
        op, _, outs = self.play(40, press=lambda i: i % 2 == 1)
        tap, press = op.delays["tap"], op.delays["press"]
        self.assertGreater(len(tap.samples), 5)
        self.assertGreater(len(press.samples), 5)
        self.assertGreater(tap.value() - press.value(), 0.06)
        taps = sum(out["taps"] for out in outs)
        self.assertLessEqual(sum(out["bad"] for out in outs), 0.05 * taps)


class SkyIsland(unittest.TestCase):
    """天空岛那几招（2026-12-28 安卓录到的）：定时变速照时刻表折算、分身指针、毒海浪；认准了是哪种鱼，就不因为 FAIL 退回什么都防。"""

    DAY, NIGHT = KnowTheFish.DAY, KnowTheFish.NIGHT

    def test_the_table_says_when_the_cursor_changes_speed(self):
        from fishing.fishing_species import Book, table
        book = Book(here=7)
        self.assertEqual(book.look(4600, self.DAY).tempo, (3.0, 1.0, 0.4))                       # 雷鳗鱼：麻痹
        self.assertEqual(book.look(6100, self.DAY).tempo, (4.0, 4.0, 1.5))                       # 弗拉维亚：龙卷
        self.assertIsNone(book.look(5000, self.DAY).tempo)
        for fish in table()["fish"]:
            self.assertEqual("tempo" in fish, bool(CHANGERS & set(fish["skills"])), fish["name"])

    def test_on_the_tempo_clock_the_cursor_is_steady(self):
        tempo = Tempo(10.0, (3.0, 1.0, 0.4))
        t = np.arange(9.0, 40.0, 0.01)
        np.testing.assert_allclose(tempo.back(tempo.at(t)), t, atol=1e-6)
        self.assertAlmostEqual(float(tempo.at(12.9)), 12.9)                                      # 头一次变慢之前，就是原来的时刻
        slow = t[1:][np.diff(tempo.at(t)) < 0.009]
        begins = [float(x) for x in slow[np.concatenate(([True], np.diff(slow) > 1.0))]]
        for got, want in zip(begins, (13.01, 17.04, 21.08, 25.11)):                              # 实测的周期是 4.034 秒
            self.assertAlmostEqual(got, want, delta=0.02)
        self.assertEqual([float(tempo.speed(x)) for x in (12.0, 13.5, 14.5)], [1.0, 0.4, 1.0])
        self.assertEqual([int(n) for n in tempo.turns(12.9, np.array([12.95, 13.05, 14.1]))], [0, 1, 2])

    def walk(self, tempo, since, until, dt=0.02, speed=240.0):
        """游标在 since 那一刻从左端出发，照真的时刻表（歇 3、持续 1、0.4 倍，从 0 秒算）走到 until。返回 (回合, 真的在哪)。"""
        real = Tempo(0.0, (3.0, 1.0, 0.4))
        cfg = dict(DEFAULTS, speed_blend=True, fit_frames=24)
        carry = Carry(cfg)
        carry.known, carry.sure = (speed, 2.4), True
        rnd = Round(cfg, carry, Delay(cfg))
        rnd.steady, rnd.tempo = tempo is not None, tempo
        where = lambda t: float(rnd.lo + speed * (real.at(t) - real.at(since)))
        for t in np.arange(since + dt, until + 1e-9, dt):
            rnd.add(View(ring=True, cursor=where(t)), float(t))
        return rnd, where

    def test_a_slow_spell_is_foreseen(self):
        """雷鳗鱼点空，多半是出手到落点那 0.1 秒里正好开始变慢：照时刻表就推得到，恢复之后也不用重新量。"""
        for until, ahead, off in ((2.96, 0.12, 6.0), (3.98, 0.12, 6.0), (4.06, 0.1, 1.5)):       # 快要变慢、快要恢复、刚恢复
            known, where = self.walk(Tempo(0.0, (3.0, 1.0, 0.4)), 2.5, until)
            blind, _ = self.walk(None, 2.5, until)
            self.assertAlmostEqual(known.where(until + ahead), where(until + ahead), delta=1.0)
            self.assertGreater(abs(blind.where(until + ahead) - where(until + ahead)), off, until)      # 不照表：等它变了再重新量
            self.assertAlmostEqual(known.when(where(until + ahead), until), until + ahead, delta=0.01)
            self.assertAlmostEqual(float(known.start_time()), 2.5, delta=0.02)
        self.assertEqual(known.hitches, 0)

    def test_the_margin_knows_the_speed_at_landing(self):
        """变慢时落点时刻差一点，位置差得也少；中间隔着变速的时刻，那一刻自己有出入，另加一份。"""
        rnd, _ = self.walk(Tempo(0.0, (3.0, 1.0, 0.4)), 2.5, 2.9)
        rnd.carry.miss = 0.0
        plain, across, slow = rnd.unsure(np.array([2.95, 3.03, 3.3]), 0.02, 0.2)
        self.assertGreater(plain, slow)
        self.assertGreater(across, slow - 0.5)
        rnd.cfg["tempo_err"] = 0.0
        self.assertLess(rnd.unsure(np.array([3.03]), 0.02, 0.2)[0], across)

    def test_a_timetable_can_be_taken_up_or_dropped_midway(self):
        tempo = Tempo(0.0, (3.0, 1.0, 0.4))
        rnd, where = self.walk(None, 2.0, 2.6)
        rnd.retime(tempo)                                                                        # 走到一半认出了鱼
        self.assertAlmostEqual(rnd.where(3.4), where(3.4), delta=2.5)
        known, where = self.walk(tempo, 2.5, 3.5)
        x = known.where(3.5)
        known.retime(None)                                                                       # 表不要了：从最后一帧起重新量，头一眼也不会猜偏
        self.assertAlmostEqual(known.where(3.5), x, delta=1.0)
        self.assertEqual((len(known.cur), known.measured), (1, False))
        self.assertAlmostEqual(known.cur[0][0], 3.5, delta=0.001)

    def play(self, hp, count=6, seed=20261228, know=True, cfg=None, fish=9999, late=None, hooked=False, io=None, **game):
        """连着打 count 条天空岛的鱼（血量给成打不完，看倒计时走完之前打掉几份）。返回合计：份数、各种结果、每条鱼时刻表用没用上、留痕。"""
        from fishing.fishing_species import Book
        rng, book = np.random.default_rng(seed), Book(here=7) if know else None
        if book:
            book.look = lambda hp, now=None, look=book.look: look(hp, self.NIGHT if hp in (4800, 6200) else self.DAY)
        op = Operator({"press_hold": 0.05, "margin_yellow": 1.2, "yellow_halo": 4.0, "speed_blend": True, "fit_frames": 24, "frame_at": 0.5, **(cfg or {})}, book=book)
        total = dict(share=0, miss=0, crit=0, wave=0, tempo=[], lines=[], outer=[], hitches=0)
        for _ in range(count):
            made = sim.Game(rng, t_bar=float(rng.uniform(0, 5)), hp=fish, seconds=22.3, rounds=None, width=(108, 108), miss_cost=1.7,
                            fish_hp=hp, speed=table_speed(hp, sea=7), **{"yellow": (18, 20), "halo": 4.0, **game})
            played = sim.SimIO(made, rng, **{**PROFILES["pc_1212"], **(io or {})}, late=late)
            out = op.play(played, hooked=hooked)
            self.assertEqual(out["result"], "ended")
            made.advance(played.now() + 1.0)
            logs = [what for _, what in made.log]
            total["share"] += 2 * logs.count("crit") + logs.count("hit")
            for what in ("miss", "crit", "wave"):
                total[what] += logs.count(what)
            total["tempo"].append(out["tempo"])
            total["outer"].append(out["outer"])
            total["lines"] += played.lines
            total["hitches"] += out["hitches"]
            total["pace"], total["beat"] = op.carry.pace(), op.beat.wait
        return total

    def test_paralysed_fish_are_missed_less_with_the_timetable(self):
        game = dict(tempo=(3.0, 1.0, 0.4))
        on, off = self.play(4600, **game), self.play(4600, cfg={"tempo": False}, **game)
        self.assertEqual((set(on["tempo"]), set(off["tempo"])), ({"on"}, {None}))
        self.assertLessEqual(2 * on["miss"], off["miss"])
        self.assertGreater(on["share"], 1.03 * off["share"])

    def test_the_timetable_starts_from_a_bar_the_hook_saw_first(self):
        """夜里是提竿那一层先看见判定条，进来第一帧它就已经在了：刚提的竿就还是真的第一回合，时刻表照用
        （2026-12-29 安卓夜里 237 条一次都没用上，雷鳗鱼每条没打对 0.73 次，白天 0.10）。不知道条是几时出来的，照旧不用。"""
        game = dict(tempo=(3.0, 1.0, 0.4), late=0.07)
        on, off = self.play(4600, hooked=True, **game), self.play(4600, **game)
        self.assertEqual((set(on["tempo"]), set(off["tempo"])), ({"on"}, {None}))
        self.assertLessEqual(3 * on["miss"], off["miss"])
        self.assertGreater(on["share"], 1.1 * off["share"])
        starts = [line["tempo0"] for line in on["lines"] if "tempo0" in line]
        self.assertEqual(len(starts), 6)
        for start in starts:                                                                     # 进来之前 0.07 秒出发的，倒推得回去
            self.assertAlmostEqual(start, -0.07, delta=0.03)

    def test_a_miss_while_the_cursor_may_change_speed_is_not_blamed_on_the_outer_edge(self):
        """会变速的鱼没有时刻表可照时，打空多半是正好变慢：外沿一级都不收（2026-12-29 安卓误收了 11 次）。"""
        total = self.play(4600, cfg={"tempo": False, "yellow_deep": 2.0}, tempo=(3.0, 1.0, 0.4))
        self.assertGreater(total["miss"], 0)
        self.assertEqual(set(total["outer"]), {0})

    def test_a_wrong_timetable_is_given_up(self):
        """游戏改了数值、表没跟上：一条鱼里对不上满 5 次就弃用，连着两条都这样就先歇几条，之后再试一条。"""
        total = self.play(4600, count=5, tempo=(3.6, 1.0, 0.4))
        self.assertEqual(total["tempo"], ["off", "off", None, None, None])
        total = self.play(4600, count=7, tempo=(3.6, 1.0, 0.4), cfg={"tempo_rest": 2})
        self.assertEqual(total["tempo"], ["off", "off", None, None, "off", None, None])

    def test_the_table_finds_out_how_long_each_stretch_waits(self):
        """每一段多等几毫秒看机器的帧率，起步值只是猜的：猜错了，打的时候自己对过来
        （2026-12-31 PC 照安卓的数算，雷鳗鱼 80 条点空 41 下，表停用了 4 回）。"""
        for real, guess in ((0.0, 1 / 60), (1 / 60, 0.0), (1 / 30, 1 / 60)):
            with self.subTest(real=real, guess=guess):
                total = self.play(4600, count=5, cfg={"tempo_wait": guess}, tempo=(3.0, 1.0, 0.4), tempo_wait=real)
                self.assertEqual(total["tempo"], ["on"] * 5)
                self.assertAlmostEqual(total["beat"], real, delta=0.004)
                self.assertLessEqual(total["hitches"], 6)
                self.assertTrue(any("beat" in line for line in total["lines"] if line["k"] == "f"))

    def test_a_right_guess_is_left_alone(self):
        total = self.play(4600, count=5, tempo=(3.0, 1.0, 0.4))
        self.assertAlmostEqual(total["beat"], 1 / 60, delta=0.004)
        self.assertEqual(total["tempo"], ["on"] * 5)

    def test_one_early_clue_does_not_shake_a_right_guess(self):
        """起点是倒推的，会差十来毫秒：头一次变速看着像每段多等了十来毫秒，光凭这一次不换表（安卓上换来换去反而推得更偏）。"""
        beat, real = Beat(DEFAULTS), Tempo(0.0, (3.0, 1.0, 0.4))
        beat.start(Tempo(-0.014, (3.0, 1.0, 0.4)))
        for t in np.arange(2.8, 3.2, 0.014):
            self.assertFalse(beat.add(float(t), 520.0 + 240.0 * float(real.at(t) - real.at(2.8)), 240.0))
        self.assertAlmostEqual(beat.wait, 1 / 60)

    def watched(self, plan, speed=100.0):
        """照雷鳗鱼的真时刻走的游标，给拿着 plan 这张表的操作器看两秒。"""
        op, real = Operator(), Tempo(0.0, (3.0, 1.0, 0.4))
        op.beat.start(Tempo(0.0, plan))
        for t in np.arange(2.5, 4.5, 0.02):
            op.beat.add(float(t), 510.0 + speed * float(real.at(t) - real.at(2.5)), speed)
        return op

    def test_a_good_table_is_kept_when_the_cursor_is_misread(self):
        """墨、牙口、旋涡会把游标读歪，对不上满了次数不等于表错了（2026-12-31 PC 弗拉维亚 10 条误停 3 条）：照表算比当它匀速准得多就留着。"""
        self.assertFalse(self.watched((3.0, 1.0, 0.4)).tempo_wrong(9))
        self.assertTrue(self.watched((2.0, 1.0, 0.4)).tempo_wrong(9))

    def test_a_choppy_sixty_frames_does_not_condemn_a_good_table(self):
        """60 帧的机器上游标一跳四五个像素，对的表算出来也差一截，照样留着；错的表还是认得出（2027-01-01）。"""
        real = Tempo(0.0, (3.0, 1.0, 0.4))

        def watched(plan):
            op, t, rng = Operator(), 2.3, np.random.default_rng(3)
            op.beat.start(Tempo(0.0, plan))
            while t < 12.3:
                shown = np.floor(t * 60.0) / 60.0                                                 # 画面上是上一帧的位置
                op.beat.add(t, 510.0 + 240.0 * float(real.at(shown) - real.at(2.3)) + float(rng.normal(0.0, 0.7)), 240.0)
                t += float(rng.choice([0.014, 0.021, 0.028]))
            return op
        good, bad = watched((3.0, 1.0, 0.4)), watched((3.2, 1.0, 0.4))
        self.assertGreater(good.beat.fits, 0.5 * good.beat.flat)
        self.assertFalse(good.tempo_wrong(9))
        self.assertTrue(bad.tempo_wrong(9))

    def test_a_cursor_that_stops_or_turns_says_nothing_about_the_table(self):
        """停着、折返、断档的前后两眼不放在一起比：差得再多也不是表的事。"""
        beat = Beat(DEFAULTS)
        beat.start(Tempo(0.0, (3.0, 1.0, 0.4)))
        before = beat.cost.copy()
        for t, x in ((1.00, 700.0), (1.02, 705.0), (1.04, 700.0), (1.06, 700.0), (1.08, 700.0), (1.30, 560.0), (1.32, 565.0)):
            self.assertFalse(beat.add(t, x, 240.0))
        np.testing.assert_allclose(beat.cost, before)

    def test_the_table_is_not_blamed_for_what_every_fish_suffers(self):
        """机器忙的时候，不变速的鱼一条里也对不上好几次：先减掉它们平时的次数，才算表的错。"""
        op = Operator()
        self.assertEqual([op.tempo_wrong(n) for n in (4, 5)], [False, True])
        op.rough = [4, 5, 6, 5, 5]
        self.assertEqual([op.tempo_wrong(n) for n in (5, 14, 15)], [False, False, True])
        self.assertTrue(op.tempo_wrong(48))                                                       # 表真错了的那种次数，照样认得出

    STUTTER = (9.0, 0.01, 0.055)                                                                  # 每秒卡九次、一次几十毫秒：跑到七八成

    def test_skills_keep_real_time_while_the_cursor_crawls(self):
        """安卓：游戏跑不满时只有游标和蓝区变慢，麻痹几时来照真实时间：表照用，比现量好。
        （2026-12-29 之前表跟着游戏的快慢放长，雷鳗鱼一条从 33 份掉到 12.5 份，读数对不上二三十次。）"""
        game = dict(tempo=(3.0, 1.0, 0.4), io=dict(hitch=self.STUTTER, coast=True), count=8)
        on, off = (self.play(4600, cfg={"tempo_doubt": 99, **cfg}, **game) for cfg in ({}, {"tempo": False}))
        self.assertLess(on["pace"], 0.85)
        self.assertEqual((set(on["tempo"]), set(off["tempo"])), ({"on"}, {None}))
        self.assertLess(on["hitches"], 8 * 8)
        self.assertGreater(on["share"], 0.9 * off["share"])                                      # 平均多打三四成；8 条的份数散布大，换种子 0.9–1.8 倍

    def test_the_table_is_put_away_when_the_whole_game_slows_down(self):
        """PC：游戏跑不满时整个一起慢，麻痹也跟着晚，表就对不准了。命中后的停顿变长了看得出来：这条鱼改回现量，不算表的错。"""
        game = dict(tempo=(3.0, 1.0, 0.4), io=dict(hitch=(12.0, 0.03, 0.06)), count=8)             # 跑到六成多，和 2026-12-27 那次差不多
        away, kept = (self.play(4600, cfg={"tempo_doubt": 99, **cfg}, **game) for cfg in ({}, {"pause_long": 99.0}))
        self.assertLess(away["pace"], 0.75)
        self.assertEqual((set(kept["tempo"]), "off" in away["tempo"]), ({"on"}, False))
        self.assertLess(away["tempo"].count("on"), 3)
        self.assertLess(away["hitches"], 0.5 * kept["hitches"])
        self.assertGreater(away["share"], 0.8 * kept["share"])                                   # 平均多打四五成；换种子 0.8–2 倍

    def test_a_red_cursor_is_not_lost_to_the_seam_beside_the_yellow(self):
        """麻痹时游标变红；黄区贴着蓝区，中间那道缝是白的，不能把它当成游标。白的游标走到黄区边上照旧认它。"""
        for x in (520.0, 610.0, 700.0):
            view = read_frame(scene(cursor=x, blue=(560, 740), yellow=(660, 684), red=True, seam=True), DEFAULTS, self.units())
            self.assertAlmostEqual(view.cursor, x, delta=1.5)
        self.assertAlmostEqual(read_frame(scene(cursor=520.0, blue=(560, 740), yellow=(660, 684), seam=True), DEFAULTS, self.units()).cursor, 520.0, delta=1.0)
        self.assertAlmostEqual(read_frame(scene(cursor=659.0, blue=(560, 740), yellow=(660, 684)), DEFAULTS, self.units()).cursor, 659.0, delta=1.5)

    def test_an_outer_edge_counted_too_wide_is_taken_back(self):
        """黄区的判定其实没有宽出那么多：不收外沿，一路打在外面；收了就好。"""
        cfg = {"yellow_halo": 6.0, "yellow_deep": 1.5}
        on, off = self.play(2600, halo=0.0, cfg=cfg), self.play(2600, halo=0.0, cfg={**cfg, "outer_steps": [1.0]})
        self.assertGreater(max(on["outer"]), 0)
        self.assertLess(on["miss"], 0.6 * off["miss"])
        self.assertGreater(on["share"], off["share"])

    FLAVIA = dict(tempo=(4.0, 4.0, 1.5), blots=(3.0, 5.0, 2), teeth=True)

    def test_flavia(self):
        """弗拉维亚：龙卷、墨团、牙口叠着，蓝区常常只露出一截、游标一开头就看不见。对照：认不出淡红的边框、把墨切出来的断口当成真的边（2026-12-29 之前就是这样）。"""
        on, off = (self.play(6100, count=8, cfg=cfg, **self.FLAVIA) for cfg in ({}, {"tornado_border": 2.0, "ink_part": 2.0, "ink_stain": 999}))
        fails = [sum(line["fail"] for line in run["lines"] if line["k"] == "end") for run in (on, off)]
        self.assertGreater(on["share"], 8 * 30)
        self.assertGreater(on["share"], off["share"])
        self.assertLess(fails[0], 0.6 * fails[1])
        self.assertLessEqual(on["miss"], 4)
        frames = [line for line in on["lines"] if line["k"] == "f" and line["ring"] > 0.03]
        for name in ("tornado", "ink", "teeth"):
            self.assertTrue(any(name in (line.get("units") or {}) for line in frames), name)
        self.assertTrue(any(line.get("blind") is not None for line in frames))           # 一开头就被盖着的回合，按起点推

    def test_a_fish_known_for_sure_is_not_doubted(self):
        """海域读到了、血量又在表里：连着 FAIL 也不当成认错了鱼。海域没定的照旧退回什么都防。"""
        from fishing.fishing_species import Book
        for here, doubted in ((3, False), (None, True)):
            rng, book = np.random.default_rng(5), Book(here=here)
            book.look = lambda hp, now=None, look=book.look: look(hp, self.DAY)
            op = Operator(book=book)
            game = sim.Game(rng, hp=9, rounds=None, fish_hp=1740, odd=(sim.LO - 20, sim.HI + 20))                 # 整条都盖着认不得的东西：一下也出不了手
            io = sim.SimIO(game, rng, **PROFILES["fast"])
            out = op.play(io)
            self.assertGreaterEqual(out["fail"], 2)
            self.assertEqual((op.fish.sure, any(line.get("doubt") for line in io.lines), op.skills is None), (not doubted, doubted, doubted))

    def units(self, *names):
        made = [u() for u in UNITS]
        for unit in made:
            if unit.name in names:
                unit.expect = True
        return made

    def test_fakes_are_told_by_their_tips(self):
        """分身：条里的白线一样宽，分不出来；条上方的尖头只有真的够亮。假的压在黄区上，底下照样当黄区。"""
        image = scene(cursor=640.0, blue=(560, 700), yellow=(716, 750), clones=[600.0, 733.0, 780.0], tips=True)
        plain, view = read_frame(image, DEFAULTS, self.units()), read_frame(image, DEFAULTS, self.units("clones"))
        self.assertGreater(abs(plain.cursor - 640.0), 3.0)
        self.assertNotEqual(plain.unknown, [])
        self.assertAlmostEqual(view.cursor, 640.0, delta=1.0)
        self.assertEqual(len(view.units["clones"]), 3)
        self.assertEqual((view.yellow, view.unknown), ((716, 750), []))
        limits = Limits()
        for unit in self.units("clones"):
            unit.rule(view.units.get(unit.name), limits) if unit.name == "clones" else None
        self.assertEqual(limits.blocked, [])                                                     # 假指针底下照样能点
        crossing = scene(cursor=640.0, blue=(560, 700), yellow=(716, 750), clones=[641.0, 780.0], tips=True)
        self.assertAlmostEqual(read_frame(crossing, DEFAULTS, self.units("clones")).cursor, 640.0, delta=1.5)
        alone = scene(cursor=640.0, blue=(560, 700), yellow=(716, 750), tips=True)
        self.assertNotIn("clones", read_frame(alone, DEFAULTS, self.units("clones")).units)      # 只有一根：没有分身

    def test_the_wave_is_off_limits_and_the_cursor_shows_above_it(self):
        image = scene(cursor=560.0, blue=(600, 720), yellow=(740, 766), wave=(0.0, 9.0, 640.0), tips=True)
        units = self.units("wave")
        view = read_frame(image, DEFAULTS, units)
        (a, b), = view.units["wave"]
        self.assertTrue(abs(a - 640) <= 2 and abs(b - 640 - sim.WAVE) <= 2)
        self.assertEqual((view.blue, view.yellow), ((600, 720), (740, 766)))                     # 压在浪底下的蓝区接得起来
        limits = Limits()
        for unit in units:
            if unit.name in view.units:
                unit.rule(view.units[unit.name], limits)
        self.assertEqual(limits.blocked, view.units["wave"])
        inside = scene(cursor=660.0, blue=(600, 720), yellow=(740, 766), wave=(0.0, 9.0, 640.0), tips=True)
        self.assertAlmostEqual(read_frame(inside, DEFAULTS, units).cursor, 660.0, delta=1.0)      # 走进浪里：条里认不出，看尖头
        self.assertNotIn("wave", read_frame(image, DEFAULTS, self.units()).units)

    def test_a_zone_cut_off_by_the_wave_has_no_edge_there(self):
        """浪的两侧有几列半透明的毛边，认不出是浪：蓝区断在那儿不是真的边，黄区只露一半也还是黄区
        （2026-12-31 PC 布兰什：把断口当真边，以为蓝区快没了，游标从三十像素宽的蓝区上走过去也没点）。"""
        y0, h, x0 = DEFAULTS["band"][1], DEFAULTS["band"][3], 610 + sim.WAVE

        def smear(image, rows):          # 紧挨着浪的五列：各盖住上面几行
            for k in range(5):
                image[y0:y0 + rows(k), x0 + k] = sim.BG
            return read_frame(image, DEFAULTS, self.units("wave"))
        spot = dict(cursor=530.0, wave=(0.0, 9.0, 610.0), tips=True)
        view = smear(scene(blue=(620, 720), yellow=(760, 786), **spot), lambda k: h)
        self.assertGreater(view.blue[0], x0 + 3)
        self.assertEqual(view.blue_clear, (False, True))
        view = smear(scene(blue=(700, 760), yellow=(640, 668), **spot), lambda k: round(h * (5 - k) / 6))      # 浪的边是斜的，黄区一列比一列露得多
        self.assertIsNotNone(view.yellow)
        self.assertEqual((view.yellow[1], tuple(view.yellow_edges)), (668, (False, True)))

    def test_the_wave_keeps_its_widest_reading(self):
        """浪不挪窝，压在蓝区上的那半截常常认不全：认到过多宽就按多宽挡。"""
        units = self.units("wave")
        wave = next(u for u in units if u.name == "wave")
        whole = scene(cursor=560.0, blue=None, yellow=(740, 766), wave=(0.0, 9.0, 640.0), tips=True)
        half = whole.copy()
        half[sim.BAND[1]:sim.BAND[1] + sim.BAND[3], 640:655] = sim.BLUE
        self.assertEqual(read_frame(whole, DEFAULTS, units, at=1.0).units["wave"], read_frame(half, DEFAULTS, units, at=1.1).units["wave"])
        late = read_frame(half, DEFAULTS, units, at=3.0).units["wave"]                           # 隔久了：是另一团
        self.assertGreater(late[0][0], 650)
        wave.reset()
        self.assertIsNone(wave.spot)

    GREEN = [(600.0, 627.0), (659.0, 686.0)]                                                    # 绿区的两块亮绿（PC 的几何）
    ADB = dict(grab=(0.017, 0.002), stale=0.02, tap=(0.058, 0.004), tap_block=0.052, shot_at=(0.1, 0.4),
               down=(0.002, 0.0005), up=(0.006, 0.002), up_block=0.002)                          # 安卓：点一下是按住 50 毫秒再松开，拆开做各两毫秒

    def test_the_hold_zone_is_two_bright_blocks(self):
        """绿区：认两块亮绿。游标压着一块也认得到，没认出是什么鱼也认；没开试手就不认，照旧当不明的列、不许点。"""
        on = {**DEFAULTS, "hold_try": True}
        for cursor in (520.0, 612.0, 640.0, 672.0):
            view = read_frame(scene(cursor=cursor, blue=(560, 640), yellow=(-500, -490), hold=self.GREEN), on, self.units("hold"))
            for got, want in zip(view.units["hold"], self.GREEN):
                self.assertTrue(all(abs(g - w) <= 1.5 for g, w in zip(got, want)), (cursor, got))
            self.assertAlmostEqual(view.cursor, cursor, delta=1.5)
            self.assertEqual(view.unknown, [])
        self.assertTrue(view.blue_clear[0] and not view.blue_clear[1])                           # 蓝区钻在绿块底下的那一头是被切出来的，不拿来量它多宽
        limits = Limits()
        next(u for u in self.units("hold") if u.name == "hold").rule(view.units["hold"], limits)
        self.assertEqual(limits.blocked, [(view.units["hold"][0][0], view.units["hold"][1][1])])
        image = scene(cursor=520.0, blue=(560, 640), yellow=(-500, -490), hold=self.GREEN)
        self.assertIn("hold", read_frame(image, on, self.units()).units)
        view = read_frame(image, DEFAULTS, self.units("hold"))
        self.assertNotIn("hold", view.units)
        self.assertTrue(any(a <= 610 <= b for a, b in view.unknown))
        self.assertNotIn("hold", read_frame(scene(), on, self.units("hold")).units)

    PC = dict(grab=(0.014, 0.001), stale=0.007, shot_at=(0.3, 0.7), down=(0.07, 0.005), up=(0.006, 0.002), up_block=0.022)     # PC 挪光标的点法：按下要 50–75 毫秒才做完

    def held(self, cfg, count=8, io=None, **game):
        """连着打布兰什，照安卓的出手方式（io 换成别的）。返回 (各条的结果, 各条游戏记下的事)。"""
        from fishing.fishing_species import Book
        rng, book, outs, logs = np.random.default_rng(5), Book(here=7), [], []
        book.look = lambda hp, now=None, look=book.look: look(hp, self.NIGHT)
        op = Operator({"margin_yellow": 1.2, "yellow_halo": 4.0, "yellow_deep": 2.0, "speed_blend": True, "fit_frames": 24, "frame_at": 0.25, "delay_start": 0.1, **cfg}, book=book)
        for _ in range(count):
            made = sim.Game(rng, t_bar=float(rng.uniform(0, 5)), hp=9999, seconds=22.3, rounds=None, width=(108, 108), miss_cost=1.7,
                            fish_hp=6200, speed=table_speed(6200, sea=7), yellow=(18, 20), halo=4.0, hold=0.3, **game)
            hand = sim.SimIO(made, rng, **(io or self.ADB))
            outs.append(op.play(hand))
            made.advance(hand.now() + 1.0)
            logs += [what for _, what in made.log]
            for line in hand.lines:
                if line["k"] == "hold":
                    self.assertGreater(line["up"] - line["held"], 0.12)                          # 真按住了一阵，不是点一下
        return outs, logs, op

    def test_the_hold_zone_is_pressed_at_one_end_and_let_go_at_the_other(self):
        for game in ({}, {"clones": (3.0, 3.0, 3), "wave": (2.5, 3.0)}):
            outs, logs, op = self.held({"hold_try": True}, **game)
            holds = sum(out["holds"] for out in outs)
            self.assertGreaterEqual(holds, 20)
            self.assertGreaterEqual(logs.count("held"), 0.9 * holds)                             # 游戏判的：一头按、另一头松
            self.assertGreaterEqual(sum(out["holds_ok"] for out in outs), 0.9 * holds)
            self.assertLessEqual(logs.count("miss"), 2)
            self.assertAlmostEqual(op.delay.value(), 0.075, delta=0.02)                          # 按住松开的不拿来量「点一下」的滞后
            old, before, _ = self.held({}, **game)
            self.assertEqual((sum(out["holds"] for out in old), before.count("held")), (0, 0))   # 没开试手：一次都不按
            self.assertGreater(2 * logs.count("crit") + logs.count("hit"), 2 * before.count("crit") + before.count("hit"))

    def test_a_press_that_takes_its_time_is_sent_early(self):
        """PC 上「按下」做完才算，挪光标的点法要 50–75 毫秒：一提交就当它算数，按完时游标已经贴着头一块的右边缘，六次里一次游戏不认（2027-01-01）。"""
        outs, logs, op = self.held({"hold_try": True, "press_hold": 0.05, "frame_at": 0.5, "delay_start": None}, io=self.PC)
        holds = sum(out["holds"] for out in outs)
        self.assertGreaterEqual(holds, 25)
        self.assertGreaterEqual(logs.count("held"), 0.93 * holds)                                # 差的那一两次是松开之前倒计时就走完了
        self.assertLessEqual(logs.count("miss"), 1)                                              # 按下时不在头一块里，松开算点空

        def plan(**cfg):
            op = Operator({"speed_blend": True, "frame_at": 0.5, **cfg})
            op.press_costs = [0.055, 0.06, 0.2]                                                  # 偶尔卡一下的不算
            rnd = Round(op.cfg, op.carry, op.delay)
            rnd.steady, rnd.green = True, [(640, 667), (699, 726)]
            for i in range(12):
                rnd.add(View(ring=True, cursor=rnd.lo + 240.0 * 0.014 * i, yellow=None, blue=(560 + 0.58 * i, 660 - 0.58 * i), blue_clear=(True, True)), 0.014 * i)
            return op.hold_plan(rnd, View(), 0.16, 0.014)
        phone, pc = plan(), plan(press_hold=0.05)
        self.assertAlmostEqual(phone[0] - pc[0], 0.06, delta=0.001)                              # 按下提前按下那一步的耗时，松开不变
        self.assertAlmostEqual(phone[1], pc[1], delta=0.001)
        self.assertAlmostEqual(phone[-1], pc[-1], delta=0.001)
        self.assertAlmostEqual(phone[0] + phone[2], phone[-1], delta=0.001)

    def test_a_slow_game_leaves_the_blue_zone_longer(self):
        """绿块压着蓝区，这一回合量不出它收多快：按游标这会儿多快折。拿上一回合（那时跑得满）的数，会以为来不及、整回合不按
        （2026-12-29 安卓一次，游标其实早 0.25 秒就到了）。"""
        from fishing.fishing_species import Book
        op = Operator({"speed_blend": True, "frame_at": 0.25}, book=Book(here=7))
        op.know(op.book.look(6200, self.NIGHT))
        speed = 0.72 * op.carry.known[0]
        op.carry.paces, op.carry.widths, op.carry.shrink = [0.72] * 4, [96.0], 41.7                 # 跑满时每边每秒收 41.7 px
        rnd = Round(op.cfg, op.carry, op.delay)
        rnd.steady, rnd.green = True, [(710, 737), (769, 796)]
        for i in range(12):
            rnd.add(View(ring=True, cursor=rnd.lo + speed * 0.04 * i, yellow=None), 0.04 * i)
        plan = op.hold_plan(rnd, View(), 0.45, 0.1)
        self.assertIsNotNone(plan)
        self.assertAlmostEqual(plan[1] + plan[2], (782.0 - rnd.lo) / speed, delta=0.03)
        op.carry.regular = False                                                                 # 没认出来的鱼：不照蓝区该有多宽算，一眼没见过就说不准
        self.assertIsNone(op.hold_plan(rnd, View(), 0.45, 0.1))

    def test_a_legend_with_fakes_and_waves(self):
        """布兰什：分身叠着毒海浪。认得它们之后打中的多得多；还点在浪上的，只剩出手到落点之间浪才冒出来的那几下。"""
        game = dict(clones=(3.0, 3.0, 3), wave=(2.5, 3.0))
        on, off = self.play(6200, **game), self.play(6200, know=False, **game)
        self.assertGreater(on["share"], 1.2 * off["share"])
        self.assertLessEqual(on["miss"], 2)
        self.assertLessEqual(on["wave"], 2)


class Abyss(unittest.TestCase):
    """深渊巨口那两招（2026-12-30 安卓录到的）：反弹壁——游标碰到就折返、它随即没了；泡泡球——五秒到点加距离，点在它上面就破。"""

    WALL, BALL = dict(wall=(3.0, 5.0)), dict(bubble=(2.0, 5.0, 1.1))
    HALF = {2600: 2400.0, 3560: 2400.0}                                                          # 桶眼鱼、布拉德只在夜里出

    def units(self, *names, but=()):
        made = [u() for u in UNITS if u.name not in but]
        for unit in made:
            if unit.name in names:
                unit.expect = True
        return made

    # —— 反弹壁 ——
    def test_a_wall_is_not_the_cursor(self):
        """它压在蓝区、黄区上时白得够当游标，又比游标宽：不认它，就把它读成一根不动的游标。认了它，色区照样接得起来，也不禁点。"""
        for x in (560.0, 690.0, 768.0):                                                          # 底色上、蓝区里、黄区里
            image = scene(cursor=600.0, blue=(640, 740), yellow=(760, 786), wall=(x, 1.0))
            view = read_frame(image, DEFAULTS, self.units())
            (a, b), = view.units["wall"]
            self.assertTrue(abs(a - x) <= 1 and abs(b - x - sim.WALL) <= 1, (x, a, b))
            self.assertAlmostEqual(view.cursor, 600.0, delta=1.0)
            self.assertEqual((view.blue, view.yellow, view.unknown), ((640, 740), (760, 786), []))
            limits = Limits()
            for unit in self.units():
                if unit.name in view.units:
                    unit.rule(view.units[unit.name], limits)
            self.assertEqual(limits.blocked, [])
            if x > 600:
                self.assertAlmostEqual(read_frame(image, DEFAULTS, self.units(but=("wall",))).cursor, x + 3.0, delta=2.0)
        self.assertNotIn("wall", read_frame(scene(), DEFAULTS, self.units()).units)

    SIZES = (0.1, 0.25, 0.45, 0.6, 0.75, 0.88, 1.0, 1.0, 0.85, 0.7, 0.55, 0.4)                   # 反弹壁长出来、又缩回去，每 0.02 秒一帧

    def test_a_wall_counts_while_it_grows_and_not_while_it_shrinks(self):
        """没长满就会把游标弹回去：长到四成高就算它在了，位置按长满算。缩着的不算在。两头都不当游标，也不把色区切断。"""
        for x in (560.0, 690.0, 768.0):                                                          # 底色上、蓝区里、黄区里
            units, seen = self.units(), []
            for i, size in enumerate(self.SIZES):
                view = read_frame(scene(cursor=580.0 + 4 * i, blue=(640, 740), yellow=(760, 786), wall=(x, size)), DEFAULTS, units, at=1.0 + 0.02 * i)
                self.assertAlmostEqual(view.cursor, 580.0 + 4 * i, delta=1.0, msg=(x, size))
                self.assertEqual((view.blue, view.yellow, view.unknown), ((640, 740), (760, 786), []), (x, size))
                seen.append("wall" in view.units)
                if seen[-1]:
                    (a, b), = view.units["wall"]
                    self.assertTrue(abs(a - x) <= 1 and abs(b - x - sim.WALL) <= 1, (x, size, a, b))
            self.assertEqual(seen, [False] * 2 + [True] * 6 + [False] * 4, x)
        units = self.units()
        read_frame(scene(blue=(640, 740), wall=(690.0, 0.6)), DEFAULTS, units, at=1.0)           # 没长满就被碰了，一直没见它长满过：隔了一阵再看还是半截的，是在缩
        self.assertNotIn("wall", read_frame(scene(blue=(640, 740), wall=(690.0, 0.6)), DEFAULTS, units, at=1.2).units)

    def test_a_growing_wall_is_not_a_new_round(self):
        """它在蓝区里冒头，会把蓝区切成两截、下一帧又接回去：看着像边往外跳了，其实没换回合（2026-12-31 PC 两次这样重来，照着误读的游标出了手）。"""
        def broken(but=()):
            rnd, units = Round(dict(DEFAULTS), Carry(DEFAULTS), Delay(DEFAULTS)), self.units(but=but)
            for i, size in enumerate(self.SIZES):
                t = 1.0 + 0.02 * i
                view = read_frame(scene(cursor=560.0 + 4 * i, blue=(640, 740), yellow=(-500, -490), wall=(700.0, size)), DEFAULTS, units, at=t)
                if i and rnd.changed(view, t):
                    return True
                rnd.add(view, t)
            return False

        self.assertFalse(broken())
        self.assertTrue(broken(but=("wall",)))

    def test_half_a_wall_is_told_from_other_bits_of_white(self):
        """半截墙是上下居中的一小条白。黄蓝交界的缝也有一截发白，不居中；泡泡球里的数字、反光居中，旁边有海草的绿色（鱼还没认出来时，球不归泡泡球单元管）。"""
        y0, h = sim.BAND[1], sim.BAND[3]

        def seen(top, **more):
            image = scene(cursor=540.0, blue=(620, 760), **more)
            image[y0 + top:y0 + top + 11, 659:662] = (235, 235, 235)
            return "wall" in read_frame(image, DEFAULTS, self.units(), at=1.0).units

        self.assertTrue(seen((h - 11) // 2))
        self.assertFalse(seen(4))
        self.assertFalse(seen((h - 11) // 2, ball=(668.0, 1.0, 3)))

    def test_white_beyond_the_ends_is_not_the_cursor(self):
        """打中时的闪光会在条的两头留一道白，比停着的游标宽：折返两端以外的不算。"""
        for x in (497, 838):
            image = scene(cursor=700.0, blue=(650, 760))
            y0, h = sim.BAND[1], sim.BAND[3]
            image[y0:y0 + h, x:x + 5] = 255
            self.assertAlmostEqual(read(image).cursor, 700.0, delta=1.0)
        self.assertAlmostEqual(read(scene(cursor=821.0, blue=(650, 760))).cursor, 821.0, delta=1.0)

    def test_the_cursor_is_still_read_when_it_touches_the_wall(self):
        units = self.units()
        read_frame(scene(cursor=640.0, blue=(560, 740), wall=(690.0, 1.0), tips=True), DEFAULTS, units, at=1.0)
        for i, x in enumerate((684.0, 689.0, 692.0, 695.0)):                                     # 贴上去、叠在一起：墙照记着的位置算，游标看条上方的尖头
            view = read_frame(scene(cursor=x, blue=(560, 740), wall=(690.0, 1.0), tips=True), DEFAULTS, units, at=1.05 + 0.02 * i)
            self.assertAlmostEqual(view.cursor, x, delta=1.5)
            self.assertAlmostEqual(view.units["wall"][0][0], 690, delta=2.0)
        away = read_frame(scene(cursor=640.0, blue=(560, 740), tips=True), DEFAULTS, units, at=1.3)
        self.assertNotIn("wall", away.units)                                                     # 没了就是没了

    def bounce(self, wall, dt=0.02, until=1.2, since=0.0, gone=None, speed=230.0, unread=0.0):
        """游标 0 秒从左端出发，wall 是墙的左沿（离左端多远），since 秒冒出来；碰到就折返、墙跟着没，gone 给了就是墙自己在那一刻没了。
        unread：碰墙前后这么久读不到游标。逐帧喂进去，返回 (回合, 真的在哪, 几时碰的)。"""
        cfg = dict(DEFAULTS, speed_blend=True, fit_frames=24)
        carry = Carry(cfg)
        carry.known, carry.sure = (speed, 2.4), True
        rnd = Round(cfg, carry, Delay(cfg))
        rnd.steady, span = True, rnd.span
        side = (speed * since) % (2 * span)
        left = side <= wall + sim.WALL / 2                                                       # 冒出来时游标在它左边
        touch = (wall - 1.0 + 1.9) / speed if left else (2 * span - wall - sim.WALL - 1.0 + 1.9) / speed

        def where(t):
            s = speed * t
            if (gone is None or touch < gone) and t > touch:                                     # 弹回来：往右走的改往左，往左走的改往右
                turn = speed * touch
                s = 2 * span - turn + (s - turn) if left else 2 * span + (2 * span - turn) + (s - turn)
            m = s % (2 * span)
            return rnd.lo + (m if m <= span else 2 * span - m)

        for t in np.arange(dt, until + 1e-9, dt):
            there = since <= t < min(touch, gone or 99.0)
            seen = None if abs(t - touch) < unread else where(t)
            rnd.add(View(ring=True, cursor=seen, units={"wall": [(rnd.lo + wall, rnd.lo + wall + sim.WALL)]} if there else {}), float(t))
        return rnd, where, touch

    def test_the_cursor_turns_back_at_the_wall(self):
        """没碰上之前就推得到碰墙之后在哪；碰过之后接着推，不当成卡顿、也不重新量快慢。从右边撞上去也一样。"""
        for wall, since, until in ((160.0, 0.1, 0.62), (160.0, 0.1, 0.78), (160.0, 0.1, 1.1), (120.0, 0.9, 1.6), (120.0, 0.9, 2.3)):
            rnd, where, touch = self.bounce(wall, since=since, until=until)
            for ahead in (0.05, 0.12, 0.3):
                self.assertAlmostEqual(float(rnd.where(until + ahead)), where(until + ahead), delta=4.0, msg=(wall, until, ahead))
            self.assertAlmostEqual(rnd.when(where(until + 0.12), until + 0.12), until + 0.12, delta=0.02)
            self.assertEqual((rnd.bumps, rnd.hitches, bool(rnd.lost)), (int(until > touch), 0, False))
        rnd, _, _ = self.bounce(160.0, since=0.1, until=0.62)                                     # 过了墙再落点的，余量放宽一点
        early, late = rnd.unsure(np.array([0.66, 0.9]), 0.0, 0.01)
        self.assertGreater(late, early + 0.5)

    def test_a_wall_that_is_gone_before_the_cursor_comes_is_passed(self):
        rnd, where, _ = self.bounce(160.0, since=0.1, gone=0.6, until=0.9)
        self.assertAlmostEqual(float(rnd.where(1.0)), where(1.0), delta=2.5)
        self.assertEqual((rnd.bumps, rnd.hitches), (0, 0))

    def test_a_bounce_that_was_not_seen_is_still_counted(self):
        """取一帧要 0.17 秒的机器，两帧之间就碰完了；贴着墙的那几帧读不到游标也一样：墙没了、照算也该碰上了，就当它弹回来了。"""
        for options in (dict(dt=0.17, until=1.02), dict(unread=0.07, until=0.72), dict(unread=0.07, until=0.9)):
            rnd, where, _ = self.bounce(150.0, since=0.1, **options)
            now = options["until"]
            self.assertAlmostEqual(float(rnd.where(now + 0.1)), where(now + 0.1), delta=5.0, msg=options)
            self.assertEqual((rnd.bumps, bool(rnd.lost)), (1, False), options)

    def test_a_stop_is_told_from_a_turn(self):
        """两次读到同一个位置：走到头、碰了墙会折回来，那一下不算停；隔得近还停在离头不远的地方，就是真停了
        （原来拿「一共停了多久」去算会不会是折返，停得越久越不敢认，天空岛十四轮里 3 次打中当成了点空）。"""
        def held(x, dt, wall=None, many=6):
            rnd, now = model(x0=x - 200.0 * 0.06 * 3, frames=4, dt=0.06, blue=None)
            if wall:
                rnd.wall = wall
            for i in range(1, many):
                rnd.add(View(ring=True, cursor=x), now + dt * i)
            return rnd.rested(View(ring=True, cursor=x), now + dt * many)

        self.assertGreater(held(600.0, 0.02), 0.09)
        self.assertGreater(held(800.0, 0.02), 0.09)                                              # 离右端 21 px
        self.assertEqual(held(819.0, 0.02, many=1), 0.0)
        for off in (3, 5, 9):                                                                    # 挨着反弹壁停下的：来回一趟用不了那么久，待得更久就是真停了
            wall = (600.0 + off - 510, 600.0 + off + 7 - 510)
            self.assertEqual(held(600.0, 0.02, wall=wall, many=1), 0.0)
            self.assertGreater(held(600.0, 0.02, wall=wall, many=7), 0.13)

    def play(self, hp, count=8, seed=20261230, cfg=None, units=None, know=True, io=None, **game):
        """连着打 count 条深渊巨口的鱼（血量给成打不完）。返回合计。"""
        from fishing.fishing_species import Book
        rng, book = np.random.default_rng(seed), Book(here=4)
        book.look = lambda hp, now=None, look=book.look: look(hp, 3600.0 * 9 + self.HALF.get(hp, 900.0)) if know else None
        op = Operator({"margin": 1.5, "margin_yellow": 1.2, "yellow_halo": 4.0, "yellow_deep": 2.0, "yellow_squeeze": 0.6, "speed_blend": True, "fit_frames": 24,
                       "frame_at": 0.25, "delay_start": 0.1, **(cfg or {})}, units=units, book=book)
        total = dict(share=0, lines=[], outs=[], logs=[])
        for _ in range(count):
            made = sim.Game(rng, t_bar=float(rng.uniform(0, 5)), hp=9999, seconds=23.4, rounds=None, width=(152, 152), miss_cost=1.1, fail_cost=1.0,
                            fish_hp=hp, speed=table_speed(hp, sea=4), yellow=(21, 22), halo=4.0, **game)
            played = sim.SimIO(made, rng, **(io or SkyIsland.ADB))
            total["outs"].append(op.play(played, hooked=True))
            made.advance(played.now() + 1.0)
            logs = [what for _, what in made.log]
            total["share"] += 2 * logs.count("crit") + logs.count("hit")
            total["logs"] += logs
            total["lines"] += played.lines
        return total

    def test_fish_behind_walls(self):
        """无鳍豚：不认墙的话把它当游标、瞄着墙后面点；认了就几乎不点空。没认出是哪种鱼的时候也防着。"""
        blind = [u for u in UNITS if u.name != "wall"]
        on, off = self.play(3080, **self.WALL), self.play(3080, units=blind, **self.WALL)
        self.assertLessEqual(on["logs"].count("miss"), 2)
        self.assertGreater(off["logs"].count("miss"), 5)
        self.assertLess(on["logs"].count("fail"), 0.7 * off["logs"].count("fail"))
        self.assertGreater(on["share"], 1.1 * off["share"])
        self.assertAlmostEqual(sum(out["bumps"] for out in on["outs"]), on["logs"].count("bump"), delta=3)
        self.assertLessEqual(sum(out["hitches"] for out in on["outs"]), 3)
        unknown = self.play(3080, know=False, **self.WALL)
        self.assertLessEqual(unknown["logs"].count("miss"), 3)
        self.assertGreater(unknown["share"], 1.1 * off["share"])

    def test_walls_on_a_slow_machine(self):
        """取一帧要 0.17 秒：碰墙多半看不见，照样少点空、多打。"""
        slow = dict(io=dict(grab=(0.17, 0.02), stale=0.02, tap=(0.08, 0.006), tap_block=0.052, shot_at=(0.1, 0.4)), **self.WALL)
        on, off = self.play(3080, **slow), self.play(3080, units=[u for u in UNITS if u.name != "wall"], **slow)
        self.assertLess(on["logs"].count("miss"), 0.6 * off["logs"].count("miss"))
        self.assertGreater(on["share"], 1.15 * off["share"])

    # —— 泡泡球 ——
    def test_a_ball_is_off_limits_wider_than_it_looks(self):
        """认叶子定球心：盖住的色区接得起来，判定那么宽的一段都不许点。鱼不会这一招就不认，照旧当不明的列。"""
        image = scene(cursor=540.0, blue=(600, 760), yellow=(770, 792), ball=(680.0, 1.0, 4))
        units = self.units("bubble")
        view = read_frame(image, DEFAULTS, units, at=1.0)
        (a, b), = view.units["bubble"]
        self.assertAlmostEqual((a + b - 1) / 2.0, 680.0, delta=1.5)
        self.assertAlmostEqual(b - a, 2 * sim.BALL, delta=3)
        self.assertEqual((view.blue, view.yellow, view.unknown), ((600, 760), (770, 792), []))
        limits = Limits()
        next(u for u in units if u.name == "bubble").rule(view.units["bubble"], limits)
        (low, high), = limits.blocked
        self.assertTrue(abs(low - 680 + sim.BALL_REACH) <= 1.5 and abs(high - 680 - sim.BALL_REACH) <= 1.5)
        plain = read_frame(image, DEFAULTS, self.units(), at=1.0)
        self.assertNotIn("bubble", plain.units)
        self.assertTrue(any(lo <= 680 <= hi for lo, hi in plain.unknown))
        self.assertNotIn("bubble", read_frame(scene(yellow=(-500, -490), hold=SkyIsland.GREEN), DEFAULTS, self.units("bubble"), at=1.0).units)       # 绿区不是叶子
        beside = read_frame(scene(cursor=540.0, blue=(560, 640), yellow=(707, 729), ball=(680.0, 1.0, 4)), DEFAULTS, self.units("bubble"), at=1.0)
        self.assertEqual((beside.yellow, beside.yellow_edges), ((707, 729), (False, True)))       # 球外面有一圈暗边，挨着它的那头不算看得清

    def test_the_ball_is_placed_by_its_right_leaf(self):
        """球里左边也有一缕叶子，偶尔够宽：取最右边那片。读数变了就重新数，连着两眼对得上才拿来点。"""
        units = self.units("bubble")
        ball = next(u for u in units if u.name == "bubble")
        ball.start = 0.0
        image, off = scene(cursor=540.0, blue=(600, 760), ball=(680.0, 1.0, 4)), scene(cursor=540.0, blue=(600, 760), ball=(686.0, 1.0, 4))
        y0 = sim.BAND[1]
        image[y0 + 4:y0 + 15, 662:670] = sim.BALL_LEAF
        (a, b), = read_frame(image, DEFAULTS, units, at=2.4).units["bubble"]
        self.assertAlmostEqual((a + b - 1) / 2.0, 680.0, delta=1.5)
        read_frame(off, DEFAULTS, units, at=2.42)                                                # 刚冒出来的那几帧偏右几个像素
        read_frame(off, DEFAULTS, units, at=2.44)
        self.assertAlmostEqual(ball.target(2.44)[0], 686.0, delta=1.5)
        read_frame(image, DEFAULTS, units, at=2.46)
        self.assertIsNone(ball.target(2.46))
        read_frame(image, DEFAULTS, units, at=2.48)
        self.assertAlmostEqual(ball.target(2.48)[0], 680.0, delta=1.5)

    def test_a_ball_clicked_while_it_grows_is_as_good_as_popped(self):
        """冒出来 0.6 秒以内点它，它要等长成才散：不再点第二下，散了马上认账；过了该散的时候还在，才又拿来点。瞄着别处、它正好冒出来吃掉那一击的，也算。"""
        units = self.units("bubble")
        ball = next(u for u in units if u.name == "bubble")
        image, empty = scene(cursor=540.0, blue=(600, 760), ball=(680.0, 1.0, 4)), scene(cursor=540.0, blue=(600, 760))
        seen = lambda picture, t: "bubble" in read_frame(picture, DEFAULTS, units, at=t).units

        def fresh():
            ball.reset()
            ball.start = 10.0                                                                    # 12.0 冒出来
        for when, aim, taken in ((12.4, 664.0, True), (11.95, 690.0, True), (12.4, 640.0, False), (11.7, 680.0, False)):
            fresh()
            if when < 12.3:
                ball.struck(when, 600.0, aim)
            self.assertTrue(seen(image, 12.35) and seen(image, 12.37))
            if when > 12.3:
                self.assertIsNotNone(ball.target(12.37))
                ball.struck(when, 600.0, aim)
            self.assertTrue(seen(image, 12.55) and seen(image, 12.57))
            self.assertEqual(ball.target(12.57) is None, taken, (when, aim))
            self.assertTrue(ball.young(12.5) and not ball.young(12.7))
            self.assertEqual(seen(empty, 12.62), not taken)                                      # 点过的，看不见就是破了；没点过的，断一两帧还当它在
            self.assertTrue(seen(image, 13.1) and seen(image, 13.12))
            self.assertIsNotNone(ball.target(13.12))
        fresh()
        self.assertTrue(seen(image, 13.4) and seen(image, 13.42))
        ball.struck(13.45, 600.0, 670.0)                                                         # 长成了的：点完半秒还在，就是没破
        self.assertTrue(seen(image, 13.6) and seen(image, 13.62))
        self.assertIsNone(ball.target(13.62))
        self.assertTrue(seen(image, 14.0))
        self.assertIsNotNone(ball.target(14.0))

    def test_the_green_zone_is_pieced_together_behind_a_ball(self):
        """泡泡球盖住绿区的一截：照露着的补全，盖住哪一头、中间都行。另一块被游标压着、说不准是哪边的，宁可这一帧不认。"""
        on = {**DEFAULTS, "hold_try": True}
        look = lambda **more: read_frame(scene(blue=(700, 760), yellow=(-500, -490), hold=SkyIsland.GREEN, **more), on, self.units("bubble"), at=1.0).units
        for x in (596.0, 606.0, 620.0, 643.0, 666.0, 680.0, 690.0):
            units = look(cursor=540.0, ball=(x, 1.0, 4))
            self.assertIn("hold", units, x)
            for got, want in zip(units["hold"], SkyIsland.GREEN):
                self.assertTrue(all(abs(g - w) <= 4 for g, w in zip(got, want)), (x, got))
        for x in (555.0, 731.0):                                                                 # 球在旁边，游标从绿区上面走过去：不会把绿区认到球那边去
            for cursor in range(590, 700, 3):
                for got, want in zip(look(cursor=float(cursor), ball=(x, 1.0, 4)).get("hold", []), SkyIsland.GREEN):
                    self.assertTrue(all(abs(g - w) <= 10 for g, w in zip(got, want)), (x, cursor, got))
        self.assertNotIn("hold", read_frame(scene(yellow=(-500, -490), ball=(640.0, 1.0, 4)), on, self.units("bubble"), at=1.0).units)
        glow = scene(cursor=672.0, blue=(700, 760), yellow=(-500, -490), hold=SkyIsland.GREEN, ball=(555.0, 1.0, 4))
        y0, h = sim.BAND[1], sim.BAND[3]
        for a, b in ((655, 670), (675, 690)):                                                    # 实机游标两边的暗光很宽，整块绿的都看不出来：缺的那块也可能在球底下
            glow[y0:y0 + h, a:b] = sim.HALO
        self.assertNotIn("hold", read_frame(glow, on, self.units("bubble"), at=1.0).units)

    def test_blue_beside_the_green_waits_until_the_press_is_clear_of_it(self):
        """绿区按下起算：点一下要按住五十毫秒，按下时还在绿块里的扣一次点空的时间。往后等到按下时已经出来了再打；这一回合里等不到才照打，留痕里标出来。"""
        green, (rnd, now) = [(580, 607), (639, 666)], model(blue=(640.0, 760.0), yellow=None)
        near = pick(rnd, now, Limits(blocked=[(580, 666)]), spread=0.001)
        far = pick(rnd, now, Limits(blocked=[(580, 666)], grips=green, held=0.08), spread=0.001)
        edge = DEFAULTS["hold_edge"] * (sim.HI - sim.LO)
        self.assertLess(near.x - 0.08 * 200, 666)
        self.assertGreater(far.x - 0.08 * 200, 666 + edge + 2)                                   # 刚离开几个像素的也不要
        self.assertLess(far.x, 666 + edge + 0.08 * 200 + far.margin_blue + 2)
        self.assertEqual((far.zone, far.gripped, near.gripped, near.away), ("blue", False, False, None))
        self.assertAlmostEqual(far.away, far.x - 0.08 * 200 - 666, delta=1)
        rnd, now = model(blue=(640.0, 694.0), yellow=None, rates=(0.0, 0.0))                      # 右边只剩一小截，回来的时候也没了：挑里面离绿块最远的那一刻
        rnd.fail_time = lambda now: 1.2
        for cold in (False, True):
            last = rnd.choose(now, 0.1, 0.001, Limits(blocked=[(580, 666)], grips=green, held=0.08), 1.0, 1.0, cold=cold)
            self.assertEqual((last.zone, last.gripped), ("blue", True))
            self.assertAlmostEqual(last.x, 694 - last.margin_blue, delta=1.5)

    def test_a_wall_or_ball_over_the_yellow_is_not_a_new_round(self):
        """打中后的停顿里它们冒出来盖住了黄区：黄区没换地方，只是看不见了。"""
        rnd, _ = model(blue=(600.0, 680.0), yellow=(700.0, 712.0))
        then = View(ring=True, cursor=640.0, blue=(600, 680), yellow=(700, 712))
        now = lambda **units: View(ring=True, cursor=640.0, blue=(600, 680), units=units)
        self.assertTrue(rnd.shifted(now(), then, 640.0))
        self.assertFalse(rnd.shifted(now(wall=[(702, 709)]), then, 640.0))
        self.assertFalse(rnd.shifted(now(bubble=[(690, 730)]), then, 640.0))

    def test_the_ball_keeps_its_timetable(self):
        """第一回合出发 2 秒后冒出来、7 秒到点，7 秒一轮。正在散掉的不算；点过它、又看不见了，就是破了。"""
        units = self.units("bubble")
        ball = next(u for u in units if u.name == "bubble")
        ball.start = 10.0
        image, empty = scene(cursor=540.0, blue=(600, 760), ball=(680.0, 1.0, 4)), scene(cursor=540.0, blue=(600, 760))
        seen = lambda picture, t: "bubble" in read_frame(picture, DEFAULTS, units, at=t).units
        self.assertFalse(seen(image, 11.5))                                                      # 还没到冒出来的时候
        self.assertIsNone(ball.target(11.5))
        self.assertTrue(seen(image, 12.4))
        self.assertIsNone(ball.target(12.4))                                                     # 头一眼不拿来点
        self.assertTrue(seen(image, 12.42))
        self.assertAlmostEqual(ball.target(12.42)[0], 680.0, delta=1.5)
        self.assertAlmostEqual(ball.target(12.42)[1], 17.0, delta=0.01)
        self.assertTrue(seen(empty, 12.5))                                                       # 断一两帧还当它在
        self.assertFalse(seen(empty, 12.7))
        self.assertFalse(seen(image, 17.1))
        self.assertTrue(seen(image, 19.4) and seen(image, 19.42))
        self.assertAlmostEqual(ball.target(19.42)[1], 24.0, delta=0.01)
        ball.struck(19.5, 640.0, 676.0)
        self.assertFalse(seen(empty, 19.6))
        ball.start = None
        self.assertTrue(seen(image, 30.0) and seen(image, 30.02))                                # 不知道几时开始的：照头一眼算，宁可算早
        self.assertAlmostEqual(ball.target(30.02)[1], 34.3, delta=0.01)

    def test_a_ball_on_the_way_is_popped_first(self):
        op = Operator({"bubble_pop": True, "speed_blend": True}, units=[u for u in UNITS if u.name == "bubble"])
        ball = op.units[0]
        ball.start, ball.x0, ball.reach, ball.spot = 0.0, 482, 25.0, [640.0 - 482, 2.3, 2.5, 5]
        rnd, now = model(x0=520.0, frames=6, dt=0.1, blue=(680.0, 780.0))                          # 0.5 秒走到 620，球在 640
        t0 = 2.5 - now
        rnd.cur = [(c + t0, p) for c, p in rnd.cur]
        for edges in rnd.edges:
            edges[:] = [(t + t0, x) for t, x in edges]
        rnd.blue = (rnd.blue[0] + t0, *rnd.blue[1:])
        plan = lambda before, start=2.5: op.pop_plan(rnd, start, 0.05, before)
        pick = plan(2.95)
        self.assertEqual((pick.zone, pick.why), ("ball", "ball"))
        self.assertTrue(abs(pick.x - 640.0) <= 25.0 - 3.0)
        self.assertLessEqual(pick.t + op.cfg["bubble_gap"], 2.95)
        self.assertIsNone(plan(2.7))                                                             # 离下一击太近
        self.assertIsNotNone(plan(None))
        ball.start = 2.5 - 6.9                                                                   # 再过 0.1 秒就到点了
        self.assertIsNone(plan(None))
        ball.start, ball.spot = 0.0, [560.0 - 482, 2.3, 2.5, 5]                                  # 已经走过去了，回来要等很久：下一击在它前面
        self.assertIsNone(plan(2.95))
        ball.spot = [640.0 - 482, 2.3, 2.5, 5]
        early = plan(None).x
        rnd.green = [(530, 557), (590, 617)]                                                     # 球挨着绿区：按下时得已经离开那块（点一下走 10 px）
        far = plan(None).x
        op.cfg["hold_edge"] = 0.0
        near = plan(None).x
        self.assertGreater(near, max(early, 617 + 10 + 2))
        op.cfg["hold_edge"] = DEFAULTS["hold_edge"]
        self.assertAlmostEqual(far - near, DEFAULTS["hold_edge"] * (sim.HI - sim.LO), delta=1.5)
        rnd.green = [(590, 660), (690, 760)]
        self.assertIsNone(plan(2.95))
        rnd.unsure = lambda ts, spread, reach: np.full(len(ts), 1.0)                             # 推得再准，松开时挨着右边那块也不行：球照破，绿区照扣
        rnd.green = [(570, 597), (658, 685)]
        self.assertLess(plan(None).x, 658 - 2 - DEFAULTS["hold_edge"] * (sim.HI - sim.LO) + 0.01)
        rnd.green = [(590, 617), (645, 672)]
        self.assertIsNone(plan(None))
        del rnd.unsure
        rnd.green = None
        op.cfg["bubble_pop"] = False
        self.assertIsNone(plan(2.95))

    def test_where_it_stopped_outranks_the_word(self):
        """游标停在黄区里、按住松开之后停在绿区右块里，就是 CRITICAL：警示牌贴着字时光晕会认成 HIT，不照字记。"""
        real = fo.read_text

        def misread(look, hold=None):
            kind, share = real(look, hold)
            return "hit" if kind == "crit" else kind, share

        with unittest.mock.patch.object(fo, "read_text", misread):
            fish = self.play(3080, count=3, cfg={"hold_try": True}, hold=0.4)
        outs, crits = fish["outs"], fish["logs"].count("crit")
        self.assertGreater(sum(out["holds"] for out in outs), 5)
        self.assertGreaterEqual(sum(out["holds_ok"] for out in outs), sum(out["holds"] for out in outs) - 2)
        self.assertGreaterEqual(sum(out["crit"] for out in outs), 0.9 * crits)

    def test_fish_with_balls(self):
        """桶眼鱼：顺路点破，到点加距离的就少；点破之后马上接着打，不当成点空。不开就一个都不特意点，只是让开。"""
        on, off = self.play(2600, cfg={"bubble_pop": True}, **self.BALL), self.play(2600, **self.BALL)
        tried, popped = (sum(out[key] for out in on["outs"]) for key in ("balls", "balls_ok"))
        self.assertGreaterEqual(popped, 10)
        self.assertGreaterEqual(popped, 0.9 * tried)
        self.assertLess(on["logs"].count("burst"), 0.7 * off["logs"].count("burst"))
        self.assertLessEqual(on["logs"].count("miss"), 2)
        self.assertGreater(on["share"], 0.95 * off["share"])
        self.assertEqual(sum(out["balls"] for out in off["outs"]), 0)
        old = self.play(2600, units=[u for u in UNITS if u.name != "bubble"], **self.BALL)       # 不认球：瞄着它旁边的色区，点在了它的判定里
        self.assertLess(off["logs"].count("pop"), 0.6 * old["logs"].count("pop"))
        pops = [line for line in on["lines"] if line["k"] == "res" and line["text"] == "pop"]
        self.assertEqual(len(pops), popped)
        self.assertEqual({line["zone"] for line in pops}, {"ball"})
        self.assertEqual(on["logs"].count("pop"), popped)                                        # 还在长的那几个也算点破了，没有点第二下的
        aims = [line["aim"] for line in on["lines"] if line["k"] == "tap" and line["zone"] == "ball"]
        self.assertLess(np.median([min(line["got"] - aim for aim in aims if aim < line["got"]) for line in pops]), 0.14)     # 看见它没了就收账，不多等

    def test_it_stops_trying_when_the_ball_will_not_pop(self):
        """点了没破（和知道的规律对不上）：连着两下就不再点，免得白搭出手。"""
        def hard(game, t):                                                                       # 点在球上照样被吃掉，球却不破
            ball = game.ball_at(t)
            click(game, t)
            if ball and ball[3] is not None:
                ball[3] = None

        click = sim.Game._click
        with unittest.mock.patch.object(sim.Game, "_click", hard):
            total = self.play(2600, count=4, cfg={"bubble_pop": True}, **self.BALL)
        self.assertEqual(sum(out["balls"] for out in total["outs"]), 2)
        self.assertEqual(sum(out["balls_ok"] for out in total["outs"]), 0)

    def test_whales_hold_and_pop(self):
        """鲸鲨：绿区和泡泡球都会。球盖在绿块上就不按；按下之前顺路点得破就先点它。点绿区旁边的蓝区、压在绿区上的球，按下时都不在绿块里。"""
        total = self.play(3900, count=16, cfg={"bubble_pop": True, "hold_try": True}, hold=0.4, **self.BALL)
        holds = sum(out["holds"] for out in total["outs"])
        self.assertGreaterEqual(holds, 40)
        self.assertGreaterEqual(total["logs"].count("held"), 0.9 * holds)
        self.assertGreaterEqual(sum(out["balls_ok"] for out in total["outs"]), 16)
        self.assertLessEqual(total["logs"].count("miss"), 6)
        self.assertLessEqual(total["logs"].count("slip"), 3)                                     # 不看按下在哪的话，十六条里有七八次
        kept = [what for what in total["logs"] if what in ("pop", "held", "hit", "crit", "fail")]
        self.assertGreaterEqual(sum(a == "pop" and b == "held" for a, b in zip(kept, kept[1:])), 2)       # 同一回合里先点破、再按住松开

    def test_a_block_under_a_ball_is_not_pressed(self):
        op = Operator({"speed_blend": True})
        op.carry.speed, op.carry.shrink = 200.0, 40.0
        rnd, now = model(x0=520.0, blue=(600.0, 780.0), rates=(40.0, 40.0), carry=op.carry)
        rnd.green = [(650, 677), (709, 736)]
        self.assertIsNotNone(op.hold_plan(rnd, View(), now, 0.1))
        for span, fine in (((640, 680), False), ((715, 755), False), ((740, 780), True)):
            self.assertEqual(op.hold_plan(rnd, View(units={"bubble": [span]}), now, 0.1) is not None, fine, span)
        op.cfg["hold_ball"] = True                                                               # 试手：压着左边那块的照按，压着右边那块的还是不按
        over = lambda span: op.hold_plan(rnd, View(units={"bubble": [span]}), now, 0.1)
        self.assertEqual((over((640, 680))[5], over((715, 755)), over((740, 780))[5]), (True, None, False))
        op.over_fails = 2
        self.assertIsNone(over((640, 680)))

    def test_pressing_on_a_ball_stops_after_two_failures(self):
        """压着球按：成了就接着试；要是球连按下也挡，连着两次没成，这次任务就不再这么按。"""
        cfg = {"bubble_pop": True, "hold_try": True, "hold_ball": True}
        fine = self.play(3900, count=16, cfg=cfg, hold=0.4, **self.BALL)
        overs, done = (sum(out[key] for out in fine["outs"]) for key in ("overs", "overs_ok"))
        self.assertGreaterEqual(overs, 5)
        self.assertGreaterEqual(done, 0.8 * overs)
        press, click = sim.Game.press, sim.Game._click
        on_ball = lambda game, t: bool(game.ball_at(t)) and abs(game.cursor(t) - game.ball_at(t)[2]) <= sim.BALL_REACH + 5

        def shut(game, t):                                                                       # 在球上按下的不算数
            press(game, -1.0 if on_ball(game, t) else t)

        def lost(game, t):                                                                       # 在球上按下的，松开时什么反应都没有
            if game.pressed is not None and t - game.pressed > 0.12 and on_ball(game, game.pressed):
                return
            click(game, t)

        def ended(game, t):                                                                      # 在球上按下的，一松开这一回合就 FAIL 了
            if game.pressed is not None and t - game.pressed > 0.12 and on_ball(game, game.pressed):
                game.t_fail = t + 0.02
                return
            click(game, t)

        for name, broken in (("press", shut), ("_click", lost), ("_click", ended)):
            with unittest.mock.patch.object(sim.Game, name, broken):
                total = self.play(3900, count=16, cfg=cfg, hold=0.4, **self.BALL)
            went = [line for line in total["lines"] if line["k"] == "res" and line["zone"] == "hold"]
            over = [bool(line.get("over")) for line in total["lines"] if line["k"] == "hold"]
            went = [line["text"] == "crit" for line, one in zip(went, over) if one and line.get("by") != "end"]       # 鱼打完了、没见到结果的不算
            twice = [i for i in range(1, len(went)) if not went[i] and not went[i - 1]]
            self.assertEqual(twice, [len(went) - 1], (name, went))                                # 连着两次没成，后面就没有了（正赶上球到点没了的那几次照样成，重新数）

    def test_a_green_first_round_is_held_before_the_fish_is_known(self):
        """头一回合鱼还没认出来，绿区照认照按：不然瞄着它旁边的蓝区，按下时在绿块里，白扣一次时间。"""
        total = self.play(3900, know=False, cfg={"hold_try": True}, hold=0.5)
        self.assertGreaterEqual(total["logs"].count("held"), 15)
        self.assertLessEqual(total["logs"].count("slip"), 2)


if __name__ == "__main__":
    unittest.main()
