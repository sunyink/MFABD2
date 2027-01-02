"""实扫价目表：只为界面开关「实扫价目表」存在的代码，平时不跑。

行情默认查内置日期表。这一套先留着备用；日期表跑满一个月没有和柜台对不上，就把本文件夹连同
Arbitrage_GlobalMarket_*、Arbitrage_PriceList_*、Agt_PriceList_*、Arbitrage_Sell_Col_*、*_Rescue* 这些节点一起删，
再去掉 arbitrage_market.py 里的分支和界面开关。

  pricelist_act.py        动作 ArbitrageMarketEnsure（今天还没有行情就进店扫一遍）、ArbitragePriceListScan（逐页读表）
  pricelist_store.py      扫出来的行情按天存进共享存档，同一天复用
  pricelist_read.py       一行里的名称、金额怎么读、读不准怎么补读
  pricelist_grid.py       按「当前」标签把一页切成一格一格
  pricelist_cartridge.py  一格里的卡带类型与编号怎么读
  pricelist_geometry.py   编号那几个小字的裁剪位置怎么定
"""
