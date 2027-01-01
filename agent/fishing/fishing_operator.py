"""钓鱼小游戏的截图操作器：取帧、认画面、预判、出手在同一个循环里，管判定条出现到消失这一段。

只依赖 numpy，不碰 maa。取帧、点击、时钟都从 io 进来，所以能离线拿模拟器整局跑（tools/test_fishing_operator.py）。

时间一律用「观测时钟」：一帧画面的时刻取它返回的那一刻。画面比真实晚多少、点击多久生效分不开，
只用两者之和 delay —— 想让一击在观测时钟的 T 落下，就在 T - delay 提交；每次命中，判定字出现那一帧
游标停住的位置对应的时刻减去提交时刻，就是一次 delay 的实测。

量得到的都现量：游标速度、蓝区两条边的收缩速度只用本回合最近几帧，量不出来才沿用上一个量到的值；
当常量用的只有游标的两个折返端点。开了 speed_blend 的端，游标速度另和这条鱼前几回合量到的、鱼表里写的合起来用；
龙卷、麻痹几时让它变速，也照鱼表提前算好（见 Tempo）。

io 要提供：now() 秒、sleep_until(t)、grab() -> (图或 None, 请求时刻, 返回时刻)、
tap(pos=None) -> (提交时刻, 完成时刻, 成没成)、stopping() -> bool、trail(dict)、sample(图, 原因, 附注=None)；
开了 press_hold 的端另要 press(松开时刻, 至少按住多久) -> (按下提交, 按下完成, 松开提交, 松开完成, 成没成)；
开了 mouse_follow 的端另要 align()。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

DEFAULTS = {
    # 位置（1280×720）。这里是 PC 上量的约数，各端的实测值由节点覆盖
    "band": [482, 618, 371, 26],     # 色区带 x, y, 宽, 高
    "turn": [510, 821],              # 游标折返的两端
    "ring": [446, 611, 0, 39],       # 倒计时圆圈：圆心 x, y，取样环带的内、外半径（内半径 0 就是整个圆）
    "text": [560, 528, 160, 28],     # 判定字区 x, y, 宽, 高。下沿要让开跟着鱼标走的「xxxCM」白字
    "text_under": 8,                 # 光晕色连字区下面这么多行一起数：FAIL 的红光晕一半在字的下方；白色不数这几行（标签在那儿）
    # 颜色，HSV 按 OpenCV 尺度（H 0–180）；一种颜色可以给几段范围。
    # 蓝、黄取自 base 的 Rec_FishMinigame_*_Clr 节点；游标、圆圈的亮绿是 PC 无损截图上量的；
    # 圆圈的红（剩 3 秒起）是安卓录像上量的（H 175、S 140–160、V 170–255）；其余是占位，要拿实机截图定
    "colors": {
        "cursor": [[0, 0, 225], [180, 60, 255]],
        # 条槽边框变红时（龙卷）游标是一根偏粉的红色细线。安卓无损样本 5 张：色相 178–179、饱和度 81–182、亮度 220–255
        "cursor_red": [[[170, 70, 190], [180, 255, 255]], [[0, 70, 190], [4, 255, 255]]],
        "blue": [[95, 130, 250], [115, 255, 255]],
        "yellow": [[15, 40, 250], [35, 255, 255]],
        "ink": [[0, 0, 0], [180, 255, 45]],
        # 墨团毛边上半遮着的暗色（没黑透）。只用来认「被墨啃掉一部分的黄区」：那几列里不是黄的行是这种暗色
        "ink_dim": [[0, 0, 0], [180, 255, 90]],
        # 锁定时蓝区变成的灰块。安卓 12-09 夜那条鱼的灰块偏暗偏蓝（饱和度 5–46、亮度 98–146），原来的下限 110 只够认到三成的像素
        "gray": [[0, 0, 90], [180, 60, 200]],
        # 牙口（咬人）：粉色的牙床、暗红的口腔，色相在正红偏紫一侧（安卓无损样本：色相 174–180、亮度 80 以上）。
        # 它是半透明的：压在蓝区上会透出蓝、变成偏暗的紫，所以另加一段紫。蓝区自己又亮又浓（饱和度 150 以上、亮度 250 以上），不在这一段里
        "teeth": [[[165, 50, 80], [180, 255, 255]], [[0, 50, 80], [6, 255, 255]], [[105, 45, 110], [165, 150, 235]]],
        # 带锁定时只认前两段真红：蓝区已经变灰，没有「压在蓝区上透成紫」这回事，而游标的光晕压在灰块上正好落在那段紫里
        "teeth_red": [[[165, 50, 80], [180, 255, 255]], [[0, 50, 80], [6, 255, 255]]],
        # 牙口和贝壳都偏紫，靠这个分：牙口有偏粉偏红的像素（哪怕整个压在蓝区上也有 5% 以上），贝壳是淡紫、一点都没有
        "teeth_pink": [[[140, 50, 80], [180, 255, 255]], [[0, 50, 80], [6, 255, 255]]],
        # 牙口的白牙：又亮又不浓。FAIL、点空之后的红屏与橙色飞线会把条槽左端染成牙口的红，但没有白牙
        "teeth_white": [[0, 0, 200], [180, 70, 255]],
        # 冰冻的冰晶。ice_tip：伸到色区带上方的尖顶，又亮又不浓；ice_tint：尖顶带的那点青（牙口上颚的白牙也伸到那儿，但带粉不带青）；
        # ice：冰晶身上的颜色，亮的青蓝或亮白；ice_digit：冰晶上那个数字的红边
        "ice_tip": [[0, 0, 230], [180, 130, 255]],
        "ice_tint": [[85, 30, 0], [125, 255, 255]],
        "ice": [[[85, 0, 170], [125, 255, 255]], [[0, 0, 170], [180, 60, 255]]],
        "ice_digit": [[[165, 120, 150], [180, 255, 255]], [[0, 120, 150], [8, 255, 255]]],
        # 贝壳的淡紫（安卓 12-10 实测：色相 90–119、饱和度 84–163、亮度 186–243）。蓝区更亮更浓，游标的光晕铺不满
        "shell": [[95, 70, 175], [125, 175, 250]],
        "wave": [[128, 70, 90], [155, 255, 255]],         # 毒海浪的紫（安卓 2026-12-28 录像，布兰什 15 条）
        "hold": [[45, 90, 150], [75, 255, 255]],          # 绿区两头的亮绿（中间那段暗绿亮度不到 150）
        "leaf": [[25, 110, 60], [45, 255, 215]],          # 泡泡球里的海草叶子：黄绿（绿区的两种绿色相都在 60 以上）
        "wall": [[0, 0, 195], [180, 60, 255]],            # 反弹壁：半透明的白。底色上灰白（亮度 215 上下），压在蓝区上发蓝、黄区上发黄（饱和度 46、34 以下）
        "ring": [[[70, 150, 150], [80, 255, 255]], [[170, 100, 150], [180, 255, 255]], [[0, 100, 150], [5, 255, 255]]],
        "text_white": [[0, 0, 215], [180, 40, 255]],
        "text_orange": [[8, 120, 220], [22, 255, 255]],
        "text_red": [[[0, 140, 180], [7, 255, 255]], [[173, 140, 180], [180, 255, 255]]],
        "text_violet": [[116, 90, 200], [135, 255, 255]],
        # 技能警示牌（鱼标上的红底「!!!」）的深红：饱和度 200 以上、色相偏橙。FAIL 字的红光晕饱和度都在 200 以下，别的字没有这种颜色
        "badge": [[2, 200, 200], [10, 255, 255]],
        # 龙卷：条槽边框的红；套在游标外面那团半透明旋涡的白（压在底色上发灰白，压在蓝区上是褪了色的蓝）
        # 天空岛的红边比第一片海域淡（底下透着浅蓝的水面），饱和度只有 95 上下：照原来的 110 收，龙卷在的时候只认得出两成的帧（2026-12-28、29 安卓）
        "border_red": [[[168, 60, 110], [180, 255, 255]], [[0, 60, 110], [6, 255, 255]]],
        "swirl": [[0, 0, 140], [180, 110, 255]],
    },
    "cursor_rows": 0.9,              # 一列里这么大比例的行是白的才算游标（条里的白色装饰没这么高）
    "zone_rows": 0.3,                # 一列里这么大比例的行是蓝才算蓝区（蓝区带斜纹）
    "solid_rows": 0.7,               # 黄区、墨团、牙口：整列差不多都是该色
    "cursor_width": [1, 14],         # 720p 下游标只有一两个像素宽
    "cursor_halo": 6,                # 游标两侧这么宽的光晕里色区认不准：不算断口，这里的边缘也不拿来量（安卓上要 12）
    "zone_gap": 6,                   # 同色两段之间没被挡住的过渡列不超过这么多，就接成一段
    "zone_min": 6,
    # 黄区单独的最小宽度（None 就和 zone_min 一样）。黄区多宽跟着鱼走：寒霜海峡带贝壳的那几种鱼，够亮的芯子只有 4 px（PC 上 3 px），
    # 按 6 筛掉之后整条鱼一帧黄区都读不到，它连同两头的光晕还会凑成「不明的列」被当成禁点区（2026-12-14 安卓一轮 44 条贝壳鱼一击 CRITICAL 都没有）
    "yellow_min": None,
    # 黄区的判定范围比读到的（够亮的那几列）每头宽出多少像素。0 是不算：只把读到的那几列当黄区。
    # 安卓 2026-12-26 三轮：游标停在读到的黄区外 6 px 以内的 302 击全是 CRITICAL，6.5 px 的 6 击里 4 击，7 px 起全是 HIT，左右两头一样；
    # 鱼表里黄区写的宽度也比读到的每头多 4 px 上下，再加上游标自己的宽度。黄区宽 4 px 还是 15 px 都是这样。PC 按 0.83 倍缩（那边留痕只到外 5 px，全是 CRITICAL）。
    # 写了它，留余量、瞄正中的门槛、按游标停住算打中，都按宽出来的范围算；挨不挨着蓝区仍按读到的算
    "yellow_halo": 0,
    "ring_share": 0.03,              # 圆圈里这么大比例是它的亮绿（或红）就算在：数字一直在，亮的那段环随时间变短
    "text_white": 0.012,             # 字区里白色至少占这么多才去分是什么字
    "text_glow": 0.003,              # HIT 的紫光晕至少占这么多。结果帧来得晚时（负载高）光晕已经淡了，实测淡到 0.004–0.008，所以不能定高
    "text_fail_glow": 0.006,         # FAIL 的红光晕至少占这么多（真 FAIL 第三章白天最少 0.0083；淡出的字旁边沾了警示牌一点红的是 0.003）
    "text_wide": 0.02,               # 两翼的白到这么多、整体的白又够（见下）：八个字母那么宽，只有 CRITICAL（HIT、MISS、FAIL、BLOCK 两翼 0.011 以下）。
    "text_wide_white": 0.06,         # 这么宽的字只要还剩一点橙红光晕就认 CRITICAL；一点都不剩的不认（水花的白光也这么宽），交给游标去核
    "text_crit_glow": 0.012,         # 不够宽（被警示牌遮了一半）的 CRITICAL：橙红光晕要到这么多，再加上白够多、或者两翼有字（text_wing）。
                                     # 四轮天空岛、一轮 PC 有 80 来击是白不够多、两翼有字，全是打中的 CRITICAL；三百来次真点空的光晕没有一次到这么多又有两翼
    "text_short": 0.085,             # 有红光晕时，白色占比不到这么多才可能是 FAIL（四个字母）。安卓实测：FAIL 0.06 以下，CRITICAL 0.12 以上
    "text_core": 0.4,                # FAIL 四个字母只占字区正中这么宽的一段；这一段以外是「两翼」
    "text_wing": 0.005,              # 两翼的白色不到这么多才可能是 FAIL：四个字母只在正中。真 FAIL 328 帧最多 0.002；CRITICAL 被警示牌压着的 87 次最少 0.0108（两端 2026-12）
    "badge_under": 34,               # 找警示牌时从字区顶往下多看这么多行（它在字的下半截到「xxxCM」那一带）
    "badge_min": 30,                 # 深红像素到这么多才算有警示牌（实测：有的 81 个以上，没有的 9 个以下）
    "badge_pad": 10,                 # 警示牌的白边与白色「!!!」比深红的芯子宽出这么多列，一起剔掉
    "badge_hold": 0.4,               # 认到警示牌之后这么久以内，它那几列接着剔：它消失时要淡出几帧，淡出的红不够深、认不出是它
    "badge_faint": 12,               # ……但那几列里得还有这么多个发红的像素才接着剔：一点红都没有，是它跟着鱼标挪走了
    "text_plain": 0.03,              # 只有白、没有光晕：白色占到这么多算 MISS
    "lock_min": 30,                  # 灰色连成这么宽才可能是锁定（蓝区自己就这么宽）
    "lock_margin": 1.0,              # 锁定时的余量倍数：只剩窄窄的黄区可打，按平时的 2 倍留往往一下都点不了（写 None 就不放宽）
    "loose_misses": 2,               # 余量放宽之后落空到这么多次，这一段里就恢复平时的倍数
    # 只剩黄区可打（蓝区锁着）、按上面放宽的倍数还是留不出时：改瞄黄区正中，只要黄区的半宽不小于「预计落点可能偏的像素 × 这个数」。
    # 实测落点落在 ±0.5 倍以内的约六成、±0.7 倍以内约七成半（高低负载差不多）；写 None 就不这样硬点
    "lock_squeeze": 0.5,
    "teeth_rows": 0.35,              # 一列里这么大比例的行是牙口的红才算（中间隔着白牙和数字，到不了整列）
    "teeth_gap": 14,                 # 牙口里白牙、数字那几列不够红：隔开不超过这么多列就接成一块
    "teeth_min": 24,                 # 接起来到这么宽才算牙口（实测 52 px 上下；龙卷时变红的条槽边框只有几列）
    "teeth_k": 0.0,                  # 牙口在场时的 k：0 就是哪个区先到打哪个（§0 定的）；写 None 就不改 k
    "teeth_pink": 0.02,              # 一段里偏粉偏红的像素到这么多才是牙口（安卓实测：牙口 184 段最少 0.053；贝壳、游标的光晕都是 0）
    # 牙口要有白牙：这一段在色区带里的亮白到 teeth_white，或者它正上方 teeth_above 行里（上颚伸到条槽外）的亮白到 teeth_white_above。
    # 两端 2026-12 的样本：真牙口 362 段里 359 段够（上方的亮白中位 0.6；漏的 3 段是张到最大、淡入淡出的那几帧，照旧按不明的列挡掉），
    # 红屏与飞线染出来的 95 段全不够（上方最多 0.22）
    "teeth_white": 0.2,
    "teeth_above": 12,
    "teeth_white_above": 0.25,
    # 冰冻：认冰晶。尖顶——色区带上方 freeze_above 行里，一列有 freeze_rows 的行是 ice_tip 的颜色，连成 freeze_tip 这么宽（最窄, 最宽）；
    # 尖顶里带青的像素到 freeze_tint；色区带里同一些列，冰色到 freeze_ice、数字的红边到 freeze_digit。
    # 两端 2026-12 的样本：冰晶 503 段，尖顶宽 17–29 px（PC 17–19）、带青最少 0.33，冰色、红边的 5% 分位是 0.51、0.14；
    # 带数字的牙口正中那一截最像它（冰色 0.45–0.58、红边 0.09–0.17），但尖顶带青最多 0.21
    "freeze_above": 12,
    "freeze_rows": 0.4,
    "freeze_tip": [10, 40],
    "freeze_tint": 0.25,
    "freeze_ice": 0.45,
    "freeze_digit": 0.08,
    "freeze_pad": [10, 4],           # 冰晶的身子比尖顶宽：左、右各多挡这么多列（PC 实测 9、2.5；安卓 13、5，写在节点里）
    # 冰晶长出来之前就能认（2026-12-26 安卓整段录像）：游标停住约 0.08 秒后开始转圈（青白的旋臂），再 0.2 秒收成白团，再长成白色结晶，
    # 大冰晶「3」要等到 0.54 秒。这期间点下去就算数，等看清「3」才动手，蓝区已经收掉三分之一。
    # 转圈：游标左、右各 freeze_swirl（最近, 最远）列里，亮到 freeze_lit（蓝、绿两个通道的下限）的像素两侧都占到 freeze_glow，
    # 而且游标和上一帧比没挪过 freeze_still 像素。安卓录像 3745 帧、小图 5338 张、PC 小图 248 张：转圈时 0.22–0.49，平常最多 0.05，没有误报
    "freeze_swirl": [5, 18],         # PC（按安卓的 6、22 缩的；安卓写在节点里）
    "freeze_lit": [235, 225],
    "freeze_glow": 0.15,
    "freeze_still": 2.0,
    # 主循环碰巧先点在冰上，动画会跳到大冰晶「2」，数字先发白 0.13 秒才变红。所以刚出过手的 freeze_struck 秒里、游标读不到、
    # 离那一击 freeze_near 像素以内有冰晶的样子，不等红边就认（录像里这样的 9 击，9 次都是点完的头一帧认到；151 次出手没有误报）
    "freeze_struck": 0.4,
    "freeze_near": 14.0,
    # 点到只剩「1」冰晶会变小（宽十来个像素、矮到伸不出条槽），上面那套认不到；数字到「0」就是解开了，小冰晶连同「0」还留一会儿。
    # 所以认到大冰晶时记下它在哪，之后在原地左右 freeze_last 列里接着看（只数颜色，不认字）：色区带下半截里数字的红边占的列宽落在 freeze_one 里
    # （一竖那么窄）、冰色又到 freeze_one_ice，就是「1」、还冻着；红边宽的是「0」，连着 freeze_zero 帧都是它才算解开、把位置忘掉
    # （变小的头一帧长什么样没有图，防它像「0」）；一点红边都没有的是认不出——
    # 数字刚变的头 0.1–0.15 秒是发白的、没有红边（安卓 12-18、12-26），这时还当它冻着，最多等 freeze_keep 秒。
    # 原来按帧数记（3 帧认不到就忘），那 4 帧一过位置就丢了，「1」再也没人认，剩下那一下只能等主循环碰巧点上。
    # freeze_blink 只在没给时刻时（离线单张认图）才用。两端 2026-12 的样本：「1」152 张红边宽 4–7 列（PC 4–5）；「0」与大冰晶上的数字 10–14 列。
    # 画质降下来之后「1」的红边会淡到只剩 1 列（2026-12-26 安卓第二轮后半段起），淡掉的「0」也会：还没点够 freeze_taps 下的不可能是「0」，再窄也算「1」
    "freeze_last": 9,
    "freeze_one": [2, 8],
    "freeze_one_ice": 0.2,
    "freeze_blink": 3,
    "freeze_keep": 0.5,
    "freeze_zero": 2,
    # 冰冻：解冻。冰晶上的数字是还要点几下，点够了当场解冻、游标从原地接着走；冻着的时候点不出判定字（两端 13 击没有一次 MISS）。
    # 认到就接管，一共要点 freeze_taps 下（写 0 是不接管，照旧由主循环按模型走），主循环落在冰上的那一击也算在内。每点一下都回原位看成了什么样：
    # 还差两下以上：隔 freeze_gap 秒一下。最后一下要等冰晶变小了才点——「1」不用等它变红，发白就说明上一下算了；看到「0」就停手。
    # 间隔不能短：游戏认了一下之后一小段时间里再点不算（安卓 12-18 两次冰冻：隔 0.10、0.12 秒的第二下都没算，隔 0.19 秒的算了；
    # 12-26 隔 0.25 秒以上的 30 下全算）。
    # 点够了冰晶还在，每隔 freeze_wait 秒补一下，补到一共 freeze_max 下；再不解就每隔 freeze_retry 秒点一下（None 是点满就不再点）。
    # 「1」认不出也算还在：画质降下来之后红边会变淡（12-26 安卓第二轮后半段一次都没认成「1」）。真解开的都在最后一下之后 0.12–0.22 秒
    # 看到「0」或游标走开，早就放手了，等到 freeze_wait 还占着的就是没解开；冰上多点一下没有惩罚（用户 12-26）
    # 冻着的时候多点扣不扣时间没量过，所以不一口气点到底
    "freeze_taps": 3,
    "freeze_gap": 0.2,
    "freeze_wait": 0.35,
    "freeze_max": 6,
    "freeze_retry": 1.5,
    # 认出这条鱼会冰冻（fishing_species.py）之后：游标自己停住满 freeze_rest 秒就动手，不等转圈。刚出过手的 freeze_quiet 秒里不算——
    # 那是打中后的停顿。205 条不会冰冻的鱼，露着的游标一次都没这样停过（最长 0.064 秒）；停住后 0.01–0.2 秒点下去的 5 击都算数（12-26）
    # 停顿完了、换了回合，游标却还在上一击停的地方（新回合都从左端出发），就是一开始就冻住了，不用等满 freeze_quiet：不会冰冻的鱼换了 3256 次回合，
    # 没有一次是这样。2026-12-27 一条弗罗斯特冻在贝壳边上，转圈被遮了一半没认出来，等满 0.85 秒才动手，最后一击就差这点时间没算数
    # freeze_quiet 是游戏跑满时的数，跑得慢时停顿跟着变长，照 Carry.pace() 放长（见 Freeze.settling）。别图省事写成 1.2：真冻住的有几次就靠它在出手后 0.9 秒接手
    "freeze_rest": 0.08,
    "freeze_quiet": 0.85,
    "freeze_gone": 0.1,              # 停在贝壳最边上那几列时既不露着、也透不出来：在贝壳边上不见了这么久就当冻住（正常穿过那几列只要两帧）
    # 冰贴着贝壳边、被盖住半截时，尖顶、旋臂都不成样子，露着的只有数字：会冰冻的鱼到了该冻的时候，游标哪儿都看不见满 freeze_gone 秒，
    # 就在整条上找数字的红边（最宽 freeze_figure 列，周围是冰色）。离最近一下不到 freeze_wait 秒不找：刚解开时「1」「0」还留一会儿。
    # 2026-12-26 安卓第五轮两条弗罗斯特这样漏掉，剩着「1」没人点，各白冻四秒多直到鱼跑
    "freeze_figure": 16,
    # 冰还没画出来、只凭「停住了」「不见了」猜的，要离判定条出来、离上次解开满 freeze_rearm 秒才算：冰冻是歇 5 秒再来（游戏表），
    # 四轮 46 次最短隔 4.93 秒。2026-12-26 一条弗罗斯特刚解开半秒又被猜成冻住，多点了两下空的、扣 2 秒。
    # 「解开」要真看见游标又走起来：点够了放了手、却没见它走的，也许还冻着（那几下没进游戏），照旧可以再猜
    "freeze_rearm": 4.5,
    "freeze_after": [],              # 这些单元（名字，如 "shell"）还在场就先不解冻，等它们没了再点。攻略楼里有人这么打；等的时候蓝区照收、照样 FAIL
    "freeze_forget": 1.0,            # 冰晶这么久没认到再认到，算新的一次冰冻，下数重新数
    # 冰晶还认得到、别处却读到一根游标，而且比上一帧挪了这么多像素以上：已经解开了（冰晶上的数字解冻后还留两三帧）。
    # 点够了、或原位已经是「0」，挪一次就算；不然要连着两次朝同一头挪：黄区左右两边的高光会轮流被读成游标，来回跳一次也有这么远
    # （2026-12-26 安卓第 65 竿：573→564，冰上还是「1」就放了手，挨了一个 FAIL）
    "freeze_moved": 3.0,
    "shell_rows": 0.6,               # 一列里这么大比例的行是贝壳的淡紫才算（实测真贝壳九成以上的列够，误认的光晕不到一成）
    # 看穿贝壳：贝壳是同一张半透明的贴图，减掉它，底下的游标就显出来（12-26 安卓 1035 张空贝壳，减完平均只剩 3–6 级亮度，和底色无关）。
    # shell_art 是贴图（节点里写图片名，接 Maa 的那层换成数组；None 是不看）。左右试着对 shell_shift 列，对得最好时剩下的中位还到 shell_fit
    # 就不算（贝壳正淡入淡出）；剩下最亮的一列高出 shell_line 级、亮的不超过 shell_thin 列，就是游标（实测 35 级，空贝壳 3 级）。
    # 只看白的列：多出来的亮度里，蓝要有红的 shell_white 倍。被贝壳盖住的黄区也透得出来，窄的（3–4 px）比游标还亮，原先常被当成一根不动的游标
    # （2026-12-26 安卓三轮录像 344 根里 77 根）。黄区的蓝不到红的 0.1 倍、冰上的数字「3」0.15 倍（PC 有一张 0.19 的），在走的游标都在 0.24 倍以上。
    # 不白的亮条左右 shell_stain 列也不看：黄区两头各有一道白的反光（见 gleam_edge），单把黄的挡掉，读到的就换成它
    "shell_art": None,
    "shell_shift": 3,
    "shell_fit": 9.0,
    "shell_line": 14.0,
    "shell_thin": 5,
    "shell_white": 0.21,
    "shell_stain": 4,
    "shell_min": 36,                 # 连成这么宽才算贝壳（一个约 54 px）
    "ink_pad": 8,                    # 墨团的边是毛的：两头各多挡这么多列，紧挨着它的色区边不算看得清
    "ink_reach": 12,                 # 离墨团这么近以内的列，黄区可能被它的毛边啃掉一部分：黄的行不够整列也认（见 ink_eaten）
    "ink_eaten": 0.2,                # ……只要黄的行有这么大比例、其余的行是墨的暗色（合起来够 solid_rows）
    # 墨团斜着盖住、或者正在化开时，只遮了一列里的一部分，色区会在那儿断掉，断口不是它真的边，能离墨团四十来列。
    # 一列里墨的行到 ink_part 就算挡住的；墨在场、或散掉不到 ink_fade 秒时，色区的边外面五到八列得是条槽的底色（各通道差不到 ink_stain）才算看得清
    # （天空岛弗拉维亚 17 条：两头都说看得清、宽度却窄了 12 px 以上的 430 帧，这样认出 429 帧，真的边丢一成）
    "ink_part": 0.15,
    "ink_fade": 0.4,
    "ink_stain": 35,
    "block_near": 14,                # 落点离不许点的区间（牙口、贝壳、不明的列）这么近以内、又没打中：算点在它上面了（出的是 BLOCK）
    "tornado_above": 8,              # 条槽的上边框在色区带上方这么多行以内（各端差一两行）：取其中最红的一行
    "tornado_inset": 30,             # 量边框时两头各让开这么多列（圆角）
    "tornado_border": 0.25,          # 那一行里红色占到这么多算边框变红了（安卓实测：第一片海域龙卷时 0.59 以上，天空岛 99% 的帧 0.36 以上；十三轮录像里不会龙卷的鱼最多 0.05）
    "tornado_rows": 0.25,            # 一列里这么大比例的行发白才算旋涡
    "tornado_gap": 4,
    "tornado_min": 36,               # 发白的列连成这么宽才算旋涡（实测 40–76 px）
    "tornado_pad": 6,                # 旋涡淡的那一圈比认到的再宽出这么多列，一起当挡住的
    # 分身指针：真假看条上方游标的尖头——那儿底下是蓝水面，红通道低，白的尖头很突出，条里有什么都盖不住它。
    # tip_rows 是色区带上沿往上第几行到第几行（两端的尖头都落得进去）。红通道到 tip_least、比两边亮 tip_rise 才算一根尖头，到 tip_true 的是真的。
    # 安卓 2026-12-28 的录像：真的中位 254、5% 分位 249，假的 95% 在 200 以下；分身在场的 4541 帧，挑最宽那根白线跟错 505 帧，看尖头跟错 1 帧
    "tip_rows": [9, 4],
    "tip_least": 135,
    "tip_rise": 45,
    "tip_true": 220,
    # 毒海浪：一列里紫色的行到 wave_rows 就算；中间隔着白色浪花不超过 wave_gap 列就接成一块，到 wave_min 列宽才算它（实测 47–57 px）
    "wave_rows": 0.15,
    "wave_gap": 12,
    "wave_min": 24,
    "wave_pad": 8,                   # 认到的紫色两侧还有 2–7 列半透明的毛边：色区断在那儿不是真的边（两端四轮，有海浪的回合三分之一把它当成了蓝区的边）
    # 绿区（游戏里叫「維持命中區」）：这一回合没有黄区，换成两块亮绿夹着一段暗绿。游戏的帮助：在一头按住，到另一头时松开，伤害双倍。
    # hold_try 是 True 才去按住、松开；这里不开，各端在节点里定：两端都开（安卓 2026-12-29、30 天空岛布兰什上按了 24 次：21 次 CRITICAL，2 次松手时鱼已经没了，1 次松晚了；
    # PC 2026-12-31 深渊巨口两轮按了 162 次，成 160）。关着的话整段照旧不许点。
    # 两块各多宽、正中相距多远，都按折返行程的比例（安卓 2026-12-29 录像 682 帧：33、71.5 px，行程 374 px；别的 5 种鱼 3.7 万帧没有误认）。
    # 晚了 hold_late 秒以内还按（过一块亮绿要 0.11 秒）。
    # 按下几时算数：安卓和点一下一样。PC 上「按下」这一步做完才算——框架先等 21 毫秒再发，「PC客户端(Cursor)」还要等游戏收完才回来，前后 50–75 毫秒
    # （「PC客户端」约 35）。2027-01-01 以前当它一提交就算，挪光标的按完时游标已经在头一块的右边缘上：录到的 68 次里 12 次头一块没亮起来：
    # 按完时已经出去了的 17 次里占 10 次，没出去的 51 次里只有 2 次。所以照近几次实测的耗时提前按
    # 它从按下那一刻起算：在一块亮绿里按下，就得到另一块里松开；到别处才松开算点空，扣一样多的时间，也不出 HIT 的字，伤害倒照给。点一下也要按住五十毫秒，
    # 游标走十几个像素——打绿区右边的蓝区，按下时还在绿块里的 13 次全扣了，按下时已经出来 27 px 以上的 8 次都没扣（天空岛布兰什、深渊巨口鲸鲨，
    # 看倒计时圆圈核的）。所以蓝区和泡泡球都挑按下时已经离开绿块 hold_edge（按折返行程的比例，安卓 10 px）以上的时刻：算出来刚离开 4 px 的一次照样扣了
    # （2026-12-31 深渊巨口）——黄区、球的判定都比画出来的宽五六个像素，按下、松开又各要等到游戏的下一帧，差得到 5 px。
    # 这一回合里实在没有，就挑离绿块最远的那一刻照样打：等到 FAIL 扣的一样多，还白丢一份。留痕里 away 是按下时离绿块多远
    # hold_ball：泡泡球压着头一块时照样按。球只看松开的那一下：打它右边的色区，按下时在球里的 17 次都照常打中、球也没破。绿区这样按只碰上过一次（2026-12-31），成了，
    # 各端在节点里定；压着后一块（松开的地方）的不按。连着两次没成，这次任务就不再试
    "hold_try": False,
    "hold_wide": [0.064, 0.113],
    "hold_apart": [0.171, 0.212],
    "hold_late": 0.03,
    "hold_edge": 0.027,
    "hold_ball": False,
    # 反弹壁：一道顶满条槽的灰白竖条。游标碰到它就折返，它随即缩没；没人碰待 5 秒，没了 3 秒多再来一道，在哪不一定。
    # wall_rows、wall_wide：一列里这么大比例的行是它的颜色、连成多少列宽（最窄、最宽，按折返行程的比例）。安卓 2026-12-30 深渊巨口 17 条：
    # 987 帧认到 975，宽 7–8 列。它半透明，不会是纯白，上下又几乎一个颜色：wall_pure、wall_even 是一段里纯白最多占几成、上下平均起伏最多多少级
    # （真墙九成九在 0.01、7.1 以内）。这样以前十四轮 451 段录像 22.9 万帧只误认 13 帧，所以没认出是什么鱼的时候也看。
    # wall_deep、wall_err：游标的正中走进它近的那条边这么多像素时折返，可能差多少（录像里 31 次折返，前后两段直线求交：1.0±1.3，差的是游戏一帧走的那几个像素；
    # 全是往右走时碰上的，从右边碰上的一次没见过，照对称算）。
    # 游标贴着它时它认不全，照记着的位置再信 wall_keep 秒；离折返点不到 wall_near 像素的读数，分不清是正要碰上还是刚弹回来，不拿来量
    # 它不是一下子出来的：从条的正中往四面长，0.17 秒长满（wall_full 是长满了多宽），几成高就几成宽，正中一直在那一列（两端 88 道，差不到半列）。
    # 没长满就会把游标弹回去，所以长到 wall_bud 成高就算它在了，比等长满早 0.09 秒；再定低些，黄蓝交界那条缝也像（不到三成）。
    # 泡泡球里的数字、反光也像：那儿有海草的绿色，左右各一个球那么宽的地方占到 wall_leaf 就不是墙（真墙旁边最多 0.046）
    # 缩没时倒过来，那时不算在，只是认领走
    "wall_rows": 0.9,
    "wall_wide": [0.016, 0.031],
    "wall_pure": 0.15,
    "wall_even": 10.0,
    "wall_deep": 1.0,
    "wall_err": 1.5,
    "wall_keep": 0.3,
    "wall_near": 5.0,
    "wall_full": 0.0214,
    "wall_bud": 0.38,
    "wall_leaf": 0.05,
    # 泡泡球：条上一个比条槽高的透明圆球，里面有海草、正中倒数 5→0。bubble_plan：从第一回合游标出发算起，歇几秒冒出来、再过几秒到点，周而复始，
    # 和打没打中、点没点破都没关系；球心不挪，跨回合也在原处。到点还没点破，鱼的距离加 130–255CM；点在它上面就破，不出字、游标照走，
    # 那一击被它吃掉、这回合接着打（安卓 2026-12-30 深渊巨口 15 条、31 个球）。
    # 认它靠球里右边那片叶子：一列里占的行在 bubble_rows 之间、连成 bubble_leaf 宽，正中在球心右边 bubble_off（后面几样都按折返行程的比例）：
    # 冒出来 0.3 秒后到到点，中间最长断 0.11 秒，位置差不到 1.5 px；球里左边也有一缕，偶尔够宽，取最右边那片。bubble_wide 是画出来的半径，
    # bubble_reach 是判定的半径——瞄旁边的色区离球心 25–33 px 的 6 击被它吃掉了，30–32 px 的 6 击照常打中。
    # bubble_pop：顺路点破它。游标经过球时，离接下来要打的那一下还有 bubble_gap 秒以上才点，一下换少追 130–255CM，不扣时间；不顺路就不点。
    # 各端在节点里定：两端都开（安卓 2026-12-30、31 深渊巨口三轮，点在球上的 56 下全破；PC 2026-12-31 点 45 下破 42）。
    # 冒出来不到 bubble_young 秒的还在长：点它照样算破，只是要等长成（冒出 0.7–0.9 秒）才散（2026-12-30 夜里 5 次，两次是瞄黄区时它正好冒出来，把那一击吃掉了）
    "bubble_plan": [2.0, 5.0],
    "bubble_rows": [0.21, 0.68],
    "bubble_leaf": [0.016, 0.036],
    "bubble_off": 0.0214,
    "bubble_wide": 0.0655,
    "bubble_reach": 0.0802,
    "bubble_pop": False,
    "bubble_gap": 0.25,
    "bubble_young": 0.62,
    "unknown_dist": 60,              # 一列的平均颜色离条槽底色这么远、又不是任何认得的东西，算不明
    "unknown_min": 8,                # 不明的列连成这么宽才算数
    # 运动模型
    "fit_window": 0.6,               # 速度与边缘只用本回合最近这么多秒里的帧
    "fit_frames": 12,                # 且最多这么多帧（取帧快的端一样看满这段时间；每帧 0.17 秒的端是 4 帧）
    # 拟合出来的速度，它自己估的误差超过速度的这么多倍：这几帧隔得太近（或读数是估的），不算量到，接着用手上的值。
    # 安卓两帧才隔 24 毫秒，两三帧量出过 153±133、12.8±95 这样的数（12-10 龙卷那条鱼，照着它出手点在了灰块上）
    "fit_trust": 0.5,
    # 本回合量的速度，要不要和这条鱼前几个回合量到的合并：各按自己的把握加权（量得准的听得多）。同一条鱼各回合的速度实测只差 1–2 px/s，
    # 而本回合头三四百毫秒量出来的速度自己就有四五 px/s 的出入，往后推 170 毫秒落点能差两三个像素——出手的抖动几乎全是这么来的
    # （2026-12-12 PC 五轮、安卓一轮留痕的留出检验：合并后预测误差减半）。本回合量的和前几回合差得超出 speed_gate 倍把握（技能让游标变速）就只信本回合。
    # False 是不合并：速度只用本回合最近几帧量，量不出来才沿用上一个（§0.2 第 1 条的原样）。
    #
    # 开了合并、又知道鱼表里这条鱼的游标多快（fishing_species.py）时，表里的也算一份，不用从头攒；再乘上这次任务里游戏实际跑得有多快（Carry.paces）：
    # 平时是 1，机器忙、游戏跑不满时会小一些。
    # 游戏跑不满时一会儿快一会儿慢：近几回合的快慢差得多，「回合之间本来会差多少」就按实际差的算（Carry.drift），多听本回合自己量的。
    # 2026-12-29 安卓天空岛后半场，游戏只跑到七八成、各回合能差三成，还按 speed_drift 当它们只差 2 px/s，九成的预测偏在 16 px 以内；按实际差的算是 13 px
    #
    # 不会让游标变速的鱼（认出来了、技能里没有龙卷和麻痹；或判定条刚出来 calm 秒以内，什么技能都还没有）：读数对不上时不当它变速。
    # 那是游戏自己卡了一下，游标整个往后错，之后照原来的速度走——只重定位置，速度留着，也不设闸。原先当成变速、丢掉旧帧拿两三帧重新量，
    # 量出过 518 px/s（真的是 260）；2026-12-26 安卓第三轮后半段截图慢、卡顿多，落点差九成在 18.6 px，照这样改重放同一批出手是 9.5 px
    "speed_blend": False,
    "speed_unit": 0.75,              # 鱼表的 speed 乘它，就是游标每秒走几个折返行程（两端、四片海域的留痕差不到 0.5%）
    # 会让游标变速的技能（龙卷、麻痹）照鱼表写的时刻折算（见 Tempo）。tempo_err 是变速的时刻可能差多少秒：54 条雷鳗鱼，从第一回合游标出发算，标准差 0.014。
    # 表和游戏对不上时（比如游戏改了数值）：一条鱼里读数对不上模型、要重定位置满 tempo_doubt 次，这条鱼改回「等它变了再重新量」，连着两条都这样就先歇着。
    # 照表重放那 54 条，平均 0.2 次、最多 3 次；把表故意写错（早晚差半秒、倍数差两成、长短差一倍），平均 11–53 次。False 是不用
    # 机器忙时不变速的鱼也常对不上：先减掉近几条这种鱼平均次数的两倍再数。歇的是 tempo_rest 条会变速的鱼，之后再试一条
    # （2026-12-29 安卓机器忙，两条鱼就把表关了，后面 4 条雷鳗鱼都没用上）
    "tempo": True,
    "tempo_err": 0.015,
    # 「歇几秒」「持续几秒」都要等到游戏的下一帧才算数，所以每一段会比表里多一点，多多少看那台机器的帧率：安卓模拟器 60 帧，每段多 15 毫秒上下
    # （三轮 49 条雷鳗鱼）；2026-12-31 那台 PC 72 帧，80 条里 75 条一点不多。一段差 15 毫秒，打到第 20 秒就差出 0.15 秒：那轮 PC 照安卓的数算，
    # 雷鳗鱼点空 41 下、表停用了 4 回。所以 tempo_wait 只是起步值，打的时候自己对（见 Beat）
    "tempo_wait": 1.0 / 60.0,
    "tempo_doubt": 5,
    "tempo_rest": 10,
    "calm": 2.5,                     # 判定条出来后这么久以内没有技能（1119 条鱼里最早的一次在 2.6 秒）
    "speed_drift": 2.0,              # 同一条鱼回合之间速度本来会差这么多 px/s：前几回合合起来的把握不好于它
    "speed_gate": 3.0,
    "cursor_noise": 4.0,             # 单帧游标位置的不确定量 px 的起步值；之后按实际残差更新
    "pixel_err": 2.0,
    "carry_err": 0.15,               # 沿用上一个速度、又没有近几回合的变动量可参考时，按速度的这个比例算误差
    "track_tol": 12.0,               # 游标离模型这么多像素以内算跟上了
    "drift_min": 6.0,                # 判「中途变速」时，偏差至少这么多像素才算数（再小的是取帧时刻的抖动）
    "jump_back": 60.0,               # 游标比上一帧往回跳了这么多、又落在出发点一带，算换了回合
    # 黄区两头各有一道一列宽的白色反光。游标在的时候它不碍事（取最宽的那根），游标一看不见（隐形、钻进贝壳）它就被读成游标：
    # 2026-12-26 安卓两轮 215 条鱼里 5 条，游标在 653 走着、下一帧「跳」到 734 再也不动，模型作废，整回合不出手。
    # 所以离黄区边 gleam_edge 像素以内的读数要核一下：和上一帧比没动，或者离模型推的位置超过 gleam_off 像素，就当没读到；
    # 盲推着、或还没有模型可比时，要从上一帧接得上（没跳过 gleam_jump 像素）才算。刚出完手等结果时游标真会停在黄区边上，
    # 改成和瞄的位置比：离它超过 gleam_off、或者出手之前那道光就在那儿的，不算（不然会当成「游标停住＝打中」）。gleam_edge 写 None 是不核
    "gleam_edge": 2.5,
    "gleam_off": 20.0,
    "gleam_jump": 40.0,
    "hp_wait": 1.8,                  # 认鱼（读开局那一帧的距离）等头一次打中后的停顿再做，不占出手的时间；到这么多秒还没打中就直接读（最早的技能 2.5 秒来）
    "still_time": 0.09,              # 游标在同一个位置待满这么久才算停着（更短的多半是同一帧画面被取了两次）
    "stop_time": 0.06,               # 出手之后游标在原地待满这么久，就当这一击打中了（打中才会停；同一帧画面取两次不到 0.03 秒）
    "doubt_wait": 0.15,              # 字说 MISS 之后最多再看这么久游标（它挪了窝就是真点空，停住了就是打中）；这段时间一直读不到游标就照字算
    "coarse_err": 5.0,               # 拿旋涡正中顶替的游标位置会差这么多像素
    "edge_yellow": 8,                # 蓝区的边离黄区的边这么近以内不算看得清：它多半已经钻到黄区底下，读到的是黄区的边
    "zone_lost": 0.3,                # 蓝区这么久没读到（锁住时它不收），之前量的边不再往后推
    "fail_lag": 0.1,                 # 蓝区收没后这么久出 FAIL
    # 时序
    # 一帧画面的时刻取请求与返回之间的哪一点：1 是返回那一刻，0 是请求那一刻。取帧要二三十毫秒、长短在变，画面定格在这中间的某一刻：
    # 时刻记得离它越近，同一回合各帧越贴在一条直线上。PC 的 PrintWindow 实测大约在正中（记 0.5 比记 1 预测误差小一两成），
    # MuMu 的模拟器增强截图大约在前三分之一（2026-12-26 三轮：取帧每慢 10 毫秒，画面比按返回时刻算的旧 5–9 毫秒）
    "frame_at": 1.0,
    "delay_start": None,             # delay 的起步值（秒），各端在节点里写个大概的；None 就按「取帧耗时的一半 + tap_lag」估
    "tap_lag": 0.06,                 # 没写 delay_start 时，起步值里的点击耗时
    "delay_range": [0.0, 0.8],
    "delay_keep": 9,                 # delay 与它的抖动用最近这么多次命中来算（太少的话抖动估不稳）
    "delay_warm": 3,                 # 实测不到这么多次算冷启动：只打蓝区正中
    "delay_trust": 0.04,             # 反推落点时刻时模型自己可能差这么多秒以上，这次就不当 delay 的实测
    "cold_after": 3,                 # 连着这么多个回合因为余量留不出而没出手，下一击退回冷启动重新量；0 表示不退
    "act_lead": 0.005,               # 算完到真正提交之间留的一点时间
    "commit_slack": 0.01,            # 离提交还剩「取一帧的时间 + 这么多」以上就再看一眼
    "hit_pause": 0.5,                # 命中后停顿的起步值；之后取量到的最小值
    # 游戏跑不满时，两端慢法不一样。安卓只有游标和蓝区变慢，停顿、技能、倒计时照真实时间走（2026-12-26 至 12-29 有慢段落的六轮，停顿都还是 0.46 秒上下）；
    # PC 是整个一起慢（12-27 跑到六成时停顿 0.8 秒，倒计时也只走六成）。近几次停顿个个都到了 hit_pause 的这么多倍，就是计时也跟着慢了，
    # 变速时刻表不用（跟着放长也对不准，模拟里不如现量）。安卓 428 条慢鱼误判 1 条，PC 9 条都认得出
    "pause_long": 1.15,
    "pause_max": 1.2,                # 停顿最多等这么久：两端量到的 3410 次停顿最长 0.78 秒，过了还没认出换了回合，就当早换了
    "text_wait": 3.0,                # 等判定字等到「预计落点 + 这么多倍 delay 抖动 + 字的停留 + 一帧」
    "text_for": 0.17,                # 判定字停留多久（PC 录像里 HIT、CRITICAL 都是 0.15–0.17 秒）
    # 出手的动作。None：点一下（io.tap，框架的点击）。写一个秒数：先按下、至少按住这么久、到点再松开（io.press）。
    # 游戏在松开那一刻才判定（PC 2026-12-12 实机五轮：拆开后 delay 从 128 毫秒降到 33–38 毫秒）。
    # 框架的一次点击在 PC 上是「按下前固定等 21 毫秒 → 按下 → 睡 50 毫秒 → 松开」（MaaFramework v5.14.3），从提交到松开隔着七八十毫秒；
    # 拆开之后按下那一步提前做完，delay 只剩「松开 → 判定」这一小段。
    # 它自己不让落点更准：各击 delay 的出入（十来毫秒）是预测带出来的，不是点击（见 speed_blend、frame_at），而从动手到落点要往后推的时长没变
    "press_hold": None,
    "press_cost": 0.04,              # 「按下」这一步要多久的起步值（秒）；之后取最近几次实测里最长的
    # PC「挪窗口」的点法（PC客户端）专用，别的点法写了也不生效：离动手不到这么多秒了，每看一帧就先把窗口对到真实鼠标底下，按住的时候也一直跟着鼠标对。None 是不做。
    # 框架只在按下那一刻对一次，发出去也不等它挪完：窗口要挪一大截时，游戏先看到按下、再看到鼠标跳了几百像素，多半当成拖动、提前当松开算（推的）。
    # 2026-12-31 PC：换了点位的头一击 71 击里 48 击早打或点空，鼠标在动的有 13%，都没动的只有 1%。
    # 2027-01-01 PC 隔一条鱼开一次：鼠标在动时没送到、点空的 217 击里 18 击（8%），开着的 136 击里 2 击（1.5%）；没动时 3.0% 对 2.0%。取帧、松手都没变慢。PC 的节点里开着
    "mouse_follow": None,
    # 出手
    "margin": 2.0,                   # 误差余量 = 预计落点可能偏的像素 × 这个倍数
    "margin_yellow": None,           # 黄区单独用的倍数（不写就和上面一样）。黄区窄，按蓝区的倍数常留不出；写小一点就是更敢打黄区
    # 黄区宽得有富余时往里多瞄：余量最多留到这么多倍，但不越过黄区正中；窄的黄区照旧，至少留 margin_yellow 倍。None 是不多留，下面那条也不管。
    # 贴着最靠前的边打，只比往里瞄早百分之一秒，点空一次却扣一秒多。安卓 2026-12-28 天空岛，黄区 21–27 px 还按 1.2 倍（约 3.6 px）留：
    # 普通鱼 37 次点空，全是落在最靠前的那条边外面
    "yellow_deep": None,
    # 判定外沿（yellow_halo）是估的，估多了会打在外面。自认余量够、却没打中黄区（点空，或偏到蓝区只出 HIT）一次，瞄的时候外沿就少算一级：
    # 全算 → 一半 → 不算，也就是再往里瞄一截，最多到正中。跨鱼记着，连着 outer_back 条鱼没再打空才放回一级（用户 2026-12-28）。
    # 只挪瞄的位置，不改「这块黄区打不打得」：窄黄区本来就瞄着正中，跟着收的话游戏一卡就再也不打它了。
    # 游标可能变速、又没有时刻表可照的时候打空的不算（见 steady）：2026-12-29 安卓收了 13 次，11 次是夜里的雷鳗鱼正好变慢
    "outer_steps": [1.0, 0.5, 0.0],
    "outer_back": 3,
    # 黄区按宽窄分三档，各用各的参数（宽窄是拿半宽和「预计落点可能偏的像素」比，不是固定的像素数；挨着蓝区的那一头本来就不留余量，不分档）：
    #   宽 wide：按上面的倍数两头留得出余量，照常打——绝大多数情形在这一档；
    #   窄 narrow：留不出，但半宽不小于「预计偏差 × yellow_squeeze」，改瞄它的正中；
    #   细 thin：连 yellow_squeeze 都够不上，但不小于「预计偏差 × yellow_thin」，也瞄正中——更冒险，默认不开。
    # 窄、细两档有两三成以上会点空，所以只在黄区比蓝区先到时打，不为它放过眼前的蓝区。
    # 一条鱼里瞄黄区连着点空 loose_misses 次就降一档：先撤最冒险的那一样（细 → 窄 → 黄区单独的倍数），这条鱼不再升回去。None 是不开这一档。
    # 起因：安卓地图 3 的鱼黄区多是 7–8 px（鱼竿等级低），孤立在蓝区外的一律不打，只靠蓝区打不完（12-10 夜 16 条跑了 9 条）
    "yellow_squeeze": None,
    "yellow_thin": None,
    # 窄、细两档（瞄正中的黄区）比蓝区晚到时等不等它。False：不等，它先到才打——安卓上这两档有两三成点空时定的。
    # True：和宽档一样按 k 个回合周期算值不值得等。落点够准的端才开：PC 2026-12-13 一轮 7 px 以下的黄区瞄了 83 击全出 CRITICAL，
    # 而同一批鱼有 63 击是黄区够得着、只因为比蓝区晚到（中位晚 0.57 秒）就打了蓝区
    "squeeze_wait": False,
    "k": 1.0,                        # 黄区比蓝区晚到不超过 k 个回合周期就等黄区
    "cycle_guess": 1.0,              # 回合周期没量到之前的值（秒）
    "cycle_keep": 5,
    "touch_gap": 4,                  # 黄区与蓝区相距这么多像素以内算连着（蓝区的边钻到黄区底下时，读数停在黄区边上外 2–3 px）
    "horizon": 4.0,                  # 蓝区不收、回合没有期限时最多往后找这么久
    # 隐形指针：游标整根看不见一两秒。两端 2026-12 实跑的 9 条：总是在打中、刷新回合的那一刻开始，一次 1.5–2.9 秒；
    # 这期间色区照常，游标照常从出发点起步、按原来的速度走（重新露面时的位置和推的对得上）。原先这种回合一眼没见到游标就没有模型，整回合不出手。
    # blind_after：游标这么久没读到、按推算它又不在被挡住的地方（墨、贝壳、牙口、冰晶、旋涡、不明的列），就改成盲推——
    # 本回合见过它就从见到的那几帧接着推；一眼没见过就按「这一回合几时开始」起一个模型（上一击停住的时刻加量到的停顿，或 FAIL 字出来的那一刻）。
    # 盲推时余量按「推了多久」如实放大，不用瞄正中硬点的那几档：黄区两头留得出余量（或偏出去落在蓝区里）才打黄区，否则打蓝区。None 是不盲推。
    # 留出检验（看得见的回合假装看不见，两端 1300 多个回合）：PC 盲推差九成在 4 px 内；安卓回合开始后 0.3 秒九成 7–8 px、0.9 秒九成 12–16 px
    #
    # 盲推是退路。认出来是会隐形的鱼（裸海蝶、格陵兰睡鲨），先拿蓝区当钟：蓝区每秒收掉 blue_clock 个折返行程（两边合计；九种鱼、四片海域、两端都一样），
    # 和游标走的是同一个钟，游戏卡住时一起停。所以同一条鱼「蓝区多宽 + 比 × 游标走过的路程」每帧、每回合都是同一个数（比 = blue_clock ÷ (speed_unit × 鱼表的 speed)）：
    # 看得见的时候量出这个数，看不见的时候照宽度反推游标在哪，当读到的用，余量、选区都和看得见时一样。
    # 2026-12-26 安卓五轮核过：52 次隐形时的出手，算的和游标露面的位置差九成 1.8 px、最大 3.1；盲推的九成 9.2，卡顿时差过三四十。
    # 蓝区被遮掉一截、又没认出来，会凭空窄几十像素。所以边离贝壳、墨、不明的列 edge_yellow 像素以内不算看得清；比该有的窄——收得比时间还快——
    # 或者变宽了，超过 clock_slack 像素的，这一帧不用。照这样 44408 帧里算错的只有 1 帧。
    # 反过来也拿它核读数：读到的离它 clock_off 像素以上就不是游标，是黄区边的反光或误读。blue_clock 写 None 是不用，照旧盲推
    "blue_clock": 0.268,
    "clock_slack": 5.0,
    "clock_off": 8.0,
    "blind_after": 0.12,
    "blind_start_err": 0.015,        # 「这一回合几时开始」可能差这么多秒（实测停顿离中位的差：中位 7–9 毫秒、九成 16–28 毫秒）
    "blind_drift": 5.0,              # 盲推时速度按至少差这么多 px/s 算（用的是这条鱼前几回合量到的，不是本回合量的）
    "watch": False,                  # 只看不点
    "keep_taps": False,              # 每一击出手前的那帧与出结果的那帧要不要交给 io.sample 留着："all" 都留；"bad" 只留没打对的；False 不留
    # 结束
    "bar_wait": 4.0,                 # 开局等圆圈出现的上限
    "end_frames": 2,                 # 圆圈连续这么多帧不见算判定条消失
    "end_seconds": 0.25,             # 而且要不见满这么久：FAIL、点空后的飞线和墨会把它挡住 0.1 秒上下，取帧快的端两帧才 40 毫秒
    "blind_seconds": 3.0,            # 连续这么久取不到图就放弃
    "max_seconds": 40.0,
    "return_limit": 2,               # 同一条鱼最多从收场链回来这么多次
    "sample_gap": 0.5,               # 同一种原因的样本最少隔这么久存一张
}


CHANGERS = frozenset(("tornado", "slow"))     # 会让游标变速的技能：龙卷（1.5–1.8 倍）、麻痹（0.4–0.5 倍）
COVERS = frozenset(("blind", "shell", "ink"))  # 只挡视线的技能：游标照走、蓝区照收
HIDERS = frozenset(("blind", "freeze"))       # 游标看不见时另有说法的技能：隐形、冰冻（它钉在原地没走，停顿几时完的也说不准）


def _hsv(bgr):
    b, g, r = (bgr[..., i].astype(np.float32) for i in range(3))
    v = np.maximum(np.maximum(b, g), r)
    diff = v - np.minimum(np.minimum(b, g), r)
    safe = np.maximum(diff, 1.0)
    s = np.where(v > 0, diff * 255.0 / np.maximum(v, 1.0), 0.0)
    h = np.where(v == r, (g - b) / safe, np.where(v == g, 2.0 + (b - r) / safe, 4.0 + (r - g) / safe)) * 30.0
    h = np.where(diff > 0, np.where(h < 0, h + 180.0, h), 0.0)
    return h, s, v


def _inside(hsv, spec):
    h, s, v = hsv
    if not isinstance(spec[0][0], (int, float)):          # 几段范围取并集
        out = _inside(hsv, spec[0])
        for one in spec[1:]:
            out = out | _inside(hsv, one)
        return out
    lo, hi = spec
    return (h >= lo[0]) & (h <= hi[0]) & (s >= lo[1]) & (s <= hi[1]) & (v >= lo[2]) & (v <= hi[2])


def _runs(cols):
    edges = np.flatnonzero(np.diff(np.concatenate(([0], cols.astype(np.int8), [0]))))
    return list(zip(edges[::2].tolist(), edges[1::2].tolist()))


def _merged(cols, bridge, gap):
    """把被游标、墨团（或黄区）隔开的同色段接起来，交界处允许有几列过渡色。返回接好的各段。"""
    merged = []
    for a, b in _runs(cols):
        if merged and int((~bridge[merged[-1][1]:a]).sum()) <= gap:
            merged[-1][1] = b
        else:
            merged.append([a, b])
    return merged


def _zone(cols, bridge, gap, min_width):
    """接起来之后取含该色最多的那段。"""
    merged = _merged(cols, bridge, gap)
    if not merged:
        return None
    best = max(merged, key=lambda r: int(cols[r[0]:r[1]].sum()))
    return (best[0], best[1]) if best[1] - best[0] >= min_width else None


class Look:
    """一帧里几块小图的颜色统计。认条与各技能单元共用，同一种颜色只算一次。"""

    def __init__(self, frame, cfg):
        self.frame, self.cfg = frame, cfg
        self.x0, y0, self.w, h = cfg["band"]
        self.band = frame[y0:y0 + h, self.x0:self.x0 + self.w, :3]
        self.ok = self.band.shape[0] == h and self.band.shape[1] == self.w
        self.rows = h
        self._hsv = _hsv(self.band) if self.ok else None
        self._mask = {}
        self._over = {}
        self._tips = self._mean = None
        self.at = None                                   # 这一帧的时刻（主循环给；离线单张认图时没有）
        self.badge = None                                # 字区里技能警示牌占的列区间（read_text 认到时填）
        self.locked = False                              # 这一帧锁定在不在场（锁定单元填，别的单元看）
        self.covers = []                                 # 贝壳盖着哪几段（列区间，贝壳单元填）
        self.through = []                                # 透过贝壳看见的游标：(多亮, 在哪——整屏 x)，贝壳单元填
        self.shells = []                                 # 这一帧认到的贝壳（牙口单元顺手认的，贝壳单元取）
        self.inked = None                                # 墨在场时：离墨团不远的列（墨单元填）。黄区在这些列里可能只露出一部分行
        self.stained = False                             # 墨在场，或者刚散掉（墨单元填）：色区断掉的地方可能是被它遮了半截
        self.ball = None                                 # 泡泡球挡住的列 (起, 止)（泡泡球单元填，绿区单元看）
        self.hidden = np.zeros(self.w, dtype=bool)       # 被挡住、底下有什么看不见的列
        self.claimed = np.zeros(self.w, dtype=bool)      # 已经有单元认领的列
        self.fringe = np.zeros(self.w, dtype=bool)       # 挡着的东西外面那圈毛边：只说明色区断在这儿不是真的边，别的判断不受影响

    def cols(self, name, share):
        """色区带里哪些列是这种颜色（一列里至少 share 的行是）。"""
        if name not in self._mask:
            self._mask[name] = _inside(self._hsv, self.cfg["colors"][name]).sum(axis=0)
        return self._mask[name] >= max(1, int(round(self.rows * share)))

    def off_ground(self, known, dist):
        """哪些列的平均颜色离条槽底色这么远以上。底色随场景变，取没认出来的列的中位数；这样的列太少就说不出底色，返回 None。"""
        rest = ~known
        if rest.sum() < 8:
            return None
        if self._mean is None:
            self._mean = self.band.reshape(self.rows, self.w, 3).mean(axis=0)
        return np.abs(self._mean - np.median(self._mean[rest], axis=0)).max(axis=1) > dist

    def spans(self, cols, min_width):
        return [(self.x0 + a, self.x0 + b) for a, b in _runs(cols) if b - a >= min_width]

    def over(self, rows):
        """色区带正上方 rows 行（紧贴上沿的 2 行是条槽的边线，不算）的 HSV，和色区带一样宽；伸出画面就是 None。
        牙口的上颚、冰晶的尖顶比条槽高，会伸到这儿；平时这一带是条槽的深色边。"""
        if rows not in self._over:
            y0 = self.cfg["band"][1]
            box = self.frame[max(0, y0 - rows):y0 - 2, self.x0:self.x0 + self.w, :3]
            self._over[rows] = _hsv(box) if self.ok and box.shape[0] == rows - 2 and rows > 2 else None
        return self._over[rows]

    def above(self, a, b, name, rows):
        """色区带的 a–b 这几列，正上方 rows 行里有多大比例是这种颜色。"""
        top = self.over(rows)
        if top is None or b <= a:
            return 0.0
        return float(_inside(tuple(c[:, a:b] for c in top), self.cfg["colors"][name]).mean())

    def lines(self):
        """还没被单元认领的列里，像游标的白色竖线（列区间）。折返两端以外的不算：游标从不超出 2 px，打中时的闪光会在条的两头留一道
        （2026-12-31 PC 两次停着的 CRITICAL 这样被当成挪了窝，记成点空）。"""
        lo, hi = self.cfg["cursor_width"]
        left, right = self.cfg["turn"][0] - self.x0 - 6, self.cfg["turn"][1] - self.x0 + 6
        return [r for r in _runs(self.cols("cursor", self.cfg["cursor_rows"]) & ~self.claimed) if lo <= r[1] - r[0] <= hi and left <= (r[0] + r[1] - 1) / 2.0 <= right]

    def main_line(self):
        """这一帧的游标：白线里最宽的那根，贴着黄区边的不算（那是反光）；没有就用透过贝壳看见的。没有是 None。"""
        lines = self.lines()
        if lines:
            a, b = max(lines, key=lambda r: r[1] - r[0])
            if not _beside((a, b), _runs(self.cols("yellow", self.cfg["solid_rows"])), self.cfg["gleam_edge"] or 0.0):
                return self.x0 + (a + b - 1) / 2.0
        return max(self.through)[1] if self.through else None

    def tips(self):
        """条上方游标的尖头：[(第几列, 多亮)]，最亮的在前。真假的分法在 tip_rows 旁。"""
        if self._tips is None:
            cfg, y0 = self.cfg, self.cfg["band"][1]
            red = self.frame[y0 - cfg["tip_rows"][0]:y0 - cfg["tip_rows"][1], self.x0:self.x0 + self.w, 2].astype(np.int16)
            red = np.sort(red, axis=0)[-3:].mean(axis=0)
            rise = red - np.minimum(np.roll(red, 6), np.roll(red, -6))
            left, right = cfg["turn"][0] - self.x0 - 6, cfg["turn"][1] - self.x0 + 6
            self._tips = []
            for x in np.argsort(-red, kind="stable").tolist():
                if red[x] < cfg["tip_least"]:
                    break
                if rise[x] >= cfg["tip_rise"] and left <= x <= right and all(abs(x - one[0]) > 5 for one in self._tips):
                    self._tips.append((x, float(red[x])))
        return self._tips

    def share(self, roi, names):
        """整屏上某一块里各种颜色各占多少。"""
        x, y, w, h = roi
        box = self.frame[y:y + h, x:x + w, :3]
        if box.shape[0] != h or box.shape[1] != w:
            return None
        hsv = _hsv(box)
        return {n: float(_inside(hsv, self.cfg["colors"][n]).mean()) for n in names}


_RING_CACHE = {}


def _ring_points(cx, cy, r_in, r_out):
    key = (cx, cy, r_in, r_out)
    if key not in _RING_CACHE:
        ys, xs = np.mgrid[cy - r_out:cy + r_out + 1, cx - r_out:cx + r_out + 1]
        d2 = (ys - cy) ** 2 + (xs - cx) ** 2
        keep = (d2 >= r_in * r_in) & (d2 <= r_out * r_out)
        _RING_CACHE[key] = (ys[keep], xs[keep])
    return _RING_CACHE[key]


def ring_share(frame, cfg):
    """倒计时圆圈里有多大比例是它自己的颜色。圆圈伸到画面外面时返回 0。"""
    cx, cy, r_in, r_out = cfg["ring"]
    if cy - r_out < 0 or cx - r_out < 0 or cy + r_out >= frame.shape[0] or cx + r_out >= frame.shape[1]:
        return 0.0
    ys, xs = _ring_points(cx, cy, r_in, r_out)
    return float(_inside(_hsv(frame[ys, xs, :3]), cfg["colors"]["ring"]).mean())


def read_text(look, hold=None):
    """判定字是哪一类。返回 (类别或 None, 各色占比)。类别：hit / crit / miss / fail。
    hold：前几帧认到过的警示牌的列区间，这一帧不管认没认到都照样剔掉。"""
    cfg = look.cfg
    x, y, w, h = cfg["text"]
    under = cfg["text_under"]
    tall = h + max(under, cfg["badge_under"])
    box = look.frame[y:y + tall, x:x + w, :3]
    look.badge = None
    if box.shape[0] != tall or box.shape[1] != w:
        return None, {}
    hsv = _hsv(box)
    # 技能警示牌跟着鱼标走，会走到字区下面：它的深红别的字都没有，认到就把它占的那几列整个剔掉，免得红底白字被当成字
    keep = np.ones(w, dtype=bool)
    deep = _inside(hsv, cfg["colors"]["badge"])
    if deep.sum() >= cfg["badge_min"]:
        cols = np.flatnonzero(deep.sum(axis=0) >= 2)
        if len(cols):
            a, b = max(0, cols[0] - cfg["badge_pad"]), min(w, cols[-1] + 1 + cfg["badge_pad"])
            keep[a:b] = False
            look.badge = (x + int(a), x + int(b))
    if hold:
        a, b = max(0, int(hold[0]) - x - cfg["badge_pad"]), min(w, int(hold[1]) - x + cfg["badge_pad"])
        if b > a:
            hh, ss, vv = (c[:, a:b] for c in hsv)
            faint = ((hh <= 12) | (hh >= 168)) & (ss >= 80) & (vv >= 120)
            if int(faint.sum()) >= cfg["badge_faint"]:
                keep[a:b] = False

    def share_of(name, rows):
        """这种颜色在头 rows 行里（剔掉警示牌那几列）有多少像素，按字区的面积折成占比：各色占比之比就是像素数之比。"""
        mask = _inside(tuple(c[:rows] for c in hsv), cfg["colors"][name])
        return float(mask[:, keep].sum()) / float(w * h)

    white = share_of("text_white", h)                     # 白色只数字区里的：下面几行有「xxxCM」
    orange, red, violet = (share_of(n, h + under) for n in ("text_orange", "text_red", "text_violet"))   # 光晕连下面几行一起数
    # 两翼：字区正中那一段（FAIL 四个字母就这么宽）以外的白。CRITICAL 八个字母两边都伸出去，被警示牌剔掉一半也还剩一边
    side = int(round(w * (1.0 - cfg["text_core"]) / 2.0))
    outer = keep.copy()
    outer[side:w - side] = False
    wing = float(_inside(tuple(c[:h] for c in hsv), cfg["colors"]["text_white"])[:, outer].sum()) / float(w * h)
    glow = cfg["text_glow"]
    kind = None
    if white >= cfg["text_white"]:
        if violet >= glow and violet > orange + red:
            kind = "hit"                                  # 白字带蓝紫色光晕
        elif white < cfg["text_plain"]:
            kind = None                                   # 白字太少：光晕再像也不认（零星的红、淡出的残影）
        elif wing >= cfg["text_wide"] and white >= cfg["text_wide_white"] and orange + red >= glow:
            kind = "crit"                                 # 两翼有字（八个字母）、还剩一点橙红：CRITICAL。它的光晕淡得快，门槛放低
        elif red >= cfg["text_fail_glow"] and white < cfg["text_short"] and wing < cfg["text_wing"]:
            kind = "fail"                                 # 红光晕重、字少、只在正中（四个字母）
        elif orange + red >= cfg["text_crit_glow"] and (white >= cfg["text_short"] or wing >= cfg["text_wing"]):
            kind = "crit"                                 # 被警示牌遮了一半、不够宽，但橙红光晕足
        else:
            kind = "miss"                                 # 只有白：MISS、BLOCK，或者光晕淡没了的 HIT／CRITICAL、被警示牌遮得只剩几个字母的 CRITICAL——后几种主循环靠游标停没停分出来
    return kind, {"white": round(white, 4), "orange": round(orange, 4), "red": round(red, 4), "violet": round(violet, 4),
                  "wing": round(wing, 4)}


@dataclass
class View:
    """一帧里读到的东西。坐标是整屏 x；区间右端不含。"""

    ring: bool = False
    ring_share: float = 0.0
    cursor: float | None = None
    cursors: list = field(default_factory=list)      # 所有像游标的白色竖线
    coarse: bool = False                             # 游标位置是估的（拿旋涡正中顶替），差几个像素
    blue: tuple | None = None
    yellow: tuple | None = None
    blue_clear: tuple = (False, False)               # 蓝区左右边缘是否看得清（没被游标、墨团挡着，也没挨着黄区）
    yellow_clear: bool = False                       # 黄区两头是否都看得清
    yellow_edges: tuple = (False, False)             # 黄区左、右两头各自看不看得清（一头被墨盖着时，另一头还能用）
    blocked: list = field(default_factory=list)      # 禁点区间
    unknown: list = field(default_factory=list)      # 不明的列连成的区间
    text: str | None = None
    text_share: dict = field(default_factory=dict)
    badge: tuple | None = None                       # 字区里技能警示牌占的列区间（这几列没拿来认字）
    units: dict = field(default_factory=dict)        # 在场的技能单元 -> 它认到的状态

    @property
    def bar(self):
        return self.cursor is not None or self.blue is not None or self.yellow is not None


@dataclass
class Limits:
    """技能单元给出手规则加的条件。"""

    blocked: list = field(default_factory=list)      # 不许点的区间
    blue: bool = True                                # 蓝区算不算
    yellow: bool = True
    k: float | None = None                           # 临时改 k
    margin: float | None = None                      # 临时改余量倍数
    margin_yellow: float | None = None               # 黄区用的余量倍数（主循环按配置填；瞄黄区点空够多次就不填了）
    squeeze: float | None = None                     # 只剩黄区可打、余量又留不出时，改瞄黄区正中的门槛（见 lock_squeeze）
    outer: float = 1.0                               # 瞄黄区时，判定外沿（yellow_halo）算几成（主循环按 outer_steps 填）
    squeeze_yellow: float | None = None              # 蓝区也可打时，窄黄区改瞄正中的门槛（主循环按配置 yellow_squeeze 填）
    squeeze_thin: float | None = None                # 更窄的一档的门槛（配置 yellow_thin）
    grips: list = field(default_factory=list)        # 这一回合绿区的两块亮绿：瞄蓝区时，按下那一刻不许在里面（主循环填，见 hold_try）
    held: float = 0.0                                # 点一下，从按下到松开多久


class Unit:
    """一种技能。主循环只在这几个挂钩上问它，不认识具体技能。"""

    name = ""
    game_pace = 1.0                      # 这会儿游戏跑得有多快（1 是跑满，见 Carry.pace）：主循环每开一个回合填一次

    def sense(self, look):
        """认：这一帧自己在不在场。在就返回状态，不在返回 None。可以往 look.hidden / look.claimed 里登记列。"""
        return None

    def fix(self, state, view):
        """改读数：修正 view 里的游标与色区。返回 False 表示对着读数一核，自己其实不在场。"""

    def rule(self, state, limits):
        """改条件：往 limits 里加禁点区间、关掉某种区、临时改 k。"""

    def act(self, state, io):
        """接管动作：这一帧归自己（点不点由自己定），主循环不出手、也不等停顿和判定字。接管就返回真值——
        可以是一个 dict，照样记进留痕；里面有 at（点下去的时刻）就算这个单元出了一下手；有 pin 是说游标这会儿被钉在原地，
        主循环把回合里游标的旧读数作废（不然模型还当它一直在走，解开后头一两帧会照着旧模型出手）。不接管返回 False。"""
        return False

    def struck(self, t, x, aim):
        """主循环刚出了一下手：t 是出手的时刻，x 是出手前那一帧读到的游标（可能是 None），aim 是瞄的位置。"""

    def renewed(self, x):
        """打中后的停顿完了、换了回合：x 是上一击停在哪。"""

    def reset(self):
        """换了一条鱼：清掉自己跨帧记着的状态。"""


class Ink(Unit):
    """喷墨：墨团盖住的地方什么都看不见。色区靠没被盖住的边补全，游标靠模型推。"""

    name = "ink"
    seen = None                          # 上一次认到墨团的时刻

    def reset(self):
        self.seen = None

    def sense(self, look):
        cols = look.cols("ink", look.cfg["solid_rows"])
        spans = look.spans(cols, look.cfg["zone_min"])
        if not spans:
            look.stained = None not in (look.at, self.seen) and look.at - self.seen <= look.cfg["ink_fade"]
            return None
        self.seen, look.stained = look.at, True
        look.hidden |= cols
        look.claimed |= cols
        pad = look.cfg["ink_pad"]        # 墨团的边是毛的，够黑的列之外还有一圈半遮着的：紧挨着它的色区边读到的是墨的边，不是色区的
        reach = look.cfg["ink_reach"]
        look.inked = np.zeros(look.w, dtype=bool)
        for a, b in spans:
            look.hidden[max(0, a - look.x0 - pad):b - look.x0 + pad] = True
            look.inked[max(0, a - look.x0 - reach):b - look.x0 + reach] = True
        for a, b in _runs(look.cols("ink", look.cfg["ink_part"])):
            look.hidden[max(0, a - 2):b + 2] = True
        return spans


class Lock(Unit):
    """锁定：蓝区变成灰色斜纹，只能打黄区。"""

    name = "lock"
    margin = None
    squeeze = None
    on = False                           # 认到过灰块、之后蓝区还没读回来：这期间就算哪一帧灰块没认到（被游标、牙口盖住一截），也照锁定算

    def sense(self, look):
        cols = look.cols("gray", look.cfg["zone_rows"])
        spans = look.spans(cols, look.cfg["lock_min"])
        if not spans and not self.on:
            return None
        if spans:
            look.claimed |= cols
        # 给后面的单元看的：蓝区的颜色几乎没有了才算锁着（有一小片灰、蓝区却还在的，不是锁定；204310 那张牙口压在蓝区上的就是）
        look.locked = int(look.cols("blue", look.cfg["zone_rows"]).sum()) < look.cfg["zone_min"]
        self.margin = look.cfg["lock_margin"]
        self.squeeze = look.cfg["lock_squeeze"]
        return spans

    def reset(self):
        self.on = False                  # 上一条鱼在锁定里结束的话，这个记号会带到下一条鱼开头（12-10 140331 头 10 帧）

    def fix(self, state, view):
        if view.blue is not None:        # 锁定是蓝区自己变灰了：还读得到蓝区，那片灰就不是它（特效、光晕都会凑出一小片灰）；锁过的也到此为止
            self.on = False
            return False
        if state:
            self.on = True
        return True

    def rule(self, state, limits):
        limits.blue = False
        limits.margin = self.margin      # 只剩黄区可打：余量按放宽的倍数留，不然整段锁定一下都点不了
        limits.squeeze = self.squeeze    # 黄区窄到放宽了也留不出时，改瞄它的正中


class Teeth(Unit):
    """咬人：牙口所在的一段点了无效；它在场的 5 秒里没打中就扣 2 秒，所以哪个区先到打哪个。

    牙口是压在条上的一张嘴：盖住的地方色区和游标都看不见（白牙还会被当成游标），所以和墨团一样登记成挡住的列——
    色区按没被盖住的边补全、被它隔开的两段接成一段，游标不在这里认。
    """

    name = "teeth"
    k = None

    def sense(self, look):
        cfg = look.cfg
        cols = look.cols("teeth_red" if look.locked else "teeth", cfg["teeth_rows"]) & ~look.claimed
        look.cols("teeth_pink", 1.0)
        look.cols("teeth_white", 1.0)
        pink, white = look._mask["teeth_pink"], look._mask["teeth_white"]
        teeth = []
        for a, b in _merged(cols, np.zeros(look.w, dtype=bool), cfg["teeth_gap"]):
            # 这一带的紫色别的东西也有（贝壳先认领走了；游标的光晕压在发蓝的背景上也是）：牙口有偏粉偏红的像素，它们没有
            area = float(look.rows * (b - a))
            if b - a < cfg["teeth_min"] or float(pink[a:b].sum()) / area < cfg["teeth_pink"]:
                continue
            # 红屏、飞线（FAIL 和点空之后的特效）染出来的一片也是这种红，但没有白牙：牙口的白牙在这一段里，上颚那一排还伸到条槽上方
            if (float(white[a:b].sum()) / area < cfg["teeth_white"]
                    and look.above(a, b, "teeth_white", cfg["teeth_above"]) < cfg["teeth_white_above"]):
                continue
            look.hidden[a:b] = True
            look.claimed[a:b] = True
            teeth.append((look.x0 + a, look.x0 + b))
        if not teeth:
            return None
        self.k = cfg["teeth_k"]
        return teeth

    def rule(self, state, limits):
        limits.blocked.extend(state)
        if self.k is not None:
            limits.k = self.k


class Shell(Unit):
    """贝壳：条上两三个淡紫色的扇贝，盖住的地方色区和游标都看不见，点在上面无效（出 BLOCK）。
    和牙口一样登记成挡住的列、不许点；它不倒数、不扣时间，所以不改 k。
    和牙口同一带颜色，所以排在牙口前面先认领：它是整块铺满的淡紫，牙口有偏粉偏红。"""

    name = "shell"

    def sense(self, look):
        cfg = look.cfg
        cols = look.cols("shell", cfg["shell_rows"]) & ~look.claimed
        white = look.cols("cursor", cfg["cursor_rows"])
        spans = []
        for a, b in _merged(cols, np.zeros(look.w, dtype=bool), cfg["zone_gap"]):
            if b - a >= cfg["shell_min"]:
                look.hidden[a:b] = True
                look.claimed[a:b] |= ~white[a:b]         # 贝壳里没有通高的白；有的话是游标正贴着它的边、或压在它上面，照认
                spans.append((look.x0 + a, look.x0 + b))
                look.covers.append((a, b))
                line = self.see(look, a)
                if line is not None:
                    look.through.append(line)
        return spans or None

    def see(self, look, a):
        """左沿在 a 列的这个贝壳底下的游标：(多亮, 在哪——整屏 x)；没有、看不清返回 None。说明在 shell_art 旁。"""
        cfg, art = look.cfg, look.cfg["shell_art"]
        if art is None or art.shape[0] != look.rows:
            return None
        best, wide = None, art.shape[1]
        for x in range(max(0, a + 2 - cfg["shell_shift"]), min(look.w - wide, a + 2 + cfg["shell_shift"]) + 1):
            rest = look.band[:, x:x + wide].astype(np.float32) - art
            miss = float(np.median(np.abs(rest)))
            if best is None or miss < best[0]:
                best = (miss, x, rest)
        if best is None or best[0] >= cfg["shell_fit"]:
            return None
        cols = np.quantile(best[2].mean(axis=2), 0.25, axis=0)        # 游标是通高的：七成五以上的行都亮才算，条里那些矮一截的白色装饰不算
        cols = cols - np.median(cols)
        tint = np.quantile(best[2], 0.25, axis=0)                     # 每列蓝、绿、红各多亮了多少
        tint = tint - np.median(tint, axis=0)
        white = tint[:, 0] >= cfg["shell_white"] * np.maximum(tint[:, 2], 1.0)
        for j in np.flatnonzero(~white & (cols >= 0.5 * cfg["shell_line"])):                             # 不白的亮条：黄区、冰上的数字
            white[max(0, j - cfg["shell_stain"]):j + cfg["shell_stain"] + 1] = False
        cols = np.where(white, cols, 0.0)
        k = int(np.argmax(cols))
        if cols[k] < cfg["shell_line"] or int((cols > 0.5 * cols[k]).sum()) > cfg["shell_thin"]:
            return None
        return float(cols[k]), float(look.x0 + best[1] + k)

    def rule(self, state, limits):
        limits.blocked.extend(state)


class Tornado(Unit):
    """龙卷：条槽边框变红，游标变成红色细线、外面套一团半透明的白旋涡，回合里会变速。

    旋涡盖住的地方色区读不出颜色（走到哪切到哪），红线在旋涡里也多半读不到。
    认：边框变红只当开关（别的技能不变红；光看发白会被白牙、特效骗到），位置看色区带里那段发白的列。
    做：那段列登记成挡住的——色区靠没被盖住的边补全、挨着它的边不算看得清；红线读不到（或读到了旋涡外面的红）时拿旋涡正中当游标。
    变速不归它管，运动模型自己会重量。
    """

    name = "tornado"
    cut = False                          # 这一帧旋涡有一头被牙口、墨、贝壳盖着：看到的只是它露出来的那截

    def sense(self, look):
        cfg = look.cfg
        self.cut = False
        x0, y0, w, _ = cfg["band"]
        top, inset = max(0, y0 - cfg["tornado_above"]), cfg["tornado_inset"]
        box = look.frame[top:y0 - 1, x0 + inset:x0 + w - inset, :3]
        if box.shape[0] < 1 or box.shape[1] < 1:
            return None
        if float(_inside(_hsv(box), cfg["colors"]["border_red"]).mean(axis=1).max()) < cfg["tornado_border"]:
            return None
        # 黄区自己的高光也发白，整列都黄的不算；被旋涡盖住的黄区已经褪了色，不在其内
        # 墨团、牙口那几列不算（白牙也发白）；锁定的灰块不拦它——旋涡淡的那一圈压在灰块上也像灰
        cols = look.cols("swirl", cfg["tornado_rows"]) & ~look.cols("yellow", cfg["solid_rows"]) & ~look.hidden
        zone = _zone(cols, np.zeros(look.w, dtype=bool), cfg["tornado_gap"], cfg["tornado_min"])
        if zone is None:
            return []                    # 边框红了，旋涡还没出来（或命中后暂时没了）：在场，但没有要挡的列
        a, b = zone
        self.cut = bool(look.hidden[max(0, a - 2):a].any() or look.hidden[b:b + 2].any())
        look.hidden[max(0, a - cfg["tornado_pad"]):b + cfg["tornado_pad"]] = True
        return [(look.x0 + a, look.x0 + b)]

    def fix(self, state, view):
        for a, b in state:
            if self.cut:
                # 露出来的那截的正中不是游标（12-10：旋涡钻到牙口底下，露出的一截钉在牙口边上不动，模型以为游标停了）；
                # 这一截里读到的红线也多半是别的东西。这一帧当游标没读到，按模型往前推
                view.cursor, view.coarse = None, False
                continue
            mid = (a + b - 1) / 2.0
            # 游标就在旋涡正中（实测差 0–6 px）：读到的红线离正中远的不是它（旋涡边上黄区的边、别处的红），拿正中顶替
            if view.cursor is None or abs(view.cursor - mid) > max(8.0, (b - a) / 4.0):
                view.cursor = mid
                view.coarse = True


class Freeze(Unit):
    """冰冻：一块冰晶罩住游标、把它钉在原地，冰晶上的数字是还要点几下（3→2→1；到 1 时冰晶变小）。点够了当场解冻，游标从原地朝原来的方向接着走；
    冻着的时候点不出判定字，蓝区照收、照样 FAIL，换了回合冰晶也还在原处。不点它要好几秒才自己解开（PC 实测过 4.9 秒还冻着）。

    从冻住到解开，原位先后是这几种样子（kind）：
      still  游标自己停住了（这条鱼会冰冻才认）：冻住的头一刻，什么都还没画出来
      swirl  转圈：游标还看得见，两侧青白的旋臂。冻住后约 0.08 秒开始，这时点下去已经算数
      gap    认不出：白团、白色结晶（冰晶还没长出来），或者「1」刚画出来、还发白
      pale   大冰晶，数字发白还没红边：刚被点了一下。主循环碰巧先点在冰上时，头一眼看到的就是它
      big    大冰晶，红边的「3」「2」
      one    只剩「1」的小冰晶，红边窄窄一竖
      zero   红边宽，是「0」：解开了

    冻在贝壳底下的（under）看不出变没变小：照数点满 3 下，等它露头。
    认大冰晶：冰晶比条槽高，尖顶伸到色区带上方——又亮又不浓、带一点青；色区带里同一些列大半是冰的颜色，中间有数字的红边。
    牙口上颚的白牙也伸到那儿、牙口上也有红边的数字，但它带粉不带青；水花、贝壳没有红边数字。排在牙口前面先认领（冰晶上的红数字会被认成牙口）。
    做：那一段登记成挡住的列，游标这几帧不算数；接管动作，连点到解开（节奏见 freeze_taps 那几项）。
    认到转圈、或刚点过的地方长出冰，马上动手；头一眼就是大冰晶的只记下、不点，连着第二帧还在才动手，单独一帧的误认不至于对着在走的游标点出去。
    解冻后游标的位置和模型对不上，运动模型自己会重新对上（和变速一样，两帧）。
    """

    name = "freeze"
    cfg = DEFAULTS

    expect = False                       # 认出这条鱼会冰冻：主循环认鱼之后填

    def __init__(self):
        self.reset()

    def reset(self):
        self.rest = None                 # 游标在同一个位置待着：(位置, 从几时起)
        self.fired = None                # 主循环最近一次出手的时刻
        self.parked = None               # 换了回合：上一击停在哪；再出手就清掉
        self.sight = None                # 最近一眼游标在哪：(位置, 几时)
        self.deep = None                 # 最近一眼游标在贝壳底下：(位置, 几时)；露头了就清掉
        self.under = False               # 冻在贝壳底下
        self.taps = 0                    # 这一次冰冻自己点了几下
        self.done = 0                    # 一共点了几下：自己的，加上主循环落在冰上的那一击
        self.last = None                 # 上一下是几时点的（主循环那一击也算）
        self.ended = False               # 最后一下已经点过了
        self.seen = None                 # 上一次接管的时刻
        self.born = None                 # 这条鱼头一次来认是几时：判定条刚出来
        self.free = None                 # 上次解开、看见游标又走起来是几时
        self.held = None                 # 接管过、之后还没看见游标走起来：冻在哪（整屏 x）；走起来了、没接管过是 None
        self.hit = None                  # 主循环最近一次出手：(时刻, 冰晶可能在的范围左, 右)
        self.lines = []                  # 上一帧像游标的白线都在哪（整屏 x）：转圈时游标是停着的
        self.wait_for = False            # 这一帧有没有要等的单元在场（freeze_after）
        self.other, self.step = None, 0.0        # 上一帧冰晶之外读到的那根「游标」在哪（没读到是 None）、它那时挪了多少
        self.kind = "big"                # 这一帧原位是什么样子（见上）
        self.forget()

    def forget(self):
        self.spot = None                 # 冰晶正中在哪（整屏 x）：变小、发白的时候靠它在原地接着认
        self.spot_at = None              # 最近一次在那儿认到东西是几时
        self.zeros = self.blink = 0      # 连着几帧在那儿看到的是「0」／没认到东西
        self.forming = False             # 从转圈认起、还没见过大冰晶：这时认不出的是白团和白色结晶，不是发白的「1」

    def renewed(self, x):
        self.parked = x

    def struck(self, t, x, aim):
        self.fired, self.parked = t, None
        self.hit = None if x is None else (t, min(x, aim) - self.cfg["freeze_near"], max(x, aim) + self.cfg["freeze_near"])

    def sense(self, look):
        cfg = self.cfg = look.cfg
        self.born = look.at if self.born is None else self.born
        before, self.lines = self.lines, [look.x0 + (a + b - 1) / 2.0 for a, b in look.lines()]
        x = look.main_line()
        if self.held is not None and self.spot is None and x is not None and self.sight:
            if abs(x - self.held) > cfg["freeze_near"] and abs(x - self.sight[0]) > 1.0:      # 离开了冻住的地方、还在动
                self.held, self.free = None, look.at
        if x is None or self.rest is None or abs(x - self.rest[0]) > cfg["freeze_still"]:
            self.rest = None if x is None else (x, look.at)
        if x is not None:
            self.sight = (x, look.at)
            self.deep = (x, look.at) if look.through and x == max(look.through)[1] else None
        self.under = self.spot is not None and any(a - 4 <= self.spot - look.x0 <= b + 4 for a, b in look.covers)
        found = self.crystals(look)
        if found is None:
            return None
        red = [(a, b) for a, b, digit in found if digit]
        if red:
            return self.settle("big", look, red)
        mids = [(look.x0 + (a + b) / 2.0, a, b) for a, b, _ in found]
        if self.spot is None:
            if self.hit and look.at is not None and look.at - self.hit[0] <= cfg["freeze_struck"] and not self.lines:
                pale = [(a, b) for mid, a, b in mids if self.hit[1] <= mid <= self.hit[2]]
                if pale:
                    return self.settle("pale", look, pale[:1])
        else:
            pale = [(a, b) for mid, a, b in mids if abs(mid - self.spot) <= cfg["freeze_near"]]
            if self.forming and any(abs(x - self.spot) <= cfg["freeze_near"] for x in self.lines):
                pale = []                # 游标还看得见：是旋臂伸到了条槽上方，冰晶还没长出来
            if pale:
                return self.settle("pale", look, pale[:1])
        if self.spot is None or self.forming:
            spun = next((at for at in self.lines if any(abs(at - was) <= cfg["freeze_still"] for was in before) and self.swirls(look, at)), None)
            if spun is not None:
                self.forming = True
                mid, reach = int(round(spun)) - look.x0, cfg["freeze_swirl"][1]
                return self.settle("swirl", look, [(mid - reach, mid + reach + 1)])
        due = self.due(look)             # 冰还没画出来的那几种：时候没到就不猜
        if self.spot is None and due and x is None and self.buried(look):
            mid = int(round(self.deep[0])) - look.x0
            self.under = True
            return self.settle("pale", look, [(mid, mid + 1)])
        if self.spot is None and not due:
            return None
        if self.spot is None and x is None:
            mid = self.figure(look)
            if mid is not None:
                return self.settle("big", look, [(mid, mid + 1)])
        if self.spot is None:
            if x is None and self.vanished(look):
                where, self.under = self.sight[0], True
            elif self.stopped(look):
                where = self.rest[0]
            else:
                return None
            self.forming = True
            mid, reach = int(round(where)) - look.x0, cfg["freeze_swirl"][1]
            return self.settle("still", look, [(mid - reach, mid + reach + 1)])
        seen, a, b = self.at_spot(look)
        if self.forming:
            reach = cfg["freeze_swirl"][1] + 1 - cfg["freeze_last"]          # 白团、白色结晶比小冰晶宽
            a, b = max(0, a - reach), min(look.w, b + reach)
            if self.done < cfg["freeze_taps"] - 1:
                seen = None              # 冰晶还没长出来、也没点够：这时的一点红是「3」正浮出来，不是「1」也不是「0」
        self.zeros = self.zeros + 1 if seen == "zero" else 0
        if seen == "one":
            return self.settle("one", look, [(a, b)])
        self.blink += 1
        timed = look.at is not None and self.spot_at is not None
        short = self.last is not None and (self.under or self.done < cfg["freeze_taps"])         # 贝壳底下的、还没点够的：认不出也从最近一下算起
        late = look.at - max(self.spot_at, self.last if short else 0.0) > cfg["freeze_keep"] if timed else self.blink > cfg["freeze_blink"]
        if late or self.zeros >= cfg["freeze_zero"]:             # 等久了也没再认到，或连着几帧都是一圈宽的「0」：解开了
            self.forget()
            return None
        self.kind = seen or "gap"        # 头一眼像「0」也先占着
        return self.claim(look, [(a, b)])

    def settle(self, kind, look, cols):
        """原位认出来了：记下样子、位置和时刻。大冰晶的身子比尖顶宽，左右各多挡几列。"""
        self.kind, self.spot_at, self.zeros, self.blink = kind, look.at, 0, 0
        if kind in ("big", "pale"):
            left, right = self.cfg["freeze_pad"]
            cols = [(a - left, b + right) for a, b in cols]
        if kind not in ("swirl", "still"):
            self.forming = False
        spans = self.claim(look, cols)
        if kind != "one":
            self.spot = (spans[0][0] + spans[0][1]) / 2.0
        return spans

    def due(self, look):
        """这会儿有没有可能刚冻住：说明在 freeze_rearm 旁。"""
        if look.at is None or self.born is None:
            return False
        return self.held is not None or look.at - max(self.born, self.free or self.born) >= self.cfg["freeze_rearm"]

    def buried(self, look):
        """主循环刚好点在贝壳底下的冰上：动画跳到「2」，白线没了、冰又被贝壳盖着。会冰冻的鱼、出手前游标在贝壳底下、
        出手后哪儿都看不见它，就是冻在里面（没冻的话，不管还在里面还是走出来都看得见）。"""
        if not self.expect or self.deep is None or self.fired is None or look.at is None or self.deep[1] is None:
            return False
        since = look.at - self.fired
        return (self.cfg["freeze_gap"] <= since <= self.cfg["freeze_struck"] and self.fired - self.deep[1] < 0.3
                and any(a <= self.deep[0] - look.x0 <= b for a, b in look.covers))

    def settling(self, look):
        """刚出过手：这会儿停着的多半是打中后的停顿，不是冻住。游戏跑得慢时停顿也长，按它跑多快折算——
        2026-12-27 PC 一条弗罗斯特，游戏只跑到六成多，停顿拖过了 0.85 秒，被当成冻住点了一下空的。
        近五轮 2986 次停顿里，已知跑不到八成的 79 次，超过 0.85 秒的有 21 次，折算之后一次都没有。"""
        return self.fired is not None and look.at - self.fired < self.cfg["freeze_quiet"] / min(1.0, self.game_pace)

    def vanished(self, look):
        """在贝壳边上不见了：说明在 freeze_gone 旁。刚出过手的不算。"""
        cfg = self.cfg
        if not self.expect or self.sight is None or look.at is None or self.sight[1] is None:
            return False
        if self.settling(look):
            return False
        at = self.sight[0] - look.x0
        return cfg["freeze_gone"] <= look.at - self.sight[1] <= 0.6 and any(min(abs(at - a), abs(at - b)) <= cfg["freeze_near"] for a, b in look.covers)

    def figure(self, look):
        """不知道冰在哪时按数字找：正中在哪一列，没有是 None。说明在 freeze_figure 旁。"""
        cfg = self.cfg
        if not self.expect or self.sight is None or look.at is None or self.sight[1] is None or look.at - self.sight[1] < cfg["freeze_gone"]:
            return None
        if any(was is not None and look.at - was < cfg["freeze_wait"] for was in (self.last, self.fired)):
            return None
        best = None
        for a, b in _merged(self.digits(look), np.zeros(look.w, dtype=bool), look.cfg["zone_gap"]):
            lo, hi = max(0, a - cfg["freeze_last"]), min(look.w, b + cfg["freeze_last"])
            icy = float(look._mask["ice"][lo:hi].sum()) / float(look.rows * (hi - lo))
            if b - a <= cfg["freeze_figure"] and icy >= cfg["freeze_ice"] and (best is None or icy > best[0]):
                best = (icy, (a + b) // 2)
        return best and best[1]

    def stopped(self, look):
        """游标自己停住了：会冰冻的鱼、同一个位置待满 freeze_rest 秒，不是刚打中的停顿（换了回合还在原处的不是停顿），也不在两头折返的地方。"""
        cfg = self.cfg
        if not self.expect or self.rest is None or look.at is None or self.rest[1] is None or look.at - self.rest[1] < cfg["freeze_rest"]:
            return False
        stuck = self.parked is not None and abs(self.rest[0] - self.parked) <= cfg["freeze_still"]
        if not stuck and self.settling(look):
            return False
        return cfg["turn"][0] + 10 <= self.rest[0] <= cfg["turn"][1] - 10

    def claim(self, look, cols):
        spans = []
        for a, b in cols:
            a, b = max(0, a), min(look.w, b)
            look.hidden[a:b] = True
            look.claimed[a:b] = True
            spans.append((look.x0 + a, look.x0 + b))
        return spans

    def crystals(self, look):
        """这一帧里像大冰晶的：[(尖顶左, 右, 有没有数字的红边)]，列号。条槽上方那几行伸出画面时返回 None。"""
        cfg = look.cfg
        top = look.over(cfg["freeze_above"])
        if top is None:
            return None
        tip = _inside(top, cfg["colors"]["ice_tip"]).mean(axis=0) >= cfg["freeze_rows"]
        look.cols("ice", 1.0)
        look.cols("ice_digit", 1.0)
        ice, digit = look._mask["ice"], look._mask["ice_digit"]
        narrow, wide = cfg["freeze_tip"]
        found = []
        for a, b in _runs(tip):
            area = float(look.rows * (b - a))
            if not narrow <= b - a <= wide or float(ice[a:b].sum()) / area < cfg["freeze_ice"]:
                continue
            if look.above(a, b, "ice_tint", cfg["freeze_above"]) < cfg["freeze_tint"]:
                continue
            found.append((a, b, float(digit[a:b].sum()) / area >= cfg["freeze_digit"]))
        return found

    def swirls(self, look, x):
        """x 处的游标两侧是不是都有青白的旋臂。"""
        near, far = look.cfg["freeze_swirl"]
        blue, green = look.cfg["freeze_lit"]
        mid = int(round(x)) - look.x0
        if mid - far < 0 or mid + far >= look.w:
            return False
        lit = (look.band[..., 0] >= blue) & (look.band[..., 1] >= green)
        return min(lit[:, mid - far:mid - near + 1].mean(), lit[:, mid + near:mid + far + 1].mean()) >= look.cfg["freeze_glow"]

    def digits(self, look):
        """哪些列的下半截有冰上数字的红边（「1」上头带一撇，只看下半截那一竖）。"""
        low = int(look.rows * 0.45)
        return _inside(tuple(c[low:] for c in look._hsv), look.cfg["colors"]["ice_digit"]).sum(axis=0) >= 2

    def at_spot(self, look):
        """记着的位置上现在是什么，只数颜色：one 只剩「1」的小冰晶（下半截里红边窄窄一竖，又有冰色）／zero 数字宽，像「0」／
        None 一点红边都没有，认不出。连同那一截在色区带里的列区间一起返回。"""
        cfg = look.cfg
        mid, r = int(round(self.spot)) - look.x0, cfg["freeze_last"]
        a, b = max(0, mid - r), min(look.w, mid + r + 1)
        if b <= a:
            return "zero", a, b
        cols = np.flatnonzero(self.digits(look)[a:b])
        if not len(cols):
            return None, a, b
        narrow, wide = cfg["freeze_one"]
        if self.done < cfg["freeze_taps"]:
            narrow = 1
        icy = float(look._mask["ice"][a:b].sum()) / float(look.rows * (b - a)) >= cfg["freeze_one_ice"]
        return ("one" if narrow <= int(cols[-1] - cols[0]) + 1 <= wide and icy else "zero"), a, b

    def fix(self, state, view):
        # 冰晶还认得到，别处却有一根在走的游标：已经解开了，这一帧不算冰冻，交还给主循环。几时算「在走」见 freeze_moved
        cfg = self.cfg
        before, self.other = self.other, view.cursor
        last, self.step = self.step, 0.0 if view.cursor is None or before is None else view.cursor - before
        if abs(self.step) > cfg["freeze_moved"]:
            sure = self.kind == "zero" or self.done >= cfg["freeze_taps"] > 0
            if self.under and abs(view.cursor - self.spot) <= cfg["freeze_near"]:
                sure = last = 0          # 贝壳底下，冰和数字的边也会被读成竖线：离冰这么近的不算走开
            if sure or (abs(last) > cfg["freeze_moved"] and last * self.step > 0):
                self.forget()            # 连位置一起忘掉：不然游标下回一停（打中后的停顿），又当它还冻着去补点
                return False
        # 冻住的游标在冰晶里、读不到。别处读到一根不动的「游标」不是它：真游标不在场，黄区边上那一列发白的高光会被顶上来
        # （2026-12-14 冰冻的样本里有二十来帧是这样），拿它修模型只会把模型带偏
        view.cursor, view.coarse = None, False
        self.wait_for = any(name in view.units for name in cfg["freeze_after"])

    def act(self, state, io):
        cfg = self.cfg
        if not cfg["freeze_taps"] or cfg["watch"]:
            return False
        now = io.now()
        fresh = self.seen is None or now - self.seen > cfg["freeze_forget"]
        self.seen, self.held = now, self.spot
        early = self.kind in ("swirl", "pale", "still")
        if fresh:                        # 新的一次冰冻：下数重新数。主循环刚出的那一击落在了冰上，算一下
            struck = self.hit is not None and now - self.hit[0] <= cfg["freeze_struck"]
            self.taps, self.ended = 0, False
            self.done, self.last = (1, self.hit[0]) if struck else (0, None)
            self.hit = None
            if not early:                # 头一眼就是大冰晶：这一帧先不点
                return {"n": 0, "pin": True}
        note = {"n": self.taps, "pin": True}
        if early:
            note["early"] = self.kind
        elif self.kind != "big":
            note["one" if self.kind == "one" else "gap"] = True
        if self.wait_for:
            note["hold"] = True
            return note
        gap = self.pace()
        if gap is None or (self.last is not None and now - self.last < gap):
            return note
        self.ended = self.ended or self.kind == "one" or (self.shrunk() and self.done >= cfg["freeze_taps"] - 1)
        self.last, _, ok = io.tap()
        self.taps += 1
        self.done += 1
        note.update(n=self.taps, at=self.last, ok=bool(ok))
        return note

    def shrunk(self):
        """冰晶变小了，只差最后一下：看到「1」，或者见过大冰晶之后认不出了（「1」刚画出来、还发白）。"""
        return self.kind == "one" or (self.kind == "gap" and not self.forming)

    def pace(self):
        """离上一下满多久可以点下一下；None 是不点。"""
        cfg = self.cfg
        if self.kind == "zero":          # 解开了
            return None
        if self.done >= cfg["freeze_max"]:
            return cfg["freeze_retry"]
        if self.under:                   # 贝壳底下看不出变没变小：照数点
            return cfg["freeze_gap"] if self.done < cfg["freeze_taps"] else cfg["freeze_wait"]
        if self.shrunk():
            return cfg["freeze_wait"] if self.ended else cfg["freeze_gap"]
        return cfg["freeze_gap"] if self.done < cfg["freeze_taps"] - 1 else cfg["freeze_wait"]      # 点到只差最后一下，等它变小


class Clones(Unit):
    """分身指针：条上多出三四根假游标，灰蓝、半透明，比真的快一成九，两个方向都有，一次 3 秒。真假看尖头（见 tip_rows）。
    假的连同光晕登记成挡住的列：底下的色区照样点得到，只是看不清。不登记的话，它压在黄区上会凑成「不明的列」、不许点——
    2026-12-28 银河水母在分身那几秒里打了 47 次蓝区，27 次是这么来的。认出这条鱼会这一招才看。"""

    name = "clones"
    expect = False
    true = None                          # 这一帧真游标在哪（整屏 x）；没有一根尖头够亮是 None

    def sense(self, look):
        cfg = look.cfg
        self.true = None
        tips = look.tips() if self.expect else []
        if len(tips) < 2:
            return None
        lit, halo = tips[0][1] >= cfg["tip_true"], cfg["cursor_halo"]
        mine = np.zeros(look.w, dtype=bool)
        if lit:
            x = tips[0][0]
            self.true = float(look.x0 + x)
            mine[max(0, x - 2):x + 3] = True             # 假的正好和它交错时，别把它也一起认领走
            look.hidden[max(0, x - halo):x + halo + 1] = True
        spans = []
        for x, _ in tips[1:] if lit else tips:
            a, b = max(0, x - halo), min(look.w, x + halo + 1)
            look.hidden[a:b] = True
            look.claimed[a:b] |= ~mine[a:b]
            spans.append((look.x0 + a, look.x0 + b))
        return spans

    def fix(self, state, view):
        if self.true is not None and (view.cursor is None or abs(view.cursor - self.true) > 3.0):
            view.cursor, view.coarse = self.true, False


class Wave(Unit):
    """毒海浪：条上一团紫色、带白浪尖的浪，盖 3 秒自己没，不扣时间。点在它上面，它当场消失，但不出字、不掉血，倒计时少 3 秒
    （2026-12-28 安卓 3 次；游戏的表里写的也是扣 3 秒）：那一段不许点。认出这条鱼会这一招才看。"""

    name = "wave"
    expect = False
    tip = None                           # 尖头够亮的那根游标在哪：游标走到浪里，条里认不出它，尖头还露在上面
    spot = None                          # 这一团浪认到过的最宽的一段 (左, 右, 几时)：它不挪窝，压在蓝区上的那半截常常认不全

    def reset(self):
        self.spot = None

    def sense(self, look):
        cfg = look.cfg
        self.tip = None
        if not self.expect:
            return None
        if look.tips() and look.tips()[0][1] >= cfg["tip_true"]:
            self.tip = float(look.x0 + look.tips()[0][0])
        found = [r for r in _merged(look.cols("wave", cfg["wave_rows"]), np.zeros(look.w, dtype=bool), cfg["wave_gap"]) if r[1] - r[0] >= cfg["wave_min"]]
        if not found:
            return None
        a, b = max(found, key=lambda r: r[1] - r[0])
        if look.at is not None:
            if self.spot and look.at - self.spot[2] <= 0.3 and a < self.spot[1] and b > self.spot[0]:
                a, b = min(a, self.spot[0]), max(b, self.spot[1])
            self.spot = (a, b, look.at)
        look.hidden[a:b] = look.claimed[a:b] = True
        look.fringe[max(0, a - cfg["wave_pad"]):b + cfg["wave_pad"]] = True
        return [(look.x0 + a, look.x0 + b)]

    def fix(self, state, view):
        if view.cursor is None and self.tip is not None:
            view.cursor, view.coarse = self.tip, False

    def rule(self, state, limits):
        limits.blocked.extend(state)


class Hold(Unit):
    """绿区：两块亮绿。在场时返回左、右两块的列区间；按住、松开由主循环做（见 hold_try）。开着 hold_try 才看；没认出是什么鱼时也看——
    开局头一回合就可能是它，那会儿鱼还没认出来（512 段录像 24.9 万帧，不会这一招的鱼一帧都没误认）。"""

    name = "hold"

    def sense(self, look):
        cfg = look.cfg
        if not cfg["hold_try"]:
            return None
        span, bridge, line = cfg["turn"][1] - cfg["turn"][0], look.hidden.copy(), look.main_line()
        if look.ball:                        # 球底下是什么说不准，不拿它接：两块会隔着球连成一长条
            bridge[look.ball[0]:look.ball[1]] = False
        if line is not None:                 # 游标压着的那几列：两边都是亮绿就接起来
            x = int(round(line - look.x0))
            bridge[max(0, x - 2 * cfg["cursor_halo"]):x + 2 * cfg["cursor_halo"] + 1] = True
        (low, high), (near, far) = ([v * span for v in cfg[name]] for name in ("hold_wide", "hold_apart"))
        lit = [r for r in _merged(look.cols("hold", cfg["solid_rows"]), bridge, cfg["zone_gap"]) if low <= r[1] - r[0] <= high]
        pairs = [(a, b) for i, a in enumerate(lit) for b in lit[i + 1:] if near <= (sum(b) - sum(a)) / 2.0 <= far]
        if not pairs and look.ball:
            pairs = self.beneath(look, int(round((low + high) / 2.0)), int(round((near + far) / 2.0)), line)
        if not pairs:
            return None
        a, b = max(pairs, key=lambda two: sum(r[1] - r[0] for r in two))
        look.claimed[a[0]:b[1]] |= ~look.cols("cursor", cfg["cursor_rows"])[a[0]:b[1]]      # 游标走在里面时照样要读得到
        look.hidden[max(0, a[0] - cfg["zone_gap"]):b[1] + cfg["zone_gap"]] = True      # 蓝区钻在它底下：挨着它的那条边是被切出来的，不能拿来量蓝区多宽
        return [(look.x0 + a[0], look.x0 + a[1]), (look.x0 + b[0], look.x0 + b[1])]

    @staticmethod
    def beneath(look, wide, apart, line):
        """泡泡球盖住了绿区的一截、凑不齐两块时：两块各宽 wide、左沿相距 apart，挪到露着的列都对得上的地方。对不上、或者不止一处对得上（另一块正被游标压着），是空的。"""
        lit, seen, cols = look.cols("hold", look.cfg["solid_rows"]), ~look.hidden, np.arange(look.w)
        if line is not None:
            seen &= np.abs(cols - (line - look.x0)) > 2 * look.cfg["cursor_halo"]
        fits = []
        for a, b in _runs(lit & seen):
            for start in (a, b - wide, a - apart, b - wide - apart) if b - a >= 6 else ():
                body = (cols >= start) & (cols < start + apart + wide) & ((cols - start) % apart < wide)
                core = body & ((cols - start) % apart >= 3) & ((cols - start) % apart < wide - 3)
                good, bad = int((lit & seen & body).sum()), int((lit & seen & ~body).sum() + (~lit & seen & core).sum())
                if good >= 0.5 * wide and bad <= 6:
                    fits.append((good - bad, start))
        if not fits or max(f[1] for f in fits) - min(f[1] for f in fits) > 10:
            return []
        start = max(fits)[1]
        return [((start, start + wide), (start + apart, start + apart + wide))]

    def rule(self, state, limits):
        limits.blocked.append((state[0][0], state[1][1]))


class Wall(Unit):
    """反弹壁（见 wall_rows）。它压在蓝区、黄区上时白得够当游标，又比游标宽，不认领走就会被读成一根不动的游标——2026-12-30 安卓深渊巨口 17 条，
    七千两百帧里九百多帧是这样读错的，整回合不出手，或者照着它瞄。色区照样在它底下，只是看不清：登记成挡住的列，不算禁点。折返由运动模型算（见 Round.meet）。
    冒头和缩没的那零点几秒也得认：长到九成高时照样会被读成游标，又把蓝区切成两截、下一帧接回去，看着像换了回合——2026-12-31 PC 一轮 13 次真点空，8 次是这么来的。"""

    name = "wall"
    spot = None                          # 最近一次认到的那一道：(左列, 右列, 几时)
    size = None                          # 它多大：(正中在第几列, 几时, 几成高, 是不是在缩)

    def reset(self):
        self.spot = self.size = None

    @staticmethod
    def plain(box, cfg):
        """这一段是不是墙那样的：不是纯白，上下一个颜色（见 wall_pure）。冰晶、点在贝壳上闪的那道白线都是纯白。"""
        return float((box.min(axis=2) >= 246).mean()) <= cfg["wall_pure"] and float(box.astype(np.float32).std(axis=0).mean()) <= cfg["wall_even"]

    def part(self, look, left, right):
        """没长满的、在缩的墙：(正中在第几列, 几成高)；没有是 None。样子见 wall_bud：上下居中，几成高就几成宽，两头外面大半不是它的颜色（色区最底下两行也发白），旁边没有海草。"""
        cfg, rows, mid = look.cfg, look.rows, look.rows // 2
        lit = _inside(look._hsv, cfg["colors"]["wall"]) & ~look.claimed
        for a, b in _runs(lit[mid - 2:mid + 2].all(axis=0)):
            off = np.flatnonzero(lit[:, a:b].mean(axis=1) < 0.7)
            top, end = max(off[off < mid], default=-1) + 1, min(off[off >= mid], default=rows)
            tall = (end - top) / rows
            if (left < a and b <= right and tall >= cfg["wall_bud"] and abs(top + end - rows) <= 3 and abs(b - a - cfg["wall_full"] * (right - left) * tall) <= 1.7
                    and np.concatenate((lit[:max(0, top - 1), a:b], lit[end + 1:, a:b])).sum() <= 0.3 * (rows - end + top) * (b - a) and self.plain(look.band[top + 1:end - 1, a:b], cfg)):
                x, near = (a + b - 1) / 2.0, cfg["bubble_reach"] * (right - left)
                look.cols("leaf", 1.0)
                if look._mask["leaf"][max(0, int(x - near)):int(x + near) + 1].mean() < cfg["wall_leaf"] * rows:
                    return x, tall
        return None

    def sense(self, look):
        cfg = look.cfg
        low, high = (v * (cfg["turn"][1] - cfg["turn"][0]) for v in cfg["wall_wide"])
        left, right = cfg["turn"][0] - look.x0, cfg["turn"][1] - look.x0
        found = [r for r in _runs(look.cols("wall", cfg["wall_rows"])) if low <= r[1] - r[0] <= high and left < r[0] and r[1] <= right and self.plain(look.band[:, r[0]:r[1]], cfg)]
        near = [x for x, lit in look.tips() if lit >= cfg["tip_true"]]
        part, fading = None if found else self.part(look, left, right), False
        if found:
            a, b = min(found, key=lambda r: abs(r[0] - self.spot[0])) if self.spot else max(found, key=lambda r: r[1] - r[0])
            self.spot, self.size = (a, b, look.at), ((a + b - 1) / 2.0, look.at, 1.0, False)
        elif part:
            (x, tall), was = part, self.size
            if was and None not in (look.at, was[1]) and abs(x - was[0]) <= 3.0 and look.at - was[1] <= 0.5:       # 比刚才矮了，或者隔了这么久还没长满：在缩
                fading = was[3] or tall < was[2] - 0.03 or look.at - was[1] > 0.15
            wide = int(round(cfg["wall_full"] * (right - left)))
            a = int(round(x - (wide - 1) / 2.0))
            b = a + wide
            self.spot, self.size = None if fading else (a, b, look.at), (x, look.at, tall, fading)
        elif self.spot and None not in (look.at, self.spot[2]) and look.at - self.spot[2] <= (cfg["wall_keep"] if any(self.spot[0] - 6 <= x <= self.spot[1] + 6 for x in near) else 0.06):
            a, b, _ = self.spot          # 游标正贴着它，或者偶尔有一帧没认全
        else:
            self.spot = None
            return None
        mine = np.zeros(look.w, dtype=bool)
        for x in near:                   # 游标和它叠在一起时，看条上方的尖头认游标
            mine[max(0, x - 2):x + 3] = True
        a, b = max(0, a - 1), min(look.w, b + 1)                   # 两边各有一列半明半暗的
        look.hidden[a:b] = True
        look.claimed[a:b] |= ~mine[a:b]
        return None if fading else [(look.x0 + a + 1, look.x0 + b - 1)]


class Bubble(Unit):
    """泡泡球（见 bubble_plan）：它盖住的列看不见色区和游标，判定范围以内不许点。顺路点破它由主循环做（Operator.pop_plan）。认出这条鱼会这一招才看。"""

    name = "bubble"
    expect = False
    start = None                         # 第一回合游标几时出发（主循环填）；不知道是 None
    spot = None                          # 看见的这一个：[球心在第几列, 头一眼几时, 最近一眼几时, 位置没变地认到几次]
    shot = None                          # 最近一下点击：(几时, 瞄的哪一列)
    reach = 30.0                         # 判定的半径（像素）
    x0 = 0
    plan = (2.0, 5.0)
    grow = 0.62                          # 冒出来几秒以内还在长（见 bubble_young）

    def reset(self):
        self.spot = self.shot = self.start = None

    def struck(self, t, x, aim):
        self.shot = (t, aim - self.x0)

    def born(self):
        """看见的这一个几时冒出来的。不知道第一回合几时开始的，照头一眼往前推。"""
        return self.spot[1] - 0.3 if self.start is None else self.due(self.spot[2]) - self.plan[1]

    def hit(self):
        """看见的这一个有没有被点过：那一下落在它的判定范围里——瞄别处、它正好冒出来的也算。"""
        return self.shot is not None and self.shot[0] > self.born() - 0.15 and abs(self.shot[1] - self.spot[0]) <= self.reach

    def young(self, t):
        """t 那一刻点在它上面，是不是还没长成：算破了，要等长成才散。"""
        return self.spot is not None and t < self.born() + self.grow

    def due(self, t):
        """这一个几时到点。不知道第一回合几时开始的，照头一眼算（冒出来到认得出，要零点三到零点七秒）。"""
        rest, last = self.plan
        if self.start is None:
            return self.spot[1] + last - 0.7
        return self.start + (np.floor((t - self.start - rest) / (rest + last)) + 1.0) * (rest + last)

    def sense(self, look):
        cfg = look.cfg
        if not self.expect or look.at is None:
            return None
        span, self.plan, self.grow, self.x0 = cfg["turn"][1] - cfg["turn"][0], cfg["bubble_plan"], cfg["bubble_young"], look.x0
        self.reach = cfg["bubble_reach"] * span
        if self.start is not None and (look.at - self.start) % sum(self.plan) < self.plan[0]:
            self.spot = None             # 上一个到点了，下一个还没来：正在散掉的不算
            return None
        low, high = (v * span for v in cfg["bubble_leaf"])
        few, many = cfg["bubble_rows"]
        found = [(a + b - 1) / 2.0 - cfg["bubble_off"] * span for a, b in _runs(look.cols("leaf", few) & ~look.cols("leaf", many)) if low <= b - a <= high]
        if found and self.spot and abs(found[-1] - self.spot[0]) <= 2.0:
            self.spot[2:] = [look.at, self.spot[3] + 1]
        elif found:                      # 刚冒出来时比长成的大一圈，读出来偏右几个像素：一变就换新的，次数重新数
            same = self.spot and abs(found[-1] - self.spot[0]) <= self.reach
            self.spot = [found[-1], self.spot[1] if same else look.at, look.at, 1]
        elif self.spot and look.at - self.spot[2] > (0.0 if self.hit() else 0.15):         # 断一两帧还当它在；点过了的，看不见就是破了
            self.spot = None
        if self.spot is None:
            return None
        wide, half = 1.15 * self.reach, cfg["bubble_wide"] * span
        look.ball = (max(0, int(round(self.spot[0] - wide))), min(look.w, int(round(self.spot[0] + wide)) + 1))
        look.hidden[look.ball[0]:look.ball[1]] = True       # 球外面还有一圈暗边，挨着它的黄区少认六七列
        a, b = max(0, int(round(self.spot[0] - half))), min(look.w, int(round(self.spot[0] + half)) + 1)
        look.claimed[a:b] = True
        return [(look.x0 + a, look.x0 + b)]

    def rule(self, state, limits):
        mid = self.x0 + self.spot[0]
        limits.blocked.append((mid - self.reach, mid + self.reach))

    def target(self, t):
        """能点的球：(球心——整屏 x, 几时到点)；没有、还没看准、点过了正等它散是 None。"""
        if not self.spot or self.spot[3] < 2 or self.hit() and t < max(self.born() + 1.0, self.shot[0] + 0.5):
            return None
        return self.x0 + self.spot[0], self.due(t)


UNITS = (Ink, Lock, Shell, Freeze, Teeth, Tornado, Clones, Wave, Bubble, Hold, Wall)        # 泡泡球在绿区前面：绿区要知道哪几列被球盖着


def read_frame(frame, cfg, units=(), hold=None, need_ring=False, at=None):
    """认一帧：圆圈、判定字、色区带，再让各技能单元认自己的东西。hold 见 read_text。
    need_ring：圆圈不在就不让技能单元认——判定条还没出来时，水面的浪花会被认成贝壳（12-10 白天烟波湖每条鱼开头都有）。"""
    look = Look(frame, cfg)
    look.at = at                                         # 这一帧的时刻：要跨帧记事的单元（冰冻）按它算过了多久
    view = View()
    view.ring_share = ring_share(frame, cfg)
    view.ring = view.ring_share >= cfg["ring_share"]
    view.text, view.text_share = read_text(look, hold)
    view.badge = look.badge
    if not look.ok:
        return view
    if need_ring and not view.ring:
        units = ()
    for unit in units:
        state = unit.sense(look)
        if state is not None:
            view.units[unit.name] = state
    _read_band(look, view)
    for unit in units:
        if unit.name in view.units and unit.fix(view.units[unit.name], view) is False:
            del view.units[unit.name]
    return view


def _read_band(look, view):
    cfg, x0, w = look.cfg, look.x0, look.w
    blue = look.cols("blue", cfg["zone_rows"])
    yellow = look.cols("yellow", cfg["solid_rows"])
    if look.inked is not None:
        # 墨只挡视线、不挡点击。黄区被墨团的毛边啃掉一部分时，那几列黄的行不够整列，剩下的行是墨的暗色：
        # 挨着墨团的这种列照样算黄区（它靠墨的那一头落在挡住的列旁边，不会被当成看得清的边）
        look.cols("ink_dim", 1.0)
        part = look._mask["yellow"]
        eaten = (part >= max(1, int(round(look.rows * cfg["ink_eaten"])))) &                 (part + look._mask["ink_dim"] >= max(1, int(round(look.rows * cfg["solid_rows"]))))
        yellow = yellow | (eaten & look.inked)
    hidden = look.hidden.copy()
    lo, hi = cfg["cursor_width"]
    found = look.lines()
    if not found or cfg["gleam_edge"] is not None and all(_beside(r, _runs(yellow), cfg["gleam_edge"]) for r in found):
        # 白的没有，或者只有黄区边上那道反光（黄区贴着蓝区时，中间那道缝也是白的）：条槽边框变红、麻痹的时候，游标是一根红色细线。
        # 只在折返范围里找——边框两头的竖边也是通高的红。麻痹时读成那道缝、一停就是半秒：2026-12-29 安卓一轮 4 次
        red = look.cols("cursor_red", cfg["cursor_rows"]) & ~look.claimed
        left, right = cfg["turn"][0] - x0 - 4, cfg["turn"][1] - x0 + 4
        found = [r for r in _runs(red) if lo <= r[1] - r[0] <= hi and r[0] >= left and r[1] <= right] or found
    near = np.zeros(w, dtype=bool)                   # 游标和它的光晕
    for a, b in found:
        near[max(0, a - cfg["cursor_halo"]):b + cfg["cursor_halo"]] = True
    view.cursors = [x0 + (a + b - 1) / 2.0 for a, b in found]
    if found:
        a, b = max(found, key=lambda r: r[1] - r[0])
        view.cursor = x0 + (a + b - 1) / 2.0
    if look.through and look.main_line() == max(look.through)[1]:         # 露着的没有（或只是黄区边的反光），贝壳底下有：位置差一两个像素，按估的用
        view.cursor, view.coarse = max(look.through)[1], True
    hidden |= near

    def clear(a, b, also=None):
        """区间两头各自看不看得清：不在条槽边上，旁边没有挡着的东西。"""
        block = hidden | look.fringe if also is None else hidden | look.fringe | also
        return (a > 0 and not block[max(0, a - 2):a + 2].any(), b < w and not block[max(0, b - 2):b + 2].any())

    yel = _zone(yellow, hidden, cfg["zone_gap"], cfg["yellow_min"] or cfg["zone_min"])
    if yel and not _crisp(look, yel, hidden | look.fringe):        # 特效也会有一片黄，但边缘是糊的
        yel = None
    yel_cols = np.zeros(w, dtype=bool)
    yel_near = np.zeros(w, dtype=bool)               # 黄区连同它两头的几列过渡色
    yel_wide = np.zeros(w, dtype=bool)               # 黄区连同两头更宽的一圈：蓝区的边落在这里面，多半是钻到黄区底下了
    if yel:
        yel_cols[yel[0]:yel[1]] = True
        yel_near[max(0, yel[0] - cfg["zone_gap"]):yel[1] + cfg["zone_gap"]] = True
        yel_wide[max(0, yel[0] - cfg["edge_yellow"] + 2):yel[1] + cfg["edge_yellow"] - 2] = True
        view.yellow = (x0 + yel[0], x0 + yel[1])
        view.yellow_edges = clear(*yel)
    blu = _zone(blue, hidden | yel_near, cfg["zone_gap"], cfg["zone_min"])
    if blu:
        view.blue = (x0 + blu[0], x0 + blu[1])
        # 黄区画在蓝区上面：蓝区的边收到黄区底下就看不见了，读数会停在黄区边上（差两三列），其实它还在往里走
        view.blue_clear = clear(blu[0], blu[1], yel_wide)
    if look.stained:
        view.yellow_edges, view.blue_clear = _unstained(look, blue | yel_cols | hidden | look.claimed, ((yel, view.yellow_edges, blue), (blu, view.blue_clear, None)))
    view.yellow_clear = all(view.yellow_edges)

    known = blue | yel_cols | near | hidden | look.claimed
    if blu:
        known[blu[0]:blu[1]] = True
    odd = _odd_columns(look, known)
    view.unknown = look.spans(odd, cfg["unknown_min"])
    if view.unknown:                                 # 不明的东西（龙卷图标之类）压在色区边上：这条边读到的不一定是真的边
        beside = np.zeros(w, dtype=bool)
        for a, b in view.unknown:
            beside[max(0, a - x0 - 3):b - x0 + 3] = True

        def touched(edge):
            return bool(beside[max(0, edge - 1):edge + 1].any())

        if yel and (touched(yel[0]) or touched(yel[1])):
            view.yellow_edges = (view.yellow_edges[0] and not touched(yel[0]), view.yellow_edges[1] and not touched(yel[1]))
            view.yellow_clear = False
        if blu:
            view.blue_clear = (view.blue_clear[0] and not touched(blu[0]), view.blue_clear[1] and not touched(blu[1]))


def _unstained(look, known, zones):
    """墨在场（或刚散掉）时，再核一遍色区的边是不是真的：边外面五到八列得是条槽的底色（见 ink_stain）。
    zones：[(列区间, 两头原来算不算看得清, 外面是这些列也行——黄区常挨着蓝区)]，返回两头各自还算不算。"""
    foul = look.off_ground(known, look.cfg["ink_stain"])
    out = []
    for zone, clear, fine in zones:
        if zone and any(clear):
            bad = np.ones(look.w, dtype=bool) if foul is None else foul if fine is None else foul & ~fine
            clear = (clear[0] and not bad[max(0, zone[0] - 8):max(0, zone[0] - 4)].any(), clear[1] and not bad[zone[1] + 4:zone[1] + 8].any())
        out.append(clear)
    return out


def _beside(line, zones, edge):
    """这根竖线是不是贴着黄区的边（离哪一头不到 edge 列）。"""
    x = (line[0] + line[1] - 1) / 2.0
    return any(min(abs(x - lo), abs(x - hi)) <= edge for lo, hi in zones)


def _crisp(look, zone, hidden):
    """黄区的两头是不是齐的：边缘外两列就不再是黄。"""
    faint = look.cols("yellow", 0.25)
    a, b = zone
    left_ok = a - 3 < 0 or hidden[a - 3:a].any() or not faint[a - 3]
    right_ok = b + 2 >= look.w or hidden[b:b + 3].any() or not faint[b + 2]
    return left_ok and right_ok


def _odd_columns(look, known):
    """既不是认得的东西、颜色又明显不是条槽底色的列。"""
    far = look.off_ground(known, look.cfg["unknown_dist"])
    return np.zeros(look.w, dtype=bool) if far is None else far & ~known


def _fold(s, span):
    """沿路走了 s，折返后落在 [0, span] 的哪儿。"""
    m = np.mod(s, 2 * span)
    return np.where(m <= span, m, 2 * span - m)


def _line(points):
    """最小二乘直线：返回 (斜率, 时刻均值, 位置均值, Σ(t-均值)²)。"""
    t = np.array([p[0] for p in points])
    x = np.array([p[1] for p in points])
    tm, xm = t.mean(), x.mean()
    spread = float(((t - tm) ** 2).sum())
    return float(((t - tm) * (x - xm)).sum() / spread), float(tm), float(xm), spread


def _covers(view):
    """这一帧盖在条上的东西都占着哪几段（整屏 x）。"""
    return [span for name in ("ink", "shell", "teeth", "freeze", "tornado", "clones", "wave", "wall", "bubble") for span in view.units.get(name, [])] + list(view.unknown)


def _rest(span, others, pad):
    """区间 span 去掉 others（每个两头各放宽 pad）之后还剩多长。"""
    parts = [span]
    for a, b in others:
        parts = [(lo, hi) for p, q in parts for lo, hi in ((p, min(q, a - pad)), (max(p, b + pad), q)) if hi > lo]
    return sum(hi - lo for lo, hi in parts)


class Tempo:
    """会让游标变速的技能（龙卷、麻痹）几时来、几时走、变成几倍快。它照鱼表写的「歇几秒、持续几秒」周而复始，从第一回合游标出发那一刻算起，
    和打没打中、停不停顿、游戏跑不跑得满都没关系（2026-12-29 安卓跑到七八成时，1857 帧里 99.5% 照真实时间对得上）。这里给出一个折算的时钟：游标变慢时它也走得慢，所以游标在它上面一直是匀速的，变速前后的读数能接起来用。
    2026-12-28 安卓：雷鳗鱼 39 次点空，25 次是出手到落点之间、或刚恢复那会儿正赶上变速；照表折算后，变速前后 0.1 秒的预测和平时一样准。"""

    def __init__(self, origin, plan, wait=1.0 / 60.0, until=90.0):
        rest, last, self.factor = plan
        self.origin, self.plan = origin, plan
        t, self.t, self.c = origin + rest + wait - 0.006, [origin - 1e3], [origin - 1e3]      # wait：每一段多等多久（见 tempo_wait）；倒推的起点比真的晚 6 毫秒，两端一样
        while t < origin + until:
            for upto, fast in ((t, 1.0), (t + last + wait, self.factor)):
                self.c.append(self.c[-1] + (upto - self.t[-1]) * fast)
                self.t.append(upto)
            t += rest + last + 2 * wait
        self.t, self.c = np.array(self.t + [self.t[-1] + 1e3]), np.array(self.c + [self.c[-1] + 1e3])

    def at(self, t):
        """时刻 → 折算的时钟。"""
        return np.interp(t, self.t, self.c)

    def back(self, c):
        """折算的时钟 → 时刻。"""
        return np.interp(c, self.c, self.t)

    def speed(self, t):
        """这一刻是平常的几倍快。"""
        return np.where(np.searchsorted(self.t, t, side="right") % 2 == 0, self.factor, 1.0)

    def turns(self, since, ts):
        """从 since 到 ts 要变几次速。"""
        return np.searchsorted(self.t, ts) - np.searchsorted(self.t, since)


class Beat:
    """时刻表每一段要多等几毫秒（见 tempo_wait），边打边对：手里十八张表，只差这一样（0 到 34 毫秒），看游标在前后两眼之间走了多远，
    哪张算出来的对得上就用哪张。平时各张算得一样，只有变速前后那一小段分得出高下。一次任务一份，跨鱼记着。"""

    STEPS = np.arange(0, 36, 2) / 1000.0

    def __init__(self, cfg):
        self.wait = float(cfg["tempo_wait"])
        self.cost = 1500.0 * np.abs(self.STEPS - self.wait)      # 各张累计差多少像素。先偏向起步值：离它 1 毫秒垫 1.5
        self.tables, self.trail = None, []
        self.flat = self.fits = 0.0      # 这条鱼：当它一直匀速、照现在这张表，各自累计差多少像素

    def start(self, tempo):
        """换了一条鱼；没有时刻表的给 None。以前的账打八折：中途改了帧率也跟得过来。"""
        self.tables = None if tempo is None else [Tempo(tempo.origin, tempo.plan, wait) for wait in self.STEPS]
        self.cost, self.trail = 0.8 * self.cost, []
        self.flat = self.fits = 0.0

    def cut(self):
        """游标停了、没读到、换了回合：前后的读数不能放在一起比。"""
        self.trail = []

    def add(self, t, x, v):
        """又看到一眼游标（整屏 x）；v 是它平常多快。返回要不要换一张表。"""
        if self.trail:
            (since, was), step = self.trail[-1], x - self.trail[-1][1]
            turned = len(self.trail) > 1 and step * (was - self.trail[-2][1]) < 0
            if t - since > 0.1 or turned or abs(step) < 0.25 * v * (t - since):       # 断档、折返、停着
                self.trail = []
        self.trail = [one for one in self.trail if t - one[0] <= 0.15] + [(t, x)]
        since, was = self.trail[0]
        if self.tables is None or t - since < 0.04:
            return False
        ran = abs(x - was)
        off = np.minimum(np.abs(ran - np.array([v * (table.at(t) - table.at(since)) for table in self.tables])), 6.0)
        self.cost += off
        mine, best = int(np.argmin(np.abs(self.STEPS - self.wait))), int(np.argmin(self.cost))
        self.flat += min(abs(ran - v * (t - since)), 6.0)
        self.fits += float(off[mine])
        if self.cost[mine] - self.cost[best] < 12.0:             # 差得不够多就不换。一次变速错开 15 毫秒，大约攒得出 20
            return False
        self.wait = float(self.STEPS[best])
        return True

    def holds(self):
        """照表算比当它匀速准得多：表是对的，读数对不上是别的缘故（墨、牙口、旋涡把游标读歪了）。
        照表算也差不到零：60 帧的机器上游标一跳四五个像素，对的表多半是匀速的 0.5–0.8 倍（144 帧 0.1–0.55）；雷鳗鱼配一张错的表，最低 0.89
        （2027-01-01，PC、安卓五轮 92 条）。原来要不到一半才留，PC 60 帧的弗拉维亚两条误停了一条。"""
        return self.flat - self.fits > 40.0 and self.fits < 0.75 * self.flat


class Delay:
    """画面滞后与点击生效延迟之和。只在一次任务里沿用，每次命中自测一次。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.samples = []
        self.grab = 0.1                  # 近来取一帧要多久，起步值按它估

    def add(self, value):
        lo, hi = self.cfg["delay_range"]
        if lo <= value <= hi:
            self.samples = (self.samples + [value])[-self.cfg["delay_keep"]:]

    def value(self):
        if self.samples:
            return float(np.median(self.samples))
        if self.cfg["delay_start"] is not None:
            return float(self.cfg["delay_start"])
        return 0.5 * self.grab + self.cfg["tap_lag"]

    def spread(self):
        """delay 的抖动：样本偏离中位数的典型幅度。样本不到 3 个时按取帧耗时的三成——
        画面可能是取帧途中任何一刻的，均匀分布的标准差约是全长的三成。"""
        if len(self.samples) < self.cfg["delay_warm"]:
            return 0.3 * self.grab
        s = np.array(self.samples)
        return max(0.005, 1.4826 * float(np.median(np.abs(s - np.median(s)))))


class Carry:
    """上一个量到的值：新回合头一帧、或者被挡住量不出来时沿用。只在一次任务里有效。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.speed = None
        self.speeds = []                 # 近几回合各自量到的速度
        self.fish = []                   # 这条鱼各回合自己量到的 (速度, 它的误差)，没和别的回合合并过的；换了鱼清空
        self.known = None                # 按鱼表这条鱼的游标多快：(px/s, 可能差多少)；不知道是 None
        self.sure = False                # known 是认出了哪条鱼才写的（不是照这片海域的普通鱼猜的）
        self.regular = False             # 认出了、又不会隐形和冰冻：每回合几时开始说得准，看不清的就照起点推
        self.paces = []                  # 近几个回合游戏实际跑得有多快：量到的速度 ÷ 鱼表的。平时是 1，机器忙的时候小一些
        self.crawled = False             # 上一回合慢得离谱（见 keep）
        self.ratio = None                # 游标每走 1 px 蓝区收窄几 px：拿蓝区当钟用（见 blue_clock）；这条鱼用不上是 None
        self.pairs = []                  # 这条鱼看得见游标、蓝区两头又都清楚的那些帧：(蓝区多宽, 游标走过的路程)
        self.shrink = None               # 上一个量到的每边收缩速度
        self.widths = []                 # 这条鱼各回合量到的「回合开始时蓝区多宽」（同一条鱼每回合一样）
        self.yellows = []                # 这条鱼两头都看得清时读到的黄区宽度（同一条鱼各回合差不到 1 px，位置每回合换）
        self.noise = cfg["cursor_noise"]
        self.reach = 0.3                 # 出手那一刻要往后推多久（delay 加取一帧的时间），由主循环每帧更新
        self.miss = cfg["cursor_noise"]  # 实测：往后推 reach 这么久的预测，到时候和看到的位置差多少像素

    def keep(self, rnd):
        if rnd.measured:
            self.speed = rnd.v
            self.speeds = (self.speeds + [rnd.v])[-5:]
        raw = rnd.walked() if rnd.steady else rnd.raw
        if raw and rnd.steady and self.sure:
            # 离鱼表的差得离谱：多半是游标中途被什么东西停住过，不是游戏快慢，不要。连着两回合都这么慢的，才是机器真这么忙
            # （2026-12-29 安卓有十来条鱼游戏只跑到五成，读数全被扔掉，还当它跑八成）
            ratio, before = raw[0] / self.known[0], self.crawled
            self.crawled = ratio <= 0.6 * self.pace()
            if ratio >= 1.4 or self.crawled and not (before and ratio > 0.25):
                raw = None
        if raw:
            if rnd.steady or self.agrees(*raw):
                self.fish = (self.fish + [raw])[-12:]
            elif not self.sure:          # 这一回合量到的和前几回合对不上（变速了）：前面的作废，从这一回合重新攒。知道该多快的不用
                self.fish = [raw]
            if rnd.steady and self.sure and raw[1] < 0.1 * self.known[0]:
                self.paces = (self.paces + [raw[0] / self.known[0]])[-6:]
        rate = rnd.rate()
        if rate is not None and rate > 1.0:
            self.shrink = rate

    def prior(self):
        """量这一回合之前就知道的速度、有多大把握（px/s）：这条鱼前几个回合量到的，连同鱼表里写的，按各自的把握合起来。都没有就是 None。"""
        drift = self.drift()
        more = drift ** 2 - self.cfg["speed_drift"] ** 2         # 回合之间差得比平时多的那一份：哪个回合量得再准，也只说明那个回合
        seen = [(v, err ** 2 + more) for v, err in self.fish]
        if self.known:
            seen.append((self.known[0] * self.pace(), max(self.known[1], drift) ** 2))
        if not seen:
            return None
        v = np.array([one[0] for one in seen])
        w = np.array([1.0 / one[1] for one in seen])
        return float((v * w).sum() / w.sum()), float(np.hypot(1.0 / np.sqrt(w.sum()), drift))

    def drift(self):
        """同一条鱼，回合之间速度本来会差多少（px/s）：平时就是 speed_drift；游戏一会儿快一会儿慢的时候，按近几回合实际差多少算。
        取平均、不取中位：机器刚开始忙，头一个慢的回合就要看得出来。"""
        least = self.cfg["speed_drift"]
        if self.known is None or len(self.paces) < 3:
            return least
        paces = np.array(self.paces)
        return max(least, 1.25 * float(np.mean(np.abs(paces - np.median(paces)))) * self.known[0])

    def pace(self):
        """这次任务里游戏跑得有多快（1 是正常）。"""
        return float(np.median(self.paces)) if self.paces else 1.0

    def agrees(self, v, v_err):
        """本回合量到的速度和前几回合的对不对得上（差在 speed_gate 倍把握以内）；前面还没有就算对得上。"""
        prior = self.prior()
        return prior is None or abs(v - prior[0]) <= self.cfg["speed_gate"] * np.hypot(v_err, prior[1])

    def width0(self):
        return float(np.median(self.widths)) if self.widths else None

    def brim(self):
        """游标在最左端时这条鱼的蓝区该有多宽（见 blue_clock）；看得还不够、或各帧对不拢（认错了鱼）是 None。"""
        if self.ratio is None or len(self.pairs) < 8:
            return None
        brims = np.array([wide + self.ratio * path for wide, path in self.pairs])
        mid = float(np.median(brims))
        return mid if float(np.median(np.abs(brims - mid))) <= 1.5 else None

    def yellow0(self):
        """这条鱼的黄区多宽；还没完整看到过就是 None。"""
        return float(np.median(self.yellows)) if self.yellows else None

    def speed_err(self):
        if len(self.speeds) >= 2:
            return max(self.cfg["pixel_err"], float(np.max(np.abs(np.diff(self.speeds)))))
        return self.cfg["carry_err"] * (self.speed or 0.0)

    def learn(self, residual):
        """拿「这一帧离预测差多少」更新单帧位置的不确定量。"""
        self.noise = max(1.0, 0.8 * self.noise + 0.2 * abs(residual) * 1.25)

    def check(self, error):
        """拿「reach 秒前的预测」和现在看到的位置比，更新预测偏差的典型值。"""
        self.miss = max(1.0, 0.9 * self.miss + 0.1 * abs(error) * 1.25)


@dataclass
class Choice:
    """一次选择：留痕里要能看出为什么这样选。"""

    zone: str | None = None              # 'blue' / 'yellow' / None（不点）
    t: float | None = None               # 选中的落点时刻
    x: float | None = None               # 那一刻游标的预测位置
    why: str = "none"                    # none / only_blue / only_yellow / yellow_first / worth / not_worth / no_model
    t_blue: float | None = None
    t_yellow: float | None = None
    miss_blue: str | None = None         # 够不着的原因：off / no_reach / no_margin / blocked
    miss_yellow: str | None = None
    margin_blue: float | None = None
    margin_yellow: float | None = None
    width_blue: float | None = None
    width_yellow: float | None = None
    cycle: float = 0.0
    k: float = 0.0
    left: float | None = None            # 本回合还剩多久
    cold: bool = False                   # delay 还没实测够，按冷启动选的
    margin_x: float = 0.0                # 这次用的余量倍数
    margin_y: float = 0.0                # 黄区用的余量倍数
    backed: bool = False                 # 黄区这一击靠的是「偏出去也还在蓝区里」：黄区里没留足两头的余量
    away: float | None = None            # 有绿区的回合，蓝区这一击按下时离绿块多远；在里面是负的
    gripped: bool = False                # ……不够远（见 hold_edge），多半要扣时间：这一回合没有更远的可打了
    squeezed: bool = False               # 只剩黄区可打、余量留不出，改瞄的黄区正中（margin_y 记的是半宽折成的倍数）
    tier: str | None = None              # 黄区够得着时按哪一档算的：wide 留足余量 / narrow 瞄正中 / thin 更窄的瞄正中；挨着蓝区的不分档


class Round:
    """一个回合：把每帧读到的游标与色区攒成能往后推的模型。"""

    def __init__(self, cfg, carry, delay):
        self.cfg, self.carry, self.delay = cfg, carry, delay
        self.lo, hi = cfg["turn"]
        self.span = hi - self.lo
        self.cur = []             # 最近几帧的 (时刻, 展开后的路程)。这里和 leg、lost、drift、past 里的时刻都是折算过的（见 clock）
        self.hold = None          # 游标从哪个时刻起一直待在同一个位置：(时刻, 位置, 其间相邻两次读数最多隔多久)
        self.seen = None          # 上一次看见游标时它的位置与时刻（判它有没有一下子跳回出发点）
        self.seen_t = None
        self.drift = None         # 上一帧偏出模型的方向与那一帧的 (时刻, 路程)：连着两帧同向才算变速
        self.lost = None          # 对不上模型的那一帧，等下一帧重新定方向
        self.v = self.v_err = None
        self.measured = False     # 速度是本回合量的，还是沿用的
        self.raw = None           # 本回合自己量到的 (速度, 误差)，没和前几回合合并过的
        self.blend = True         # 本回合还和不和前几回合的速度合并（回合中途认出变速、丢过旧帧，就不合并了）
        self.steady = False       # 这会儿游标不会变速（见 speed_blend），主循环每帧填
        self.hitches = 0          # 本回合有几次读数对不上、当成游戏卡顿只重定了位置
        self.leg = []             # 头一程（从出发点往右、还没折返）对得上的读数 (时刻, 离左端多远)，重定过位置也不断：量整回合平均走得多快用
        self.frames = 0
        self.t_first = None       # 本回合头一帧的时刻与游标位置
        self.x_first = None
        self.edges = ([], [])     # 左、右边缘看得清时的 (时刻, x)
        self.blue = None          # 最近一次看到的 (时刻, 左, 右, 两边是不是真看得清，见 _ends)
        self.mids = []            # 两条边都看得清的那些帧里蓝区的中点
        self.mid = None           # 本回合蓝区的中点（它一个回合里不动）
        self.whole = True         # 蓝区从回合开头一直在收、没断过（锁住过就不是了：不能再按起始宽度倒推）
        self.sized = False        # 本回合的起始宽度记过没有
        self.yellow = None
        self.yellow_sure = False  # 黄区是不是完整看到过
        self.yellow_filled = False  # 现在记着的黄区是不是按这条鱼的宽度补全的（只看到一头）
        self.first_done = False   # 「开局到第一次稳能点中」记过没有
        self.past = []            # 过去每帧拟合出的直线 (拟合时刻, 时刻均值, 路程均值, 速度)，留着到时候核对预测
        self.tapped = False       # 本回合出过手没有
        self.starved = False      # 本回合有没有因为余量留不出而够不着
        self.origin = None        # 这一回合几时开始的估计 (时刻, 可能差多少秒)，主循环在换回合时填；填不出是 None
        self.told = None          # 这一回合几时开始的，有凭据的才记：打中后的停顿走完了，或者出了 FAIL；只看色区换了位置猜的不算
        self.fore = None          # 头一次读到的游标比照 origin 推的靠前太多：先记着 (时刻, 位置)，见 early
        self.glint = None         # 本回合认出来的黄区反光在哪（见 gleam）
        self.gauge = None         # 拿蓝区当钟：上一次信得过的 (时刻, 蓝区多宽)；回合开头是 origin 那一刻、该有的起始宽
        self.cores = []           # 拿蓝区当钟：两头都看得清、又信得过的那些帧里蓝区的正中
        self.tempo = None         # 游标的变速时刻表（Tempo），不会变速、不知道是 None；主循环填
        self.green = None         # 本回合的绿区：左、右两块亮绿（它一个回合里不动，看清过一次就记着）
        self.wall = None          # 前面的反弹壁：游标从左边、从右边走到哪儿会折返（离左端多远）；没有、已经碰过了是 None
        self.bumped = None        # 刚碰过的那一道：(正中离左端多远, 几时)，认「停没停」用
        self.bumps = 0            # 本回合碰了几次
        self.shaky = False        # 碰墙时没看见游标、照模型当它弹回来了：再看见它就从那一帧重新量
        self.blind = None         # 盲推中（见 go_blind）：起点不准折成的像素；本回合见过游标、从那几帧接着推的是 0。看得见游标、或照蓝区算得出来时是 None

    # —— 游标 ——
    def clock(self, t):
        """时刻 → 游标的时钟（见 Tempo）：游标在它上面是匀速的。没有变速时刻表的，就是原来的时刻。"""
        return t if self.tempo is None else self.tempo.at(t)

    def unclock(self, c):
        return c if self.tempo is None else self.tempo.back(c)

    def retime(self, tempo):
        """换一张变速时刻表（认出是哪种鱼了，或者发现表对不上）：攒着的读数改按新的折算。"""
        if tempo is self.tempo:
            return
        old, self.tempo = self.tempo, tempo

        def move(c):
            t = c if old is None else float(old.back(c))
            return t if tempo is None else float(tempo.at(t))

        self.cur, self.leg = [(move(c), p) for c, p in self.cur], [(move(c), p) for c, p in self.leg]
        self.lost = self.lost and (move(self.lost[0]), self.lost[1])
        self.drift = self.drift and (self.drift[0], (move(self.drift[1][0]), self.drift[1][1]))
        self.past = []
        if tempo is None:                # 表不要了：攒着的帧里快慢混着，只留最后一帧，重新量
            self.cur, self.measured = self.cur[-1:], False

    def speed(self):
        if self.v is not None:
            return self.v, self.v_err
        prior = self.carry.prior() if self.cfg["speed_blend"] else None
        if prior:
            return prior
        if self.carry.speed is not None:
            return self.carry.speed, self.carry.speed_err()
        return None, None

    def ready(self):
        return bool(self.cur) and not self.lost and self.speed()[0] is not None

    def _path(self, t):
        v, t = self.speed()[0], self.clock(t)
        if len(self.cur) >= 2 and self.measured:
            _, tm, sm, _ = _line(self.cur)
            return sm + v * (t - tm)
        return self.cur[-1][1] + v * (t - self.cur[-1][0])

    def _turn(self):
        """前面有反弹壁的话：(路程走到哪儿折返, 折返后路程往前跳多少)，都是展开的路程；没有是 None。"""
        if self.wall is None or not self.cur:
            return None
        from_left, from_right = self.wall
        lap, here = 2.0 * self.span, self.cur[-1][1]
        if float(_fold(here, self.span)) <= (from_left + from_right) / 2.0:
            return float(np.ceil((here - from_left - 8.0) / lap)) * lap + from_left, 2.0 * (self.span - from_left)
        return float(np.ceil((here + from_right - 8.0) / lap)) * lap - from_right, 2.0 * from_right

    def _ways(self, p, near):
        """路程 near 附近，游标在离左端 p 处的那几种走法：(直着量的路程, 是不是已经从墙那儿弹回来了)。"""
        turn, out = self._turn(), []
        for shift in (0.0,) if turn is None else (0.0, turn[1]):
            n = int((near + shift) // self.span)
            for k in range(max(0, n - 1), n + 2):
                s = k * self.span + (p if k % 2 == 0 else self.span - p) - shift
                if not shift or s >= turn[0] - 1.0:
                    out.append((s, bool(shift)))
        return out

    def where(self, t):
        s, turn = self._path(t), self._turn()
        return self.lo + _fold(s if turn is None else np.where(s > turn[0], s + turn[1], s), self.span)

    def blur(self, t):
        """模型推到 t 时刻，自己可能差多少秒（速度的误差 × 往后推的时长，折成时间）。"""
        v, v_err = self.speed()
        return v_err * max(0.0, self.clock(t) - self.cur[-1][0]) / v

    def when(self, x, near):
        """模型在 near 附近经过 x 的时刻。"""
        base, turn = self._path(near), self._turn()
        ways = [s for s, back in self._ways(x - self.lo, base) if back or turn is None or s <= turn[0] + 8.0]
        return self.unclock(self.clock(near) + (min(ways, key=lambda s: abs(s - base)) - base) / self.speed()[0])

    def coming(self, x, after):
        """after 之后头一次从左往右经过 x 的时刻。"""
        v, p, base = self.speed()[0], x - self.lo, float(self._path(after))
        laps = max(0, int(np.ceil((base - p) / (2.0 * self.span))))
        return float(self.unclock(self.clock(after) + (2.0 * laps * self.span + p - base) / v))

    def expect(self, t):
        """这一刻游标该在哪（整屏 x）：有模型按模型，没有就按 origin 从出发点推；都没有是 None。只用来看「它是不是正被什么东西挡着」。"""
        if self.cur and not self.lost and self.speed()[0] is not None:
            return float(self.where(t))
        prior = self.carry.prior()
        v = prior[0] if prior else self.carry.speed
        if self.origin is None or not v:
            return None
        return float(self.lo + _fold(v * max(0.0, self.clock(t) - self.clock(self.origin[0])), self.span))

    def go_blind(self):
        """游标看不见了、又不是被挡着（隐形指针）：改成盲推，起不了返回 False。
        本回合见过游标：从见到的那几帧接着推。一眼没见过：按 origin 起一个模型，游标在那一刻从出发点起步。
        速度用这条鱼前几个回合量到的；本回合也量到了、又对得上，就按各自的把握合起来（只见了两三帧量出来的很糙，几乎全听前几回合的）。
        盲推期间的余量见 unsure；真看见游标了由 add 接回去。"""
        prior = self.carry.prior()
        if self.cur:
            if self.lost or self.speed()[0] is None:
                return False
            self.blind = 0.0
        else:
            v = prior[0] if prior else self.carry.speed
            if self.origin is None or not v:
                return False
            self.cur = [(self.clock(self.origin[0]), 0.0)]
            self.t_first, self.x_first = self.origin[0], float(self.lo)
            self.blind = float(v * self.origin[1])
        if prior and (not self.measured or self.carry.agrees(self.v, self.v_err)):
            v, err = prior
            if self.measured:
                w, w0 = 1.0 / self.v_err ** 2, 1.0 / err ** 2
                v, err = (self.v * w + v * w0) / (w + w0), float(1.0 / np.sqrt(w + w0))
            self.v, self.v_err = v, max(err, self.cfg["blind_drift"])
        return True

    def start_time(self):
        """本回合游标从左端出发的时刻（按头一帧的位置倒推）。"""
        v = self.speed()[0]
        if self.t_first is None or not v:
            return self.t_first
        return self.unclock(self.clock(self.t_first) - max(0.0, self.x_first - self.lo) / v)

    def begun(self):
        """这一回合几时开始的，算蓝区用：有凭据就用它，没有就照游标倒推。"""
        return self.told if self.told is not None and self.carry.regular else self.start_time()

    def add(self, view, t):
        """收一帧。返回 'still' 表示游标在原地待了一阵（停顿里，或被冻住），这时不出手。"""
        said = self._add(view, t)
        self.meet(view.units.get("wall"), t)             # 这一帧的读数先照上一帧的墙对完，再换成这一帧的：墙碰没了，游标也正好弹回来
        return said

    def meet(self, walls, t):
        """这一帧条上的反弹壁在哪。碰过之后它还要缩零点几秒才没，那时游标正往远处走，下一次才轮到它，照记着也不碍事。"""
        cfg = self.cfg
        if walls:
            a, b = walls[0]
            self.wall = (a + cfg["wall_deep"] - self.lo, b - 1 - cfg["wall_deep"] - self.lo)
            return
        turn = self._turn()
        if turn is not None and self.speed()[0] and self._path(t) > turn[0] - cfg["wall_near"]:
            # 墙没了，照算游标也到它那儿了，却没看清：当它弹回来了（取帧慢的端一帧就走过去四十多像素）
            self.cur, self.shaky = [(self.clock(t), max(float(self._path(t)), turn[0]) + turn[1])], True
            self._bump(t)
        self.wall = None

    def _bump(self, t):
        """碰了墙：折返之前拟合的预测都不作数。"""
        self.bumped, self.wall = (sum(self.wall) / 2.0, t), None
        self.bumps += 1
        self.past, self.drift = [], None

    def _by_wall(self, p, reach):
        """p 离反弹壁（前面的，或刚碰过的）不到 reach：两次读到同一个位置，可能是碰了墙折回来。"""
        spots = list(self.wall or ()) + ([self.bumped[0]] if self.bumped and self.seen_t is not None and self.seen_t - self.bumped[1] < 0.5 else [])
        return any(abs(p - x) < reach + 6.0 for x in spots)

    def _add(self, view, t):
        self.frames += 1
        self._zones(view, t)
        if view.cursor is None:
            self.hold = None
            return None
        p, c = view.cursor - self.lo, self.clock(t)
        gap = t - self.seen_t if self.seen_t is not None else 0.0
        self.seen, self.seen_t = p, t
        same = 3.0 if view.coarse else 1.0
        if not self.cur and self.early(p, t):
            self.hold = None
            return None
        if not self.cur:                 # 新回合头一帧：先当它从出发点向右（第二帧再核方向）
            self.cur = [(c, p)]
            self._walk(c, p, view)
            self.hold = (t, p, 0.0)
            if self.t_first is None:     # 被钉住（冰冻）过的回合，解开后重新看到游标：回合几时开始的照旧
                self.t_first, self.x_first = t, view.cursor
            return None
        v, v_err = self.speed()
        if self.hold and abs(p - self.hold[1]) <= same:
            # 位置和上一帧一模一样。取帧比游戏出画面还快时，同一帧画面会被取到两次：这种不拿来量；
            # 待够一阵、又不在折返处，才算游标停着
            self.hold = (*self.hold[:2], max(self.hold[2], gap))
            return "still" if t - self.hold[0] >= self.cfg["still_time"] and not self._turning(p, t - self.hold[0]) else None
        self.hold = (t, p, 0.0)
        if v is None:                    # 没有可沿用的速度：头两帧直接量，这时还在第一程
            if p <= self.cur[0][1]:
                self.cur = [(c, p)]
                return None
            self.cur.append((c, p))
            self._refit()
            return None
        if len(self.cur) == 1 and not self.measured and p < self.cur[0][1] - 1.0 and self.cur[0][1] < self.span:
            # 回合才第二帧，游标却比头一帧靠左：它正往左走，这个回合是半路上重开的（不是真从出发点开始）。把头一帧改记到回程上，接着量
            self.cur = [(self.cur[0][0], 2 * self.span - self.cur[0][1])]
        last_c, last_s = self.cur[-1]
        guess, turn = self._path(t), self._turn()
        s, back = min(self._ways(p, guess), key=lambda one: abs(one[0] - guess))
        if turn is not None and abs(s - turn[0]) < self.cfg["wall_near"]:
            return None
        tol = self.cfg["track_tol"] + v_err * (c - last_c) + 3.0 * self.carry.noise
        if abs(s - guess) > tol or s < last_s - self.cfg["track_tol"]:
            if self.lost:                # 连着两帧对不上：变速了。丢掉旧帧，拿这两帧重新量
                self.past = []
                going_right = p > self.lost[1]
                self.cur = [(self.lost[0], self.lost[1] if going_right else 2 * self.span - self.lost[1]),
                            (c, p if going_right else 2 * self.span - p)]
                if going_right:
                    self._walk(self.lost[0], self.lost[1], view)
                    self._walk(c, p, view)
                self.lost, self.blind, self.shaky = None, None, False
                self._forget()
                self._refit()
            else:
                self.lost = (c, p)
            return None
        self.lost = None
        if back:                         # 从墙那儿弹回来了：从这一帧接着量，速度留着。折返在哪差一两个像素，和碰墙之前的帧接不成一条直线
            self.cur, self.blind = [(c, s + turn[1])], None
            self._bump(t)
            return None
        if turn is not None and s > turn[0]:
            self.bumped, self.wall = (sum(self.wall) / 2.0, t), None         # 过去了：墙正好到点没了
        if self.blind is not None or self.shaky:       # 盲推的时候真看见游标了，位置也对得上：从这一帧接着量，估出来的那个起点不留
            self.blind, self.shaky = None, False
            self.cur = [(c, s)]
            return None
        if self.measured and len(self.cur) >= 2:
            rough = self.cfg["coarse_err"] if view.coarse else 0.0     # 估出来的位置本来就差几个像素：不拿它学抖动，判变速也放宽
            if not view.coarse:
                self._check(c, s)
            if abs(s - guess) > max(3.0 * self.carry.noise, self.cfg["drift_min"]) + rough + v_err * (c - last_c):
                # 偏得超出了抖动能解释的范围。单独一帧不算（多半是这一帧取到的画面时刻不对），先不拿来量；
                # 连着两帧朝同一边偏出去才是中途变速：丢掉旧帧，从这两帧重新量
                side = 1 if s > guess else -1
                if self.drift and self.drift[0] == side:
                    self.cur, self.past, self.drift = [self.drift[1]], [], None
                    self._forget()
                else:
                    self.drift = (side, (c, s))
                    return None
            else:
                self.drift = None
                # 这一帧离预测差多少，里面既有这一帧自己的误差，也有拟合外推的误差；折回单帧的误差再记
                if not view.coarse:
                    own, tm, sm, spread = _line(self.cur)
                    # 开了合并时拿本回合这几帧自己的直线来比：合并出来的速度要是不对（游标变速了），每一帧都会偏，
                    # 把这种偏差学成「读数的抖动」会越学越大，变速就再也认不出来了
                    seen = s - (sm + own * (c - tm)) if self.cfg["speed_blend"] else s - guess
                    self.carry.learn(seen / np.sqrt(1.0 + 1.0 / len(self.cur) + (c - tm) ** 2 / spread))
        self.cur.append((c, s))
        if s <= self.span:
            self._walk(c, s, view)
            if self.cfg["blue_clock"] and not view.coarse and all(self._ends(view)):
                self.carry.pairs = (self.carry.pairs + [(view.blue[1] - view.blue[0], s)])[-200:]
        self._refit()
        return None

    def early(self, p, t):
        """这一回合头一次读到的游标，比照 origin 推的还靠前 jump_back 像素以上：多半是白牙、特效。先不信，下一帧它真照游标的快慢往前走了才算
        （2026-12-29 一条弗拉维亚，牙口散掉时剩下的白牙停在那儿不动，被当成游标，整回合的预测差一百多像素）。"""
        x = self.expect(t) if self.told is not None and self.carry.regular else None
        if x is None or p <= x - self.lo + self.cfg["jump_back"]:
            return False
        was, self.fore = self.fore, (t, p)
        prior = self.carry.prior()
        ran = (prior[0] if prior else self.carry.speed) * (self.clock(t) - self.clock(was[0])) if was else 0.0
        return not (ran > 0.0 and 0.5 * ran <= p - was[1] <= 1.5 * ran)

    def _walk(self, t, p, view):
        """头一程里又往右走到了 p。折返之后（往回走了）不再记；拿旋涡正中、贝壳底下估的位置不记。"""
        if not view.coarse and (not self.leg or t > self.leg[-1][0] and p > self.leg[-1][1]):
            self.leg.append((t, p))

    def walked(self):
        """本回合头一程平均走得多快：(px/s, 误差)。中间卡顿耽误的也算在内——要的就是「这会儿实际多快」。帧太少返回 None。"""
        if len(self.leg) < 4 or self.leg[-1][0] - self.leg[0][0] < 0.15:
            return None
        slope, _, _, spread = _line(self.leg)
        return slope, float(np.hypot(self.carry.noise, self.cfg["pixel_err"]) / np.sqrt(spread))

    def gleam(self, view, t, before, aim=None, clock=None):
        """这一帧读到的游标是不是黄区边上的反光（见 gleam_edge）。before 是上一帧读到的（反光也算），没读到是 None；
        aim：刚出完手、正等结果，瞄的是哪。命中后的停顿里不要问：那时游标就停在打中的位置。
        clock：照蓝区算的游标在哪（见 blue_clock），知道就直接和它比。"""
        cfg, x = self.cfg, view.cursor
        if cfg["gleam_edge"] is None or x is None or view.coarse or not view.yellow:
            return False
        if min(abs(x - edge) for edge in view.yellow) > cfg["gleam_edge"]:
            return False
        if clock is not None:
            return abs(x - clock) > cfg["clock_off"]
        if aim is not None:
            return abs(x - aim) > cfg["gleam_off"] or (self.glint is not None and abs(x - self.glint) < 1.0)
        if before is not None and abs(x - before) < 1.0:
            return True
        guess = self.expect(t)
        if self.blind is not None or guess is None:
            return before is None or abs(x - before) > cfg["gleam_jump"]
        return abs(x - guess) > cfg["gleam_off"]

    def _ends(self, view):
        """蓝区左右两头是不是真看得清：离贝壳、墨、不明的列太近的不算——它们的边上有两三列认不出来，蓝区会在那儿断掉。"""
        if not view.blue:
            return False, False
        near = self.cfg["edge_yellow"]
        return tuple(ok and not any(a - near <= edge <= b + near for a, b in _covers(view)) for ok, edge in zip(view.blue_clear, view.blue))

    def by_blue(self, view, t):
        """按蓝区还剩多宽算游标在哪（整屏 x）；算不了、信不过是 None。说明在 blue_clock 旁。每一帧都要问：它靠上一次信得过的宽度把关。"""
        cfg, brim, ends = self.cfg, self.carry.brim(), self._ends(view)
        if brim is None or not any(ends):
            return None
        if all(ends):
            wide = float(view.blue[1] - view.blue[0])
        elif len(self.cores) >= 3:       # 只看得清一头（另一头在黄区、贝壳底下）：正中不动，按它折算
            wide = 2.0 * abs(float(np.median(self.cores)) - view.blue[0 if ends[0] else 1])
        else:
            return None
        x = float(self.lo + _fold(max(0.0, brim - wide) / self.carry.ratio, self.span))
        if self.gauge is None and self.origin is not None:
            self.gauge = (self.origin[0], brim)
        if self.gauge is None:           # 这一回合几时开始的不知道，没东西可比：蓝区几乎还是满的（回合刚开始），或者和读到的游标对得上，才从这儿起信它
            if abs(wide - brim) > cfg["clock_slack"] and (view.cursor is None or abs(view.cursor - x) > cfg["clock_off"]):
                return None
        else:
            since, was = self.gauge
            least = was - cfg["blue_clock"] * self.span * max(0.0, t - since)
            if not least - cfg["clock_slack"] <= wide <= was + cfg["clock_slack"]:
                return None
        self.gauge = (t, wide)
        if all(ends):
            self.cores.append((view.blue[0] + view.blue[1]) / 2.0)
        return x

    def pin(self):
        """游标被钉在原地了（冰冻）：之前的读数、估的起点都不算数——模型还当它一直在走。解开后重新看到它再量；速度留着。"""
        self.cur, self.past, self.leg = [], [], []           # 冻着的那一阵不算进「整回合平均走得多快」
        self.hold = self.lost = self.drift = self.blind = self.origin = None
        self.measured = False

    def rested(self, view, t):
        """游标到这一帧为止已经在原地待了多久（秒）。这一帧读不到它、它挪了窝、或者正在折返处，都算 0。"""
        if view.cursor is None or self.hold is None:
            return 0.0
        p, since = view.cursor - self.lo, t - self.hold[0]
        if abs(p - self.hold[1]) > (3.0 if view.coarse else 1.0):
            return 0.0
        return 0.0 if self._turning(p, max(self.hold[2], t - self.seen_t)) and since <= self._spin(p) else since

    def _turning(self, p, gap):
        """隔了 gap 秒的两次读数都在 p：是不是可能走到头（或碰了反弹壁）又折回来了，其实没停。"""
        reach = (self.speed()[0] or 0.0) * gap
        return self.speed()[0] is not None and (p < reach or self.span - p < reach or self._by_wall(p, reach))

    def _spin(self, p):
        """从 p 走到头（或者碰上反弹壁）再折回 p，最多要多久：待得比这还久，就是真停了
        （2026-12-31 PC 有 3 次 CRITICAL 停在离墙不到 10 px 的地方，一直当它在折返，记成了点空）。"""
        ends = [0.0, self.span, *(self.wall or ()), *([self.bumped[0]] if self.bumped else [])]
        return 2.0 * (min(abs(p - x) for x in ends) + 2.0) / self.speed()[0] + 0.03

    def _check(self, t, s):
        """reach 秒前拟合的那条线，推到现在该在 s 附近：差多少记下来，余量按它定。"""
        reach = self.carry.reach
        self.past = [one for one in self.past if t - one[0] <= 2.5 * reach]
        old = [one for one in self.past if 0.7 * reach <= t - one[0] <= 1.5 * reach]
        if old:
            _, tm, sm, v = min(old, key=lambda one: abs(t - one[0] - reach))
            self.carry.check(s - (sm + v * (t - tm)))

    def _forget(self):
        """丢掉旧帧重新量的时候，旧的速度也一并作废，先用上一回合留下的顶着。
        不然两帧隔得太近、一时拟合不出新的（安卓两帧才 19 毫秒），错的旧速度会一直留着，后面每一帧都对不上、又被丢掉。
        不会变速的鱼：对不上只能是游戏卡了一下，速度没变，只丢旧帧（重定位置），照知道的速度接着推、接着合并。"""
        prior = self.carry.prior() if self.steady else None
        if prior:
            self.raw, (self.v, self.v_err) = None, prior
            self.hitches += 1
            return
        self.raw, self.blend = None, False   # 变速之前量的不留给后面的回合；这一回合剩下的帧也不再和前几回合合并
        if self.carry.speed is None:     # 连上一回合的都没有（任务头一个回合）：旧的再不准也先留着
            return
        self.v = self.v_err = None
        self.measured = False

    def _refit(self):
        cfg = self.cfg
        self.cur = [c for c in self.cur if c[0] >= self.cur[-1][0] - cfg["fit_window"]][-cfg["fit_frames"]:]
        if len(self.cur) < 2 or self.cur[-1][0] - self.cur[0][0] < 0.03:
            return
        slope, _, _, spread = _line(self.cur)
        if slope <= 0:
            return
        v_err = float(np.hypot(self.carry.noise, cfg["pixel_err"]) / np.sqrt(spread))
        if v_err > cfg["fit_trust"] * slope and (self.v is not None or self.carry.speed is not None):
            return                       # 量得太粗，不算量到：手上有值（本回合早先量的，或上一回合留下的）就接着用它
        self.raw = (slope, v_err)
        prior = self.carry.prior() if cfg["speed_blend"] and self.blend else None
        # 对不对得上，按本回合这几帧离自己那条直线的散布来判（不用平时的读数抖动：那是跨回合学来的，变速的头几帧它偏大）。
        # 对不上（游标变速了）这一帧就只信本回合量的；每帧重新判，帧少时偶然对不上的，看多几帧会回来
        if prior and (self.steady or self.carry.agrees(slope, self._scatter(slope) / np.sqrt(spread))):
            w, w0 = 1.0 / v_err ** 2, 1.0 / prior[1] ** 2    # 各按自己的把握加权
            slope, v_err = (slope * w + prior[0] * w0) / (w + w0), float(1.0 / np.sqrt(w + w0))
        self.v, self.measured = slope, True
        self.v_err = v_err
        _, tm, sm, _ = _line(self.cur)
        self.past.append((self.cur[-1][0], tm, sm, slope))

    def _scatter(self, slope):
        """本回合这几帧离它们自己那条直线有多散（px）。帧少的时候算出来的不可靠，不低于 1 px。"""
        if len(self.cur) < 3:
            return self.carry.noise
        t = np.array([c[0] for c in self.cur])
        x = np.array([c[1] for c in self.cur])
        rest = x - (x.mean() + slope * (t - t.mean()))
        return max(1.0, float(np.sqrt((rest ** 2).sum() / (len(self.cur) - 2))))

    def unsure(self, ts, spread, reach):
        """预计落点可能偏多少像素：落点时刻不准、速度不准、读数不准三样合起来。

        reach 是真正出手时要往后推多久（delay 加取一帧的时间）：离得还远的落点，到出手前会再看几帧，
        所以往后推的时长最多按 reach 算，不按「从现在一路推过去」算。
        """
        v, v_err = self.speed()
        ahead, now, turn = self.clock(ts) - self.cur[-1][0], v, 0.0
        if self.tempo is not None:       # 变慢时，落点时刻差一点，位置差得也少；要是中间得变一次速，几时变的自己也有一点出入
            now = v * self.tempo.speed(ts)
            turn = abs(1.0 - self.tempo.factor) * v * self.cfg["tempo_err"] * (self.tempo.turns(self.unclock(self.cur[-1][0]), ts) > 0)
        if self.blind is not None:
            # 看不见游标：出手前不会再有新读数，从最后一个读数（或估的起点）推了多久就按多久算，起点不准的那一份另加
            model = np.hypot(v_err * np.maximum(ahead, 0.0), self.blind)
        else:
            model = v_err * np.clip(ahead, 0.0, reach)
        model = np.maximum(model, self.carry.miss)              # 拟合自己估的误差常常偏乐观，不低于实测的预测偏差
        wall = self._turn()                                     # 过了墙再落点的：折返在哪差多少，落点就差它的两倍
        bounce = 0.0 if wall is None else 2.0 * self.cfg["wall_err"] * (self._path(ts) > wall[0])
        return np.sqrt((now * spread) ** 2 + model ** 2 + turn ** 2 + bounce ** 2 + self.cfg["pixel_err"] ** 2)

    # —— 色区 ——
    def _zones(self, view, t):
        if view.blue:
            if self.blue and t - self.blue[0] > self.cfg["zone_lost"]:
                self.edges = ([], [])    # 蓝区有一阵没读到（锁住时它不收）：之前量的边不能再往后推。中点不受影响
                self.whole = False
            self.blue = (t, view.blue[0], view.blue[1], self._ends(view))        # 挨着贝壳的那头不算看得清：贝壳一散它就「变宽」，会被当成换了回合
            for side in (0, 1):
                if view.blue_clear[side]:
                    self.edges[side].append((t, view.blue[side]))
            if all(view.blue_clear):
                self.mids.append((view.blue[0] + view.blue[1]) / 2.0)
                self.mid = float(np.median(self.mids))
                rate, begun = self.rate(), self.begun()
                if not self.sized and self.whole and rate is not None and begun is not None and self.speed()[0] is not None:
                    self.sized = True    # 折回回合开始那一刻有多宽：留给这条鱼后面的回合用
                    self.carry.widths.append((view.blue[1] - view.blue[0]) + 2.0 * rate * max(0.0, t - begun))
        if view.yellow and view.yellow_clear and not self.covered(view.yellow):
            self.yellow, self.yellow_sure, self.yellow_filled = view.yellow, True, False
            self.carry.yellows = (self.carry.yellows + [view.yellow[1] - view.yellow[0]])[-60:]
        elif view.yellow and not self.yellow_sure:
            self.yellow, self.yellow_filled = self._whole_yellow(view)

    def inside(self, yellow):
        """读到的黄区是不是这回合看全过的那一块（或它的一截）。"""
        return yellow[0] >= self.yellow[0] - 8 and yellow[1] <= self.yellow[1] + 8

    def covered(self, yellow):
        """读到的是不是这一块被盖住之后露着的一截。黄区一个回合里不挪也不变窄（两端 2072 个回合，最多差 2 列），窄了 3 列以上只能是盖住了：
        PC 上 580、640CM 的鱼黄区宽 13 px，游标停在它一头，就只剩另一头三四列露着。"""
        return self.yellow_sure and self.inside(yellow) and (self.yellow[1] - self.yellow[0]) - (yellow[1] - yellow[0]) > 3

    def _whole_yellow(self, view):
        """黄区只读到一截（另一截被墨、牙口盖着）。盖着不等于点不到：这条鱼的黄区多宽是知道的，
        露出来的那一头又看得清，就从那一头按宽度补全。返回 (区间, 是不是补全的)。"""
        width = self.carry.yellow0()
        a, b = view.yellow
        left, right = view.yellow_edges
        if width is None or left == right or b - a >= width - 1.0:
            return view.yellow, False    # 宽度还不知道、两头都看不清、或者读到的已经差不多是整个
        return ((a, a + width) if left else (b - width, b)), True

    def _fit_edge(self, side):
        """这条边本回合量到的 (往里收的速度, 参考时刻, 参考位置)；量不出来返回 None。"""
        cfg, pts = self.cfg, self.edges[side]
        pts = [p for p in pts if p[0] >= pts[-1][0] - cfg["fit_window"]][-cfg["fit_frames"]:] if pts else []
        if len(pts) < 2 or pts[-1][0] - pts[0][0] < 0.08:
            return None
        slope, tm, xm, _ = _line(pts)
        return max(0.0, slope if side == 0 else -slope), tm, xm

    def rates(self):
        fits = [self._fit_edge(0), self._fit_edge(1)]
        return [f[0] if f else None for f in fits]

    def middle(self):
        """蓝区的中点。本回合两条边同时看清过就有；没有的话（一条边从头就钻在黄区底下），
        拿这条鱼的起始宽度和看得清的那条边倒推：回合开始时一样宽、两边同速收，半宽是算得出来的。"""
        if self.mid is not None:
            return self.mid
        width, rate, begun = self.carry.width0(), self.rate(), self.begun()
        if width is None or rate is None or begun is None or not self.whole:
            return None
        for side, sign in ((0, 1.0), (1, -1.0)):
            if self.edges[side]:
                t, x = self.edges[side][-1]
                return x + sign * max(0.0, width / 2.0 - rate * (t - begun))
        return None

    def rate(self):
        """每边每秒往里收多少。蓝区绕着一个不动的中点、两边一样快地收（看着不动的那条边是钻到黄区底下了），
        所以两条边量到的是同一个数：都量到了取平均，两个差得多时信和上一回合接近的那个；都量不出来用上一回合的。"""
        fits = [f[0] for f in (self._fit_edge(0), self._fit_edge(1)) if f]
        last = self.carry.shrink
        if len(fits) == 2 and last is not None and abs(fits[0] - fits[1]) > 0.3 * max(fits):
            return min(fits, key=lambda f: abs(f - last))
        if fits:
            return float(sum(fits) / len(fits))
        return last

    def edges_at(self, ts):
        """两条边在 ts 时刻的位置（数组）；连收的速度都没有就返回 None。

        看得清过的边：从它自己最近的读数按收的速度往后推。
        一直没看清的边（被挡着、钻在黄区底下）：中点定下来了就取另一条边的镜像；中点也没有，只好按最近读到的样子推（偏窄，偏保守）。
        """
        if not self.blue:
            return None
        rate = self.rate()
        if rate is None:
            return None
        t_seen, left, right, _ = self.blue
        fits = [self._fit_edge(0), self._fit_edge(1)]
        out = []
        for side, sign in ((0, 1.0), (1, -1.0)):
            if fits[side]:
                tm, xm = fits[side][1], fits[side][2]
            elif self.edges[side]:
                tm, xm = self.edges[side][-1]
            else:
                out.append(None)
                continue
            out.append(xm + sign * rate * (ts - tm))
        mid = self.middle()
        for side, pos, sign in ((0, left, 1.0), (1, right, -1.0)):
            if out[side] is None:
                other = out[1 - side]
                if other is not None and mid is not None:
                    out[side] = 2.0 * mid - other
                else:
                    out[side] = pos + sign * rate * (ts - t_seen)
        return out

    def closing(self):
        """蓝区这会儿每边每秒该收多少：它和游标走的是同一个钟（见 blue_clock），游标多快就知道它多快，不用看它的边。"""
        v, known = self.speed()[0], self.carry.known if self.carry.sure else None
        return 0.5 * self.cfg["blue_clock"] * self.span * (v / known[0] if v and known else self.carry.pace())

    def full_time(self):
        """同一条鱼每回合的蓝区一开始一样宽：照它从头收到没要多久，这一回合该几时判 FAIL。宽度、回合几时开始的还说不准就是 None。"""
        begun, wide = self.begun(), self.carry.width0()
        if begun is None or not wide or not self.carry.regular or not self.cfg["blue_clock"]:
            return None
        return begun + wide / (2.0 * self.closing()) + self.cfg["fail_lag"]

    def fail_time(self, now):
        """本回合几时判 FAIL：蓝区真实宽度（压在黄区底下的也算）收到 0 再加一点。蓝区不收就没有期限。
        蓝区常被墨、牙口、绿块盖着、只露出一截，照看得见的算会以为回合快完了，和 full_time 取晚的那个
        （天空岛三轮弗拉维亚没出手就 FAIL 的 30 个回合，11 个是这样少算了，多的少算将近一秒，黄区明明够得着也不打）。"""
        edges = self.edges_at(np.array([now, now + 1.0]))
        if edges is None:
            return None
        width = edges[1][0] - edges[0][0]
        closing = width - (edges[1][1] - edges[0][1])
        if closing < 1.0:
            return None
        full, lag = self.full_time(), self.cfg["fail_lag"]
        return now + max(0.0, width) / closing + lag if full is None else max(full, now + width / closing + lag)

    def restarted(self, view, stop_x, then=None, dark=False):
        """命中后的停顿里：这一帧是不是新回合已经开始了。只认两样——色区换了位置，或者游标回到了出发点一带
        （比停住的位置靠左、离左端不远）。「游标离开了停住的位置」不算：停着的游标偶尔会被读偏（特效、牙口的白牙），
        12-09 两次因此把停顿当成结束、按旧回合的色区出了手。
        then：刚停住那一帧。游标没停在原处可看（隐形、被贝壳盖着）时另拿它比画面，见 shifted。
        那一帧没读到游标的（隐形的正在露面），stop_x 只是瞄的位置，和真停的地方差得多些（实测最大 23 px）。"""
        if self.changed(view, cursor=False):
            return True
        x, edge = view.cursor, self.cfg["gleam_edge"]
        if x is not None and edge is not None and view.yellow and min(abs(x - side) for side in view.yellow) <= edge:
            x = None                     # 贴着黄区边的可能是反光（见 gleam_edge）：说明不了它还停着，也说明不了它回到了出发点
        near = self.nearby(then)
        if x is not None and abs(x - stop_x) <= near:
            return False                 # 还停在原处
        if then is not None and self.shifted(view, then, stop_x, dark):
            return True
        return x is not None and x < stop_x - near and x - self.lo <= self.cfg["jump_back"]

    @staticmethod
    def nearby(then):
        """离记下的停点多近算还停在原处：刚停住那一帧读到了游标的 6 px；没读到、记的只是瞄点的 30 px。"""
        return 6.0 if then is None or then.cursor is not None else 30.0

    def shifted(self, view, then, stop_x, dark=False):
        """停顿里画面是定格的：和刚停住那一帧（then）比，色区变了样就是换了回合。四样有一样就算——
        看得清的蓝区边挪了 edge_yellow 像素以上；黄区只有一块，现在在别处看见它；当时看得见、又不是蓝的地方，现在有 30 像素以上是蓝的
        （停顿收尾有一块 17–32 像素宽的蓝光，不算）；黄区不在原处了，那儿又没东西挡着。
        最后一样，dark（上一击是 CRITICAL）时不看：打中的黄区会暗下去（亮度 255 → 239 上下，认黄区要 250），停顿里几乎读不到它，不是换了回合
        （2026-12-27 一条裸海蝶这样切早了一次，照旧回合的色区出了手，点空）。
        2026-12-26 五轮 8 条睡鲨，隐形又带贝壳，游标看不见、色区的边也被盖着，6 次没认出换了回合，每次白等 0.6–2.6 秒。"""
        near = self.cfg["edge_yellow"]
        if then.blue and view.blue and any(a and b and abs(x - y) > near for a, b, x, y in zip(self._ends(then), self._ends(view), then.blue, view.blue)):
            return True
        yellow, now = self.yellow if self.yellow_sure else then.yellow or self.yellow, view.yellow
        if yellow and now and (now[0] - near > yellow[1] or yellow[0] > now[1] + near):
            return True
        at = stop_x if then.cursor is None else then.cursor
        spot = [(at - 14.0, at + 14.0)]                      # 停着的游标连同它的光晕
        if view.blue and _rest(view.blue, [span for span in (then.blue, yellow) if span] + _covers(then) + spot, near) >= 30:
            return True
        return bool(not dark and yellow and not now and _rest(yellow, _covers(view) + spot, near) >= yellow[1] - yellow[0])

    def resting(self, view, stop_x, then):
        """停顿里的这一帧是不是真看见还没换回合：游标停在原处，或者蓝区两头都在原处，或者黄区在原处。
        只有一头在原处的不算（新回合的边收着收着会路过那儿）；隐形又被贝壳盖着时常常什么都看不清，也不算。"""
        if view.cursor is not None and abs(view.cursor - stop_x) <= self.nearby(then) and not (view.yellow and min(abs(view.cursor - side) for side in view.yellow) <= 2.5):
            return True
        if all(self._ends(then)) and all(self._ends(view)) and max(abs(x - y) for x, y in zip(then.blue, view.blue)) <= 3:
            return True
        return bool(view.yellow and self.yellow_sure and max(abs(x - y) for x, y in zip(view.yellow, self.yellow)) <= 3)

    def changed(self, view, t=None, cursor=True):
        """不靠判定字的兜底：这一帧是不是已经换了回合（色区换了位置，或游标跳回了出发点）。
        cursor=False 时不看游标——命中后的停顿里游标是停着的，只看色区。
        t：这一帧的时刻。游标被挡住一阵再出现时，这段时间里它本来就在走，要从「往回跳了多少」里扣掉。"""
        if view.yellow and view.yellow_clear and self.yellow_sure and not self.inside(view.yellow):
            return True                  # 只剩一截的不算：打中宽黄区时游标盖着它一头，当成换了回合会把 CRITICAL 记成偏了（2026-12-27 PC）
        if view.blue and self.blue:      # 一个回合里蓝区边缘只会往里走
            _, left, right, clear = self.blue
            if clear[0] and view.blue_clear[0] and view.blue[0] < left - 8:
                return True
            if clear[1] and view.blue_clear[1] and view.blue[1] > right + 8:
                return True
        if cursor and view.cursor is not None and self.seen is not None:
            p = view.cursor - self.lo        # 和上一次看见的位置比，而不是和模型比：游标停着的时候模型还在往前推
            walked = 0.0                     # 上次看见到现在，它自己能走出多远（中间被牙口、图标挡住的时候）
            if t is not None and self.seen_t is not None and self.speed()[0] is not None:
                walked = self.speed()[0] * max(0.0, self.clock(t) - self.clock(self.seen_t))
            if self.seen - p > self.cfg["jump_back"] + walked and p < 0.5 * self.cfg["jump_back"]:
                return True
        return False

    # —— 出手 ——
    def choose(self, now, delay, spread, limits, cycle, k, reach=0.3, cold=False):
        """按「两个最早时刻加 k 个回合周期」选。

        cold：delay 还没实测够（任务头几击）。这时最大的不确定是 delay 本身偏多少，量不出来、也就没法折成余量；
        做法是只打蓝区、瞄它的正中（两边都留得最多），余量只算量得到的那部分。打中几次有了实测再走正常规则。
        """
        cfg = self.cfg
        k = limits.k if limits.k is not None else k
        out = Choice(cycle=cycle, k=k, cold=cold)
        if not self.ready():
            out.why = "no_model"
            return out
        v = self.speed()[0]
        fail = self.fail_time(now) if limits.blue else None      # 蓝区被锁住时不收，回合没有期限
        out.left = None if fail is None else round(fail - now, 3)
        start = now + delay + cfg["act_lead"]
        end = fail if fail is not None else start + min(cfg["horizon"], 2.0 * self.span / v)
        if end <= start:
            out.miss_blue = out.miss_yellow = "no_reach"
            return out
        ts = np.arange(start, end, 0.004)
        x = self.where(ts)
        out.margin_x = cfg["margin"] if limits.margin is None else limits.margin
        unsure = self.unsure(ts, 0.0 if cold else spread, reach)
        margin = out.margin_x * unsure
        # 黄区自己的余量：单元临时改了倍数就跟它；否则用黄区专用的倍数（不比蓝区的大）
        out.margin_y = out.margin_x if limits.margin is not None or limits.margin_yellow is None else min(out.margin_x, limits.margin_yellow)
        margin_y = out.margin_y * unsure
        halo = cfg["yellow_halo"]                               # 黄区的判定范围比读到的每头宽出这么多
        if cfg["yellow_deep"] and self.yellow:                  # 够宽就往里多瞄一点（见 yellow_deep、outer_steps）；不够宽的，最多瞄到正中
            deep = cfg["yellow_deep"] * unsure + (1.0 - limits.outer) * halo
            margin_y = np.maximum(margin_y, np.minimum(deep, (self.yellow[1] - self.yellow[0]) / 2.0 + halo - 1.0))
        free = np.ones(len(ts), dtype=bool)
        for a, b in limits.blocked:
            free &= (x <= a - margin) | (x >= b + margin)
        clean = free                                             # 瞄蓝区：按下那一刻也得离开绿块够远（见 hold_edge）
        if limits.grips:
            down = self.where(ts - limits.held)
            away = np.min([np.maximum(a - down, down - b) for a, b in limits.grips], axis=0)
            clean = free & (away >= cfg["hold_edge"] * self.span + margin)
        yellow = self.yellow if limits.yellow else None
        edges = self.edges_at(ts) if limits.blue else None

        def first(inside, fits, free):
            """这个区最早稳能点中的时刻；够不着就说原因。"""
            if inside is None:
                return None, "off"
            ok = fits & free
            if ok.any():
                return int(np.argmax(ok)), None
            if not inside.any():
                return None, "no_reach"
            return None, "no_margin" if not fits.any() else "blocked"

        blue_in = blue_fit = width = None
        if edges is not None:
            left, right = edges
            if yellow:                   # 黄区和蓝区连着：偏进黄区也算对，按连起来的整段算边缘
                gap = cfg["touch_gap"]
                left = np.where((yellow[0] <= left + gap) & (yellow[1] >= left - gap), np.minimum(left, yellow[0]), left)
                right = np.where((yellow[1] >= right - gap) & (yellow[0] <= right + gap), np.maximum(right, yellow[1]), right)
            alive = edges[1] > edges[0]
            blue_in = alive & (x >= left) & (x <= right)
            blue_fit = alive & (x >= left + margin) & (x <= right - margin)
            width = right - left
        yel_in = yel_fit = None
        if yellow and not cold:
            yel_in = (x >= yellow[0] - halo) & (x <= yellow[1] + halo)
            yel_fit = (x >= yellow[0] - halo + margin_y) & (x <= yellow[1] + halo - margin_y)

        ib, out.miss_blue = first(blue_in, blue_fit, clean)
        if ib is None and limits.grips and blue_fit is not None and (blue_fit & free).any():    # 这一回合剩下的时间里没有干净的：挑离绿块最远的那一刻
            ib, out.miss_blue, out.gripped = int(np.argmax(np.where(blue_fit & free, away, -np.inf))), None, True
        iy, out.miss_yellow = first(yel_in, yel_fit, free)
        if iy is None and yel_in is not None and edges is not None:
            # 黄区里留不出两头的余量。但它外面挨着蓝区的那一头，偏出去也只是 HIT、不会点空：那一头不用留。
            # 两头都挨着蓝区就瞄黄区正中；只有一头挨着，就在「另一头留足余量」的那一段里瞄正中
            # （left、right 是蓝区连上贴着它的黄区之后的两头。黄区的这一头要真在这一整段里面、离段的那一头还有余量，才算挨着蓝区）
            lo = np.where(alive & (left + margin <= yellow[0]) & (yellow[0] <= right), yellow[0], yellow[0] - halo + margin_y)
            hi = np.where(alive & (right - margin >= yellow[1]) & (yellow[1] >= left), yellow[1], yellow[1] + halo - margin_y)
            ok = yel_in & (x >= lo) & (x <= hi) & free
            if ok.any():
                iy = int(np.argmax(ok))
                stop = iy + int(np.argmin(ok[iy:])) if not ok[iy:].all() else len(ok)
                iy += int(np.argmin(np.abs(x - (lo + hi) / 2.0)[iy:stop]))
                out.miss_yellow, out.backed = None, True
        if iy is not None and not out.backed:
            out.tier = "wide"
        squeeze = limits.squeeze_yellow if limits.blue else limits.squeeze
        thin = limits.squeeze_thin if limits.blue else None
        if iy is None and yel_in is not None and (squeeze is not None or thin is not None):
            # 黄区窄到两头的余量都留不出。蓝区锁着时不点就整段锁定白等；蓝区可打时只靠蓝区又常常打不完。改瞄黄区正中——
            # 黄区的半宽够得上「预计落点可能偏的像素 × squeeze」才点；够不上（环境慢、黄区又窄）照旧不点
            ok = yel_in & free
            if ok.any():
                i0 = int(np.argmax(ok))
                stop = i0 + int(np.argmin(ok[i0:])) if not ok[i0:].all() else len(ok)
                j = i0 + int(np.argmin(np.abs(x[i0:stop] - (yellow[0] + yellow[1] - 1) / 2.0)))
                half = (yellow[1] - yellow[0]) / 2.0 + halo
                ratio = float(half / unsure[j])
                tier = ("narrow" if squeeze is not None and ratio >= squeeze
                        else "thin" if thin is not None and ratio >= thin else None)
                if tier:
                    iy, out.miss_yellow, out.squeezed, out.tier = j, None, True, tier
                    out.margin_y = round(ratio, 2)
                    margin_y = np.full(len(ts), half)
        if cold and ib is not None and not out.gripped:          # 头一趟经过蓝区的那一段里，取离两边最远的那一刻
            ok = blue_fit & clean
            stop = ib + int(np.argmin(ok[ib:])) if not ok[ib:].all() else len(ok)
            ib += int(np.argmax(np.minimum(x - left, right - x)[ib:stop]))
        if ib is not None:
            out.t_blue, out.margin_blue, out.width_blue = float(ts[ib]), float(margin[ib]), float(width[ib])
            out.away = float(away[ib]) if limits.grips else None
        if iy is not None:
            out.t_yellow, out.margin_yellow, out.width_yellow = float(ts[iy]), float(margin_y[iy]), float(yellow[1] - yellow[0])

        if ib is None and iy is None:
            return out
        if iy is None:
            pick, out.zone, out.why = ib, "blue", "only_blue"
        elif ib is None:
            pick, out.zone, out.why = iy, "yellow", "only_yellow"
        elif out.t_yellow <= out.t_blue:
            pick, out.zone, out.why = iy, "yellow", "yellow_first"
        elif out.squeezed and not cfg["squeeze_wait"]:
            pick, out.zone, out.why = ib, "blue", "not_worth"    # 瞄正中硬点的黄区有两三成会点空：它先到才打，不为它等
        elif out.t_yellow - out.t_blue < k * cycle:
            pick, out.zone, out.why = iy, "yellow", "worth"
        else:
            pick, out.zone, out.why = ib, "blue", "not_worth"
        out.t, out.x = float(ts[pick]), float(x[pick])
        return out


VERDICT = {("blue", "hit"): "ok", ("blue", "crit"): "ok", ("blue", "miss"): "bad",
           ("yellow", "crit"): "ok", ("yellow", "hit"): "near", ("yellow", "miss"): "bad",
           ("hold", "crit"): "ok", ("hold", "hit"): "near", ("hold", "miss"): "bad",
           ("ball", "crit"): "ok", ("ball", "hit"): "ok", ("ball", "miss"): "bad"}


def _r(value, digits=3):
    return None if value is None else round(float(value), digits)


class Operator:
    """一次任务建一个；play() 管一条鱼从判定条出现到消失。delay、沿用值、回合周期在任务里跨鱼沿用。"""

    def __init__(self, cfg=None, units=None, book=None):
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.book = book          # 认鱼的鱼表（fishing_species.Book）；没有就不认
        self.fish = None          # 这条鱼是哪种（Species）；没认、认不出是 None
        self.skills = None        # 这条鱼可能会的技能；None 是不知道，都防着
        self.dry = 0              # 这条鱼有几个回合一下没出手就 FAIL 了
        self.tempo = None         # 这条鱼的变速时刻表（Tempo）；不会变速、不知道是 None
        self.tempo_bad = 0        # 连着几条鱼的时刻表和游戏对不上（见 tempo_doubt）
        self.tempo_rest = 0       # 时刻表歇着，还要再过几条会变速的鱼
        self.beat = Beat(self.cfg)            # 时刻表每一段多等几毫秒，边打边对
        self.rough = []           # 近几条不变速的鱼，一条里读数对不上几次：机器忙的时候本来就有
        self.leg0 = []            # 这条鱼第一回合头一程的读数：倒推游标几时出发，时刻表从那儿算起
        self.units = [u() for u in (UNITS if units is None else units)]
        self.bubble = next((unit for unit in self.units if unit.name == "bubble"), None)
        self.delay = Delay(self.cfg)
        self.mode = "tap"         # 现在用哪种出手动作：tap 点一下 / press 先按下到点松开
        self.delays = {"tap": self.delay}     # 两种动作的 delay 差着七八十毫秒，各记各的（对比试验一条鱼换一次）
        self.press_costs = []     # 近几次「按下」这一步实际用了多久
        self.tap_costs = []       # 近几次「点一下」从提交到返回用了多久：里面含着框架按住的那一段
        self.carry = Carry(self.cfg)
        self.pauses = []          # 近几次量到的「命中后停顿」
        self.firsts = []          # 近几回合「开局到第一次稳能点中」
        self.idle = 0             # 连着几个回合因为余量留不出而没出手
        self.badge_seen = None    # 最近一次认到警示牌：(列区间, 时刻)
        self.loose_at = None      # 最近一次有技能单元放宽余量倍数的时刻；隔 1 秒以上再放宽算新的一段
        self.loose_misses = 0     # 这一段里放宽之后落空了几次
        self.yellow_misses = 0    # 这条鱼瞄黄区连着点空了几次（打中一次黄区就清零）
        self.yellow_drop = 0      # 这条鱼黄区的打法已经降了几档
        self.outer = 0            # 黄区的判定外沿少算了几级（见 outer_steps），跨鱼记着
        self.outer_good = 0       # 收了之后，连着几条鱼没再打空
        self.returns = 0          # 这条鱼已经从收场链回来过几次
        self.ball_fails = 0       # 连着几下往泡泡球上点、没点破（见 pop_plan）
        self.over_fails = 0       # 连着几次头一块压着泡泡球、照样按了绿区却没成（见 hold_ball）

    def know(self, fish):
        """认出这条鱼了（None 是还不知道）：只防它会的技能。"""
        self.fish, self.skills, self.dry = fish, None if fish is None else fish.skills, 0
        usual = self.book.usual() if self.book is not None else None
        if fish is not None and fish.speed:
            self.carry.known, self.carry.sure = (self.nominal(fish.speed), 0.01 * self.nominal(fish.speed)), True
        else:                            # 还没认出来、认不出：照这片海域的普通鱼算，可能差多少按这片海域最快最慢的鱼留
            self.carry.known, self.carry.sure = usual and (self.nominal(usual[0]), 0.5 * self.nominal(usual[1])), False
        self.carry.regular = fish is not None and not fish.skills & HIDERS
        self.tempo = self.timetable(fish)
        self.beat.start(self.tempo)
        clock = self.cfg["blue_clock"]
        usable = clock and fish is not None and fish.speed and "blind" in fish.skills and fish.skills <= COVERS
        self.carry.ratio = clock / (self.cfg["speed_unit"] * fish.speed) if usable else None
        for unit in self.units:
            if hasattr(unit, "expect"):
                unit.expect = fish is not None and unit.name in fish.skills
            if hasattr(unit, "start"):
                unit.start = self.started()

    def timetable(self, fish):
        """这条鱼的变速时刻表；不会变速、表里没写、没看见第一回合游标几时出发的，计时跟着游戏慢了（见 pause_long），或者表歇着（见 tempo_doubt），是 None。"""
        cfg, plan = self.cfg, getattr(fish, "tempo", None)
        if not (plan and fish.speed and self.leg0 and cfg["tempo"] and cfg["speed_blend"]) or self.clock_slowed():
            return None
        if self.tempo_rest:
            self.tempo_rest -= 1
            return None
        return Tempo(self.started(), plan, self.beat.wait)

    def started(self):
        """这条鱼第一回合游标几时出发的；没看见、不知道游标多快是 None。"""
        if not (self.leg0 and self.carry.known):
            return None
        speed = self.carry.known[0] * self.carry.pace()
        near = [one for one in self.leg0 if one[1] <= 100.0] or self.leg0[:3]        # 离出发点近的才拿来倒推：机器忙时快慢没个准，推得越远差得越多
        return float(np.median([t - p / speed for t, p in near]))

    def clock_slowed(self):
        """游戏是不是整个一起慢了，连停顿、技能、倒计时的计时也慢（PC 是这样；安卓只有游标和蓝区慢）。说明在 pause_long 旁。"""
        return self.carry.pace() < 0.97 and len(self.pauses) >= 3 and min(self.pauses) >= self.cfg["pause_long"] * self.cfg["hit_pause"]

    def tempo_wrong(self, hitches):
        """这条鱼读数对不上这么多次了，是不是变速时刻表不对（见 tempo_doubt）。照表算明明准得多的不算
        （2026-12-31 PC 弗拉维亚 10 条停用了 3 条，都是游标被遮着读歪了）。"""
        usual = sum(self.rough) / len(self.rough) if self.rough else 0.0
        return hitches >= self.cfg["tempo_doubt"] + 2.0 * usual and not self.beat.holds()

    def nominal(self, speed):
        """鱼表的 speed 折成 px/s。"""
        lo, hi = self.cfg["turn"]
        return speed * self.cfg["speed_unit"] * (hi - lo)

    def steady(self, t, bar_from):
        """这会儿游标是不是不会变速：说明在 speed_blend 旁。bar_from 是判定条几时出来的（从收场链回来接着打的不知道，是 None）。"""
        if not self.cfg["speed_blend"]:
            return False
        # 几时变速知道得清清楚楚的，也算不会变：折算过的时钟上它是匀速的
        return (bar_from is not None and t - bar_from < self.cfg["calm"]) or self.tempo is not None or (self.skills is not None and not self.skills & CHANGERS)

    def identify(self, io, image):
        """读开局那一帧上的距离、查表。读一次要零点一秒上下，只在打中后的停顿里、或迟迟没打中时做。"""
        hp = io.read_hp(image)
        self.know(self.book.look(hp) if hp else None)
        if self.fish is not None:
            io.tell(self.fish)
        return hp

    def cycle(self):
        if self.pauses and self.firsts:
            return float(np.median(self.pauses) + np.median(self.firsts))
        return self.cfg["cycle_guess"]

    def pause(self):
        return min([self.cfg["hit_pause"]] + self.pauses)

    def hold_plan(self, rnd, view, now, delay):
        """绿区这一趟几时按下、几时松开：(动手按下, 动手松开, 松开到生效差多久, 按下时游标该在哪, 松开时该在哪, 按下的那块压没压着球, 按下几时算数)，瞄的是两块亮绿的正中。
        来不及的是 None：左边那块已经过了、蓝区先收没（那时就 FAIL 了）、几时收没还说不准，或者落点上盖着毒海浪、泡泡球。
        点一下是松开才判定，delay 里含着框架按住的那一段；按下、松开分开做的，各自只滞后剩下的部分。PC 的按下另要等那一步做完（见 hold_late 旁）。"""
        if not (rnd.green and rnd.ready() and rnd.blind is None):
            return None
        cfg = self.cfg
        touch = delay - (float(np.median(self.tap_costs)) if cfg["press_hold"] is None and self.tap_costs else 0.0)
        sink = touch + (float(np.median(self.press_costs)) if cfg["press_hold"] is not None and self.press_costs else 0.0)
        x0, x1 = ((a + b - 1) / 2.0 for a, b in rnd.green)
        on = rnd.coming(x0, now + sink - cfg["hold_late"])
        off, fail = rnd.coming(x1, on), rnd.fail_time(now) or rnd.full_time()       # 蓝区整个压在绿块底下、一眼没露过的，照它该有多宽算
        under = [(span, x) for span in view.units.get("wave", []) for x in (x0, x1)]
        balls, dare = view.units.get("bubble", []), cfg["hold_ball"] and self.over_fails < 2
        under += [(span, x) for span in balls for x in ((x1,) if dare else (x0, x1))]
        if fail is None or off > fail - 0.02 or any(a - 8 <= x <= b + 8 for (a, b), x in under):
            return None
        return on - sink, off - touch, touch, x0, x1, any(a - 8 <= x0 <= b + 8 for a, b in balls), on

    def held(self):
        """点一下，从按下到松开多久。"""
        if self.cfg["press_hold"] is not None:
            return self.cfg["press_hold"]
        return float(np.median(self.tap_costs)) if self.tap_costs else 0.05

    def pop_plan(self, rnd, now, delay, before):
        """顺路点破泡泡球（见 bubble_pop）：游标头一次经过它的那一刻，当成一次选择返回。before 是接下来要打的那一下几时落下（没有是 None）。
        得赶在它前面 bubble_gap 秒、球到点前 0.15 秒、这一回合 FAIL 之前；没有合适的是 None。连着两下没点破，这次任务就不再点。"""
        cfg, ball = self.cfg, self.bubble
        at = ball.target(now) if ball is not None and cfg["bubble_pop"] and self.ball_fails < 2 else None
        if at is None or not rnd.ready() or rnd.blind is not None:
            return None
        start, fail = now + delay + cfg["act_lead"], rnd.fail_time(now) or rnd.full_time()
        ends = [at[1] - 0.15] + ([] if fail is None else [fail - 0.05]) + ([start + cfg["horizon"] / 2.0] if before is None else [before - cfg["bubble_gap"]])
        ts = np.arange(start, min(ends), 0.004)
        if not len(ts):
            return None
        x, wide = rnd.where(ts), 2.0 * rnd.unsure(ts, self.delay.spread(), self.carry.reach)
        ok = np.abs(x - at[0]) <= ball.reach - wide
        if rnd.green:                        # 按下、松开时都得离开绿块够远：不然球照破，绿区那边照扣（按下时在里面：2026-12-30 夜里竿 103；松开时挨着右块的边：12-31 PC 191254）
            down, wide = rnd.where(ts - self.held()), wide + cfg["hold_edge"] * rnd.span
            ok &= np.all([(p <= a - wide) | (p >= b + wide) for a, b in rnd.green for p in (down, x)], axis=0)
        if not ok.any():
            return None
        i = int(np.argmax(ok))
        return Choice(zone="ball", t=float(ts[i]), x=float(x[i]), why="ball", cycle=self.cycle())

    def lead(self):
        """从动手到真正出手（松开）要多久。点一下的是 0；先按下再松开的，是按下那一步的耗时加上要按住的时长。
        按下的耗时取近几次里最长的：估短了松开就会晚，估长了只是早几毫秒动手。"""
        hold = self.cfg["press_hold"]
        if hold is None:
            return 0.0
        return (max(self.press_costs) if self.press_costs else self.cfg["press_cost"]) + hold

    def loosened(self, limits, t):
        """这一帧有没有技能单元把余量倍数放宽（锁定时只剩黄区可打）。同一段里落空够多次就收回，恢复平时的倍数；
        隔 1 秒以上再放宽算新的一段，次数重新数。"""
        if limits.margin is None or limits.margin >= self.cfg["margin"]:
            return False
        if self.loose_at is None or t - self.loose_at > 1.0:
            self.loose_misses = 0
        self.loose_at = t
        if self.loose_misses >= self.cfg["loose_misses"]:
            limits.margin = limits.squeeze = None
            return False
        return True

    def yellow_risks(self, limits):
        """黄区三档里冒险的那几样，按这条鱼已经降了几档填进 limits：最冒险的先撤（细 → 窄 → 黄区单独的倍数）。判定外沿算几成也在这里填。"""
        steps = self.cfg["outer_steps"]
        limits.outer = steps[min(self.outer, len(steps) - 1)]
        kept = [name for name in ("yellow_thin", "yellow_squeeze", "margin_yellow") if self.cfg[name] is not None][self.yellow_drop:]
        if "margin_yellow" in kept:
            limits.margin_yellow = self.cfg["margin_yellow"]
        if "yellow_squeeze" in kept:
            limits.squeeze_yellow = self.cfg["yellow_squeeze"]
        if "yellow_thin" in kept:
            limits.squeeze_thin = self.cfg["yellow_thin"]

    def outer_result(self, tier, crit, steady=True):
        """瞄黄区的一击见了分晓。自认两头都留够了余量（wide）、游标又不会变速（steady），却没打中黄区：判定外沿少算一级，见 outer_steps。"""
        if tier == "wide" and steady and not crit and self.cfg["yellow_deep"]:
            self.outer, self.outer_good = min(self.outer + 1, len(self.cfg["outer_steps"]) - 1), 0

    def outer_next(self):
        """换了一条鱼：外沿收着的话，连着 outer_back 条鱼没再打空就放回一级。"""
        if self.outer and self.outer_good >= self.cfg["outer_back"]:
            self.outer, self.outer_good = self.outer - 1, 0
        self.outer_good += 1

    @staticmethod
    def doubled(rnd, view, zone):
        """游标停在黄区里，或者绿区按住之后停在右边那块里：这一击就是 CRITICAL，字认成 HIT 也一样
        （PC 上「!!!」警示牌贴着字，光晕会认错：2026-12-31 两轮绿区成了的 166 次有 86 次认成 HIT，其中有录像的 54 次画面上全是 CRITICAL）。"""
        spot = (rnd.green or [None])[-1] if zone == "hold" else rnd.yellow
        return bool(spot and view.cursor is not None and spot[0] <= view.cursor <= spot[1])

    def yellow_result(self, hit):
        """瞄黄区的一击见了分晓。连着点空 loose_misses 次降一档；打中一次就重新数。"""
        if hit:
            self.yellow_misses = 0
            return
        self.yellow_misses += 1
        if self.yellow_misses >= self.cfg["loose_misses"]:
            self.yellow_drop += 1
            self.yellow_misses = 0

    def approach(self, io, when):
        """离动手不远了：开了 mouse_follow 的先把窗口对到鼠标底下（见默认值旁的说明）。"""
        if self.cfg["mouse_follow"] and when - io.now() < self.cfg["mouse_follow"]:
            io.align()

    @staticmethod
    def window(io):
        """PC 上查点击早了、没送到用：jump 按下时窗口要挪多远才对得准，mouse 按住的时候真实鼠标又挪了多远。没挪的不记。"""
        return {key: value for key, value in (("jump", getattr(io, "jump", None)), ("mouse", getattr(io, "moved", None))) if value}

    def play(self, io, resumed=False, hooked=False):
        """resumed：这次是收场链认到「判定条还在」又回来的，不是新的一条鱼。
        hooked：外面刚提的竿，判定条是眼看着出来的——哪怕第一帧它就已经在了。"""
        cfg = self.cfg
        begin = io.now()
        mode = "tap" if cfg["press_hold"] is None else "press"
        if mode != self.mode:
            grab = self.delay.grab
            self.mode, self.delay = mode, self.delays.setdefault(mode, Delay(cfg))
            self.delay.grab = grab               # 取一帧要多久和怎么出手无关，接着用
        self.returns = self.returns + 1 if resumed else 0
        if not resumed:
            self.carry.widths = []       # 蓝区起始多宽是这条鱼自己的，换了鱼重新量
            self.carry.yellows = []      # 黄区多宽也是
            self.carry.fish = []         # 各回合量到的速度也是
            self.carry.pairs = []        # 蓝区宽度与游标路程也是
            for unit in self.units:
                unit.reset()
            self.yellow_misses = self.yellow_drop = 0
            self.outer_next()
            self.leg0 = []
            self.know(None)
        self.badge_seen = None
        stats = {"frames": 0, "rounds": 0, "taps": 0, "hit": 0, "crit": 0, "miss": 0, "fail": 0, "no_text": 0,
                 "ok": 0, "near": 0, "bad": 0, "by_stop": 0, "block": 0, "squeezed": 0, "squeezed_ok": 0,
                 "yel": 0, "yel_crit": 0,           # 瞄黄区出了几击、其中出 CRITICAL 的几击
                 "unit_taps": 0,                    # 技能单元接管时自己点的（解冻），不算在 taps 里：它们不出判定字
                 "holds": 0, "holds_ok": 0,         # 绿区按住松开几次、其中出 CRITICAL 的几次，也不算在 taps 里
                 "overs": 0, "overs_ok": 0,         # 其中头一块压着泡泡球的几次、出 CRITICAL 的几次（见 hold_ball）
                 "balls": 0, "balls_ok": 0,         # 往泡泡球上点了几下、点破了几个，也不算在 taps 里
                 "bumps": 0,                        # 游标碰了几次反弹壁
                 "blind": 0}                        # 看不见游标时出的手（隐形指针：照蓝区算的，或盲推的），算在 taps 里
        tiers = set()                                # 这条鱼瞄黄区出手用过哪几档
        rnd = click = pause = shown = last_text = ring_lost_at = prev_t = None
        ring_seen, ring_gone = False, 0
        bar_from, hitches = None, 0                  # 判定条几时出来的；这条鱼有几次读数对不上、当成游戏卡顿
        tempo_note = None                            # 变速时刻表：用上了是 on，中途发现对不上是 off，没用是 None
        opening = None                               # 开局那一帧，留着认鱼；认过了是 False
        if self.book is None or resumed or not hasattr(io, "read_hp"):
            opening = False
        read = None                                  # 这一帧读到的游标（没核过是不是反光）
        clock = None                                 # 这一帧照蓝区算的游标在哪（会隐形的鱼才算）
        last_image = begin
        sampled = {}
        queue = []                                   # 这一帧里攒下的留痕，跟在帧记录后面一起写

        def flush(first=None):
            for one in ([first] if first else []) + queue:
                io.trail(one)
            queue.clear()

        def done(result):
            nonlocal opening
            count = hitches + (rnd.hitches if rnd is not None else 0)
            stats["bumps"] += rnd.bumps if rnd is not None else 0
            if result == "ended" and tempo_note == "on":
                self.tempo_bad = 0
            elif result == "ended" and self.fish is not None and not self.fish.skills & CHANGERS:
                self.rough = (self.rough + [count])[-5:]
            if opening and result == "ended":        # 一两下就钓上的小鱼，没等到停顿：收尾时补认，好报是什么鱼
                queue.append({"k": "hp", "hp": self.identify(io, opening[0])})
                opening = False
            out = {"result": result, "seconds": round(io.now() - begin, 3), **stats, "returns": self.returns,
                   "ring_lost": _r(None if ring_lost_at is None else ring_lost_at - begin),
                   "last_text": last_text, "delay": _r(self.delay.value(), 4), "delay_spread": _r(self.delay.spread(), 4),
                   "cycle": _r(self.cycle()),
                   # 黄区：这条鱼多宽、出手用到的最窄一档（一次没瞄过黄区是 None）、降了几档
                   "yw": _r(self.carry.yellow0(), 0), "ytier": next((n for n in ("thin", "narrow", "wide", "backed") if n in tiers), None),
                   "ydrop": self.yellow_drop, "outer": self.outer, "tempo": tempo_note, "pace": _r(self.carry.pace()), "hitches": count,
                   **({"beat": _r(self.beat.wait)} if tempo_note else {}),
                   **({"hp": self.fish.hp, "fish": list(self.fish.names)} if self.fish else {})}
            if click:                                # 最后一击还没见分晓判定条就没了：留痕里也给它一行，免得出手和结果对不上数
                queue.append({"k": "res", "got": _r(io.now() - begin, 4), "text": None, "zone": click["zone"], "verdict": None,
                              "aim_x": _r(click["x"], 1), "by": "end"})
            queue.append({"k": "end", **out})
            return out

        def leave(result):
            out = done(result)
            flush()
            return out

        def sample(img, why, t):
            if t - sampled.get(why, -9.0) >= cfg["sample_gap"]:
                sampled[why] = t
                io.sample(img, why)

        def keep_shot(one):
            """这一击出手前的那帧还攥着没留（只留没打对的那种设法）：现在留下。"""
            if one.get("shot"):
                io.sample(one["shot"][0], "tap", one["shot"][1])
                one["shot"] = None

        def new_round(origin=None):
            nonlocal rnd, hitches, clock
            clock = None                             # 照旧回合算出来的，不带进新回合
            if rnd is not None:
                self.carry.keep(rnd)
                hitches += rnd.hitches
                stats["bumps"] += rnd.bumps
                if rnd.tapped:
                    self.idle = 0
                elif rnd.starved:
                    self.idle += 1
            rnd = Round(cfg, self.carry, self.delay)
            rnd.origin = origin
            rnd.steady, rnd.tempo = self.steady(t, bar_from), self.tempo
            for unit in self.units:
                unit.game_pace = self.carry.pace()
            if stats["rounds"] == 0 and (hooked or stats["frames"] > 1) and not resumed:
                # 看着判定条出来的，才是真的第一回合：刚提的竿，或者之前有一帧还没有它。夜里感叹号一直亮到判定条出来，是提竿那一层先看见的它，
                # 进来第一帧就有——只看后一样的话，2026-12-29 安卓夜里 237 条一次时刻表都没用上
                self.leg0 = rnd.leg
            stats["rounds"] += 1

        def check_gleam(aim=None):
            """这一帧的游标其实是黄区边上的反光：当没读到，留痕里记下它在哪。"""
            nonlocal clock
            clock = None if self.carry.ratio is None else rnd.by_blue(view, t)
            if rnd.gleam(view, t, before, aim, clock):
                line["gleam"], rnd.glint, view.cursor = _r(view.cursor, 1), view.cursor, None

        def by_clock():
            """会隐形的鱼，照蓝区算得出游标在哪：读到的离它太远就不是游标（误读、点在贝壳上留的影子）；没读到（隐形、正在淡掉、被盖着）就拿它当读到的用。"""
            if clock is None:
                return
            if view.cursor is not None and abs(view.cursor - clock) > cfg["clock_off"]:
                line["gleam"], view.cursor = _r(view.cursor, 1), None
            if view.cursor is None:
                view.cursor, view.coarse, line["clock"] = clock, True, _r(clock, 1)

        def between(t):
            """新回合是在上一帧和这一帧之间开始的：取正中，可能差半个帧间隔。上一帧隔得太久（中间睡过）就不估。"""
            if prev_t is None or not 0.0 < t - prev_t <= 0.2:
                return None
            return (prev_t + t) / 2.0, max(cfg["blind_start_err"], (t - prev_t) / 2.0)

        if self.returns > cfg["return_limit"]:       # 回来太多次：多半是圆圈认错了，不再进主循环
            img = io.grab()[0]
            if img is not None:
                io.sample(img, "gave_up")
            return leave("gave_up")

        while True:
            if io.stopping():
                return leave("stopped")
            img, t_req, t = io.grab()
            if t - begin > cfg["max_seconds"]:
                return leave("timeout")
            if img is None:
                if t - last_image > cfg["blind_seconds"]:
                    return leave("blind")
                continue
            last_image = t
            got = t
            self.delay.grab += 0.3 * ((got - t_req) - self.delay.grab)
            t = t_req + cfg["frame_at"] * (got - t_req)      # 这一帧画面的时刻；下面的模型都建在它上面
            grab_cost = self.delay.grab
            hold = self.badge_seen[0] if self.badge_seen and t - self.badge_seen[1] <= cfg["badge_hold"] else None
            known = self.units if self.skills is None else [u for u in self.units if u.name in self.skills]
            view = read_frame(img, cfg, known, hold, need_ring=not ring_seen, at=t)
            if opening is None and view.ring:
                opening = (img.copy(), t)
            if bar_from is None and view.ring and not resumed:
                bar_from = t
            if rnd is not None:
                if self.tempo is not None:
                    tempo_note = "on"
                    if self.clock_slowed():      # 打到一半计时也跟着慢了：不是表的错
                        self.tempo, tempo_note = None, "slow"
                    elif self.tempo_wrong(hitches + rnd.hitches):
                        self.tempo, tempo_note = None, "off"
                        self.tempo_bad += 1
                        if self.tempo_bad >= 2:
                            self.tempo_rest = cfg["tempo_rest"]
                rnd.steady = self.steady(t, bar_from)
                rnd.retime(self.tempo)
            before, read = read, view.cursor
            if view.badge:
                self.badge_seen = (view.badge, t)
            stats["frames"] += 1
            if cfg["watch"]:
                sample(img, "watch", t)              # 只看不点：隔一阵留一张整帧，定位置与颜色用
            line = {"k": "f", "req": _r(t_req - begin, 4), "got": _r(got - begin, 4), "ring": _r(view.ring_share, 2),
                    "cur": _r(view.cursor, 1), "blue": view.blue, "bc": view.blue_clear, "yel": view.yellow,
                    "yc": view.yellow_clear, "text": view.text, "ts": view.text_share}
            if view.yellow and not view.yellow_clear:
                line["ye"] = view.yellow_edges
            if view.units:
                line["units"] = view.units
            if view.unknown:
                line["odd"] = view.unknown
            if view.badge:
                line["badge"] = view.badge
            elif hold:
                line["badge_held"] = hold
            event = view.text if view.text != shown else None    # 字刚出现、或换了一种字，才算一次
            shown = view.text
            if view.text:
                last_text = view.text
            try:
                # —— 判定条在不在：只看圆圈 ——
                if view.ring:
                    ring_seen, ring_gone = True, 0
                elif not ring_seen:
                    if t - begin > cfg["bar_wait"]:
                        return done("no_bar")
                    continue
                else:
                    ring_gone += 1
                    if ring_gone == 1:
                        ring_lost_at = t
                    if ring_gone >= cfg["end_frames"] and t - ring_lost_at >= cfg["end_seconds"]:
                        return done("ended")
                    if not view.bar:
                        continue

                # 出手之后游标停住了没有。打中才会停：没打中它接着走，FAIL 它回左端。判定字被挡住、认错的时候拿它当辅助
                stop_kind = None
                if click and rnd is not None:
                    check_gleam(click["x"])
                # 停在贝壳、牙口里面的不算：点在它们上面出的是 BLOCK，游标的影子会在那儿留 0.1 秒多，真游标接着走
                # （2026-12-26 五轮这样误当成打中 3 次，之后最多干等 2.6 秒；真打中的 80 次没有一次在里面）
                if click and rnd is not None and rnd.rested(view, t) >= cfg["stop_time"] and not any(a + 4 < view.cursor < b - 4 for a, b in click["barred"]):
                    halo = cfg["yellow_halo"]
                    stop_kind = "crit" if rnd.yellow and rnd.yellow[0] - halo <= view.cursor <= rnd.yellow[1] + halo else "hit"
                if event in ("fail", "miss") and (pause or stop_kind):
                    line["text_off"] = event         # 游标明明停着：这个字不认（淡出的 HIT 丢了光晕像 MISS，旁边沾点红像 FAIL）
                    sample(img, "text_off", t)
                    event = None
                if event == "fail":
                    stats["fail"] += 1
                    self.dry += rnd is not None and not rnd.tapped
                    # 连着打不着：也许认错了鱼，回到什么都防着。海域读到了、血量又在那片海域的表里，就不会认错，FAIL 是它自己的技能造成的——
                    # 2026-12-28 安卓天空岛这样退了 33 条，全是误退；弗拉维亚 5 条因此把龙卷的白旋涡当成冰冻，白点 11 下
                    if self.dry >= 2 and self.skills is not None and not self.fish.sure:
                        self.skills = None
                        line["doubt"] = True
                    sample(img, "fail", t)           # FAIL 不常见、又容易被别的红色骗到：认成 FAIL 的那一帧留着，事后能看
                    if click:                        # 这一击还没见分晓回合就结束了
                        self.over_fails += bool(click.get("over"))
                        keep_shot(click)
                        queue.append({"k": "res", "got": line["got"], "text": "fail", "zone": click["zone"],
                                      "verdict": None, "aim_x": _r(click["x"], 1)})
                        click = None

                # —— 有技能单元接管动作（冰冻：连点解冻）：这一帧归它，主循环不出手，也不等停顿、不等判定字 ——
                # 上一击的字正好在这一帧出来的话先把结果记完，下一帧再交给它
                acted = {}
                if not (click and event in ("hit", "crit")):
                    for unit in self.units:
                        note = unit.act(view.units[unit.name], io) if unit.name in view.units else False
                        if note:
                            acted[unit.name] = note
                if acted:
                    pinned = False
                    for name, note in acted.items():
                        if isinstance(note, dict):
                            pinned = pinned or bool(note.get("pin"))
                            note = {k: v for k, v in note.items() if k != "pin"}
                            if "at" in note:
                                stats["unit_taps"] += 1
                                note["at"] = _r(note["at"] - begin, 4)
                            acted[name] = note
                    line["unit"] = acted
                    if click:                        # 这一击还没见分晓就被单元接了手（游标冻住了）：不会再有判定字
                        keep_shot(click)
                        queue.append({"k": "res", "got": line["got"], "text": None, "zone": click["zone"], "verdict": None,
                                      "aim_x": _r(click["x"], 1), "by": "unit"})
                        click = None
                    pause = None
                    if rnd is None or event == "fail" or rnd.changed(view, t):
                        new_round()
                    if pinned:
                        rnd.pin()                    # 游标被钉住了：回合里它的旧读数作废，解开后重新看到再量
                    rnd.add(view, t)                 # 色区照常跟着；游标这几帧单元已经拿掉了
                    if view.ring:
                        sample(img, "skill", t)
                    line["wait"] = "unit"
                    continue

                # —— 认鱼 ——
                if opening and not click and (pause or t - opening[1] >= cfg["hp_wait"]):
                    line["hp"], opening = self.identify(io, opening[0]), False
                    if self.fish is not None:
                        line["fish"] = list(self.fish.names)
                    if self.tempo is not None:
                        line["tempo0"] = _r(self.tempo.origin - begin, 4)       # 变速时刻表从哪一刻算起

                # —— 命中后的停顿：等游标挪窝或色区换位置 ——
                fed = False
                if pause:
                    # 停顿里只有两样算新回合开始了：游标回到了出发点一带，或者色区换了位置。判定字和模型都不看
                    # 圆圈没了是钓上了、判定条正在收场：一片蓝色水花会盖过来，不拿它比画面
                    if not rnd.restarted(view, pause["x"], pause["view"] if view.ring else None, pause["dark"]) and t - pause["t"] < cfg["pause_max"]:
                        if rnd.resting(view, pause["x"], pause["view"]):
                            pause["sure"] = t
                        line["wait"] = "pause"
                        continue
                    for unit in self.units:
                        unit.renewed(pause["x"])
                    stop_t, sure, pause = pause["t"], pause["sure"], None
                    # 新回合几时开始：上一击停住的时刻加这次任务里量到的停顿（没量过用起步值），不晚于这一帧、不早于最后一次真看见还停着的那一帧
                    # （平常就是上一帧；游标隐形、色区又被贝壳盖着时，换了回合要过一阵才看得出来，或者等满 pause_max 也没看出来）
                    began = min(t, max(sure, stop_t + (float(np.median(self.pauses)) if self.pauses else cfg["hit_pause"])))
                    new_round((began, cfg["blind_start_err"]))
                    rnd.told = began
                    check_gleam()
                    by_clock()
                    rnd.add(view, t)
                    fed = True
                    begun = rnd.start_time()
                    if begun is not None and 0.1 <= begun - stop_t <= 2.0:
                        self.pauses = (self.pauses + [begun - stop_t])[-cfg["cycle_keep"]:]
                        line["pause"] = _r(begun - stop_t)
                elif rnd is None or event == "fail" or rnd.changed(view, t):
                    # FAIL 的字出来、或色区换了位置的这一帧，新回合刚开始。同一个 FAIL 的字闪了一下又认到一次的，沿用头一次估的
                    again = event == "fail" and rnd is not None and rnd.origin is not None and t - rnd.origin[0] < 0.4
                    new_round(rnd.origin if again else None if rnd is None else between(t))
                    rnd.told = rnd.origin[0] if event == "fail" and rnd.origin else None

                # —— 上一击的结果：只看判定字 ——
                if click:
                    by_stop = stop_kind is not None and event not in ("hit", "crit")
                    if by_stop:
                        # 没见到字（被警示牌挡住了，或者认错了），但游标停住了：按打中算。停在黄区里是 CRITICAL，否则是 HIT
                        event = stop_kind
                        stats["by_stop"] += 1
                    if event == "hit" and self.doubled(rnd, view, click["zone"]):
                        event = "crit"
                        line.setdefault("text_off", "hit")
                    if event in ("hit", "crit"):
                        # 字出现的这一帧游标已经停住：它停的位置在模型上对应的时刻就是落点时刻
                        x = view.cursor if view.cursor is not None else click["x"]
                        stop_t = rnd.when(x, click["aim"]) if rnd.ready() else click["aim"]
                        measured = stop_t - click["submit"] if rnd.ready() and view.cursor is not None else None
                        trusted = measured is not None and click["zone"] != "hold" and bool(rnd.blur(stop_t) <= cfg["delay_trust"])
                        if trusted:
                            self.delay.add(measured)
                        verdict = VERDICT[(click["zone"], event)]
                        stats[event] += 1
                        stats[verdict] += 1
                        stats["holds_ok"] += click["zone"] == "hold" and event == "crit"
                        if click.get("over"):
                            stats["overs_ok"] += event == "crit"
                            self.over_fails = 0 if event == "crit" else self.over_fails + 1
                        if click["zone"] == "yellow":
                            self.yellow_result(True)
                            self.outer_result(click["tier"], event == "crit", click["steady"])
                            stats["yel_crit"] += event == "crit"
                            stats["squeezed_ok"] += bool(click["squeezed"] and event == "crit")
                        if cfg["keep_taps"] and (cfg["keep_taps"] != "bad" or verdict != "ok"):
                            keep_shot(click)
                            io.sample(img, "res", {"text": event, "verdict": verdict, "x": x, "aim_x": click["x"]})
                        queue.append({"k": "res", "got": line["got"], "text": event, "zone": click["zone"],
                                      "verdict": verdict, "x": _r(x, 1), "aim_x": _r(click["x"], 1),
                                      "delay": _r(measured, 4), "used": trusted, **({"by": "stop"} if by_stop else {})})
                        click, pause = None, {"t": stop_t, "x": x, "view": view, "sure": stop_t, "dark": event == "crit"}
                        line["wait"] = "pause"
                        io.sleep_until(stop_t + self.pause() - cfg["frame_at"] * grab_cost)   # 下一帧的画面正好落在新回合开头
                        continue
                    if click["zone"] == "ball" and event is None and t > click["aim"] and ("bubble" not in view.units or self.bubble.young(click["aim"])):
                        stats["balls_ok"] += 1       # 没出字，球没了、或者还没长成（长成了才散）：点破了，这一帧接着打
                        self.ball_fails = 0
                        queue.append({"k": "res", "got": line["got"], "text": "pop", "zone": "ball", "verdict": None, "aim_x": _r(click["x"], 1)})
                        click = None
                if click:
                    # 字说 MISS：先别信。负载高时结果帧来得晚，HIT 的光晕已经淡了，读出来就是 MISS（12-10 一轮 24 次里 22 次是这样）。
                    # 打中了游标会停、没打中它接着走：记下这一帧游标在哪，等它挪了窝才算真点空；停住了由上面「按停住算」接手
                    doubt = click.get("doubt")
                    if event == "miss" and doubt is None and view.cursor is not None:
                        click["doubt"] = doubt = (t, view.cursor)
                        line["text_wait"] = "miss"
                        missed = False
                    elif doubt is not None:
                        moved = view.cursor is not None and abs(view.cursor - doubt[1]) > 3.0
                        if moved and "tornado" in view.units:
                            # 龙卷里停着的游标，会一下读在旋涡这边、一下读在那边（2026-12-29 一击 CRITICAL 就这样记成了点空）：挪了窝还要接着在走才算
                            was, click["moved"] = click.get("moved"), view.cursor
                            moved = was is not None and abs(view.cursor - was) > 1.0
                        missed = moved or t - doubt[0] > cfg["doubt_wait"]
                    else:
                        missed = event == "miss"
                    if missed:
                        # 瞄的是蓝区、字出来时蓝区锁着：点在灰块上了，游戏出的是「BLOCK」（白字、没有光晕，和 MISS 分不开）。
                        # 这是出手后才锁上的，不算打错
                        barred = [s for name in ("teeth", "shell") for s in view.units.get(name, [])] + list(view.unknown)
                        near = cfg["block_near"]
                        on_bar = any(a - near <= click["x"] <= b + near for a, b in barred)   # 落点挨着牙口、贝壳：点在它上面了，出的也是 BLOCK
                        on_bar = on_bar or doubt is not None and any(a + 4 < doubt[1] < b - 4 for a, b in click["barred"])       # 影子留在贝壳里的也是
                        said, verdict = ("block", None) if on_bar or (click["zone"] == "blue" and "lock" in view.units) else ("miss", "bad")
                        stats[said] += 1
                        if verdict:
                            stats[verdict] += 1
                        self.loose_misses += bool(click["loose"])
                        self.ball_fails += click["zone"] == "ball"
                        self.over_fails += bool(click.get("over"))
                        if click["zone"] == "yellow" and said == "miss":
                            self.yellow_result(False)
                            self.outer_result(click["tier"], False, click["steady"])
                        if cfg["keep_taps"]:
                            keep_shot(click)
                            io.sample(img, "res", {"text": said, "verdict": verdict, "aim_x": click["x"]})
                        queue.append({"k": "res", "got": line["got"], "text": said, "zone": click["zone"],
                                      "verdict": verdict, "aim_x": _r(click["x"], 1)})
                        click = None
                    elif doubt is None and t > click["until"]:
                        stats["no_text"] += 1
                        queue.append({"k": "res", "got": line["got"], "text": None, "zone": click["zone"],
                                      "verdict": None, "aim_x": _r(click["x"], 1)})
                        self.loose_misses += bool(click["loose"])
                        self.ball_fails += click["zone"] == "ball"
                        self.over_fails += bool(click.get("over"))
                        keep_shot(click)
                        io.sample(img, "no_text")
                        click = None
                    else:
                        # 还没见分晓：不出第二击，但这一帧没出字、游标还在走，照常拿来修模型——
                        # 落点时刻要靠离它最近的几帧来定，才不受出手前速度估得准不准的影响
                        if not fed:
                            by_clock()               # 只拿来修模型，不拿来判「停住了没有」：真打中了游标会露面，算出来的停住也可能是游戏卡了一下
                            rnd.add(view, t)
                        line["wait"] = "text"
                        continue

                # —— 修模型 ——
                lead = self.lead()
                self.carry.reach = self.delay.value() + lead + grab_cost + cfg["commit_slack"] + cfg["act_lead"]
                if not fed and not click:
                    check_gleam()
                    by_clock()
                if not fed and rnd.add(view, t) == "still":
                    line["wait"] = "still"
                    self.beat.cut()
                    continue
                if self.tempo is not None:
                    # 量过几个回合、知道游戏跑得满，才拿来对表：跑不满时游标快慢没个准，越对越歪
                    sure = view.cursor is not None and not view.coarse and len(self.carry.paces) >= 3 and self.carry.pace() >= 0.97
                    if not sure or rnd.frames == 1:
                        self.beat.cut()
                    if sure and self.beat.add(t, view.cursor, self.carry.known[0] * self.carry.pace()):
                        self.tempo = Tempo(self.tempo.origin, self.tempo.plan, self.beat.wait)       # 下一帧起照新的算（rnd.retime）
                        line["beat"] = _r(self.beat.wait)
                if rnd.frames == 1 and cfg["keep_taps"] == "all":
                    io.sample(img, "round")          # 每回合头一帧：这一回合色区怎么摆的。事后看「该打黄区没打」「没来得及出手」用
                v, v_err = rnd.speed()
                line.update({"rnd": stats["rounds"], "n": rnd.frames, "v": _r(v, 1), "ve": _r(v_err, 1),
                             "meas": rnd.measured, "shrink": [_r(r, 1) for r in rnd.rates()], "mid": _r(rnd.middle(), 1),
                             "w0": _r(self.carry.width0(), 1),
                             "lost": bool(rnd.lost),
                             **({"fore": _r(rnd.lo + rnd.fore[1], 1)} if rnd.fore and not rnd.cur else {}),      # 头一眼读到的游标靠前太多，没信（见 early）
                             **({"vr": _r(rnd.raw[0], 1)} if cfg["speed_blend"] and rnd.raw else {}),
                             "miss": _r(self.carry.miss, 1)})
                if rnd.yellow_filled:
                    line["yfill"] = [_r(rnd.yellow[0], 1), _r(rnd.yellow[1], 1)]   # 黄区只看到一头，按这条鱼的宽度补全的

                # —— 游标看不见、又没被挡着（隐形指针）：改成盲推。别的鱼，回合一开头就被墨、牙口盖着、一眼没见到的，知道几时开始就也按它推 ——
                unmet = not rnd.cur and rnd.told is not None and self.carry.regular
                if cfg["blind_after"] is not None and (self.skills is None or "blind" in self.skills or unmet) and view.cursor is None and rnd.blind is None and view.bar:
                    since = rnd.seen_t if rnd.cur else rnd.origin[0] if rnd.origin else None
                    x = rnd.expect(t)
                    if since is not None and x is not None and t - since >= cfg["blind_after"]:
                        cover = [s for name in ("ink", "shell", "teeth", "freeze", "tornado") for s in view.units.get(name, [])]
                        if unmet or not any(a - 8 <= x <= b + 8 for a, b in cover + list(view.unknown)):
                            rnd.go_blind()
                if rnd.blind is not None:
                    line["blind"] = _r(rnd.blind, 1)     # 盲推中：起点不准折成的像素（0 是本回合见过游标、从那几帧接着推的）

                # —— 技能单元加条件 ——
                limits = Limits()
                for unit in self.units:
                    if unit.name in view.units:
                        unit.rule(view.units[unit.name], limits)
                limits.blocked.extend(view.unknown)
                self.yellow_risks(limits)
                loose = self.loosened(limits, t)
                if not loose:
                    limits.squeeze = None            # 瞄正中硬点是放宽的一部分：没在放宽（没开、或落空够多次收回了）就不用
                if rnd.blind is not None:            # 盲推：瞄正中硬点的那几档都不用，黄区留得出余量（或偏出去在蓝区里）才打
                    limits.squeeze = limits.squeeze_yellow = limits.squeeze_thin = None
                if (view.units or view.unknown) and view.ring:
                    sample(img, "skill", t)          # 圆圈已经没了的那几帧不留：钓上后的浪花也会被认成技能

                delay, spread = self.delay.value(), self.delay.spread()
                now = io.now()
                cold = len(self.delay.samples) < cfg["delay_warm"] or 0 < cfg["cold_after"] <= self.idle

                # —— 绿区（见 hold_try）：来得及就按住、松开，这一回合别的不点 ——
                rnd.green = view.units.get("hold", rnd.green)
                limits.grips, limits.held = rnd.green or [], self.held()
                plan = None if cold or cfg["watch"] or not cfg["hold_try"] else self.hold_plan(rnd, view, now, delay)
                ball = self.pop_plan(rnd, now, delay + lead, plan[-1]) if plan else None       # 按下之前顺路点得破泡泡球就先点它
                if plan and not ball:
                    on, off, touch, x0, x1, over, _ = plan
                    line["hold"] = [_r(on - begin, 4), _r(off - begin, 4)]
                    self.approach(io, on)
                    if on - now > grab_cost + cfg["commit_slack"]:
                        line["wait"] = "hold"
                        continue
                    io.sleep_until(on)
                    if io.stopping():
                        return done("stopped")
                    sample(img, "hold", t)
                    t_down, t_held, t_submit, t_done, ok = io.press(off, 0.0, watch=True)      # 在录像的话，按住的时候接着取帧：正好要看这一段
                    stats["holds"] += 1
                    stats["overs"] += over
                    rnd.tapped = True
                    aim = t_submit + touch
                    queue.append({"k": "hold", "want": [_r(on - begin, 4), _r(off - begin, 4)], "down": _r(t_down - begin, 4), "held": _r(t_held - begin, 4),
                                  "up": _r(t_submit - begin, 4), "done": _r(t_done - begin, 4), "ok": bool(ok), "ends": rnd.green, "x": [_r(x0, 1), _r(x1, 1)], **({"over": True} if over else {}),
                                  **self.window(io)})
                    click = {"submit": t_submit, "aim": aim, "zone": "hold", "over": over, "x": x1, "loose": False, "shot": None, "barred": [], "squeezed": False,
                             "tier": None, "steady": False, "until": aim + cfg["text_wait"] * spread + cfg["text_for"] + grab_cost}
                    io.sleep_until(aim + 0.5 * cfg["text_for"] - cfg["frame_at"] * grab_cost)
                    continue

                # —— 选 ——
                # 现在动手最早能落下的时刻要再晚 lead（先按下、按住），所以往后找的起点、往后推的时长都带上它；delay 本身只管「出手 → 判定」
                pick = rnd.choose(now, delay + lead, spread, limits, self.cycle(), cfg["k"],
                                  reach=delay + lead + grab_cost + cfg["commit_slack"] + cfg["act_lead"], cold=cold)
                rnd.starved = rnd.starved or "no_margin" in (pick.miss_blue, pick.miss_yellow)
                soonest = [c for c in (pick.t_blue, pick.t_yellow) if c is not None]
                # 冷启动时瞄的是蓝区正中、不是最早能点中的那一刻，算进来会把回合周期估大
                if soonest and not cold and not rnd.first_done and rnd.start_time() is not None:
                    rnd.first_done = True
                    self.firsts = (self.firsts + [max(0.0, min(soonest) - rnd.start_time())])[-cfg["cycle_keep"]:]
                ball = ball or (None if cold or cfg["watch"] else self.pop_plan(rnd, now, delay + lead, pick.t))
                pick = ball or pick
                submit = None if pick.t is None else pick.t - delay          # 出手（点一下，或松开）的时刻
                commit = None if submit is None else submit - lead           # 动手的时刻：先按下的话要提前这么多
                wait = commit is not None and commit - now > grab_cost + cfg["commit_slack"]
                then = "none" if pick.zone is None else "watch" if cfg["watch"] else "look" if wait else "tap"
                queue.append({"k": "pick", "at": _r(now - begin, 4), "zone": pick.zone, "why": pick.why, "then": then,
                              "t": _r(None if pick.t is None else pick.t - begin, 4), "x": _r(pick.x, 1),
                              "t_blue": _r(None if pick.t_blue is None else pick.t_blue - begin, 4),
                              "t_yel": _r(None if pick.t_yellow is None else pick.t_yellow - begin, 4),
                              "miss_blue": pick.miss_blue, "miss_yel": pick.miss_yellow,
                              "m_blue": _r(pick.margin_blue, 1), "m_yel": _r(pick.margin_yellow, 1),
                              "w_blue": _r(pick.width_blue, 1), "w_yel": _r(pick.width_yellow, 1),
                              "cycle": _r(pick.cycle), "k_cycles": pick.k, "left": _r(pick.left), "cold": pick.cold,
                              **({"blind": True} if rnd.blind is not None else {"clock": True} if "clock" in line else {}),
                              "delay": _r(delay, 4), "spread": _r(spread, 4), "blocked": limits.blocked or None,
                              **({"lead": _r(lead, 4)} if lead else {}),
                              **({"backed": True} if pick.backed and pick.zone == "yellow" else {}),
                              **({"squeezed": True} if pick.squeezed else {}),
                              **({"away": _r(pick.away, 1)} if pick.away is not None and pick.zone == "blue" else {}),
                              **({"gripped": True} if pick.gripped and pick.zone == "blue" else {}),
                              **({"tier": pick.tier} if pick.tier else {}),
                              **({"outer": limits.outer} if limits.outer < 1.0 else {}),
                              **({"margin_y": pick.margin_y} if pick.margin_y != pick.margin_x else {}),
                              **({"margin_x": pick.margin_x} if loose else {})})
                if then in ("look", "tap"):
                    self.approach(io, commit)
                if then != "tap":
                    continue
                io.sleep_until(commit)
                if io.stopping():
                    return done("stopped")
                shot = None
                if cfg["keep_taps"]:
                    shot = (img, {"x": pick.x, "zone": pick.zone, "why": pick.why, "blue": view.blue,
                                  "yellow": view.yellow, "cursor": view.cursor})
                    if cfg["keep_taps"] != "bad":
                        io.sample(img, "tap", shot[1])
                        shot = None                      # 已经留了；"bad" 时先攥着，等结果出来不对再留
                pressed = {}
                if cfg["press_hold"] is None:
                    t_submit, t_done, ok = io.tap()
                    self.tap_costs = (self.tap_costs + [t_done - t_submit])[-cfg["delay_keep"]:]
                else:
                    # 先按下、到点松开：出手时刻（t_submit）是松开那一刻。按下那一步实际用了多久记下来，下一击按它提前
                    t_down, t_held, t_submit, t_done, ok = io.press(submit, cfg["press_hold"])
                    self.press_costs = (self.press_costs + [t_held - t_down])[-cfg["delay_keep"]:]
                    pressed = {"down": _r(t_down - begin, 4), "held": _r(t_held - begin, 4), "want": _r(submit - begin, 4),
                               **self.window(io)}
                stats["balls" if pick.zone == "ball" else "taps"] += 1
                stats["blind"] += rnd.blind is not None or "clock" in line
                rnd.tapped = True
                if pick.zone == "yellow":
                    tiers.add(pick.tier or "backed")
                    stats["yel"] += 1
                    stats["squeezed"] += bool(pick.squeezed)
                aim = t_submit + delay
                queue.append({"k": "tap", "submit": _r(t_submit - begin, 4), "done": _r(t_done - begin, 4),
                              "ok": bool(ok), "zone": pick.zone, "aim": _r(aim - begin, 4), "x": _r(pick.x, 1), **pressed})
                if ok:
                    for unit in self.units:
                        unit.struck(t_submit, view.cursor, pick.x)
                    click = {"submit": t_submit, "aim": aim, "zone": pick.zone, "x": pick.x, "loose": loose, "shot": shot,
                             "barred": [span for name in ("shell", "teeth") for span in view.units.get(name, [])],
                             "squeezed": pick.squeezed and pick.zone == "yellow", "tier": pick.tier if pick.zone == "yellow" else None,
                             "steady": rnd.steady,
                             "until": aim + cfg["text_wait"] * spread + cfg["text_for"] + grab_cost}
                    # 判定字只停留一小会儿：让下一帧正好在它停留的正中间返回，别让两帧一前一后把它夹过去。
                    # 冷启动时 delay 不准、算不出「正中间」：一帧接一帧地取，并且隔一击错开半个字长，免得每次都夹过去
                    if not cold:
                        io.sleep_until(aim + 0.5 * cfg["text_for"] - cfg["frame_at"] * grab_cost)
                    elif stats["taps"] % 2 == 0:
                        io.sleep_until(io.now() + 0.5 * cfg["text_for"])
            finally:
                flush(line)
                prev_t = t
