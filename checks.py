"""点検：このアプリが頼っているもの（Strata・モデルの置き場・RunPod・このPC）が、前と同じ仕様のままかを確かめる。

しばらく触らなかったあとでも、何が変わったか・何を直す必要があるかが分かるようにする。
- 点検のたびに結果を覚え（ai-checks.json）、前回と比べて「変わったこと」を出す。履歴は ai-checks-history.jsonl。
- 読むだけで、何も変えない（Strata の更新も入れない。お金のかかる操作もしない）。
- 操作の記録（起動・停止・準備・失敗）は ai-activity.log に残し、画面で読める。

コマンドとしても使える：python3 checks.py [log]
"""
import datetime
import glob
import json
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

import brand
import gpu
import strata_ai as ai

SNAPSHOT = gpu.PROFILE / 'ai-checks.json'
HISTORY = gpu.PROFILE / 'ai-checks-history.jsonl'
ACTIVITY = gpu.PROFILE / 'ai-activity.log'
AUTO_AFTER = 24 * 3600            # the page checks by itself when the last check is older than this

# What this app relies on in Strata's command line. If one goes away, the app has to be changed.
NEEDED = {
    ('launch',): ['--family', '--model', '--model-path', '--custom-label', '--context', '--mtp', '--effort', '--kv',
                  '--access', '--port', '--restart', '--no-tui', '--yes', '--plan'],
    ('runtime',): ['start', 'stop', 'status'],
    ('profile',): ['create', 'use-config', 'set', 'show'],
    ('models', 'list'): ['--installed', '--json'],
}
ENGINE_ARCHS = {'sm_75', 'sm_86', 'sm_89', 'sm_120', 'compute_120'}   # what ai.ARCHS was written from
OK, WARN, BAD, INFO = 'ok', 'warn', 'bad', 'info'
MARK = {OK: '✓', WARN: '!', BAD: '×', INFO: '·'}


@dataclass
class Item:
    key: str
    title: str
    value: str            # what is compared with the last check
    level: str = OK
    detail: str = ''
    track: bool = True    # False: values that move by themselves (stock, free disk); not counted as a change
    before: str | None = None
    changed: bool = False


# ---------------------------------------------------------------- activity log

_log_lock = threading.Lock()


def log(text):
    """Append one line to the activity log (kept to the last 2000 lines)."""
    line = f'{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {" ".join(str(text).split())}\n'
    with _log_lock:
        try:
            ACTIVITY.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with open(ACTIVITY, 'a', encoding='utf-8') as handle:
                handle.write(line)
            if ACTIVITY.stat().st_size > 400_000:
                lines = ACTIVITY.read_text(encoding='utf-8').splitlines(True)[-2000:]
                gpu.atomic_write(ACTIVITY, ''.join(lines))
        except OSError:
            pass


def recent(count=80):
    try:
        return ACTIVITY.read_text(encoding='utf-8').splitlines()[-count:]
    except OSError:
        return []


# ---------------------------------------------------------------- the checks

def run(argv, timeout=60):
    return subprocess.run(argv, capture_output=True, text=True, errors='replace', timeout=timeout,
                          stdin=subprocess.DEVNULL, env=gpu.child_env())


def fetch_json(url, body=None, timeout=20):
    request = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None,
                                     headers={'Content-Type': 'application/json', 'User-Agent': 'runpod-gpu-desktop'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def check_app():
    return [Item('app', 'このアプリ', brand.VERSION, OK, 'RunPod GPU マネージャー')]


def check_strata(cli):
    if not cli:
        return [Item('strata', 'Strata（このPC）', 'なし', WARN, 'Strata が入っていません。このPCのGPUでは動かせません（借りたGPUは使えます）。')]
    version = run([cli, '--version'], 20).stdout.strip().split('\n')[0]
    short = version.removeprefix('strata ').split(';')[0] + (')' if ';' in version else '')
    return [Item('strata', 'Strata（このPC）', short, OK, cli)]


def check_updates(cli):
    """Strata's own update check: engine, Control, the desktop app, the model engines; and this PC's driver."""
    if not cli:
        return []
    data = json.loads(run([cli, 'update', '--check', '--output', 'json'], 90).stdout)
    items, waiting = [], []
    parts = [('engine', 'エンジン', data.get('engine') or {}), ('control', 'Control', data.get('control') or {})]
    parts += [(f'shape-{s.get("shape")}', f'{s.get("shape")} 用エンジン', s) for s in data.get('shape_engines') or []]
    versions = []
    for key, name, part in parts:
        installed = part.get('installed')
        installed = installed.get('version') if isinstance(installed, dict) else installed
        offered = part.get('offered')
        offered = offered.get('version') if isinstance(offered, dict) else offered
        versions.append(f'{name} {installed or "-"}')
        if part.get('status') not in ('current', None) and offered and offered != installed:
            waiting.append(f'{name} {installed or "なし"} → {offered}')
    app = data.get('app') or {}
    feed = (data.get('feed') or {}).get('sequence')
    items.append(Item('strata-parts', 'Strata の部品', '、'.join(versions), OK,
                      f'更新元の一覧 #{feed}・Strataアプリの最新 {app.get("offered") or "-"}'))
    items.append(Item('strata-update', 'Strata の更新', '、'.join(waiting) or 'なし', WARN if waiting else OK,
                      ('「使えるようにする」（または `strata update`）で入れられます。'
                       if waiting else '入っている部品はすべて最新です。'), track=True))
    hardware = data.get('hardware') or {}
    driver = hardware.get('nvidia_driver')
    items.append(Item('driver', 'このPCのドライバー', driver or 'NVIDIA なし', OK if driver else INFO,
                      f'GPU の世代 {", ".join(hardware.get("cuda_archs") or []) or "-"}', track=False))
    return items


def check_engine():
    """The Qwen4 engine's own description: which cards and drivers it runs on (the app's Pod checks are based on it)."""
    pattern = str(Path.home() / '.local/share/strata/components/shapes/q4_lite/engine/*/engine-component.json')
    found = sorted(glob.glob(pattern))
    if not found:
        return [Item('engine-q4', 'Qwen4 用エンジン', 'なし', INFO, 'このPCにはまだありません（初めて起動するときに Strata が取ります）。')]
    data = json.loads(Path(found[-1]).read_text())
    archs = set(data.get('archs') or [])
    driver = (data.get('min_driver') or {}).get('nvidia', '')
    notes, level = [], OK
    if archs != ENGINE_ARCHS:
        level = WARN
        notes.append(f'対応する GPU の世代が変わりました（{", ".join(sorted(archs))}）。借りる GPU の判定（strata_ai.ARCHS）を見直してください。')
    wanted = '.'.join(str(x) for x in ai.MIN_DRIVER)
    if driver and driver != wanted:
        level = WARN
        notes.append(f'要るドライバーが {wanted} から {driver} に変わりました（strata_ai.MIN_DRIVER を見直してください）。')
    value = f'{data.get("version")}・ドライバー {driver} 以上・{", ".join(sorted(archs))}'
    return [Item('engine-q4', 'Qwen4 用エンジン', value, level, ' '.join(notes) or '借りる GPU の判定と合っています。')]


def check_commands(cli):
    """The commands and options this app uses still exist in Strata's command line."""
    if not cli:
        return []
    missing = []
    for words, names in NEEDED.items():
        text = run([cli, *words, '--help'], 30).stdout
        missing += [f'{" ".join(words)} {name}' for name in names if name not in text]
    count = sum(len(v) for v in NEEDED.values())
    if missing:
        return [Item('commands', 'Strata のコマンドの形', 'なくなった：' + '、'.join(missing), BAD,
                     'このアプリが使っている指定が Strata からなくなりました。起動・停止が動かないかもしれません。アプリを直す必要があります。')]
    return [Item('commands', 'Strata のコマンドの形', f'使っている{count}個がすべてある', OK, 'launch・runtime・profile・models list')]


def check_model():
    """The run config found on this PC, Strata's model list format, and the server if it runs."""
    found = ai.find()
    items = []
    if found['problem']:
        items.append(Item('model', 'このPCのモデル設定', 'なし', INFO, found['problem']))
    else:
        items.append(Item('model', 'このPCのモデル設定', f'{found["label"]}・{found["port"]}番・文脈{found["context"]}・'
                          f'考える強さ {found["effort"]}・MTP {found["mtp"]}・{found["kv"]}', OK,
                          f'{found["config"]}（GGUF は sha256 で外した版と確認済み）'))
    state = ai.status()
    info = ai.health() or {}
    if not info:
        items.append(Item('server', 'このPCのサーバー', '止まっている', INFO, ai.describe(state), track=False))
        return items
    needed = {'model', 'loaded', 'status'}
    lacking = sorted(needed - set(info))
    models = []
    try:
        with urllib.request.urlopen(ai.API + '/models', timeout=5) as response:
            models = [m.get('id') for m in json.load(response).get('data') or []]
    except (OSError, ValueError):
        pass
    if lacking or (info.get('loaded') and ai.MODEL_ID not in models and state['where'] != ai.POD):
        items.append(Item('server', 'このPCのサーバー', f'答えの形が違う（{", ".join(lacking) or "/v1/models"}）', BAD,
                          'Strata のサーバーの /health か /v1/models の形が変わりました。どちらで動いているかの表示が狂うかもしれません。'))
    else:
        items.append(Item('server', 'このPCのサーバー', '答えの形は前と同じ', OK,
                          f'{ai.describe(state)}・{info.get("service", "strata")}・/v1/models に {len(models)} 件', track=True))
    return items


def check_huggingface():
    rows = fetch_json(f'https://huggingface.co/api/models/{ai.REPO}/tree/main?recursive=1')
    have = {r['path']: (r.get('size'), (r.get('lfs') or {}).get('oid')) for r in rows if r.get('type') == 'file'}
    changed = [path.rsplit('/', 1)[1] for path, size, sha in ai.FILES if have.get(path) != (size, sha)]
    if changed:
        return [Item('huggingface', 'Hugging Face の置き場', '変わった：' + '、'.join(changed), BAD,
                     f'{ai.REPO} のファイルが、アプリが照合する sha256 と違います。借りたGPUの準備は sha256 の照合で止まります。')]
    return [Item('huggingface', 'Hugging Face の置き場', f'{len(ai.FILES)}ファイルとも同じ', OK, ai.REPO)]


def check_installer():
    request = urllib.request.Request(ai.RELEASES + 'install.sh', method='HEAD', headers={'User-Agent': 'runpod-gpu-desktop'})
    with urllib.request.urlopen(request, timeout=20) as response:
        code = response.status
    latest = fetch_json(ai.RELEASES + 'latest.json').get('version', '-')
    return [Item('installer', 'Strata の公式インストーラー', f'取れる（最新 {latest}）' if code == 200 else f'HTTP {code}',
                 OK if code == 200 else BAD, '借りたGPUで Strata を入れるのに使います。', track=False)]


def check_runpod():
    """RunPod's public stock query with the conditions this app orders with (CUDA 13.0, disk 100 GB)."""
    import inventory
    body = fetch_json('https://api.runpod.io/graphql', {'query': inventory.QUERY})
    if body.get('errors') or not (body.get('data') or {}).get('gpuTypes'):
        return [Item('runpod', 'RunPod の在庫の問い合わせ', '通らない', BAD,
                     'RunPod の問い合わせの形が変わったかもしれません。GPU一覧が出なくなります。'
                     + str(body.get('errors') or '')[:160])]
    offers = inventory.parse_offers(body['data']['gpuTypes'])
    usable = {o.model for o in offers if ai.gpu_ok(o.model, o.memory)}
    stocked = {o.model for o in offers if ai.gpu_ok(o.model, o.memory) and o.available}
    sample = '、'.join(sorted(m.removeprefix('NVIDIA ').removeprefix('GeForce ') for m in stocked)[:6])
    return [Item('runpod', 'RunPod の在庫の問い合わせ', '通る', OK, 'CUDA 13.0・ディスク100 GB の条件で問い合わせています。'),
            Item('runpod-stock', 'Qwen4 に使える GPU', f'{len(usable)}種（いま在庫あり {len(stocked)}種）', OK if stocked else WARN,
                 sample + ('…' if len(stocked) > 6 else ''), track=False)]


def check_disk():
    folder = Path(ai.FOUND['folder'] or Path.home())
    while not folder.exists():
        folder = folder.parent
    free = shutil.disk_usage(folder).free / 1e9
    return [Item('disk', 'モデルの置き場の空き', f'{free:.0f} GB', OK if free > 40 else WARN,
                 f'{folder}（Strata の更新や下ごしらえで増えることがあります）', track=False)]


def check_all(progress=lambda text: None):
    """Run every check (in parallel), compare with the last check, save, and return (items, last_time)."""
    cli = ai.strata_cli()
    jobs = [('このアプリ', check_app), ('Strata', lambda: check_strata(cli)), ('Strata の更新', lambda: check_updates(cli)),
            ('Qwen4 用エンジン', check_engine), ('Strata のコマンド', lambda: check_commands(cli)),
            ('モデルとサーバー', check_model), ('Hugging Face', check_huggingface),
            ('Strata の配布', check_installer), ('RunPod', check_runpod)]
    results = [None] * len(jobs)

    def work(index, name, job):
        try:
            results[index] = job()
        except Exception as error:   # a check that cannot run is itself worth showing
            results[index] = [Item(f'error-{name}', name, '確かめられない', WARN, f'{type(error).__name__}: {str(error)[:200]}', track=False)]
        progress(f'{name} を確かめました。')

    threads = [threading.Thread(target=work, args=(i, n, j), daemon=True) for i, (n, j) in enumerate(jobs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(150)
    items = [item for group in results if group for item in group] + check_disk()
    previous, last_time = load()
    before = {item['key']: item for item in previous}
    for item in items:
        if item.key in before:
            item.before = before[item.key]['value']
            item.changed = item.track and item.before != item.value
    save(items)
    changes = [i for i in items if i.changed]
    log(f'点検：変わったこと {len(changes)}件・注意 {sum(i.level == WARN for i in items)}件・'
        f'直す必要 {sum(i.level == BAD for i in items)}件'
        + ''.join(f' / {i.title}：{i.before} → {i.value}' for i in changes))
    return items, last_time


def load():
    """(items of the last check as dicts, its time or None)."""
    try:
        data = json.loads(SNAPSHOT.read_text())
        return data.get('items') or [], data.get('time')
    except (OSError, ValueError):
        return [], None


def save(items):
    now = time.time()
    record = {'time': now, 'version': brand.VERSION, 'items': [asdict(i) for i in items]}
    SNAPSHOT.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    gpu.atomic_write(SNAPSHOT, json.dumps(record, ensure_ascii=False))
    try:
        with open(HISTORY, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps({'time': now, 'values': {i.key: i.value for i in items}}, ensure_ascii=False) + '\n')
        lines = HISTORY.read_text(encoding='utf-8').splitlines(True)
        if len(lines) > 400:
            gpu.atomic_write(HISTORY, ''.join(lines[-400:]))
    except OSError:
        pass


def ago(stamp):
    if not stamp:
        return 'まだ点検していません'
    seconds = max(0, time.time() - stamp)
    if seconds < 90:
        return 'たった今'
    if seconds < 3600:
        return f'{seconds / 60:.0f}分前'
    if seconds < 86400 * 2:
        return f'{seconds / 3600:.0f}時間前'
    return f'{seconds / 86400:.0f}日前'


def summary(items):
    changes = sum(1 for i in items if i.changed)
    bad = sum(1 for i in items if i.level == BAD)
    warn = sum(1 for i in items if i.level == WARN)
    if bad:
        head = f'× 直す必要があるもの {bad}件'
    elif warn:
        head = f'! 気をつけるもの {warn}件'
    else:
        head = '✓ 仕様は前と同じです'
    return head + (f'・前回から変わったこと {changes}件' if changes else '・前回から変わったことはありません')


def main(argv):
    if len(argv) > 1 and argv[1] == 'log':
        print('\n'.join(recent(200)))
        return 0
    _, last = load()
    items, _ = check_all()
    print(f'前回の点検：{ago(last)}\n{summary(items)}\n')
    for item in items:
        change = f'（前回：{item.before}）' if item.changed else ''
        print(f'{MARK[item.level]} {item.title}：{item.value}{change}')
        if item.detail and item.level != OK:
            print(f'    {item.detail}')
    return 1 if any(i.level == BAD for i in items) else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
