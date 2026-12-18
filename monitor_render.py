# -*- coding: utf-8 -*-
"""HTML 渲染，仅允许读取资源、不联网或写文件；构造只保存运行依赖，context 仅兼容旧入口，不增加状态。"""
import hashlib
import html as html_lib
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from market_sessions import US_TZ


_VOL_ET = re.compile(r'（截至 (\d{1,2}:\d{2}) ET）$')


def _volume_clock(metric, day):
    match = _VOL_ET.search(metric or '')
    if not match:
        return None
    try:
        local = datetime.strptime(f'{day} {match[1]}', '%Y-%m-%d %H:%M').replace(tzinfo=US_TZ)
    except ValueError:
        return None
    return local.astimezone(timezone(timedelta(hours=8)))
from monitor_rules import _ARROW_RSI_UP, _ARROW_RSI_DOWN, day_change_amount, drawdown_alert
from page_assets import COST_PANEL_HTML, COPY_TEXT_JS, notes_body, TRACK_JS, TRACK_STYLE

# 2026-11-20 23:xx 用户定稿：除「仓位」外的其它分组两两并排，与长短持仓同款双卡。
# 顺序即页面顺序；最后一行只有「房地产」，标题单独占左半、清单仍跨两列。
# 数据与统计口径仍用 GROUPS / _display_groups()，这里只管首页怎么摆。
STAT_FIND_HTML = ('<span class="stat-find"><input id="statFindInput" type="text" maxlength="5" placeholder="代码" aria-label="按股票代码定位" autocapitalize="characters" autocomplete="off" autocorrect="off" spellcheck="false" enterkeyhint="search"><button type="button" id="statFindBtn">FIND</button></span>')


GROUP_DUAL_PAIRS = (
    ("focus", "index_funds"),
    ("technology", "healthcare"),
    ("financials", "energy"),
    ("industrials", "materials"),
    ("utilities", "communications"),
    ("consumer_staples", "consumer_discretionary"),
    ("real_estate",),
)


# 「强制刷新」按钮：清掉 Cache Storage / Service Worker，再带时间戳参数重新加载，绕开浏览器和 CDN 缓存
HARD_REFRESH_JS = (
    "(function(){var b=document.getElementById('btnHardRefresh');if(!b)return;"
    "b.onclick=async function(){b.disabled=true;b.textContent='刷新中…';"
    "try{if(window.caches){var ks=await caches.keys();await Promise.all(ks.map(function(k){return caches.delete(k);}));}"
    "if(navigator.serviceWorker){var rs=await navigator.serviceWorker.getRegistrations();"
    "await Promise.all(rs.map(function(r){return r.unregister();}));}}catch(e){}"
    "var u=new URL(location.href);u.hash='';u.searchParams.delete('focus');u.searchParams.delete('edit');"
    "u.searchParams.set('_mm_reset_view','1');u.searchParams.set('_r',String(Date.now()));location.replace(u.toString());};})();"
)


# 产物构建期剥离 CSS 注释（2026-11-01）：源码（page_assets.py 的 PAGE_CSS、cost_panel.css）
# 里保留了大量中文说明注释，这些注释在 gzip 之后仍占整页约 23KB —— 线上 index.html 压缩后
# 140KB，注释就占 16%（实测剥离后 140,183 → 117,451 字节）。产物是生成物、线上不需要人读，
# 源码照旧保留注释。已校验 CSS 里没有 content:"/*" 这类字面量、url() 只有 1 处且不含注释符，
# 剥离对渲染零影响。
_STYLE_BLOCK = re.compile(r"(<style[^>]*>)(.*?)(</style>)", re.S)
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)


def strip_css_comments(css):
    """剥掉一段 CSS 里的注释（源码对照、产物构建都用它，保证两边口径一致）。"""
    return _CSS_COMMENT.sub("", css)


def _strip_css_comments(page):
    def _one(m):
        return m.group(1) + strip_css_comments(m.group(2)) + m.group(3)
    return _STYLE_BLOCK.sub(_one, page)


# 产物构建期瘦身（2026-11-01）：内联快照 <script id="snapshotData"> 只保留前端真正会读的字段。
# 这几个字段是**服务端渲染的输入**——页面上的共识价、财报日期、名单、目标价覆盖都已经渲染进
# HTML 里了，前端 JS（cost_panel.js / run-status.js / 页面内联脚本）从不读取它们，
# 却占了内联快照的 93%（141KB 里的 131KB）。status.json 仍保留完整字段，发布证据不受影响。
# 用黑名单而不是白名单：以后新增字段自动带进内联快照，不会被静默丢掉；
# 若将来前端要消费其中某个字段，把它的键从这里删掉即可（并补一条测试断言）。
_SNAPSHOT_DROP_KEYS = ("track_closes", "consensus", "earnings", "signal_members", "target_overlays",
                       "earnings_week", "reference_alerts")


def slim_snapshot(snapshot):
    if not isinstance(snapshot, dict):
        return snapshot
    return {k: v for k, v in snapshot.items() if k not in _SNAPSHOT_DROP_KEYS}


# 个股/ETF 表统一用固定列宽，三张表（警示 / ETF / 折叠的无异动）栏位才能上下对齐
STK_COLS = ('<colgroup><col class="c-sym"><col class="c-px"><col class="c-target"><col class="c-earn"><col class="c-sig"></colgroup>')
# 持仓名单按 BASE 缓存（渲染器实例只允许持有 _context，不能把缓存挂到 self 上）
_POSITION_SYMBOLS = {}


# 表头已于 2026-10-15 按用户要求整行删除：各行自己写「美东 10/22 盘后」，不需要「名称｜财报」提示
STK_HEAD = ''


# 方向提到「框标题」上的栏目：名单里不再逐条画三角，▲/▼ 只出现在每个框的标题里。
# 量比按涨跌、布林+RSI 按上下轨、均线穿越按上穿/跌破、长均线触及按现价在均线哪一侧。
# 只改这几栏——涨跌幅等栏目行内三角照旧，别把没要求的栏目一起改了。
# 所有按方向分组的栏目都分框展示：三角只出现在框标题（也就是名单最前面），
# 单独指标和组合条件同一套位置、同一套大小，不再一个在名称前一个在名称后。
_BLOCK_PANEL_KINDS = ("ma_dev", "vol_ratio", "boll_rsi", "ma", "ma_cross", "ma_band",
                      "rsi", "boll", "chg")


# 框标题已经写明方向的栏目，行尾不再重复同一句话（布林+RSI 曾经标题行尾都写
# 「上轨▲ · RSI 2条 ↑超买」）。量比那种带数值的照旧保留。
_NO_ROW_METRIC_KINDS = ("boll_rsi", "rsi")


# 主表描述与统计面板：▲/↑ 使用上涨数值绿，▼/↓ 使用下跌数值红。
# 箭头独立着色，正文自身的指标灯色不变；规则表使用自己的 ar-* 类。
_ARROW_CLASSES = (("▲", "arrow-band-up"), ("▼", "arrow-band-down"),
                  (_ARROW_RSI_UP, "arrow-rsi-up"), (_ARROW_RSI_DOWN, "arrow-rsi-down"))


# 描述与统计里带正负号的百分比与金额（异动 +8.3%、波动 -9.8%、涨跌幅 -5.47% 后接 U+2002 与涨跌金额 +12.35）数字单独用涨跌色：
# +绿 var(--up) / -红 var(--down)；文字与名称前的灯条仍按条件灯级着色。
# 「±3.1%」（平时波动区间）不是方向，前面带 ± 的不匹配；0 不上色。输入必须是已转义文本。
_SIGNED_PCT_RE = re.compile(r"(?<![±\d.])([+\-\u2212])(\d[\d,]*(?:\.\d+)?)%|(?<=\u2002)([+\-\u2212]?)(\d[\d,]*\.\d+)(?![\d%])")


def pct_html(escaped_text):
    def repl(match):
        sign, num = (match[1], match[2]) if match[1] else (match[3], match[4])
        try:
            value = float(num.replace(",", ""))
        except ValueError:
            return match[0]
        if value == 0 or not sign:
            return match[0]
        cls = "num-up" if sign == "+" else "num-down"
        return f'<span class="{cls}">{sign}{num}{"%" if match[1] else ""}</span>'
    return _SIGNED_PCT_RE.sub(repl, str(escaped_text))


# 描述分类只用于排版，灯色只认对应指标 marks，不从整行灯色或文案猜灯。
_SIGNAL_DESCRIPTION_RULES = (
    ("rsi", re.compile(r"^RSI\b")),
    ("boll", re.compile(r"^(?:盘中突破|盘中跌破|突破|跌破|触及|逼近)布林[上下]轨")),
    ("boll_rsi", re.compile(r"^布林\s*\+\s*RSI")),
    ("chg", re.compile(r"^(?:异动|波动)\s*[+-]?\d")),
    ("vol_ratio", re.compile(r"^(?:盘中|最近完整日)?量比")),
    ("ma", re.compile(r"^(?:日内触及|现价贴近|贴近|触及|上穿|跌破|偏离)\d+日(?:弱)?均线")),
    ("low52", re.compile(r"^(?:52周低位|触及52周新低|仍在52周低位|距52周低点)")),
    ("target", re.compile(r"^(?:距目标价|目标价|手填目标价|今日上穿目标价|今日跌破目标价|在目标价|现价[超低]\d|(?:上穿|跌破)\s+\d[\d.,]*\s+[+-]\d)")),
)


POSITION_ZONES = (("long", "长持仓"), ("short", "短持仓"))


_GRAY_RSI_RE = re.compile(r"RSI ([123])条\s*[↑↓]?(超买|超卖)")

# 2026-11-28 用户：紫灯「达到」清单不再写「现价超／现价低」；
# 旧快照的 detail 里可能仍带这两个词，渲染前统一剥掉，数字口径不变。
_TARGET_REACHED_WORDS_RE = re.compile(r"现价[超低](?=\d)")


def _strip_target_reached_words(text):
    return _TARGET_REACHED_WORDS_RE.sub("", str(text))


def _reverse_rsi_description(text, side):
    """只为与选中布林轨反向的RSI显示事实加（反），不修改判灯或原始文本。"""
    if side not in ("上轨", "下轨"):
        return text
    opposite = "超卖" if side == "上轨" else "超买"

    def mark(match):
        value = match[0]
        if match[1] != opposite or value.endswith("（反）"):
            return value
        return value + "（反）"

    return re.sub(r"RSI\s+[123]条\s*[↑↓]?(超买|超卖)(?:（[^）]*）)*", mark, text)


# ---------------------------------------------------------------- HTML

def fmt(v, unit="", nd=2):
    if v is None:
        return "—"
    return f"{v:,.{nd}f}{unit}"


def _block_head(shape, title):
    """框标题：文案里已经写了方向三角（如「上轨▲ · RSI 2条 ↑超买」）就不再重复前缀三角。"""
    title = str(title or "")
    return title if shape and shape in title else f"{shape} {title}".strip()


def _count_badge(level, count, label):
    """灯级计数徽章：数字直接放在灯色圆里（比「圆点 + 数字」省版面，手机上一眼看到数）。"""
    return (f'<span class="stat-badge {level}" aria-label="{html_lib.escape(label)} {count} 项">'
            f'{count}</span>')


def _collapse_button(card_id, label):
    """只显示小三角，保留触控区域及读屏名称。"""
    card_id = html_lib.escape(str(card_id), quote=True)
    label = html_lib.escape(str(label), quote=True)
    return (f'<div class="group-bottom"><button type="button" class="collapse-group" '
            f'aria-controls="{card_id}" aria-label="收起{label}">'
            f'<span class="collapse-icon" aria-hidden="true">▲</span></button></div>')


def _position_zone(d):
    """持仓内部按 hold 分两区；没标的一律算短持仓，规则不缩水。"""
    return "long" if str(d.get("hold") or "short").lower() == "long" else "short"


def _run_light(snapshot, finished_txt):
    """首页状态灯（第三排）：个股行情失败、市场风险部分缺失、空清单或完整成功。"""
    summary = snapshot.get("summary", {})
    registered = snapshot.get("registered_counts", {})
    finished_txt = html_lib.escape(str(finished_txt), quote=True)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", finished_txt):
        finished_txt = f'<span class="rt78">{finished_txt}</span>'
    # 无数据状态改叫「缺失」，避免和统计面板里「只出文字不报灯」的白灯撞名
    # （具体文案在下面按「有没有异常」拼，不再单独拼一段）
    # 2026-11-20 用户：抓不到的只数不多时别吓人——3 只以内黄字（partial），4 只起才红字（bad）；
    # 文案「成功N ·时间（北京）·失败N：名单」，旧日线另写「旧数据N：名单」；名单只露第一只，其余折进「…」，点一下展开（前端）。
    # 2026-12-02 用户：「（北京）和旧数据间距收窄」——状态灯这排各段之间从「 · 」改成不带空格的「·」，
    # 与 run-status.js 的 lightState() 同一套（JS 加载前后不跳字）；只有这支链路收窄，
    # 市场风险缺项那种长句仍用「 · 」保持可读。
    missing = list(dict.fromkeys(summary.get("missing_symbols", [])))
    stale = [s for s in dict.fromkeys(summary.get("stale_symbols", [])) if s not in missing]
    bad = missing + stale
    if bad:
        ok_n = summary.get("today_prices")
        if type(ok_n) is not int:
            ok_n = max(0, summary.get("total", 0) - len(summary.get("unsupported_symbols", [])) - len(bad))
        names = lambda lst: html_lib.escape(lst[0]) + ("…" if len(lst) > 1 else "")
        # 与成功时同一格式：成功 N ·时间（北京），失败名单跟在后面；名单只露第一只，其余折进「…」
        parts = [f"成功 {ok_n} ·{finished_txt}（北京）"]
        if missing:
            parts.append(f"失败 {len(missing)}：{names(missing)}")
        if stale:
            parts.append(f"旧数据 {len(stale)}：{names(stale)}")
        return ("partial" if len(bad) <= 3 else "bad"), "·".join(parts)
    total = summary.get("total", 0)
    unsupported_count = len(summary.get("unsupported_symbols", []))
    if not total:
        has_registered = any(registered.values())
        return "idle", ("没有开启的监测标的，未抓取报价" if has_registered else "清单为空，未抓取报价")
    if unsupported_count >= total:
        return "idle", f"清单中 {unsupported_count} 个特殊代码暂不支持报价，未抓取报价"
    risk = snapshot.get("market_risk") or {}
    missing_risk = risk.get("missing") or []
    kind = {"schedule": "自动", "workflow_dispatch": "手动", "push": "保存后"}.get(snapshot.get("event"), "")
    # 仅列出缺失或不支持的项目，不重复显示完整数据的已更新计数。
    deficits = []
    # 2026-12-14 用户：宏观指标缺项不再写长句，与个股缺价合并成同一句「缺失 N」。
    missing_count = (summary.get("gray") or 0) + (len(missing_risk) if isinstance(missing_risk, list) else 0)
    if missing_count:
        deficits.append(f"缺失 {html_lib.escape(str(missing_count))}")
    if unsupported_count:
        deficits.append(f"{unsupported_count} 个特殊代码暂不支持报价")
    # 正常只报「成功 ·YYYY-MM-DD HH:MM（北京）」：统计卡里已有一份计数，
    # 再写「保存后抓取成功 · 完成于 …」是废话，手机上还会被撑成两行（2026-10-27）。
    # 括号里只写「北京」不写「北京时间」：手机上这排要跟「已生效」挨着，省两个字（2026-10-29）。
    parts = [f"{finished_txt}（北京）"] + deficits
    # 宏观指标缺项仍算黄字（不宣称完全成功），但文案与其它缺项同一短句。
    return ("partial" if isinstance(missing_risk, list) and missing_risk else "ok"), "成功 ·" + "·".join(parts)


def _gray_by_kind(snapshot):
    """白灯成员仅按 rsi / boll / boll_rsi 归类。"""
    rows = snapshot.get("text_only") or []
    out = {}
    if not isinstance(rows, list):
        return out
    for r in rows:
        if (isinstance(r, dict) and str(r.get("kind") or "") in ("rsi", "boll", "boll_rsi")
                and isinstance(r.get("symbol"), str) and r["symbol"].strip()):
            out.setdefault(r["kind"], []).append(r)
    return out


# 2026-11-26 用户：统计名单先按「持仓／重点／其他」三档，档内再按个股自身灯级排
# （红>黄>灰/白>紫>绿），不能让排在末尾行业里的红黄灯埋在名单最后。
# 权重与 page_assets.py 的多选清单 signalMemberKey 保持一致，两处排序观感一致。
_LAMP_WEIGHT = {"red": 5, "yellow": 4, "gray": 3, "white": 3, "purple": 2, "green": 1}


def _member_sort_key(d, group_order):
    """三档分组 → 个股自身灯级 → 原分组顺序 → 代码（稳定兜底）。"""
    order = group_order.get(str(d.get("group") or ""), len(group_order))
    bucket = 0 if order == 0 else 1 if order == 1 else 2
    return (bucket, -_LAMP_WEIGHT.get(str(d.get("level") or ""), 0),
            order, str(d.get("symbol") or ""))


class PageRenderer:
    def __init__(self, context):
        self._context = context

    def dca_badge(self, d):
        """站名右侧的短提醒「定投：N」（N=距定投日还差几个美股交易日）；平时灰字，仅定投日当天数字 0 黄字。
    完整日期放读屏标签；天数缺失或异常时不显示，避免给出错误天数。"""
        if not isinstance(d, dict):
            return ""
        n = d.get("next_in")
        if type(n) is not int or n < 0:
            return ""
        due = d.get("due") is True and not d.get("pending")
        try:
            detail = f"定投提醒：{self._context.dca_text(d)}"
        except (KeyError, TypeError):
            detail = "定投提醒"
        num = f'<span class="dca-n">{n}</span>'
        return (f'<span class="dca-badge{" on" if due else ""}" '
                f'aria-label="{html_lib.escape(detail, quote=True)}">定投：'
                f'{num}</span>')


    def target_tag(self, t):
        """目标标签：低/中/高空心，达到实心，失败灰虚线且不显示旧空间。"""
        if not t:
            return ""
        state = self._context.target_display_state(t)
        cls = {"failed": "bad", "reached": "hit", "high": "high", "space": "space", "low": "low"}[state]
        parts = []
        if state != "failed":
            space_text = f'{t["space"]:+.1f}'.rstrip('0').rstrip('.')
            sign = "neg" if t["space"] < 0 else "pos"
            parts.append(f'<span class="target-space" data-sign="{sign}">{space_text}%</span>')
        if self._context._pos_num(t.get("price")) is not None and not t.get("suspect"):
            parts.append(f'<span class="target-price">{self._context._price_text(t["price"])}</span>')
        month = t.get("month")
        # 2026-11-13 19:35 用户：「分隔符·要在两个数字中间」（原来 · 写进文本、前导空格被行首折叠，
        # 导致 · 贴着价格、离月份却隔了一个空格）。分隔符独立成 .target-sep 元素，左右由同一变量
        # --tgs-month-gap 给等距 margin，· 的中心严格落在「共识价右缘 ↔ 月份数字左缘」的中点。
        # 排版仍由 page_assets.py 的四列成组布局承担：共识价 + (· + N月) 作为一整组在框内居中；
        # 「N月」字号由 CSS 定值 14px。2026-11-20 用户：看板页永远不要鼠标悬停说明，
        # 这里不写 title；月份本身就是可见文字，读屏也能直接读到，不需要重复标签。
        if state != "failed" and type(month) is int and 1 <= month <= 12:
            parts.append('<span class="target-month">'
                         f'<span class="target-sep">&middot;</span>{month}月</span>')
        if state == "failed":
            # 共识价和现价差了好几倍（多半拆股）：写「待核实」，不亮出那个离谱的数；其余失败仍写「获取失败」
            parts.append('<span>待核实</span>' if t.get("suspect") else '<span>获取失败</span>')
        return (f'<td class="tgs {cls}" data-target-state="{state}">'
                f'<span class="lvtag tgt {cls}">{" ".join(parts)}</span></td>')


    def _grp_arrow(self, shape):
        """分组方向符号与正文箭头一致：▲/↑ 涨跌绿，▼/↓ 涨跌红。"""
        if shape == "▲":
            return '<span class="grp-arrow arrow-band-up">▲</span>'
        if shape == "▼":
            return '<span class="grp-arrow arrow-band-down">▼</span>'
        if shape == self._context._ARROW_RSI_UP:
            return f'<span class="arrow-rsi-up">{self._context._ARROW_RSI_UP}</span>'
        if shape == self._context._ARROW_RSI_DOWN:
            return f'<span class="arrow-rsi-down">{self._context._ARROW_RSI_DOWN}</span>'
        return html_lib.escape(str(shape)) if shape else ""   # 均线「■」之类原样保留，不丢三角


    def _shape_rank(self, shape):
        return self._context._SHAPE_RANK.get(shape, 2)


    def _block_title_html(self, kind, shape, title):
        """框标题和正文方向符号统一独立着色，标题文字本身保留原颜色。"""
        head = self._context._block_head(shape, title)
        if kind not in ("boll", "rsi", "boll_rsi", "chg", "vol_ratio",
                        "ma", "ma_cross", "ma_band", "ma_dev"):
            return html_lib.escape(head)
        prefix = f"{shape} " if shape and head.startswith(f"{shape} ") else ""
        lead = self._context._grp_arrow(shape) + " " if prefix else ""
        return lead + self._context.arrow_html(html_lib.escape(head[len(prefix):]))


    def arrow_html(self, escaped_text):
        """给已转义文本里的方向符号套上配色 span；输入必须是转义后的文本。"""
        text = str(escaped_text)
        for char, cls in self._context._ARROW_CLASSES:
            if char in text:
                text = text.replace(char, f'<span class="{cls}">{char}</span>')
        return text


    def _member_block(self, d, kind):
        """分框栏目里这一行归到哪个框，返回 (图标, 框标题)。

    量比按当天股价涨跌分上下；布林+RSI 按轨道 + RSI 条数分上下；
    方向算不出来时给「平盘 / 方向待下次更新」，不硬塞进 ▲ 或 ▼。"""
        if kind == 'ma_dev':
            return ('▼','下偏离长均线') if d['dev'].startswith('-') else ('▲','上偏离长均线')
        if kind == "vol_ratio":
            # 名单里存的是已经算好的方向标记，不回查 chg（成员字典里没有行情字段）
            for marker in d.get("indicators") or []:
                if isinstance(marker, dict) and marker.get("shape") in ("▲", "▼"):
                    return (marker["shape"], "上涨" if marker["shape"] == "▲" else "下跌")
            return ("", "平盘")   # 平盘或旧快照缺方向
        if kind == "boll_rsi":
            state = str(d.get("direction") or "")
            hits = d.get("boll_rsi_hits")
            side = next((s for s in ("上轨", "下轨") if state.startswith(s)), "")
            if side and type(hits) is int and hits in (1, 2, 3):
                return ("▲" if side == "上轨" else "▼", self._context.boll_rsi_text(state, hits))
            return ("", "方向待下次更新")
        if kind in ("ma", "ma_band"):
            # 旧「触及」别名成员与统一的 ma 同一套标题（只带触及事实时写「进长均线带」）。
            settings = d.get("ma_settings")
            markers = [m for m in d.get("indicators") or [] if isinstance(m, dict)
                       and m.get("shape") in ("▲", "▼", "■") and m.get("label")]
            if not markers:
                facts = [f.get("text") for f in d.get("ma_facts") or []
                         if isinstance(f, dict) and isinstance(f.get("text"), str)]
                return ("", self._context._ma_stat_text(facts, settings) or "方向待下次更新")
            items = self._context._ma_titles(markers, settings)
            shapes = {shape for shape, _ in items}
            labels = [(f"{shape} " if len(shapes) > 1 and shape else "") + text for shape, text in items]
            return (next(iter(shapes)) if len(shapes) == 1 else "", "，".join(dict.fromkeys(labels)))
        if kind in ("ma_cross", "ma_band"):
            # 旧成员仍可读取；对外统计统一使用 ma。
            for marker in d.get("indicators") or []:
                if not (isinstance(marker, dict) and marker.get("shape") in ("▲", "▼", "■")):
                    continue
                label = str(marker.get("label") or "")
                match = re.match(r"^(上穿|跌破)(\d+)日均线$", label)
                if match:
                    # 标题说「250日均线上穿」，跟用户口头说法一致
                    label = f"{match.group(2)}日均线{match.group(1)}"
                return (marker["shape"], self._context._ma_display_text(label, d.get("ma_settings")) or ("均线穿越" if kind == "ma_cross" else "触及均线"))
            return ("", "方向待下次更新")
        if kind == "chg":
            for marker in d.get("indicators") or []:
                if isinstance(marker, dict) and marker.get("shape") in ("▲", "▼"):
                    return (marker["shape"], "上涨" if marker["shape"] == "▲" else "下跌")
            return ("", "平盘")
        if kind == "rsi":
            texts = [str(x) for x in (d.get("signals") or []) if isinstance(x, str)]
            texts += [str(m.get("label")) for m in (d.get("indicators") or [])
                      if isinstance(m, dict) and m.get("label")]
            hits = d.get("rsi_hits")
            if isinstance(hits, str) and hits:
                texts.append(hits if hits.startswith("RSI") else f"RSI {hits}")
            for text in texts:
                match = re.search(r"RSI\s*([123])条\s*[↑↓]?(超买|超卖)", text)
                if match:
                    n, rs = int(match[1]), match[2]
                    return (self._context._ARROW_RSI_UP if rs == "超买" else self._context._ARROW_RSI_DOWN, self._context.rsi_hits_text(n, rs))
            return ("", "条数待下次更新")
        if kind == "boll":
            text = str(d.get("boll_alert_text") or d.get("boll_state") or "")
            if not text:
                text = next((str(x) for x in (d.get("signals") or [])
                             if isinstance(x, str) and "布林" in x), "")
            side = "上轨" if "上轨" in text else "下轨" if "下轨" in text else ""
            if side:
                return ("▲" if side == "上轨" else "▼",
                        self._context._member_metric_text(d, "boll") or self._context.boll_side_text(side))
            return ("", "状态待下次更新")
        return None


    def _member_belong(self, d):
        """名单里的分组标识，写在代码后面；持仓内部按 hold 分长短，跟首页两区一致。
        2026-11-15 用户「统计中个股所在组名只用前两个字」：长持仓→长持、短持仓→短持、
        IT · AI→IT、可选消费→可选。只截这条括号里的所属组名；统计面板里「上涨／下跌／浮盈」
        这些小分组标题是另一套（.signal-member-block h5），不走这里，保持原样。
        取前两个字符是通用规则，不按组名逐条打补丁，中文组名与英文缩写都同样生效。"""
        group = str(d.get("group") or "")
        if group == "position":
            label = "长持仓" if str(d.get("hold") or "short").lower() == "long" else "短持仓"
        else:
            label = self._context.GROUP_LABELS.get(group) or "未分类"
        return label[:2]


    def _member_metric_text(self, d, kind):
        """成员行里跟在代码后面的数值；只带本轮已算出来的值，缺就留空不编。"""
        if kind in ("chg", "vol_ratio"):
            return d.get("metric") or "数值待下次更新"
        if kind == 'ma_dev':
            return d['dev']
        if kind == "rsi":
            return d.get("rsi_hits") or "条数待下次更新"
        if kind == "boll":
            return d.get("boll_state") or "状态待下次更新"
        if kind == "boll_rsi":
            # 轨道方向要写成可见文字（手机没有悬停提示），不能只靠箭头上的 title
            state = str(d.get("direction") or "")
            hits = d.get("boll_rsi_hits")
            side = next((s for s in ("上轨", "下轨") if state.startswith(s)), "")
            if side and type(hits) is int and hits in (1, 2, 3):
                return self._context.boll_rsi_text(state, hits)
            return "条数待下次更新"
        if kind == "ma":
            # 2026-11-28 用户：清单只留「距±x.x%」(黄)／「偏离±x.x%」(红)；
            # 现价与长均线价仍写在主表个股描述里，清单不再重复。
            is_red = bool(d.get("ma_dev"))
            dist = d.get("ma_distance") or d.get("ma_dev")
            return f"{'偏离' if is_red else '距'}{dist}" if isinstance(dist, str) and dist else ""
        if kind == "low52":
            # 52周低位把低点价本身写出来：只说「距低点 +2.6%」看不见价格
            price = d.get("low52_price")
            return f"52周低 {price}" if price else ""
        return ""


    def _macro_rows(self, macro, risk):
        """市场风险参考表的各行（五项指标 + 10Y 美债参考行）。"""
        rows_macro = []

        def chg_cell(txt, unit="", sign=""):
            """变化列单元格（2026-11-17）：没有值就整格留空，不写「—」免得被当成抓取失败。
            2026-11-23：VIX 只写「均 19.86」一排，unit 为空时不再补一个空的 .unit 撑高行。"""
            if not txt:
                return '<td class="num dim"></td>'
            tail = f'<span class="unit">{unit}</span>' if unit else ""
            return f'<td class="num dim"{sign}>{txt}{tail}</td>'
        for key in self._context.RISK_INDICATORS:
            it = macro.get(key, {})
            if risk["levels"][key] == "gray":
                label = html_lib.escape(str(it.get("name") or self._context.RISK_LABELS[key]))
                rows_macro.append(f'<tr class="gray"><td>{label}</td><td colspan="3">无数据或已过期</td></tr>')
                continue
            lv, txt = self._context.macro_status(key, it)
            if key == "sp500":
                # 2026-10-30：「较近一年高点」六个字删掉，只留「回撤 -1.3%」——同一格还有点位，
                # 前缀太长会把数字挤到第二行，行高也压不下来。
                # 2026-11-20 用户：回撤数字与「周 -5.1%」同号（14px），风险表字号统一；标签「回撤」仍是小字
                val = (f'{it["value"]:,.2f}<span class="unit">回撤 <span class="unit-num">{it["drawdown"]:.1f}%</span></span>'
                       if it.get("drawdown") is not None else "—")
            elif key == "hy_oas":
                val = f'{it["value"]:.0f} bp'
            elif key == "vix":
                val = f'{it["value"]:.2f}'
            elif key == "ust10":
                val = f'{it["value"]:.2f}%'
            elif key == "curve":
                val = f'{it["value"]:.2f}<span class="unit">个百分点</span>'
            elif key == "breadth":
                # 2026-10-30：「上宏观」三字删掉（长／短均线本身就是宏观口径，不必重复）
                # 2026-11-20 用户：「长均线」写到数据前面、同一排；数字与风险表其它小数字同号
                # 2026-11-23 用户：长／短均线分别是多少日要写出来——长＝200 日、短＝50 日
                #（数据源 History of Market 的「站上 200／50 日均线的成分股占比」）
                # 2026-11-23 用户：50 日均线那一项挪到「变化」列（见下方 dw_txt）；
                # 当前列的 200 日均线也拆成上下两排——上排数字、下排灰字「200日均线」，跟变化列同写法。
                val = (f'<span class="ma-val">{it["value"]:.1f}%</span>'
                       f'<span class="unit ma-tag">200日均线上</span>')   # 11-23 用户：站上 200 日均线的股票占比，写「200日均线上」
            elif key == "nfci":
                val = f'{it["value"]:+.2f}'
            else:
                val = f'{it["value"]:.2f}'

            dw = it.get("delta_week")
            base = it.get("week_ago")
            # 2026-11-17 用户「完全不显示的就空白好了」：不看周变化的指标整格留空，
            # 连「周」单位都不写，免得「—」被当成抓取失败。
            # 2026-11-23 用户定稿：标普变化列两排＝上排相对 200 日均线的百分比（涨跌色）、
            # 下排灰字「200均线偏离」，周变化整列不写；当前列的点位／回撤仍保留。
            # VIX 两排＝上排均线数值（白）、下排灰字「200日均线」。
            # 垃圾债利差仍是「+17 周」白色点差，不混涨跌色。
            # 11-23 追加：变化列上排主数字的文字格式与「当前」列点位同款；
            # 下排标签整排小灰字，「200」不放大、与「均线偏离」同号。
            sign_attr = ""
            dw_txt, dw_unit = "", ""
            if key == "hy_oas" and dw is not None:
                dw_txt, dw_unit = f'{dw:+.0f}', "周"
            elif key == "sp500":
                dev = it.get("ma_dev")
                if dev is not None:
                    # 2026-11-23 用户定稿：变化列两排——上排相对 200 日均线的百分比
                    # （涨跌色），下排灰字「200均线偏离」；周变化整列不再写。
                    dw_txt = (f'<span class="ma-dev">{dev:+.1f}%</span>'
                              f'<span class="unit ma-tag">200均线偏离</span>')
                    sign_attr = (' data-sign="up"' if dev > 0 else
                                 ' data-sign="down"' if dev < 0 else "")
                elif dw is not None:
                    # 旧快照没有均线字段时退回原点差＋周百分比，不拿空白冒充数据缺失下的判灯
                    dw_txt = f'{dw:+.0f}'
                    sign_attr = (' data-sign="up"' if dw > 0 else
                                 ' data-sign="down"' if dw < 0 else "")
                    dw_pct = f' <span class="chg-num">{dw / base * 100:+.1f}%</span>' if base else ""
                    dw_unit = "周" + dw_pct
            elif key == "vix" and it.get("ma200") is not None:
                # 2026-11-23 用户定稿：VIX 也分两排——上排均线数值（白色），
                # 下排写出是多少日均线的灰字名称。
                dw_txt = (f'<span class="ma-val">{it["ma200"]:.2f}</span>'
                          f'<span class="unit ma-tag">200日均线</span>')
            elif key == "breadth" and it.get("pct50") is not None:
                # 2026-11-23 用户：上涨参与度的 50 日均线内容挪到变化列，写法跟 VIX 一样——
                # 上排数字（白）、下排灰字「50日均线」；数据缺失就整格留空，不写「—」。
                dw_txt = (f'<span class="ma-val">{it["pct50"]:.1f}%</span>'
                          f'<span class="unit ma-tag">50日均线上</span>')   # 11-23 用户：站上 50 日均线的股票占比，写「50日均线上」
            label = html_lib.escape(str(it.get("name") or self._context.RISK_LABELS[key]))
            # 2026-10-30：「截至」二字删掉，只留日期（单独一行小字，谁都看得出是数据日期）
            label += f'<span class="unit">{html_lib.escape(it["date"])}</span>'
            # 数据来源（FRED / Cboe / Yahoo …）按 2026-10-15 要求不再在指标行里展示，页底仍保留整体来源说明
            rows_macro.append(
                f'<tr class="{lv}"><td>{label}</td><td class="num">{val}</td>'
                f'{chg_cell(dw_txt, dw_unit, sign_attr)}<td>{txt}</td></tr>'
            )

        # 参考行：10Y 美债一个月变化。只看利率冲击，不进 RISK_INDICATORS，不影响综合灯和有效指标数
        ut = macro.get("ust10") or {}
        if ut.get("ok") and ut.get("delta_month") is not None:
            ulv, utxt = self._context.macro_status("ust10", ut)
            uw = ut.get("delta_week")
            um = ut.get("delta_month")
            ulabel = (f'{html_lib.escape(str(ut.get("name") or "10Y美债"))}'
                      f'<span class="unit">{html_lib.escape(ut["date"])}</span>')
            # 2026-11-23 用户：周和月都写进「变化」列——上排一个月「-23 月 bp」，
            # 下排一周「-24 周 bp」（数字白、「月 bp」「周 bp」灰小字），评语列只留评语文字。
            # 11-17：缺哪一排数据，那一排整排不写（不写「—」，免得被当成抓取失败）；bp 不套涨跌色，保持白色。
            def bp_row(v, label):
                return (f'<span class="bp-row"><span class="bp-num">{v * 100:+.0f}</span>'
                        f'<span class="unit bp-unit">{label}</span></span>') if v is not None else ""
            rows_txt = bp_row(um, "月 bp") + bp_row(uw, "周 bp")
            ucell = f'<td class="num dim">{rows_txt}</td>' if rows_txt else '<td class="num dim"></td>'
            rows_macro.append(
                f'<tr class="{ulv}" id="ust10Ref"><td>{ulabel}</td><td class="num">{ut["value"]:.2f}%</td>'
                f'{ucell}<td>{utxt}</td></tr>')
        else:
            rows_macro.append('<tr class="gray" id="ust10Ref"><td>10Y美债</td>'
                              '<td colspan="3">无数据或已过期</td></tr>')
        # 纳斯达克指数参考行（2026-10-30）：展示点位；灯级只作用于本行显示，
        # 仍不进 RISK_INDICATORS、不计入综合灯与有效指标数。
        # 2026-11-23 用户定稿：变化列两排——上排相对 200 日均线的百分比（涨跌色），
        # 下排灰字「200均线偏离」；与标普同款，判灯也用同一把尺子。
        # 11-23 追加：上排主数字与「当前」列点位同款，下排「200」不放大。
        nd = macro.get("nasdaq") or {}
        nd_val = self._context._pos_num(nd.get("value"))
        if nd.get("ok") is True and nd_val is not None:
            nd_lv, nd_txt = self._context.macro_status("nasdaq", nd)
            nd_dev = nd.get("ma_dev")
            if nd_dev is not None:
                nd_sign = (' data-sign="up"' if nd_dev > 0 else
                           ' data-sign="down"' if nd_dev < 0 else "")
                nd_chg = (f'<td class="num dim"{nd_sign}>'
                          f'<span class="ma-dev">{nd_dev:+.1f}%</span>'
                          f'<span class="unit ma-tag">200均线偏离</span></td>')
            else:
                nd_chg = chg_cell("")   # 均线数据不足：整格留空，不拿周变化冒充
            rows_macro.append(
                f'<tr class="{nd_lv}" id="nasdaqRef"><td>纳斯达克指数'
                f'<span class="unit">{html_lib.escape(str(nd.get("date") or ""))}</span></td>'
                f'<td class="num">{nd_val:,.2f}</td>'
                f'{nd_chg}<td>{nd_txt}</td></tr>')
        else:
            rows_macro.append('<tr class="gray" id="nasdaqRef"><td>纳斯达克指数</td>'
                              '<td colspan="3">无数据或已过期</td></tr>')
        return "".join(rows_macro)


    def _sort_key(self, d):
        return (self._context._LEVEL_ORDER[d["level"]], -(abs(d["chg"]) if d["chg"] else 0))


    def _dedupe_items(self, items):
        """同一只标的只留一行：按分组优先级（风险参考／持仓优先，其次重点关注，最后其他）保留第一次出现的。"""
        priority = {g['item_group']: i for i, g in enumerate(self._context.GROUPS)}
        seen = set(self._context.RISK_IDENTITIES)
        unique_items = []
        for item in sorted(items, key=lambda d: priority.get(d.get('group'), len(self._context.GROUPS))):
            identity = self._context.instrument_identity(item['symbol'])
            if identity not in seen:
                seen.add(identity)
                unique_items.append(item)
        return sorted(unique_items, key=self._context._sort_key)


    def _etf_cls(self, symbol, asset_etf=False, note=""):
        """ETF 代码统一挂 etf-code（颜色由 CSS 一处定义）；不再生成「ETF」小标签。
        备注名按「中文＋ETF」手填的新加入标的也算 ETF，不必先补代码表。"""
        return " etf-code" if (asset_etf or self._context.is_etf(symbol)
                               or str(note or "").strip().upper().endswith("ETF")) else ""

    def _row_tags(self, d, snapshot):
        """名称旁的小标签：无数据、参考值、日线日期；ETF 只靠代码颜色区分，不再出标签。"""
        tag = ""
        if d.get("price") is None:
            tag += '<span class="tag quote-note">无数据</span>'
        elif d.get("reference_only"):
            date = html_lib.escape(str(d.get("data_date") or "日期未知"))
            tag += f'<span class="tag quote-note">参考值 · 截至 {date}</span>'
            if d.get("source") and d["source"] != "市场参考":
                tag += f'<span class="unit">来源 {html_lib.escape(str(d["source"]))} · 收益率百分比</span>'
            if d.get("reference_lagging"):
                tag += '<span class="unit">来源尚未提供目标日有效值，保留最近参考值</span>'
        elif snapshot.get("mode") == "manual_or_config" and d.get("data_date") != snapshot.get("target_trade_date"):
            date = html_lib.escape(str(d.get("data_date") or "日期未知"))
            tag += f'<span class="tag quote-note">日线 {date} 收盘</span>'
        return tag


    def _render_day(self, snapshot):
        """与状态灯共用最近一次运行的北京日期；离线回放不受打开页面当天影响。"""
        finished = self._context.beijing_iso(snapshot.get("finished_at_bj") or snapshot.get("finished_at"))
        asof = (snapshot.get("earnings_week") or {}).get("asof")
        return finished[:10] if finished else asof if self._context._iso_date(asof) else self._context._bj_today()


    def _countdown_html(self, event, today):
        mark = self._context.earnings_countdown(event, today)
        # 23:29：倒计时按括号里写的口径着色——写北京的（含已出）跟北京说明一起用灰，
        # 写「（美N天）」的 .cd.tbd 用美东蓝；命中红黄时整条统一变色，不再另设白字。
        # tbd 只作为「时段待定且未发布」的结构标记保留。
        tbd = "" if self._context.earnings_cd_merged(event, today) else " tbd"
        return f'<span class="cd{tbd}">{mark}</span>' if mark else ""


    def _earnings_html(self, d, today=None):
        """财报整排一行：倒计时（写明口径）＋美东日期时段＋北京说明，不再由前端量宽拆排。
        距今超过 EARN_ROW_DAYS 天的整条不显示；15~30 天之间仍显示日期与北京说明、只是没有倒计时。"""
        event = d.get("earnings")
        gap = self._context._earnings_display_gap(event, today)
        if gap is not None and gap > self._context.EARN_ROW_DAYS:
            return ""
        earn = self._context.earnings_label(event, today)
        if not earn:
            return ""
        urgency = self._context.earnings_urgency(event, today)
        soon = {"red": " urgent", "yellow": " soon"}.get(urgency, "")
        main, sub = (html_lib.escape(text, quote=True) for text in earn)
        cd = self._countdown_html(event, today)
        # 倒计时并入北京日期／相对日＋时段后，美东时间后不再重复同一句北京说明。
        bj = (f'<span class="earn-sep"> · </span><span class="earn-bj">{sub}</span>'
              if sub else "")
        return f'<span class="earn{soon}">{cd}{" " if cd else ""}{main}{bj}</span>'

    def _earnings_band_html(self, d, today=None):
        """整行带底色的财报条，挂在 52 周条那一行的下方；没有财报就不占位。"""
        earn = self._earnings_html(d, today)
        return f'<div class="earn-band">{earn}</div>' if earn else ""


    def _signal_text_html(self, text):
        """只为提示文字着色，不改变信号等级、计数或公式；组合信号优先。"""
        text = str(text)
        if "共识价" in text or "目标价" in text:
            cls = "tp"
        elif "布林" in text and "RSI" in text:
            # 组合信号现在红黄两档都有，文案里带「→ 红 / → 黄」，按文案分色，别一律染红
            cls = "signal-red" if "→ 红" in text else "signal-yellow"
        elif text.startswith("RSI") and "超卖" in text:
            cls = "signal-magenta"
        elif any(text.startswith(prefix) for prefix in ("逼近布林下轨", "触及布林下轨", "跌破布林下轨")):
            cls = "signal-yellow"
        elif "均线" in text and ("触及" in text or "贴近" in text or "上穿" in text or "跌破" in text):
            period = re.search(r"(\d+)日(?:弱)?均线", text)
            cls = "signal-cyan" if period and int(period.group(1)) == self._context.S.get("ma_long") and self._context.S.get("ma_long", 0) > 0 else ""
        else:
            cls = ""
        escaped = self._context.arrow_html(html_lib.escape(text))
        return f'<span class="{cls}">{escaped}</span>' if cls else escaped


    def _description_signals(self, signals):
        """仅恢复旧描述中被中点拆开的布林尾句；不新增信号、判灯或突变输入。"""
        result = []
        for value in signals or []:
            text = str(value)
            tail = re.fullmatch(r"连续第≥?\d+日([上下]轨)(?:（其中\d+日穿越）)?", text)
            if (tail and result and result[-1].startswith(self._context._TEXT_BOLL_PREFIX)
                    and "布林" + tail[1] in result[-1]):
                result[-1] += "，" + text
            else:
                result.append(text)
        return result


    def _signal_description_groups(self, d):
        """聚合同一指标的事实，布林+RSI互斥显示，绝不修改原 signals/marks。"""
        tg = d.get("target") or {}
        signals = [x for x in self._context._description_signals(d.get("signals")) if not self._context._consensus_description(x, tg)]
        levels = {}
        rank = {"gray": 0, "purple": 1, "yellow": 2, "red": 3}
        for kind, level in d.get("signal_marks") or []:
            kind = "ma" if kind in ("ma_cross", "ma_band") else kind
            if level in rank and rank[level] > rank.get(levels.get(kind), -1):
                levels[kind] = level
        for member in self._context.text_only_members([d]):
            levels.setdefault(member["kind"], "gray")
        combo = "boll_rsi" in levels or self._context._text_only_kind(signals) == "boll_rsi"
        groups = {}
        # 均线整组事实一起投影：同一只股票的「上穿＋进带」才知道该不该写「跳空」。
        ma_texts = [t for t in signals
                    if next((k for k, p in self._context._SIGNAL_DESCRIPTION_RULES if p.match(t)), "") == "ma"]
        ma_row_labels = dict(zip(ma_texts, self._context._ma_row_texts(ma_texts, d.get("ma_settings"))))
        for index, text in enumerate(signals):
            raw = text
            kind = next((kind for kind, pattern in self._context._SIGNAL_DESCRIPTION_RULES if pattern.match(text)), "")
            if combo and kind in ("rsi", "boll"):
                kind = "boll_rsi"
            if kind == "boll_rsi" and re.fullmatch(r"布林\s*\+\s*RSI\s*→\s*[红黄]", text):
                # 原总结只重复 marks；描述字色表达级别，事实不删除。
                continue
            # 2026-11-20 用户指定的新股固定标签：一句话，不是多个事实的拼接，
            # 不参与「· → ，」合并，页面原样显示「新股 · 数据积累中」。
            if text != "新股 · 数据积累中":
                text = re.sub(r"\s*·\s*", "，", text)
            if kind == "ma":
                text = ma_row_labels.get(raw) or (self._context._ma_display_text(text, d.get("ma_settings"))
                        .replace(" / ", "，"))
            key = kind or f"context-{index}"
            entry = groups.setdefault(key, {"kind": kind, "level": levels.get(kind), "texts": []})
            if text not in entry["texts"]:
                entry["texts"].append(text)
        order = {"red": 0, "yellow": 1, "gray": 2}
        return sorted(groups.values(), key=lambda g: 4 if g["kind"] == "target" or g["level"] == "purple"
                      else order.get(g["level"], 3))


    def _signal_lamps(self, d):
        """保留旧调用接口；主表不再添加圆点，独立指标级别由描述字色表达。"""
        return ""


    def _main_description_text(self, text, kind, d):
        """仅投影主表文案；保留原事实、统计详情及判灯输入不变。"""
        valid_price = lambda value: (isinstance(value, (int, float)) and not isinstance(value, bool)
                                     and math.isfinite(value) and value > 0)
        if kind in ("rsi", "boll_rsi"):
            text = re.sub(r"（[≤≥][+-]?\d+(?:\.\d+)?）", "", text)
        if kind in ("boll", "boll_rsi"):
            text = text.replace("连续第", "第").replace("（其中", "（")
            text = re.sub(r"（盘中触及\s+[^）]+）", "", text)
            price, upper, lower = d.get("price"), d.get("boll_up"), d.get("boll_dn")
            if "突破布林上轨▲" in text and valid_price(price) and valid_price(upper):
                state = ("突破布林上轨▲，上轨外" if price > upper
                         else "盘中突破布林上轨▲后收回")
                text = re.sub(r"(?:盘中)?突破布林上轨▲(?:后收回|，上轨外)?", lambda _: state, text)
            if "跌破布林下轨▼" in text and valid_price(price) and valid_price(lower):
                state = ("跌破布林下轨▼，下轨外" if price < lower
                         else "盘中跌破布林下轨▼后收回")
                text = re.sub(r"(?:盘中)?跌破布林下轨▼(?:后收回|，下轨外)?", lambda _: state, text)
        if kind == "ma" and ("触及" in text or "均线带" in text or "偏离" in text) and "均线" in text:
            settings = d.get("ma_settings") or {}
            numeric = re.search(r"(\d+)均线", text) or re.search(r"(\d+)日(?:弱)?均线", text)
            period = int(numeric[1]) if numeric else settings.get("ma_long")
            values = d.get("ma_values") or {}
            value = values.get(str(period)) if isinstance(values, dict) else None
            # 固定 200 日长均线写「长均线价」；自定义周期仍写「均线价」，避免名实不符。
            long_only = not settings.get("ma_short") and settings.get("ma_long") == 200
            prefix = "长均线价" if long_only else "均线价"
            label = f"（{prefix}：{value:,.2f}）" if valid_price(value) else f"（{prefix}：—）"
            if re.search(r"（日内 [^）]*，现价偏离 [^）]*）", text):
                text = re.sub(r"（日内 [^）]*，现价偏离 [^）]*）", label, text)
            elif valid_price(value) and "均线价：" not in text:
                text += label
        if kind == "low52" and text.startswith(("52周低位", "触及52周新低")) and "低点价：" not in text:
            value = d.get("low52")
            if valid_price(value):
                gap = d.get('dist_low')
                match = re.search(r'距低点\s*([+-]?\d+(?:\.\d+)?%)',text)
                distance = f'{gap:+.1f}%' if isinstance(gap,(float,int)) and not isinstance(gap,bool) and math.isfinite(gap) else match[1] if match else ''
                text = f'52周低位价：{value:,.2f}' + (' 距'+distance if distance else '')
        return text


    @staticmethod
    def _squeeze_punct(markup):
        """主表描述的全角逗号/括号各包一层class：文字不变，样式只收标点字框里的空白半格。"""
        return (markup.replace("，", '<span class="cm">，</span>')
                .replace("（", '<span class="pl">（</span>')
                .replace("）", '<span class="pr">）</span>'))


    def _stale_note(self, d, snapshot):
        """2026-11-20 用户：旧日线（数据日期早于目标交易日）的个股，描述区末尾加一行不带灯、有缩进的「旧日线：11/18」。
        只给有价格的个股；参考值、无数据不加（它们已有自己的小标签）。"""
        if d.get("price") is None or d.get("reference_only"):
            return ""
        day, target = d.get("data_date"), (snapshot or {}).get("target_trade_date") or self._context.TARGET_DATE
        if not (self._context._iso_date(day) and self._context._iso_date(target)) or day >= target:
            return ""
        return f'<span class="signal-item stale-note">旧日线：{day[5:7]}/{day[8:10]}</span>'

    def _signals_html(self, d, stale=""):
        """主表价格提醒各自按真实灯级着色；统计事实不变，不添加圆点。"""
        # 手填价仅替换共识价；所有目标状态只投影到胶囊，统计仍消费原signals/marks。
        # 投影层过滤：共识价与量比都不再写进个股描述（量比改由价格区数字灯级表达）。
        # 与仅改排版一样，统计仍消费原 signals/marks，判灯与统计名单一点不变。
        groups = [g for g in self._context._signal_description_groups(d)
                  if g['kind'] not in ('target','vol_ratio','ma_dev','low52') and not any(t.startswith('均线偏离 ') for t in g['texts'])]
        if d.get('ma_near'):
            line = f"长均线（{d['ma_reference']:,.2f}）"
            side = '上' if d['ma_gap'] > 0 else '下'
            text = f'与{line}持平' if d['ma_gap']==0 else f"贴近{line}{side} {d['ma_dev_pct']}"
            groups.append({'kind':'ma_near','level':'','texts':[text]})
        columns, flowing = [[], []], []
        combo_level = ""
        for index, group in enumerate(groups):
            kind, level, texts = group["kind"], group["level"], group["texts"]
            display = [self._main_description_text(text, kind, d) for text in texts]
            if kind == "boll_rsi":
                selected = str(d.get("boll_alert_text") or next((text for text in texts if "布林" in text), ""))
                side = "上轨" if "上轨" in selected else "下轨" if "下轨" in selected else ""
                display = [_reverse_rsi_description(text, side) for text in display]
            attrs = (f' data-signal-kind="{kind}"'
                     + (f' data-signal-level="{level}"' if level else ""))
            if kind == "boll_rsi" and len(display) > 1:
                zones = [[], []]
                for text in display:
                    zones[1 if re.match(r"^\s*RSI\b", text) else 0].append(text)
                for col, zone in enumerate(zones):
                    if zone:
                        body = self._squeeze_punct(pct_html(self._context.arrow_html(html_lib.escape(" · ".join(zone)))))
                        columns[col].append(f'<span class="signal-item"{attrs}>'
                                            f'<span class="sig-zone" data-side="{("boll", "rsi")[col]}">{body}</span></span>')
                if all(zones):
                    combo_level = level or "gray"
            else:
                body = self._squeeze_punct(pct_html(self._context.arrow_html(html_lib.escape("，".join(display)))))
                if kind == "ma":
                    # 括号里的均线价整段单独成行：手机上不再被随机折到半行（2026-11-28 用户）。
                    body = re.sub(r'(<span class="pl">（</span>[^<]*均线价：[^<]*<span class="pr">）</span>)',
                                  r'<span class="ma-price-line">\1</span>', body)
                if kind in ("boll", "rsi"):
                    columns[kind == "rsi"].append(f'<span class="signal-item"{attrs}>{body}</span>')
                else:
                    flowing.append(f'<span class="signal-item"{attrs} data-signal-flow="auto" '
                                   f'data-signal-order="{index}">{body}</span>')
        # 静态首屏保持确定性；前端只按实际列高重排auto描述，不重建文本或业务状态。
        for item in flowing:
            columns[0 if len(columns[0]) <= len(columns[1]) else 1].append(item)
        if stale:
            columns[0].append(stale)
        if not any(any(col) for col in columns):
            return ""
        combo = f' data-combo="1" data-combo-level="{combo_level}"' if combo_level else ""
        return (f'<div class="sig-cols"{combo}>'
                + "".join(f'<div class="sig-col">{"".join(col)}</div>' for col in columns) + '</div>')


    def _range52_cell(self, body, earn_band):
        """区间条与财报条同占一行：财报整排挂在轨道下面那块留白里。"""
        return f'<tr class="range52-row"><td colspan="5">{body}{earn_band}</td></tr>'

    def _range52_row(self, d, earn_band=""):
        """每只标的下面显示当前价在已核验的日线高低区间的位置；旧快照绝不推算极值。"""
        if d.get("reference_only"):
            return self._range52_cell("", earn_band) if earn_band else ""
        value = d.get("range52")
        price = d.get("price")
        valid = lambda n: isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n) and n > 0
        if not isinstance(value, dict):
            return self._range52_cell('<span class="range52-missing">52周区间：数据待更新</span>', earn_band)
        low, high = value.get("low"), value.get("high")
        if (not all(valid(n) for n in (price, low, high)) or not low < high or not low <= price <= high
                or value.get("scope") not in ("52周", "可用历史")
                or not all(isinstance(value.get(key), str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value[key])
                           for key in ("from", "to"))
                or value["from"] > value["to"] or value["to"] != d.get("data_date")
                or value.get("position") is None or type(value["position"]) not in (int, float)
                or not math.isfinite(value["position"])):
            return self._range52_cell('<span class="range52-missing">52周区间：数据待更新</span>', earn_band)
        pos = (price - low) / (high - low) * 100
        scope = value["scope"]
        caption = (f'{scope}低 {self._context.fmt(low)}，本轮价 {self._context.fmt(price)} 位于区间 {pos:.1f}%，'
                   f'{scope}高 {self._context.fmt(high)}；{value["from"]} 至 {value["to"]} 日线高低价')
        # 成本价黄线不在服务端画：成本只在首页「编辑」里维护（云端 position-costs.json），
        # holdings.json 里的 cost 只是首次打开的兜底种子，会过期。这里画出来的话，页面刚打开时会
        # 先显示旧位置、等脚本读到云端再跳。统一由 cost_panel.js 按首页编辑算出的成本绘制。
        # 两端第二行＝从本轮价到低／高点的变化幅度，以本轮价为基数；不是区间位置。
        # 全组生效（不再只有持仓），仅展示，不参与报灯、评分或折叠判定；等于端点时写 0.0%，不带负号。
        low_gap = (low / price - 1) * 100
        high_gap = (high / price - 1) * 100
        gap_text = lambda n: "0.0%" if abs(n) < 0.05 else f"{n:+.1f}%"
        low_text, high_text = gap_text(low_gap), gap_text(high_gap)
        low_gap_html = f'<span class="range52-gap">{low_text}</span>'
        high_gap_html = f'<span class="range52-gap">{high_text}</span>'
        caption += f'；从本轮价到低点 {low_text}、到高点 {high_text}（均以本轮价为基数）'
        # 现价三角之上不再写百分比：位置由三角在灰轨上的位置表达，端点下方两行给出涨跌空间。
        dd = d.get('drawdown60')
        dd_text = gap_text(dd) if type(dd) in (int,float) and math.isfinite(dd) and -100<=dd<=0 else '—'
        caption += f'；距近60个交易日最高价回撤 {dd_text}'
        # 2026-12-18 用户：60 日回撤比例只在达标报灯时才出现在横条下方。
        dd_html = f'撤 <span class="dd-alert">{dd_text}</span>' if drawdown_alert(dd) else ''
        # 长均线价（与个股描述里「长均线价」同一份 ma_values）：横条下方紧贴横线画品红点，
        # 落在 52 周区间外改成贴边三角；「均 n」固定写在撤的右边，不受达标与否影响。
        ma_settings = d.get('ma_settings') or {}
        period = ma_settings.get('ma_long') or 200
        values = d.get('ma_values') or {}
        ma_price = values.get(str(period)) if isinstance(values, dict) else None
        ma_html, ma_label = '', ''
        if isinstance(ma_price, (int, float)) and not isinstance(ma_price, bool) and math.isfinite(ma_price) and ma_price > 0:
            ma_pos = (ma_price - low) / (high - low) * 100
            outside = ma_pos < 0 or ma_pos > 100
            ma_cls = 'range52-ma' + (' out-lo' if ma_pos < 0 else ' out-hi' if ma_pos > 100 else '')
            ma_html = (f'<span class="{ma_cls}" style="left:{min(100.0, max(0.0, ma_pos)):.1f}%"></span>')
            ma_label = f'<span class="range52-ma-label">均 {self._context.fmt(ma_price)}</span>'
            caption += f'；长均线价 {ma_price:.2f} 位于区间 {ma_pos:.1f}%' + ('（区间外贴边）' if outside else '')
        dd_label = dd_html + ('　' if dd_html and ma_label else '') + ma_label
        # 52周低位不再写进个股描述，改由横条左端两排数字与竖线表达（统计事实不变）。
        low52_hit = any(isinstance(mark, (list, tuple)) and len(mark) >= 2 and mark[0] == 'low52'
                        and mark[1] in ('red', 'yellow', 'purple')
                        for mark in (d.get('signal_marks') or []))
        lo_cls = ' class="range52-lo low52-hit"' if low52_hit else ' class="range52-lo"'
        # 仅持仓个股：距52周高点不超过低位同一门槛时，右端两排数字变绿＋右侧竖线。
        high52_hit = self._context.high52_hit(d)
        hi_cls = ' class="range52-hi high52-hit"' if high52_hit else ' class="range52-hi"'
        rail = (f'<div class="range52-rail" role="img" aria-label="{caption}" style="--range-pos:{pos:.1f}%">'
                f'<span{lo_cls} aria-hidden="true">{self._context.fmt(low)}{low_gap_html}</span>'
                f'<div class="range52-track">'
                f'<span class="range52-marker" style="left:{pos:.1f}%"></span>{ma_html}</div>'
                f'<span class="range52-dd" aria-hidden="true">{dd_label}</span>'
                f'<span{hi_cls} aria-hidden="true">{self._context.fmt(high)}{high_gap_html}</span>'
                f'</div>')
        return self._range52_cell(rail, earn_band)


    def _stock_anchor_id(self, symbol):
        """个股行的锚点 id；同身份的标的只会在优先分组出现一次，不会撞 id。"""
        ident = self._context.instrument_identity(self._context.normalize_symbol(symbol))
        return "s-" + re.sub(r"[^0-9A-Za-z]+", "-", str(ident)).strip("-").lower()


    def _quiet_keep(self, d, earnings_week):
        """独立于红黄灯的主表保留原因。

        2026-11-20 用户定稿：整行绿灯、唯一动静是紫灯的个股一律收进「无异动 N 只」——
        先是「空间达标」space / 紫红 high，再补上「达到目标价」实心紫 reached。
        红黄灯由 _group_body 的等级判定常驻；财报窗口、参考行情、不可折叠、描述区
        其它文字等保留原因照旧，即「只有实心紫」才折，不是所有实心紫都无条件折。
        """
        if (d.get("reference_only") or not d.get("foldable", True)
                or self._context.earnings_soon(d.get("earnings"), earnings_week)
                or self._context.earnings_past_keep(d.get("earnings"), earnings_week)):
            return True
        return False


    def _price_rows_html(self, d, snapshot):
        """左块上排 现价／涨跌额、下排 涨跌幅／周涨跌幅；右侧均／量仍是上下两排
        （上均下量），整列靠右贴住紫灯框左侧、从右往左铺开。
        开／高／低已下架，但规则层仍用真实日线算 day_amp，
        数据字段与抓取链路一行不动。

        只显示，不报灯。2026-11-17 涨跌额去掉美元符号（+12.35 / -3.10 / 0.00），
        与现价的距离交给 CSS 的 1ch；day_change_amount 本身不带货币符号，
        统计名单等其它口径不受影响。周涨跌幅＝现价相对 5 个交易日前收盘，
        只显示、不报灯、不进统计；不足 6 根日线时整项留空（不写「—」）。
        量比只在显示层选口径（判灯仍走规则层）：收盘快照用抓取的完整日量比，
        盘中快照用按已开盘分钟折算的当时量比；开盘静默期拿不到盘中值就写「—」，
        不悄悄回落到昨天的完整日量比。        2026-12-08 用户：「振」这一格换成「均 ±x.x%」＝现价相对 200 日均线的偏离，
        每只都显示；达到该股自适应门槛的数字加红色下划线。振幅仍留在数据层供规则用，
        但不再显示在价格区；这一层不报灯、不进统计，也不写进个股描述。
        """
        def number(value):
            return (isinstance(value, (int, float)) and not isinstance(value, bool)
                    and math.isfinite(value) and value > 0)
        price = d.get("price")
        chg = d.get("chg")
        chg_cls = "up" if (chg or 0) > 0 else "down" if (chg or 0) < 0 else ""
        chg_txt = f"{chg:+.2f}%" if chg is not None else "—"
        # 2026-12-18 用户：报了涨跌幅灯的个股，主表涨跌幅数字加灯色下划线；只认规则层的灯级，不重算门槛。
        chg_level = next((level for kind, level in d.get("signal_marks") or []
                          if kind == "chg" and level in ("red", "yellow")), "")
        if chg_level and chg is not None:
            chg_cls += " chg-" + chg_level
        raw_amt = day_change_amount(price, d.get("prev_close"))
        if not raw_amt:
            amt_txt, amt_cls = "—", ""
        else:
            # 11-17：不再加 $，原样保留符号与数字：+12.35 / -3.10 / 0.00；「—」不加币符。
            sign = raw_amt[0] if raw_amt[0] in "+-" else ""
            amt_txt = raw_amt
            amt_cls = "up" if sign == "+" else "down" if sign == "-" else ""
        dev = d.get("ma_dev_pct")
        dev_txt = dev if isinstance(dev, str) and dev else "—"
        dev_cls = " ma-dev-hit" if dev_txt != "—" and d.get("ma_dev_hit") else ""
        # 2026-12-14 用户：价格区「均 ±N%」跟周涨跌幅一样用涨跌色（+绿/-红），达标只改下划线。
        dev_cls += " up" if dev_txt.startswith("+") else " down" if dev_txt.startswith("-") else ""
        if d.get('ma_dev_level') in ('red','yellow'):
            dev_cls += ' ma-dev-'+d['ma_dev_level']
        ratio = d.get("rt_vol_ratio") if snapshot.get("mode") != "closed" else d.get("vol_ratio")
        vol_txt = f"{ratio:.1f}×" if number(ratio) else "—"
        # 量比不再写进个股描述，改由这个数字自身表达灯级；等级只读规则层已写入的 marks，
        # 不在这里重算门槛。缺数值（如开盘静默期显示「—」）时不染色，避免给空值挂红黄。
        vol_level = next((level for kind, level in d.get("signal_marks") or []
                          if kind == "vol_ratio" and level in ("red", "yellow")), "")
        vol_cls = f" vol-{vol_level}" if vol_level and number(ratio) else ""
        def metric(key, label, value, extra=""):
            return (f'<span class="px-metric px-{key}"><span class="px-k">{label}</span>'
                    f'<span class="px-v{extra}">{value}</span></span>')
        # 周涨跌幅（11-17）：最近 5 个交易日，字号规格直接复用 .px-k/.px-v，与量比一致；
        # 放在涨跌幅之后、量比之前；缺值／非有限数整项留空，不写「—」。
        # 11-17 傍晚用户「周涨跌幅的比例数字用涨跌色，『周』颜色不变」：只在数字那个
        # .px-v 上挂全局 up/down（与日涨跌幅 .px-chg 同一套 --up/--down），标签仍是
        # var(--dim) 的 .px-k；判色只看数值正负，0.0%／缺值不染色，不报灯、不进统计。
        week = d.get("week_chg")
        week_txt, week_cls = "", ""
        if isinstance(week, (int, float)) and not isinstance(week, bool) and math.isfinite(week):
            week_txt = f"{week:+.1f}%"
            week_cls = " up" if week > 0 else " down" if week < 0 else ""
        week_item = metric("week", "周", week_txt, week_cls) if week_txt else ""
        return (f'<span class="px-main">'
                f'<span class="px-row px-row-main">'
                f'<span class="px-price">{self._context.fmt(price) if number(price) else "—"}{html_lib.escape(str(d.get("unit") or ""))}</span>'
                f'<span class="px-amt {amt_cls}">{amt_txt}</span></span>'
                f'<span class="px-row px-row-sub">'
                f'<span class="px-chg {chg_cls}">{chg_txt}</span>{week_item}</span>'
                f'<span class="px-side">'
                f'{metric("ma", "均", dev_txt, dev_cls)}'
                f'{metric("vol", "量", vol_txt, vol_cls)}</span></span>')


    def _sector_tags(self):
        """2026-11-19：持仓 / 重点分组里的个股，代码右边显示行业标签（分组名前两个字，如「医疗保健」→「医疗」）。
        行业来源：记录自带的 sector（从行业分组移进持仓/重点时带过来的），没有就取它所在的行业分组；
        两者都没有则不显示。每次渲染读一次 holdings.json 并缓存，读不到就全部不显示。"""
        cache = getattr(self, "_sector_cache", None)
        if cache is not None:
            return cache
        tags = {}
        try:
            import io as _io
            with _io.open(os.path.join(self._context.BASE, "holdings.json"), encoding="utf-8") as stream:
                cfg = json.load(stream)
            labels = {g["key"]: str(g["label"]).replace(" ", "")[:2] for g in self._context.GROUPS
                      if g["key"] not in ("positions", "focus")}
            ident = self._context.instrument_identity
            for gkey in ("positions", "focus"):
                for sym, rec in (cfg.get(gkey) or {}).items():
                    if not isinstance(rec, dict):
                        continue
                    key = rec.get("sector") if rec.get("sector") in labels else None
                    if not key:
                        key = next((k for k in labels if any(ident(x) == ident(sym)
                                    for x in (cfg.get(k) or {}))), None)
                    if key:
                        tags.setdefault(ident(sym), labels[key])
        except Exception as e:
            self._context.log(f"  ! 行业标签读取失败：{e}")
        self._sector_cache = tags
        return tags

    def _stock_row(self, d, snapshot, earnings_week=None):
        if d.get("target") or d.get("purple") or any(kind == "target" for kind, _ in d.get("signal_marks") or []):
            d = self._context._apply_target(d)
        earnings_week = earnings_week or (snapshot.get("earnings_week") or {}).get("asof") or self._context._bj_today()
        quiet_keep = "true" if self._context._quiet_keep(d, earnings_week) else "false"
        state = self._context.target_display_state(d.get("target"))
        stripe = {"reached": "pur-hit", "space": "pur-space", "high": "pur-high"}.get(state)
        cls = d["level"] + (" pur " + stripe if self._context._target_active(d) and stripe else "")
        full_note = html_lib.escape(str(d.get("note") or ""), quote=True)
        note = f'<span class="note" data-full="{full_note}">{full_note}</span>' if full_note else ""
        # 紫灯框固定在最右列；没有目标价的行也留同样宽的空格，所有行的列线才对齐。
        tg_html = (self._context.target_tag(d.get("target") or {})
                   or '<td class="tgs" data-target-state="none"></td>')
        # 灯色外框（2026-11-03）：左侧竖灯条撤掉后，整股灯级改由「代码＋中文名」**外面**
        # 那一圈灯色框表达（红／黄／绿／白＝缺失）——不是名称后面再加一枚写着灯名的胶囊。
        # 框色走 --lamp-line（已在 tr 上按等级定义），这里只挂等级 class 兜底。
        lamp_cls = html_lib.escape(d["level"], quote=True)
        # 长短表示持有周期；判灯口径只由规则表定义，不在提示中硬编码另一套规则。
        # 长短归属已由独立分区标题表达，主行不重复加“长”字。
        hold_html = ""
        sec = self._sector_tags().get(self._context.instrument_identity(d["symbol"])) \
            if d.get("group") in ("position", "focus") else None
        sec_html = f'<span class="sec-tag">{html_lib.escape(sec)}</span>' if sec else ""
        cost_cell = '<td class="cost-line" colspan="5" hidden></td>' if d.get("group") == "position" else ""
        # 所有分组一律纯文本，颜色仍由 .sym-box 的灯色与 etf-code 决定；列宽／行高不变。
        sym_raw = self._context.normalize_symbol(d["symbol"])
        sym = html_lib.escape(sym_raw, quote=True)
        sym_html = sym
        # 财报整排移到 52 周条那一行，主行只留代码／价格／紫灯框三列。
        band = self._context._earnings_band_html(d, self._render_day(snapshot))
        return (
            f'<tr class="{html_lib.escape(cls, quote=True)}" id="{self._context._stock_anchor_id(d["symbol"])}" data-quiet-keep="{quiet_keep}" '
            f'data-symbol="{html_lib.escape(self._context.normalize_symbol(d["symbol"]), quote=True)}" '
            f'data-price="{html_lib.escape(str(d.get("price") or ""), quote=True)}" '
            f'data-prev-close="{html_lib.escape(str(d.get("prev_close") or ""), quote=True)}"><td class="sym">'
            f'<span class="sym-box {lamp_cls}{self._etf_cls(d["symbol"], bool(d.get("etf")), d.get("note"))}">'
            f'{sym_html}{sec_html}{note}{hold_html}'
            f'{self._context._row_tags(d, snapshot)}</span>'
            f'</td><td class="num px">{self._price_rows_html(d, snapshot)}</td>'
            f'{tg_html}{cost_cell}<td class="sig">{self._context._signals_html(d, self._stale_note(d, snapshot))}</td></tr>'
            + self._context._range52_row(d, band)
        )


    def _stock_rows(self, lst, snapshot, earnings_week=None):
        out = "".join(self._context._stock_row(d, snapshot, earnings_week) for d in lst)
        return out or '<tr class="gray"><td colspan="5">今晚无异动，不用盯</td></tr>'


    def _group_stats_html(self, g, group, items_by_symbol, enabled, split=False):
        """分组标题仅计红、黄、缺失、紫；技术灰只在统计面板计数。

        split=True（2026-11-20 双列并排）：返回 (上排, 下排) 两段，上排＝组名后的
        颜色灯数，下排＝板块相对强弱；默认仍拼成原来的一串，老分组标题一行不动。
        """
        stats = ''.join(self._context._count_badge(lv, count, label)
                        for lv, label in (("red", "红色警示"), ("yellow", "黄色警示"))
                        if (count := sum(d["level"] == lv for d in g)))
        # 技术灰仍进入统计面板及描述，不在个股/持仓分组标题另加数字。
        # 无数据（缺失）单独用虚线圈，避免和白灯撞名
        if (n_miss := sum(d["level"] == "gray" for d in g)):
            stats += self._context._count_badge("missing", n_miss, "缺失")
        # 紫色（目标价 / 共识价警示）：条数跟在红黄灯后面；一条都没有就不显示
        if (n_pur := self._context.purple_counts(g)):
            stats += self._context._count_badge("purple", n_pur, "紫色警示")
        # 2026-11-21 用户：分组标题不再写「仅板块ETF」——两排标题里这行说明多余。
        # 只有整组一个标的都没有、且监测确实关掉时，才留一句「监测关闭」。
        if not enabled and not g:
            stats = '<span class="monitor-note">监测关闭</span>' + stats
        # 板块组：红黄灯后面跟「板块 ETF 近 20 日相对标普500的强弱」，折叠时也能看到
        lower = ""
        rs = (items_by_symbol.get(group["sector_etf"]) or {}).get("rs_spy") if group.get("sector_etf") else None
        if rs:
            diff = rs["diff"]
            rs_cls = "up" if diff >= self._context.RS_NEUTRAL_PP else "down" if diff <= -self._context.RS_NEUTRAL_PP else ""
            bn = rs.get("bench_name") or self._context.RS_BENCH_NAME
            rs_tip = html_lib.escape(
                f'{group["sector_etf"]} {rs["days"]}日 {rs["etf"]:+.1f}% − {bn} {rs["bench"]:+.1f}% = {diff:+.1f} 个百分点'
                f'（{rs["start"]} → {rs["end"]}）')
            lower += (f'<span class="rs-spy {rs_cls}" aria-label="{rs_tip}">'
                      f'{html_lib.escape(str(rs["days"]))}日对{".SPX" if bn == self._context.RS_BENCH_NAME else html_lib.escape(bn)} {diff:+.1f}%</span>')
        return (stats, lower) if split else stats + lower


    def _sort_group_items(self, g, group):
        if group["item_group"] in ("position", "focus"):
            # 2026-11-18 用户：长短持仓里的 ETF 不再强制排在同一预警级别最后，
            # 与个股同口径按「级别 + 涨跌幅绝对值」正常参与排序。
            return sorted(g, key=lambda d: self._context._sort_key(d))
        if group.get("sector_etf"):
            # 行业分类：本行业板块 ETF（XLK、XLV…）只在同一预警级别内排第一；
            # 2026-11-18 起绿灯时也不折叠进「无异动」，常驻主表（见 _group_body）。
            # 2026-11-24 用户最终确认：主表保持这个排法（曾短暂改成与个股同排，已还原）；
            # 统计名单的涨跌幅／量比两栏另按「持仓／重点／其他 + 数值」排，与这里无关。
            return sorted(g, key=lambda d: (self._context._sort_key(d)[0],
                                            self._context.normalize_symbol(d["symbol"]) != group["sector_etf"],
                                            self._context._sort_key(d)[1]))
        return g


    def _display_groups(self):
        """首页指数基置底；不改变 GROUPS 的清单去重、抓取与监测优先级。"""
        return [g for g in self._context.GROUPS if g["key"] != "index_funds"] + [g for g in self._context.GROUPS if g["key"] == "index_funds"]


    def _group_body(self, g, group, snapshot, earnings_week, enabled, collapse_id, collapse_label, empty_note=""):
        """分组（或持仓内部某个区）的展开内容：空提示 + 个股表 + 底部收起条。

        2026-11-16 起持仓（长/短）把所有个股合成一张表：原来「有异动」与「无异动」是两张
        独立的 <table class="stk">，后者的首行命中 :first-child 免线规则，边界只剩单线；
        而持仓那份「无异动」又是恒展开、summary 被隐藏的空壳，本来就没有折叠功能。
        其它分组仍保留可点开的「无异动 N 只」折叠表，不受影响。
        """
        earnings_week = earnings_week or (snapshot.get("earnings_week") or {}).get("asof") or self._context._bj_today()
        g = [dict(d, group=group["item_group"]) if d.get("group") != group["item_group"] else d for d in g]
        g = [self._context._apply_target(d) if d.get("target") or d.get("purple")
             or any(kind == "target" for kind, _ in d.get("signal_marks") or []) else d for d in g]
        # 2026-11-18 用户：行业分类里的本板块 ETF（XLK / XLV …）绿灯时也不收进
        # 「无异动 N 只」，与其它分组一样常驻主表，方便直接看板块基准。
        sector_etf = self._context.normalize_symbol(group["sector_etf"]) if group.get("sector_etf") else None
        def sector_anchor(d):
            return sector_etf is not None and self._context.normalize_symbol(d["symbol"]) == sector_etf
        def text_note(d):
            # 2026-11-18 用户：描述区有可见文字（含仅灰字技术事实）的个股，
            # 哪怕整行绿灯也常驻主表，不收进「无异动 N 只」；只有描述区全空的才折叠。
            return bool(self._signals_html(d).strip())
        shown = [d for d in g if d["level"] in ("red", "yellow", "gray")
                 or self._context._quiet_keep(d, earnings_week) or sector_anchor(d) or text_note(d)]
        quiet = [d for d in g if d["level"] == "green"
                 and not self._context._quiet_keep(d, earnings_week) and not sector_anchor(d)
                 and not text_note(d)]
        parts = []
        if empty_note:
            parts.append(f'<div class="quiet">{empty_note}</div>')
        is_position = group['item_group'] == 'position'
        main_rows = shown + quiet if is_position else shown
        if main_rows:
            parts.append(f'<table class="stk">{self._context.STK_COLS}{self._context.STK_HEAD}{self._context._stock_rows(main_rows, snapshot, earnings_week)}</table>')
        if quiet and not is_position:
            parts.append(f'<details class="quiet-list"><summary>无异动 {len(quiet)} 只</summary>'
                         f'<table class="stk">{self._context.STK_COLS}{self._context.STK_HEAD}{self._context._stock_rows(quiet, snapshot, earnings_week)}</table></details>')
        parts.append(self._context._collapse_button(collapse_id, collapse_label))
        return "\n".join(parts)


    # 长/短持仓标题栏右侧只剩「市值 / 盈亏（比例）」两列，占比已于 2026-11-19 撤掉；数字由 cost_panel.js 填。
    _ZONE_NUMS = '<span class="zone-num">—</span><span class="zone-num">—</span>'

    def _zone_head(self, label, zg):
        """2026-11-20：与「当日／风险」同款并排标题——第一排组名＋颜色灯数，
        第二排涨跌额／涨跌幅；市值金额已搬进「仓位」展开明细。数字由 cost_panel.js 填。"""
        # 2026-11-24 用户：名称改「长持／短持」；红黄灯数放名称后面（不放紫灯数）；持仓金额再往后（第二排仍是盈亏金额、盈亏比）（数字由 cost_panel.js 填）。
        # 2026-11-24 用户：手机上放得下，灯数加回来——只要红、黄灯数，不要紫灯数（也不要缺失圈）。
        badges = ''.join(self._context._count_badge(lv, count, name)
                         for lv, name in (("red", "红色警示"), ("yellow", "黄色警示"))
                         if (count := sum(d["level"] == lv for d in zg)))
        return (f'<span class="zone-r1"><span class="zone-name">{label}({len(zg)})</span>{badges}'
                f'<span class="zone-mv">—</span></span>'
                f'<span class="zone-r2"><span class="zone-amt">—</span>'
                f'<span class="zone-pct">—</span></span>')

    def _zone_badges(self, zg):
        """2026-11-19：红 / 黄 / 紫灯圈从「仓位」标题搬到各自的长 / 短持仓标题，按本区个股自己统计。"""
        out = ''.join(self._context._count_badge(lv, count, label)
                      for lv, label in (("red", "红色警示"), ("yellow", "黄色警示"))
                      if (count := sum(d["level"] == lv for d in zg)))
        # 缺失（无数据）虚线圈与紫灯跟原「仓位」标题的顺序一致：红、黄、缺失、紫。
        if (n_miss := sum(d["level"] == "gray" for d in zg)):
            out += self._context._count_badge("missing", n_miss, "缺失")
        if (n_pur := self._context.purple_counts(zg)):
            out += self._context._count_badge("purple", n_pur, "紫色警示")
        return out


    def _position_long_zone_card(self, g, group, items_by_symbol, snapshot, earnings_week, enabled):
        """生成长持仓子区；短持仓由_group_card生成，空长持仓不占位。"""
        zlabel = dict(self._context.POSITION_ZONES)["long"]
        zg = [d for d in g if self._context._position_zone(d) == "long"]
        if not zg:
            return ""
        zid = "group_positions_long"
        zbody = self._context._group_body(zg, group, snapshot, earnings_week, enabled, zid, zlabel)
        return (f'<details class="zone-card" id="{zid}">'
                f'<summary><span class="zone-name">{zlabel}({len(zg)})</span>{self._zone_badges(zg)}'
                f'<span class="group-stats zone-stats">{self._ZONE_NUMS}</span></summary>{zbody}</details>')


    def _group_card(self, group, g, items_by_symbol, snapshot):
        """一个分组的折叠卡片：展开的警示表 + 「无异动 N 只」折叠表。持仓内部再分长/短两区。"""
        monitoring = snapshot.get("group_monitoring", {})
        registered = snapshot.get("registered_counts", {})
        g = self._context._sort_group_items(g, group)
        earnings_week = (snapshot.get("earnings_week") or {}).get("asof") or self._context._bj_today()
        parts = []
        enabled = monitoring.get(group["key"], True)
        empty_note = ''
        if not g and enabled:
            empty_note = ('本组标的已在优先分组展示，避免重复信号' if registered.get(group["key"], 0)
                          else '暂无标的，去设置页录入')
        zones_html = ""
        if group["key"] == "positions":
            long_g = [d for d in g if self._context._position_zone(d) == "long"]
            short_g = [d for d in g if self._context._position_zone(d) == "short"]
            long_body = (self._context._group_body(long_g, group, snapshot, earnings_week, enabled,
                                                   'group_positions_long', '长持仓', empty_note)
                         if long_g else '')
            short_body = self._context._group_body(short_g, group, snapshot, earnings_week, enabled,
                                                   'group_positions_short', '短持仓', empty_note)
            # 2026-11-20：与「当日／风险」一模一样的并排双卡——两枚标题只留 summary，
            # 清单放进跨两列的 .dual-body；哪一枚展开就显示对应清单（CSS :has() 控制）。
            zones_html = (
                '<div class="dual-row zone-dual" id="zoneDualRow">'
                + ((f'<details class="card zone-head-card" id="group_positions_long">'
                    f'<summary class="grp zone-grp">{self._zone_head("长持", long_g)}</summary></details>')
                   if long_g else '')
                + (f'<details class="card zone-head-card" id="group_positions_short">'
                   f'<summary class="grp zone-grp">{self._zone_head("短持", short_g)}</summary></details>')
                + '<div class="dual-body zone-scope" data-owner="">'
                + ((f'<div class="zone-panel" data-owner="long" data-zone="long">{long_body}</div>')
                   if long_g else '')
                + (f'<div class="zone-panel" data-owner="short" data-zone="short">{short_body}</div>')
                + '</div></div>'
            )
            # 展开明细：比例条与图例 +「持仓 / Cash / 固收」+ 长/短持仓市值金额排
            # + 三项汇总 + 行业权重 + 交易记录入口。数字由 cost_panel.js 填。
            parts.append('<div class="pi-body" id="piBody">'
                         '<div class="pi-block pi-first">'
                         '<div class="cost-foot asset-row cost-manage"></div>'
                         '<div class="cashbond-row"><span class="cb-total">'
                         '<span class="pi-cname">持仓</span><span class="cb-total-amt">—</span>'
                         '<span class="cb-total-pnl">—</span></span>'
                         '<span class="cb-item cb-cash"><span class="cb-name">Cash</span><span class="cb-amt">—</span></span>'
                         '<span class="cb-item cb-bond"><span class="cb-name">固收</span><span class="cb-amt">—</span></span></div>'
                         '</div>'
                         '<div class="pi-block pi-funds"><div class="pi-kpis">'
                         '<span class="pi-kpi"><span class="pi-kname">已实现</span><b class="pi-kval" id="piRealized">—</b></span>'
                         # 2026-11-24 用户：删除「今年」盈亏，交易记录入口放在它原来的位置（已实现与清仓之间）。
                         '<span class="pi-kpi"><a class="pi-log-link" href="./trade-log.html"><span class="pi-log-text">交易记录</span>'
                         '<span class="pi-arrow" aria-hidden="true">↗</span></a>'
                         '<span class="pi-log-stale" id="piLogStale" hidden>旧</span></span>'
                         '<span class="pi-kpi"><span class="pi-kname">清仓</span><b class="pi-kval" id="piCleared">—</b></span>'
                         '</div></div>'
                         '<div class="pi-block"><div class="pi-wlist" id="piWeights"></div></div>'
                         # 2026-11-23：默认折叠的「盈亏明细」（每只个股的总盈亏）（固定从亏损到盈利），放在「交易记录」上一排。
                         # 用户定：标题右侧不写合计金额，也不另做已实现的名单。内容由 cost_panel.js 按真实持仓填。
                         # 2026-11-24 用户：盈亏明细不折叠、「盈亏明细」那一行删除（只留抬头行和名单）。
                         '<div class="pi-block pi-fold-block" id="piPnlBlock" hidden>'
                         '<div class="pi-plist" id="piPnlList"></div></div>'
                         '</div>'
                         # 交易记录入口搬到「固收」下面一排（靠右，与固收同列）；底部是固定向上折叠按钮（不悬浮）。
                         + self._context._collapse_button("group_positions", "仓位"))
        else:
            parts.append(self._context._group_body(g, group, snapshot, earnings_week, enabled,
                                     f'group_{group["key"]}', group["label"], empty_note))
        body = "\n".join(parts)
        # 2026-11-19：「持仓」栏目改名「仓位」，默认折叠、点标题开合，与其它分组一致；标题右侧只放
        # 总资产与总盈亏（由 cost_panel.js 填），3 个灯圈已搬到长 / 短持仓各自的标题栏。
        is_pos = group['key'] == 'positions'
        stats = '' if is_pos else self._context._group_stats_html(g, group, items_by_symbol, enabled)
        label = '仓位' if is_pos else str(group["label"])
        return (f'<details class="card group-card" id="group_{html_lib.escape(str(group["key"]), quote=True)}">'
                f'<summary class="grp"><span class="grp-name">{html_lib.escape(label)} ({len(g)})</span>'
                f'<span class="group-stats">{stats}</span></summary>{body}</details>\n{zones_html}')


    def _dual_group_card(self, group, g, items_by_symbol, snapshot):
        """2026-11-20 23:xx：与长短持仓同款的一枚并排标题 + 一块共用清单。

        标题只留 summary（两排：上排组名＋颜色灯数，下排板块相对强弱），
        清单搬进跨两列的 .dual-body > .group-panel，靠 CSS :has() 按位置显隐。
        组名字号、灯数字号、第二排字号全部复用长短持仓的变量，不另起一套。
        """
        monitoring = snapshot.get("group_monitoring", {})
        registered = snapshot.get("registered_counts", {})
        g = self._context._sort_group_items(g, group)
        earnings_week = (snapshot.get("earnings_week") or {}).get("asof") or self._context._bj_today()
        enabled = monitoring.get(group["key"], True)
        empty_note = ''
        if not g and enabled:
            empty_note = ('本组标的已在优先分组展示，避免重复信号' if registered.get(group["key"], 0)
                          else '暂无标的，去设置页录入')
        key = html_lib.escape(str(group["key"]), quote=True)
        body = self._context._group_body(g, group, snapshot, earnings_week, enabled,
                                         f'group_{group["key"]}', group["label"], empty_note)
        upper, lower = self._context._group_stats_html(g, group, items_by_symbol, enabled, split=True)
        head = (f'<details class="card group-card" id="group_{key}" data-owner="{key}">'
                f'<summary class="grp zone-grp"><span class="zone-r1">'
                f'<span class="zone-name">{html_lib.escape(str(group["label"]))} ({len(g)})</span>{upper}</span>'
                f'<span class="zone-r2">{lower}</span></summary></details>')
        panel = f'<div class="group-panel" data-owner="{key}">{body}</div>'
        return head, panel


    def _group_dual_rows(self, items_by_group, items_by_symbol, snapshot):
        """首页分组区：仓位仍是单卡＋长短持仓双卡，其余按 GROUP_DUAL_PAIRS 两列并排。"""
        by_key = {g["key"]: g for g in self._context.GROUPS}
        pos = by_key["positions"]
        out = [self._context._group_card(pos, items_by_group[pos["item_group"]], items_by_symbol, snapshot)]
        for pair in GROUP_DUAL_PAIRS:
            heads, panels = [], []
            for key in pair:
                group = by_key[key]
                head, panel = self._context._dual_group_card(
                    group, items_by_group[group["item_group"]], items_by_symbol, snapshot)
                heads.append(head)
                panels.append(panel)
            cls = "dual-row zone-dual group-dual" + (" solo-left" if len(pair) == 1 else "")
            # 2026-11-24 用户：搜索 FIND 放到房地产（唯一单标题那行）右侧空着的位置，可适当放大。
            find_box = ('<div class="find-slot">' + STAT_FIND_HTML + '</div>') if len(pair) == 1 else ""
            out.append(f'<div class="{cls}" id="dualRow_{pair[0]}">'
                       + "".join(heads) + find_box
                       + '<div class="dual-body group-scope" data-owner="">'
                       + "".join(panels) + '</div></div>')
        return "\n".join(out)


    def _member_icons(self, d, kind, level):
        """只渲染已验证的方向标记；旧快照缺方向时显示待更新，绝不按当前报价反推。"""
        esc = lambda value: html_lib.escape(str(value), quote=True)
        # 组合信号现在红黄两档都有，箭头不能只给红档
        if kind == "boll_rsi" and level in ("red", "yellow"):
            direction = d.get("direction") if isinstance(d.get("direction"), str) else ""
            hits = d.get("boll_rsi_hits")
            if direction.startswith(("上轨", "下轨")) and type(hits) is int and hits in (1, 2, 3):
                shape = "▲" if direction.startswith("上轨") else "▼"
                markers = [{"shape": shape, "tone": "red" if level == "red" else "yellow",
                            "label": self._context.boll_rsi_text(direction, hits)}]
            else:
                known = ("上轨（超买）", "下轨（超卖）", "上轨（RSI超卖，方向不一致）",
                         "下轨（RSI超买，方向不一致）", "上轨（RSI超买/超卖均命中）",
                         "下轨（RSI超买/超卖均命中）")
                # 旧快照缺条数时也要按新措辞显示方向，不再回显「下轨（超卖）」这种裸字段
                value = self._context.boll_rsi_text(direction, hits) if direction.startswith(("上轨", "下轨")) \
                    else ("方向待下次更新" if direction in known or not direction else direction)
                return f' <span class="signal-member-direction">{esc(value)}</span>'
        elif kind in ("rsi", "boll", "ma", "ma_cross", "ma_band", "chg", "vol_ratio") or (kind == "target" and level == "purple"):
            markers = d.get("indicators")
            if kind in ("chg", "vol_ratio") and d.get("flat") is True:
                return ' <span class="signal-member-direction">平盘</span>'
            if not isinstance(markers, list) or not markers:
                return ' <span class="signal-member-direction">方向待下次更新</span>'
            if kind in ("ma", "ma_cross") and {"▲", "▼"} <= {m.get("shape") for m in markers
                                                     if isinstance(m, dict)}:
                # 不同周期均线方向相反（如站上50均线却跌破200均线）：同格上下箭头会互相打架，
                # 跟布林+RSI 方向不一致时一样改成文字，不画三角。
                labels = [self._context._ma_stat_label(m["label"], d.get("ma_settings")) for m in markers
                          if isinstance(m, dict) and isinstance(m.get("label"), str) and m["label"]]
                return (f' <span class="signal-member-direction">'
                        f'{esc("，".join(labels) or "多周期均线方向不一致")}</span>')
        else:
            return ""
        icons = []
        for marker in markers[:4]:
            if not isinstance(marker, dict):
                continue
            shape, tone, label = marker.get("shape"), marker.get("tone"), marker.get("label")
            if shape not in ("▲", "▼", "■", "□", self._context._ARROW_RSI_UP, self._context._ARROW_RSI_DOWN) or tone not in ("white", "yellow", "red", "cyan", "purple"):
                continue
            allowed = {"chg": ("white",), "vol_ratio": ("white",),
                       "rsi": ("yellow", "red"), "boll": ("white", "yellow"),
                       "boll_rsi": ("yellow", "red"), "ma": ("cyan",), "ma_cross": ("cyan",),
                       "ma_band": ("cyan",), "target": ("purple",)}
            if tone not in allowed.get(kind, ()):
                continue
            if shape not in ("▲", "▼") and kind not in ("target", "ma", "ma_band", "rsi"):
                continue
            if shape == "□" and (kind != "target" or level != "purple" or tone != "purple"):
                continue
            if not isinstance(label, str) or not label or len(label) > 100:
                continue
            if kind in ("ma", "ma_cross", "ma_band"):
                label = self._context._ma_display_text(label, d.get("ma_settings"))
            if shape in (self._context._ARROW_RSI_UP, self._context._ARROW_RSI_DOWN):
                cls = "arrow-rsi-up" if shape == self._context._ARROW_RSI_UP else "arrow-rsi-down"
                icons.append(f'<span class="signal-member-icon {cls}" role="img" '
                             f'aria-label="{esc(label)}">{shape}</span>')
                continue
            direction_class = " arrow-band-up" if shape == "▲" else " arrow-band-down" if shape == "▼" else ""
            icons.append(f'<span class="signal-member-icon tone-{tone}{direction_class}" role="img" '
                         f'aria-label="{esc(label)}">{shape}</span>')
        return "".join(icons) or ' <span class="signal-member-direction">方向待下次更新</span>'


    def _filter_detail(self, d, kind, label):
        """同时满足筛选里每个条件的简短数值，与计数明细口径一致；缺值时只写信号名。"""
        if kind in ("chg", "vol_ratio") and isinstance(d.get("metric"), str) and d["metric"]:
            return d["metric"]
        if kind == "ma_dev":
            # 统计表成员写 ma_dev，独立偏离信息栏成员写 dev，两种都要带上数值。
            value = d.get("dev") or d.get("ma_dev")
            if isinstance(value, str) and value:
                return f"均线偏离 {value}"
        if kind == "rsi" and isinstance(d.get("rsi_hits"), str) and d["rsi_hits"]:
            return d["rsi_hits"]   # 已经是「RSI 2条 ↑超买」完整写法，不再补一次前缀
        if kind == "boll" and isinstance(d.get("boll_state"), str) and d["boll_state"]:
            return f"布林{d['boll_state']}"
        if kind == "boll_rsi" and isinstance(d.get("direction"), str) and d["direction"]:
            side, _, _ = self._context._parse_boll_rsi_direction(d["direction"])
            detail = f"布林{self._context.boll_rsi_text(d['direction'], d.get('boll_rsi_hits'))}"
            detail = re.sub(r" · (?:反向|方向不一致)$", "", detail)
            return _reverse_rsi_description(detail, side)
        marks = [m.get("label") for m in d.get("indicators") or []
                 if isinstance(m, dict) and isinstance(m.get("label"), str) and m.get("label")]
        if kind in ("ma", "ma_cross", "ma_band"):
            # 与分框标题同一套措辞，同一指标内部用「，」而不是「 / 」；偏离红灯把百分比补在后面
            # （多选里「均线」有红黄两种意思，靠文字分清）。
            text = self._context._ma_stat_text(marks, d.get("ma_settings")) or label
            if isinstance(d.get("ma_dev"), str) and d["ma_dev"]:
                dev = d["ma_dev"]
                cfg = d.get("ma_settings") or {}
                tag = "长均线" if not cfg.get("ma_short") and (cfg.get("ma_long") or 200) == 200 else f"{cfg.get('ma_long') or 200}均线"
                text = f"偏离{tag}{dev}"
                price = d.get("ma_price")
                if isinstance(price, (int, float)) and not isinstance(price, bool) and price > 0:
                    text += f"（长均线价：{price:,.2f}）"
            return text
        return " / ".join(marks) if marks else label


    def _earnings_week_panel(self, snapshot, count_only=False):
        """计数表下方的未来15天（美东今天起至第15天，含）财报名单，不是交易信号，不挤进红黄紫列。
    count_only=True 时只返回已核验名单条数；快照缺失或无效返回 None，不当作 0。"""
        pending = None if count_only else '<details class="earnings-week"><summary>—</summary></details>'
        data = snapshot.get("earnings_week")
        if not isinstance(data, dict):
            return None if count_only else ""
        asof, members = data.get("asof"), data.get("members")
        if not isinstance(asof, str) or not isinstance(members, list):
            return pending
        try:
            asof = self._context.datetime.strptime(asof, "%Y-%m-%d").date().isoformat()
        except ValueError:
            return pending
        esc = lambda value: html_lib.escape(str(value), quote=True)
        today = self._render_day(snapshot)
        saved = (snapshot.get("earnings") or {}).get("data") or {}
        lines = []
        for entry in members:
            if (not isinstance(entry, dict) or not isinstance(entry.get("symbol"), str)
                    or not entry["symbol"].strip() or not isinstance(entry.get("note", ""), str)
                    or not self._context.earnings_within_list({"status": "ok", "date": entry.get("date")}, asof)):
                return pending
            date = entry["date"]
            event = saved.get(self._context.normalize_symbol(entry["symbol"]))
            event = dict(event) if isinstance(event, dict) and event.get("date") == date else {}
            event.update(status="ok", date=date, timing=entry.get("timing"))
            main, sub = self._context.earnings_label(event, today) or ("", "")
            countdown = self._countdown_html(event, today)
            note = f'<span class="note">{esc(entry["note"])}</span>' if entry.get("note") else ""
            belong = self._context._member_belong(entry)   # 跟其它名单一样：分组写在代码后面的括号里，持仓分长/短
            level = entry.get("level")
            lamp_name = {"red": "红灯", "yellow": "黄灯", "green": "绿灯", "gray": "缺失"}.get(level)
            # 名称前共享竖条，颜色跟着这只股自己的灯级。
            # CSS竖条读屏读不到，保留不可见文字，别让灯级信息只靠颜色传达。
            lamp_cls = f' class="lamp-{level}"' if lamp_name else ""
            lamp_text = f'<span class="lamp-text">（{lamp_name}）</span>' if lamp_name else ""
            # 名字（含中文备注）整体可点：跳到首页该股所在行，和其它灯的名单同一套 signal-member-jump
            anchor = self._context._stock_anchor_id(entry["symbol"])
            urg = self._context.earnings_urgency(event, today)
            urg_cls = {"red": " is-red", "yellow": " is-yellow"}.get(urg, "")
            relative = bool(sub) and self._context.earnings_bj_relative(event, today)
            bj_cls = "earnings-week-bj is-countdown" if relative else "earnings-week-bj"
            bj = f'<span class="{bj_cls}">·{esc(sub)}</span>' if sub else ""
            lines.append(f'<li{lamp_cls}><a class="signal-member-jump" href="#{anchor}">'
                         f'<span class="signal-member-symbol{self._etf_cls(entry["symbol"], bool(entry.get("etf")), entry.get("note"))}">{esc(entry["symbol"])}</span>{note}</a>'
                         f'<span class="signal-member-belong">（{esc(belong)}）</span> '
                         f'<span class="earnings-week-meta{urg_cls}">{countdown}{esc(main)}{bj}</span>'
                         f'{lamp_text}</li>')
        if count_only:
            return len(lines)
        if not lines:
            return ""
        summary = f'{len(lines)}'
        return (f'<div class="signal-extra-row earnings-extra">'
                f'<button type="button" class="signal-filter-toggle" data-kind="earnings_week" '
                f'aria-pressed="false" aria-label="选择15天财报叠加条件">15 天财报</button>'
                f'<details class="earnings-week"><summary>{summary}</summary>'
                f'<ul>{"".join(lines)}</ul></details></div>')


    # 2026-12-05 用户：统计面板「拆分均线」——「均线偏离」不再占红黄白三格，
    # 和紫灯／财报一样只留一条展开清单；「均线带／穿越」按箭头 ▲绿→黄灯格、▼红→红灯格。
    # 只在展示层投影，signal_counts / signal_members / 判灯规则／status.json 原口径全部不动。
    def _ma_fact_kinds(self, d):
        """从本轮事实里认出「偏离」与「带／穿越」；旧快照没有 ma_facts 时退回方向标记文字。"""
        kinds = {f.get("kind") for f in (d.get("ma_facts") or [])
                 if isinstance(f, dict) and isinstance(f.get("kind"), str)}
        if not kinds:
            for marker in d.get("indicators") or []:
                if not isinstance(marker, dict):
                    continue
                label = str(marker.get("label") or "")
                if label.startswith("偏离"):
                    kinds.add("ma_dev")
                elif label.startswith(("上穿", "跌破")):
                    kinds.add("ma_cross")
                elif label.startswith(("日内触及", "现价贴近", "触及")):
                    kinds.add("ma_band")
        return kinds

    def _ma_band_direction(self, d):
        """只认均线带／穿越的箭头；偏离事实自带的 ▲▼ 不参与红黄分格。"""
        shapes = set()
        for marker in d.get("indicators") or []:
            if not isinstance(marker, dict):
                continue
            label = str(marker.get("label") or "")
            if label.startswith("偏离"):
                continue
            shape = marker.get("shape")
            if shape in ("▲", "▼"):
                shapes.add(shape)
        # 同股多周期方向相反时按较强警示只占红灯一格，名单里 ▲▼ 两块仍照画，不重复计一只。
        if "▼" in shapes:
            return "down"
        if "▲" in shapes:
            return "up"
        for fact in d.get("ma_facts") or []:
            if not isinstance(fact, dict):
                continue
            text = str(fact.get("text") or "")
            if fact.get("kind") == "ma_cross":
                if text.startswith("上穿"):
                    return "up"
                if text.startswith("跌破"):
                    return "down"
            sign = re.search(r"([+-])\d+(?:\.\d+)?%", text)
            if sign:
                return "down" if sign[1] == "-" else "up"
        return "down" if str(d.get("ma_distance") or "").startswith("-") else "up"

    def _ma_panel_view(self, counts, members):
        """统计面板专用投影：(三格计数, 三格名单, 偏离清单)。底层快照保持合并口径不变。"""
        if not isinstance(members, dict):
            return None
        up, down, dev = [], [], []
        for level in ("red", "yellow", "purple"):
            entries = members.get(level)
            if not isinstance(entries, list):
                continue
            for d in entries:
                if not isinstance(d, dict) or not isinstance(d.get("symbol"), str):
                    continue
                kinds = self._ma_fact_kinds(d)
                has_dev = "ma_dev" in kinds or bool(d.get("ma_dev"))
                if has_dev:
                    dev.append(d)
                if kinds & {"ma_cross", "ma_band"} or (not kinds and not has_dev):
                    (down if self._ma_band_direction(d) == "down" else up).append(d)
        label = (counts.get("label") if isinstance(counts, dict)
                 and isinstance(counts.get("label"), str) else "均线")
        return ({"label": label, "red": len(down), "yellow": len(up), "purple": 0},
                {"red": down, "yellow": up, "purple": []}, dev)

    def _extra_member_row(self, d, symbol, lamp, metric_html="", arrow=""):
        """统计额外信息栏的名单行：代码／备注／所属／描述数值共用一套 HTML。"""
        esc = lambda v: html_lib.escape(str(v), quote=True)
        note = (f'<span class="note">{esc(d["note"])}</span>'
                if isinstance(d.get("note"), str) and d["note"].strip() else "")
        return (f'<li class="lamp-{lamp}"><a class="signal-member-jump" '
                f'href="#{self._context._stock_anchor_id(symbol)}">'
                f'<span class="signal-member-symbol{self._etf_cls(symbol, bool(d.get("etf")), d.get("note"))}">{esc(symbol)}</span>{note}</a>'
                f'<span class="signal-member-belong">（{esc(self._context._member_belong(d))}）</span> '
                f'{arrow + " " if arrow else ""}{metric_html}</li>')


    def _ma_deviation_panel(self, entries, near=False):
        """和紫灯／财报同款的额外行：按钮 + 展开清单，不写红黄白三格。"""
        if not entries:
            return ""
        esc = lambda v: html_lib.escape(str(v), quote=True)
        order = {g["item_group"]: i for i, g in enumerate(self._context._display_groups())}
        up, down = [], []
        for d in sorted(entries, key=lambda x: abs(x['gap']) if near else _member_sort_key(x, order)):
            symbol = self._context.normalize_symbol(d["symbol"])
            lamp = d.get("level") if d.get("level") in ("red", "yellow", "green", "gray") else "unknown"
            dist = str(d.get("dev") or d.get("ma_dev") or d.get("ma_distance") or "")
            arrow = self._context._grp_arrow("▼" if dist.startswith("-") else "▲") if dist else ""
            metric_html = (f'<span class="signal-member-metric">{pct_html(esc(dist if near else "偏离" + dist))}</span>'
                           if dist else "")
            row = self._extra_member_row(d, symbol, lamp, metric_html, arrow)
            (down if dist.startswith("-") else up).append(row)
        # 2026-12-12 用户：按上偏离长均线／下偏离长均线分组，标题沿用统计面板既有 .signal-member-block h5
        # 规格（三角走 _grp_arrow 的涨跌色），组内沿用原来的分组顺序与灯色。
        def group(shape, label, rows):
            if not rows:
                return ""
            title = self._context._block_title_html("ma_dev", shape, label)
            return (f'<div class="signal-member-block"><h5>{title} {len(rows)} 只</h5>'
                    f'<ul>{"".join(rows)}</ul></div>')
        if near:
            return ('<div class="signal-extra-row ma-near-extra"><button type="button" class="signal-filter-toggle" data-kind="ma" aria-pressed="false">均线</button>'
                    f'<details class="earnings-week ma-near"><summary>{len(entries)}</summary>'
                    f'{group("▲", "贴近在上方", up)}{group("▼", "贴近在下方", down)}</details></div>')
        return (f'<div class="signal-extra-row ma-dev-extra">'
                f'<button type="button" class="signal-filter-toggle" data-kind="ma_dev" '
                f'aria-pressed="false" aria-label="选择均线偏离叠加条件">均线偏离</button>'
                f'<details class="earnings-week ma-deviation"><summary>{len(up) + len(down)}</summary>'
                f'{group("▲", "上偏离长均线", up)}{group("▼", "下偏离长均线", down)}</details></div>')


    def _low52_panel(self, snapshot, combined):
        """「高/低/撤」信息栏：两种命中按身份合并，共用一个名字与一份名单。"""
        members = (snapshot.get("signal_members") or {}).get("low52") or {}
        entries = []
        if isinstance(members, dict):
            for lv in ("red", "yellow", "gray"):
                entries += [d for d in (members.get(lv) or [])
                            if isinstance(d, dict) and isinstance(d.get("symbol"), str) and d["symbol"].strip()]
        for d in entries + (snapshot.get('drawdown_hits') or []) + (snapshot.get('high52_hits') or []):
            combined.setdefault(self._context.instrument_identity(d['symbol']), {}).update(d)
        if not combined:
            return ""
        esc = lambda v: html_lib.escape(str(v), quote=True)
        order = {g["item_group"]: i for i, g in enumerate(self._context._display_groups())}
        buckets = {"高位": [], "低位": [], "回撤": []}
        for d in sorted(combined.values(), key=lambda x: _member_sort_key(x, order)):
            symbol = self._context.normalize_symbol(d["symbol"])
            lo, hi, dd = d.get('low52_gap'), d.get('high52_gap'), d.get('dd60')
            metric, key = "", ""
            if hi:
                metric = f'<span class="signal-member-metric high52-value">高位 {esc(hi)}</span>'
                key = "高位"
            if lo:
                # 低位与回撤同时命中只进低位组，回撤数值挂在同一行描述里。
                metric = f'<span class="signal-member-metric low52-value">低位 {esc(lo)}</span>'
                if dd:
                    metric += (f'<span class="signal-member-metric">／'
                               f'<span class="dd-word">撤 </span><span class="dd-value">{esc(dd)}</span></span>')
                key = "低位"
            elif dd and not hi:
                metric = (f'<span class="signal-member-metric"><span class="dd-word">撤 </span>'
                          f'<span class="dd-value">{esc(dd)}</span></span>')
                key = "回撤"
            if metric:
                buckets[key].append(self._extra_member_row(d, symbol, "red", metric))
        blocks = []
        for label, cls, shape in (("高位", "high52-group", "▲"),
                                  ("低位", "low52-group", "▼"), ("回撤", "dd-group", "▼")):
            if buckets[label]:
                title = self._context._grp_arrow(shape) + ' ' + esc(label)
                blocks.append(f'<div class="signal-member-block {cls}"><h5>{title} {len(buckets[label])} 只</h5>'
                              f'<ul>{"".join(buckets[label])}</ul></div>')
        total = sum(len(v) for v in buckets.values())
        return (f'<div class="signal-extra-row low52-extra">'
                f'<button type="button" class="signal-filter-toggle" data-kind="low52" '
                f'aria-pressed="false" aria-label="选择高低位或回撤叠加条件">高/低/撤</button>'
                f'<details class="earnings-week low52-panel tone-red"><summary>{total}</summary>'
                f'{"".join(blocks)}</details></div>')


    def _signal_counts_card(self, snapshot, pnl_available=False):
        """各信号计数及分组明细。2026-12-02 用户：所有类目固定显示，没报灯也占一行
        （三格写「—」），位置不再随当天有无信号跳动；缺失或不一致的成员仍等待下次更新。"""
        snapshot = self._context._merge_ma_snapshot(snapshot)
        counts = snapshot.get("signal_counts") or {}
        members = snapshot.get("signal_members") or {}
        # 只改统计表这一层的均线投影：偏离进展开清单，带／穿越按 ▲▼ 分进黄／红格。
        ma_view = self._ma_panel_view(counts.get("ma"), members.get("ma"))
        # 2026-12-08：偏离和财报一样有独立信息名单；旧快照没有该名单时，退回合并成员里的偏离事实。
        saved = snapshot.get("ma_deviation")
        dev_entries = (saved.get("members") if isinstance(saved, dict)
                       and isinstance(saved.get("members"), list)
                       else ma_view[2] if ma_view else [])
        levels = (("red", "红色信号"), ("yellow", "黄色信号"))
        group_order = {g["item_group"]: i for i, g in enumerate(self._context._display_groups())}
        group_labels = {g["item_group"]: g["label"] for g in self._context.GROUPS}
        esc = lambda value: html_lib.escape(str(value), quote=True)
        rows = ""
        filters = {}  # 同时满足筛选：每类信号的已核验成员（红/黄/紫合并）
        gray_by_kind = self._context._gray_by_kind(snapshot)
        # 2026-12-02 用户：统计表所有类目固定显示——以 SIGNAL_KINDS 为基准逐行铺开，
        # 快照里没写这个类目就补一个全 0 的壳；fund / 共识价 target 仍不进这张表。
        # 快照里额外出现的类目（如 ma_band）续在后面，不丢数据。
        signal_labels = dict(self._context.SIGNAL_KINDS)
        signal_labels['low52'] = '高/低/撤'
        kinds_iter = []
        for kind, label in self._context.SIGNAL_KINDS:
            if kind in ("fund", "target"):
                continue
            value = counts.get(kind)
            kinds_iter.append((kind, value if isinstance(value, dict) else {"label": label}))
        for kind, value in counts.items():
            if kind not in ("fund", "target") and kind not in signal_labels:
                kinds_iter.append((kind, value))
        # 技术三栏与规则表格同序：布林+RSI（组合）排在单独 RSI、单独布林之前，
        # 组合条件触发的标的不再出现在单独条件后面。
        kinds_iter.sort(key=lambda item: self._context._KIND_PANEL_ORDER.get(item[0], len(self._context.SIGNAL_KINDS) * 2))
        # 「整块统计卡是否出现」仍按旧口径：这一轮真的有红／黄／灰／财报／紫内容才画表，
        # 免得整只信号都没有的空快照凭空摆一张全「—」的空表。
        had_active = any(
            any(v.get(level) for level, _ in levels)
            or bool(gray_by_kind.get(kind))
            or (v.get("pending") and kind == "ma")
            for kind, v in counts.items() if kind not in ("fund", "target")
        ) or any(gray_by_kind.get(g) for g in ("rsi", "boll", "boll_rsi")) or bool(dev_entries)
        new_ma = 'ma_near' in snapshot
        if new_ma:
            dev_entries = snapshot['ma_near']
            had_active = had_active or bool(dev_entries)
            kinds_iter = [('ma_dev',counts.get('ma_dev',{'label':'均线偏离'})) if k=='ma' else (k,v)
                          for k,v in kinds_iter if k!='ma_dev']
        for kind, v in kinds_iter:
            # 全 0 的类目照样占一行：三格写「—」，名单面板为空，行高／位置每天一致。
            if v.get("pending") and kind == "ma":
                filters[kind] = {"label": "均线", "ok": False, "members": {}}
                rows += ('<tr><td><button type="button" class="signal-filter-toggle" data-kind="ma" '
                         'aria-pressed="false">均线</button></td><td colspan="3">明细待下次更新</td></tr>')
                continue
            ma_active = kind == "ma" and ma_view is not None
            if ma_active:
                v = ma_view[0]
            raw_label = str(v.get("label", ""))
            label = esc(raw_label)
            flt = filters.setdefault(kind, {"label": raw_label, "ok": True, "members": {}})
            kind_id = hashlib.sha256(str(kind).encode("utf-8")).hexdigest()
            cells, panels = [], []
            kind_members = (ma_view[1] if ma_active else
                            members.get(kind) if isinstance(members, dict) else None)
            for level, level_name in levels:
                n = v.get(level, 0)
                if not n:
                    cells.append('<td class="num">—</td>')
                    continue
                panel_id = f"signal-members-{kind_id}-{level}"
                cells.append(f'<td class="num"><button type="button" class="signal-count-toggle" '
                             f'data-target="{panel_id}" aria-controls="{panel_id}" aria-expanded="false" '
                             f'aria-label="{label} · {level_name} · {esc(n)} 只，展开或收起标的">{esc(n)}</button></td>')
                entries = kind_members.get(level) if isinstance(kind_members, dict) else None
                valid = (isinstance(entries, list) and len(entries) == n
                         and all(isinstance(d, dict) and isinstance(d.get("symbol"), str)
                                 and d["symbol"].strip() for d in entries))
                if valid:
                    valid = len({self._context.instrument_identity(d["symbol"]) for d in entries}) == n
                if not valid:
                    flt["ok"] = False
                else:
                    for d in entries:
                        rec = flt["members"].setdefault(self._context.instrument_identity(d["symbol"]), {
                            "s": d["symbol"], "n": d.get("note") if isinstance(d.get("note"), str) else "",
                            "g": self._context._member_belong(d),
                            "o": group_order.get(str(d.get("group") or ""), len(self._context.GROUPS)),
                            "l": d.get("level") if d.get("level") in ("red", "yellow", "green", "gray") else "",
                            "d": []})
                        part = {"l": level, "t": self._context._filter_detail(d, kind, raw_label)}
                        if part not in rec["d"]:
                            rec["d"].append(part)
                if not valid:
                    content = '<p>明细待下次更新：当前快照缺少成员或成员人数与计数不一致，暂不展示名单。</p>'
                else:
                    # 明细按方向分两段：先全部 ▲，一条横线，再全部 ▼，最后是没有三角的
                    # （文字方向/方向待更新）。不写分组标题，也不写分组名——点名字直接跳过去。
                    # 中文备注名保留，跟在代码后面，跟首页个股行一致。
                    def _member_row(d, icon=True):
                        direction = self._context._member_icons(d, kind, level).strip() if icon else ""
                        # 分框栏目的框标题已经写了方向，行尾不再重复同一句
                        metric = "" if kind in self._context._NO_ROW_METRIC_KINDS else self._context._member_metric_text(d, kind)
                        if kind == 'boll' and not icon:
                            metric = d.get('boll_distance','')
                        if kind == 'vol_ratio':
                            metric = _VOL_ET.sub('', metric)
                        value = f' <span class="signal-member-metric">{pct_html(self._context.arrow_html(esc(metric)))}</span>' if metric else ""
                        note = (f'<span class="note">{esc(d["note"])}</span>'
                                if isinstance(d.get("note"), str) and d["note"].strip() else "")
                        # 分组写在代码后面的括号里：持仓内部标长/短，跟首页分区对得上
                        belong = f'<span class="signal-member-belong">（{esc(self._context._member_belong(d))}）</span>'
                        # 分类按指标级别；名称前竖条独立使用主表整股灯级，未知不借分类灯。
                        lamp = d.get("level") if d.get("level") in ("red", "yellow", "green", "gray") else "unknown"
                        return (f'<li class="lamp-{lamp}">'
                                f'<a class="signal-member-jump" href="#{self._context._stock_anchor_id(d["symbol"])}">'
                                f'<span class="signal-member-symbol{self._etf_cls(d["symbol"], bool(d.get("etf")), d.get("note"))}">{esc(d["symbol"])}</span>{note}</a>'
                                f'{belong}{direction}{value}</li>')

                    if kind in ("chg", "vol_ratio"):
                        # 2026-11-24 用户：涨跌幅栏、量比栏不管分组、不管灯级，纯按数值从高到低排
                        # （涨跌幅取绝对值；▲▼ 仍由框标题分两段，各段内同样从高到低）。
                        # 数值取成员的 mv；同值或旧快照没有 mv 时，才退回原来的分组顺序打平。
                        def _mv(x):
                            v = x.get("mv")
                            return -v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else 0
                        ordered = sorted(entries, key=lambda x: (_mv(x),
                                         group_order.get(str(x.get("group") or ""), len(self._context.GROUPS))))
                    else:
                        # 2026-11-26：非数值栏位统一「三档分组 + 档内个股自身灯级」，
                        # 不再只按分组顺序平铺（红黄灯会被末尾行业组埋到最后）。
                        ordered = sorted(entries, key=lambda x: _member_sort_key(x, group_order))
                    if kind in self._context._BLOCK_PANEL_KINDS:
                        # 方向放到框标题上：▲ 一框、▼ 一框，名单里不再逐条画三角
                        blocks, order, clocks = {}, [], {}
                        for d in ordered:
                            shape, title = self._context._member_block(d, kind)
                            if kind == 'vol_ratio':
                                cutoff = _volume_clock(d.get('metric'), snapshot.get('target_trade_date'))
                                if cutoff:
                                    key = (shape, title)
                                    clocks[key] = max(cutoff, clocks.get(key, cutoff))
                            if (shape, title) not in blocks:
                                blocks[(shape, title)] = []
                                order.append((shape, title))
                            blocks[(shape, title)].append(_member_row(d, icon=False))
                        order.sort(key=lambda k: self._context._shape_rank(k[0]))
                        content = '<div class="signal-member-groups">' + "".join(
                            f'<div class="signal-member-block"><h5>{self._context._block_title_html(kind, shape, title)}'
                            + (clocks[shape, title].strftime(' (北京%H：%M)') if (shape, title) in clocks else '')
                            + '</h5>'
                            f'<ul class="signal-member-list">{"".join(blocks[(shape, title)])}</ul></div>'
                            for shape, title in order) + '</div>'
                    else:
                        buckets = {"up": [], "down": [], "other": []}
                        for d in ordered:
                            row = _member_row(d)
                            buckets["up" if "▲" in row else "down" if "▼" in row else "other"].append(row)
                        parts = ["".join(buckets[name]) for name in ("up", "down", "other") if buckets[name]]
                        # 分隔线必须单独成变量：写成相邻字符串字面量会先被隐式拼接，
                        # 结果把 <div>/<ul> 一起当成连接符插进每一段之间。
                        divider = '<li class="signal-member-split" role="separator"></li>'
                        content = ('<div class="signal-member-groups"><ul class="signal-member-list">'
                                   + divider.join(parts) + '</ul></div>')
                # 保留分类面板tone样式；名称前竖条由每个li的整股lamp级别覆盖。
                panels.append(f'<div class="signal-members-panel tone-{level}" id="{panel_id}" hidden>{content}</div>')
            gray_rows = gray_by_kind.get(kind) or []
            if gray_rows:
                g_cell, g_panel, g_ok = self._context._gray_cell(kind, gray_rows, raw_label, flt["members"], group_labels, group_order)
                cells.append(g_cell)
                panels.append(g_panel)
                if not g_ok:
                    flt["ok"] = False
            else:
                cells.append('<td class="num">—</td>')
            # 2026-12-12 用户：52 低位只留独立信息栏，不占统计表红黄白三格；
            # 上面的 filters[kind] 照常注册，「同时满足」里的 52 低位条件不变。
            if kind != "low52":
                rows += (f'<tr><td><button type="button" class="signal-filter-toggle" data-kind="{esc(kind)}" '
                         f'aria-pressed="false">{label}</button></td>{"".join(cells)}</tr>'
                         f'<tr class="signal-members-row"><td colspan="4">{"".join(panels)}</td></tr>')
        earnings_panel = self._context._earnings_week_panel(snapshot)
        purple_panel = self._context._target_purple_panel(snapshot)
        ma_dev_panel = self._ma_deviation_panel(dev_entries,near=new_ma)
        combined = {}
        low52_panel = self._low52_panel(snapshot, combined)
        if (not pnl_available and not had_active and not earnings_panel and not purple_panel
                and not ma_dev_panel and not low52_panel and (
                "target_overlays" in snapshot or not any(
                    type((snapshot.get("summary") or {}).get(level)) is int
                    and snapshot["summary"][level] > 0 for level in ("red", "yellow")))):
            return ""
        # 2026-12-02：统计表里不再追加 AI 评级行；抬头入口与个股描述仍由 AI 脚本负责。
        group_order = {g["item_group"]: i for i, g in enumerate(self._context._display_groups())}
        group_labels = {g["item_group"]: g["label"] for g in self._context.GROUPS}

        def add_overlay_filter(kind, label, entries, expected, detail_fn, level_fn=None):
            valid = (isinstance(entries, list) and type(expected) is int and expected >= 0
                     and len(entries) == expected
                     and all(isinstance(d, dict) and isinstance(d.get("symbol"), str) and d["symbol"].strip()
                             for d in entries))
            if valid:
                valid = len({self._context.instrument_identity(d["symbol"]) for d in entries}) == expected
            rec = {"label": label, "ok": valid, "members": {}}
            if valid:
                for d in entries:
                    symbol = self._context.normalize_symbol(d["symbol"])
                    identity = self._context.instrument_identity(symbol)
                    group = str(d.get("group") or "")
                    rec["members"][identity] = {
                        "s": symbol,
                        "n": d.get("note") if isinstance(d.get("note"), str) else "",
                        "g": self._context._member_belong(d),
                        "o": group_order.get(group, len(self._context.GROUPS)),
                        "l": d.get("level") if d.get("level") in ("red", "yellow", "green", "gray") else "",
                        # 逐条条件的字色只跟着这条条件自身的等级：紫灯紫字；
                        # 财报日期沿用名单预警级别，倒计时与北京说明另带显示元数据。
                        "d": [{"l": "purple" if kind == "target_purple"
                               else (level_fn(d) if level_fn else ""), "t": detail_fn(d)}],
                    }
            filters[kind] = rec

        if combined:
            add_overlay_filter('low52', '高/低/撤', list(combined.values()), len(combined),
                               lambda d: '／'.join(filter(None, [
                                   '低位 ' + d['low52_gap'] if d.get('low52_gap') else '',
                                   '高位 ' + d['high52_gap'] if d.get('high52_gap') else '',
                                   '撤 ' + d['dd60'] if d.get('dd60') else ''])), lambda d: 'red')

        if new_ma:
            add_overlay_filter('ma','均线',dev_entries,len(dev_entries),
                               lambda d: f"均线 {d['dev']}" if d.get('dev') else '均线')
        elif dev_entries:
            add_overlay_filter("ma_dev", "均线偏离", dev_entries, len(dev_entries),
                               lambda d: f"均线偏离 {d['dev']}" if d.get('dev') else '均线偏离')

        overlays = snapshot.get("target_overlays")
        if isinstance(overlays, dict):
            purple_entries = self._context._target_overlay_union(overlays)
            if purple_entries:
                add_overlay_filter("target_purple", "共识价", purple_entries, len(purple_entries),
                                   lambda d: _strip_target_reached_words(str(d.get("detail") or "共识价")))

        earnings = snapshot.get("earnings_week")
        if isinstance(earnings, dict):
            earn_members = earnings.get("members")
            asof = earnings.get("asof")
            valid_earnings = isinstance(asof, str) and isinstance(earn_members, list)
            if valid_earnings:
                try:
                    asof = self._context.datetime.strptime(asof, "%Y-%m-%d").date().isoformat()
                except ValueError:
                    valid_earnings = False
            if valid_earnings:
                valid_earnings = all(isinstance(d, dict) and isinstance(d.get("symbol"), str)
                                     and d["symbol"].strip()
                                     and self._context.earnings_within_list({"status": "ok", "date": d.get("date")}, asof)
                                     for d in earn_members)
            if valid_earnings and earn_members:
                timing_labels = {"pre": "盘前", "post": "盘后", "during": "盘中"}
                def earn_level(d):
                    """沿用原财报预警级别；gray表示无预警，显示用美东蓝。"""
                    urg = self._context.earnings_urgency(
                        {"status": "ok", "date": d.get("date"), "timing": d.get("timing")}, asof)
                    return urg if urg in ("red", "yellow") else "gray"

                # 同样不解释来源：筛选结果里只写「财报 日期 时段」；已出且源没给时段时写「未获取」。
                def earn_text(d):
                    timing_txt = timing_labels.get(d.get("timing"), "时段待定")
                    gap = self._context._earnings_display_gap(
                        {"status": "ok", "date": d.get("date"), "timing": d.get("timing")}, asof)
                    if timing_txt == "时段待定" and gap is not None and gap <= 0:
                        timing_txt = "未获取"
                    # 2026-11-20 用户：财报时间永远北京＋美东都写；指标名「财报」在最前，其后才是北京倒计时与美东日期时段。
                    # 这里写「财报 美 11/19 盘后」，页面脚本把倒计时插在「财报」二字之后。
                    shown_date = (self._context.earnings_date_text(d["date"], asof)
                                  if self._context._iso_date(d.get("date")) else d.get("date", ""))
                    return f"财报 美 {shown_date} {timing_txt}".rstrip()
                add_overlay_filter("earnings_week", "未来15天财报", earn_members, len(earn_members),
                                   earn_text, earn_level)
                # 动态交集只使用服务端冻结的展示信息，不在打开页面时重算时间。
                today = self._render_day(snapshot)
                saved = (snapshot.get("earnings") or {}).get("data") or {}
                for d in earn_members:
                    symbol = self._context.normalize_symbol(d["symbol"])
                    event = saved.get(symbol)
                    event = dict(event) if isinstance(event, dict) and event.get("date") == d["date"] else {}
                    event.update(status="ok", date=d["date"], timing=d.get("timing"))
                    _, sub = self._context.earnings_label(event, today) or ("", "")
                    tbd = not self._context.earnings_cd_merged(event, today)
                    rec = filters["earnings_week"]["members"].get(self._context.instrument_identity(symbol))
                    if rec:
                        rec["d"][0]["e"] = {
                            "c": self._context.earnings_countdown(event, today), "b": sub, "tbd": tbd,
                            "relative": bool(sub) and self._context.earnings_bj_relative(event, today),
                        }

        # 2026-12-02：不再往「同时满足」里塞 ai 条件，筛选只看真实行情信号。
        filter_data = {kind: {"label": f["label"], "ok": f["ok"],
                              "members": sorted(({"id": key, "a": self._context._stock_anchor_id(rec["s"]), **rec}
                                                 for key, rec in f["members"].items()),
                                                key=lambda m: (m["o"], m["s"]))}
                       for kind, f in filters.items()}
        filter_json = json.dumps(filter_data, ensure_ascii=False, separators=(",", ":"))
        filter_html = (f'<div class="signal-filter" id="signalFilterResult" role="status" '
                       f'data-filter="{esc(filter_json)}" hidden></div>')
        summary = snapshot.get("summary") or {}
        whole = lambda n: n if type(n) is int and n >= 0 else None
        gray_count = len({self._context.instrument_identity(m["symbol"])
                          for entries in gray_by_kind.values() for m in entries})
        totals = (("red", "红", whole(summary.get("red"))), ("yellow", "黄", whole(summary.get("yellow"))),
                  ("gray", "白", gray_count), ("purple", "紫", whole(summary.get("purple"))),
                  # 2026-11-24 用户：数字圈画不正，财报数量改回文字「报 N」（紫灯圈之后、定投与「总 N」之前）
                  ("earn", "报", self._context._earnings_week_panel(snapshot, count_only=True)),
                  # 2026-11-20 用户：标题栏最右写「总 N」＝数据那里一共抓取多少只（含没取到的，不含市场风险指标）
                  ("all", "总", whole(summary.get("total"))))
        parts = [
            (self._context._count_badge(key, n, name) if n is not None and key in ("red", "yellow", "gray", "purple")
             else f'<span class="count-total count-{key}">{name} {"—" if n is None else n}</span>')
            for key, name, n in totals]
        parts.insert(len(parts) - 1, self._context.dca_badge(snapshot.get("dca_reminder")))   # 「总 N」之前
        stats = "".join(parts)
        # 2026-11-27 用户：加仓价／减仓价功能整体删除，「到价」分组先保留一个空壳（用途待定）；
        # 没有任何来源，整栏恒隐藏、不计数。
        pnl_panel = ('<div class="signal-extra-row pnl-extra" hidden><span class="pnl-chip">到价</span>'
                     '<details class="text-only pnl-detail"><summary>到价 · 0 只</summary></details></div>')
        return (f'<details class="card group-card" id="signalCounts" open><summary class="grp"><span class="grp-name">统计</span>'
                f'<span class="group-stats">{stats}</span></summary>'
                f'{f"<table>{rows}</table>" if rows else ""}'
                f'<div class="extra-dual">{ma_dev_panel}{low52_panel}'
                f'<div class="extra-detail earnings-week" open hidden></div></div>'
                f'<div class="extra-dual">{purple_panel}{earnings_panel}'
                f'<div class="extra-detail earnings-week" open hidden></div></div>'
                f'{pnl_panel}{filter_html}'
                f'{self._context._collapse_button("signalCounts", "统计")}</details>\n')


    def _gray_title(self, kind, r):
        """白灯名单的框标题 (图形, 文字, RSI条数)：只分上轨 / 下轨和 RSI 条数，不分突破还是逼近。
    旧快照没有结构化字段时，从 detail 文字里解析。"""
        detail = str(r.get("detail") or "")
        side = r.get("side") or ("上轨" if "上轨" in detail else "下轨" if "下轨" in detail else "")
        n, rs = r.get("rsi_n") or 0, r.get("rsi_side") or ""
        if not n:
            m = self._context._GRAY_RSI_RE.search(detail)
            if m:
                n, rs = int(m.group(1)), m.group(2)
        rsi = self._context.rsi_hits_text(n, rs) if n and rs in ("超买", "超卖") else ""
        if kind == "rsi":
            # ▲▼ 只表示布林上下轨，单独 RSI 用 ↑超买 / ↓超卖
            return (self._context._ARROW_RSI_UP if rs == "超买" else self._context._ARROW_RSI_DOWN if rs == "超卖" else "",
                    rsi or "方向待下次更新", n)
        if not side:
            return ("", "方向待下次更新", n)
        shape = "▲" if side == "上轨" else "▼"
        # 组合与单独同一套措辞：布林只写上下轨，RSI 只写超买超卖
        title = self._context.boll_side_text(side) if kind == "boll" else (
            f"{self._context.boll_side_text(side)} · {rsi}" if rsi else self._context.boll_side_text(side))
        return (shape, title, n)


    def _gray_cell(self, kind, picked, label, filter_members, group_labels, group_order):
        """灰列单元格 + 展开名单；名单按框标题分组（▲ 在上、▼ 在下），写法同其他分框栏目。
    同时把成员并进该行的「同时满足」筛选数据。返回 (单元格, 名单面板, 是否有效)。"""
        esc = lambda v: html_lib.escape(str(v), quote=True)
        panel_id = "signal-members-gray-" + hashlib.sha256(kind.encode("utf-8")).hexdigest()
        ok = len({self._context.instrument_identity(r["symbol"]) for r in picked}) == len(picked)
        if ok:
            blocks, order = {}, []
            for r in picked:
                shape, title, n = self._context._gray_title(kind, r)
                key = (shape, title)
                if key not in blocks:
                    blocks[key] = []
                    order.append((shape, title, n))
                note = f'<span class="note">{esc(r.get("note"))}</span>' if str(r.get("note") or "").strip() else ""
                belong = f'<span class="signal-member-belong">（{esc(self._context._member_belong(r))}）</span>'
                lamp = r.get("level") if r.get("level") in ("red", "yellow", "green", "gray") else "unknown"
                # 白灯名单同样按「三档分组 + 档内个股自身灯级」排；旧的只按 group_order 会
                # 让 utilities / consumer_discretionary 这些末尾行业的红黄灯固定垫底。
                gap = re.search(r'还差\s*\d+(?:\.\d+)?%', str(r.get('detail',''))) if kind=='boll' else None
                distance = f' <span class="signal-member-metric">{esc(gap[0])}</span>' if gap else ''
                blocks[key].append((_member_sort_key(r, group_order),
                                    f'<li class="lamp-{lamp}"><a class="signal-member-jump" href="#{self._context._stock_anchor_id(r["symbol"])}">'
                                    f'<span class="signal-member-symbol{self._etf_cls(r["symbol"], bool(r.get("etf")), r.get("note"))}">{esc(r["symbol"])}</span>{note}</a>{belong}{distance}</li>'))
                rec = filter_members.setdefault(self._context.instrument_identity(r["symbol"]), {
                    "s": r["symbol"], "n": r.get("note") if isinstance(r.get("note"), str) else "",
                    "g": self._context._member_belong(r),
                    "o": group_order.get(str(r.get("group") or ""), len(self._context.GROUPS)),
                    "l": r.get("level") if r.get("level") in ("red", "yellow", "green") else "green", "d": []})
                detail = f"布林{title}" if kind in ("boll", "boll_rsi") else title
                if kind == "boll_rsi":
                    side = "上轨" if shape == "▲" else "下轨" if shape == "▼" else ""
                    detail = _reverse_rsi_description(detail, side)
                part = {"l": "gray", "t": detail}
                if part not in rec["d"]:
                    rec["d"].append(part)
            order.sort(key=lambda k: (self._context._shape_rank(k[0]), -k[2], k[1]))
            content = '<div class="signal-member-groups">' + "".join(
                f'<div class="signal-member-block"><h5>{self._context._block_title_html(kind, shape, title)}</h5><ul class="signal-member-list">'
                + "".join(li for _, li in sorted(blocks[(shape, title)], key=lambda x: x[0])) + '</ul></div>'
                for shape, title, _ in order) + '</div>'
        else:
            content = '<p>明细待下次更新：名单中有重复标的，暂不展示。</p>'
        cell = (f'<td class="num"><button type="button" class="signal-count-toggle" data-target="{panel_id}" '
                f'aria-controls="{panel_id}" aria-expanded="false" '
                f'aria-label="白灯 · {esc(label)} · {len(picked)} 只，展开或收起标的">{len(picked)}</button></td>')
        panel = f'<div class="signal-members-panel tone-gray" id="{panel_id}" hidden>{content}</div>'
        return cell, panel, ok


    def _target_detail_html(self, entry, section):
        """渲染旧快照的达到文案；只改投影，不重判旧阈值或覆盖保存事实。"""
        text = entry["detail"]
        space, price = entry.get("space"), entry.get("price")
        if (section == "reached" and type(space) in (int, float) and math.isfinite(space)
                and self._context._pos_num(price) is not None):
            # 2026-11-28 用户：删掉「现价超／现价低」，只留方向词（上穿／跌破）与数值；
            # 旧快照 detail 里的前缀统一剥掉，数字仍用现价＋空间，口径不变。
            text = _strip_target_reached_words(text)
            prefix = ("上穿 " if text.startswith(("今日上穿", "上穿 ")) else
                      "跌破 " if text.startswith(("今日跌破", "跌破 ")) else "")
            text = f"{prefix}{self._context._price_text(price)} {space:+.1f}%" + ("（±3% 内）" if abs(space) <= 3 else "")
        if (section == "space" and type(space) in (int, float) and math.isfinite(space)
                and self._context._pos_num(price) is not None):
            text = f"{self._context._price_text(price)}，{space:+.1f}%"
        escaped = self._context.arrow_html(html_lib.escape(text))
        return re.sub(r"([+-]\d+(?:\.\d+)?%)",
                      lambda match: f'<span class="percent-change {"neg" if match[0].startswith("-") else "pos"}">{match[0]}</span>',
                      escaped, count=1)


    def _target_purple_panel(self, snapshot):
        """展开空间/达到两段；高空间紫红空心优先，达到一律紫色实心并写具体事件。"""
        overlays = snapshot.get("target_overlays")
        if not isinstance(overlays, dict):
            return ""
        space, reached = overlays.get("space"), overlays.get("reached")
        if not isinstance(space, list) or not isinstance(reached, list) or not (space or reached):
            return ""
        valid = all(isinstance(d, dict) and isinstance(d.get("symbol"), str) and d["symbol"].strip()
                    and isinstance(d.get("detail"), str) and d["detail"]
                    for entries in (space, reached) for d in entries)
        valid = valid and all(len({self._context.instrument_identity(d["symbol"]) for d in entries}) == len(entries)
                              for entries in (space, reached))
        esc = lambda v: html_lib.escape(str(v), quote=True)
        order = {g["item_group"]: i for i, g in enumerate(self._context._display_groups())}
        parts = []
        if valid:
            def space_key(d):
                value = d.get("space")
                # 使用原始空间值，不读四舍五入后的文案；旧快照缺值在同档末尾。
                descending = -value if type(value) in (int, float) and math.isfinite(value) else math.inf
                return (0 if d.get("band") == "high" else 1, descending, d["symbol"])

            for section, entries, label in (("reached", reached, "达到"), ("space", space, "空间")):
                lines = []
                ordered = sorted(entries, key=space_key if section == "space" else
                                 lambda d: (order.get(d.get("group"), len(order)), d["symbol"]))
                for d in ordered:
                    symbol = self._context.normalize_symbol(d["symbol"])
                    note = f'<span class="note">{esc(d.get("note"))}</span>' if str(d.get("note") or "").strip() else ""
                    # 竖条跟这支个股自身的灯级（红/黄/绿/灰），不因进了紫灯就染成紫色。
                    lamp = d.get("level") if d.get("level") in ("red", "yellow", "green", "gray") else "unknown"
                    lead = f'<span class="signal-name-lamp {lamp}" aria-hidden="true"></span>'
                    high_class = ' class="target-space-high"' if section == "space" and d.get("band") == "high" else ""
                    lines.append(f'<li{high_class}>{lead}<a class="signal-member-jump" href="#{self._context._stock_anchor_id(symbol)}">'
                                 f'<span class="signal-member-symbol{self._etf_cls(symbol, bool(d.get("etf")), d.get("note"))}">{esc(symbol)}</span>{note}</a>'
                                 f'<span class="signal-member-belong">（{esc(self._context._member_belong(d))}）</span>'
                                 f' <span class="signal-member-direction">{self._target_detail_html(d, section)}</span></li>')
                parts.append(f'<div class="signal-member-block"><h5>{label}</h5>'
                             f'<ul class="signal-member-list">{"".join(lines)}</ul></div>')
            content = "".join(parts)
        else:
            content = '<p>明细待下次更新：当前快照名单无效或有重复标的，暂不展示。</p>'
        # 2026-12-13 用户：按钮叫「共识价」，后面只写去重后的总数（空间/达到可重叠）。
        total = len(self._context._target_overlay_union({"space": space, "reached": reached}))
        return (f'<div class="signal-extra-row purple-extra">'
                f'<button type="button" class="signal-filter-toggle" data-kind="target_purple" '
                f'aria-pressed="false" aria-label="选择共识价叠加条件">共识价</button>'
                f'<details class="text-only target-purple"><summary>{total}</summary>'
                f'{content}</details></div>')


    def _policy_details(self, snapshot):
        """决议信息仅保留在页底折叠详情中，不生成常驻卡片或接入风险评分。"""
        if "reference_alerts" not in snapshot:
            return ""
        refs = snapshot.get("reference_alerts")
        refs = refs if isinstance(refs, dict) else {}
        policy = refs.get("policy")
        policy = policy if isinstance(policy, dict) else {}
        fed = policy.get("fed")
        fed = fed if isinstance(fed, dict) else {}
        assessment_time = self._context.policy_alerts.moment(refs.get("assessed_at"))
        decision = self._context.policy_alerts.fed_decision(fed, assessment_time)
        esc = lambda value: html_lib.escape(str(value))
        status = decision["status"]
        published = self._context.policy_alerts.moment(fed.get("date"))
        valid = status != "unavailable"
        action = fed.get("action")
        action = action if isinstance(action, str) else ""
        label = {"raise": "加息", "lower": "降息", "maintain": "维持不变", "keep": "维持不变"}.get(action, "待更新")
        bps = fed.get("change_bps")
        if valid and action in ("raise", "lower") and self._context.policy_alerts.valid_number(bps) and 0 < bps <= 1000:
            label += f" {bps:g} 个基点"
        message = f'{label} · {published.date().isoformat()}（美东公布日）' if valid else "尚未取得可核实的正式决议"
        if status == "pending":
            message += " · 新决议信息待更新，以上为上次已核实消息"
        details = f'<p>{esc(message)}</p>'
        if valid:
            details += f'<p>联邦基金目标利率区间：{fed["low"]:.2f}%–{fed["high"]:.2f}%。</p>'
        released = self._context.policy_alerts.moment(fed.get("released_at"))
        if valid and released:
            details += (f'<p>正式公布：{released.astimezone(self._context.policy_alerts.NY).strftime("%Y-%m-%d %H:%M %Z")}（美东）'
                        f'／{released.astimezone(self._context.TZ).strftime("%Y-%m-%d %H:%M")}（北京时间）。</p>')
        next_fed = self._context.policy_alerts.moment(fed.get("next_release"))
        if next_fed:
            details += (f'<p>下次计划决议：{next_fed.astimezone(self._context.policy_alerts.NY).strftime("%Y-%m-%d %H:%M %Z")}（美东）'
                        f'／{next_fed.astimezone(self._context.TZ).strftime("%Y-%m-%d %H:%M")}（北京时间）；以官方实际发布为准。</p>')
        if fed.get("fetch_error"):
            details += f'<p>最近查询未成功：{esc(fed["fetch_error"])}。旧消息保留日期，不冒充最新结果。</p>'
        if fed.get("schedule_error"):
            details += f'<p>日程待更新：{esc(fed["schedule_error"])}。最近已核实决议继续保留。</p>'
        if valid:
            details += (f'<p><a href="{esc(fed["url"])}" target="_blank" rel="noopener noreferrer">美联储官方决议声明</a></p>')
        details += (f'<p><a href="{self._context.policy_alerts.FED_URL}" target="_blank" rel="noopener noreferrer">美联储官方会议日历</a></p>')
        checked = self._context.policy_alerts.moment(fed.get("checked_at"))
        if checked:
            details += f'<p>最近查询：{checked.astimezone(self._context.TZ).strftime("%Y-%m-%d %H:%M")}（北京时间）。</p>'
        details += ('<p>抓取来源与缓存间隔见名词解释和抓取。'
                    '仅按例行会议日程更新，临时决议可能延迟发现。</p>')
        return (f'<details class="macro-help" data-status="{status}" id="policyAlertDetails">'
                '<summary>美联储利率决议 · 查看数据与来源</summary>' + details + '</details>')


    def _oil_reference_row(self, snapshot):
        """风险表中的WTI报价行；日变化与风险灯分开，不进入综合评分。"""
        if "reference_alerts" not in snapshot:
            return ""
        refs = snapshot.get("reference_alerts")
        refs = refs if isinstance(refs, dict) else {}
        oil = refs.get("oil")
        oil = oil if isinstance(oil, dict) else {}
        valid = self._context.policy_alerts.valid_number
        level = oil.get("level", "gray")
        names = {"red": "警惕", "yellow": "注意", "green": "未触发", "gray": "待更新"}
        price, day = oil.get("price"), oil.get("day")
        if (not isinstance(level, str) or level not in names or oil.get("fetch_error")
                or not valid(price) or price <= 0 or not self._context.policy_alerts.moment(oil.get("date"))
                or (level == "green" and (oil.get("incomplete")
                    or not all(valid(oil.get(key)) for key in ("day", "week", "month"))))):
            level = "gray"
        value = f'{price:.2f}<span class="unit">美元／桶</span>' if valid(price) else '—<span class="unit">美元／桶</span>'
        day_class = "oil-rise" if valid(day) and day > 0 else "oil-fall" if valid(day) and day < 0 else "dim"
        change = f'{day:+.2f}%' if valid(day) else "—"
        # 2026-10-30：指标格的「CLmain · 参考」「日线待更新」两行小字、状态格下面那句
        # 「原油数据待更新，暂不能判断成本压力。」全部删掉 —— 状态列只留灯名（「待更新」/「未触发」…）。
        # 灯名本身就是结论，那句话只是把灯名复述一遍，白白把这一行撑高一倍。
        return (f'<tr class="{level} oil-reference-row" id="oilAlert" data-level="{level}">'
                f'<td>WTI原油</td>'
                f'<td class="num">{value}</td><td class="num {day_class}">{change}<span class="unit">日涨跌</span></td>'
                f'<td><b class="oil-state">{names[level]}</b></td></tr>')


    def _page_notes(self, snapshot):
        """页底集中收纳说明；正文真源在 page_assets.NOTES_BODY，首页与设置页共用一份。"""
        return notes_body(self._context.S, self._context._rule_constants())



    def _position_symbols(self):
        """持仓标的符号（holdings.json 的 positions 键）。抓数时据此给持仓个股也算 20 日收益率。
    按 BASE 缓存成 frozenset：主表逐行都要判断「是不是持仓」，不能每行都读一次文件。"""
        base = self._context.BASE
        cached = _POSITION_SYMBOLS.get(base)
        if cached is None:
            try:
                import io as _io
                import json as _json
                with _io.open(os.path.join(base, "holdings.json"), encoding="utf-8") as stream:
                    h = _json.load(stream)
                cached = frozenset(str(s) for s in (h.get("positions") or {}).keys())
            except Exception:
                cached = frozenset()
            _POSITION_SYMBOLS[base] = cached
        return cached


    def _cost_seed_json(self, fetched=None):
        """页面里的持仓种子：成本价来自 holdings.json 的 cost（本来就公开）；
    数量 / 现金 / 固定收益来自 position-costs.seed.json（公开入库，构建环境也读得到；
    旧名 position-costs.local.json 仍兼容）。只是「第一次打开时的兜底值」——
    本机 localStorage 和云端 position-costs.json 都优先于它。"""
        import json as _json
        items, cash, cash_extra, fixed, fixed_cost = {}, 0, 0, 0, 0
        try:
            import io as _io
            with _io.open(os.path.join(self._context.BASE, "holdings.json"), encoding="utf-8") as stream:
                h = _json.load(stream)
            for sym, c in (h.get("positions") or {}).items():
                cost = (c or {}).get("cost")
                # 做T后的净成本可为零或负；只拒绝未知、布尔和非有限成本。
                if (isinstance(cost, (int, float)) and not isinstance(cost, bool)
                        and math.isfinite(cost)):
                    items[sym] = {"cost": cost, "qty": 0}
        except Exception as e:
            self._context.log(f"  ! 持仓成本种子读取失败：{e}")
        asof = ""
        p = os.path.join(self._context.BASE, "position-costs.seed.json")
        if not os.path.exists(p):
            p = os.path.join(self._context.BASE, "position-costs.local.json")
        if os.path.exists(p):
            try:
                import io as _io
                with _io.open(p, encoding="utf-8") as stream:
                    loc = _json.load(stream)
                asof = str(loc.get("asof") or "")[:10]
                for sym, q in (loc.get("positions") or {}).items():
                    if sym in items and isinstance(q, (int, float)) and q > 0:
                        items[sym]["qty"] = q
                c = loc.get("cash")
                cash = c if isinstance(c, (int, float)) else ((c or {}).get("cash") or 0)
                extra = loc.get("cash_extra", 0)
                if (isinstance(extra, (int, float)) and not isinstance(extra, bool)
                        and math.isfinite(extra) and 0 <= extra <= cash):
                    cash_extra = extra
                fi = loc.get("fixed_income") or {}
                fixed, fixed_cost = fi.get("market") or 0, fi.get("cost") or 0
            except Exception as e:
                self._context.log(f"  ! 持仓数量种子读取失败（只用成本价）：{e}")
        # 2026-11-19：仓位面板三项汇总（已实现 / 今年 / 清仓）与行业标签。
        # 只数「一年内」的口径按构建当年的北京时间年份取；累计已实现不随交易记录窗口裁剪重算。
        trade = {}
        try:
            import io as _io
            with _io.open(os.path.join(self._context.BASE, "trade-summary.json"), encoding="utf-8") as stream:
                t = _json.load(stream)
            sectors = {}
            try:
                with _io.open(os.path.join(self._context.BASE, "holdings.json"), encoding="utf-8") as stream:
                    hh = _json.load(stream)
                for sym, c in (hh.get("positions") or {}).items():
                    if isinstance(c, dict) and isinstance(c.get("sector"), str) and c["sector"]:
                        sectors[sym] = c["sector"]
            except Exception as e:
                self._context.log(f"  ! 行业标签读取失败：{e}")
            # 年份由页面按浏览器当下的北京时间年份取（跨年自动重新计数），这里只给完整年份表。
            # 交易记录页的最近 50 笔种子（trade-log.md 的表格行）：页面在第一次自动记账时把它当起点，
            # 之后的新成交往上叠加；云端读得到时以 data 分支的 trade-ledger.json 为准。
            records = []
            try:
                with _io.open(os.path.join(self._context.BASE, "trade-log.md"), encoding="utf-8") as stream:
                    for line in stream.read().splitlines()[2:]:
                        cells = [c.strip() for c in line.strip().strip("|").split("|")]
                        if line.startswith("| ") and len(cells) == 7:
                            records.append(cells)
            except Exception as e:
                self._context.log(f"  ! 交易记录种子读取失败：{e}")
            trade = {
                "total": t.get("realized_total", 0),
                "by_year": t.get("realized_by_year") or {},
                "cleared_by_year": t.get("cleared_by_year") or {},
                "sectors": sectors,
                "sector_groups": t.get("sector_groups") or [],
                "records": records[:50],
                # 清仓 / 新增弹窗的分组下拉：除「持仓」外的全部分组，顺序同 groups.json
                "groups": [[g["key"], g["label"]] for g in self._context.GROUPS if g["key"] != "positions"],
            }
        except Exception as e:
            self._context.log(f"  ! 交易汇总读取失败：{e}")
        # asof＝内置快照的日期（种子文件里的券商截图日期）：换设备取不到云端时页面要拿它说明数据来源
        return self._context.json_script({"asof": asof, "cash": cash, "cash_extra": cash_extra, "fixed": fixed,
                                          "fixed_cost": fixed_cost, "items": items, "trade": trade})


    def _cost_panel_assets(self, items=None):
        """仓位管理面板：CSS / JS 放在仓库根的 cost_panel.css / cost_panel.js 两个独立文件里，
    构建时内联进 index.html。文件缺失就跳过这块，页面其它部分照常生成。"""
        css = js = ""
        try:
            import io as _io
            import re as _re
            with _io.open(os.path.join(self._context.BASE, "cost_panel.css"), encoding="utf-8") as stream:
                css = stream.read()
            # 这个文件自带 <style>…</style>，但这里是插进页面已有的 <style> 里，必须剥掉标签，
            # 否则 HTML 里出现嵌套 <style>，浏览器会把后面的 </style> 当正文渲染出来
            css = _re.sub(r"</?style[^>]*>", "", css)
            with _io.open(os.path.join(self._context.BASE, "cost_panel.js"), encoding="utf-8") as stream:
                js = stream.read()
        except Exception as e:
            self._context.log(f"  ! 仓位面板资源缺失，跳过：{e}")
            return "", ""
        effective = self._context.json_script({**self._context.DEFAULT_SETTINGS, **self._context.S})
        rules_js = f"<script>window.__MM_RULES__={effective};</script>\n"
        return css, rules_js + js.replace("__MM_REAL__", self._context._cost_seed_json(items))


    def render(self, macro, items, watch_count, data_down=False, snapshot=None, dup_hidden=0):
        self._sector_cache = None   # 每次渲染重读 holdings.json
        original_levels = [item.get("level") for item in items]
        snapshot = self._context._sanitize_snapshot(snapshot or {})
        items = [self._context._sanitize_snapshot_fields(item) for item in items]
        overlays = self._context.target_overlay_members(items)
        union = self._context._target_overlay_union(overlays)
        snapshot["target_overlays"] = overlays
        snapshot["signal_counts"] = {**(snapshot.get("signal_counts") or {}),
            "target": {"label": dict(self._context.SIGNAL_KINDS)["target"], "red": 0, "yellow": 0, "purple": len(union)}}
        snapshot["signal_members"] = {**(snapshot.get("signal_members") or {}),
            "target": {"red": [], "yellow": [], "purple": union}}
        snapshot["summary"] = {**(snapshot.get("summary") or {}), "purple": len(union)}
        if original_levels != [item.get("level") for item in items]:
            snapshot["summary"].update({level: sum(d.get("level") == level for d in items)
                                        for level in ("red", "yellow", "green", "gray")})
        risk = self._context.market_risk_summary(macro, snapshot.get("target_trade_date"))
        rows_macro = self._context._macro_rows(macro, risk)

        items = self._context._dedupe_items(items)
        # 渲染副本从同行真实事件补齐财报名单的北京/另源文案，不扩展持久化快照契约。
        earnings = dict(snapshot.get("earnings") or {})
        earnings["data"] = {**(earnings.get("data") or {}),
                            **{self._context.normalize_symbol(d["symbol"]): d["earnings"]
                               for d in items if isinstance(d.get("earnings"), dict)}}
        snapshot["earnings"] = earnings
        pnl_available = any(d.get("group") == "position" for d in items)
        signal_card = self._context._signal_counts_card(snapshot, pnl_available=pnl_available)
        items_by_group = {g["item_group"]: [] for g in self._context.GROUPS}
        for item in items:
            if item.get("group") in items_by_group:
                items_by_group[item["group"]].append(item)
        # 板块 ETF 可能因去重落在持仓／重点关注里，按代码在全部条目里找，不限本组
        items_by_symbol = {self._context.normalize_symbol(d["symbol"]): d for d in items}
        # 2026-11-20 23:xx：其它分组两两并排（配对顺序见 GROUP_DUAL_PAIRS），
        # 仓位仍单卡＋长短持仓双卡；数据统计与排序口径不受页面摆位影响。
        group_cards = self._context._group_dual_rows(items_by_group, items_by_symbol, snapshot)

        # 来源与抓取间隔集中到独立名词／抓取区块；页脚只保留导航入口。
        risk_title = html_lib.escape(f"综合判断：{risk['label']} · 有效指标 {risk['valid_count']}/5")
        # 标题灯圈统计表内指标及参考行；参考行仍不参与综合风险评分或有效指标数。
        displayed_levels = re.findall(r'<tr class="(red|yellow)"', rows_macro)
        _lv_count = {lv: displayed_levels.count(lv) for lv in ("red", "yellow")}
        risk_lamps = "".join(
            f'<span class="stat-badge {lv}" aria-label="{name}灯 {n} 项">{n}</span>'
            for lv, name in (("red", "红"), ("yellow", "黄"))
            if (n := _lv_count[lv])
        )
        macro_stats = (risk_lamps
                       + f'<span class="market-risk-badge" id="marketRiskLight" data-level="{risk["level"]}" '
                       f'role="status" aria-label="{risk_title}">'
                       f'<i class="stat-dot {risk["level"]}" aria-hidden="true"></i>'
                       f'{html_lib.escape(risk["label"])}</span>')
        # 只把前端会读的字段内联进页面（见 slim_snapshot 的说明）：页面体积 −131KB，
        # 状态核验用到的 run_id / request_id / config_files / source_sha 全部保留。
        snapshot_json = self._context.json_script(slim_snapshot(snapshot))
        finished_iso = self._context.beijing_iso(snapshot.get("finished_at_bj") or snapshot.get("finished_at"))
        # 只到分钟：秒对看板没有意义，还把状态灯那一行撑长（2026-10-27）。
        finished_txt = finished_iso[:16].replace("T", " ") if finished_iso else "未记录"
        # 一行摘要升级为状态灯文案（首页第三排）
        init_light_phase, init_light = self._context._run_light(snapshot, finished_txt)
        # SSR 与状态脚本共享时间字号协议；首次加载不依赖异步状态请求补样式。
        init_light = re.sub(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}",
                            lambda m: '<span class="run-timestamp">' + m[0] + '</span>', init_light)
        # 第二排：数据时间 + 自动计划。冬夏令时只显示当日适用的那条（以当天美东是否夏令时为准）。
        ny_now = self._context.datetime.now(self._context.US_TZ)
        bj_auto = "夏令时次日 08:30" if ny_now.dst() != timedelta(0) else "冬令时次日 09:30"
        sub_line = f"数据时间 {self._context.market_data_time(snapshot)}"
        # 自动计划从头部第二排挪到页底返回顶部按钮下方；措辞与时点口径不变。
        autoplan_line = f"自动计划：美东周一至五 20:30（北京 {bj_auto}）"
        # 「在册：…」一整行按 2026-10-15 要求删除，不再在首页展示分组在册数与去重说明。

        cost_css, cost_js = self._context._cost_panel_assets(items)
        # 和客户端原有挂载条件一致；骨架先于统计/行情出现，不含仓位数据副本。
        cost_panel = COST_PANEL_HTML if cost_js and (signal_card or any(
            d.get("group") == "position" and d.get("price") for d in items)) else ""
        current_rules = self._context.rules_template(self._context.S, self._context._rule_constants())
        # 三块说明（预警规则／名词解释和抓取／综合判断与宏观细则）只在设置页展示；
        # 首页只留 inert 模板，供设置页按最近一次构建的原样内容读取，不另起一份措辞。
        notes_tpl = '<template id="notesTpl">' + self._context._page_notes(snapshot) + '</template>'
        # 离线/回放可把 BASE 指向仅含配置的数据目录；静态脚本仍来自实际源码目录。
        asset_base = self._context.BASE if os.path.isfile(os.path.join(self._context.BASE, "run-status.js")) else os.path.dirname(__file__)
        # 外链状态脚本不阻塞 HTML；仓位骨架已服务端输出，页尾 JS 只负责填值与绑定。
        run_js = self._context.script_asset(asset_base, "run-status.js", "async")

        return _strip_css_comments(f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="theme-color" content="#0f1115">
<link rel="icon" type="image/png" sizes="32x32" href="./icons/favicon-32.png?v=3">
<link rel="icon" type="image/png" sizes="192x192" href="./icons/icon-192.png?v=3">
<link rel="apple-touch-icon" href="./icons/apple-touch-icon-180.png?v=3">
<link rel="manifest" href="./manifest.webmanifest">
<title>NIX-Matrix</title>
<style>
{self._context.PAGE_CSS.removesuffix(self._context.RULES_CSS)}
{cost_css}
{self._context.RULES_CSS}
{TRACK_STYLE if 'tracking' in snapshot else ''}</style>
</head>
<body>{current_rules}<div class="wrap">
<div class="brandbar"><h1 class="brand">NIX-Matrix</h1></div>
<div class="sub"><span class="sub-text">{html_lib.escape(sub_line)}</span></div>

<div class="runbar">
  <button id="btnRunNow">运行</button>
  <button id="btnCheckStatus">状态</button>
  <button id="btnHardRefresh">刷新</button>
  <button type="button" class="cost-edit-btn" id="costEditBtn" aria-pressed="false" aria-label="就地编辑成本价与数量" disabled>编辑</button>
  <span class="sync-stack" id="syncStack"><span class="runlight rulelight" id="ruleLight" data-phase="busy"><i class="dot"></i><span id="ruleLightTxt">正在核验</span></span></span>
  <script>{self._context.HARD_REFRESH_JS}</script>
</div>
<div class="statusrow">
  <div class="runlight" id="runLight" data-phase="{init_light_phase}"><i class="dot"></i><span id="runLightTxt">{init_light}</span></div>
</div>
<div id="checkResult" class="check-result" role="status" hidden></div>

<div class="script-data" hidden><script id="snapshotData" type="application/json">{snapshot_json}</script></div>

{('<div class="warn">本轮标的均未取得可用报价；可能是接口故障、异常行情或抓取时间预算不足，请查看个股原因。宏观数据另行展示。</div>' if data_down else "")}

{cost_panel}
<div class="dual-row" id="dualRow">
<details class="card group-card day-pnl-card cost-manage" id="dayPnlCard">
<summary class="grp dp-head"><span class="grp-name">当日</span><span class="dp-nums"><b class="dp-amt">—</b><b class="dp-pct">—</b></span></summary>
</details>
<details class="card group-card macro-card" id="macroCard" data-risk-level="{risk['level']}">
<summary class="grp"><span class="grp-name">风险</span><span class="group-stats">{macro_stats}</span></summary>
</details>
<div class="dual-body macro-scope" data-owner="" hidden>
<ul class="cost-contrib" data-owner="day" hidden></ul>
<p class="macro-help" id="marketRiskReason" data-owner="macro" hidden>{html_lib.escape(risk['text'])} · 有效指标 {risk['valid_count']}/5</p>
<table data-owner="macro" hidden>
<tr class="gray mh"><td style="color:var(--dim)">指标</td><td class="num" style="color:var(--dim)">当前</td><td class="num" style="color:var(--dim)">变化</td><td style="color:var(--dim)">状态</td></tr>
{rows_macro}
{self._context._oil_reference_row(snapshot)}
</table>
</div></div>

{signal_card}
{group_cards}

<div class="acts">
<button type="button" id="btnCopyText">复制文案</button>
<a class="board-return" id="btnReturnBoard" href="#">返回顶部</a>
<a class="btnlink" href="./edit.html">设置</a>
</div>
<div class="autoplan">{autoplan_line}</div>
{notes_tpl}
{run_js}
<script>window.MM_SETTINGS={{"signal_single_open":{int(self._context.S.get("signal_single_open", 1))},"group_single_open":{int(self._context.S.get("group_single_open", 0))}}};</script>
<script>{self._context.PAGE_INTERACTION_JS}</script>
<script>{COPY_TEXT_JS}</script>
{('<script>'+TRACK_JS+'</script>') if 'tracking' in snapshot else ''}
{cost_js}
</div></body></html>""")
