"""由游戏原图生成无限抽抽乐结果页的卡面模板图集与服装表（人工维护脚本，CI 不调用）。

产出（每次全量重写，先在内存里生成、数量过关才落盘）：
    agent/data/inf_gacha_faces_base.png、inf_gacha_faces_pc.png   脸部模板图集（灰度）：每件服装一块，按服装表顺序排
    agent/data/inf_gacha_costumes.json                            服装表：编号、星级、简繁英名、限定截止日；两个图集的排布

结果页每张卡的脸部是 illust_inven_char 原图（256×256）按固定缩放、裁切画上去的，两端只差缩放与裁切位置。
识别时 py 把 10 张卡的脸部区一次同全部模板做归一化相关（agent/utils/inf_gacha_read.py），不经 pipeline 逐个找图。
新服装上线：重拆素材与静态数据、重出服装核对表并核对，再跑本脚本即可，不用实机抽到。

用法（路径按本机实际给）：
    python tools/gen_inf_gacha_templates.py --costumes <服装核对表.csv> --inven <illust_inven_char 图片目录>
    改完跑 node tools/format-json.cjs agent/data/inf_gacha_costumes.json，再跑 tools/verify_inf_gacha_read.py。

素材：
    --costumes  服装核对表 CSV（列 costume_id、inven_art、char_hans、costume_hans、char_hant、costume_hant、en、grade、
                limited_end），由静态数据生成、人工核对过；服装 → 卡面图按 CostumeDesignTable.InventoryIllustName 对应，
                有些服装的图编号和服装编号不同，所以图名取 inven_art 列，不按服装编号拼
    --inven     illust_inven_char*.png 所在目录（RGBA 256×256）

变换与实机标定见 priv doc/无限抽抽乐/设计.md §二、§2.4、§2.5。
"""

import argparse
import csv
import json
from pathlib import Path
import sys

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "agent" / "data"
ATLAS_COLUMNS = 16
GRAY_BACKDROP = (128, 128, 128, 255)   # 透明处垫中灰再转灰度（原型 proto_read.py 的做法，实机 100/100）
MIN_COSTUMES = 150                     # 少于它多半是路径给错了，不落盘

# 两端的缩放与脸部窗口（设计 §2.4、§2.5 实机标定）：原图缩放 scale 后，从 window 左上（原图坐标）裁 tile 大小。
# tile 必须与资源包 Agt_InfGacha_Layout 的 face 宽高一致，agent 加载时核对。
PLATFORMS = {
    "base": {"scale": 0.875, "window": (95.5, 40.2), "tile": (58, 126)},
    "pc": {"scale": 0.732, "window": (88.5, 46.9), "tile": (57, 122)},
}


def load_costumes(path: Path, inven: Path) -> tuple[list[dict], list[str]]:
    rows, missing = [], []
    with path.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            art = (row.get("inven_art") or "").strip()
            cid = (row.get("costume_id") or "").strip()
            if not cid:
                continue
            if not art or not (inven / f"{art}.png").is_file():
                missing.append(f"{cid} {row.get('char_hans')} - {row.get('costume_hans')}")
                continue
            rows.append({
                "id": cid,
                "art": art,
                "grade": int(row["grade"]) if (row.get("grade") or "").strip() else 0,
                "char_cn": row.get("char_hans") or "",
                "costume_cn": row.get("costume_hans") or "",
                "char_tw": row.get("char_hant") or "",
                "costume_tw": row.get("costume_hant") or "",
                "en": row.get("en") or "",
                "limited_end": row.get("limited_end") or "",
            })
    return rows, missing


def face_tile(source: Image.Image, scale: float, window: tuple, tile: tuple) -> np.ndarray:
    backdrop = Image.new("RGBA", source.size, GRAY_BACKDROP)
    backdrop.alpha_composite(source)
    side = round(source.width * scale)
    big = backdrop.convert("L").resize((side, side), Image.Resampling.BOX)
    x0, y0 = round(window[0] * scale), round(window[1] * scale)
    return np.asarray(big.crop((x0, y0, x0 + tile[0], y0 + tile[1])), dtype=np.uint8)


def build_atlas(costumes: list[dict], inven: Path, spec: dict) -> Image.Image:
    tw, th = spec["tile"]
    rows = (len(costumes) + ATLAS_COLUMNS - 1) // ATLAS_COLUMNS
    atlas = np.zeros((rows * th, ATLAS_COLUMNS * tw), np.uint8)
    for index, costume in enumerate(costumes):
        source = Image.open(inven / f"{costume['art']}.png").convert("RGBA")
        if source.size != (256, 256):
            raise SystemExit(f"{costume['art']}.png 不是 256×256：{source.size}")
        r, c = divmod(index, ATLAS_COLUMNS)
        atlas[r * th:(r + 1) * th, c * tw:(c + 1) * tw] = face_tile(source, spec["scale"], spec["window"], spec["tile"])
    return Image.fromarray(atlas, mode="L")


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--costumes", required=True, type=Path)
    parser.add_argument("--inven", required=True, type=Path)
    args = parser.parse_args()

    costumes, missing = load_costumes(args.costumes, args.inven)
    for line in missing:
        print("缺卡面原图：", line)
    if len(costumes) < MIN_COSTUMES:
        print(f"只找到 {len(costumes)} 件有图的服装，少于 {MIN_COSTUMES}，不落盘")
        return 1
    ids = [c["id"] for c in costumes]
    if len(set(ids)) != len(ids):
        print("服装编号有重复，不落盘")
        return 1

    atlases = {name: build_atlas(costumes, args.inven, spec) for name, spec in PLATFORMS.items()}
    table = {
        "desc": "无限抽抽乐结果页的服装表与脸部模板图集排布，由 tools/gen_inf_gacha_templates.py 生成，勿手改。"
                "costumes 的顺序即图集里的块序（逐行从左到右，每行 columns 块）。",
        "packs": {name: {"image": f"inf_gacha_faces_{name}.png", "columns": ATLAS_COLUMNS,
                         "tile": list(spec["tile"]), "scale": spec["scale"], "window": list(spec["window"])}
                  for name, spec in PLATFORMS.items()},
        "costumes": costumes,
    }
    DATA.mkdir(parents=True, exist_ok=True)
    for name, atlas in atlases.items():
        atlas.save(DATA / f"inf_gacha_faces_{name}.png", optimize=True)
    (DATA / "inf_gacha_costumes.json").write_text(json.dumps(table, ensure_ascii=False, indent=4) + "\n", encoding="utf-8")
    grades = {g: sum(c["grade"] == g for c in costumes) for g in sorted({c["grade"] for c in costumes})}
    print(f"服装 {len(costumes)} 件，星级分布 {grades}；缺图 {len(missing)} 件")
    for name, atlas in atlases.items():
        size = (DATA / f"inf_gacha_faces_{name}.png").stat().st_size
        print(f"图集 {name}: {atlas.size[0]}×{atlas.size[1]}，{size / 1024:.0f} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
