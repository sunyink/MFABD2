"""商店套利：py 一侧的全部代码都在这个文件夹里。

文件名一律「arbitrage_ + 名称（+ 后缀）」。后缀标的是这份文件往框架里注册了什么：
  _act  注册自定义动作（CustomAction）；个别文件顺带注册一个识别，在下面注明
  _rec  只注册自定义识别（CustomRecognition）；现在没有这种文件，以后要加就用这个后缀
不带后缀的是库：不注册任何东西，也不在导入时连到框架上。

整轮
  arbitrage_stage_act.py      五阶段入口：开关与路线、③ 的准备与收尾、按需仓检、本轮小结
  arbitrage_round.py          一轮套利的账：哪些事没做成、为什么；日期表核实过没有；哪些卡带没解锁、哪些东西柜台上没有
今天卖什么
  arbitrage_calendar.py       内置日期表：几月几号、什么东西、去哪张卡带能卖到最高价；收购价按哪天算
  arbitrage_market.py         今天的行情从哪来：日期表，或实扫存档
  pricelist/                  实扫价目表：只为界面开关「实扫价目表」存在，平时不跑
出售（①④⑤）
  arbitrage_sale_act.py       主控（卖什么、去哪、失败怎么办）；单样出售的记录、柜台内查找与续批
  arbitrage_sale_plan.py      出售安排：确定没得卖的不去；每样去哪张卡带、按什么顺序走
  arbitrage_sale_state.py     一批出售从备好到确认的状态
  arbitrage_quantity_act.py   买卖子页的选量与整行报价
  arbitrage_gold_act.py       买卖前后的金币差额（另注册识别 GoldVerdict）
  arbitrage_policy.py         材料保留多少
采购（②）
  arbitrage_buy_act.py        采购名单与收藏扫描的准备、收尾（另注册三个识别）
  arbitrage_favorite_act.py   一页货架上的收藏对齐：读名字、认星星、点星
  arbitrage_purchase_list.py  采购名单怎么合成、本轮核实到哪、已成功应用的收藏名单
料理与补买（③）
  arbitrage_cooking_act.py    料理短缺采集与制作核对（另注册一个识别）
  arbitrage_replenish_plan.py 补买计划：配方与商店参考目录、让多少利润、该买哪些
  arbitrage_replenish_act.py  按计划补买、补做
  arbitrage_precise_act.py    精确购买一样东西：选柜台、调数、点购买、按金币核对。刷粉买神药也借它
共用
  arbitrage_catalog.py        两本目录：卡带（柜台）和菜谱；选卡时认哪些字
  arbitrage_common.py         小件

库存数量在 utils/inventory_store.py，和背包仓检、记账共用。
注册不在这里做：本文件不导入任何子模块，这样库可以脱开 maa 单独导入（离线测试靠这个）。
注册的入口和别的动作一样，在 agent/action/__init__.py 里各列一行。
"""
