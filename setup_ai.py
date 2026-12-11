"""「使えるようにする」: Strata, the model files and Strata's registration on this PC, installed or brought up to date.

Every step looks first and only changes what is missing or old, so pressing it again is cheap:
  1. Strata: the official installer when it is not here or the Terminal is older than the release;
     then `strata update` when a part (engine, Control, model engines) has a newer version.
  2. The three GGUF files of the huihui-ai build: kept when their sha256 match, else downloaded from
     Hugging Face (resumed from what is already there) and checked.
  3. Strata's run config for this model (`strata launch --model-path ... --custom-label ...`, which also
     starts it the first time) and this app's serving profile.
Nothing here needs sudo or costs money."""
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import gpu
import strata_ai as ai

AGENT = {'User-Agent': 'runpod-gpu-desktop'}
PREP_SPACE = 20 * 10**9          # Strata's prepared trunk and pack, beside the GGUF, on the first start


class Stopped(Exception):
    pass


def fetch_json(url, timeout=20):
    with urllib.request.urlopen(urllib.request.Request(url, headers=AGENT), timeout=timeout) as response:
        return json.loads(response.read())


def version_tuple(text):
    parts = []
    for piece in str(text).split('.'):
        digits = ''.join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits or 0))
    return tuple(parts)


def terminal_version(cli):
    """'0.2.29' from `strata --version` (strata 0.2.29 (build 0.1.78; python ...))."""
    out = subprocess.run([cli, '--version'], capture_output=True, text=True, timeout=30,
                         env=gpu.child_env(), stdin=subprocess.DEVNULL).stdout
    return out.strip().split('\n')[0].removeprefix('strata ').split(' ')[0]


def pending_updates(data):
    """The parts `strata update --check --output json` offers newer versions of: ['Control 0.1.78 → 0.1.80', ...]."""
    parts = [('エンジン', data.get('engine') or {}), ('Control', data.get('control') or {})]
    parts += [(f'{s.get("shape")} 用エンジン', s) for s in data.get('shape_engines') or []]
    waiting = []
    for name, part in parts:
        installed = part.get('installed')
        installed = installed.get('version') if isinstance(installed, dict) else installed
        offered = part.get('offered')
        offered = offered.get('version') if isinstance(offered, dict) else offered
        if part.get('status') not in ('current', None) and offered and offered != installed:
            waiting.append(f'{name} {installed or "なし"} → {offered}')
    return waiting


def run_logged(command, notify, label, timeout, stop):
    """Run a command, passing its newest output line to notify; raises on failure (with the last lines)."""
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               errors='replace', env=gpu.child_env(), stdin=subprocess.DEVNULL,
                               start_new_session=True)
    lines, last = [], 0.0
    deadline = time.monotonic() + timeout
    reader_done = threading.Event()

    def read():
        for line in process.stdout:
            line = ai.last_line(line)
            if line:
                lines.append(line)
        reader_done.set()
    threading.Thread(target=read, daemon=True).start()
    while process.poll() is None:
        if stop.is_set():
            process.terminate()
            process.wait(10)
            raise Stopped()
        if time.monotonic() > deadline:
            process.kill()
            raise RuntimeError(f'{label}が{timeout // 60}分たっても終わりませんでした。')
        if lines and time.monotonic() - last > 1.5:
            notify(f'{label}：{lines[-1][:160]}')
            last = time.monotonic()
        time.sleep(0.3)
    reader_done.wait(5)
    if process.returncode:
        tail = ' / '.join(lines[-3:])[-300:]
        raise RuntimeError(f'{label}が失敗しました。{tail}')
    return lines


def install_strata(notify, stop):
    """The official installer (user space: ~/.local/share/strata and ~/.local/bin/strata)."""
    with tempfile.TemporaryDirectory(prefix='runpod-desktop-') as tmp:
        script = Path(tmp) / 'install.sh'
        with urllib.request.urlopen(urllib.request.Request(ai.RELEASES + 'install.sh', headers=AGENT),
                                    timeout=60) as response:
            script.write_bytes(response.read())
        run_logged(['sh', str(script)], notify, 'Strata の公式インストーラー', 1800, stop)
    cli = ai.strata_cli()
    if not cli:
        raise RuntimeError('Strata の公式インストーラーが終わりましたが、strata が見つかりません。')
    return cli


def bring_strata(notify, stop, done):
    cli = ai.strata_cli()
    try:
        latest = str(fetch_json(ai.RELEASES + 'latest.json').get('version') or '')
    except (OSError, ValueError):
        latest = ''
    if not cli:
        notify('Strata を公式インストーラーで入れています。')
        cli = install_strata(notify, stop)
        done.append(f'Strata {terminal_version(cli)} を入れました。')
    else:
        current = terminal_version(cli)
        if latest and version_tuple(latest) > version_tuple(current):
            notify(f'Strata {current} → {latest} に上げています（公式インストーラー）。')
            install_strata(notify, stop)
            done.append(f'Strata を {current} → {terminal_version(cli)} に上げました。')
    if stop.is_set():
        raise Stopped()
    notify('Strata の部品（エンジン・Control・Qwen4 用エンジン）の更新を確かめています。')
    check = subprocess.run([cli, 'update', '--check', '--output', 'json'], capture_output=True, text=True,
                           errors='replace', timeout=120, env=gpu.child_env(), stdin=subprocess.DEVNULL)
    try:
        waiting = pending_updates(json.loads(check.stdout))
    except ValueError:
        raise RuntimeError('strata update --check が答えませんでした。' + (check.stderr or check.stdout).strip()[-200:]) from None
    if waiting:
        notify('Strata の部品を更新しています：' + '、'.join(waiting))
        # A model that is being served is stopped for the swap and started again with the new parts.
        run_logged([cli, 'update', '--yes', '--stop-model', '--start-again'], notify, 'strata update', 1800, stop)
        done.append('Strata の部品を更新しました：' + '、'.join(waiting))
    elif not done:
        done.append(f'Strata {terminal_version(cli)} と部品はすべて最新です。')
    return cli


def model_folder(cli, found):
    """Where the GGUF is: the registered folder when it is the right build, else Strata's data folder."""
    if not found.get('problem') and found.get('folder'):
        return Path(found['folder'])
    out = subprocess.run([cli, 'models', 'explain', '--family', ai.FAMILY, ai.BUILD, '--output', 'json'],
                         capture_output=True, text=True, errors='replace', timeout=60,
                         env=gpu.child_env(), stdin=subprocess.DEVNULL).stdout
    try:
        data_dir = json.loads(out).get('data_dir')
    except ValueError:
        data_dir = None
    if not data_dir:
        raise RuntimeError('Strata のデータの置き場が分かりませんでした（strata models explain）。')
    return Path(data_dir) / 'models' / ai.MODEL_FOLDER


def free_space(folder):
    while not folder.exists():
        folder = folder.parent
    return shutil.disk_usage(folder).free


def download(url, target, size, notify, stop, label):
    """Fetch url into target + '.part', continuing what is there; renamed to target when complete."""
    part = target.with_name(target.name + '.part')
    have = part.stat().st_size if part.exists() else 0
    if have > size:
        part.unlink()
        have = 0
    headers = dict(AGENT)
    if have:
        headers['Range'] = f'bytes={have}-'
    tries = 0
    while have < size:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as response:
                if have and response.status != 206:
                    have = 0                       # the server sent the whole file
                with open(part, 'ab' if have else 'wb') as out:
                    started, base, last = time.monotonic(), have, 0.0
                    while True:
                        if stop.is_set():
                            raise Stopped()
                        chunk = response.read(4 << 20)
                        if not chunk:
                            break
                        out.write(chunk)
                        have += len(chunk)
                        now = time.monotonic()
                        if now - last > 1.0:
                            speed = (have - base) / max(now - started, 0.1) / 1e6
                            left = (size - have) / 1e6 / speed / 60 if speed > 0.1 else 0
                            notify(f'{label}：{have / 1e9:.1f} / {size / 1e9:.1f} GB（{have * 100 // size}%・'
                                   f'{speed:.0f} MB/秒・あと{left:.0f}分ほど）')
                            last = now
            tries = 0
        except OSError as error:
            tries += 1
            if tries > 5:
                raise RuntimeError(f'{label}を Hugging Face から取れませんでした（{error}）。'
                                   'もう一度押すと続きから取ります。') from None
            notify(f'{label}：つながりが切れたので続きから取り直します（{tries}回目）。')
            time.sleep(5)
        headers['Range'] = f'bytes={have}-'
        if have > size:
            part.unlink()
            raise RuntimeError(f'{label}の大きさが合いません。もう一度押すと取り直します。')
    part.replace(target)


def bring_files(folder, notify, stop, done):
    """The three files with the right sha256 in folder; missing or wrong ones fetched from Hugging Face."""
    folder.mkdir(parents=True, exist_ok=True)
    missing = []
    for path, size, sha in ai.FILES:
        name = path.rsplit('/', 1)[-1]
        target = folder / name
        if target.is_file() and target.stat().st_size == size:
            notify(f'{name} の sha256 を確かめています（初めは1ファイル10秒ほど）。')
            if ai.file_sha(target) == sha:
                continue
        missing.append((path, size, sha, target))
    if not missing:
        done.append(f'モデルのファイル（{ai.SIZE}）はそろっていて、sha256 も合っています。')
        return False
    need = sum(size - (t.with_name(t.name + '.part').stat().st_size if t.with_name(t.name + '.part').exists() else 0)
               for _, size, _, t in missing) + PREP_SPACE
    if free_space(folder) < need:
        raise RuntimeError(f'{folder} の空きが足りません（あと {need / 1e9:.0f} GB 要ります。ダウンロードと Strata の下ごしらえの分です）。')
    for number, (path, size, sha, target) in enumerate(missing, 1):
        label = f'{target.name}（{number}/{len(missing)}）'
        if target.exists():
            target.unlink()                        # the wrong build or a damaged copy
        download(f'https://huggingface.co/{ai.REPO}/resolve/main/{path}', target, size, notify, stop, label)
        notify(f'{target.name} の sha256 を確かめています。')
        if ai.file_sha(target) != sha:
            target.unlink()
            raise RuntimeError(f'{target.name} の sha256 が合いませんでした。消したので、もう一度押すと取り直します。')
    done.append(f'モデルのファイルを Hugging Face から取り、sha256 を確かめました（{folder}）。')
    return True


def register(cli, folder, notify, stop, done):
    """Strata's run config for the files (made by strata launch, which starts it too) and this app's profile."""
    found = ai.find()
    if found['problem']:
        state = ai.status()
        if state['where'] == ai.POD:
            raise RuntimeError('いまは借りたGPUにつながっています。先に「止める」で切ってから押してください。')
        if state['where'] in ('other', ai.APP):
            raise RuntimeError(f'{ai.PORT}番を別のもの（{state["model"] or "Strataアプリ"}）が使っています。止めてから押してください。')
        ai.use(dict(ai.DEFAULTS))
        notify('Strata に登録して下ごしらえしています（初めは数分。Qwen4 用エンジンも取ります）。')
        run_logged([cli, 'launch', *shlex.split(ai.LAUNCH), '--model-path', str(folder), '--yes', '--no-tui',
                    '--restart', '--access', 'local', '--port', str(ai.PORT)], notify, 'strata launch', 3600, stop)
        found = ai.find()
        if found['problem']:
            raise RuntimeError('Strata に登録したのに見つかりません：' + found['problem'])
        done.append(f'Strata に「{found["label"]}」として登録しました。')
    else:
        done.append(f'Strata への登録（「{found["label"]}」）はそのまま使えます。')
    ai.ensure_profile(found)
    return found


def prepare(notify=lambda message: None, stop=None, model=True):
    """Install or update everything this PC needs. model=False only brings Strata (a Pod-only user).

    Returns the lines saying what was done."""
    stop = stop or threading.Event()
    done = []
    cli = bring_strata(notify, stop, done)
    if model:
        found = ai.find()
        folder = model_folder(cli, found)
        bring_files(folder, notify, stop, done)
        if stop.is_set():
            raise Stopped()
        register(cli, folder, notify, stop, done)
    return done


def main(argv):
    model = '--strata-only' not in argv
    try:
        for line in prepare(lambda message: print('…', message, flush=True), model=model):
            print('✓', line)
    except Stopped:
        print('やめました。')
        return 1
    except Exception as error:
        print('×', error)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
