"""截图操作器在模拟器上的成绩表，调参与看单局留痕用。

用法：
  python -B tools/fishing_sim_report.py [条数=200]                  各档延迟、各种场景下的汇总表
  python -B tools/fishing_sim_report.py trace <档> <种子> [场景]     打印一条鱼的留痕（不含逐帧）与游戏里的真实记录
场景：窄 / 墨 / 锁 / 牙 / 变速 / 随机摆。要录像里量到的真实回合，数据不在仓库里：环境变量 MFABD2_FISHING_ROUNDS 指到那份 JSON。
"""

from pathlib import Path
import sys

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "tools"))
from fishing.fishing_operator import Operator  # noqa: E402
import fishing_sim as sim  # noqa: E402
from test_fishing_operator import PROFILES, play_many  # noqa: E402


def scenes():
    narrow = [r for r in sim.REAL_ROUNDS if r[1] - r[0] < 100]
    return {"实测回合": {}, "窄": {"rounds": narrow}, "墨": {"ink": True}, "锁": {"lock": True}, "牙": {"teeth": True},
            "变速": {"speed_change": (1.5, 1.5)}, "随机摆": {"rounds": None}}


def table(count):
    print("档         场景      钓上   每鱼秒  每鱼击   对     偏     错   没见到字  黄区占命中  FAIL/鱼  余量中位(蓝/黄)  delay(估/真)")
    for name in PROFILES:
        for label, args in scenes().items():
            t = play_many(name, count, seed=20261207, **args)
            taps = max(1, t["taps"])
            picks = [line for line in t["lines"] if line["k"] == "pick" and line["then"] == "tap"]
            m_blue = [p["m_blue"] for p in picks if p["m_blue"] is not None]
            m_yel = [p["m_yel"] for p in picks if p["m_yel"] is not None]
            print(f"{name:10s} {label:6s} {t['caught'] / count:6.1%} {t['seconds'] / count:7.2f} {t['taps'] / count:7.2f}"
                  f" {t['ok'] / taps:6.1%} {t['near'] / taps:6.1%} {t['bad'] / taps:6.1%} {t['no_text'] / taps:8.1%}"
                  f" {t['crit'] / max(1, t['hit'] + t['crit']):10.1%} {t['fail'] / count:8.2f}"
                  f"   {np.median(m_blue) if m_blue else float('nan'):5.1f}/{np.median(m_yel) if m_yel else float('nan'):5.1f}"
                  f"   {t['op'].delay.value():.3f}/{float(np.median(t['true_delay'])) if t['true_delay'] else float('nan'):.3f}")


def trace(profile, seed, kind):
    rng = np.random.default_rng(seed)
    game = sim.Game(rng, t_bar=1.0, speed=float(rng.choice([186, 209, 221, 231])), hp=3, **scenes().get(kind, {}))
    io = sim.SimIO(game, rng, **PROFILES[profile])
    begin = io.now()
    out = Operator().play(io)
    game.advance(io.now() + 1.0)
    for line in io.lines:
        if line["k"] != "f":
            print(line)
    print("游戏里:", [(round(t - begin, 3), what) for t, what in game.log], game.result, "速度", game.speed)
    print("操作器:", out)


if __name__ == "__main__":
    if not sim.REAL_ROUNDS:
        sys.exit("要录像里量到的真实回合：先把环境变量 MFABD2_FISHING_ROUNDS 指到那份 JSON")
    if len(sys.argv) > 1 and sys.argv[1] == "trace":
        trace(sys.argv[2], int(sys.argv[3]), sys.argv[4] if len(sys.argv) > 4 else "")
    else:
        table(int(sys.argv[1]) if len(sys.argv) > 1 else 200)
