# -*- coding: utf-8 -*-
"""Pipeline 动态管理器 —— 运行时改写 / 还原 MaaFramework 管线节点。"""

import copy
import json
import re

from maa.agent.agent_server import AgentServer
from maa.custom_action import CustomAction
from maa.context import Context

import utils
from recognition.counter import TAG_STORE

__version__ = "2.2.0"

# ==============================================================================
# Pipeline 动态管理器  v2.2.0
# ==============================================================================
# 提供两个 Custom Action：
#
#   PatchPipeline    运行时改写节点参数，并自动登记还原点
#   RestorePipeline  把改过的节点还原回去
#
# ------------------------------------------------------------------------------
# 设计要点：为什么不用手写 origin
# ------------------------------------------------------------------------------
# 旧版要求调用方在 JSON 里手抄一份 "origin"（原值）用于还原。这有三个问题：抄错了
# 无人校验；抄的是磁盘上的静态值，而运行时真实生效的值还叠加了 UI 选项覆盖；节点改了
# 之后 origin 不会跟着改。
#
# 本版改为：打补丁前后各向框架查询一次节点的**当前定义**，两次结果做差，差出来的部分
# 就是还原点。框架是唯一权威 —— 取值、V1/V2 格式转译、字段合并全部由它完成，本模块
# 只做纯字典比较。调用方一个字都不用写。
#
# ------------------------------------------------------------------------------
# 关于写法：V1 / V2 都行
# ------------------------------------------------------------------------------
# 下面的示例用 V1 扁平写法（recognition / action 直接是字符串，参数摊在节点顶层），
# 因为这是本项目的习惯。但**两种写法本模块都吃**：
#
#   V1  "My_Patch": { "action": "Custom", "custom_action": "PatchPipeline",
#                     "custom_action_param": {...} }
#   V2  "My_Patch": { "action": { "type": "Custom",
#                                 "param": { "custom_action": "PatchPipeline",
#                                            "custom_action_param": {...} } } }
#
# patch 内容同理 —— 写 V1 的 "expected": [...]，或写 V2 的
# "recognition": {"param": {"expected": [...]}}，都可以。框架自己完成转译，本模块
# 不解析这些字段，只把补丁原样交给框架。
#
# ── 怎么读下面的示例 ──
# 每个示例都是能直接放进 pipeline 的完整节点：节点名、action、custom_action、
# custom_action_param，外加 next 表示改完接着走哪。节点名都是占位名，换成你自己的。
#   · 没写 recognition 的节点就是 DirectHit：不识别，一轮到它就命中、执行动作。
#   · 用到当前识别框的示例（click 旁作用、$box 占位符）才写了 recognition —— 它们要的是
#     本节点识别到的框，没有就无从谈起。
#   · 延迟字段都省略了，按框架默认（pre_delay / post_delay 各 200ms）；不想要这段等待就
#     显式写 0。
#
# ------------------------------------------------------------------------------
# 1. 打补丁：一个节点
# ------------------------------------------------------------------------------
# "Boss_Prepare": {
#     "desc": "打 Boss 前把入口的识别超时放宽到 30 秒，再进入口",
#     "action": "Custom",
#     "custom_action": "PatchPipeline",
#     "custom_action_param": {
#         "target": "Battle_Entry",          // [必填] 目标节点名
#         "patch":  { "timeout": 30000 }     // [必填] 要改的字段，按平时写节点的写法写
#     },
#     "next": ["Battle_Entry"]
# }
#
# ------------------------------------------------------------------------------
# 2. 打补丁：一批节点用同一份补丁
# ------------------------------------------------------------------------------
# "Shop_SkipTwo": {
#     "desc": "这一轮不买 A、B 两件",
#     "action": "Custom",
#     "custom_action": "PatchPipeline",
#     "custom_action_param": {
#         "target": ["Node_A", "Node_B"],    // 数组
#         "patch":  { "enabled": false }
#     },
#     "next": ["Shop_List"]
# }
#
# 也可以用正则选目标（在框架已加载的节点名里搜，支持字符串或数组）：
#
# "Shop_SlowNet": {
#     "desc": "网络慢：所有购买节点的超时放宽到 5 秒",
#     "action": "Custom",
#     "custom_action": "PatchPipeline",
#     "custom_action_param": {
#         "target": { "regex": "^Shop_Buy_Item_\\d+$" },
#         "patch":  { "timeout": 5000 }
#     },
#     "next": ["Shop_List"]
# }
#
# ⚠️ 正则零命中 = 硬失败。宁可报错，也不要让"以为改了其实没改"悄悄溜过去。
#
# target 里还能写 "[Anchor]锚点名"（字符串或数组里都行），运行时解析成该锚点当前指向
# 的节点，用来对付「共享结束节点要改的是刚才跳进来的那个节点」这类场景。下面这个
# 结束节点被好几张卡共用；每张卡的入口节点都写了 "anchor": "CurCard"，所以锚点
# 指向的就是刚跑完的那一张：
#
# "Card_Done": {
#     "desc": "几张卡共用的收尾：把刚跑完的那张关掉，本轮不再进",
#     "action": "Custom",
#     "custom_action": "PatchPipeline",
#     "custom_action_param": {
#         "target": "[Anchor]CurCard",
#         "patch":  { "enabled": false }
#     },
#     "next": ["Card_List"]
# }
#
# ── 目标选择器的四种写法，按序判定一次、选中即定，不能既要还要 ──
#   ① 固定节点名   "Node_A" / ["Node_A", "Node_B"]
#   ② 锚点         "[Anchor]锚点名"   ← 单个名字，运行时才知道是谁
#   ③ 节点名正则   {"regex": "..."}   ← 在已加载节点名里搜一批
#   ④ 按表选       {"attach": "表节点", "value": "组名"}   ← 见第 3 节
# 锚点不支持正则：锚点名里写正则不会被当正则解释，只会拿去当锚点名查，查不到即跳过。
#
# 四者对「没选中任何节点」的处置也不同，别混：
#   · 锚点没指向任何节点  → 跳过该目标，发一条日志，不算失败（流程的正常状态）
#   · 表里没有要改的节点  → 什么都不改，发一条日志，不算失败（用户一项都没选，也是正常状态）
#   · 正则零命中          → 硬失败（配置错误）
#   · target 写成空字符串 → 硬失败（写了 target 却没写值，同样是配置错误，
#                            会落到下面「节点不存在」那条报错上）
#
# ------------------------------------------------------------------------------
# 3. 打补丁：按一张表分批改（attach 选择器）
# ------------------------------------------------------------------------------
# 场景：一组节点要分成几批先后开关，每个节点归哪一批由用户在界面上选。比如一份购物
# 清单分「必买」「有余才买」两档：先只开必买那批跑一遍，再只开另一批跑一遍。
#
# 把分组写成一张表，放在某个节点的 attach 里 —— 键是节点名，值是组名。表节点只放数据：
# 它不出现在任何 next 里，不会被执行，所以不需要 action。
#
# "Shop_Plan": {
#     "desc": "分组表：节点名 → 组名。只给 PatchPipeline 读，不接进流程",
#     "attach": {
#         "Shop_Item_A": "must",
#         "Shop_Item_B": "spare",
#         "Shop_Item_C": "must"
#     }
# }
#
# 表里的 Shop_Item_A / B / C 是预建好的普通节点，底稿都写 "enabled": false —— 没被哪一批
# 打开时，它们出现在 next 里也不会被识别。
#
# 两批各一个节点，选表里值等于 value 的那些键作为目标：
#
# "Shop_Pass_Must": {
#     "desc": "第一批：只开必买（A、C），表里其余的（B）关掉",
#     "action": "Custom",
#     "custom_action": "PatchPipeline",
#     "custom_action_param": {
#         "target": { "attach": "Shop_Plan", "value": "must" },   // 选中 A、C
#         "patch":  { "enabled": true },                          // 选中的打这一份
#         "rest":   { "enabled": false }                          // [可选] 表里其余的（B）打这一份
#     },
#     "next": ["Shop_Sweep"]
# },
# "Shop_Pass_Spare": {
#     "desc": "第二批：只开有余才买（B）；上一批的 A、C 落进 rest 被关掉",
#     "action": "Custom",
#     "custom_action": "PatchPipeline",
#     "custom_action_param": {
#         "target": { "attach": "Shop_Plan", "value": "spare" },  // 选中 B
#         "patch":  { "enabled": true },
#         "rest":   { "enabled": false }
#     },
#     "next": ["Shop_Sweep"]
# },
# "Shop_Sweep": {
#     "desc": "两批共用的清单：当下开着的那几项才会被识别",
#     "next": ["Shop_Item_A", "Shop_Item_B", "Shop_Item_C", "Shop_Sweep_End"]
# }
#
# 第二批的 rest 顺手关掉了第一批，所以两批之间不用再单独写一个「全部关掉」的节点。
# 两批怎么先后接起来（比如由一个派活节点依次跳进 Shop_Pass_Must、Shop_Pass_Spare）
# 是业务流程的事，本模块只管开关。
#
# 不写 value = 选中表里全部键。这时没有「其余」可言，不能配 rest：
#
# "Shop_Pass_Off": {
#     "desc": "收尾：表里的节点全部关掉",
#     "action": "Custom",
#     "custom_action": "PatchPipeline",
#     "custom_action_param": {
#         "target": { "attach": "Shop_Plan" },
#         "patch":  { "enabled": false }
#     },
#     "next": ["Shop_Leave"]
# }
#
# ── 为什么键是节点名、值是组名，不反过来 ──
# 界面选项往 attach 里注入时，只有 attach 的**第一层键**会合并，键下面的值是整个替换。
# 写成 { "must": ["Shop_Item_A", "Shop_Item_C"] }，两个选项各往 "must" 里写一件，结果只剩
# 后写的那件；写成 { "Shop_Item_A": "must", "Shop_Item_C": "must" }，每个选项只写自己那一个
# 键，互不覆盖。换组也只是改一个键的值，正好用上「子选项覆盖父选项」的顺序。
# 下面是 interface.json 里两个选项的 case：
#
# // 多选框里勾上 A（默认归「有余才买」）
# { "name": "Item_A",
#   "pipeline_override": { "Shop_Plan": { "attach": { "Shop_Item_A": "spare" } } } }
# // A 下面的子开关选「必买」
# { "name": "Yes",
#   "pipeline_override": { "Shop_Plan": { "attach": { "Shop_Item_A": "must" } } } }
#
# 没选的节点根本不在表里，哪一批都不碰它，保持资源里写的原值（通常是 enabled: false）。
#
# ── 几条规则 ──
#   · 组名按「类型和值都相等」比较：表里写 1、value 写 true，不算同一组。
#   · 表里每个键都必须是已有节点，否则硬失败（多半是名字拼错）。键按原样当节点名，
#     不解析 [Anchor]。
#   · 表节点不存在 → 硬失败；表节点存在但 attach 为空 → 什么都不改（见上面的处置表）。
#   · 不能配 create：表里写的必须是预建好的节点。
#   · rest 只能配这种选择器，而且必须写了 value。
#   · 改过的节点照常登记还原点，RestorePipeline 按节点名或 "*" 还原。
#     RestorePipeline 本身不认 attach 选择器。
#
# ------------------------------------------------------------------------------
# 4. 打补丁：每个节点各自不同的补丁
# ------------------------------------------------------------------------------
# target + patch 是「同一份补丁打到一批节点」。如果每个节点要改的东西不一样，用 patches：
#
# "Mode_Hard": {
#     "desc": "切到困难模式：三个节点各改各的",
#     "action": "Custom",
#     "custom_action": "PatchPipeline",
#     "custom_action_param": {
#         "patches": {
#             "Node_A":          { "next": ["Node_X"] },
#             "[Anchor]CurCard": { "enabled": false },   // 键同样认锚点
#             "Node_B":          { "timeout": 3000 }
#         }
#     },
#     "next": ["Node_A"]
# }
#
# 键的解析规则是 target 的前两种（固定节点名 / 锚点二选一）—— patches 的键**不支持正则，
# 也不支持 attach 选择器**：这两种都是"一个补丁打一批节点"，那正是 target+patch 的活。
# rest 同理不能配 patches。
#
# 之所以要有这个形态：一个节点只能有一种 action，没法靠"多写几个节点"来表达。
# target+patch 与 patches 同时出现 = 硬失败（意图不明，不猜）。
#
# ------------------------------------------------------------------------------
# 5. 还原
# ------------------------------------------------------------------------------
# "Battle_Leave": {
#     "desc": "离开战斗前，把 Boss_Prepare 放宽的超时还原",
#     "action": "Custom",
#     "custom_action": "RestorePipeline",
#     "custom_action_param": {
#         "target": "Battle_Entry"
#         // 多个："target": ["Node_A", "Node_B"]
#         // 全部："target": "*"        本次任务里改过、登记了还原点的所有节点
#     },
#     "next": ["Main_Menu"]
# }
#
# 什么时候需要还原：被改的节点还会被别的入口再走一遍时。只在本模块里用、任务结束就
# 不再走的，不必还原 —— 任务结束时框架会自动丢弃所有运行时改写（见第 9 节）。
#
# 还原点由 PatchPipeline 自动登记，采用「先到先得」：同一节点被反复打补丁时，还原点
# 始终是**第一次打补丁之前**的状态。
#
# 还原本身是幂等的 —— 目标不在账本里（没被改过 / 已经还原过）只发一条告警，不算失败。
#
# 如果某次改写是一次性的、压根不打算还原，可以在 PatchPipeline 一侧关掉登记：
#
# "Boss_Prepare_Once": {
#     "action": "Custom",
#     "custom_action": "PatchPipeline",
#     "custom_action_param": {
#         "target": "Battle_Entry",
#         "patch":  { "timeout": 30000 },
#         "backup": false                    // 默认 true。false = 不登记还原点
#     },
#     "next": ["Battle_Entry"]
# }
#
# ⚠️ backup: false 的节点不进账本 —— RestorePipeline 点名还原它，会落到「账本中无还原点，
#    已跳过」那条告警；"*" 批量还原也不会覆盖它。它只随任务结束由框架自动失效。
#    这个开关只影响账本，不影响补丁本身，补丁照打不误。
#
# （注意别和旧版 RestoreNode 的同名参数搞混：那个 backup 是「还原时手工传一份备份数据
#  进来」，语义相反，已随旧 API 一并废弃，迁移脚本遇到会丢弃并告警。）
#
# ------------------------------------------------------------------------------
# 6. 旁作用：顺手清计数器、顺手清命中次数、顺手点一下
# ------------------------------------------------------------------------------
# 两个动作都支持。同样是因为一个节点只能有一种 action —— 想「改参数 + 点一下 +
# 清计数器」，不做成参数就得拆三个节点。
#
# 下面这个节点先认出「再来一次」按钮，改完参数、清完计数，顺手点它。click 点的是本节点
# 识别到的框，所以要给它配一个真正的识别（这里用模板匹配）；没有有效识别框时配 click
# 会硬失败。
#
# "Battle_Again": {
#     "desc": "认到「再来一次」：放宽入口超时、清计数，然后点下去",
#     "recognition": "TemplateMatch",
#     "template": "battle/again.png",
#     "action": "Custom",
#     "custom_action": "PatchPipeline",
#     "custom_action_param": {
#         "target": "Battle_Entry",
#         "patch":  { "timeout": 30000 },
#         "reset_tags": ["Battle_Count"],            // 把这些计数器清零
#         "clear_hit_count": ["Battle_Retry"],       // 把这些节点的 max_hit 命中次数清零
#         "click": {}                                // 点当前识别框中心
#         // "click": { "offset": [10, 20, 40, 40] } // 或点 [识别框左上角+dx+dy] 起、w×h 的区域中心
#     },
#     "next": ["Battle_Entry"]
# }
#
# reset_tags 与 clear_hit_count 清的不是同一种东西：
#   · reset_tags      清本模块配套的计数器（recognition/counter.py 的 TAG_STORE）。
#   · clear_hit_count 清框架自己记的命中次数。节点的 max_hit 用完后会被跳过，清零后它在
#                     同一任务里又能命中 —— 比如一个「最多补点 3 次」的公共节点，每换一件
#                     东西都要重新给满 3 次。只清次数，不改节点的 max_hit 配置。
#     节点名可以写 "[Anchor]锚点名"（锚点没指向节点就跳过）；节点不存在则硬失败。
#
# 执行顺序：reset_tags → clear_hit_count → 补丁 / 还原 → click。
#
# ------------------------------------------------------------------------------
# 7. 新建节点
# ------------------------------------------------------------------------------
# 补丁也可以凭空造一个资源里不存在的节点，但必须显式声明 —— 因为「节点名拼错」和
# 「打算新建」在接口层长得一模一样，不声明就无从区分：
#
# "Make_TmpClick": {
#     "desc": "临时造一个点固定位置的节点，再跳过去",
#     "action": "Custom",
#     "custom_action": "PatchPipeline",
#     "custom_action_param": {
#         "target": "Tmp_Node",
#         "create": true,                    // 不写 = 节点不存在即报错
#         "patch":  { "recognition": "DirectHit", "action": "Click", "target": [1, 2, 3, 4] }
#     },
#     "next": ["Tmp_Node"]
# }
#
# 新建的节点没有"原状"可还原，因此不进账本；任务结束时框架会自动清掉它。
#
# ⚠️ create 对**锚点目标一律无效**（写了也不生效，直接报错）。锚点指向的必然是流程里
#    刚跑过的既有节点，解析出来却查无此节点，只能是上游 anchor 登记的名字写错了 ——
#    此时若允许 create，就会凭空造一个同名空节点把错误盖住：补丁打在谁也不引用的
#    节点上，动作还返回成功，你想改的那个节点毫发无损。这类问题极难查，故禁掉。
#
# ------------------------------------------------------------------------------
# 8. 占位符：$box / $self / $caller
# ------------------------------------------------------------------------------
# 可以出现在 patch 里的任意位置（不限于某个字段）：
#
#   "$box"     整条替换成当前识别框 [x, y, w, h]
#   "$self"    子串替换成"正在被改的那个节点的名字"（配合正则选择器时有用）
#   "$caller"  子串替换成 caller 参数的值，需要在参数里显式写 "caller": "本节点名"
#
# 下面这个节点先认出敌方区域，再把所有 Enemy_* 节点的识别范围收进这个框，并让它们
# 认完跳回自己。$box 取的是本节点识别到的框，所以同样要配一个真正的识别；没有有效
# 识别框时用 $box 会硬失败：
#
# "My_Entry_Node": {
#     "desc": "认到敌方区域：Enemy_* 只在这个框里认，认完跳回本节点",
#     "recognition": "TemplateMatch",
#     "template": "enemy_area.png",
#     "action": "Custom",
#     "custom_action": "PatchPipeline",
#     "custom_action_param": {
#         "caller": "My_Entry_Node",
#         "target": { "regex": "^Enemy_.*$" },
#         "patch":  { "roi": "$box", "next": ["[JumpBack]$caller"] }
#     },
#     "next": ["Enemy_A", "Enemy_B"]
# }
#
# ------------------------------------------------------------------------------
# 9. 三个容易踩的坑
# ------------------------------------------------------------------------------
# (1) 数组是整体替换，不是逐元素合并。
#     想改 "all_of" 里第 0 个元素的 roi，必须把整个 all_of 数组写全，只写第 0 个会
#     让其余元素消失。（把条件写成外置节点、在 all_of 里只放节点名，就能绕开这点 ——
#     那时 roi 是被引用节点的一级字段，直接 patch 即可。）
#
# (2) custom_action_param / custom_recognition_param 是整体替换。
#     框架不理解这两个字段的内部结构，所以不做合并。补丁里带上它们就必须写全量，
#     只写想改的那一个键会让其余键丢失。
#
# (3) 补丁的作用范围是**单次任务**。
#     任务结束后框架会自动丢弃所有运行时改写，还原点账本也随之失效 —— 不需要、也
#     无法跨任务还原。
# ==============================================================================


class ConfigError(Exception):
    """调用方在 JSON 里写错了。硬失败走 on_error，不静默降级。"""


# ------------------------------------------------------------------------------
# 还原点账本
# ------------------------------------------------------------------------------
# 按**任务号**分桶：运行时改写本就随任务结束失效，隔离靠的就是这个键 —— 任务号由框架
# 的全局计数器发放（2000xxxxx 一路递增，跨 tasker 也不复用），别的任务的桶根本查不到，
# 不会把陈旧的还原点灌进一个没被改过的节点。
#
# ⚠️ 键里**不能**掺任何指针/地址。tasker 在这里没有可用的稳定身份：
#   - id(context.tasker)：binding 每次回调都新建 Context，Context.__init__ 又新建一个
#     Tasker 包装对象（maa/context.py::_init_tasker），拿到的是短命包装的地址；
#   - Tasker._handle：agent 模式下这是 MaaAgentServer 每次 MaaContextGetTasker 现分配的
#     **本地代理**地址，同样一次一变（宿主日志里那个恒定的 tasker_id 是宿主进程的指针，
#     不是 agent 侧的 _handle，别拿它当证据）。
# 两者都是小对象，地址会被回收复用 —— 于是绝大多数时候账本查不到、偶尔又撞上一个旧桶
# 还原出中间态，症状飘忽极难查。实测一次运行里同一任务连续拿到
# 9880 / 9c90 / 9f60 / a190 / 9f60 / 9880 / 95b0 七个不同的键。
#
# 多账号并行不需要在键里区分 tasker：每个实例是独立的 agent 进程，_LEDGERS 天然隔离。
#
# 注意 _LEDGERS 是 agent 进程里的普通全局 dict，框架不知道它的存在、也不会替我们清理：
# 框架只丢弃它自己那一半（任务结束时撤销 override）。所以任务一结束，对应的桶就变成了
# 谁也查不到的死数据，一直留到进程退出（_ledger() 里那次清理在现行框架下回收不到它，见那里）。
_LEDGERS: "dict[int, dict[str, dict]]" = {}

_MISSING = object()

# 框架对这两个字段是整体替换，不做合并 —— 它不理解里面的结构，所以不敢合并。
# 因此求差时**绝不能递归进去**：只改了其中一个键，也必须把整份旧值记下来，
# 否则还原时会把没改过的兄弟键一起抹掉。
_ATOMIC_KEYS = frozenset({"custom_action_param", "custom_recognition_param"})


def _ledger(argv: CustomAction.RunArg) -> dict:
    task_id = argv.task_detail.task_id
    # 嵌套 context.run_task() 里的动作看到的仍是所在顶层任务的号（框架另开的任务号只在
    # run_task 的返回值上，v5.14.3 实测），所以一个顶层任务连同它嵌套调起的共用一个桶。
    # 任务号只增不减，比自己大的桶在现行框架下不会出现，这次清理实际什么也不删；留着是防
    # 框架改成嵌套任务另报任务号——那时父任务再来就回收跑完的子任务的桶。不能写成 !=：
    # 子任务会删掉还在等它返回的父任务的桶。先后几个顶层任务的旧桶留到 agent 进程退出 ——
    # 只有调过本模块的任务才建桶，量级可忽略。
    for stale in [k for k in _LEDGERS if k > task_id]:
        del _LEDGERS[stale]
    return _LEDGERS.setdefault(task_id, {})


def _diff(before, after, prefix=()):
    """列出 before -> after 变化的叶子路径，返回 [(路径, 旧值)]。

    字典递归下去，其余类型（含数组）整体比较 —— 框架对数组就是整体替换。
    原子字段（见 _ATOMIC_KEYS）同样整体比较，不递归。
    """
    out = []
    atomic = bool(prefix) and prefix[-1] in _ATOMIC_KEYS
    if not atomic and isinstance(before, dict) and isinstance(after, dict):
        for key in set(before) | set(after):
            out += _diff(before.get(key, _MISSING), after.get(key, _MISSING), prefix + (key,))
    elif before is not _MISSING or after is not _MISSING:
        if before != after:
            out.append((prefix, before))
    return out


def _build_restore(before: dict, after: dict):
    """把 diff 结果反推成最小还原载荷。返回 (载荷, 被跳过的新增路径)。"""
    payload: dict = {}
    skipped = []
    for path, old in _diff(before, after):
        if old is _MISSING:
            # 补丁新增了原本不存在的字段 —— 没有"原状"可回退，交给任务结束时自动失效
            skipped.append(".".join(str(p) for p in path))
            continue
        cursor = payload
        for seg in path[:-1]:
            cursor = cursor.setdefault(seg, {})
        cursor[path[-1]] = old
    return payload, skipped


# ------------------------------------------------------------------------------
# 参数与占位符
# ------------------------------------------------------------------------------

def _parse_param(argv: CustomAction.RunArg) -> dict:
    raw = argv.custom_action_param
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw).strip())
    except json.JSONDecodeError as exc:
        raise ConfigError(f"custom_action_param 不是合法 JSON：{exc}") from None
    if not isinstance(parsed, dict):
        raise ConfigError(f"custom_action_param 必须是对象，实际是 {type(parsed).__name__}")
    return parsed


def _box_of(argv: CustomAction.RunArg):
    box = getattr(argv, "box", None)
    if not box or int(getattr(box, "w", 0)) <= 0 or int(getattr(box, "h", 0)) <= 0:
        return None
    return [int(box.x), int(box.y), int(box.w), int(box.h)]


def _resolve(data, node: str, caller: str, box):
    """把 patch 里的占位符替换掉。"""
    if isinstance(data, str):
        if data == "$box":
            if box is None:
                raise ConfigError(f"节点 [{node}] 的补丁用了 $box，但当前没有有效识别框")
            return list(box)
        if "$caller" in data and not caller:
            raise ConfigError(f"节点 [{node}] 的补丁用了 $caller，但参数里没写 caller")
        out = data.replace("$self", node)
        return out.replace("$caller", caller) if caller else out
    if isinstance(data, list):
        return [_resolve(x, node, caller, box) for x in data]
    if isinstance(data, dict):
        return {k: _resolve(v, node, caller, box) for k, v in data.items()}
    return data


ANCHOR_PREFIX = "[Anchor]"


def _resolve_anchor(context: Context, name: str) -> "str | None":
    """把 "[Anchor]锚点名" 解析成锚点当前指向的真实节点名；非该形式原样返回。

    配合上游节点的 anchor 字段自登记，让「共享结束节点」能精准操作「刚才是从哪个
    节点跳进来的」，即从哪进来就改哪个。

    锚点没指向任何节点时返回 None，调用方据此整个跳过这个目标 —— 补丁没有落点时
    什么都不做，好过拿字面量 "[Anchor]xxx" 去当节点名，那必然报节点不存在。
    """
    if not name.startswith(ANCHOR_PREFIX):
        return name

    anchor = name[len(ANCHOR_PREFIX):].strip()
    if not anchor:
        raise ConfigError(f"target {name!r} 带了 [Anchor] 前缀，但锚点名是空的")

    resolved = context.get_anchor(anchor)
    if not resolved:
        utils.mfaalog.debug(f"[PipelineManager] 🔗 锚点 [{anchor}] 未指向任何节点，跳过该目标")
        return None

    utils.mfaalog.debug(f"[PipelineManager] 🔗 [Anchor]{anchor} → [{resolved}]")
    return resolved


def _resolve_targets(context: Context, spec, *, allow_regex: bool) -> "list[tuple[str, bool]]":
    """解析目标选择器 → [(节点名, 是否由锚点解析而来), ...]。

    三种写法**按序判定一次、选中即定**，不能既要还要：
      ① 固定节点名     "Node_A" / ["Node_A", "Node_B"]
      ② 锚点           "[Anchor]锚点名"（可出现在数组元素里；不支持正则）
      ③ 节点名正则     {"regex": "^Shop_.*$"}
    锚点是「运行时才知道是谁」的单个名字，正则是「在已加载节点名里搜一批」，两者语义
    互斥 —— 锚点名里写正则不会被当正则解释，只会拿去当锚点名查，查不到即跳过。

    第二个返回值标记来源，供上游禁止「锚点目标 + create 新建节点」。

    第四种写法 ④ 按表选 {"attach": ...} 不走这里：它还要分出「其余」交给 rest，返回形状
    不同，由 PatchPipeline 先行截下、交给 _select_by_attach。能走到这里的 attach 选择器
    只可能来自 RestorePipeline，直接报错。

    空字符串**不在这里吞掉**：它是配置错误（写了 target 却没写值），原样放行到下游
    的「节点不存在」检查去报错。只有锚点未命中（_resolve_anchor 返回 None）才过滤，
    那是流程的正常状态。两者语义不同，别再用真值判断混为一谈。
    """
    if isinstance(spec, str):
        hit = _resolve_anchor(context, spec)
        return [] if hit is None else [(hit, spec.startswith(ANCHOR_PREFIX))]
    if isinstance(spec, list):
        if not spec:
            raise ConfigError("target 是空数组")
        out = []
        for x in spec:
            raw = str(x)
            hit = _resolve_anchor(context, raw)
            if hit is not None:
                out.append((hit, raw.startswith(ANCHOR_PREFIX)))
        return out
    if _is_attach_selector(spec):
        raise ConfigError("attach 选择器只能用在 PatchPipeline 的 target 上；RestorePipeline 请写节点名或 \"*\"")
    if isinstance(spec, dict) and "regex" in spec:
        if not allow_regex:
            raise ConfigError("RestorePipeline 的 target 不支持 regex，请写节点名或 \"*\"")
        raw = spec["regex"]
        patterns = [raw] if isinstance(raw, str) else list(raw)
        try:
            compiled = [re.compile(p) for p in patterns]
        except re.error as exc:
            raise ConfigError(f"target.regex 不是合法正则：{exc}") from None
        hit = [n for n in context.tasker.resource.node_list if any(c.search(n) for c in compiled)]
        if not hit:
            raise ConfigError(f"target.regex {patterns} 没有匹配到任何节点")
        return [(n, False) for n in hit]
    raise ConfigError(
        f"target 必须是节点名 / 数组 / {{\"regex\": ...}} / {{\"attach\": ...}}，实际是 {spec!r}"
    )


_ATTACH_SPEC_KEYS = frozenset({"attach", "value"})


def _is_attach_selector(spec) -> bool:
    return isinstance(spec, dict) and "attach" in spec


def _select_by_attach(context: Context, spec: dict) -> "tuple[list[str], list[str], bool]":
    """④ 按表选 → (选中的节点, 表里其余的节点, 是否写了 value)。

    表是某个节点 attach 里的 {节点名: 组名}。键是节点名而不是组名，是因为界面选项往
    attach 注入时只有第一层键合并（见文件头第 3 节）。

    组名按「类型和值都相等」比较：Python 里 1 == True，不加类型判断，表里写 1 与
    value 写 true 会被当成同一组。

    表里的键必须全是已有节点 —— 表通常由界面选项注入，键拼错时硬失败，好过默默少改
    一项。表为空是正常状态（用户一项都没选），返回两个空列表，由调用方记日志放行。
    """
    extra = set(spec) - _ATTACH_SPEC_KEYS
    if extra:
        raise ConfigError(f"attach 选择器只认 attach / value 两个键，多出了 {sorted(extra)}")

    table = spec["attach"]
    if not isinstance(table, str) or not table:
        raise ConfigError(f"target.attach 必须是表节点的名字（非空字符串），实际是 {table!r}")

    has_value = "value" in spec
    value = spec.get("value")
    if has_value and (value is None or isinstance(value, (list, dict))):
        raise ConfigError(f"target.value 必须是字符串 / 数字 / 布尔，实际是 {value!r}")

    data = context.get_node_data(table)
    if data is None:
        raise ConfigError(f"表节点 [{table}] 不存在")
    rows = data.get("attach") or {}
    if not isinstance(rows, dict):
        raise ConfigError(f"表节点 [{table}] 的 attach 不是对象，实际是 {type(rows).__name__}")

    missing = [name for name in rows if context.get_node_data(name) is None]
    if missing:
        raise ConfigError(f"表节点 [{table}] 的 attach 里有不存在的节点（名字拼错？）: {missing}")

    selected, rest = [], []
    for name, group in rows.items():
        hit = not has_value or (type(group) is type(value) and group == value)
        (selected if hit else rest).append(name)
    return selected, rest, has_value


def _targets(context: Context, spec, *, allow_regex: bool) -> "list[str]":
    """只取节点名。RestorePipeline 用 —— 它按账本还原，不关心目标是怎么解析出来的。"""
    return [n for n, _ in _resolve_targets(context, spec, allow_regex=allow_regex)]


# ------------------------------------------------------------------------------
# 旁作用
# ------------------------------------------------------------------------------

def _side_reset_tags(params: dict) -> None:
    raw = params.get("reset_tags")
    if not raw:
        return
    tags = raw if isinstance(raw, list) else [raw]
    for tag in tags:
        TAG_STORE[tag] = 0
    utils.mfaalog.debug(f"[PipelineManager] 🧹 [旁作用] 计数器已清零: {list(tags)}")


def _side_clear_hit_count(context: Context, params: dict) -> None:
    """清框架记的命中次数（max_hit 用的那个），不碰节点的 max_hit 配置。

    与独立动作 ClearNodeHitCount 功能重合是有意的（同 reset_tags 与 ResetTag）：要搭车时
    用这个参数，要独立节点时用那个动作。区别在失败语义 —— 这里沿用本模块的规矩，节点
    不存在就硬失败；ClearNodeHitCount 只记日志、恒返回成功。
    """
    raw = params.get("clear_hit_count")
    if not raw:
        return
    names = raw if isinstance(raw, list) else [raw]
    cleared = []
    for raw_name in names:
        if not isinstance(raw_name, str) or not raw_name:
            raise ConfigError(f"clear_hit_count 里的节点名必须是非空字符串，实际是 {raw_name!r}")
        node = _resolve_anchor(context, raw_name)
        if node is None:
            continue        # 锚点没指向任何节点 → 跳过该项（已在解析处记日志）
        if context.get_node_data(node) is None:
            raise ConfigError(f"clear_hit_count 的节点 [{node}] 不存在")
        if not context.clear_hit_count(node):
            raise RuntimeError(f"节点 [{node}] 的命中次数没能清零（框架返回失败）")
        cleared.append(node)
    if cleared:
        utils.mfaalog.debug(f"[PipelineManager] 🧹 [旁作用] 命中次数已清零: {cleared}")


def _side_click(context: Context, argv: CustomAction.RunArg, spec) -> None:
    if spec is None:
        return
    box = _box_of(argv)
    if box is None:
        raise ConfigError("声明了 click 旁作用，但当前没有有效识别框")
    x, y, w, h = box
    offset = (spec or {}).get("offset") if isinstance(spec, dict) else None
    if offset:
        if not isinstance(offset, list) or len(offset) != 4:
            raise ConfigError(f"click.offset 必须是 4 元数组 [dx, dy, w, h]，实际是 {offset!r}")
        dx, dy, ow, oh = (int(v) for v in offset)
        cx, cy = x + dx + ow / 2, y + dy + oh / 2
    else:
        cx, cy = x + w / 2, y + h / 2
    context.tasker.controller.post_click(int(cx), int(cy))
    utils.mfaalog.debug(f"[PipelineManager] 🖱️ [旁作用] 点击 ({int(cx)}, {int(cy)})")


# ------------------------------------------------------------------------------
# PatchPipeline
# ------------------------------------------------------------------------------

@AgentServer.custom_action("PatchPipeline")
class PatchPipeline(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            params = _parse_param(argv)
            _side_reset_tags(params)
            _side_clear_hit_count(context, params)

            has_pairs = "patches" in params
            has_single = "target" in params or "patch" in params
            if has_pairs and has_single:
                raise ConfigError("target/patch 与 patches 不能同时出现，请二选一")
            if "rest" in params and (has_pairs or not _is_attach_selector(params.get("target"))):
                raise ConfigError("rest 只能配 attach 选择器：target 写成 {\"attach\": 表节点, \"value\": 组名}")

            if has_pairs:
                pairs = params["patches"]
                if not isinstance(pairs, dict) or not pairs:
                    raise ConfigError("patches 必须是非空的 {节点名: 补丁} 对象")
                # 键同样过锚点解析 —— 与 target 写法保持一致的能力，别让两种写法一个
                # 认 "[Anchor]xxx" 一个不认（不解析的话，配上 create 会静默新建一个
                # 名字真就叫 "[Anchor]xxx" 的垃圾节点，补丁全打空）。
                plan = []
                for raw_name, sub in pairs.items():
                    raw_name = str(raw_name)
                    hit = _resolve_anchor(context, raw_name)
                    if hit is None:
                        continue        # 锚点没指向任何节点 → 跳过该目标（已在解析处告警）
                    plan.append((hit, sub, raw_name.startswith(ANCHOR_PREFIX)))
            else:
                if "target" not in params:
                    raise ConfigError("缺少 target（或改用 patches）")
                if "patch" not in params:
                    raise ConfigError("缺少 patch（或改用 patches）")
                patch = params["patch"]
                if not isinstance(patch, dict):
                    raise ConfigError(f"patch 必须是对象，实际是 {type(patch).__name__}")
                spec = params["target"]
                if _is_attach_selector(spec):
                    plan = self._plan_by_attach(context, spec, patch, params)
                else:
                    plan = [(n, patch, from_anchor) for n, from_anchor
                            in _resolve_targets(context, spec, allow_regex=True)]

            backup = params.get("backup", True)
            create = bool(params.get("create", False))
            caller = params.get("caller", "")
            box = _box_of(argv)
            ledger = _ledger(argv)

            patched, created, recorded = [], [], 0
            for node, raw_patch, from_anchor in plan:
                before = context.get_node_data(node)
                if before is None:
                    # 锚点目标一律不许新建：锚点指向的必然是流程里跑过的既有节点，解析
                    # 出来却查无此节点 = 上游 anchor 登记写错了。此时 create 会凭空造一个
                    # 同名空节点把错误盖住，补丁打在谁也不引用的节点上，返回还是成功。
                    if from_anchor:
                        raise ConfigError(
                            f"锚点解析到的节点 [{node}] 不存在。锚点只能指向已有节点，"
                            f"不允许借 create 新建 —— 请检查上游 anchor 字段登记的节点名"
                        )
                    if not create:
                        raise ConfigError(
                            f"节点 [{node}] 不存在（名字拼错？若确实想新建，请加 \"create\": true）"
                        )

                payload = _resolve(copy.deepcopy(raw_patch), node, caller, box)
                if not context.override_pipeline({node: payload}):
                    raise ConfigError(f"节点 [{node}] 的补丁被框架拒绝，请检查字段名与取值")

                if before is None:
                    created.append(node)
                    continue
                patched.append(node)

                # 先到先得：还原点永远是第一次打补丁之前的状态
                if backup and node not in ledger:
                    after = context.get_node_data(node) or {}
                    restore, skipped = _build_restore(before, after)
                    if restore:
                        ledger[node] = restore
                        recorded += 1
                    if skipped:
                        utils.mfaalog.debug(
                            f"[PatchPipeline] ℹ️ [{node}] 新增字段无原状可还原，随任务结束自动失效: {skipped}"
                        )

            if patched:
                utils.mfaalog.debug(
                    f"[PatchPipeline] 🔧 已改写 {len(patched)} 个节点（登记还原点 {recorded} 个）: "
                    f"{patched if len(patched) <= 6 else patched[:6] + ['...']}"
                )
            if created:
                utils.mfaalog.debug(f"[PatchPipeline] ✨ 新建节点 {len(created)} 个（不进账本）: {created}")

            _side_click(context, argv, params.get("click"))
            return True

        except ConfigError as exc:
            utils.mfaalog.error("[PatchPipeline] 节点参数修改失败：PatchPipeline 配置错误")
            utils.mfaalog.debug(f"[PatchPipeline] ❌ PatchPipeline 配置错误: {exc}")
            return False
        except Exception as exc:
            import traceback
            utils.mfaalog.error("[PatchPipeline] 节点参数修改失败：PatchPipeline 运行异常")
            utils.mfaalog.debug(f"[PatchPipeline] 💥 PatchPipeline 运行异常: {exc}\n{traceback.format_exc()}")
            return False

    @staticmethod
    def _plan_by_attach(context: Context, spec: dict, patch: dict, params: dict) -> list:
        """④ 按表选：选中的打 patch，写了 rest 就给表里其余的打 rest。"""
        # 表里写的必须是预建好的节点；允许 create 就会把拼错的键静默造成空节点
        if params.get("create"):
            raise ConfigError("attach 选择器不能配 create：表里写的必须是预建好的节点")

        selected, others, has_value = _select_by_attach(context, spec)
        plan = [(n, patch, False) for n in selected]

        if "rest" in params:
            rest = params["rest"]
            if not has_value:
                raise ConfigError("没写 value 时选中的是全表，没有「其余」可言，不能配 rest")
            if not isinstance(rest, dict):
                raise ConfigError(f"rest 必须是对象，实际是 {type(rest).__name__}")
            plan += [(n, rest, False) for n in others]

        group = f"值为 {spec['value']!r}" if has_value else "全表"
        if plan:
            utils.mfaalog.debug(
                f"[PatchPipeline] 📋 表 [{spec['attach']}] {group}：选中 {len(selected)} 个"
                + (f"，其余 {len(others)} 个打 rest" if "rest" in params else "")
            )
        else:
            utils.mfaalog.debug(f"[PatchPipeline] 📋 表 [{spec['attach']}] {group}：没有要改的节点，跳过")
        return plan


# ------------------------------------------------------------------------------
# RestorePipeline
# ------------------------------------------------------------------------------

@AgentServer.custom_action("RestorePipeline")
class RestorePipeline(CustomAction):
    def run(self, context: Context, argv: CustomAction.RunArg) -> bool:
        try:
            params = _parse_param(argv)
            _side_reset_tags(params)
            _side_clear_hit_count(context, params)

            if "target" not in params:
                raise ConfigError("缺少 target（节点名 / 数组 / \"*\"）")

            ledger = _ledger(argv)
            spec = params["target"]
            if spec == "*":
                targets = list(ledger.keys())
                if not targets:
                    utils.mfaalog.debug("[RestorePipeline] 🧹 本次任务没有需要还原的节点")
                    _side_click(context, argv, params.get("click"))
                    return True
            else:
                targets = _targets(context, spec, allow_regex=False)

            done, missing = [], []
            for node in targets:
                payload = ledger.get(node)
                if payload is None:
                    # 没被改过 / 已还原过 / 是新建的节点 —— 还原是幂等的，不算失败
                    missing.append(node)
                    continue
                if not context.override_pipeline({node: payload}):
                    raise ConfigError(f"节点 [{node}] 的还原被框架拒绝")
                # 销账必须在还原成功之后：先 pop 再失败会让还原点永久丢失，
                # 节点既停在被改写状态、又再也还原不回来（连 "*" 也查不到）
                ledger.pop(node, None)
                done.append(node)

            if done:
                utils.mfaalog.debug(f"[RestorePipeline] 🔙 已还原 {len(done)} 个节点: {done}")
            if missing:
                utils.mfaalog.debug(f"[RestorePipeline] ⚠️ 账本中无还原点，已跳过（不算失败）: {missing}")

            _side_click(context, argv, params.get("click"))
            return True

        except ConfigError as exc:
            utils.mfaalog.error("[RestorePipeline] 节点参数还原失败：RestorePipeline 配置错误")
            utils.mfaalog.debug(f"[RestorePipeline] ❌ RestorePipeline 配置错误: {exc}")
            return False
        except Exception as exc:
            import traceback
            utils.mfaalog.error("[RestorePipeline] 节点参数还原失败：RestorePipeline 运行异常")
            utils.mfaalog.debug(f"[RestorePipeline] 💥 RestorePipeline 运行异常: {exc}\n{traceback.format_exc()}")
            return False
