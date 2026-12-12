"""钓鱼：py 一侧的全部代码都在这个文件夹里。

文件名一律「fishing_ + 名称（+ 后缀）」。后缀标的是这份文件往框架里注册了什么：
  _act  注册自定义动作（CustomAction）
  _rec  注册自定义识别（CustomRecognition）；现在没有这种文件，以后要加就用这个后缀
不带后缀的是库：不注册任何东西，也不在导入时连到框架上。

  fishing_operator.py    小游戏的截图操作器（核心）：认判定条、预判、出手。只依赖 numpy，能离线整局跑
  fishing_see.py         本地读图：待机、咬钩、判定条在不在。不经框架的识别，所以调试模式下不出图
  fishing_cast.py        抛竿：轻点或蓄满
  fishing_io.py          接到 Maa 的那一层：取帧、点击、时钟、留痕与样本落盘、调试图模式
  fishing_session.py     一次任务的账：钓上几条、用了多久、上一竿的结局；截止条件怎么判
  fishing_play_act.py    动作 FishingOperator／FishingLook／FishingRecord：只管判定条出现到消失这一段
  fishing_round_act.py   动作 FishingRound（一竿：抛竿 → 等咬钩 → 提竿 → 小游戏 → 收场，并定下一步去哪）、FishingCast、FishingReport
  fishing_legacy_act.py  旧内核（FishingAction、HoldCastGreen）：PC 与 PlayCover 迁到新链之前还在用

注册不在这里做：本文件不导入任何子模块，这样核心与库可以脱开 maa 单独导入（离线测试靠这个）。
注册的入口和别的动作一样，在 agent/action/__init__.py 里各列一行。
"""
