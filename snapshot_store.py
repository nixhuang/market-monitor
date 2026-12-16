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


def rotate(archive, snap):
    out = archive.copy()
    date = snap['target_trade_date']
    if out and date < max(out):
        raise ValueError('拒绝以更早交易日覆盖最新快照')
    if complete(snap):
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
        if s.get('target_trade_date') != path[6:16] or not complete(s):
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
    (work/'rolling-base').write_text(ref)
    folder = work/'mm-close'
    folder.mkdir()
    for date,blob in archive.items():
        (folder/date).write_bytes(blob)
    Path('status.json').write_bytes(json.dumps(latest,ensure_ascii=False).encode())


def stage(work, target):
    from build_support import verify_bundle, verify_inputs
    frozen = json.loads((work/'build-inputs.json').read_bytes())
    verify_inputs('.',frozen,target)
    pair = verify_bundle(work/'build-artifacts',frozen)
    archive = {p.name:p.read_bytes() for p in (work/'mm-close').iterdir()}
    snap = json.loads(pair['status.json'])
    if not snap.get('track_closes'):
        raise ValueError('缺少收盘基线')
    archive = rotate(archive,snap)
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
    elif sys.argv[1] == 'stage':
        print(stage(Path(os.environ['RUNNER_TEMP']),sys.argv[2]))
    else:
        raise SystemExit('expected audit, restore or stage')
