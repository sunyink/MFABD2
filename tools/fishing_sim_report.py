"""截图操作器在模拟器上的成绩表，调参与看单局留痕用。

用法：
  python -B tools/fishing_sim_report.py                 各档延迟下的汇总表
  python -B tools/fishing_sim_report.py trace <档> <种子> [窄|墨]   打印一条鱼的逐帧留痕与游戏里的真实结局
要录像里量到的真实回合，数据不在仓库里：环境变量 MFABD2_FISHING_ROUNDS 指到那份 JSON。
"""

from pathlib import Path
import sys

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "tools"))
from utils.fishing_operator import Operator  # noqa: E402
import fishing_sim as sim  # noqa: E402
from test_fishing_operator import PROFILES, play_many  # noqa: E402


def table():
    print("档        场景     钓上   每鱼秒  每鱼击  命中中黄区  点空占比  FAIL/鱼  结果误报/分不清  delay(估/真)")
    for name in PROFILES:
        narrow = [r for r in sim.REAL_ROUNDS if r[1] - r[0] < 100]
        for label, args in (("实测回合", {}), ("其中窄的", {"rounds": narrow}), ("带墨", {"ink": True}),
                            ("随机摆", {"rounds": None})):
            t = play_many(name, 200, seed=20261207, **args)
            fish = t["caught"] + t["lost"]
            landed = t["hit"] + t["crit"]
            print(f"{name:9s} {label:6s} {t['caught'] / fish:6.1%} {t['seconds'] / fish:7.2f} {t['clicks'] / fish:7.2f}"
                  f" {t['crit'] / max(1, landed):10.1%} {t['miss'] / max(1, t['clicks']):9.1%} {t['fail'] / fish:8.2f}"
                  f" {t['other']:8d}/{t['unknown']:<4d}  {t['op'].delay.value():.3f}/{float(np.median(t['true_delay'])):.3f}")


def trace(profile, seed, kind):
    rng = np.random.default_rng(seed)
    args = {"窄": {"rounds": [r for r in sim.REAL_ROUNDS if r[1] - r[0] < 100]}, "墨": {"ink": True}}.get(kind, {})
    game = sim.Game(rng, t_bar=1.0, speed=float(rng.choice([186, 209, 221, 231])), hp=3, **args)
    io = sim.SimIO(game, rng, **PROFILES[profile])
    begin = io.now()
    out = Operator().play(io)
    game.advance(io.now() + 1.0)
    for line in io.lines:
        print(line)
    print("游戏里:", [(round(t - begin, 3), what) for t, what in game.log], game.result, "速度", game.speed)
    print("操作器:", out)


if __name__ == "__main__":
    if not sim.REAL_ROUNDS:
        sys.exit("要录像里量到的真实回合：先把环境变量 MFABD2_FISHING_ROUNDS 指到那份 JSON")
    if len(sys.argv) > 1 and sys.argv[1] == "trace":
        trace(sys.argv[2], int(sys.argv[3]), sys.argv[4] if len(sys.argv) > 4 else "")
    else:
        table()
