"""商店套利：py 一侧的新代码放在这个文件夹里，散在 action/、utils/ 的旧文件以后陆续搬进来。

文件名一律「arbitrage_ + 名称（+ 后缀）」。后缀标的是这份文件往框架里注册了什么：
  _act  注册自定义动作（CustomAction）
  _rec  注册自定义识别（CustomRecognition）；现在没有这种文件，以后要加就用这个后缀
不带后缀的是库：不注册任何东西，也不在导入时连到框架上。

  arbitrage_catalog.py    商店目录：卡带的编号、标题、卡名怎么对应，选卡时认哪些字
  arbitrage_round.py      一轮套利的账：哪些事没做成、为什么；价目表这一轮读砸过几次
  arbitrage_stage_act.py  动作 ArbitrageRunSummary：收尾小结

注册不在这里做：本文件不导入任何子模块，这样库可以脱开 maa 单独导入（离线测试靠这个）。
注册的入口和别的动作一样，在 agent/action/__init__.py 里各列一行。
"""
