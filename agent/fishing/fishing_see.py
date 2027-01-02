"""钓鱼的本地读图：待机（抛竿键上的鱼钩）、咬钩（感叹号）、判定条在不在。

为什么不用框架的识别：等咬钩、收场这两段要连着看几十上百帧。经框架识别的话，调试模式下每认一次存一张图、
写一段识别记录，一条鱼就是上百张。这里只向控制器要截图，在本地算，所以不出图。

怎么保证和节点是一回事：位置、模板、门槛都还写在节点里（待机借 Fishing_Already_Setsail、咬钩借 Detect_Took_Bait），
这里读节点的 roi / template / threshold / green_mask，按框架 TemplateMatch 默认的算法（带掩码的归一化相关系数，
OpenCV 的 TM_CCOEFF_NORMED）在本地算同一个分数。节点照常可以拿 roishot、MaaMCP 核对，核出来的分数与这里一致。
模板文件读不到、节点不是模板匹配时退回框架识别（会出图），并在日志里说一声。

咬钩另有一个辅助判据（用户 2026-12-12 提议）：咬钩那一刻抛竿键外面出现一圈细白环，从 12 点开始顺时针往回缩，约 2.4 秒缩完
（感叹号只亮 0.85 秒）。环在时 12 点左侧那一段是白的、右侧那一段不是（刚出现的一两帧是满圈，右侧也白）；咬钩前两侧都不白。
这样认，背景整片发白（云海之类）时两侧都白、不会误报。看的是 12 点左右紧挨着的两个小框（用户 12-12 的原设计），
写在 Agt_FishRound_Cfg 的 bite_boxes（[[左框 x, y, 宽, 高], [右框 x, y, 宽, 高]]），没写就不用；多白算白、几成算数也能在那里覆盖
（RING_DEFAULTS 的键）。提竿后也用它：判定条没出来、记号还在，就再按一下。
12-12 两端实测见 priv doc/agent/fishing_v2/钓鱼任务流_设计.md §12.4；12-17 从沿弧取点改回两个小框，见同节。

待机模板认的是图案：抛竿键灰着（人站在船中间、够不着船边，抛不了竿）时图案一样，分数照样 0.98。灰不灰另看图标的亮度（hook_level）：
亮着时 228–231（两端、昼夜、背包满都是），灰着时 137（安卓 2026-12-26 实测，昼夜一样；PC 的灰键没采到）。

只依赖 numpy 与 Pillow，不碰 maa：框架那头的东西（读节点、退回框架识别）都从 context 进来。
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image

from .fishing_operator import ring_share

_ROOT = Path(__file__).resolve().parents[2]
_RESOURCE_DIRS = (_ROOT / "assets" / "resource", _ROOT / "resource")     # 源码目录、发布包
_TEMPLATES = {}                  # (路径, 改动时刻, 掩不掩绿) → Template
_VAR_FLOOR = 1.0                 # 窗口里的颜色几乎一样（方差和不到这么多）就不算分：分母近 0，算出来的是噪声
# 咬钩白环的判据参数。两个小框（bite_boxes）各端写在 Agt_FishRound_Cfg 里；下面这几项也能在那里按同名的键覆盖，现场微调不用改 py
RING_DEFAULTS = {
    # 三个通道都不低于这个才算白。环是纯白：12-12 两端录帧里左段每个角度都有 253–255 的点；咬钩前那圈细灰线、水面都在 200 以下。
    # 原来是 230：抛竿后一道青色反光扫过左上时是 (234–241, 255, 255)，只差红色刚过线，被当成了白环（12-16 PC）。用户 12-16：照纯白认就能绕开
    "ring_white": 245,
    "ring_lit": 0.8,             # 左框至少这么多成的列是白……
    "ring_dark": 0.2,            # ……右框至多这么多成的列是白，才算环在
}


def box_lit(image, box, white=245):
    """一个小框 [x, y, 宽, 高] 里有几成的列是白的（一列里有一点三个通道都不低于 white 就算）。
    框横着跨在环线上、高出环宽一两个像素，环线上下差一个像素也照样落在框里。框出了图就当没有。"""
    x, y, w, h = (int(v) for v in box[:4])
    if x < 0 or y < 0 or w <= 0 or h <= 0 or y + h > image.shape[0] or x + w > image.shape[1]:
        return 0.0
    lit = image[y:y + h, x:x + w, :3].min(axis=2) >= white
    return float(lit.any(axis=0).mean())


def find_image(rel, packs):
    """模板图在哪。packs 是当前加载的资源包，覆盖包排前面（同名文件后加载的包盖先加载的）。"""
    for base in _RESOURCE_DIRS:
        for pack in packs:
            path = base / pack / "image" / rel
            if path.is_file():
                return path
    return None


class Template:
    """一张模板图，连同它的掩码与算分要用的中间量。算法与 OpenCV 带掩码的 TM_CCOEFF_NORMED 相同：
    模板、窗口各自按通道减掉掩码内的均值，再求归一化相关。"""

    def __init__(self, bgr, green_mask=False):
        bgr = np.ascontiguousarray(bgr[..., :3])
        self.h, self.w = bgr.shape[:2]
        if green_mask:               # 框架的做法：纯绿 (0, 255, 0) 的像素不参与
            used = ~((bgr[..., 0] == 0) & (bgr[..., 1] == 255) & (bgr[..., 2] == 0))
        else:
            used = np.ones((self.h, self.w), dtype=bool)
        self.mask = used.astype(np.float64)
        self.white = used & (bgr.min(axis=2) >= 215)     # 图标上近白的那些像素：量画面上同一处有多亮（Spec.level）
        self.count = float(self.mask.sum())
        values = bgr.astype(np.float64)
        mean = (values * self.mask[..., None]).sum(axis=(0, 1)) / max(self.count, 1.0)
        self.zero = (values - mean) * self.mask[..., None]
        self.norm = float(np.sqrt((self.zero ** 2).sum()))
        self._kernels = {}           # 窗口所在小图的 (高, 宽) → 模板与掩码的频域形式

    def _kernel(self, shape):
        if shape not in self._kernels:
            zero = np.conj(np.fft.rfft2(self.zero, s=shape, axes=(0, 1)))
            mask = np.conj(np.fft.rfft2(self.mask, s=shape))
            self._kernels[shape] = (zero, mask)
        return self._kernels[shape]

    def scores(self, patch):
        """patch 里每个位置的得分，形状 (高 - 模板高 + 1, 宽 - 模板宽 + 1)；放不下模板时返回 None。"""
        height, width = patch.shape[:2]
        if height < self.h or width < self.w or self.count <= 0 or self.norm <= 0:
            return None
        shape = (height, width)
        zero, mask = self._kernel(shape)
        image = patch[..., :3].astype(np.float64)
        rows, cols = height - self.h + 1, width - self.w + 1
        spectrum = np.fft.rfft2(image, axes=(0, 1))
        cross = np.fft.irfft2((spectrum * zero).sum(axis=2), s=shape)[:rows, :cols]
        total = np.fft.irfft2(spectrum * mask[..., None], s=shape, axes=(0, 1))[:rows, :cols]
        squares = np.fft.irfft2(np.fft.rfft2((image * image).sum(axis=2)) * mask, s=shape)[:rows, :cols]
        spread = squares - (total * total).sum(axis=2) / self.count
        out = np.zeros((rows, cols), dtype=np.float64)
        ok = spread > _VAR_FLOOR
        out[ok] = cross[ok] / (np.sqrt(spread[ok]) * self.norm)
        return np.clip(out, -1.0, 1.0)


def load_template(path, green_mask):
    key = (str(path), path.stat().st_mtime_ns, bool(green_mask))
    if key not in _TEMPLATES:
        rgb = np.array(Image.open(path).convert("RGB"))
        _TEMPLATES[key] = Template(rgb[..., ::-1], green_mask)
    return _TEMPLATES[key]


class Spec:
    """一个 TemplateMatch 节点读出来的：识别区、模板、各自的门槛。"""

    def __init__(self, roi, templates, thresholds):
        self.roi, self.templates, self.thresholds = roi, templates, thresholds

    def best(self, image):
        """整张图上的最高分与它的框 (分数, [x, y, 宽, 高], 过没过门槛)。识别区按图的大小截断。"""
        return self._search(image)[:3]

    def level(self, image):
        """认到的图标有多亮：模板上近白的那些像素，在画面上三个通道里最暗的那个的中位数。没认到、模板上没有近白的像素时返回 None。"""
        _, box, hit, template = self._search(image)
        if not hit or not template.white.any():
            return None
        x, y, w, h = box
        return float(np.median(image[y:y + h, x:x + w, :3].min(axis=2)[template.white]))

    def _search(self, image):
        """best 的三样，再加认到的是哪张模板。"""
        x, y, w, h = self.roi
        left, top = max(0, x), max(0, y)
        patch = image[top:min(image.shape[0], y + h), left:min(image.shape[1], x + w)]
        found = (0.0, None, False, None)
        for template, threshold in zip(self.templates, self.thresholds):
            scores = template.scores(patch)
            if scores is None:
                continue
            row, col = np.unravel_index(int(np.argmax(scores)), scores.shape)
            score = float(scores[row, col])
            if found[1] is None or score > found[0]:
                found = (score, [left + int(col), top + int(row), template.w, template.h], score >= threshold, template)
        return found


def read_spec(data, packs):
    """把 get_node_data 给的节点定义读成 Spec。不是模板匹配、用了别的算法、图找不到，都返回 (None, 原因)。"""
    if not isinstance(data, dict):
        return None, "读不到节点"
    reco, param = data.get("recognition"), {}
    if isinstance(reco, dict):       # get_node_data 给的是 {type, param} 这种嵌套
        kind, inner = reco.get("type"), reco.get("param")
        if isinstance(inner, dict):
            param = inner
    else:
        kind, param = reco, data
    if kind != "TemplateMatch":
        return None, f"识别方式是 {kind}"
    if param.get("method", 5) != 5:
        return None, f"匹配算法是 {param.get('method')}"
    roi = param.get("roi")
    if not (isinstance(roi, (list, tuple)) and len(roi) == 4 and all(isinstance(v, (int, float)) for v in roi)):
        return None, f"识别区是 {roi!r}"
    if any(param.get("roi_offset") or []):
        return None, "带识别区偏移"
    names = param.get("template") or []
    names = [names] if isinstance(names, str) else list(names)
    raw = param.get("threshold", 0.7)
    raw = list(raw) if isinstance(raw, (list, tuple)) else [raw]
    green = bool(param.get("green_mask", False))
    templates, thresholds = [], []
    for index, name in enumerate(names):
        path = find_image(name, packs)
        if path is None:
            return None, f"模板 {name} 在 {list(packs)} 里找不到"
        templates.append(load_template(path, green))
        thresholds.append(float(raw[index] if index < len(raw) else raw[-1] if raw else 0.7))
    if not templates:
        return None, "没写模板"
    return Spec([int(v) for v in roi], templates, thresholds), None


class Seer:
    """这一竿里看画面用的。what 取 "standby"（待机）、"bite"（咬钩）、"line"（线在水里），各借哪个节点由 cfg 定；
    line 没配节点就当认不到。"""

    def __init__(self, context, cfg, op_cfg, warn=None):
        self.context, self.op_cfg, self.warn = context, op_cfg, warn
        self.packs = tuple(cfg.get("packs") or ("base",))
        self.nodes = {"standby": cfg["standby"], "bite": cfg["bite"], "line": cfg.get("line") or ""}
        self._specs = {}
        self.ring_cfg = {**RING_DEFAULTS, **{k: cfg[k] for k in RING_DEFAULTS if cfg.get(k) is not None}}
        boxes = cfg.get("bite_boxes") or []
        self._boxes = None
        if len(boxes) >= 2 and all(len(box or []) >= 4 for box in boxes[:2]):
            self._boxes = (list(boxes[0])[:4], list(boxes[1])[:4])

    def _spec(self, what):
        if what not in self._specs:
            node = self.nodes[what]
            try:
                spec, why = read_spec(self.context.get_node_data(node), self.packs)
            except Exception as e:
                spec, why = None, repr(e)
            if spec is None and self.warn:
                self.warn(f"节点 {node} 在本地算不了（{why}），这一竿改用框架识别，调试模式下会出图")
            self._specs[what] = spec
        return self._specs[what]

    def score(self, what, image):
        """(分数, 框, 过没过)。本地算不了时分数是 None，过没过取框架识别的结果。"""
        spec = self._spec(what)
        if spec is not None:
            return spec.best(image)
        try:
            detail = self.context.run_recognition(self.nodes[what], image)
        except Exception:
            detail = None
        return None, None, bool(detail is not None and detail.hit)

    def has(self, what, image):
        if not self.nodes.get(what):
            return False
        return self.score(what, image)[2]

    def hook_level(self, image):
        """待机时抛竿键图标的亮度（0–255）。没在待机、本地算不了时返回 None。"""
        spec = self._spec("standby")
        return None if spec is None else spec.level(image)

    def ring(self, image):
        """咬钩白环在不在：12 点左框白、右框不白。没配位置就是不在。"""
        if self._boxes is None:
            return False
        white = self.ring_cfg["ring_white"]
        return (box_lit(image, self._boxes[0], white) >= self.ring_cfg["ring_lit"]
                and box_lit(image, self._boxes[1], white) <= self.ring_cfg["ring_dark"])

    def bite(self, image):
        """咬钩了没有：认到感叹号返回 "mark"；感叹号没认到、白环在、又不是待机画面，返回 "ring"；都不是返回空。
        白环要排除待机：抛竿后鱼钩还会亮 1–2 秒，那时误认成咬钩就会去点抛竿键，等于又抛一竿。"""
        if self.has("bite", image):
            return "mark"
        if self.ring(image) and not self.has("standby", image):
            return "ring"
        return ""

    def bar(self, image):
        """判定条在不在：看倒计时圆圈，和操作器用的是同一个判据。"""
        return ring_share(image, self.op_cfg) >= self.op_cfg["ring_share"]
