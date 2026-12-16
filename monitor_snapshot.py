# -*- coding: utf-8 -*-
"""快照投影，不联网或写文件；构造只保存运行依赖，context 仅兼容旧入口，不增加状态。"""
import math
import os
import re

from monitor_rules import day_change_amount, drawdown_alert


_TRACK_NAMES = {'chg':'涨跌幅', 'vol_ratio':'量比', 'boll_rsi':'布林+RSI', 'boll':'布林',
                'rsi':'RSI', 'ma':'均线', 'ma_dev':'均线偏离', 'low52':'52低位'}


def _track_rows(snapshot, limits):
    rows = {}
    for kind, name in _TRACK_NAMES.items():
        levels = snapshot.get('signal_members', {}).get(kind, {})
        if kind == 'ma':
            continue
        if kind == 'ma_dev' and not levels:
            levels = {'info': (snapshot.get('ma_deviation') or {}).get('members', [])}
        elif kind in ('boll','rsi','boll_rsi'):
            # 白灯与个股总灯色独立，波动距离不参与条件变动判定。
            for r in snapshot.get('text_only') or []:
                if r.get('kind') != kind or not r.get('symbol'):
                    continue
                rail, side = r.get('side') or '', r.get('rsi_side') or ''
                shape = ('▼' if side == '超卖' else '▲') if side else r.get('shape','')
                fact = ' · '.join(filter(None, [rail, f"RSI {r.get('rsi_n')}条 {side}" if side else '']))
                rows[r['symbol']+'|tech'] = [kind,'gray',shape,fact,r.get('detail') or fact,1]
        for level, members in levels.items():
            if level not in ('red','yellow','gray','info'):
                continue
            for m in members:
                sym = m['symbol']
                shapes = m.get('indicators') or [{}]
                shape = shapes[0].get('shape', '')
                title = m.get('rsi_hits') or m.get('boll_state') or m.get('metric') or name
                fact = ''
                if kind == 'boll_rsi':
                    direction = m.get('direction') or ''
                    title = direction[:2] + ' · RSI '+str(m.get('boll_rsi_hits') or 0)+'条 '+direction[2:].strip('（）')
                    shape = '▼' if '下轨' in direction else '▲'
                if kind in ('boll_rsi','rsi','boll'):
                    fact = title
                    if '超卖' in title or '超买' in title:
                        shape = '▼' if '超卖' in title else '▲'
                if kind == 'ma':
                    fact = '、'.join(x.get('label','').split('，')[0] for x in shapes)
                    title = fact+' '+str(m.get('ma_distance',''))
                if kind == 'ma_dev':
                    title = '偏离 '+str(m['dev'])
                    shape = '▼' if str(m['dev']).startswith('-') else '▲'
                if kind == 'low52':
                    title = '52周低位 · 低点 '+str(m.get('low52_price',''))
                if kind == 'vol_ratio':
                    shape = ''  # 股价涨跌不是成交量触发方向
                    title = re.sub(r'（截至 \d{1,2}:\d{2} ET）$', '', title)
                limit = limits.get(sym, {}).get(kind, '')
                if limit:
                    title += ' · '+limit
                family = 'tech' if kind in ('boll_rsi','rsi','boll') else kind
                rows[sym+'|'+family] = [kind,level,shape,fact,title,1]
    return rows


def _track_transition(before, after):
    kind, level, direction, fact = after[:4]
    old_kind, old_level, old_direction, old_fact = before[:4]
    opposite = {direction, old_direction} in ({'▲', '▼'}, {'↑', '↓'})
    if kind == 'ma':
        # 触带时的上下位置不是穿越事件；跨日只比较两次明确穿越。
        def cross(text):
            return 1 if '上穿' in text else -1 if '跌破' in text else 0
        old, new = cross(old_fact), cross(fact)
        if old * new == -1:
            return '反转'
        changed = (new != 0 and old != new) or opposite
    elif kind in ('boll', 'rsi', 'boll_rsi'):
        # 只比较共有的方向维度，不把布林轨道和 RSI 超买超卖互相比。
        def tech(row):
            text = row[3] + ' ' + row[4]
            rail = 1 if '上轨' in text else -1 if '下轨' in text else 0
            side = 1 if '超买' in text else -1 if '超卖' in text else 0
            hits = re.search(r'RSI\s*(\d+)条', text)
            return rail, side, int(hits[1]) if hits else 0
        a, b = tech(before), tech(after)
        if a[0]*b[0] == -1 or a[1]*b[1] == -1:
            return '反转'
        if old_kind != kind and opposite and not (a[0]*b[0] or a[1]*b[1]):
            return '反转'
        changed = old_kind != kind or a != b
        if kind == 'boll':
            # 同轨突破后回到逼近不重复提醒；反向越轨才重置。
            crossed = lambda row: bool(re.search('突破|跌破', row[4]))
            changed |= crossed(after) and not crossed(before)
    else:
        if kind in ('chg','ma_dev') and opposite:
            return '反转'
        changed = False
    if old_level != level:
        ranks = {'red':3,'yellow':2,'gray':1,'info':0}
        return '升级' if ranks[level] > ranks[old_level] else '降级'
    return '变动' if changed else '持续'


def _parts(row):
    if not row:
        return set()
    return {'boll','rsi'} if row[0]=='boll_rsi' else {row[0]}


def _reading(kind, signal, d):
    down = signal[2] in ('▼','↓')
    if kind == 'boll':
        band = d.get('boll_dn' if down else 'boll_up')
        price = d.get('track_touch',(None,None))[int(down)]
        if band and price:
            gap = (price-band)/band*100*(1 if down else -1)
            return ('下轨▼ ' if down else '上轨▲ ')+(f'{gap:.2f}%' if gap>=0 else f'越轨 {-gap:.2f}%')
    if kind == 'rsi' and d.get('rsi') and all(v is not None for v in d['rsi'].values()):
        hits = d.get('track_hits',(None,None))[int(down)]
        if hits is not None:
            return ('超卖' if down else '超买')+str(hits)+'条'
    if kind == 'chg' and d.get('chg') is not None:
        return f"{d['chg']:+.2f}%"
    if kind == 'vol_ratio':
        ratio = d.get('rt_vol_ratio') or d.get('vol_ratio')
        if ratio is not None:
            return f'{ratio:.1f}×'
    if kind == 'ma_dev':
        return d.get('ma_dev_pct') or ''
    return ''


def _part_text(kind, row):
    if row[0] == kind:
        return row[4]
    match = re.search(r'RSI\s*\d+条[^·]*',row[4])
    if kind == 'rsi':
        return match[0].strip() if match else 'RSI'
    return row[4].split('·')[0].strip()


def indicator_gaps(d, day):
    """技术组合共用一个状态，任一输入缺失则不推断组合转换。"""
    def finite(x):
        return type(x) in (int,float) and math.isfinite(x)
    def positive(x):
        return finite(x) and x>0
    gaps=[]
    rsi=d.get('rsi') or {}
    touches=d.get('track_touch') or ()
    if (len(rsi)!=3 or not all(finite(v) and 0<=v<=100 for v in rsi.values())
            or len(touches)!=2 or not all(map(positive,touches)) or touches[0]<touches[1]
            or not positive(d.get('boll_dn')) or not positive(d.get('boll_up')) or d['boll_up']<=d['boll_dn']):
        gaps.append('tech')
    if not finite(d.get('ma_gap')) or not positive(d.get('ma_dev_threshold')):
        gaps.append('ma_dev')
    if not positive(d.get('low52')) or not finite(d.get('dist_low')) or d['dist_low'] < -1e-8:
        gaps.append('low52')
    if not finite(d.get('chg')):
        gaps.append('chg')
    if not (positive(d.get('rt_vol_ratio')) or (positive(d.get('vol_ratio')) and d.get('vol_ratio_date')==day)):
        gaps.append('vol_ratio')
    return gaps


def _high52_gap_text(d):
    """与52周价格条右端第二排同口径：以本轮价为基数，到高点的变化幅度。"""
    g = (d['range52']['high'] / d['price'] - 1) * 100
    return '0.0%' if abs(g) < 0.05 else f'{g:+.1f}%'


def track_signals(snapshot, previous, valid, limits=None, details=None):
    """最近两次收盘分开保存；同日重算和盘中预览均从前交易日出发。"""
    from market_sessions import previous_session
    date = snapshot['target_trade_date']
    prior = previous_session(date)
    history = dict(previous.get('track_closes') or {})
    if not history and previous.get('mode') == 'closed' and previous.get('target_trade_date') == prior and (previous.get('data_lag') or {}).get('fresh'):
        # 旧版无逐股覆盖记录，只比较确实有过信号的标的，不猜新增。
        history[prior] = {'rows':_track_rows(previous, {}), 'valid':[]}
    if previous.get('mode') == 'closed' and previous.get('target_trade_date') == prior and prior in history and not history[prior].get('verified'):
        # 旧版收盘追踪漏存了白灯；只用同日原始名单补齐，不覆盖已有的连续天数。
        saved = dict(history[prior].get('rows', {}))
        for key, record in _track_rows(previous, {}).items():
            if record[1] == 'gray':
                saved.setdefault(key, record)
        history[prior] = {**history[prior], 'rows': saved}
    base = history.get(prior, {})
    old, known = base.get('rows', {}), set(base.get('valid', []))
    valid = set(valid)
    # 旧版只留命中名单。仅在完整收盘、同一配置、覆盖全部标的时补有效集。
    if base and not known:
        summary = previous.get('summary') or {}
        config = previous.get('config_files')
        if (previous.get('mode') == 'closed' and previous.get('target_trade_date') == prior
                and config and config == snapshot.get('config_files')
                and (previous.get('data_lag') or {}).get('fresh')
                and summary.get('today_prices') == summary.get('total') == len(valid)
                and not any(summary.get(k) for k in ('missing_symbols','stale_symbols','unsupported_symbols'))):
            known = valid.copy()
            history[prior] = {**base, 'valid': sorted(known)}
        elif prior == '2026-12-14':
            # 首次盘中迁移：只认可已核对的 e9fa286 名单与收盘记录，不推断缺失的白灯。
            import hashlib, json
            if (hashlib.sha256('\n'.join(sorted(valid)).encode()).hexdigest() == 'b0699eb7fe9147b6c0422b874a23e9b39f390f22c34877960a9d9501c804b9bf'
                    and hashlib.sha256(json.dumps(old, sort_keys=True).encode()).hexdigest() == '79005d0a12230be657a5b267c9ffec1f5cff6e62564d32cdceda203dd32d29ac'):
                known = valid.copy()
                history[prior] = {**base, 'valid': sorted(known), 'missing_white': True}
    now = _track_rows(snapshot, limits or {})
    events, components = {}, {}
    gaps = {s:indicator_gaps(d,date) for s,d in (details or {}).items() if 'track_limits' in d and s in valid}
    for key in sorted(old.keys() | now.keys()):
        sym = key.split('|')[0]
        before, after = old.get(key), now.get(key)
        if key.endswith('|ma') or key.endswith('|low52'):
            # 高/低/撤只是信息栏，不产生持续／变化／新增／解除状态。
            continue
        family=key.split('|')[-1]
        if family in gaps.get(sym,()):
            now.pop(key,None)
            continue
        if family in base.get('gaps',{}).get(sym,()):
            continue  # 缺口后的第一日只建立新基线，不假报新增
        if key.endswith('|ma_dev') and before and before[1]=='info':
            # 旧版仅作提示，不产生正式预警解除；未再命中时无事件。
            if not after:
                continue
            before = None
        if key.endswith('|ma_dev') and details is not None and not (details.get(sym) or {}).get('ma_dev_pct'):
            now.pop(key,None)
            continue
        if sym not in valid:
            now.pop(key, None)
            continue
        detail = (details or {}).get(sym,{})
        if key.endswith('|tech'):
            prior_parts = base.get('components',{}).get(sym,{})
            for part in sorted(_parts(after)):
                same = part in _parts(before) and before[2] == after[2]
                age = prior_parts.get(part,[0])[0]+1 if same else 1
                components.setdefault(sym,{})[part] = [age,_reading(part,after,detail) or _part_text(part,after)]
            for part in sorted(_parts(before)-_parts(after)):
                age,text = prior_parts.get(part,[1,_part_text(part,before)])
                value = _reading(part,before,detail)
                if details is not None and not value:
                    continue
                events.setdefault(sym,{})[part] = ['解除',age,before[1],'',text,value,before[0]]
            if not after:
                continue
        if not before and (sym not in known or (key.endswith('|tech') and history.get(prior, {}).get('missing_white'))):
            continue
        if not after:
            if before[0] in ('chg','vol_ratio'):
                continue
            state = '解除'
        elif not before:
            state = '新增'
        else:
            state = _track_transition(before, after)
            if state not in ('反转','升级','降级'):
                after[5] = before[5]+1
        item = after or before
        events.setdefault(sym, {})[item[0]] = [state,item[5],before[1] if before else '',after[1] if after else '',before[4] if before else '未触发',after[4] if after else _reading(item[0],before,detail)]
    targets, revisions = {}, {}
    baseline = base.get('targets',{})
    for sym,d in (details or {}).items():
        if sym not in valid or 'target' not in d:
            continue
        target = d.get('target') or {}
        if target.get('failed') or target.get('suspect'):
            continue
        price = target.get('price')
        if price is None and not target:
            targets[sym] = None
            continue
        if not isinstance(price,(int,float)) or isinstance(price,bool) or not math.isfinite(price) or price<=0:
            continue
        targets[sym] = f'{price:.2f}'
        if sym in baseline and baseline[sym]!=targets[sym]:
            revisions[sym] = [baseline[sym],targets[sym],target.get('kind')]
    snapshot['target_changes'] = revisions
    snapshot['target_display'] = {}
    for sym in revisions:
        d=details[sym]
        t=d['target']
        space=t.get('space')
        if type(space) in (int,float) and math.isfinite(space):
            snapshot['target_display'][sym]=[d.get('track_group',''),f'{space:+.1f}%',t.get('band')=='high',base.get('sources',{}).get(sym)]
    if snapshot['mode'] == 'closed':
        history[date] = {'rows':now,'valid':sorted(valid),'components':components,'targets':targets,
                         'sources':{s:(details[s].get('target') or {}).get('kind') for s in targets},
                         'gaps':gaps}
    snapshot['track_closes'] = {k:history[k] for k in (prior,date) if k in history}
    snapshot['tracking'] = events
    snapshot['track_age_version'] = 3

# 各类信号的统计名称（status.json 的 signal_counts 用）；顺序即展示顺序
SIGNAL_KINDS = (
    ("chg", "涨跌幅"), ("vol_ratio", "量比"),
    ("rsi", "RSI"), ("boll", "布林"), ("boll_rsi", "布林+RSI"),
    ("ma", "均线"), ("low52", "52周低位"), ("target", "共识价"),
)


_TEXT_RSI_RE = re.compile(r"^RSI [123]条\s*[↑↓]?(超买|超卖)")


_TEXT_BOLL_PREFIX = ("逼近布林", "触及布林", "跌破布林", "突破布林", "盘中突破布林")


# 仅用于读入历史缓存时丢弃退役信号；不再注册分类、计数或生成新信号。
# 振幅条件 2026-11-12 整体删除：旧快照里的 amp 字段/标记/名单/文字读入时一并清掉。
_RETIRED_PRICE_SIGNALS = frozenset({"add_price", "reduce_price", "cost_loss", "amp"})
_RETIRED_PRICE_TEXT = re.compile(r"^(?:(?:已跌破|距)加仓价|(?:已涨到|距)减仓价|成本浮亏|振幅 )")


_RETIRED_SNAPSHOT_KEYS = _RETIRED_PRICE_SIGNALS | frozenset({
    "fund", "fundamental", "fund_cache_note", "fund_hits", "fund_period",
    "fund_enable", "fund_rev_red", "fund_rev_yellow", "fund_om_drop", "fund_gm_drop",
    "fund_de_rise", "fund_cr_drop", "fund_roe_drop", "fund_pm_abnormal", "fund_report_grace_days",
    "target_anomaly_pct", "amp_yellow", "amp_red",
})


def _day_change_amount(d):
    """统计里跟在涨跌幅后面的当日涨跌金额；前面用一个 en 空格 U+2002 分隔（渲染端据此给金额上涨跌色）；缺价/昨收就不写。"""
    text = day_change_amount(d.get("price"), d.get("prev_close"))
    return f"\u2002{text}" if text else ""


def _member_metric(d, kind):
    """仅把本轮已触发信号的数值带入成员明细；旧快照缺值时不回查行情。"""
    if kind not in ("chg", "vol_ratio"):
        return ""
    if kind == "vol_ratio" and d.get("vol_ratio_intraday"):
        value = d.get("rt_vol_ratio")
        if (not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value)
                or value < 0):
            return ""
        moment = d.get("rt_vol_time")
        moment_text = (f"（截至 {moment} ET）" if isinstance(moment, str)
                       and re.fullmatch(r"\d{2}:\d{2}", moment) else "")
        return f"盘中量比 {value:.1f}×{moment_text}"
    value = d.get({"chg": "chg", "vol_ratio": "vol_ratio"}[kind])
    if (not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value)
            or (kind != "chg" and value < 0)):
        return ""
    if kind == "chg":
        return f"涨跌幅 {value:+.2f}%" + _day_change_amount(d)
    # 2026-11-15 用户「量比描述不需要标日期」：页面顶栏已经写了「数据时间 YYYY-MM-DD」，
    # 清单里不再逐条重复；日期与目标交易日对不上时生成端已按缺值拦掉，不会走到这里。
    # σ 不出现在页面上：判灯照常用 z，展示只留倍数。
    return f"量比 {value:.1f}×"


def _signal_texts(value):
    return [text for text in value if isinstance(text, str)] if isinstance(value, (list, tuple)) else []


def _signal_marks(value):
    return [mark for mark in value if isinstance(mark, (list, tuple)) and len(mark) == 2
            and all(isinstance(part, str) for part in mark)] if isinstance(value, (list, tuple)) else []


class SnapshotBuilder:
    def __init__(self, context):
        self._context = context

    def _valid_stat_price(self, d):
        # 缺字段的旧成员接口没有行情，显式提供行情时必须与分析入口采用同一数值校验。
        return "price" not in d or self._context._pos_num(d.get("price")) is not None

    def _saved_technical_facts(self, d):
        """只解释可核验的旧事实；单条坏数据不得中断构建或被猜成技术灰。"""
        if (d.get("technical_pending") or not isinstance(d.get("group"), str)
                or not d["group"].strip()):
            return None
        signals = d.get("signals")
        if signals is None:
            signals = []
        if not isinstance(signals, (list, tuple)) or any(not isinstance(text, str) for text in signals):
            return None
        marks = d.get("signal_marks")
        if marks is None:
            marks = []
        if not isinstance(marks, (list, tuple)) or len(_signal_marks(marks)) != len(marks):
            return None
        texts = _signal_texts(signals)
        selected = d.get("boll_alert_text")
        if selected:
            if not isinstance(selected, str) or selected not in texts or not selected.startswith(self._context._TEXT_BOLL_PREFIX):
                return None
        else:
            selected = next((text for text in texts if text.startswith(self._context._TEXT_BOLL_PREFIX)), "")
        side = "上轨" if "上轨" in selected else "下轨" if "下轨" in selected else None
        if selected and (side is None or "上轨" in selected and "下轨" in selected):
            return None
        hits = {"超买": 0, "超卖": 0}
        for text in texts:
            if not text.startswith("RSI"):
                continue
            if not self._context._TEXT_RSI_RE.match(text):
                return None
            for match in re.finditer(r"(\d+)条\s*[↑↓]?(超买|超卖)", text):
                hits[match[2]] = max(hits[match[2]], int(match[1]))
        try:
            return self._context.classify_technical_facts(d.get("group"), hits["超买"], hits["超卖"], side)
        except (ValueError, TypeError):
            return None

    def _apply_target(self, d):
        """在副本中迁移旧条目；只用真实目标与行情重算，不相信旧紫计数或异常灯。"""
        out = dict(d)
        marks = list(_signal_marks(d.get("signal_marks")))
        target = d.get("target")
        if isinstance(target, dict) and self._context._target_stock(d):
            if not all(key in target for key in ("band", "space_hit", "space_detail", "reached_detail")):
                prev = self._context._pos_num(d.get("prev_close")) or self._context._pos_num(d.get("prev"))
                chg = d.get("chg")
                if (prev is None and self._context._pos_num(d.get("price")) is not None
                        and type(chg) in (int, float) and math.isfinite(chg) and chg > -100):
                    prev = d["price"] / (1 + chg / 100)
                target = self._context.evaluate_target(d.get("price"), prev, target, d.get("group"), self._context.S["target_gap_pct"])
            else:
                target = {key: value for key, value in target.items() if key != "anomaly"}
                if target.get("failed") or self._context._pos_num(d.get("price")) is None:
                    target = self._context.evaluate_target(d.get("price"), None, target, d.get("group"), self._context.S["target_gap_pct"])
                elif d.get("group") not in self._context.CONSENSUS_GROUPS:
                    target.update(hit=False, reached_detail="")
        else:
            target = None
        out["target"] = target
        out["purple"] = self._context._target_stock(out) and self._context.target_display_state(target) in ("reached", "high", "space")
        out["signal_marks"] = [mark for mark in marks if mark[0] != "target"]
        if (any(kind == "target" and level in ("red", "yellow") for kind, level in marks)
                or isinstance(d.get("target"), dict) and d["target"].get("anomaly")):
            remaining = {level for _, level in out["signal_marks"]}
            if self._context._pos_num(d.get("price")) is None:
                out["level"] = "gray"
            elif remaining & {"red", "yellow"}:
                out["level"] = "red" if "red" in remaining else "yellow"
            elif not out.get("technical_pending"):
                out["level"] = "green"
        out["signals"] = [text for text in _signal_texts(d.get("signals"))
                          if not self._context._consensus_description(text, d.get("target") or {})
                          and not (not d.get("target") and any(kind == "target" for kind, _ in marks)
                                   and text == "目标价疑似数据异常")]
        if out["purple"]:
            for field in ("reached_detail", "space_detail"):
                if target.get(field) and target[field] not in out["signals"]:
                    out["signals"].append(target[field])
            out["signal_marks"].append(("target", "purple"))
        return out


    def target_overlay_members(self, items):
        """空间与达到分别去重，沿用首页身份优先级；两段允许同一身份重叠。"""
        priority = {g["item_group"]: i for i, g in enumerate(self._context.GROUPS)}
        seen = set(self._context.RISK_IDENTITIES)
        out = {"space": [], "reached": []}
        for item in sorted(items, key=lambda d: priority.get(str(d.get("group") or ""), len(self._context.GROUPS))):
            symbol = self._context.normalize_symbol(item.get("symbol"))
            identity = self._context.instrument_identity(symbol)
            if identity in seen:
                continue
            seen.add(identity)
            d = self._context._apply_target(item)
            if not self._context._target_active(d):
                continue
            target = d["target"]
            record = {"symbol": symbol, "note": d.get("note") or "", "group": d.get("group") or "",
                      "hold": str(d.get("hold") or ""), "level": d.get("level") or "",
                      "space": target["space"], "band": target["band"], "price": target["price"],
                      "kind": target.get("kind") or ""}
            if target.get("space_hit"):
                out["space"].append({**record, "detail": target["space_detail"]})
            if target.get("hit") and d.get("group") in self._context.CONSENSUS_GROUPS:
                out["reached"].append({**record, "detail": target["reached_detail"]})
        return out


    def _target_overlay_union(self, overlays):
        """旧紫成员接口使用两段的身份并集，并保留重叠标的的两条具体说明。"""
        members = {}
        for section in ("space", "reached"):
            for record in overlays.get(section) or []:
                identity = self._context.instrument_identity(record["symbol"])
                if identity not in members:
                    members[identity] = dict(record)
                elif record.get("detail"):
                    members[identity]["detail"] += " / " + record["detail"]
        return list(members.values())


    def purple_counts(self, items):
        return len(self._context._target_overlay_union(self._context.target_overlay_members(items)))


    def signal_counts(self, items):
        """各类信号的触发数量，写进 status.json，方便看「黄灯到底是被哪条规则点亮的」。
    red / yellow：这一类信号以红 / 黄级别触发的标的数；purple：目标价提示数。
    只出文字不报灯的标的（灰灯）不在这里统计，单独走 text_only_members()。"""
        members = self._context.signal_count_members(items)
        return {kind: {"label": label, **{level: len(members[kind][level])
                                        for level in ("red", "yellow", "purple")}}
                for kind, label in self._context.SIGNAL_KINDS}


    def _text_only_kind(self, signals):
        """技术灰归因：单独 RSI 至少两条才归 rsi；只有布林文字归 boll；
    两者都有归 boll_rsi（含单条 RSI），不重复归入单独指标。"""
        texts = _signal_texts(signals)
        has_rsi = any(self._context._TEXT_RSI_RE.match(t) for t in texts)
        has_boll = any(t.startswith(self._context._TEXT_BOLL_PREFIX) for t in texts)
        if has_rsi and has_boll:
            return "boll_rsi"
        # 2026-12-05：持仓单条 RSI 由「仅文字」改白灯；其它分组仍由判灯挡回绿，不会多算灰。
        if has_rsi and any(re.match(r"^RSI [123]条\s*[↑↓]?(超买|超卖)", t) for t in texts):
            return "rsi"
        if has_boll:
            return "boll"
        return ""


    def _text_only_shape(self, signals):
        """灰灯名单里的方向：优先看布林轨道，没有布林文字才看 RSI 的买卖方向。"""
        texts = _signal_texts(signals)
        boll = next((t for t in texts if t.startswith(self._context._TEXT_BOLL_PREFIX)), "")
        if boll:
            return "▲" if "上轨" in boll else "▼"
        rsi = next((self._context._TEXT_RSI_RE.match(t) for t in texts if self._context._TEXT_RSI_RE.match(t)), None)
        return ("▲" if rsi.group(1) == "超买" else "▼") if rsi else ""


    def text_only_members(self, items):
        """技术灰与同股其它指标红黄并存；技术组合与单独指标互斥。
    主表最高灯级不变；重复身份沿用首页分类优先级，只处理优先条目。"""
        priority = {g["item_group"]: i for i, g in enumerate(self._context.GROUPS)}
        seen = set(self._context.RISK_IDENTITIES)
        out = []
        for d in sorted(items, key=lambda item: priority.get(str(item.get("group") or ""), len(self._context.GROUPS))):
            symbol = self._context.normalize_symbol(d.get("symbol"))
            identity = self._context.instrument_identity(symbol)
            if identity in seen:
                continue
            seen.add(identity)
            if d.get("level") == "gray" or d.get("reference_only") or not self._valid_stat_price(d):
                continue
            kind = self._context._text_only_kind(d.get("signals"))
            technical_marks = {k for k, level in _signal_marks(d.get("signal_marks"))
                               if k in ("boll", "rsi", "boll_rsi") and level in ("red", "yellow")}
            # 同一组技术事实已有红黄就不能再计灰；涨跌幅/均线等不影响技术灰资格。
            if not kind or technical_marks:
                continue
            texts = _signal_texts(d.get("signals"))
            selected = d.get("boll_alert_text")
            if isinstance(selected, str) and selected in texts and selected.startswith(self._context._TEXT_BOLL_PREFIX):
                texts = [selected] + [text for text in texts if text != selected]
            # 只留主句：括号里的「盘中触及 / 连续第几日贴近」太长，占满一行反而不好看。
            # 组合被挡下的（boll_rsi）优先说轨道，因为那才是被规则拦下的原因。
            pool = [t for t in texts if t.startswith(self._context._TEXT_BOLL_PREFIX)]
            if kind != "boll_rsi":
                pool = [t for t in texts
                        if self._context._TEXT_RSI_RE.match(t) or t.startswith(self._context._TEXT_BOLL_PREFIX)]
            detail = re.split(r"（", pool[0])[0].strip() if pool else ""
            rsi_texts = [t for t in texts if self._context._TEXT_RSI_RE.match(t)]
            rsi_main = " / ".join(dict.fromkeys(re.split(r"（", t)[0].strip() for t in rsi_texts))
            if kind == "boll_rsi" and rsi_main:
                detail = f"{detail} · {rsi_main}" if detail else rsi_main
            elif kind == "rsi":
                detail = rsi_main
            boll_text = next((t for t in texts if t.startswith(self._context._TEXT_BOLL_PREFIX)), "")
            # 灰统计只接受共享分类器确认的技术灰，不再把“有技术文字且无红黄”当灰。
            # 兼容旧快照时从已保存的事实读条数；双轨仍用已选轨，不借另一轨补灯。
            facts = self._saved_technical_facts(d)
            if not facts or facts["level"] != "gray" or facts["kind"] != kind:
                continue
            rsi_match = max((self._context._TEXT_RSI_RE.match(t) for t in rsi_texts),
                            key=lambda match: int(match.group(0)[4]), default=None)
            out.append({"symbol": symbol, "kind": kind, "shape": self._context._text_only_shape(texts),
                        "side": ("上轨" if "上轨" in boll_text else "下轨") if boll_text else "",
                        "rsi_n": int(rsi_match.group(0)[4]) if rsi_match else 0,
                        "rsi_side": rsi_match.group(1) if rsi_match else "",
                        "detail": detail, "group": d.get("group") or "",
                        "level": d.get("level") if d.get("level") in ("red", "yellow", "green") else "green",
                        "hold": str(d.get("hold") or ""),
                        "note": str(d.get("note") or "")})
        return out


    def _ma_display_text(self, text, settings=None):
        """均线展示投影：只留一条 200 日长均线，显示统一写「长均线」，不改原始信号或计算。"""
        config = settings if isinstance(settings, dict) else self._context.S
        if " / " in str(text):
            return " / ".join(self._context._ma_display_text(part, config) for part in str(text).split(" / "))
        def name(match):
            period = int(match[1])
            short_p, long_p = config.get("ma_short"), config.get("ma_long")
            # 正式口径：短均线关闭、只剩一条长均线 → 组名写「长均线」；
            # 自定义周期／双均线的旧数据仍按周期数字命名，避免名实不符。
            if not short_p and long_p == 200 and period == 200:
                return "长均线"
            known = period in (short_p, long_p)
            return f"{period}均线" if known else f"{period}均线（归属待确认）"
        output = re.sub(r"(\d+)日(?:弱)?均线", name, str(text))
        output = re.sub(r"日内触及(\d+均线)", r"触及\1", output)
        named = set(re.findall(r"(\d+均线)", output))
        if len(named) == 1:
            label = next(iter(named))
            output = output.replace("现价在均线", "现价在" + label).replace("现价与均线", "现价与" + label)
        return output


    def _ma_row_texts(self, texts, settings=None):
        """主表个股描述：与统计分框同一套名字，统一写「长均线」（固定 200 日）。

        进长均线带／跳空上穿长均线／上穿长均线／跌破长均线／与长均线相等／偏离长均线，在上方（下方）+x.x%。
        只投影显示文字，不改判灯、原始 signals/marks、统计事实。"""
        src = [t for t in texts or [] if isinstance(t, str) and t]
        config = settings if isinstance(settings, dict) else self._context.S
        short, long = config.get("ma_short"), config.get("ma_long")
        long_only = long is not None and long != short
        short_only = bool(short) and short != long

        def info(t):
            m = re.match(r"^(上穿|跌破)(\d+)日(?:弱)?均线$", t)
            if m:
                return "cross", int(m[2]), m[1]
            m = re.match(r"^(?:日内触及|现价贴近)(\d+)日(?:弱)?均线", t)
            if m:
                return "band", int(m[1]), ""
            m = re.match(r"^偏离(\d+)日(?:弱)?均线\s*([+-]\d+(?:\.\d+)?)%", t)
            if m:
                return "dev", int(m[1]), float(m[2])
            return "", None, ""

        infos = [info(t) for t in src]
        has_band = {p for k, p, _ in infos if k == "band"}
        out = []
        for t, (k, period, val) in zip(src, infos):
            is_long = k and long_only and period == long
            is_short = k and short_only and period == short
            if not (is_long or is_short):
                out.append(self._ma_display_text(t, config).replace(" / ", "，"))
                continue
            name = "长均线" if not short and long == 200 and period == 200 else f"{period}均线"
            if k == "band":
                # 分组名带方向，个股描述也带：现价偏离的正负号即收盘在均线哪一侧。
                # 恰好相等写「与…相等」；高低价缺失（无现价偏离字段）只写「进…带」，不硬塞方向。
                gap = re.search(r"现价偏离\s*([+-][\d.]+)%", t)
                if gap and float(gap[1]) == 0.0:
                    label = f"与{name}相等"
                else:
                    # 高低价缺失时事实文本写成「现价贴近N日均线 +x%」，符号仍能定方向
                    side = gap or re.search(r"日(?:弱)?均线\s*([+-])", t)
                    label = (f"进{name}带，在" + ("下方" if str(side[1]).startswith("-") else "上方")
                             if side else f"进{name}带")
                # 保留「（日内 …，现价偏离 …）」，交给 _main_description_text 换成均线价
                extra = re.search(r"（[^）]*现价偏离[^）]*）", t)
                if extra:
                    label += extra[0]
            elif k == "cross":
                # 50均线没有带判定，不写「跳空」；200均线当天没进过带才写跳空
                label = ("跳空" if is_long and period not in has_band else "") + val + name
            else:
                # 正负号已经说了在上方还是下方，不再重复写方位（2026-11-28 用户）。
                label = f"偏离{name}{val:+.1f}%"
            out.append(label)
        return out


    def _ma_stat_label(self, text, settings=None):
        """统计侧单条均线事实的兜底措辞：不倒装，与分框标题一致（上穿200均线）。

        只投影显示，不改周期归属、原始信号或判灯；主表另有一套，互不借用。"""
        return self._ma_display_text(str(text or ""), settings if isinstance(settings, dict) else None)


    def _ma_titles(self, markers, settings=None):
        """统计侧均线分框标题（2026-11-27 定稿）：只留一条 200 日长均线，统一写「长均线」。

        黄灯按三件独立事实拼：当天到过 ±1% 带（进带）、收盘换边、收盘在均线哪侧。
        偏离红灯：▲ 偏离长均线，在上方 / ▼ 偏离长均线，在下方；偏离值写在名单行尾，不进标题。
        判定一条没动，只改标题。"""
        config = settings if isinstance(settings, dict) else self._context.S
        short, long = config.get("ma_short"), config.get("ma_long")
        long_only = long is not None and long != short
        short_only = bool(short) and short != long
        per, order = {}, []
        for marker in markers or []:
            label = str(marker.get("label") or "") if isinstance(marker, dict) else str(marker or "")
            shape = marker.get("shape", "") if isinstance(marker, dict) else ""
            if not label:
                continue
            cross = re.match(r"^(上穿|跌破)(\d+)日(?:弱)?均线$", label)
            band = re.match(r"^(?:日内触及|现价贴近)(\d+)日(?:弱)?均线(?:，现价(在均线上方|在均线下方|与均线相等))?", label)
            dev = re.match(r"^偏离(\d+)日(?:弱)?均线\s*([+-]\d+(?:\.\d+)?)%", label)
            hit = cross or band or dev
            period = int(hit[2] if cross else hit[1]) if hit else None
            is_long = hit and long_only and period == long
            is_short = hit and short_only and period == short
            if not (is_long or is_short):
                order.append(("old", self._ma_stat_label(label, settings), shape))
                continue
            if period not in per:
                per[period] = {}
                order.append(("ma", period, ""))
            slot = per[period]
            if cross:
                slot["cross"] = cross[1]
            elif band:
                slot["band"] = {"在均线上方": "up", "在均线下方": "down", "与均线相等": "level"}.get(band[2], "")
            else:
                slot["dev"] = "up" if float(dev[2]) >= 0 else "down"
        items = []
        for kind, value, shape in order:
            if kind == "old":
                items.append((shape, value))
                continue
            slot = per[value]
            name = "长均线" if not short and long == 200 and value == 200 else f"{value}均线"
            is_long = long_only and value == long
            if "dev" in slot:
                up = slot["dev"] == "up"
                items.append(("▲" if up else "▼", f"偏离{name}，在" + ("上方" if up else "下方")))
            elif "cross" in slot:
                up = slot["cross"] == "上穿"
                # 50均线没有带判定；200均线只有当天没进过带才写「跳空」
                gap = "跳空" if is_long and "band" not in slot else ""
                items.append(("▲" if up else "▼", gap + slot["cross"] + name))
            else:
                side = slot.get("band", "")
                if side == "level":
                    items.append(("■", f"与{name}相等"))
                else:
                    items.append(({"up": "▲", "down": "▼"}.get(side, ""),
                                  f"进{name}带" + {"up": "，在上方", "down": "，在下方"}.get(side, "")))
        return items


    def _ma_stat_text(self, texts, settings=None):
        """同一指标内的多条均线事实用「，」连接；白色「 / 」只留给指标之间切换。"""
        labels = []
        markers = [{"label": text, "shape": ""} for text in texts or [] if isinstance(text, str) and text]
        for _, label in self._ma_titles(markers, settings):
            if label and label not in labels:
                labels.append(label)
        return "，".join(labels).replace(" / ", "，")

    def _member_direction_markers(self, d, kind):
        """仅从本轮已经触发的信号取方向；图形只描述触轨/穿越位置，不预测后续涨跌。"""
        signals = _signal_texts(d.get("signals"))
        markers = []
        def add(shape, tone, label):
            marker = {"shape": shape, "tone": tone, "label": label}
            if marker not in markers:
                markers.append(marker)
        if kind == "rsi":
            for s in signals:
                if not s.startswith("RSI "):
                    continue
                for match in re.finditer(r"([123])条\s*([↑↓])?(超买|超卖)", s):
                    count, side = int(match[1]), match[3]
                    # ▲▼ 只表示布林上下轨；RSI 的方向标记是 ↑超买 / ↓超卖
                    add(self._context._ARROW_RSI_UP if side == "超买" else self._context._ARROW_RSI_DOWN,
                        "red" if count == 3 and side == "超卖" else "yellow",
                        self._context.rsi_hits_text(count, side))
        elif kind in ("chg", "vol_ratio"):
            chg = d.get("chg")
            if isinstance(chg, (int, float)) and not isinstance(chg, bool) and math.isfinite(chg) and chg != 0:
                day = d.get("data_date")
                day = day if isinstance(day, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) else "本轮行情日"
                add("▲" if chg > 0 else "▼", "white",
                    f"{day}股价{'上涨' if chg > 0 else '下跌'}{abs(chg):.2f}%")
        elif kind == "boll":
            # 新快照只取真正触发黄灯的那条；上轨仅作说明时不制造黄灯图标。
            if "boll_alert_text" in d:
                signals = [d["boll_alert_text"]] if d["boll_alert_text"] else []
            for s in signals:
                for prefix, shape, tone, label in (
                        ("盘中突破布林上轨", "▲", "yellow", "盘中突破上轨"),
                        ("突破布林上轨", "▲", "yellow", "突破上轨"),
                        ("跌破布林下轨", "▼", "yellow", "盘中跌破下轨"),
                        ("触及布林上轨", "▲", "white", "触及上轨"),
                        ("逼近布林上轨", "▲", "white", "逼近上轨"),
                        ("触及布林下轨", "▼", "white", "触及下轨"),
                        ("逼近布林下轨", "▼", "white", "逼近下轨")):
                    if s.startswith(prefix):
                        add(shape, tone, label)
                        break
        elif kind == "ma":
            marks = {k for k, _ in _signal_marks(d.get("signal_marks"))}
            if "ma" in marks:
                for s in signals:
                    match = re.match(r"^偏离(\d+)日(?:弱)?均线\s*([+-]\d+(?:\.\d+)?)%", s)
                    if match:
                        add("▲" if float(match[2]) >= 0 else "▼", "cyan", f"偏离{match[1]}日均线 {match[2]}%")
            if marks & {"ma", "ma_cross"}:
                markers.extend(self._context._member_direction_markers(d, "ma_cross"))
            if marks & {"ma", "ma_band"}:
                side = d.get("ma_band_direction")
                for s in signals:
                    match = re.match(r"^(日内触及|现价贴近)(\d+)日(?:弱)?均线", s)
                    if match and side in ("up", "down", "level"):
                        label = f"{match[1]}{match[2]}日均线，" + {
                            "up": "现价在均线上方", "down": "现价在均线下方", "level": "现价与均线相等"}[side]
                        add({"up": "▲", "down": "▼", "level": "■"}[side], "cyan", label)
        elif kind == "ma_cross":
            for s in signals:
                match = re.match(r"^(上穿|跌破)(\d+)日(?:弱)?均线", s)
                if match:
                    add("▲" if match[1] == "上穿" else "▼", "cyan",
                        f"{match[1]}{match[2]}日均线")
        elif kind == "ma_band":
            side = d.get("ma_band_direction")
            if side in ("up", "down", "level"):
                shape = {"up": "▲", "down": "▼", "level": "■"}[side]
                for text in signals:
                    match = re.match(r"^(日内触及|现价贴近)(\d+)日(?:弱)?均线", text)
                    if match:
                        position = {"up": "现价在均线上方", "down": "现价在均线下方",
                                    "level": "现价与均线相等"}[side]
                        add(shape, "cyan", f"{match[1]}{match[2]}日均线，{position}")
        elif kind == "target":
            for s in signals:
                if s.startswith(("今日上穿目标价", "今日上穿共识价")):
                    add("▲", "purple", "当日上穿目标价或共识价")
                elif s.startswith(("今日跌破目标价", "今日跌破共识价")):
                    add("▼", "purple", "当日跌破目标价或共识价")
                elif s.startswith(("在目标价", "在共识价")) and " ±" in s:
                    add("■", "purple", "现价在目标价或共识价范围内")
                elif s.startswith(("目标价 ", "共识价 ")) and "，空间 +" in s:
                    pct = re.search(r"，空间 \+(\d+(?:\.\d+)?)%", s)
                    add("□", "purple", f"目标价或共识价上涨空间达到 {pct[1]}%" if pct
                        else "目标价或共识价上涨空间达到提示标准")
        return markers


    def _member_signal_details(self, d, kind, member, level):
        indicators = self._context._member_direction_markers(d, kind)
        if kind == "rsi":
            # 同只股票可能另有红灯；计数格只展示与本格告警等级相符的 RSI 条数。
            indicators = [marker for marker in indicators if marker["tone"] == level]
        if indicators:
            member["indicators"] = indicators
        if kind == "ma":
            settings = d.get("ma_settings") if isinstance(d.get("ma_settings"), dict) else self._context.S
            member["ma_settings"] = {key: settings.get(key) for key in ("ma_short", "ma_long")}
            # 2026-11-28 用户：红黄清单每行只写「距±x.x%」／「偏离±x.x%」。
            # 现价与均线价仍进成员数据（主表描述用），距／偏离＝收盘相对均线价；都不从百分比反推。
            price = d.get("price")
            if isinstance(price, (int, float)) and not isinstance(price, bool) and math.isfinite(price) and price > 0:
                member["price"] = price
            values = d.get("ma_values") or {}
            ma_price = values.get(str(settings.get("ma_long") or 200)) if isinstance(values, dict) else None
            if isinstance(ma_price, (int, float)) and not isinstance(ma_price, bool) and ma_price > 0:
                member["ma_price"] = ma_price
            marks = {k for k, _ in _signal_marks(d.get("signal_marks"))}
            facts = []
            for text in _signal_texts(d.get("signals")):
                if not isinstance(text, str):
                    continue
                fact_kind = ("ma_cross" if re.match(r"^(上穿|跌破)\d+日(?:弱)?均线", text)
                             else "ma_band" if re.match(r"^(日内触及|现价贴近)\d+日(?:弱)?均线", text)
                             else "ma_dev" if re.match(r"^偏离\d+日(?:弱)?均线", text) else "")
                if fact_kind == "ma_dev":
                    pct = re.search(r"([+-]\d+(?:\.\d+)?)%", text)
                    if pct:
                        member["ma_dev"] = pct[1] + "%"
                        member["ma_distance"] = pct[1] + "%"
                elif fact_kind == "ma_band" and "ma_distance" not in member:
                    # 黄灯事实「日内触及…（…现价偏离 +4.0%）」里带着同一个距离值。
                    pct = re.search(r"现价偏离\s*([+-]\d+(?:\.\d+)?)%", text)
                    if pct:
                        member["ma_distance"] = pct[1] + "%"
                if fact_kind and (fact_kind in marks or "ma" in marks):
                    fact = {"kind": fact_kind, "text": text}
                    if fact not in facts:
                        facts.append(fact)
            if facts:
                member["ma_facts"] = facts
            # 跳空／上穿这类没有「进带」事实的成员，用现价与均线价直接算距离，
            # 保证红黄清单每行都有三项，不出现空格子。
            if "ma_distance" not in member:
                p, mp = member.get("price"), member.get("ma_price")
                if (isinstance(p, (int, float)) and isinstance(mp, (int, float))
                        and not isinstance(p, bool) and not isinstance(mp, bool) and mp > 0):
                    member["ma_distance"] = f"{(p / mp - 1) * 100:+.1f}%"
        metric = self._context._member_metric(d, kind)
        if metric:
            member["metric"] = metric
            # 排序用的数值（统计名单涨跌幅／量比两栏按它排）：涨跌幅取绝对值，量比盘中取盘中量比
            raw = (d.get("rt_vol_ratio") if kind == "vol_ratio" and d.get("vol_ratio_intraday")
                   else d.get("chg") if kind == "chg" else d.get("vol_ratio") if kind == "vol_ratio" else None)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
                member["mv"] = abs(raw) if kind == "chg" else raw
        if kind == "low52":
            low = d.get("low52")
            price = d.get("price")
            if (isinstance(low, (int, float)) and not isinstance(low, bool)
                    and math.isfinite(low) and low > 0):
                member["low52_price"] = f"{low:,.2f}"
                # 与52周价格条左端第二排同口径：以本轮价为基数，到低点的变化幅度（负数）。
                if (isinstance(price, (int, float)) and not isinstance(price, bool)
                        and math.isfinite(price) and price > 0):
                    gap = (low / price - 1) * 100
                    member['low52_gap'] = '0.0%' if abs(gap) < 0.05 else f'{gap:+.1f}%'
        if kind == "rsi" and indicators:
            member["rsi_hits"] = " / ".join(str(marker["label"]) for marker in indicators)
        if kind == "boll" and indicators:
            member["boll_state"] = " / ".join(marker["label"] for marker in indicators)
            state = member['boll_state']
            if ('上轨' in state) != ('下轨' in state):
                down = '下轨' in state
                band = d.get('boll_dn' if down else 'boll_up')
                touch = (d.get('track_touch') or (None,None))[int(down)]
                if all(isinstance(v,(int,float)) and math.isfinite(v) and v>0 for v in (band,touch)):
                    gap = (touch-band)/band*100*(1 if down else -1)
                    action = '还差' if gap>0 else ('跌破' if down else '突破')
                    member['boll_distance'] = f'{action}{abs(gap):.2f}%' if gap else ''
                elif match := re.search(r'还差\s*\d+(?:\.\d+)?%',str(d.get('boll_alert_text') or '')):
                    member['boll_distance'] = match[0]
        if kind in ("chg", "vol_ratio") and d.get("chg") == 0 and not isinstance(d.get("chg"), bool):
            member["flat"] = True


    def _merge_ma_members(self, candidates):
        """均线按真实身份取最高信号等级，所有已触发事实保留在同一成员中。"""
        levels = ("red", "yellow", "purple")
        priority = {g["item_group"]: i for i, g in enumerate(self._context.GROUPS)}
        unique = {}
        for level, source in sorted(candidates, key=lambda pair: priority.get(str(pair[1].get("group") or ""), len(self._context.GROUPS))):
            identity = self._context.instrument_identity(source["symbol"])
            if identity in self._context.RISK_IDENTITIES:
                continue
            entry = {**source, "symbol": self._context.normalize_symbol(source["symbol"])}
            previous = unique.get(identity)
            if previous:
                old_level, old = previous
                chosen_level = min((old_level, level), key=levels.index)
                entry = dict(old if chosen_level == old_level else entry)
                for field in ("indicators", "ma_facts"):
                    values = list(old.get(field) or [])
                    values += [value for value in source.get(field) or [] if value not in values]
                    if values:
                        entry[field] = values
                unique[identity] = (chosen_level, entry)
            else:
                unique[identity] = (level, entry)
        return {level: [entry for chosen, entry in unique.values() if chosen == level] for level in levels}


    def signal_count_members(self, items):
        """原规则口径不变；均线合并后按真实身份最高等级统计，事实不互相覆盖。"""
        levels = ("red", "yellow", "purple")
        out = {kind: {level: [] for level in levels} for kind, _ in self._context.SIGNAL_KINDS}
        priority = {g["item_group"]: i for i, g in enumerate(self._context.GROUPS)}
        seen = set(self._context.RISK_IDENTITIES)
        ma_candidates = []
        for d in sorted(items, key=lambda item: priority.get(str(item.get("group") or ""), len(self._context.GROUPS))):
            if d.get("reference_only") or d.get("level") == "gray" or not self._valid_stat_price(d):
                continue
            ma_levels = {level for kind, level in _signal_marks(d.get("signal_marks"))
                         if kind in ("ma", "ma_cross", "ma_band") and level in levels}
            if ma_levels:
                level = min(ma_levels, key=levels.index)
                entry = {"symbol": self._context.normalize_symbol(d.get("symbol")), "note": d.get("note") or "",
                         "group": d.get("group") or "", "hold": str(d.get("hold") or ""),
                         "level": d.get("level") if d.get("level") in ("red", "yellow", "green", "gray") else ""}
                self._context._member_signal_details(d, "ma", entry, level)
                ma_candidates.append((level, entry))
        out["ma"] = self._context._merge_ma_members(ma_candidates)
        for d in sorted(items, key=lambda item: priority.get(str(item.get("group") or ""), len(self._context.GROUPS))):
            symbol = self._context.normalize_symbol(d.get("symbol"))
            identity = self._context.instrument_identity(symbol)
            if identity in seen:
                continue
            seen.add(identity)
            if d.get("reference_only") or d.get("level") == "gray" or not self._valid_stat_price(d):
                continue
            member = {"symbol": symbol, "note": d.get("note") or "", "group": d.get("group") or "",
                      # hold 只给持仓组用：统计面板要在名单里标「长持仓 / 短持仓」
                      "hold": str(d.get("hold") or ""),
                      "level": d.get("level") if d.get("level") in ("red", "yellow", "green", "gray") else ""}
            marks = _signal_marks(d.get("signal_marks"))
            if any(kind == "boll_rsi" for kind, _ in marks) or self._context._text_only_kind(d.get("signals")) == "boll_rsi":
                marks = [(kind, level) for kind, level in marks if kind not in ("boll", "rsi")]
            for kind in {k for k, _ in marks}:
                if kind not in out or kind in ("ma", "target"):
                    continue
                for level in levels:
                    if any(k == kind and m == level for k, m in marks):
                        entry = dict(member)
                        # 组合信号现在红黄两档都有，方向说明不能只给红
                        if kind == "boll_rsi" and level in ("red", "yellow") and d.get("boll_rsi_direction"):
                            entry["direction"] = d["boll_rsi_direction"]
                            if type(d.get("boll_rsi_hits")) is int and d["boll_rsi_hits"] in (1, 2, 3):
                                entry["boll_rsi_hits"] = d["boll_rsi_hits"]
                        if kind != "target" or level == "purple":
                            self._context._member_signal_details(d, kind, entry, level)
                        out[kind][level].append(entry)
        out["target"]["purple"] = self._context._target_overlay_union(self._context.target_overlay_members(items))
        return out


    def earnings_week_members(self, items, today):
        """独立信息名单，复用首页分类优先级去重，不进入警示信号或灯级。"""
        priority = {group["item_group"]: index for index, group in enumerate(self._context.GROUPS)}
        seen = set(self._context.RISK_IDENTITIES)
        members = []
        for d in sorted(items, key=lambda item: priority.get(str(item.get("group") or ""), len(self._context.GROUPS))):
            symbol = self._context.normalize_symbol(d.get("symbol"))
            identity = self._context.instrument_identity(symbol)
            if identity in seen:
                continue
            seen.add(identity)
            if (d.get("reference_only") or d.get("etf") or self._context.is_etf(symbol)
                    or not self._context.earnings_within_list(d.get("earnings"), today)):
                continue
            e = d["earnings"]
            members.append({"symbol": symbol, "note": d.get("note") or "", "group": d.get("group") or "",
                            "level": d.get("level") or "", "hold": str(d.get("hold") or ""), "date": e["date"],
                            "timing": e.get("timing") or "", "kind": e.get("kind") or ""})
        return sorted(members, key=lambda m: (m["date"], priority.get(m["group"], len(self._context.GROUPS)), m["symbol"]))


    def apply_ma_view(self,snapshot,items):
        near, graded = [], {'red':[], 'yellow':[], 'purple':[]}
        seen = set(self._context.RISK_IDENTITIES)
        for d in items:
            key = self._context.instrument_identity(d.get('symbol',''))
            if key in seen or d.get('reference_only') or not self._valid_stat_price(d):
                continue
            seen.add(key)
            record = {k:d.get(k) or '' for k in ('symbol','note','hold','group','level')}
            record.update(dev=d.get('ma_dev_pct'),gap=d.get('ma_gap'),threshold=d.get('ma_dev_threshold'))
            if d.get('ma_near'):
                near.append(record)
            if d.get('ma_dev_level') in ('red','yellow'):
                graded[d['ma_dev_level']].append(record)
        snapshot['ma_near'] = sorted(near,key=lambda r:abs(r['gap']))
        snapshot['signal_members']['ma_dev']=graded
        snapshot['signal_counts']['ma_dev']={'label':'均线偏离',**{k:len(v) for k,v in graded.items()}}

    def ma_deviation_members(self, items, asof):
        """2026-12-08 用户：均线偏离和财报一样只是信息名单，不产生报灯。
        偏离是持续状态：只要当天达到门槛就一直在名单里（不再限定「刚跨线那天」）；
        个股描述不写偏离，改由价格区「均 ±x.x%」显示，清单灯色用个股原本灯级。
        旧快照没有状态字段时，仍从偏离文字兜底，避免本地/线上过渡期名单突然空掉。"""
        priority = {g["item_group"]: i for i, g in enumerate(self._context.GROUPS)}
        seen = set(self._context.RISK_IDENTITIES)
        members = []
        for d in sorted(items, key=lambda item: priority.get(str(item.get("group") or ""), len(self._context.GROUPS))):
            symbol = self._context.normalize_symbol(d.get("symbol"))
            identity = self._context.instrument_identity(symbol)
            if identity in seen:
                continue
            seen.add(identity)
            if d.get("reference_only") or not self._valid_stat_price(d):
                continue
            hit = d.get("ma_dev_hit")
            text = next((t for t in _signal_texts(d.get("signals"))
                         if re.match(r"^偏离\d+日(?:弱)?均线", t)), "")
            if hit is False or (hit is None and not text):
                continue
            saved = d.get("ma_dev_pct")
            if isinstance(saved, str) and re.fullmatch(r"[+-]\d+(?:\.\d+)?%", saved):
                dev = saved
            else:
                pct = re.search(r"([+-]\d+(?:\.\d+)?)%", text) if text else None
                dev = pct[1] + "%" if pct else ""
            members.append({"symbol": symbol, "note": d.get("note") or "", "group": d.get("group") or "",
                            "hold": str(d.get("hold") or ""),
                            "level": d.get("level") if d.get("level") in ("red", "yellow", "green", "gray") else "",
                            "dev": dev})
        return {"asof": asof, "members": sorted(
            members, key=lambda m: (priority.get(m["group"], len(self._context.GROUPS)), m["symbol"]))}


    def _sanitize_snapshot_fields(self, value):
        """浅复制并过滤已知退役键；其它字段保持原值。"""
        out = {key: item for key, item in value.items() if key not in self._context._RETIRED_SNAPSHOT_KEYS}
        facts = self._saved_technical_facts(value)
        if "symbol" in out:
            if "price" in out and not self._valid_stat_price(out):
                out.update(price=None, level="gray")
            if facts is None and (out.get("signals") or out.get("signal_marks")):
                out["technical_pending"] = True
        if "signals" in out:
            out["signals"] = [text for text in _signal_texts(out["signals"]) if not _RETIRED_PRICE_TEXT.match(text)]
        if "signal_marks" in out:
            marks = _signal_marks(out["signal_marks"])
            retired_light = any(kind in _RETIRED_PRICE_SIGNALS and level == out.get("level")
                                for kind, level in marks)
            out["signal_marks"] = [mark for mark in marks if mark[0] != "fund" and mark[0] not in _RETIRED_PRICE_SIGNALS]
            if retired_light and out.get("level") in ("red", "yellow"):
                remaining = {level for _, level in out["signal_marks"]}
                if remaining & {"red", "yellow"}:
                    out["level"] = "red" if "red" in remaining else "yellow"
                elif not out.get("technical_pending"):
                    out["level"] = "green"
        if "symbol" in out and any(key in out for key in ("target", "purple", "signal_marks", "signals")):
            out = self._context._apply_target(out)
        return out


    def _merge_ma_snapshot(self, snapshot):
        """兼容旧双均线快照；名单可核验才计算并集，缺名单时不猜重叠数。"""
        counts = snapshot.get("signal_counts") or {}
        members = snapshot.get("signal_members") or {}
        keys = [kind for kind in ("ma", "ma_cross", "ma_band") if kind in counts or kind in members]
        if not keys or keys == ["ma"] and "ma" not in members:
            return snapshot
        candidates, valid = [], True
        for kind in keys:
            source_counts = counts.get(kind) or {}
            source_members = members.get(kind) or {}
            if not isinstance(source_counts, dict) or not isinstance(source_members, dict):
                valid = False
                continue
            for level in ("red", "yellow", "purple"):
                expected = source_counts.get(level, 0)
                entries = source_members.get(level, [])
                if (not isinstance(entries, list) or type(expected) is not int or expected < 0
                        or kind in counts and len(entries) != expected
                        or any(not isinstance(d, dict) or not isinstance(d.get("symbol"), str)
                               or not d["symbol"].strip() for d in entries)):
                    valid = False
                    continue
                candidates.extend((level, self._context._snapshot_ma_member(d, kind, snapshot.get("effective_settings") or {})) for d in entries)
        merged = self._context._merge_ma_members(candidates) if valid else {level: [] for level in ("red", "yellow", "purple")}
        ma_counts = {"label": "均线", **{level: len(merged[level]) if valid else None for level in merged}}
        if not valid:
            ma_counts["pending"] = True
        out = dict(snapshot)
        out["signal_members"] = {kind: value for kind, value in members.items() if kind not in keys}
        # 放回原均线的位置，不改变其它信号的展示顺序。
        out["signal_counts"] = {kind: (ma_counts if kind == "ma" else counts[kind])
                                for kind in dict.fromkeys("ma" if kind in keys else kind for kind in counts)}
        out["signal_counts"].setdefault("ma", ma_counts)
        out["signal_members"]["ma"] = merged
        return out


    def _snapshot_ma_member(self, entry, kind, settings):
        """旧均线成员补展示归属；数字原事实保留，不用当前设置解释历史周期。"""
        if not isinstance(entry, dict):
            return entry
        out = self._context._sanitize_snapshot_fields(entry)
        if kind not in ("ma", "ma_cross", "ma_band"):
            return out
        config = out.get("ma_settings") if isinstance(out.get("ma_settings"), dict) else settings
        out["ma_settings"] = {key: config.get(key) for key in ("ma_short", "ma_long")}
        if kind == "ma_band":
            markers = []
            for marker in out.get("indicators") or []:
                if not isinstance(marker, dict):
                    markers.append(marker)
                    continue
                label = str(marker.get("label") or "")
                if label.startswith(("现价在均线", "现价与均线")) and "日内触及" in label:
                    period = config.get("ma_long")
                    name = f"{period}日均线" if type(period) is int and period > 0 else "均线（归属待确认）"
                    label = f"日内触及{name}，" + label.replace("，日内触及", "")
                markers.append({**marker, "label": label})
            if markers:
                out["indicators"] = markers
        return out


    def _sanitize_snapshot(self, snapshot):
        """旧快照只在渲染副本中清理，原对象与磁盘保存快照不变。"""
        out = self._context._sanitize_snapshot_fields(snapshot)
        old_target_counts = (snapshot.get("signal_counts") or {}).get("target") or {}
        old_target_light = bool(old_target_counts.get("red") or old_target_counts.get("yellow"))
        for field in ("summary", "list_counts", "signal_counts", "effective_settings"):
            if isinstance(out.get(field), dict):
                out[field] = self._context._sanitize_snapshot_fields(out[field])
        if isinstance(out.get("signal_members"), dict):
            out["signal_members"] = {
                kind: {level: [self._context._snapshot_ma_member(entry, kind, out.get("effective_settings") or {})
                               for entry in entries] if isinstance(entries, list) else entries
                       for level, entries in members.items()} if isinstance(members, dict) else members
                for kind, members in out["signal_members"].items() if kind != "fund" and kind not in _RETIRED_PRICE_SIGNALS
            }
        for field in ("items", "stocks", "text_only"):
            if isinstance(out.get(field), list):
                out[field] = [self._context._sanitize_snapshot_fields(item) if isinstance(item, dict) else item
                              for item in out[field]
                              if not (field == "text_only" and isinstance(item, dict)
                                      and item.get("kind") in _RETIRED_PRICE_SIGNALS)]
                if field in ("items", "stocks"):
                    out[field] = [{**item, "ma_settings": item.get("ma_settings")
                                   if isinstance(item.get("ma_settings"), dict) else
                                   {key: (out.get("effective_settings") or {}).get(key) for key in ("ma_short", "ma_long")}}
                                  if isinstance(item, dict) else item for item in out[field]]
        rows = out.get("items") if isinstance(out.get("items"), list) else out.get("stocks")
        if isinstance(rows, list):
            out["text_only"] = self._context.text_only_members(rows)
            out["target_overlays"] = self._context.target_overlay_members(rows)
            if isinstance(out.get("summary"), dict):
                out["summary"].update({level: sum(d.get("level") == level for d in rows)
                                       for level in ("red", "yellow", "green", "gray")})
        overlays = out.get("target_overlays")
        union = self._context._target_overlay_union(overlays) if isinstance(overlays, dict) else []
        if isinstance(out.get("signal_counts"), dict):
            out["signal_counts"]["target"] = {"label": dict(self._context.SIGNAL_KINDS)["target"],
                                                "red": 0, "yellow": 0, "purple": len(union)}
        if isinstance(out.get("signal_members"), dict):
            out["signal_members"]["target"] = {"red": [], "yellow": [], "purple": union}
        if isinstance(out.get("summary"), dict):
            out["summary"]["purple"] = len(union)
            if old_target_light and not isinstance(rows, list):
                for level in ("red", "yellow"):
                    entries = out.get("signal_members") or {}
                    counts = out.get("signal_counts") or {}
                    if isinstance(entries, dict) and counts and all(
                            not value.get(level) or isinstance(entries.get(kind), dict)
                            and isinstance(entries[kind].get(level), list)
                            and len(entries[kind][level]) == value[level]
                            for kind, value in counts.items() if kind != "target"):
                        out["summary"][level] = len({self._context.instrument_identity(d["symbol"])
                            for kind, levels in entries.items() if kind != "target" and isinstance(levels, dict)
                            for d in levels.get(level) or [] if isinstance(d, dict) and d.get("symbol")})
                    else:
                        out["summary"][level] = None
        if isinstance(rows, list) and isinstance(out.get("signal_counts"), dict):
            if any(not self._valid_stat_price(row) for row in rows):
                out["signal_members"] = self._context.signal_count_members(rows)
                out["signal_counts"] = self._context.signal_counts(rows)
            ma_members = self._context.signal_count_members(rows)["ma"]
            out["signal_counts"] = {kind: value for kind, value in out["signal_counts"].items()
                                    if kind not in ("ma_cross", "ma_band")}
            out["signal_counts"]["ma"] = {"label": "均线", **{level: len(entries) for level, entries in ma_members.items()}}
            out["signal_members"] = {**(out.get("signal_members") or {}), "ma": ma_members}
            for kind in ("ma_cross", "ma_band"):
                out["signal_members"].pop(kind, None)
            out["ma_deviation"] = self._context.ma_deviation_members(
                rows, out.get("target_trade_date") or self._context._bj_today())
        return self._context._merge_ma_snapshot(out)


    def build_snapshot(self, macro, items, cfg, group_counts=None):
        # 均线按跨组全部有效事实合并，不因主行去重丢失较高级别或第二种事实。
        ma_members = self._context.signal_count_members(
            [dict(item, price=item.get("price")) for item in items])["ma"]
        priority = {g["item_group"]: i for i, g in enumerate(self._context.GROUPS)}
        unique = {}
        for item in sorted(items, key=lambda d: priority.get(str(d.get("group") or ""), len(self._context.GROUPS))):
            identity = self._context.instrument_identity(item["symbol"])
            if identity not in self._context.RISK_IDENTITIES:
                unique.setdefault(identity, item)
        # 完整行情快照显式保留缺价，轻量成员 API 的缺字段兼容不延伸到这里。
        items = [self._context._sanitize_snapshot_fields(dict(item, price=item.get("price")))
                 for item in unique.values()]
        dates = sorted({d.get("data_date") for d in items if d.get("data_date") and not d.get("reference_only")})
        references = {self._context.normalize_symbol(d["symbol"]): d["data_date"] for d in items
                      if d.get("reference_only") and d.get("data_date")}
        unsupported = [self._context.normalize_symbol(d["symbol"]) for d in items if not self._context.quote_supported(d["symbol"])]
        missing = [self._context.normalize_symbol(d["symbol"]) for d in items
                   if self._context._pos_num(d.get("price")) is None and self._context.quote_supported(d["symbol"])]
        stale = [self._context.normalize_symbol(d["symbol"]) for d in items
                 if not d.get("reference_only") and d.get("data_date") and self._context.TARGET_DATE and d["data_date"] < self._context.TARGET_DATE]
        monitoring = self._context.group_monitoring(cfg)
        positions = cfg.get("positions", {}) if monitoring["positions"] else {}
        counts = group_counts if group_counts is not None else self._context.grouped_universe(cfg)[1]
        dca = self._context.global_dca(self._context.TARGET_DATE)
        earnings_asof = self._context._bj_today()
        snapshot = {
            "dca_reminder": dca,
            "run_id": str(os.environ.get("GITHUB_RUN_ID") or "local-" + self._context.NOW.strftime("%Y%m%d%H%M%S")),
            "request_id": os.environ.get("MM_REQUEST_ID", ""),
            **self._context.build_identity(),
            "started_at": os.environ.get("MM_STARTED_AT", self._context.NOW.isoformat()),
            "started_at_bj": self._context.beijing_iso(os.environ.get("MM_STARTED_AT", self._context.NOW.isoformat())),
            "finished_at": self._context.datetime.now(self._context.TZ).isoformat(),
            "finished_at_bj": self._context.datetime.now(self._context.TZ).isoformat(timespec="seconds"),
            "event": self._context.EVENT,
            "target_trade_date": self._context.TARGET_DATE,
            "mode": "closed" if self._context.CLOSED_ONLY else "manual_or_config",
            "schedule": "美东周一至周五20:30；北京时间夏季次日08:30、冬季次日09:30",
            "config_files": {f: self._context.config_hash(f) for f in ("holdings.json", "settings.json")},
            "effective_settings": self._context._sanitize_snapshot_fields(self._context.S),
            "groups": self._context.GROUPS,
            "group_monitoring": monitoring,
            "registered_counts": {g["key"]: len(cfg.get(g["key"]) or {}) for g in self._context.GROUPS},
            "list_counts": {**counts,
                            "dca": 1 if dca else 0},
            "summary": {**{lv: sum(d["level"] == lv and (lv not in ("red", "yellow")
                                  or not d.get("reference_only") and self._valid_stat_price(d))
                                  for d in items) for lv in ("red", "yellow", "green", "gray")},
                        "purple": self._context.purple_counts(items),
                        "total": len(items), "macro_ok": sum(bool(m.get("ok")) for m in macro.values()),
                        "stale_symbols": stale, "missing_symbols": missing,
                        "unsupported_symbols": unsupported, "reference_dates": references,
                        "today_prices": sum(not d.get("reference_only") and self._context._pos_num(d.get("price")) is not None and d.get("data_date") == self._context.TARGET_DATE for d in items),
                        "prior_prices": sum(not d.get("reference_only") and self._context._pos_num(d.get("price")) is not None and d.get("data_date") != self._context.TARGET_DATE for d in items),
                        "missing_prices": sum(self._context._pos_num(d.get("price")) is None for d in items)},
            "signal_counts": self._context.signal_counts(items),
            "signal_members": self._context.signal_count_members(items),
            # 「高/低/撤」清单：只取60日回撤达标且行情完整的标的，与价格条标红同一口径。
            "drawdown_hits": [dict({k: d.get(k) for k in ("symbol", "group", "level", "note", "hold", "etf")},
                                   dd60=f"{d['drawdown60']:.1f}%")
                              for d in items
                              if not d.get("reference_only") and self._context.normalize_symbol(d["symbol"]) not in stale + missing + unsupported
                              and drawdown_alert(d.get("drawdown60"))],
            # 持仓股贴近52周高点：门槛与低位同一把尺子，只进「高/低/撤」清单与价格条绿字。
            "high52_hits": [dict({k: d.get(k) for k in ("symbol", "group", "level", "note", "hold", "etf")},
                                 high52_gap=_high52_gap_text(d))
                            for d in items
                            if not d.get("reference_only") and self._context.normalize_symbol(d["symbol"]) not in stale + missing + unsupported
                            and self._context.high52_hit(d)],
            "target_overlays": self._context.target_overlay_members(items),
            "text_only": self._context.text_only_members(items),
            "earnings_week": {"asof": earnings_asof, "members": self._context.earnings_week_members(items, earnings_asof)},
            "ma_deviation": self._context.ma_deviation_members(items, self._context.TARGET_DATE or earnings_asof),
            "actual_dates": {"min": dates[0] if dates else "", "max": dates[-1] if dates else ""},
            "macro_dates": {k: m.get("date", "") for k, m in macro.items()},
            "treasury_reference": {key: macro.get("ust10", {}).get(key) for key in
                                   ("ok", "value", "date", "source", "unit", "lagging", "reason", "quote_name", "observed_date", "observed_value", "delta_month")},
            "coverage": "数据源日线；完整23小时夜盘/日盘覆盖尚未验证。自动日报不并入实时价；手动常规盘中按当前报价重算。",
        }
        snapshot["signal_members"]["ma"] = ma_members
        snapshot["signal_counts"]["ma"] = {"label": "均线", **{level: len(entries) for level, entries in ma_members.items()}}
        if any('ma_near' in d for d in items):
            self.apply_ma_view(snapshot,items)
        snapshot["data_time_text"] = self._context.market_data_time(snapshot)
        snapshot["market_risk"] = self._context.market_risk_summary(macro)
        snapshot["risk_quotes"] = {key: {field: (macro.get(key) or {}).get(field) for field in
                                 ('ok', 'value', 'date', 'source', 'drawdown')} for key in ('vix', 'sp500')}
        return snapshot
