"""PC 剧情游戏卡行的可挑战难度识别。坐标使用 Maa 的 1280x720 基准。"""
import re
import time

import numpy as np
from PIL import Image

from .currency_read import _ocr_items, _rect

_HEADING = "QuickStoryShelf_Heading"
_BADGES = "QuickStoryShelf_Badges"
_NUMBERS = "QuickStoryShelf_Numbers"
_LABELS = "QuickStoryShelf_Labels"


def _read(context, node, image, roi=None):
    override = {node: {"roi": roi}} if roi else {}
    return _ocr_items(context.run_recognition(node, image, override))


def _heading(context, image):
    headings = [box for text, box in _read(context, _HEADING, image)
                if re.match(r"^(剧情游戏卡|劇情遊戲卡)(?:\s*\d|\s*$)", text)]
    return headings[0] if len(headings) == 1 else None


def scan_page(context):
    """返回当前页可见卡带和可挑战项；标题不可见时返回 None。"""
    image = context.tasker.controller.post_screencap().wait().get()
    if image is None:
        return None
    heading = _heading(context, image)
    if heading is None:
        return None
    y = heading[1]
    if y + 175 > image.shape[0]:
        return None
    badges = []
    for template, threshold in (("QuickStoryShelf_badge.png", 0.65),
                                ("QuickStoryShelf_top.png", 0.8)):
        if context.tasker.stopping:
            return None
        result = context.run_recognition(_BADGES, image, {_BADGES: {
            "roi": [0, y + 20, image.shape[1], 48],
            "template": [template], "threshold": [threshold]}})
        hits = getattr(result, "filtered_results", None) or [] if result and result.hit else []
        for hit in hits:
            box = _rect(hit.get("box") if isinstance(hit, dict) else hit.box)
            if not any(abs(box[0] - previous[0]) <= 3 for previous in badges):
                badges.append(box)
    cards = []
    for box in badges:
        if context.tasker.stopping:
            return None
        x, top = box[:2]
        if x < 2 or x + 140 > image.shape[1] or top < 1:
            continue
        crop = image[top - 1:top + 31, x - 2:x + 28]
        enlarged = np.asarray(Image.fromarray(crop).resize((240, 256), Image.Resampling.BILINEAR))
        numbers = _read(context, _NUMBERS, enlarged, [0, 0, 240, 256])
        valid = [int(text.strip()) for text, _ in numbers
                 if re.fullmatch(r"(?:[1-9]|1[0-9]|20)", text.strip())]
        if len(valid) == 1:
            # 数字徽章在卡面左上角；点中间区域，避开右上角加号。
            cards.append({"chapter": valid[0], "box": [x + 35, top + 35, 70, 45], "badge_x": x})
    # 相邻卡带横向间距约 187 像素，章号递增。单独 OCR 结果必须有另一张
    # 可见卡带支持，避免将徽章误读为其他章节后误点。
    cards = [c for c in cards if any(
        d is not c and 1 <= abs(d["chapter"] - c["chapter"]) <= 6
        and abs((d["badge_x"] - c["badge_x"])
                - 187 * (d["chapter"] - c["chapter"])) <= 10
        for d in cards)]
    counts = {c["chapter"]: sum(d["chapter"] == c["chapter"] for d in cards) for c in cards}
    cards = [c for c in cards if counts[c["chapter"]] == 1]
    cards.sort(key=lambda c: c["badge_x"])
    inferred = []
    for left, right in zip(cards, cards[1:]):
        gap = right["chapter"] - left["chapter"]
        distance = right["badge_x"] - left["badge_x"]
        if 2 <= gap <= 6 and abs(distance - 187 * gap) <= 10:
            for offset in range(1, gap):
                x = round(left["badge_x"] + distance * offset / gap)
                inferred.append({"chapter": left["chapter"] + offset,
                                 "box": [x + 35, left["box"][1], 70, 45], "badge_x": x})
    cards = sorted(cards + inferred, key=lambda c: c["badge_x"])
    items = []
    for card in cards:
        if context.tasker.stopping:
            return None
        # 各卡下方单独放大识别，避免同一行小字相邻时漏读或绑定到别的卡。
        left = max(0, card["badge_x"] - 2)
        top = y + 138
        crop = image[top:top + 32, left:min(image.shape[1], left + 160)]
        if crop.shape[1] < 140:
            continue
        enlarged = np.asarray(Image.fromarray(crop).resize(
            (crop.shape[1] * 3, crop.shape[0] * 3), Image.Resampling.BILINEAR))
        labels = _read(context, _LABELS, enlarged,
                       [0, 0, enlarged.shape[1], enlarged.shape[0]])
        for text, box in labels:
            clean = re.sub(r"\s+", "", text)
            if "可进行极难难度" in clean or "可進行極難難度" in clean:
                difficulty = "very_hard"
            elif "可进行困难难度" in clean or "可進行困難難度" in clean:
                difficulty = "hard"
            else:
                continue
            label_box = [left + box[0] // 3, top + box[1] // 3,
                         max(1, box[2] // 3), max(1, box[3] // 3)]
            items.append({"chapter": card["chapter"], "difficulty": difficulty, "box": label_box})
            break
    return {"visible": sorted(c["chapter"] for c in cards), "items": items,
            "cards": [{"chapter": c["chapter"], "box": c["box"]} for c in cards]}


def swipe_shelf(context, direction, cards, retry=False):
    """从已识别的卡面内部起拖，避开卡带之间不可拖动的空隙。"""
    anchor = (830 if direction == "left" else 450) + (150 if retry else 0)
    centers = [(x + w // 2, y + h // 2) for x, y, w, h in (c["box"] for c in cards)]
    x, y = min(centers, key=lambda point: abs(point[0] - anchor))
    end = max(20, x - 400) if direction == "left" else min(1260, x + 400)
    job = context.tasker.controller.post_swipe(x, y, end, y, 700).wait()
    if job.succeeded:
        time.sleep(1)
    return job.succeeded
