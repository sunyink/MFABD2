"""库存记账：把报表模型画成单文件 HTML。

只吃 inventory_report.build_report 的结果。样式与数据全部内嵌，不引用任何外部资源；
只有一段内联脚本，让表头与首列在手机任意缩放下贴住屏幕边，不跑脚本时退回原生吸附。
"""

from datetime import datetime, timedelta, timezone
import html
import json
import re

from .inventory_report import GOLD, GROUPS, KIND_LABEL, REASONS, VALUED

KST = timezone(timedelta(hours=9))
POWDER_NOTE = ("这一段接在当时还没结账的那一期末尾，不开新的一天；花掉的金币在表四列投资活动，不计入本日损益。"
               "「按操作记录」是这次执行自己记下的：强化的报价与用药、各配方用掉的材料、买进的神药、狩猎所得。"
               "精炼粉末按「件数 × 每级粉数」算，只作参考。")


def _powder_block(model, show):
    """七、刷粉：这一期末尾接了刷粉才有。每执行一次一块：做了什么、前后读数与差、与这次记下的操作对不对得上。"""
    section = model.get("powder")
    if not section:
        return ""
    out = ['<section><h2>七、刷粉 <small>刷精炼粉末：每执行一次一块，前后各读一次</small></h2>',
           cap(("期间", f'{esc(model["game_day"])} 游戏日这一期的末尾'), ("单位", "个（数量表）；金币一行为金币"))]
    for run in section["runs"]:
        setting, made, bought, hunts = run["setting"], run["made"], run["tonic_bought"], run["hunts"]
        chips = [f'<span class="chip {"ok" if run["outcome"] == "done" else "warn"}">{OUTCOME_LABEL.get(run["outcome"], "?")}</span>']
        if run["outcome"] == "done" and not run["close"]:
            chips.append('<span class="chip warn">结束读数没读成</span>')
        if run["mismatch"]:
            chips.append('<span class="chip warn">读数与操作记录对不上</span>')
        mode = MODE_LABEL.get(setting.get("mode"), "")
        title = f'{mode} +{setting["level"]}' if mode and setting.get("level") else "刷粉"
        when = esc(show(run["open_at"])) + (f' → {esc(show(run["close_at"]))}' if run["close_at"] else "")
        done = [f'{_num(made.get("batches"))} 批 {_num(made.get("items"))} 件'] if run["outcome"] else []
        if bought.get("bottles"):
            done.append(f'买神药 {_num(bought["bottles"])} 瓶')
        if bought.get("unsure"):
            done.append(f'买神药有一单（{_num(bought["unsure"].get("bottles"))} 瓶）买没买成说不准')
        for target, name in (("gold", "金币"), ("wood", "原木")):
            hunt = hunts.get(target)
            if hunt:
                if hunt.get("got") is not None:
                    got = f'{name} +{_num(hunt["got"])}'
                elif hunt.get("estimate") is not None:
                    got = f'到账没读到，估约 {name} +{_num(hunt["estimate"])}'
                else:
                    got = "到账不确定"
                done.append(f'打{name} {_num(hunt.get("runs"))} 次（米饭 {_num(hunt.get("rice"))}，{got}）')
        out.append(f'<div class="segc powder"><div class="hd"><span class="tag powder">刷粉</span><b>{when}</b>'
                   f'<span class="mut small">{esc(title)} · 盘点 {esc(run["open"])}→{esc(run["close"] or "?")}</span>'
                   f'<span class="chips">{"".join(chips)}</span></div>'
                   + (f'<div class="small mut">{esc("；".join(done))}</div>' if done else "")
                   + (f'<div class="small mut">停下的原因：{esc(run["reason"])}</div>'
                      if run["reason"] and run["outcome"] != "done" else "") + "</div>")
        out.append('<div class="tw"><table><thead><tr><th class="sticky">物品</th><th class="num">开始</th><th class="num">结束</th>'
                   '<th class="num">变动<span class="sub">读数之差</span></th><th class="num">按操作记录</th>'
                   '<th class="num">差</th></tr></thead><tbody>')
        for row in run["rows"]:
            if row["diff"] is None:
                diff = '<span class="dim">·</span>'
            elif row["diff"] == 0:
                diff = '<span class="zero">–</span>'
            else:
                diff = fmt(row["diff"], sign=True)
            bad = ' class="num bad"' if row["diff"] and row["name"] in run["mismatch"] else ' class="num"'
            out.append(f'<tr><td class="sticky">{esc(row["name"])}</td><td class="num">{fmt(row["open"])}</td>'
                       f'<td class="num">{fmt(row["close"])}</td><td class="num"><b>{fmt(row["delta"], sign=True)}</b></td>'
                       f'<td class="num">{fmt(row["booked"], sign=True)}</td><td{bad}>{diff}</td></tr>')
        out.append("</tbody></table></div>")
        if not run["close"]:
            out.append('<p class="small mut">这次没有结束读数：到下一次盘点为止的变化都记在「刷粉」一列，其中可能混着之后的手动操作；'
                       '当天没再盘到的，记在下一日的期初调整。</p>')
    out.append(f'<p class="small mut">{esc(POWDER_NOTE)}</p></section>')
    return "".join(out)


def _num(value) -> str:
    return f"{value:,}" if type(value) is int else "?"


FLAG_LABEL = {"abnormal_end": "未正常结束", "unsettled": "未当场结清", "cross_day": "跨日", "partial_scan": "有一次盘点中断",
              "unanchored": "兑换前没接上盘点"}
STATUS_LABEL = {"interim": "期中（未结账）", "final": "期末（已结账）"}
GROUP_TITLE = {"operating": "经营活动", "valuation": "估值调整", "outside": "未入账", "investing": "投资活动"}
OUTCOME_LABEL = {"done": "做完", "stopped": "中途停下", "error": "出错停下", None: "没有结束记录"}
MODE_LABEL = {"conserve": "温存金币", "deep": "尽量多粉"}
# 期初调整的差额是哪一种（inventory_report._gap_reason）：隔夜那一段的变化最平常；其余几种是本日开头的盘点没读到它，
# 还并进了本日开头的一截；suspect_zero 是上一张表上的 0（或本日开头的 0）其实是漏读。
ADJUST_REASONS = {"overnight": "上日最后一次读到它之后、本日第一盘之前的变化",
                  "unknown": "本日第一盘没读准它，连同之后到第一次读到它为止的变化",
                  "unread": "本日第一盘没读到顶栏，连同之后到第一次读到它为止的变化",
                  "out_of_scope": "本日开头的盘点不扫这一科目，连同之后到第一次读到它为止的变化",
                  "missed": "本日第一盘没盘完，连同之后到第一次读到它为止的变化",
                  "suspect_zero": "有一次盘点把它判成了 0、前后读数又相同：按漏读更正"}
BASIS_LABEL = {"counted": "盘点差", "booked": "已记账", "derived": "推算"}
PINNED_MONEY = (GOLD, "钻石", "天赋神药")   # 期初调整里常驻的三大货币；「钻石（免费）」只是钻石的拆分，随其余折叠

CSS = r"""
:root{
  --bg:#f3f5f2; --card:#ffffff; --fg:#1a1f1c; --mut:#5f6964; --line:#d7ddd8; --rule:#c3cbc6; --head:#eaefeb;
  --acc:#2b5d8a; --neg:#9a3d2e; --dim:#9aa39d;
  --c-daily:#2a78d6; --c-collect:#1baf7a; --c-shop:#eb6834; --c-outside:#8a938e; --c-mixed:#c98500; --c-exchange:#8a4fcf; --c-powder:#4f6079;
  --warn-bg:#fff6e0; --warn-fg:#6b4a00; --crit:#b4352f; --ok:#1d6b3a;
  --font:-apple-system,"Segoe UI","PingFang SC","Microsoft YaHei","Noto Sans CJK SC","Noto Sans SC",sans-serif;
  --serif:"Songti SC","STSong","SimSun","Noto Serif CJK SC","Noto Serif SC",Georgia,serif;
}
@media (prefers-color-scheme: dark){ :root:not([data-theme="light"]){
  --bg:#15181a; --card:#1d2124; --fg:#e6eae7; --mut:#9aa49e; --line:#2d3439; --rule:#3a434a; --head:#22282c;
  --acc:#7fb0dc; --neg:#e3907f; --dim:#6b756f;
  --c-daily:#3987e5; --c-collect:#199e70; --c-shop:#d95926; --c-outside:#7b847f; --c-mixed:#eda100; --c-exchange:#9d6fe0; --c-powder:#7f93b0;
  --warn-bg:#3a2e12; --warn-fg:#f3d98a; --crit:#e46b65; --ok:#5fbf85; color-scheme:dark } }
:root[data-theme="dark"]{
  --bg:#15181a; --card:#1d2124; --fg:#e6eae7; --mut:#9aa49e; --line:#2d3439; --rule:#3a434a; --head:#22282c;
  --acc:#7fb0dc; --neg:#e3907f; --dim:#6b756f;
  --c-daily:#3987e5; --c-collect:#199e70; --c-shop:#d95926; --c-outside:#7b847f; --c-mixed:#eda100; --c-exchange:#9d6fe0; --c-powder:#7f93b0;
  --warn-bg:#3a2e12; --warn-fg:#f3d98a; --crit:#e46b65; --ok:#5fbf85; color-scheme:dark }
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.55 var(--font);padding-block:16px 40px;padding-inline:16px}
.wrap{max-width:1100px;margin:0 auto;display:grid;grid-template-columns:minmax(0,1fr);gap:18px}
.wrap>*{min-width:0}
h1,h2{margin:0;text-wrap:balance}
h1{font:600 22px/1.3 var(--serif)}
h2{font:600 17px/1.3 var(--serif);padding-bottom:6px;border-bottom:2px solid var(--rule);display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}
h2 small{font:12px/1.4 var(--font);color:var(--mut);font-weight:400}
a{color:var(--acc)}
.mut{color:var(--mut)} .dim{color:var(--dim)} .small{font-size:12px}
.num{font-variant-numeric:tabular-nums;text-align:right;white-space:nowrap}
.neg{color:var(--neg)} .zero{color:var(--dim)}
.q{display:block} .amt{display:block;font-size:11px;color:var(--mut);margin-top:1px}
.badge{display:inline-block;font-size:11px;line-height:1;padding:4px 7px;border-radius:4px;border:1px solid var(--line);color:var(--mut);vertical-align:middle;white-space:nowrap}
.badge.interim{border-color:var(--c-mixed);color:var(--warn-fg);background:var(--warn-bg)}
.tag{display:inline-block;font-size:11px;line-height:1;padding:3px 6px;border-radius:3px;color:#fff;white-space:nowrap}
.tag.daily{background:var(--c-daily)} .tag.collect{background:var(--c-collect)} .tag.shop{background:var(--c-shop)}
.tag.outside{background:var(--c-outside)} .tag.mixed{background:var(--c-mixed);color:#1a1400}
.tag.exchange{background:var(--c-exchange)} .tag.powder{background:var(--c-powder)}
header.sheet{display:grid;gap:4px}
header.sheet .meta{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:12px;color:var(--mut)}
header.sheet .meta b{color:var(--fg);font-weight:500}
.alerts{display:grid;gap:6px}
.alert{background:var(--warn-bg);color:var(--warn-fg);border-left:3px solid var(--c-mixed);padding:8px 10px;border-radius:0 4px 4px 0;font-size:13px}
.alert.info{background:var(--head);color:var(--fg);border-left-color:var(--c-outside)}
.alert.error{border-left-color:var(--crit);color:var(--crit);font-weight:600}
.alert .names{margin-top:4px;font-size:12px;opacity:.85}
.alert details.plain>summary{padding:4px 0 0;font-weight:400;font-size:12px}
.alert details.plain .names{margin-top:2px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:6px;padding:10px 12px;min-width:0}
.kpi .k{font-size:12px;color:var(--mut)} .kpi .v{font-size:20px;font-weight:600;font-variant-numeric:tabular-nums;line-height:1.25;margin-top:2px}
.kpi .s{font-size:12px;color:var(--mut);margin-top:2px}
.tl{display:flex;gap:2px;height:30px;border-radius:4px;overflow:hidden;min-width:0}
.tl .seg{min-width:0;display:flex;align-items:center;justify-content:center;font-size:11px;color:#fff;overflow:hidden;white-space:nowrap;padding:0 4px}
.tl .seg.daily{background:var(--c-daily)} .tl .seg.collect{background:var(--c-collect)} .tl .seg.shop{background:var(--c-shop)}
.tl .seg.outside{background:repeating-linear-gradient(135deg,var(--c-outside) 0 4px,transparent 4px 8px);color:var(--fg)}
.tl .seg.exchange{background:var(--c-exchange)} .tl .seg.powder{background:var(--c-powder)}
.tl .seg.mixed{background:repeating-linear-gradient(135deg,var(--c-mixed) 0 4px,var(--warn-bg) 4px 8px);color:var(--fg)}
.tl .seg.compressed{flex:0 0 72px}
.tl .seg.fixed{flex:0 0 96px}
.rowkey{display:inline-block;vertical-align:middle;margin-left:8px;padding-left:8px;border-left:1px solid var(--line);font-weight:400;text-align:right;line-height:1.25}
.rowkey .q{color:var(--fg)}
.ticks{display:flex;justify-content:space-between;font-size:11px;color:var(--mut);margin-top:3px}
.legend{display:flex;flex-wrap:wrap;gap:6px 14px;font-size:12px;color:var(--mut);margin-top:6px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;vertical-align:-1px;margin-right:4px}
.tw{width:-webkit-fit-content;width:fit-content;min-width:100%;border:1px solid var(--line);border-radius:6px;background:var(--card)}
table{border-collapse:separate;border-spacing:0;width:100%;min-width:0;font-size:13px}
th,td{padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top;text-align:left}
thead th{background:var(--head);color:var(--mut);font-weight:600;font-size:12px;white-space:normal;position:sticky;top:env(safe-area-inset-top,0px);z-index:2;box-shadow:0 1px 0 var(--line)}
thead th .sub{display:block;font-weight:400;font-size:11px;color:var(--dim)}
tbody tr:last-child td{border-bottom:0}
tbody tr.sub td{color:var(--mut)}
tbody tr.sum td{font-weight:600;border-top:2px solid var(--rule);background:var(--head)}
tbody tr.grp td{background:var(--head);color:var(--mut);font-size:12px;font-weight:600;letter-spacing:.02em}
tbody tr.val td{background:var(--head);font-size:12px;color:var(--mut)}
th.sticky,td.sticky{position:sticky;left:0;background:var(--card);z-index:1;box-shadow:inset -1px 0 0 var(--line);min-width:7em}
thead th.sticky{background:var(--head);z-index:3}
tbody tr.grp td.sticky,tbody tr.sum td.sticky,tbody tr.val td.sticky{background:var(--head)}
td.span{background:repeating-linear-gradient(135deg,transparent 0 6px,var(--head) 6px 12px)}
td.gap{color:var(--dim);text-align:center;font-size:11px}
td.note{color:var(--mut);font-size:12px;white-space:normal;min-width:8em;max-width:22em}
td.bad{color:var(--crit);font-weight:600}
.col-daily{box-shadow:inset 0 -2px 0 var(--c-daily)} .col-collect{box-shadow:inset 0 -2px 0 var(--c-collect)} .col-shop{box-shadow:inset 0 -2px 0 var(--c-shop)}
.col-outside{box-shadow:inset 0 -2px 0 var(--c-outside)} .col-mixed{box-shadow:inset 0 -2px 0 var(--c-mixed)}
.col-exchange{box-shadow:inset 0 -2px 0 var(--c-exchange)} .col-powder{box-shadow:inset 0 -2px 0 var(--c-powder)}
.minor{font-size:11px;color:var(--mut)} th.minor{width:1%}
details{border:1px solid var(--line);border-radius:6px;background:var(--card)}
details>summary{cursor:pointer;padding:9px 12px;font-weight:600;list-style:none;display:flex;gap:8px;align-items:center}
details>summary::-webkit-details-marker{display:none}
details>summary::before{content:"▸";color:var(--mut);font-size:12px}
details[open]>summary::before{content:"▾"}
details>summary small{font-weight:400;color:var(--mut)}
details>.body{padding:0 12px 12px;display:grid;gap:10px}
details .tw{border-radius:4px}
details.plain{border:0;background:transparent} details.plain>summary{padding:6px 0}
.segs{display:grid;gap:8px}
.segc{border:1px solid var(--line);border-left-width:4px;border-radius:4px;padding:8px 10px;background:var(--card);display:grid;gap:4px}
.segc.daily{border-left-color:var(--c-daily)} .segc.collect{border-left-color:var(--c-collect)} .segc.shop{border-left-color:var(--c-shop)}
.segc.outside{border-left-color:var(--c-outside)} .segc.mixed{border-left-color:var(--c-mixed)}
.segc.exchange{border-left-color:var(--c-exchange)} .segc.powder{border-left-color:var(--c-powder)}
.segc .hd{display:flex;flex-wrap:wrap;gap:6px 10px;align-items:center}
.segc ul{margin:0;padding-left:18px;font-size:12px;color:var(--mut)}
.chips{display:flex;flex-wrap:wrap;gap:4px}
.chip{font-size:11px;border:1px solid var(--line);border-radius:10px;padding:1px 7px;color:var(--mut)}
.chip.warn{border-color:var(--c-mixed);color:var(--warn-fg)}
.chip.ok{border-color:var(--ok);color:var(--ok)}
.checks{display:grid;gap:4px;font-size:13px}
.checks div::before{content:"✓ ";color:var(--ok);font-weight:700}
.checks div.bad::before{content:"✗ ";color:var(--crit)}
footer{font-size:12px;color:var(--mut);border-top:1px solid var(--line);padding-top:10px;display:grid;gap:3px}
details.rules>summary{font-family:var(--serif)}
.rule{display:grid;gap:2px;font-size:13px}
.rule b{font-weight:600}
.rule p{margin:0;color:var(--mut);max-width:62em}
sup.fn{font-size:10px;color:var(--acc);margin-left:2px}
.fns{margin:6px 0 0;padding-left:2.2em;font-size:12px;color:var(--mut);display:grid;gap:2px;max-width:62em}
.fns li::marker{color:var(--acc)}
.fns b{color:var(--fg);font-weight:500;margin-right:6px}
.cap{display:flex;flex-wrap:wrap;gap:2px 16px;font-size:12px;color:var(--mut);margin:-4px 0 8px}
.cap b{color:var(--fg);font-weight:600;margin-right:4px}
.spark{display:flex;flex-wrap:wrap;gap:10px}
.spark figure{margin:0;background:var(--card);border:1px solid var(--line);border-radius:6px;padding:8px 10px;font-size:12px;color:var(--mut)}
.spark svg{display:block;margin-top:4px}
.vv thead th,.vv th.sticky,.vv td.sticky{position:relative;top:auto;left:auto}
.vv thead th{transform:translateY(var(--sy,0px))}
.vv td.sticky{transform:translateX(var(--sx,0px))}
.vv thead th.sticky{transform:translate(var(--sx,0px),var(--sy,0px))}
@media (max-width:480px){ .kpi .v{font-size:18px} th,td{padding:6px 7px} }
"""

# 手机上页面比屏幕宽时，原生 sticky 只认被撑大的布局视口；按 visualViewport 把表头往下推、首列往右推。
JS = r"""
(function () {
  var vv = window.visualViewport, d = document;
  if (!vv || !window.requestAnimationFrame) return;
  var tables = [].slice.call(d.querySelectorAll('.tw > table'));
  if (!tables.length) return;
  d.documentElement.classList.add('vv');
  var queued = false;
  function update() {
    queued = false;
    var sx = window.scrollX, sy = window.scrollY, top = vv.pageTop, left = vv.pageLeft;
    tables.forEach(function (t) {
      var r = t.getBoundingClientRect();
      if (!r.height) return;
      var head = t.tHead ? t.tHead.getBoundingClientRect().height : 0;
      var cell = t.rows[0] && t.rows[0].cells[0];
      var first = cell ? cell.getBoundingClientRect().width : 0;
      var dy = Math.max(0, Math.min(top - (r.top + sy), r.height - head * 2));
      var dx = Math.max(0, Math.min(left - (r.left + sx), r.width - first));
      t.style.setProperty('--sy', dy + 'px');
      t.style.setProperty('--sx', dx + 'px');
    });
  }
  function queue() { if (!queued) { queued = true; window.requestAnimationFrame(update); } }
  vv.addEventListener('scroll', queue);
  vv.addEventListener('resize', queue);
  window.addEventListener('scroll', queue, {passive: true});
  window.addEventListener('resize', queue);
  d.addEventListener('toggle', queue, true);
  queue();
})();
"""

RULES = (
    ("（一）编制基础", "本表只用四类事实编制：背包盘点读数、顶栏货币读数、流程走到各个位置时留的标记、商店逐笔记下的补买、出售与料理制作。"
                    "报表在生成时现场计算，重新生成不改动任何记录。"),
    ("（二）会计期间与结账", "游戏日从 09:00 KST 起算。一日的账只算到当天最后一次盘点："
                       "期初是当天第一次盘点，期末是当天最后一次盘点，各列只收这两次盘点之间的各段。"
                       "下一个游戏日的盘点到来之前只能记账，按期中列报；到来之后结账定稿，按期末列报——"
                       "结账用的就是最后一次记账的数，定稿之后不再改。上日最后一次盘点到本日第一次盘点之间的变化"
                       "（没当场结清的任务、夜里的手动操作）不归任何一天的各列，记成本日的<b>期初调整</b>。"
                       "例外是一种业务从头做到尾、两头的盘点接得上的一段：它跨过 09:00 KST 也整段记在开始那天，"
                       "期末取换日后那一盘，次日的期初就是同一盘；09:00 之后做了什么列在<b>期后事项</b>。"
                       "换日后才用掉的次日补买限购，花费记在次日。"),
    ("（三）单位与写法", "数量以「个」计，金额以金币计；满一万以「万」计，保留一位小数。负数以括号表示并着红色。"
                    "「–」为零，「·」为这一段两头的盘点没读到它，「不扫」为这一列的盘点不盘这一科目。"),
    ("（四）科目", "分货币票券、存货、养成材料三类。金币按面值；钻石、天赋神药、票券与养成材料不估值，只报数量。"
                "没有负债，资产合计即所有者权益。"),
    ("（五）存货计价", "存货按<b>当月出售列表最高价</b>计价，月内一般不变；没读到行情时用内置的参考价，并在单价格里标出。"
                  "数量变动按变动后的单价计入各列；单价本身变了，对原有存货的重估差额单列「公允价值变动」，不归任何一列。"),
    ("（六）各列的归属", "每一段按流程留下的标记归到日常、吸取、商店或商店兑换；没有任何任务的一段记为期间外，通常是手动操作。"
                    "商店兑换（代币商店）与商店套利同属商店阶段，同一段里两者都有时按类别拆开，见（十一）。"
                    "同一天同一类的各段把变化相加成一列。一段里混进了两类任务、或夹着没接记账的任务，整段单列「混合」，不拆。"
                    "任务没有当场结清（收尾的盘点隔了很久才来）时，变化仍记在它那一列，列头注明，其中混有期间外。"),
    ("（七）扫描范围与跨区间合并", "每类任务只盘它会动的科目。某次盘点不盘、或没读准某样东西时，它前后的几段合成一笔，"
                           "列在「跨区间」一栏并注明原因；当天最后一次读到它的盘点即为它的期末。"
                           "本日的期初是每样东西当天第一次读到的数；它与上日期末不同的，差额单列在「<b>期初调整</b>」表里"
                           "（没有不同就没有这张表），上日期末 + 期初调整 = 本日期初，不计入本日各列与损益。"
                           "结账定稿的表是固定的，页末折叠着一份「期末余额」：每样东西一行，当天没读到的沿用上一张表的数，"
                           "下一日的上日期末就取自它。"),
    ("（八）推算与余额项", "料理制作份数取制作时记下的读数；材料消耗按配方展开。常规采购不逐笔记，是余额项，"
                     "等于盘点净额减去已记账与推算部分；不可购买的材料余额项应为零。天赋神药按做菜份数乘星级瓶数核对，"
                     "商店里它只会被做菜、砍价用掉，余额项为正就说明金币余额项里混着别的进出，不再叫常规采购。"
                     "推算结果只在报表里，不写回存档。"),
    ("（九）自检", "每张表都核对恒等式，结果列在页末。任何一条不成立时进通知并标红，表照样画出，便于排查。"),
    ("（十）吸取分卡产出", "放技能时读屏幕左侧的获得列表，每进一次卡记一笔。各张卡列它自己读到的数，不按盘点缩放；"
                     "盘点与各卡读数之和的差单列「卡带未知」，可正可负（走路碰到的、没读到的、吸完却没有记录的卡，说不清是哪张卡的）。"
                     "同一张卡一天里进了几次合成一行。盘点不扫的东西只列读数，不计入。"),
    ("（十一）商店兑换", "代币商店买成过才算一段，它排在商店套利前面时，套利收尾那一盘把票券与养成材料一并盘上。"
                   "同一段里按类别拆：票券与养成材料的差额归商店兑换（从上一次读到它算起，其间吸取与套利按设计不动这一类），"
                   "存货归商店套利；金币与天赋神药按代币商店前后两次顶栏读数之差拆给兑换，其余归套利。"
                   "主页面九家店进店、离店各读一次代币余额，差就是这家店花掉的，只列数量、不估值；赛季活动商店的代币不记。"),
    ("（十二）刷粉", "刷精炼粉末不属于每天的日常，执行一次算单独的一段：开始、结束各读一次五种装备制作材料、精炼粉末与顶栏的金币、"
                 "天赋神药，两次读数之差记在「刷粉」一列。这一段接在当时还没结账的那一期末尾——它不开新的一天，也不让上一天结账，"
                 "所以换日之后、当天日常之前刷的粉记在上一期。刷粉是<b>投资活动</b>：花掉的金币计入现金的本日合计，"
                 "不计入本日损益；粉不估值，资产合计照实减少，期末合计 = 期初合计 + 损益 + 投资活动。"
                 "只出方案与演练不改库存，不成段；中途停下的那次没有结束读数，到下一次盘点为止的变化都记在这一列，标「未正常结束」。"),
)


def esc(text) -> str:
    return html.escape(str(text), quote=True)


def clock(game_day: str):
    """把 ISO 时刻写成页面上的 KST 时刻；不在游戏日当天的带上「次日」或日期。"""
    def show(text) -> str:
        try:
            moment = datetime.fromisoformat(str(text)).astimezone(KST)
        except ValueError:
            return str(text)
        day = moment.date().isoformat()
        time = f"{moment.hour:02d}:{moment.minute:02d}"   # 不用 strftime：Windows 上格式串里带中文会编码失败
        if day == game_day:
            return time
        following = (datetime.fromisoformat(game_day) + timedelta(days=1)).date().isoformat()
        return f"次日 {time}" if day == following else f"{moment.month:02d}-{moment.day:02d} {time}"
    return show


def fmt(value, *, sign=False) -> str:
    """数量：千分位；负数带括号并着色；0 写成 –；没有读数写成 ·。"""
    if value is None:
        return '<span class="dim">·</span>'
    if value == 0:
        return '<span class="zero">–</span>'
    if value < 0:
        return f'<span class="neg">({abs(value):,})</span>'
    return f"+{value:,}" if sign else f"{value:,}"


def wan(value, *, sign=False) -> str:
    """金额的紧凑写法：满一万用「万」带一位小数。"""
    if value is None:
        return "·"
    size = abs(value)
    body = f"{size / 10_000:,.1f}万" if size >= 10_000 else f"{size:,}"
    if value < 0:
        return f"({body})"
    return f"+{body}" if sign and value > 0 else body


def amount(value, *, sign=False) -> str:
    if value is None:
        return '<span class="dim">·</span>'
    if value == 0:
        return '<span class="zero">–</span>'
    text = wan(value, sign=sign)
    return f'<span class="neg">{text}</span>' if value < 0 else text


def cap(*parts) -> str:
    return '<div class="cap">' + "".join(f"<span><b>{esc(key)}</b>{value}</span>" for key, value in parts) + "</div>"


def cell(quantity, price=None, *, sign=False) -> str:
    """数量金额式：上行数量，有单价时下行金额。"""
    if quantity is None or price is None:
        return fmt(quantity, sign=sign)
    return f'<span class="q">{fmt(quantity, sign=sign)}</span><span class="amt">{amount(quantity * price, sign=sign)}</span>'


def pair(quantity, money, *, sign=True) -> str:
    """数量金额式，金额写全数、不缩成万（表二，11-27 用户定）；没有金额就只写数量。"""
    if quantity is None or money is None:
        return fmt(quantity, sign=sign)
    return f'<span class="q">{fmt(quantity, sign=sign)}</span><span class="amt">{fmt(money, sign=sign)}</span>'


def row_key(money="金币") -> str:
    """锁定列表头「物品」后面的两行说明：上行数量、下行金额，括号里写单位，字体与颜色同单元格（11-28 用户定）。"""
    return f'<span class="rowkey"><span class="q">数量（个）</span><span class="amt">金额（{esc(money)}）</span></span>'


def _unit(row):
    return row["unit"] if row else None


def card_name(key: str) -> str:
    """周期记录里的卡带键名（Story_10_霍尔蒙克斯）→ 页面上的名字（剧情 10 霍尔蒙克斯）。认不出格式的原样返回。"""
    kind, _, rest = str(key).partition("_")
    number, _, name = rest.partition("_")
    label = {"Story": "剧情", "Event": "活动", "Character": "角色"}.get(kind)
    return f"{label} {number} {name}" if label and number.isdigit() and name else str(key)


def _header(model, show):
    status = model["status"]
    account = model["account"]
    last = model["scans"][-1]
    return (
        '<header class="sheet">'
        f'<h1>库存日报 <span class="badge {status}">{STATUS_LABEL[status]}</span></h1><div class="meta">'
        f'<span>编制单位 <b>{esc(account.get("alias") or "默认存档")}</b> <span class="dim">{esc((account.get("hash") or "")[:8])}</span></span>'
        f'<span>游戏日 <b>{esc(model["game_day"])}</b> <span class="dim">（09:00 KST 起）</span></span>'
        f'<span>编制时刻 <b>{esc(show(model["as_of"]))} KST</b></span>'
        f'<span>最后一次盘点 <b>{esc(show(last["at"]))}</b></span>'
        '<span>单位 <b>个 / 金币</b>，详见适用准则</span></div></header>')


def _kpis(model):
    kpis, valued = model["kpis"], model["valuation"] is not None
    parts = [f"{label} {fmt(kpis.get(key), sign=True)}" for label, key in
             (("商店", "shop_cash"), ("兑换", "exchange_cash"), ("刷粉", "powder_cash"), ("期间外", "outside_cash"))
             if kpis.get(key) is not None and (kpis[key] or key != "outside_cash")]   # 期间外没动金币就不提
    out = ['<section class="kpis">',
           f'<div class="kpi"><div class="k">金币净变动</div><div class="v">{fmt(kpis["gold_delta"], sign=True)}</div>'
           f'<div class="s">{" · ".join(parts) or "顶栏金币的盘点差"}</div></div>']
    if valued:
        invested = f' · 不含刷粉 {fmt(kpis["powder_cash"], sign=True)}' if kpis.get("powder_cash") is not None else ""
        out.append(f'<div class="kpi"><div class="k">本日损益（现金 + 存货估值）</div><div class="v">{amount(kpis["profit"], sign=True)}</div>'
                   f'<div class="s">其中存货估值 {amount(kpis["stock_delta"], sign=True)}{invested}</div></div>')
    top = " · ".join(f"{esc(name)} +{quantity:,}" for name, quantity in kpis["collect_top"])
    worth = f' ≈{wan(kpis["collect_value"])}' if valued and kpis["collect_value"] else ""
    out.append(f'<div class="kpi"><div class="k">吸取产出</div><div class="v">{kpis["collect_items"]} 项{worth}</div>'
               f'<div class="s">{top or "当天没有吸取的变化"}</div></div>')
    out.append(f'<div class="kpi"><div class="k">盘点</div><div class="v">{kpis["scans"]} 次</div>'
               f'<div class="s">共 {kpis["scan_seconds"] // 60} 分 {kpis["scan_seconds"] % 60:02d} 秒</div></div></section>')
    return "".join(out)


def _span(minutes) -> str:
    hours, rest = divmod(int(minutes or 0), 60)
    return f"{hours} 时 {rest} 分" if hours else f"{rest} 分"


def _timeline(model, show):
    """期间外（11-27 用户定）：这一段里什么也没变、又在头尾的不画；画的一律固定宽度、写上时长——灰条长短说明不了变化落在哪。"""
    every = model["segments"]
    segments = [segment for position, segment in enumerate(every)
                if not (segment["kind"] == "outside" and segment.get("quiet") and position in (0, len(every) - 1))]
    if not segments:
        return ""
    out = ["<section><h2>时间轴 <small>宽度按时长；斜纹 = 不属于任何一类任务，宽度固定、不按时长</small></h2>",
           cap(("期间", f'{esc(show(segments[0]["start"]))} → {esc(show(segments[-1]["end"]))} 盘点'), ("时刻", "KST")),
           '<div class="tl">']
    for segment in segments:
        label = KIND_LABEL[segment["kind"]]
        if segment["kind"] == "outside":
            width, text = ' class="seg outside fixed"', f'{label} {_span(segment["minutes"])}'
        elif segment["minutes"] > 180:   # 别的长段也压成固定宽度，免得把别的挤没；不写行内宽度，否则会盖过压缩
            width, text = f' class="seg {segment["kind"]} compressed"', label
        else:
            width, text = f' class="seg {segment["kind"]}" style="flex:{max(segment["minutes"], 1)} 1 0"', label
        out.append(f'<div{width} title="{esc(label)} {esc(show(segment["start"]))}→{esc(show(segment["end"]))}'
                   f'（{segment["minutes"]} 分）">{esc(text)}</div>')
    out.append('</div><div class="ticks">' + "".join(f"<span>{esc(show(moment))}</span>" for moment in dict.fromkeys(
        [segments[0]["start"]] + [segment["end"] for segment in segments])) + "</div>")
    out.append('<div class="legend">' + "".join(
        f'<span><i style="background:var(--c-{key})"></i>{esc(KIND_LABEL[key])}</span>'
        for key in dict.fromkeys(segment["kind"] for segment in segments)) + "</div></section>")
    return "".join(out)


def _stock_table(model, show):
    cols, valued = model["cols"], model["valuation"] is not None
    with_spans = any(item["spans"] for item in model["items"])
    first, last = model["scans"][0], model["scans"][-1]
    # 刷粉的两次读数只读那几样：期末一列的表头仍取别的盘点里最后一次，免得其余东西全都要注「截至」
    regular = [scan for scan in model["scans"] if not scan.get("powder")]
    closing = regular[-1] if regular else last
    width = len(cols) + 3 + valued + with_spans
    out = ["<section><h2>一、进销存表 <small>逐物品：期初 + 各列 = 期末"
           + ("；存货行上行数量、下行金额" if valued else "") + "</small></h2>",
           cap(("期间", f'{esc(model["game_day"])} 游戏日，{esc(show(first["at"]))} → {esc(show(last["at"]))} 盘点'),
               ("单位", "数量：个" + ("；金额：金币，满万以万计" if valued else ""))),
           ]
    head = [f'<div class="tw"><table><thead><tr><th class="sticky">物品{row_key() if valued else ""}</th>']
    if valued:
        head.append('<th class="num">单价<span class="sub">月度最高价</span></th>')
    head.append(f'<th class="num">期初<span class="sub">{esc(show(first["at"]))}</span></th>')
    for col in cols:
        notes = [f'{col["runs"]} 段'] + [FLAG_LABEL[flag] for flag in col["flags"]
                                         if flag in ("abnormal_end", "unsettled", "unanchored")]
        if col["key"] in ("daily", "collect", "shop"):
            notes.append("盘 " + ("+".join(col["scopes"]) or "–"))
        if col["key"] == "powder":
            notes.append("只读材料、粉与顶栏")
        if col["key"] == "exchange":   # 不重要的一列（用户 11-25）：收窄，明细在「六、商店兑换」
            head.append(f'<th class="num col-exchange minor" title="商店兑换；与商店同段的只收票券、养成材料与金币、神药">兑换'
                        f'<span class="sub">{esc(notes[0])}</span></th>')
            continue
        head.append(f'<th class="num col-{col["key"]}">{esc(col["label"])}<span class="sub">{esc(" · ".join(notes))}</span></th>')
    if with_spans:
        head.append('<th class="num">跨区间<span class="sub">几段合成一笔</span></th>')
    head.append(f'<th class="num">期末<span class="sub">{esc(show(closing["at"]))}</span></th></tr></thead><tbody>')
    head = "".join(head)
    out.append(head)
    notes = []
    # 期初期末相同、只是当天中途有进有出的，收进表下的折叠里（11-19 用户定：数量没变化的原来不显示就维持，原来显示就缩）。
    flat = [item for item in model["items"] if item["total"] == 0]
    moving = [item for item in model["items"] if item["total"] != 0]

    def rows_of(items):
        out = []
        for item in sorted(items, key=lambda row: (-abs(row["total"] * (_unit(row["price"]) or 1)), row["name"])):
            unit, unit_open = _unit(item["price"]), _unit(item["price_open"])
            out.append(f'<tr><td class="sticky">{esc(item["name"])}</td>')
            if valued:
                if unit is None:
                    out.append('<td class="num"><span class="dim">·</span></td>')
                else:
                    basis = '<span class="amt">参考价</span>' if item["price"].get("basis") == "reference" else ""
                    older = f'<span class="amt">期初 {unit_open:,}</span>' if unit_open not in (None, unit) else ""
                    out.append(f'<td class="num"><span class="q">{unit:,}</span>{older}{basis}</td>')
            early = f'<span class="amt">{esc(item["opening_at"])}</span>' if item["opening_at"] != first["id"] else ""
            out.append(f'<td class="num">{cell(item["opening"], unit_open)}{early}</td>')
            for col in cols:
                minor = " minor" if col["key"] == "exchange" else ""
                if col["key"] in item["deltas"]:
                    out.append(f'<td class="num{minor}">{cell(item["deltas"][col["key"]], unit, sign=True)}</td>')
                elif col["key"] in item["gaps"]:
                    out.append('<td class="gap">不扫</td>')
                else:
                    out.append('<td class="num"><span class="dim">·</span></td>')
            if with_spans:
                if item["spans"]:
                    marks = []
                    for span in item["spans"]:
                        merged = "、".join(KIND_LABEL[kind] for kind in span["cols"])
                        notes.append((item["name"], f'{merged}合成一笔（{span["from"]}→{span["to"]}）：'
                                      f'{REASONS.get(span["reason"], "这一笔跨到了下一个游戏日")}'))
                        marks.append(f'<sup class="fn">{len(notes)}</sup>')
                    total = sum(span["delta"] for span in item["spans"])
                    out.append(f'<td class="num span">{cell(total, unit, sign=True)}{"".join(marks)}</td>')
                else:
                    out.append('<td class="num"><span class="zero">–</span></td>')
            late = f'<span class="amt">截至 {esc(item["closing_at"])}</span>' if item["closing_at"] != closing["id"] else ""
            out.append(f'<td class="num"><b>{cell(item["closing"], unit)}</b>{late}</td></tr>')
        return out

    for key, title in GROUPS:
        if not any(item["group"] == key for item in model["items"]):
            continue
        out.append(f'<tr class="grp"><td class="sticky" colspan="{width}">{esc(title)}</td></tr>')
        out.extend(rows_of(item for item in moving if item["group"] == key))
        if valued and key in VALUED:
            # 估值小计排成一行，金额落在各列下面（11-28 用户嫌整句塞在锁定列里把「物品」列撑得太宽、名称与数字隔得远）；
            # 单价调整不为 0 才在名称下注明。期初 + 各列 + 跨区间 + 单价调整 = 期末（C6）。
            value = model["valuation"][key]
            note = "含未变动的" + (f'；单价调整 {wan(value["reval"], sign=True)}' if value["reval"] else "")
            row = [f'<tr class="val"><td class="sticky">估值小计<span class="amt">{note}</span></td><td></td>',
                   f'<td class="num">{amount(value["opening"])}</td>']
            for col in cols:
                minor = " minor" if col["key"] == "exchange" else ""
                row.append(f'<td class="num{minor}">{amount(value["flows"].get(col["key"], 0), sign=True)}</td>')
            if with_spans:
                row.append(f'<td class="num">{amount(value["spans"], sign=True)}</td>')
            row.append(f'<td class="num"><b>{amount(value["closing"])}</b></td></tr>')
            out.append("".join(row))
    unchanged = model["unchanged"]
    if not model["items"]:
        out.append(f'<tr class="sub"><td class="sticky" colspan="{width}">当天还没有可比较的两次盘点，或没有任何变动</td></tr>')
    out.append("</tbody></table></div>")
    if flat:
        out.append(f'<details class="plain"><summary>期初期末相同的 {len(flat)} 项 <small>当天中途有进有出，数量回到原样</small></summary>'
                   f'<div class="body">{head}')
        for key, title in GROUPS:
            part = [item for item in flat if item["group"] == key]
            if part:
                out.append(f'<tr class="grp"><td class="sticky" colspan="{width}">{esc(title)}</td></tr>')
                out.extend(rows_of(part))
        out.append("</tbody></table></div></div></details>")
    if notes:
        out.append('<ol class="fns">' + "".join(f"<li><b>{esc(name)}</b>{esc(text)}</li>" for name, text in notes) + "</ol>")
    held = [row for row in unchanged if row["quantity"]]
    if unchanged:
        worth = sum(row["value"] or 0 for row in unchanged)
        none = len(unchanged) - len(held)
        out.append(f'<details class="plain"><summary>未变动的 {len(held)} 项 <small>两头读数相同'
                   + (f"，估值 {wan(worth)}" if valued and worth else "")
                   + (f"；另有 {none} 项一直是 0，不列" if none else "") + '</small></summary><div class="body"><div class="small mut">'
                   + esc("、".join(f'{row["name"]} {row["quantity"]:,}' for row in held)) + "</div></div></details>")
    if model["unread"]:
        out.append(f'<details class="plain"><summary>当天没读到的 {len(model["unread"])} 项 <small>以前盘到过，当天的盘点都没读到</small></summary>'
                   f'<div class="body"><div class="small mut">{esc("、".join(model["unread"]))}</div></div></details>')
    out.append("</section>")
    return "".join(out)


def _pinned(row) -> bool:
    """期初调整里常驻显示的：三大货币与抽抽乐券（物品表里 kind 为「票券」的）；其余按科目折叠（11-19 用户定）。"""
    return row["name"] in PINNED_MONEY or row.get("kind") == "票券"


def _adjust_table(model, show):
    """期初调整表：只在有物品的本日期初与上日期末不同时出现，只列不同的那几样（U67-1、U69、U76）。
    隔了几天才跑时会有上百行：三大货币与抽抽乐券常驻，其余按科目各折成一块，折起来只看项数、增减与折合金额。"""
    rows = model.get("adjustments") or []
    if not rows:
        return ""
    gap = model.get("overnight")
    between = ""
    if gap:
        ran = "、".join(dict.fromkeys(gap["tasks"])) if gap["tasks"] else ""
        between = (f'上日最后一次盘点（{esc(show(gap["from"]))}）到本日第一次盘点（{esc(show(gap["to"]))}）之间'
                   + (f'跑过：{esc(ran)}，没有当场盘' if ran else "没有记到任务，多半是手动操作") + "；")
    head = ('<div class="tw"><table><thead><tr><th class="sticky">物品</th><th class="num">上日期末<span class="sub">上次读到的数</span></th>'
            '<th class="num">期初调整</th><th class="num">本日期初<span class="sub">当天第一次读到的数</span></th></tr></thead><tbody>')

    def table(part):
        body = [head]
        for row in part:
            before, unit = _unit(row.get("price_before")), _unit(row.get("price"))
            change = (f'<span class="q">{fmt(row["delta"], sign=True)}</span><span class="amt">{amount(row["value"], sign=True)}</span>'
                      if row.get("value") is not None else fmt(row["delta"], sign=True))
            if None not in (before, unit) and before != unit:   # 金额差里含单价变化，数量减了金额也可能增
                change += f'<span class="amt">含单价 {before:,} → {unit:,}</span>'
            why = ADJUST_REASONS.get(row["reason"], ADJUST_REASONS["overnight"])
            body.append(f'<tr><td class="sticky">{esc(row["name"])}</td>'
                        f'<td class="num">{cell(row["before"], before)}<span class="amt">{esc(show(row["before_time"]))}</span></td>'
                        f'<td class="num">{change}<span class="amt">{esc(why)}</span></td>'
                        f'<td class="num"><b>{cell(row["opening"], unit)}</b><span class="amt">{esc(show(row["opening_time"]))}</span></td></tr>')
        body.append("</tbody></table></div>")
        return "".join(body)

    pinned = [row for row in rows if _pinned(row)]
    folded = [row for row in rows if not _pinned(row)]
    out = [f"<section><h2>期初调整 <small>本日期初与上日期末不同的 {len(rows)} 项"
           + ("；货币与抽抽乐券常驻，其余按科目折叠" if folded else "") + "</small></h2>",
           cap(("为什么", "上日期末是上一张定稿的表上的数，本日期初是当天第一次读到的数；" + between
                          + "这段差额不归任何一天的各列，不计入本日各列与损益"),
               ("恒等式", "上日期末 + 期初调整 = 本日期初"))]
    if pinned:
        out.append(table(pinned))
    titles = dict(GROUPS, money="货币票券 · 其余")
    for key in [key for key, _ in GROUPS] + sorted({row["group"] for row in folded} - {key for key, _ in GROUPS}):
        part = [row for row in folded if row["group"] == key]
        if not part:
            continue
        up, down = sum(row["delta"] > 0 for row in part), sum(row["delta"] < 0 for row in part)
        values = [row["value"] for row in part if row.get("value") is not None]
        worth = f"；折合 {amount(sum(values), sign=True)}" if values else ""
        out.append(f'<details class="plain"><summary>{esc(titles.get(key, key))} <small>{len(part)} 项：'
                   f'增 {up}、减 {down}{worth}</small></summary><div class="body">{table(part)}</div></details>')
    out.append("</section>")
    return "".join(out)


def _shop_table(model):
    shop = model["shop"]
    if not shop:
        return ""
    money = shop["gold"]
    notes = ["出售按成交时核对过的金币差"]
    if money.get("carried"):
        notes.append(f"其中 {money['carried']:,} 是金币没核上、回读库存确认全部成交，按开窗时的报价记")
    if money.get("unknown_sales"):
        notes.append(f"{'、'.join(money['unknown_sales'])} 的出售没核到金币，没有计入，混在余额项里")
    if money["unconfirmed_sales"]:
        notes.append(f'另有 {money["unconfirmed_sales"]} 笔出售未确认，未计入')
    tonic = money.get("tonic")
    extra = bool(tonic) and (tonic.get("rest") or 0) > 0
    if extra:
        notes.append(f"天赋神药多出 {tonic['rest']:,} 瓶（见下一行），余额项里混着买它的钱")
    regular = money.get("regular", True)
    bad = "" if regular else " bad"
    out = ["<section><h2>二、商店账实核对 <small>逐笔记下的 对 两头盘点；物品行上行数量、下行金额</small></h2>",
           cap(("期间", "当天的商店各段"), ("单位", "数量：个；金额：金币，写全数；金币一行为金币")),
           f'<div class="tw"><table><thead><tr><th class="sticky">物品{row_key()}</th><th class="num">盘点净额</th>'
           '<th class="num">已记账<span class="sub">补买买入</span></th><th class="num">已记账<span class="sub">出售</span></th>'
           '<th class="num">制作 ±<span class="sub">成品记账，材料按配方</span></th>'
           '<th class="num">余额项<span class="sub">= 常规采购（推算）</span></th><th>依据</th></tr></thead><tbody>',
           '<tr class="grp"><td class="sticky" colspan="7">金币</td></tr>',
           f'<tr><td class="sticky">金币</td><td class="num">{fmt(money["net"], sign=True)}</td>'
           f'<td class="num">{fmt(money["replenish"], sign=True)}</td><td class="num">{fmt(money["sales"], sign=True)}</td>'
           f'<td class="num"><span class="dim">·</span></td><td class="num{bad}">{fmt(money["residual"], sign=True)}</td>'
           f'<td class="note{bad}">{esc(("不是常规采购：" if not regular else "") + "；".join(notes))}</td></tr>']
    if tonic:
        # 天赋神药不估值，只核数量：商店里它只会被做菜、砍价用掉（12-17 无折扣店一键购买连带买进两格，见报表规则 §7）。
        if tonic["rest"] is None:
            why, mark = f"{'、'.join(tonic['missing'])} 查不到星级，做菜用量算不全，这次不核", ""
        else:
            why = f"做菜用掉 {tonic['used']:,} 瓶（份数 × 星级瓶数）；余额项平时只剩砍价花掉的十来瓶"
            if extra:
                why = (f"多了 {tonic['rest']:,} 瓶：做菜、砍价只会让它减少——像是一键购买连带买了神药（只有无折扣店卖），"
                       "或别的进账混了进来；" + why)
            mark = " bad" if extra else ""
        out.append(f'<tr><td class="sticky">天赋神药</td><td class="num">{fmt(tonic["net"], sign=True)}</td>'
                   '<td class="num"><span class="dim">·</span></td><td class="num"><span class="dim">·</span></td>'
                   f'<td class="num">{fmt(-tonic["used"], sign=True) if tonic["used"] else "0"}</td>'
                   f'<td class="num{mark}">{"·" if tonic["rest"] is None else fmt(tonic["rest"], sign=True)}</td>'
                   f'<td class="note{mark}">{esc(why)}</td></tr>')
    if shop["rows"]:
        out.append('<tr class="grp"><td class="sticky" colspan="7">料理 / 食材</td></tr>')
    for row in shop["rows"]:
        bad = ' bad' if row["mismatch"] else ""
        unit = row.get("unit")

        def worth(quantity, unit=unit):
            return None if quantity is None or unit is None else quantity * unit

        out.append(f'<tr><td class="sticky">{esc(row["name"])}</td><td class="num">{pair(row["net"], worth(row["net"]))}</td>'
                   f'<td class="num">{pair(row["replenish"] or 0, row.get("replenish_gold"))}</td>'
                   f'<td class="num">{pair(row["sales"] or 0, row.get("sales_gold"))}</td>'
                   f'<td class="num">{pair(row["cooking"] or 0, worth(row["cooking"]))}</td>'
                   f'<td class="num{bad}">{pair(row["residual"], worth(row["residual"]))}</td>'
                   f'<td class="note{bad}">{esc(("推算失配：" if row["mismatch"] else "") + row["basis"])}</td></tr>')
    out.append('</tbody></table></div><p class="small mut">补买、出售、料理制作是逐笔记下的事实；材料消耗按配方展开。'
               "常规采购不逐笔记，是余额项——不可购买的材料余额项应为 0，这是推算的自检。"
               "物品行的金额：「已记账补买」「已记账出售」两列是逐笔记下的成交金额，站在物品一边记，与金币一行正负相反"
               "（各物品出售金额之和就是金币行的「已记账出售」）；盘点净额、制作、余额项三列按本日单价折算，与表一同价。"
               "两种金额口径不同，一行之间不相加。</p></section>")
    return "".join(out)


def _assets_table(model, show):
    assets, first, last = model["assets"], model["scans"][0], model["scans"][-1]
    out = ["<section><h2>三、资产表 <small>时点家底。没有负债，所有者权益 ≡ 资产</small></h2>",
           cap(("时点", f'期初 {esc(show(first["at"]))} · 期末 {esc(show(last["at"]))} KST'),
               ("单位", "货币票券与养成材料为个；存货与合计为金币，满万以万计")),
           '<div class="tw"><table><thead><tr><th class="sticky">科目</th><th class="num">期初</th><th class="num">期末</th>'
           '<th>口径</th></tr></thead><tbody><tr class="grp"><td class="sticky" colspan="4">货币票券</td></tr>']
    for row in assets["currency"]:
        note = "面值" if row["name"] == GOLD else "不估值，只报数量"
        early = f'<span class="amt">{esc(row["opening_at"])}</span>' if row.get("opening_at") not in (None, first["id"]) else ""
        late = f'<span class="amt">截至 {esc(row["closing_at"])}</span>' if row.get("closing_at") not in (None, last["id"]) else ""
        out.append(f'<tr><td class="sticky">{esc(row["name"])}</td><td class="num">{fmt(row["opening"])}{early}</td>'
                   f'<td class="num"><b>{fmt(row["closing"])}</b>{late}</td><td class="note">{note}</td></tr>')
    for group in assets["groups"]:
        value = group["value"]
        if value:
            out.append(f'<tr><td class="sticky">{esc(group["label"])} {group["read"]} 项</td><td class="num">{wan(value["opening"])}</td>'
                       f'<td class="num"><b>{wan(value["closing"])}</b></td><td class="note">按月度最高价</td></tr>')
        else:
            out.append(f'<tr><td class="sticky">{esc(group["label"])}</td><td class="num">{group["read"]} 项有读数</td>'
                       f'<td class="num">{group["read"]} 项有读数</td><td class="note">不估值，数量见表一</td></tr>')
    total = assets["total"]
    label = "资产合计 = 所有者权益" if total["valued"] else "金币（存货未估值）"
    out.append(f'<tr class="sum"><td class="sticky">{label}</td><td class="num">{wan(total["opening"])}</td>'
               f'<td class="num">{wan(total["closing"])}</td><td class="note">金币面值 + 存货估值；不估值的科目不进合计</td></tr>'
               "</tbody></table></div></section>")
    return "".join(out)


def _statement_table(model):
    statement, valued = model["statement"], model["valuation"] is not None
    out = ["<section><h2>四、收益与现金流量表 <small>左列口袋里的，中列仓库里按单价折的，右列两者之和</small></h2>",
           cap(("期间", f'{esc(model["game_day"])} 游戏日'), ("单位", "金币，满万以万计（金额表）")),
           '<div class="tw"><table><thead><tr><th class="sticky">项目</th><th class="num">现金<span class="sub">金币</span></th>'
           '<th class="num">存货估值变动</th><th class="num">损益<span class="sub">= 现金 + 存货</span></th><th>依据</th></tr></thead><tbody>']
    carried, adjustment = statement.get("carried"), statement.get("adjustment")
    if carried and adjustment:
        out.append(f'<tr><td class="sticky">上日期末</td><td class="num">{fmt(carried["cash"])}</td>'
                   f'<td class="num">{wan(carried["stock"])}</td><td class="num">{wan(carried["total"])}</td>'
                   '<td class="note">各物品上次读到的数</td></tr>'
                   f'<tr class="sub"><td class="sticky">期初调整</td><td class="num">{fmt(adjustment["cash"], sign=True)}</td>'
                   f'<td class="num">{amount(adjustment["stock"], sign=True)}</td><td class="num">{amount(adjustment["total"], sign=True)}</td>'
                   '<td class="note">上一日结账那次盘点没读到的，补上读数后的差；不计入本日合计</td></tr>')
    out.append(f'<tr><td class="sticky">期初</td><td class="num">{fmt(statement["opening"]["cash"])}</td>'
               f'<td class="num">{wan(statement["opening"]["stock"])}</td><td class="num">{wan(statement["opening"]["total"])}</td>'
               f'<td class="note">{"调整后，" if adjustment else ""}当天第一次盘点</td></tr>')
    totals = statement["totals"]
    invested = totals.get("investing")   # 有投资活动（刷粉）的日子才不是 None
    current = None
    for row in statement["rows"]:
        if row["group"] != current:
            current = row["group"]
            if current == "investing" and totals["cash"] is not None:
                # 投资活动之前先结出本日损益：花在刷粉上的金币不算损益（U86）
                out.append(f'<tr class="sum"><td class="sticky">本日损益</td>'
                           f'<td class="num">{fmt(totals["cash"] - (invested or 0), sign=True)}</td>'
                           f'<td class="num">{amount(totals["stock"], sign=True)}</td>'
                           f'<td class="num">{amount(totals["profit"], sign=True)}</td>'
                           '<td class="note">不含投资活动</td></tr>')
            out.append(f'<tr class="grp"><td class="sticky" colspan="5">{GROUP_TITLE[current]}</td></tr>')
        investing = row["group"] == "investing"
        tag = f'<span class="tag {row["col"]}">{esc(KIND_LABEL[row["col"]])}</span> ' if row["col"] and not row["part"] else ""
        profit = None if row["cash"] is None or row["part"] or investing else row["cash"] + (row["stock"] or 0)
        stock = '<td class="num"><span class="dim">·</span></td>' if row["part"] or not valued or investing \
            else f'<td class="num">{amount(row["stock"], sign=True)}</td>'
        name = f'<span class="mut">其中：</span>{esc(row["label"])}' if row["part"] else esc(row["label"])
        shown = '<span class="dim">·</span>' if investing else amount(profit, sign=True)
        out.append(f'<tr{" class=sub" if row["part"] else ""}><td class="sticky">{tag}{name}</td>'
                   f'<td class="num">{fmt(row["cash"], sign=True)}</td>{stock}'
                   f'<td class="num">{shown}</td><td class="note">{BASIS_LABEL[row["basis"]]}'
                   + ("，不计入损益" if investing and not row["part"] else "") + "</td></tr>")
    if invested is None:
        out.append(f'<tr class="sum"><td class="sticky">本日合计</td><td class="num">{fmt(totals["cash"], sign=True)}</td>'
                   f'<td class="num">{amount(totals["stock"], sign=True)}</td><td class="num">{amount(totals["profit"], sign=True)}</td>'
                   '<td class="note">现金列 = 金币盘点差</td></tr>')
    else:
        whole = None if totals["profit"] is None else totals["profit"] + invested
        out.append(f'<tr class="sum"><td class="sticky">本日合计</td><td class="num">{fmt(totals["cash"], sign=True)}</td>'
                   f'<td class="num">{amount(totals["stock"], sign=True)}</td><td class="num">{amount(whole, sign=True)}</td>'
                   '<td class="note">现金列 = 金币盘点差；右列 = 本日损益 + 投资活动，是资产合计的变动</td></tr>')
    out.append(f'<tr class="sum"><td class="sticky">期末</td><td class="num">{fmt(statement["closing"]["cash"])}</td>'
               f'<td class="num">{wan(statement["closing"]["stock"])}</td><td class="num">{wan(statement["closing"]["total"])}</td>'
               '<td class="note">= 期初 + 本日合计 = 表三合计</td></tr>')
    if statement["other_currencies"]:
        others = "、".join(f"{name} {'(' + format(-value, ',') + ')' if value < 0 else '+' + format(value, ',')}"
                          for name, value in statement["other_currencies"].items())
        out.append(f'<tr class="sub"><td class="sticky" colspan="5">其他货币与票券不计入合计：{esc(others)}</td></tr>')
    out.append("</tbody></table></div>")
    if not valued:
        out.append('<p class="small mut">存货还没有单价，本表只有现金一列。</p>')
    out.append("</section>")
    return "".join(out)


def _products(items, read_only=()) -> str:
    """一格里的产出：「金币 +3,000、兽肉 +240」；只有读数的东西跟在后面、着淡色。"""
    text = "、".join(f'{esc(item["name"])} {fmt(item["quantity"], sign=True)}' for item in items)
    seen = "、".join(f'{esc(item["name"])} {item["quantity"]:,}' for item in read_only)
    if seen:
        text += ("；" if text else "") + f'<span class="dim">读到 {seen}（盘点不扫，未计入）</span>'
    return text or '<span class="zero">–</span>'


def _collect_section(model):
    """五、吸取：有掉落记录时按卡带列产出（盘点总数按读数分摊），没有时只列吸完的卡。"""
    collect = model["collect"]
    if not collect["runs"]:
        return ""
    state = f'<span class="chip warn">{collect["abnormal"]} 段未正常结束</span>' if collect["abnormal"] \
        else '<span class="chip ok">正常结束</span>'
    by_card = collect.get("by_card")
    if not by_card or not by_card["recorded"]:
        chips = "".join(f'<span class="chip">{esc(card_name(card))}</span>' for card in collect["cards"] or ())
        return (f'<section><h2>五、吸取 <small>{collect["runs"]} 段</small></h2><div class="chips">{state}{chips}</div>'
                '<p class="small mut">没有记录吸取掉落（「记录吸取掉落」关着），不拆分卡产出；产出见表一「吸取」列。'
                + ("" if collect["cards"] is not None else "没走到正常结束点的那一段，卡带不记名。") + "</p></section>")
    valued = model["valuation"] is not None
    out = [f'<section><h2>五、吸取 · 分卡产出 <small>{collect["runs"]} 段</small></h2><div class="chips">{state}</div>',
           cap(("期间", f'{esc(model["game_day"])} 游戏日的吸取各段'),
               ("单位", "个" + ("；折合为金币，满万以万计" if valued else ""))),
           '<div class="tw"><table><thead><tr><th class="sticky">卡带</th><th>进入</th>'
           '<th>产出<span class="sub">各卡读到的数；与盘点的差在「卡带未知」</span></th>'
           + ('<th class="num">折合金币<span class="sub">金币面值 + 存货估值</span></th>' if valued else "")
           + "</tr></thead><tbody>"]
    for row in by_card["rows"]:
        name = card_name(row["card"]) if row["card"] else "未识别卡带"
        if not row["recorded"]:
            out.append(f'<tr class="sub"><td class="sticky">{esc(name)}</td><td>吸完</td>'
                       f'<td class="note">未记录掉落</td>' + ('<td class="num"><span class="dim">·</span></td>' if valued else "")
                       + "</tr>")
            continue
        entered = f'{row["visits"]} 次' + (" · 吸完" if row["complete"] or row["finished"] else " · 没吸完")
        notes = [f'{row["points"]} 个点']
        if row["unread"]:
            notes.append(f'{row["unread"]} 条没读成')
        if row["stuck"]:
            notes.append(f'{row["stuck"]} 个点列表卡住')
        worth = ""
        if valued:
            extra = f'<span class="amt">{len(row["unpriced"])} 项没有单价</span>' if row["unpriced"] else ""
            worth = f'<td class="num">{amount(row["value"])}{extra}</td>'
        out.append(f'<tr><td class="sticky">{esc(name)}</td><td>{esc(entered)}<span class="amt">{esc("，".join(notes))}</span></td>'
                   f'<td class="note">{_products(row["items"], row["read_only"])}</td>{worth}</tr>')
    rest = by_card["unallocated"]
    if rest["items"]:
        worth = f'<td class="num">{amount(rest["value"])}</td>' if valued else ""
        out.append(f'<tr class="val"><td class="sticky">卡带未知</td><td></td><td class="note">{_products(rest["items"])}</td>'
                   f"{worth}</tr>")
    out.append("</tbody></table></div>")
    runs, recorded, covered = by_card["runs"], by_card["recorded"], by_card["covered"]
    basis = ("各卡是它自己读到的数，不按盘点缩放；盘点与读数的差列在「卡带未知」：正数是盘点比读到的多（走路碰到的、没读到的），"
             "负数是读到的比盘点多。")
    if covered < runs:
        basis += (f"{runs} 段吸取里有 {runs - covered} 段" + ("没有掉落记录或" if recorded < runs else "")
                  + "有吸完的卡没记录，那几张卡的产出也在「卡带未知」里。")
    out.append(f'<p class="small mut">{basis}各卡加上卡带未知等于表一「吸取」列（自检 C8）。'
               "同一张卡一天里进了几次合成一行；读数来自放技能时左侧的获得列表，只用来分摊，总数以盘点为准。</p></section>")
    return "".join(out)


def _exchange_block(model, show):
    """六、商店兑换：当天去过代币商店才有。资产表、收益表只给一行合计，明细都在这里（用户 11-25 定）。"""
    section = model.get("exchange")
    if not section:
        return ""
    chips = [f'<span class="chip">{section["runs"]} 段</span>'] if section["runs"] else []
    chips += [f'<span class="chip warn">{esc(FLAG_LABEL.get(flag, flag))}</span>' for flag in section["flags"]]
    if section["pending"]:
        chips.append('<span class="chip warn">买到的还没盘</span>')
    out = ['<section><h2>六、商店兑换 <small>代币商店：主页面九家与赛季活动</small></h2>'
           + (f'<div class="chips">{"".join(chips)}</div>' if chips else ""),
           cap(("期间", f'{esc(model["game_day"])} 游戏日'), ("单位", "个（数量表）；金币一行为金币，代币为各店自己的代币"))]
    if section["items"] or section["spans"]:
        out.append('<div class="tw"><table><thead><tr><th class="sticky">兑换所得</th><th class="num">变动</th></tr></thead><tbody>')
        for row in section["items"]:
            out.append(f'<tr><td class="sticky">{esc(row["name"])}</td><td class="num">{fmt(row["quantity"], sign=True)}</td></tr>')
        for span in section["spans"]:
            merged = "、".join(KIND_LABEL[kind] for kind in span["cols"])
            out.append(f'<tr class="sub"><td class="sticky">{esc(span["name"])}</td><td class="num">{fmt(span["delta"], sign=True)}'
                       f'<span class="amt">与{esc(merged)}合成一笔（{esc(span["from"])}→{esc(span["to"])}）</span></td></tr>')
        out.append("</tbody></table></div>")
    visits = section["visits"]
    if section["runs"] and not (section["items"] or section["spans"]):
        out.append('<p class="small mut">这一段的盘点里没有兑换带来的变化。</p>')
    elif not section["runs"]:
        if section["pending"]:
            text = ("买成过，买到的还没盘：下一个收尾位置（商店套利收尾、结束游戏、手动结账）盘到票券与养成材料才进表，"
                    "隔到次日才盘的记在次日的期初调整。")
        elif all(visit["spent"] == 0 for visit in visits):
            text = "去过代币商店，一件没买成，库存不受影响。"
        else:
            # 兑换的始标记要等代币商店做完、回到主页才留：任务在那之前停了就只有到店记录。缺标记不等于没买成。
            text = ("有到店记录，但没有可归账的兑换记录：兑换记录要等代币商店做完、回到主页才留，任务在那之前停下就会这样。"
                    + ("下表花掉不为 0 的店买成过东西，" if any(visit["spent"] for visit in visits)
                       else "离店余额没读到的店买没买成无从判断，")
                    + "买到的不在这一节，记在它所在那一段的列里。")
        out.append(f'<p class="small mut">{text}</p>')
    if visits:
        out.append('<div class="tw"><table><thead><tr><th class="sticky">主页面商店</th><th class="num">进店余额</th>'
                   '<th class="num">离店余额</th><th class="num">花掉</th><th>时刻</th></tr></thead><tbody>')
        for visit in visits:
            spent = '<span class="dim">·</span>' if visit["spent"] is None else fmt(visit["spent"])
            out.append(f'<tr><td class="sticky">{esc(visit["shop"])}</td><td class="num">{fmt(visit["entered"])}</td>'
                       f'<td class="num">{fmt(visit["left"])}</td><td class="num">{spent}</td>'
                       f'<td>{esc(show(visit["entered_at"]))}' + (f'–{esc(show(visit["left_at"]))}' if visit["left_at"] else "")
                       + "</td></tr>")
        out.append("</tbody></table></div>")
    notes = ["票券与养成材料的变动从上一次读到它算到收尾那一盘，其间吸取与商店套利按设计不动这一类"]
    if section["combined"]:
        notes.append("与商店套利同一段时，金币、天赋神药按代币商店前后两次顶栏读数之差拆给兑换，余下的归商店套利")
    if section["unsplit"]:
        notes.append(f'{"、".join(section["unsplit"])}的顶栏没读全，没能拆给兑换，与商店套利动的合在一起记')
    if visits:
        notes.append("代币余额是各店右上角的读数，只列数量、不估值；赛季活动商店的代币不记")
    out.append(f'<p class="small mut">{esc("。".join(notes))}。资产表与收益表里只有「商店兑换」一行合计。</p></section>')
    return "".join(out)


def _details(model, show):
    out = ['<details><summary>各段与任务明细 <small>每一段里跑过什么、怎么结束</small></summary><div class="body"><div class="segs">']
    for segment in model["segments"]:
        kind = segment["kind"]
        chips = "".join(f'<span class="chip warn">{esc(FLAG_LABEL.get(flag, flag))}</span>' for flag in segment["flags"])
        if kind in ("collect", "shop", "powder") and "abnormal_end" not in segment["flags"]:
            chips += '<span class="chip ok">正常结束</span>'
        if (segment.get("exchange") or {}).get("combined"):
            chips += '<span class="chip">含商店兑换</span>'
        out.append(f'<div class="segc {kind}"><div class="hd"><span class="tag {kind}">{esc(KIND_LABEL[kind])}</span>'
                   f'<b>{esc(show(segment["start"]))} → {esc(show(segment["end"]))}</b>'
                   f'<span class="mut small">{segment["minutes"]} 分 · 盘点 {esc(segment["from"])}→{esc(segment["to"])}</span>'
                   f'<span class="chips">{chips}</span></div>')
        if segment["tasks"]:
            out.append("<ul>" + "".join(
                f'<li>{esc(task["label"])} <span class="dim">{esc(show(task["start"]) if task["start"] else "?")}–'
                f'{esc(show(task["end"]) if task["end"] else "?")}</span></li>' for task in segment["tasks"]) + "</ul>")
        if segment["cards"]:
            out.append(f'<div class="small mut">卡带：{esc("、".join(card_name(card) for card in segment["cards"]))}</div>')
        out.append("</div>")
    if not model["segments"]:
        out.append('<div class="small mut">当天只有一次盘点，还没有成段。</div>')
    out.append('</div></div></details><details><summary>盘点记录 <small>'
               f'{len(model["scans"])} 次</small></summary><div class="body"><div class="tw"><table><thead><tr>'
               '<th class="sticky">#</th><th>时刻</th><th>位置</th><th>范围</th><th class="num">秒</th><th class="num">页</th>'
               '<th class="num">读到</th><th class="num">判 0</th><th>未知</th><th class="num">金币</th></tr></thead><tbody>')
    for scan in model["scans"]:
        unknown = esc("、".join(scan["unknown"])) or '<span class="zero">–</span>'
        out.append(f'<tr><td class="sticky">{esc(scan["id"])}</td><td>{esc(show(scan["at"]))}</td><td>{esc(scan["label"] or "")}</td>'
                   f'<td>{esc("+".join(scan["scope"]) or ("只找几样" if scan.get("powder") else ""))}'
                   f'{"" if scan["complete"] else "（没盘完）"}'
                   f'{"（存货退出重扫过）" if scan.get("retried") else ""}</td>'
                   f'<td class="num">{scan["seconds"]}</td><td class="num">{scan["pages"]}</td><td class="num">{scan["read"]}</td>'
                   f'<td class="num">{scan["absent"]}</td><td>{unknown}</td><td class="num">{fmt(scan["gold"])}</td></tr>')
    out.append("</tbody></table></div></div></details>")
    return "".join(out)


def _subsequent_block(model, show):
    """期后事项（U82）：本日期末是换日后那一盘时，09:00 KST 之后到那一盘之间做了什么。这些都已计入本日各表。"""
    after = model.get("subsequent")
    if not after:
        return ""
    lines = []
    if after["tasks"]:
        lines.append(f'还在跑：{esc("、".join(after["tasks"]))}')
    for row in after["sales"]:
        gold = "金币未核到" if row["unknown"] else f'金币 {fmt(row["gold"], sign=True)}'
        lines.append(f'出售 {esc(row["name"])} {fmt(row["quantity"])} 个（{gold}）')
    if after["cooked"]:
        lines.append("做菜：" + "、".join(f'{esc(row["recipe"])} {fmt(row["made"])} 份' for row in after["cooked"]))
    for row in after["replenish"]:
        lines.append(f'补买 {esc(row["name"])} {fmt(row["quantity"])} 个，花费 {fmt(row["spent"])} 金币用的是次日的限购：'
                     '花费移到次日的表，买到的东西留在本日')
    for at in after["purchases"]:
        lines.append(f'② 一键购买（{esc(show(at))}）用的是次日的限购，金额没有逐笔记录，记在本日')
    if after["cards"]:
        lines.append("吸取：" + "、".join(esc(card_name(card)) for card in after["cards"]))
    if not lines:
        lines.append("没有逐笔记录的活动")
    return (f'<section><h2>期后事项 <small>换日（{esc(show(after["boundary"]))}）之后到期末那一盘（{esc(show(after["closing"]))}）'
            '之间，已计入本日各表</small></h2><div class="small mut">一种业务从头做到尾、两头的盘点接得上的，跨过 09:00 KST '
            '也整段记在开始那天；要动用新一天额度（购入、补买、吸取下一张卡）之前，运行时会先盘一次把两天切开。</div>'
            '<ul class="small">' + "".join(f"<li>{line}</li>" for line in lines) + "</ul></section>")


def _balance_block(model, show):
    """期末余额（结转）：结账定稿的表才有，折叠着。当天读到过的就是上面各表的期末，这里只把当天一次也没读到、沿用更早读数的列出来。"""
    balance = model.get("balance") or {}
    rows = balance.get("items") or {}
    if not rows:
        return ""
    opened = model["scans"][0]["at"]
    kept = sorted(((name, row) for name, row in rows.items() if str(row.get("at")) < opened),
                  key=lambda pair: (str(pair[1].get("at")), pair[0]))
    held = [(name, row) for name, row in kept if row.get("quantity")]
    out = [f'<details><summary>期末余额 <small>{len(rows)} 项，结转到下一日'
           + (f'；{len(kept)} 项当天没读到、沿用更早的读数' if kept else "") + '</small></summary><div class="body">'
           '<div class="small mut">这张表定稿时每样东西的数：各自当天最后一次读到的。下一日的「上日期末」取自这里，'
           '与下一日第一次读到的数不同的，差额记在下一日的期初调整，这张表不再改。当天读到过的就是上面各表的期末，不重复列'
           + (f'；当天一次也没读到的有 {len(kept)} 项，沿用上一张表的数'
              + (f'，下面列出手里有的 {len(held)} 项' if held else "")
              + (f'（另有 {len(kept) - len(held)} 项是 0，不列）' if len(held) < len(kept) else "") + "。" if kept else "。")
           + "</div>"]
    if held:
        out.append('<div class="tw"><table><thead><tr><th class="sticky">物品</th><th class="num">期末余额</th>'
                   '<th>读到的时刻</th></tr></thead><tbody>')
        for name, row in held:
            out.append(f'<tr><td class="sticky">{esc(name)}</td><td class="num">{cell(row.get("quantity"), row.get("unit"))}</td>'
                       f'<td>{esc(show(row.get("at")))}（沿用）</td></tr>')
        out.append("</tbody></table></div>")
    out.append("</div></details>")
    return "".join(out)


def _page(title, body, *, script=True) -> str:
    body = re.sub(r'(<tr class="[a-z]+">)<td class="sticky" colspan="(\d+)">(.*?)</td></tr>',
                  lambda match: f'{match.group(1)}<td class="sticky">{match.group(3)}</td>'
                                f'<td colspan="{int(match.group(2)) - 1}"></td></tr>', body)
    return ('<!doctype html>\n<html lang="zh-CN">\n<head>\n<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">\n'
            f'<meta name="color-scheme" content="light dark">\n<title>{esc(title)}</title>\n<style>{CSS}</style>\n</head>\n<body>\n'
            f'<div class="wrap">\n{body}\n</div>\n' + (f"<script>{JS}</script>\n" if script else "") + "</body>\n</html>\n")


NOTICE_INLINE_NAMES = 6     # 提醒带的名单不超过这么多项就直接列出，再多折叠起来，点开看全份


def _notice(notice) -> str:
    """一条提醒：一句话说明，带名单的（names）在句子下面另起一行列全，长名单折叠。"""
    names = notice.get("names") or []
    out = [f'<div class="alert {notice["level"]}">{"" if notice["level"] == "info" else "⚠ "}{esc(notice["text"])}']
    if names:
        listed = f'<div class="names">{esc("、".join(names))}</div>'
        out.append(listed if len(names) <= NOTICE_INLINE_NAMES
                   else f'<details class="plain"><summary>{len(names)} 项名单</summary>{listed}</details>')
    out.append("</div>")
    return "".join(out)


def render_day_html(model) -> str:
    """某一个游戏日的日报。"""
    show = clock(model["game_day"])
    parts = [_header(model, show)]
    if model["notices"]:
        parts.append('<section class="alerts">' + "".join(_notice(notice) for notice in model["notices"]) + "</section>")
    parts.append('<details class="rules"><summary>适用准则 <small>编制基础与统计口径</small></summary><div class="body">'
                 + "".join(f'<div class="rule"><b>{esc(title)}</b><p>{text}</p></div>' for title, text in RULES)
                 + "</div></details>")
    parts += [_kpis(model), _timeline(model, show), _adjust_table(model, show), _stock_table(model, show), _shop_table(model),
              _assets_table(model, show), _statement_table(model), _subsequent_block(model, show), _collect_section(model),
              _exchange_block(model, show), _powder_block(model, show)]
    parts.append(_details(model, show))
    parts.append(_balance_block(model, show))
    parts.append('<section><h2>自检</h2><div class="checks">' + "".join(
        f'<div class="{"" if check["ok"] else "bad"}">{esc(check["name"])} <span class="mut">· {esc(check["detail"])}</span></div>'
        for check in model["checks"]) + "</div></section>")
    parts.append(f'<footer><span>做账规则第 {model["rule_version"]} 版 · 一日的账只算到当天最后一次盘点（接得上的跨日段算开始那天），隔夜的变化记成次日的期初调整 · '
                 '数据来源：账号存档与库存历史 · 本页由凭证现场生成，重算不改数据</span>'
                 f'<span>摘要：{esc(model["summary"])}</span><span><a href="index.html">多日总览</a></span></footer>')
    return _page(f'库存日报 {model["game_day"]}', "\n".join(part for part in parts if part))


def _spark(values) -> str:
    points = [value for value in values if value is not None]
    if len(points) < 2:
        return ""
    low, high = min(points), max(points)
    spread = (high - low) or 1
    step = 120 / (len(points) - 1)
    path = " ".join(f"{index * step:.1f},{26 - (value - low) / spread * 24:.1f}" for index, value in enumerate(points))
    return f'<svg width="120" height="28" viewBox="0 0 120 28" role="img"><polyline fill="none" stroke="currentColor" stroke-width="1.5" points="{path}"/></svg>'


def render_index_html(models) -> str:
    """多日总览：从各日的报表模型聚合，不重读凭证。"""
    days = sorted(models, key=lambda model: model["game_day"], reverse=True)
    rows = []
    for model in days:
        kpis = model["kpis"]
        rows.append(f'<tr><td class="sticky"><a href="{esc(model["game_day"])}.html">{esc(model["game_day"])}</a></td>'
                    f'<td>{STATUS_LABEL[model["status"]]}</td><td class="num">{fmt(kpis["gold_delta"], sign=True)}</td>'
                    f'<td class="num">{fmt(kpis["shop_cash"], sign=True)}</td><td class="num">{amount(kpis["profit"], sign=True)}</td>'
                    f'<td class="num">{kpis["collect_items"]}</td><td class="num">{kpis["scans"]}</td>'
                    f'<td class="num">{kpis["warnings"] or "–"}</td></tr>')
    oldest = list(reversed(days))
    charts = [("金币余额", [model["statement"]["closing"]["cash"] for model in oldest]),
              ("商店现金净额", [model["kpis"]["shop_cash"] for model in oldest]),
              ("吸取变动项数", [model["kpis"]["collect_items"] for model in oldest])]
    figures = "".join(f"<figure>{esc(title)}{_spark(values)}</figure>" for title, values in charts if _spark(values))
    month = days[0]["game_day"][:7] if days else ""
    monthly = [model["kpis"] for model in days if model["game_day"].startswith(month)]
    body = ('<header class="sheet"><h1>库存总览</h1><div class="meta">'
            f'<span>近 <b>{len(days)}</b> 个有盘点的游戏日</span><span>本月（{esc(month)}）金币净变动 '
            f'<b>{fmt(sum(kpis["gold_delta"] or 0 for kpis in monthly), sign=True)}</b>，商店现金净额 '
            f'<b>{fmt(sum(kpis["shop_cash"] or 0 for kpis in monthly), sign=True)}</b></span></div></header>'
            + (f'<section class="spark">{figures}</section>' if figures else "")
            + '<section><div class="tw"><table><thead><tr><th class="sticky">游戏日</th><th>状态</th><th class="num">金币净变动</th>'
              '<th class="num">商店现金净额</th><th class="num">损益</th><th class="num">吸取项数</th><th class="num">盘点</th>'
              '<th class="num">提醒</th></tr></thead><tbody>' + "".join(rows) + "</tbody></table></div></section>")
    return _page("库存总览", body)


def render_entry_html(accounts, folder: str) -> str:
    """安装目录里的入口页：各存档最近一天的报表。只有一个存档时直接跳过去，跳不过去就点链接。

    accounts：[{name, day, status, summary, as_of, latest, index}]，latest / index 是 file:// 地址；folder 是报表目录的地址。
    """
    rows = []
    for account in accounts:
        when = clock(account["day"])(account["as_of"]) if account.get("as_of") else ""
        links = [f'<a href="{esc(account["latest"])}">{esc(account["day"])} 日报</a>']
        if account.get("index"):
            links.append(f'<a href="{esc(account["index"])}">多日总览</a>')
        rows.append(f'<tr><td class="sticky">{esc(account["name"])}</td><td>{" · ".join(links)}</td>'
                    f'<td>{STATUS_LABEL.get(account.get("status"), "")}</td><td>{esc(when)}</td>'
                    f'<td class="note">{esc(account.get("summary") or "")}</td></tr>')
    jump = ""
    if len(accounts) == 1:
        target = json.dumps(accounts[0]["latest"]).replace("</", "<\\/")
        jump = f"<script>location.replace({target});</script>"
    body = ('<header class="sheet"><h1>库存报表</h1><div class="meta"><span>每次记账盘点后自动更新</span>'
            f'<span>报表都在 <a href="{esc(folder)}">存档目录的 inventory_reports</a> 里，这一页只是入口</span></div></header>'
            '<section><div class="tw"><table><thead><tr><th class="sticky">存档</th><th>报表</th><th>状态</th>'
            '<th>更新（KST）</th><th>摘要</th></tr></thead><tbody>' + "".join(rows) + "</tbody></table></div></section>" + jump)
    return _page("库存报表", body, script=False)
