"""抛竿：按住抛竿键，看按钮左边那道蓄力弧填到几成，到了就松手（越满越容易遇到难钓的鱼）；力度 0 就是轻点一下。

位置与颜色（抛竿键、蓄力弧的圆心半径角度、填上的颜色）在节点 Agt_FishCast_Cfg 的 attach 里，各端各写。
蓄力条按下约 0.2 秒后开始涨、0.4 秒涨满、到顶立刻回落（安卓实测），所以不等看到涨满：正在涨、再过 lead 秒就到时就松手。
按下 dead 秒（默认 1）弧还没涨起来（读数没到过 0.3），就是这一竿没按上（背包满了、正赶上转场、点击没进游戏）：松手，记录里带 dead。
连着 dead 秒取不到图，看不见该几时松，也松手，记录里带 unseen：竿说不定已经抛出去了，抛没抛出去由等咬钩那一步照画面认。
"""

import time

import numpy as np

from .fishing_operator import _hsv, _inside

CAST_NODE = "Agt_FishCast_Cfg"
# 抛竿键按不下去时报的话。框架只报失败、不说为什么。2027-01-01 PC「PC客户端(Cursor)」：前台是管理员身份开的窗口，控制游戏的这边没有管理员权限，
# Windows 不让挪鼠标，点击全部作废，切到普通窗口就好（原来只说「输入方式可能不支持按住」，把人带偏了）
NO_PRESS = "抛竿键按不下去：PC 上多半是没有管理员权限（前台是管理员身份开的窗口时，系统不让挪鼠标），也可能是这种输入方式不支持按住"
CAST_DEFAULTS = {
    "point": [1130, 570],                            # 抛竿键
    # 蓄力弧：圆心 x, y，中线半径，起、止角度（屏幕坐标，0 向右、90 向下：从左下顺时针绕到右上）。安卓 12-09 夜的截图上量的
    "arc": [1138.5, 570.0, 110.7, 154.0, 294.0],
    # 填上的那一截是亮的（绿到尖上的黄再到发白，亮度 229 以上），没填的是暗青（亮度 100 上下）。只看亮度：中途它是什么颜色没有样本
    "fill": [[0, 0, 200], [180, 255, 255]],
    "level": 0.0,                                    # 0 轻点一下，1 蓄满
    "full": 0.96,                                    # 读数到这么多就算满（尖上读不到 1）
    "rate": 2.5,                                     # 蓄力条每秒涨多少的起步值（实测 0.4 秒从空到满）；这一竿里量得出来就用量到的
    # 松手到游戏认到大约要这么久：预计这么久之后涨到要的成数，现在就松。12-09 夜 30 竿按 0.08 松，蓄力条定在 0.90–1.0（半数 0.94），所以再晚一点
    "lead": 0.06,
    "gone": 0.6,                                     # 涨起来过之后读数连着这么久是 0：弧不见了（游戏自己把竿抛出去了），松手
    # 按下这么久弧还没涨起来（读数没到过 0.3）：这一竿没按上（背包满了、正赶上切昼夜的转场、点击没进游戏），松手，别按满 max_ms。
    # 正常 0.2 秒就开始涨、不到半秒就松手了。12-10 背包满时每一竿都按满了 6 秒，松手时「背包已满」那行字早没了，认不到。
    # 不能要求「一点没涨」：12-16 PC 有一竿没按上，开头两帧有团蓝光落在弧的起头、读成 0.064，就又按满了 6 秒
    "dead": 1.0,
    "after": 0.3,                                    # 松手之后再看这么久，记下蓄力条停在哪
    "tap_ms": 100,
    "max_ms": 6000,
}


def cast_level(image, cfg):
    """蓄力弧填到几成：沿弧的中线每 1 度取一点，找最远的亮点（它连同前面 4 点里至少亮 3 点才算，免得被零星的亮点骗）。"""
    cx, cy, r, a0, a1 = cfg["arc"]
    angles = np.radians(np.arange(a0, a1 + 0.5, 1.0))
    xs = np.rint(cx + r * np.cos(angles)).astype(int)
    ys = np.rint(cy + r * np.sin(angles)).astype(int)
    h, w = image.shape[:2]
    if xs.min() < 0 or ys.min() < 0 or xs.max() >= w or ys.max() >= h:
        return 0.0
    on = _inside(_hsv(image[ys, xs, :3].reshape(1, -1, 3)), cfg["fill"]).reshape(-1)
    near = np.convolve(on.astype(int), np.ones(5, dtype=int))[:len(on)]
    tips = np.flatnonzero(on & (near >= 3))
    return (int(tips[-1]) + 1) / float(len(on)) if len(tips) else 0.0


def cast_crop(image, cfg):
    """抛竿键连同蓄力弧那一块。"""
    cx, cy, r = (int(v) for v in cfg["arc"][:3])
    h, w = image.shape[:2]
    return image[max(0, cy - r - 30):min(h, cy + r + 30), max(0, cx - r - 30):min(w, cx + r + 30)]


def cast_once(tasker, cfg, level=None, shots=None):
    """抛一竿。level 不给就用 cfg 里的；shots 给一个列表就把按住期间与松手后抛竿键一带的每一帧放进去（最多 80 张）。
    返回这一竿的记录（留痕里 k=cast 那一行的内容）；抛竿键按不下去返回 None。
    控制器每次用时现取、不存，为什么见 fishing_io.py 的 MaaIO.controller。"""
    level = max(0.0, min(float(cfg["level"] if level is None else level), 1.0))
    want = min(level, float(cfg["full"]))
    x, y = (int(v) for v in cfg["point"])
    curve, after = [], []
    peak, zero_since, prev, rise, rate = 0.0, None, 0.0, None, float(cfg["rate"])
    dead = unseen = False

    def look(into, t0):
        job = tasker.controller.post_screencap().wait()
        image = job.get() if job.succeeded else None
        if image is None or getattr(image, "ndim", 0) != 3:
            return None
        now = cast_level(image, cfg)
        into.append([round(time.perf_counter() - t0, 3), round(now, 3)])
        if shots is not None and len(shots) < 80:
            shots.append(cast_crop(image, cfg).copy())
        return now

    t0 = time.perf_counter()
    if not tasker.controller.post_touch_down(x, y).wait().succeeded:
        return None
    try:
        if level <= 0.0:
            time.sleep(cfg["tap_ms"] / 1000.0)
        while level > 0.0 and time.perf_counter() - t0 < cfg["max_ms"] / 1000.0 and not tasker.stopping:
            now = look(curve, t0)
            if now is None:
                if time.perf_counter() - t0 - (curve[-1][0] if curve else 0.0) >= cfg["dead"]:
                    unseen = True
                    break                        # 一直取不到图：别按满 max_ms
                continue
            t = curve[-1][0]
            peak = max(peak, now)
            zero_since = (t if zero_since is None else zero_since) if now <= 0.0 else None
            rising = now > 0.0 and now >= prev
            if not rising:
                rise = None                      # 在回落（或还没开始）：这一趟不松，等下一趟涨上来
            elif rise is None:
                rise = (t, now)
            elif t - rise[0] >= 0.05 and now > rise[1]:
                rate = min(5.0, max(1.0, (now - rise[1]) / (t - rise[0])))    # 这一趟涨得多快
            prev = now
            if rising and now + rate * cfg["lead"] >= want:
                break                            # 再过 lead 秒就到了：现在松，生效时正好
            if peak >= 0.3 and zero_since is not None and t - zero_since >= cfg["gone"]:
                break                            # 弧不见了
            if peak < 0.3 and t >= cfg["dead"]:
                dead = True
                break                            # 弧没涨起来：没按上
    finally:
        tasker.controller.post_touch_up().wait()
    held = time.perf_counter() - t0
    while level > 0.0 and time.perf_counter() - t0 - held < cfg["after"] and not tasker.stopping:
        look(after, t0)
    got = curve[-1][1] if curve else 0.0
    settled = after[-1][1] if after else None    # 松手后蓄力条会定住：最后读到的就是游戏认的那个力度
    return {"k": "cast", "at": time.time(), "want": level, "got": got, "settled": settled, "peak": round(peak, 3),
            "held": round(held, 3), "rate": round(rate, 2), "lead": cfg["lead"], "curve": curve, "after": after,
            **({"dead": True} if dead else {}), **({"unseen": True} if unseen else {})}


def cast_note(info):
    """日志里报这一竿的那句话；轻点的不报（返回空）。"""
    if info.get("dead"):
        return f"抛竿：按了 {info['held']:.2f} 秒蓄力条没涨起来，松手（这一竿没按上：背包满了，或正赶上转场）"
    if info.get("unseen"):
        return f"抛竿：按住时取不到图，看不见蓄力条，按了 {info['held']:.2f} 秒松手"
    if info["want"] > 0.0:
        return (f"抛竿（蓄到 {info['want']:g}）：松手那一帧读到 {info['got']:.2f}，蓄力条定在 {info['settled']}；"
                f"按了 {info['held']:.2f} 秒，看了 {len(info['curve'])} 帧")
    return ""
