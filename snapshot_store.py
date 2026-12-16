"""滚动收盘库：独立、无父提交的运行分支。只在初次迁移时读源码历史。"""
import gzip
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from market_sessions import preceding_sessions, session_bounds
from monitor_snapshot import track_signals

REF = 'refs/heads/mm-snapshots-v1'
SITE = ('index.html','status.json','edit.html','trade-log.html','manifest.webmanifest',
        'run-status.js','cost_panel.css','cost_panel.js','groups.json','holdings.json',
        'settings.json','symbol-names.json','trade-summary.json','official-earnings.json')


def git(*args, **kw):
    return subprocess.check_output(['git', *args], **kw)


def complete(s):
    q = s.get('summary', {})
    return (s.get('mode') == 'closed' and s.get('data_lag', {}).get('fresh')
            and q.get('total') and q.get('today_prices') == q['total']
            and not any(q.get(k) for k in ('stale_symbols','missing_symbols','unsupported_symbols')))


def pack(s):
    return gzip.compress(json.dumps(s,ensure_ascii=False,separators=(',',':')).encode(),mtime=0)


def bootstrap(head='HEAD'):
    if git('rev-parse','--is-shallow-repository').strip() != b'false':
        raise ValueError('首次回溯需要完整 Git 历史')
    latest = json.loads(git('show', head+':status.json'))
    picked, partial = {}, {}
    commits = git('log','--first-parent','--format=%H',head,'--','status.json').decode().split()
    for sha in commits:
        try:
            snap = json.loads(git('show',sha+':status.json'))
        except (subprocess.CalledProcessError, ValueError):
            continue
        date = snap.get('target_trade_date')
        if not date or date in picked or snap.get('mode') != 'closed' or not session_bounds(date):
            continue
        q = snap.get('summary', {})
        stale = set(q.get('stale_symbols') or []) | set(q.get('missing_symbols') or []) | set(q.get('unsupported_symbols') or [])
        if not complete(snap) and (not stale or date in partial or not snap.get('data_lag',{}).get('fresh')):
            continue
        html = git('show',sha+':index.html').decode()
        symbols = set(re.findall(r'<tr [^>]*data-symbol="([^"]+)"',html))
        if len(symbols) != snap['summary']['total']:
            symbols = set()  # 旧页面缺代码属性时，只累计已知信号，不猜新增。
        if not complete(snap):
            if symbols and stale <= symbols and len(symbols-stale) == q.get('today_prices'):
                partial[date] = (snap, symbols-stale)
            continue
        picked[date] = (snap, symbols)
        if len(picked) >= 60:
            break
    if not picked:
        raise ValueError('无有效收盘快照，拒绝初始化')
    replay = {**partial, **picked}
    last = max(replay)
    window = preceding_sessions(last,29)+[last]
    history = {}
    for date in window:
        if date not in replay:
            history = {}
            continue
        stored, symbols = replay[date]
        snap = dict(stored)
        from monitor_snapshot import _track_rows
        active = {key.split('|')[0] for key in _track_rows(snap,{})}
        track_signals(snap, {'track_closes':history}, symbols or active)
        history = snap['track_closes']
        if not symbols:
            history[date]['valid'] = []
    latest['track_closes'] = history
    archive = {date:pack(item[0]) for date,item in picked.items()}
    print('回溯窗口',window[0],last,'完整交易日',len(set(window)&picked.keys()),'逐股校验日',len(set(window)&(partial.keys()-picked.keys())),'收盘归档',len(archive),file=sys.stderr)
    return latest,archive


def collect_close(snap, details, expected):
    """仅归档有效收盘的指标事实，不混入盘中价格或前日缓存。"""
    day = snap['target_trade_date']
    base = snap['track_closes'][day]
    valid = set(base['valid'])
    if snap['mode'] != 'closed' or not valid or not valid <= expected:
        raise ValueError('收盘覆盖不匹配')
    facts = {}
    for symbol in sorted(valid):
        d = details[symbol]
        if d.get('data_date') != day or d.get('reference_only') or not d.get('price'):
            raise ValueError('无效标的混入收盘库')
        fact = {k:d.get(k) for k in ('price','chg','vol_ratio','track_limits','ma_gap','ma_dev_threshold',
                 'ma_dev_level','track_hits','rsi','boll_up','boll_dn','track_touch','signal_marks')}
        for i,side in enumerate(('boll_up','boll_dn')):
            band = d.get(side)
            touch = d.get('track_touch',(None,None))[i]
            if band and band>0 and touch:
                fact[side+'_gap'] = (band-touch)/band*100*(1 if i==0 else -1)
        facts[symbol] = fact
    return {'format':'per-symbol-v1','mode':'closed','target_trade_date':day,
            'build_id':snap.get('build_id'),'expected':sorted(expected),'missing':sorted(expected-valid),
            'base':dict(base,verified=True),'facts':facts}


def checked_base(record):
    if record.get('format')!='per-symbol-v1' or record.get('mode')!='closed':
        raise ValueError('无效的逐股归档')
    base = record['base']
    valid = set(base['valid'])
    expected = set(record['expected'])
    if (not valid or not valid<=expected or set(record['missing'])!=expected-valid
            or set(record['facts'])!=valid or not set(base.get('components',{}))<=valid
            or any(k.split('|')[0] not in valid for k in base['rows'])):
        raise ValueError('归档与有效股票名单不一致')
    return base


def archive_rows(snap):
    from monitor_snapshot import _track_rows
    if snap.get('format')=='per-symbol-v1':
        return checked_base(snap)['rows']
    return _track_rows(snap,{})


def merge_close(old, new):
    base = checked_base(new)
    day = new['target_trade_date']
    if not old:
        return new
    if old['target_trade_date'] != day:
        raise ValueError('不能跨交易日合并')
    if old.get('format')=='per-symbol-v1':
        prev = checked_base(old)
        facts = old['facts']
    else:
        prev = old.get('track_closes',{}).get(day)
        if not prev or not prev.get('valid'):
            if complete(old) and new['missing']:
                return old
            return new
        facts = {s:{'legacy':True} for s in prev['valid']}
    keep = set(prev['valid'])-set(base['valid'])
    if not keep:
        return new
    merged = dict(base,valid=sorted(keep|set(base['valid'])))
    for field in ('rows','components','targets','sources','gaps'):
        merged[field] = {**{k:v for k,v in prev.get(field,{}).items() if k.split('|')[0] in keep},
                         **base.get(field,{})}
    result = dict(new,base=merged,expected=sorted(set(new['expected'])|keep),
                  missing=sorted(set(new['missing'])-keep),
                  facts={**{k:facts[k] for k in keep},**new['facts']})
    checked_base(result)
    return result


def rotate(archive, snap, close=None):
    out = archive.copy()
    date = snap['target_trade_date']
    if out and date < max(out):
        raise ValueError('拒绝以更早交易日覆盖最新快照')
    if close is not None:
        if snap.get('mode')!='closed' or close['target_trade_date']!=date or not session_bounds(date):
            raise ValueError('归档日期或模式异常')
        old = json.loads(gzip.decompress(out[date])) if date in out else None
        merged = merge_close(old,close)
        if merged is not old:
            combined = dict(snap,**merged) if complete(snap) else merged
            out[date] = pack(combined)
    elif complete(snap):
        out[date] = pack(snap)
    return {k:out[k] for k in sorted(out)[-60:]}


def load(ref):
    files = git('ls-tree','-r','--name-only',ref).decode().splitlines()
    if ('mm-rolling-v1' not in files or git('show',ref+':mm-rolling-v1') != b'1\n'
            or b'\nparent ' in git('cat-file','-p',ref).split(b'\n\n')[0]):
        raise ValueError('拒绝覆盖非本项目滚动分支')
    archive = {}
    for path in files:
        if path in ('status.json','mm-rolling-v1'):
            continue
        if not re.fullmatch(r'close/\d{4}-\d{2}-\d{2}\.json\.gz',path):
            raise ValueError('未知归档文件')
        blob = git('show',ref+':'+path)
        s = json.loads(gzip.decompress(blob))
        if s.get('format')=='per-symbol-v1':
            checked_base(s)
        if s.get('target_trade_date') != path[6:16] or (not complete(s) and s.get('format')!='per-symbol-v1'):
            raise ValueError('收盘归档校验失败')
        archive[path[6:16]] = blob
    latest = json.loads(git('show',ref+':status.json'))
    if not 1 <= len(archive) <= 60 or not latest.get('track_closes'):
        raise ValueError('历史不完整，停止覆盖')
    return latest,archive


def save_root(raw, archive):
    with tempfile.TemporaryDirectory() as tmp:
        env = dict(os.environ,GIT_INDEX_FILE=str(Path(tmp)/'index'))
        files = {'status.json':raw,'mm-rolling-v1':b'1\n'}
        files.update({'close/'+day+'.json.gz':blob for day,blob in archive.items()})
        lines = []
        for name,blob in files.items():
            oid = git('hash-object','-w','--stdin',input=blob).decode().strip()
            lines.append(f'100644 {oid}\t{name}\n')
        git('update-index','--index-info',input=''.join(lines).encode(),env=env)
        tree = git('write-tree',env=env).strip().decode()
        return git('commit-tree',tree,'-m','Rolling market snapshot',env=env).decode().strip()


def migrate_ages(latest, archive):
    """旧计数仅作回溯上限，不跨越缺失的收盘记录。"""
    if latest.get('track_age_version') == 3:
        return
    from monitor_snapshot import _track_rows, _track_transition
    from market_sessions import previous_session
    cache = {}
    for day, base in latest['track_closes'].items():
        for key, row in base['rows'].items():
            cursor, current, age = day, row, 1
            while age < row[5]:
                cursor = previous_session(cursor)
                if cursor not in archive:
                    break
                if cursor not in cache:
                    snap = json.loads(gzip.decompress(archive[cursor]))
                    cache[cursor] = archive_rows(snap)
                prior = cache[cursor].get(key)
                if not prior or prior[1] != current[1] or _track_transition(prior,current) == '反转':
                    break
                current = prior
                age += 1
            row[5] = age
            if key.endswith('|tech'):
                from monitor_snapshot import _parts, _part_text
                parts = base.setdefault('components',{}).setdefault(key.split('|')[0],{})
                for part in _parts(row):
                    if part in parts:
                        continue
                    cursor, duration = day, 1
                    while True:
                        cursor = previous_session(cursor)
                        if cursor not in archive:
                            break
                        if cursor not in cache:
                            cache[cursor] = archive_rows(json.loads(gzip.decompress(archive[cursor])))
                        prior = cache[cursor].get(key)
                        if part not in _parts(prior) or prior[2]!=row[2]:
                            break
                        duration += 1
                    parts[part] = [duration,_part_text(part,row)]
    latest['track_age_version'] = 3


def backfill(ref):
    """仅本地生成待迁移的滚动库，不将旧 Git 历史带回源码。"""
    latest,archive = load(ref)
    for day,sha,missing in [('2026-11-05','775ab6601d04d6edfd913a2c4c23c462e0e9bace','SOXX'),
                            ('2026-11-30','43a4d347d88ab0457bb5e7c65544f46f727f9a24','SNDK')]:
        if day in archive or (len(archive)>=60 and day<min(archive)):
            continue
        snap = json.loads(git('show',sha+':status.json'))
        q = snap['summary']
        symbols = set(re.findall(r'<tr [^>]*data-symbol="([^"]+)"',git('show',sha+':index.html').decode()))
        valid = symbols-{missing}
        if (snap['target_trade_date']!=day or snap['mode']!='closed' or q['stale_symbols']!=[missing]
                or q.get('missing_symbols') or q.get('unsupported_symbols') or missing not in symbols
                or len(valid)!=q['today_prices'] or len(symbols)!=q['total']):
            raise ValueError('历史覆盖不一致')
        rows = {k:v for k,v in archive_rows(snap).items() if k.split('|')[0] in valid}
        record = {'format':'per-symbol-v1','mode':'closed','target_trade_date':day,'source':sha,
                  'expected':sorted(symbols),'missing':[missing],'facts':{s:{'legacy':True} for s in sorted(valid)},
                  'base':{'verified':True,'valid':sorted(valid),'rows':rows,'components':{}}}
        checked_base(record)
        archive[day]=pack(record)
        print(day,len(valid),missing,len(archive[day]))
    archive={k:archive[k] for k in sorted(archive)[-60:]}
    oid=save_root(git('show',ref+':status.json'),archive)
    if load(oid)!=(latest,archive):
        raise ValueError('补回校验失败')
    return oid


def recover(latest,archive):
    migrate_ages(latest,archive)
    history = latest['track_closes']
    for day in sorted(archive)[-2:]:
        record=json.loads(gzip.decompress(archive[day]))
        if record.get('format')=='per-symbol-v1' and not record.get('source'):
            history[day]=checked_base(record)
    latest['track_closes']={d:history[d] for d in sorted(history)[-2:]}


def restore(work):
    found = git('ls-remote','--heads','origin',REF).decode().split()
    ref = found[0] if found else ''
    if ref:
        git('fetch','--no-tags','origin',REF)
        if git('rev-parse','FETCH_HEAD').decode().strip() != ref:
            raise ValueError('读取期间运行分支已改变')
        latest,archive = load(ref)
        # 同日缺数的重跑不替换已经确认的完整收盘基线。
        day = max(archive)
        if latest.get('mode') == 'closed' and latest.get('target_trade_date') == day and not complete(latest):
            saved = json.loads(gzip.decompress(archive[day])).get('track_closes', {}).get(day)
            if saved:
                latest['track_closes'][day] = saved
    else:
        if git('rev-parse','--is-shallow-repository').strip()==b'true':
            git('fetch','--unshallow','--no-tags','origin','main')
        latest,archive = bootstrap()
    recover(latest,archive)
    (work/'rolling-base').write_text(ref)
    folder = work/'mm-close'
    folder.mkdir()
    for date,blob in archive.items():
        (folder/date).write_bytes(blob)
    Path('status.json').write_bytes(json.dumps(latest,ensure_ascii=False).encode())


def read_close(work,frozen):
    close=json.loads((work/'close.json').read_bytes())
    checked_base(close)
    if not close.get('build_id') or close['build_id']!=frozen['build_id']:
        raise ValueError('拒绝复用其他轮次归档')
    return close


def partial_stage(work,target):
    from build_support import verify_inputs
    frozen=json.loads((work/'build-inputs.json').read_bytes())
    verify_inputs('.',frozen,target)
    close=read_close(work,frozen)
    ref=(work/'rolling-base').read_text().strip()
    latest,archive=load(ref)
    archive=rotate(archive,close,close)
    oid=save_root(git('show',ref+':status.json'),archive)
    if load(oid)!=(latest,archive):
        raise ValueError('仅归档回读失败')
    return oid


def stage(work, target):
    from build_support import verify_bundle, verify_inputs
    frozen = json.loads((work/'build-inputs.json').read_bytes())
    verify_inputs('.',frozen,target)
    pair = verify_bundle(work/'build-artifacts',frozen)
    archive = {p.name:p.read_bytes() for p in (work/'mm-close').iterdir()}
    snap = json.loads(pair['status.json'])
    if not snap.get('track_closes'):
        raise ValueError('缺少收盘基线')
    close = read_close(work,frozen) if (work/'close.json').exists() else None
    if close and close['base']['rows']!=snap['track_closes'][snap['target_trade_date']]['rows']:
        raise ValueError('归档信号与发布快照不一致')
    archive = rotate(archive,snap,close)
    site = work/'mm-site'
    site.mkdir(exist_ok=True)
    icons = git('ls-tree','-r','--name-only',target,'--','icons').decode().splitlines()
    for path in [*SITE, *icons]:
        dest = site/path
        dest.parent.mkdir(exist_ok=True,parents=True)
        dest.write_bytes(pair[path] if path in pair else git('show',target+':'+path))
    (site/'.nojekyll').touch()
    oid = save_root(pair['status.json'],archive)
    check, stored = load(oid)
    if check != snap or stored != archive:
        raise ValueError('写后回读不一致')
    return oid


if __name__ == '__main__':
    if sys.argv[1:] == ['audit']:
        latest, archive = bootstrap()
        print('归档字节',sum(map(len,archive.values())))
        for date, base in latest['track_closes'].items():
            days = [r[5] for r in base['rows'].values()]
            print(date,len(base['valid']),len(days),sum(n>1 for n in days),max(days,default=0))
    elif sys.argv[1:] == ['restore']:
        restore(Path(os.environ['RUNNER_TEMP']))
    elif sys.argv[1] == 'partial':
        print(partial_stage(Path(os.environ['RUNNER_TEMP']),sys.argv[2]))
    elif sys.argv[1] == 'stage':
        print(stage(Path(os.environ['RUNNER_TEMP']),sys.argv[2]))
    else:
        raise SystemExit('expected audit, restore or stage')
