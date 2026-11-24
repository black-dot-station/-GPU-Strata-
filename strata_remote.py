"""Run the official Strata on the selected Pod and connect this PC's official Strata app to it.

Everything Strata-specific is done by Strata's own tools, never re-implemented here:
- on the Pod: the official install.sh (checksum and signed feed) and `strata launch`, which downloads the
  engine and the model and starts the server;
- on this PC: the official desktop app (AppImage, signature checked with the project's key), which gets
  an API connection to the Pod's server through an SSH tunnel.
This module only starts those tools over SSH, reports their progress and keeps the tunnel open.
"""
import base64
import hashlib
import http.client
import json
import re
import shlex
import socket
import subprocess
import tempfile
import threading
import urllib.request
from pathlib import Path

import gpu

# The one model offered for now. To change it, change these three lines.
FAMILY, MODEL = 'qwen', 'iq3_s'
MODEL_TITLE = 'Qwen3.8-Flash-Next IQ3_S'
DISK_NEEDED = 92 * 10**9          # model 83.6 GB + DFlash2 drafter 1.2 GB + engine and Terminal, with room to spare

MIN_VRAM_GB = 24
POD_PORT = 18697                  # the Pod's server listens on 127.0.0.1 only; this PC reaches it through SSH
OPTION = gpu.PROFILE / 'strata-auto.enabled'
_LEGACY_OPTION = gpu.PROFILE / 'strata-3090ti.enabled'
if _LEGACY_OPTION.exists() and not OPTION.exists():
    try:
        _LEGACY_OPTION.rename(OPTION)
    except OSError:
        pass

RELEASES = 'https://github.com/Niko1221/Strata/releases/latest/download/'
# The desktop app's updater key (minisign key ID B6B0999905521F5E), from app/desktop/src-tauri/tauri.conf.json.
APP_PUBLIC_KEY = 'RWReH1IFmZmwtsFEN47lNR7Ydjopit50vXlgKuSsdejJRnpqRLgtsEcJ'
APP_FOLDER = Path.home() / 'Applications'
LAUNCHER = Path.home() / '.local/share/applications/Strata.desktop'
CLIENT = {'Content-Type': 'application/json', 'X-Strata-Client': 'runpod-desktop'}

WORK = '$HOME/.runpod-strata'
WORKER = f"""set -u
umask 077
cd "{WORK}"
exec 9>worker.lock
flock -n 9 || exit 0
stage() {{ printf '%s\\n' "$1" > stage.tmp && mv stage.tmp stage; }}
fail() {{ stage failed; printf '%s\\n' "$1" > error; exit 1; }}
rm -f error
[ -s key ] || head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \\n' > key
STRATA_KEY=$(cat key); export STRATA_KEY
S="$HOME/.local/bin/strata"
if [ ! -x "$S" ]; then
  stage install
  curl -fsSL --connect-timeout 15 --max-time 120 {RELEASES}install.sh -o install.sh || fail "公式インストーラーを取得できませんでした。"
  sh install.sh || fail "公式インストーラーが失敗しました。"
fi
stage launch
"$S" launch --family {FAMILY} --model {MODEL} --vision off --yes --no-tui \\
  --access local --port {POD_PORT} --api-key-env STRATA_KEY || fail "strata launch が失敗しました。"
"$S" launch --status --output json > status.json 2>/dev/null || true
stage done
"""
STAGES = {'install': '公式インストーラーで本家Strataを入れています。',
          'launch': f'公式の strata launch でエンジンと{MODEL_TITLE}を準備しています。'}


def request(port, path, body=None, *, key=None, method=None, timeout=10):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        headers = dict(CLIENT, **({'Authorization': 'Bearer ' + key} if key else {}))
        conn.request(method or ('POST' if body is not None else 'GET'), path,
                     json.dumps(body).encode() if body is not None else None, headers)
        res = conn.getresponse()
        data = res.read()
        if res.status >= 300:
            raise RuntimeError(f'Strata HTTP {res.status}')
        return json.loads(data)
    finally:
        conn.close()


# ---------------------------------------------------------------- this PC's official app

def app_port():
    """The running desktop app's local port, or an exception."""
    session = json.loads((Path.home() / '.strata/app-session.json').read_text())
    port = int(session['port'])
    info = request(port, '/api/health', timeout=2)
    if not info.get('ok'):
        raise ValueError('本家Strataの応答を確認できませんでした。')
    return port


def minisign_verify(public_key, signature_text, data):
    """Check a minisign (Tauri updater) signature. Raises on any mismatch."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    pk = base64.b64decode(public_key)
    lines = signature_text.strip().splitlines()
    sig = base64.b64decode(lines[1])
    if pk[:2] != b'Ed' or sig[2:10] != pk[2:10]:
        raise ValueError('本家Strataの署名の鍵が一致しません。')
    key = Ed25519PublicKey.from_public_bytes(pk[10:42])
    key.verify(sig[10:74], hashlib.blake2b(data, digest_size=64).digest() if sig[:2] == b'ED' else data)
    trusted = lines[2].removeprefix('trusted comment: ')
    key.verify(base64.b64decode(lines[3]), sig[10:74] + trusted.encode())


def install_app(notify):
    """Download the latest official AppImage, check its signature and register it in the app list."""
    with urllib.request.urlopen(RELEASES + 'latest.json', timeout=20) as response:
        feed = json.load(response)['platforms']['linux-x86_64']
    name = feed['url'].rsplit('/', 1)[1]
    if not re.fullmatch(r'Strata-[0-9.]+-linux-x86_64\.AppImage', name) or not feed['url'].startswith(RELEASES):
        raise ValueError('本家Strataの配布情報が想定と違います。')
    APP_FOLDER.mkdir(exist_ok=True)
    target = APP_FOLDER / name
    if not target.exists():
        notify(f'本家Strata（{name}）をダウンロードしています。')
        with tempfile.NamedTemporaryFile(dir=APP_FOLDER, delete=False) as temp:
            pending = Path(temp.name)
        try:
            subprocess.run(['curl', '-fsSL', '--retry', '2', '-o', str(pending), feed['url']], check=True, timeout=1800)
            data = pending.read_bytes()
            if hashlib.sha256(data).hexdigest() != feed['sha256']:
                raise ValueError('本家Strataのダウンロードが壊れています。')
            minisign_verify(APP_PUBLIC_KEY, base64.b64decode(feed['signature']).decode(), data)
            pending.chmod(0o755)
            pending.replace(target)
        finally:
            pending.unlink(missing_ok=True)
    LAUNCHER.parent.mkdir(parents=True, exist_ok=True)
    gpu.atomic_write(LAUNCHER, '[Desktop Entry]\nType=Application\nName=Strata\nComment=Local AI, tuned to one model.\n'
                     f'Exec={target}\nIcon=strata-desktop\nStartupWMClass=strata-desktop\nCategories=Development;\nTerminal=false\n')
    LAUNCHER.chmod(0o644)
    subprocess.run(['update-desktop-database', str(LAUNCHER.parent)], capture_output=True, timeout=20)


def open_app(notify=lambda message: None):
    """Start the official app if it is not running and return its port."""
    try:
        return app_port()
    except (OSError, RuntimeError, ValueError, KeyError):
        pass
    if not LAUNCHER.exists():
        install_app(notify)
    notify('本家Strataを起動しています。')
    subprocess.Popen(['gtk-launch', LAUNCHER.name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(75):
        threading.Event().wait(.4)
        try:
            return app_port()
        except (OSError, RuntimeError, ValueError, KeyError):
            pass
    raise RuntimeError('本家Strataの起動を確認できませんでした。')


def show_app():
    """Bring the official app's window up (a second start of the AppImage focuses the running one)."""
    subprocess.Popen(['gtk-launch', LAUNCHER.name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def register(host, port, key, gpu_name, pod):
    """Save (or update) the app's API connection to the Pod's server, with the models the server reports."""
    base = f'http://127.0.0.1:{port}/v1'
    listing = request(port, '/v1/models', key=key, timeout=8).get('data') or []
    models = [{'id': m['id'], 'name': f"{m['id']} · {gpu_name}"} for m in listing if isinstance(m.get('id'), str)]
    if not models:
        raise ValueError('Podのサーバーがモデルを返していません。')
    name = f'RunPod {gpu_name} · {pod}'
    rows = request(host, '/api/model-providers')['connections']
    saved = next((c for c in rows if c.get('name') == name), None)
    body = {'kind': 'custom', 'name': name, 'baseUrl': base, 'protocol': 'openai-chat', 'apiKey': key, 'models': models}
    if saved:
        body['id'] = saved['id']
    request(host, '/api/model-providers', body)
    return name


# ---------------------------------------------------------------- the Pod

def run(ssh, command, *, input=None, timeout=20):
    result = subprocess.run(ssh + [command], input=input, capture_output=True, timeout=timeout)
    if result.returncode == 255:
        raise ConnectionError('PodへのSSH接続を待っています。')
    return result


def preflight(ssh):
    """The Pod needs an NVIDIA card and room for the model on its disk."""
    result = run(ssh, 'nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits | head -1; '
                      'mkdir -p "$HOME" && df -B1 --output=avail "$HOME" | tail -1; '
                      f'test -x "$HOME/.local/bin/strata" && du -sb "$HOME/.local/share/strata" 2>/dev/null | cut -f1', timeout=25)
    lines = result.stdout.decode(errors='replace').split('\n')
    if not lines[0].strip() or 'failed' in lines[0].lower():
        raise ValueError('PodでNVIDIAのGPUを確認できませんでした。')
    free = int(lines[1].strip())
    have = int(lines[2].strip()) if len(lines) > 2 and lines[2].strip().isdigit() else 0
    if free + have < DISK_NEEDED:
        raise ValueError(f'Podのディスク空きが{free / 1e9:.0f} GBで、{MODEL_TITLE}（約85 GB）を置けません。'
                         'このPodを削除して、GPU一覧から借り直してください（Strata用はディスク120 GBで発注します）。')


def start(ssh):
    """Start (or rejoin) the Pod's worker. It holds a lock, so a second start does nothing."""
    command = (f'umask 077 && mkdir -p "{WORK}" && cd "{WORK}" && cat > worker.sh && '
               '{ setsid nohup sh worker.sh </dev/null >>worker.log 2>&1 & }')
    result = run(ssh, command, input=WORKER.encode(), timeout=20)
    if result.returncode:
        raise RuntimeError('Podで準備を開始できませんでした。' + result.stderr.decode(errors='replace')[-200:])


def last_line(log):
    """The newest line of a log that redraws progress with carriage returns and colours."""
    text = re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', log)
    lines = [part.strip() for line in text.split('\n') for part in line.split('\r')[-1:]]
    return next((line for line in reversed(lines) if line), '')


def progress(ssh):
    """(stage, detail) from the Pod's worker: install, launch, done, failed, or stopped (worker gone early)."""
    result = run(ssh, f'cd "{WORK}" 2>/dev/null || exit 4; cat stage 2>/dev/null; echo; cat error 2>/dev/null; echo "--"; '
                      'tail -c 4000 worker.log 2>/dev/null; echo; flock -n worker.lock true && echo "#idle"', timeout=15)
    if result.returncode == 4:
        return 'stopped', ''
    out = result.stdout.decode(errors='replace')
    head, _, log = out.partition('\n--\n')
    stage, _, error = head.partition('\n')
    idle = log.rstrip().endswith('#idle')
    log = log.rstrip().removesuffix('#idle')
    stage = stage.strip()
    if stage == 'failed':
        return 'failed', (error.strip() + ' ' + last_line(log)).strip()
    if idle and stage != 'done':
        return 'stopped', last_line(log)
    return stage or 'install', last_line(log)


def pod_key(ssh):
    result = run(ssh, f'cat "{WORK}/key"', timeout=12)
    key = result.stdout.decode().strip()
    if not re.fullmatch(r'[0-9a-f]{48}', key):
        raise ValueError('PodのAPIキーを読めませんでした。')
    return key


def local_port(folder):
    """A fixed local port per Pod, so the app's saved connection keeps working after a reconnect."""
    saved = folder / 'strata-port'
    if saved.is_file():
        port = int(saved.read_text())
        if 1024 <= port <= 65535:
            return port
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    gpu.atomic_write(saved, str(port))
    return port


def tunnel(ssh, port):
    return subprocess.Popen([*ssh[:-1], '-oExitOnForwardFailure=yes', '-N',
                             '-L', f'127.0.0.1:{port}:127.0.0.1:{POD_PORT}', ssh[-1]],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Stop(threading.Event):
    """Cancels a connection: wakes its waits and ends the processes it started."""
    def __init__(self):
        super().__init__()
        self.guard = threading.Lock()
        self.processes = []

    def attach(self, process):
        with self.guard:
            self.processes = [p for p in self.processes if p.poll() is None]
            self.processes.append(process)
            if self.is_set():
                process.terminate()

    def set(self):
        with self.guard:
            super().set()
            for process in self.processes:
                if process.poll() is None:
                    process.terminate()


def connect(pod, gpu_name, ssh, folder, stop, notify):
    """Prepare the Pod with the official tools, then keep the app's connection to it open until stopped.

    notify(stage, message): stage is 'preparing', 'ready' or 'failed'."""
    forward = None
    current = lambda: not stop.is_set() and gpu.target_settings().get('id') == pod
    try:
        preflight(ssh)
        start(ssh)
        stop.wait(2)  # let the worker take its lock before the first look
        port, key, ready, misses = local_port(folder), None, False, 0
        while current():
            try:
                stage, detail = progress(ssh)
                if stage == 'failed':
                    notify('failed', detail or 'Podでの準備に失敗しました。')
                    return
                if stage == 'stopped':
                    # The worker ended early (the Pod restarted, for example): start it again.
                    start(ssh)
                    notify('preparing', '準備をやり直しています。')
                elif stage != 'done':
                    notify('preparing', STAGES.get(stage, '準備しています。') + (f'\n{detail[-160:]}' if detail else ''))
                else:
                    key = key or pod_key(ssh)
                    if forward is None or forward.poll() is not None:
                        forward = tunnel(ssh, port)
                        stop.attach(forward)
                        ready = False
                        if stop.wait(1.5):
                            break
                        if forward.poll() is not None:
                            raise ConnectionError('SSHの転送を開始できませんでした。')
                    if not ready:
                        notify('preparing', 'このPCの本家Strataに接続を登録しています。')
                        host = open_app(lambda message: notify('preparing', message))
                        name = register(host, port, key, gpu_name, pod)
                        ready = True
                        notify('ready', name)
                    else:
                        request(port, '/v1/models', key=key, timeout=8)
                    misses = 0
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
                ready = False
                misses += 1
                if misses == 3:
                    # The server stopped answering: run the worker again. strata launch restarts nothing
                    # that still serves and starts the server again if it is gone.
                    try:
                        run(ssh, f'rm -f "{WORK}/stage"', timeout=12)
                        start(ssh)
                    except (OSError, RuntimeError, subprocess.TimeoutExpired):
                        pass
                notify('preparing', f'接続を確認しています。{error}'[:200])
            stop.wait(20 if ready else 6)
    except Exception as error:
        notify('failed', str(error)[:220])
    finally:
        if forward is not None and forward.poll() is None:
            forward.terminate()
            try:
                forward.wait(3)
            except subprocess.TimeoutExpired:
                forward.kill()
