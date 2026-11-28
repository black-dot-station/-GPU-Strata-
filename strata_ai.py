"""Run Inkling 2 Mini SQ-10 with the official Strata, on the selected Pod or on this PC, and connect this PC's Strata app.

Everything Strata-specific is done by Strata's own tools, never re-implemented here:
- where the model runs: the official install.sh (checksum and signed feed) and `strata launch`, which downloads the
  engine and the model and starts the server on 127.0.0.1 with an API key;
- on this PC: the official desktop app (AppImage, signature checked with the project's key), which gets an API
  connection to that server. A Pod's server is reached through an SSH tunnel.
The same worker script runs on both sides: over SSH on a Pod, with `sh -c` on this PC.
"""
import base64
import hashlib
import http.client
import json
import re
import socket
import subprocess
import tempfile
import threading
import urllib.request
from pathlib import Path

import gpu

# The one model offered. To change it, change these lines (names as `strata launch --family/--model` takes them).
FAMILY, MODEL = 'inkling-2-mini', 'SQ-10'
TITLE = 'Inkling 2 Mini SQ-10'
SIZE = '約11 GB'                  # model 10.47 GB + DFlash 2 drafter 0.55 GB + picture reader 0.64 GB
DISK_NEEDED = 16 * 10**9          # the files above, the engine and the Terminal, with room to spare
MIN_VRAM_GB = 12                  # SQ-10 is made for a 12 GiB card (a smaller card runs it with part of it in RAM)

POD, LOCAL = 'pod', 'local'
WHERE_FILE = gpu.PROFILE / 'ai-where'
OPTION = gpu.PROFILE / 'ai-auto.enabled'
POD_PORT = 18697                  # a Pod's server listens on 127.0.0.1 only; this PC reaches it through SSH
POD_WORK = '$HOME/.runpod-strata'
LOCAL_WORK = gpu.PROFILE / 'strata-local'
LOCAL_SHELL = ['sh', '-c']        # runs the Pod's commands on this PC

RELEASES = 'https://github.com/Niko1221/Strata/releases/latest/download/'
# The desktop app's updater key (minisign key ID B6B0999905521F5E), from app/desktop/src-tauri/tauri.conf.json.
APP_PUBLIC_KEY = 'RWReH1IFmZmwtsFEN47lNR7Ydjopit50vXlgKuSsdejJRnpqRLgtsEcJ'
APP_FOLDER = Path.home() / 'Applications'
LAUNCHER = Path.home() / '.local/share/applications/Strata.desktop'
CLIENT = {'Content-Type': 'application/json', 'X-Strata-Client': 'runpod-desktop'}
STRATA = '"$HOME/.local/bin/strata"'


def where():
    try:
        return LOCAL if WHERE_FILE.read_text().strip() == LOCAL else POD
    except OSError:
        return POD


def save_where(value):
    WHERE_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    gpu.atomic_write(WHERE_FILE, value)


def worker(work, port):
    return f"""set -u
umask 077
cd "{work}"
exec 9>worker.lock
flock -n 9 || exit 0
stage() {{ printf '%s\\n' "$1" > stage.tmp && mv stage.tmp stage; }}
fail() {{ stage failed; printf '%s\\n' "$1" > error; exit 1; }}
rm -f error
[ -s key ] || head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \\n' > key
STRATA_KEY=$(cat key); export STRATA_KEY
if [ ! -x {STRATA} ]; then
  stage install
  curl -fsSL --connect-timeout 15 --max-time 120 {RELEASES}install.sh -o install.sh || fail "公式インストーラーを取得できませんでした。"
  sh install.sh || fail "公式インストーラーが失敗しました。"
fi
stage launch
{STRATA} launch --family {FAMILY} --model {MODEL} --yes --no-tui \\
  --access local --port {port} --api-key-env STRATA_KEY || fail "strata launch が失敗しました。"
stage done
"""


STAGES = {'install': '公式インストーラーでStrataを入れています。',
          'launch': f'公式の strata launch でエンジンと{TITLE}（{SIZE}）を準備しています。'}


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
    if not request(port, '/api/health', timeout=2).get('ok'):
        raise ValueError('Strataアプリの応答を確認できませんでした。')
    return port


def minisign_verify(public_key, signature_text, data):
    """Check a minisign (Tauri updater) signature. Raises on any mismatch."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    pk = base64.b64decode(public_key)
    lines = signature_text.strip().splitlines()
    sig = base64.b64decode(lines[1])
    if pk[:2] != b'Ed' or sig[2:10] != pk[2:10]:
        raise ValueError('Strataの署名の鍵が一致しません。')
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
        raise ValueError('Strataの配布情報が想定と違います。')
    APP_FOLDER.mkdir(exist_ok=True)
    target = APP_FOLDER / name
    if not target.exists():
        notify(f'Strataアプリ（{name}）をダウンロードしています。')
        with tempfile.NamedTemporaryFile(dir=APP_FOLDER, delete=False) as temp:
            pending = Path(temp.name)
        try:
            subprocess.run(['curl', '-fsSL', '--retry', '2', '-o', str(pending), feed['url']], check=True, timeout=1800)
            data = pending.read_bytes()
            if hashlib.sha256(data).hexdigest() != feed['sha256']:
                raise ValueError('Strataアプリのダウンロードが壊れています。')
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


def show_app():
    """Start the official app, or bring its window up (a second start of the AppImage focuses the running one)."""
    subprocess.Popen(['gtk-launch', LAUNCHER.name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, env=gpu.child_env())


def open_app(notify=lambda message: None):
    """Start the official app if it is not running and return its port."""
    try:
        return app_port()
    except (OSError, RuntimeError, ValueError, KeyError):
        pass
    if not LAUNCHER.exists():
        install_app(notify)
    notify('Strataアプリを起動しています。')
    show_app()
    for _ in range(75):
        threading.Event().wait(.4)
        try:
            return app_port()
        except (OSError, RuntimeError, ValueError, KeyError):
            pass
    raise RuntimeError('Strataアプリの起動を確認できませんでした。')


def register(host, port, key, label, card):
    """Save (or update) the app's API connection to a server, with the models the server reports.

    The label is fixed per place (one for every Pod, one for this PC), so renting another Pod updates the
    same connection instead of leaving one behind for each Pod."""
    listing = request(port, '/v1/models', key=key, timeout=8).get('data') or []
    models = [{'id': m['id'], 'name': f"{m['id']} · {card}"} for m in listing if isinstance(m.get('id'), str)]
    if not models:
        raise ValueError('サーバーがモデルを返していません。')
    rows = request(host, '/api/model-providers')['connections']
    saved = next((c for c in rows if c.get('name') == label), None)
    body = {'kind': 'custom', 'name': label, 'baseUrl': f'http://127.0.0.1:{port}/v1', 'protocol': 'openai-chat',
            'apiKey': key, 'models': models}
    if saved:
        body['id'] = saved['id']
    request(host, '/api/model-providers', body)
    return label


# ---------------------------------------------------------------- where the model runs (a Pod over SSH, or this PC)

def run(shell, command, *, input=None, timeout=20):
    result = subprocess.run(shell + [command], input=input, capture_output=True, timeout=timeout)
    if result.returncode == 255 and shell is not LOCAL_SHELL:
        raise ConnectionError('PodへのSSH接続を待っています。')
    return result


def preflight(shell, place):
    """An NVIDIA card and room for the model. Returns the card's name and its free graphics memory in GB."""
    result = run(shell, 'nvidia-smi --query-gpu=name,memory.total,memory.used --format=csv,noheader,nounits | head -1; '
                        'mkdir -p "$HOME" && df -B1 --output=avail "$HOME" | tail -1', timeout=25)
    lines = result.stdout.decode(errors='replace').split('\n')
    card = lines[0].strip()
    if not card or 'failed' in card.lower() or card.count(',') < 2:
        raise ValueError(f'{place}でNVIDIAのGPUを確認できませんでした。')
    name, vram, used = card.rsplit(',', 2)
    if float(vram) / 1024 < MIN_VRAM_GB - .5:
        raise ValueError(f'{TITLE}にはVRAM {MIN_VRAM_GB} GB以上のNVIDIA GPUが要ります（{name.strip()}は{float(vram) / 1024:.0f} GB）。')
    free = int(lines[1].strip()) if len(lines) > 1 and lines[1].strip().isdigit() else 0
    if free < DISK_NEEDED:
        raise ValueError(f'{place}のディスク空きが{free / 1e9:.0f} GBで、{TITLE}（{SIZE}）と動かす部品を置けません。')
    return name.strip().removeprefix('NVIDIA ').removeprefix('GeForce '), (float(vram) - float(used)) / 1024


def start(shell, work, port):
    """Start (or rejoin) the worker. It holds a lock, so a second start does nothing."""
    command = (f'umask 077 && mkdir -p "{work}" && cd "{work}" && cat > worker.sh && '
               '{ setsid nohup sh worker.sh </dev/null >>worker.log 2>&1 & echo $! > worker.pid; }')
    result = run(shell, command, input=worker(work, port).encode(), timeout=20)
    if result.returncode:
        raise RuntimeError('準備を開始できませんでした。' + result.stderr.decode(errors='replace')[-200:])


def last_line(log):
    """The newest line of a log that redraws progress with carriage returns and colours."""
    text = re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', log)
    lines = [part.strip() for line in text.split('\n') for part in line.split('\r')[-1:]]
    return next((line for line in reversed(lines) if line), '')


def progress(shell, work):
    """(stage, detail) from the worker: install, launch, done, failed, or stopped (worker gone early)."""
    result = run(shell, f'cd "{work}" 2>/dev/null || exit 4; cat stage 2>/dev/null; echo; cat error 2>/dev/null; echo "--"; '
                        'tail -c 4000 worker.log 2>/dev/null; echo; flock -n worker.lock true && echo "#idle"', timeout=15)
    if result.returncode == 4:
        return 'stopped', ''
    head, _, log = result.stdout.decode(errors='replace').partition('\n--\n')
    stage, _, error = head.partition('\n')
    idle = log.rstrip().endswith('#idle')
    log = log.rstrip().removesuffix('#idle')
    stage = stage.strip()
    if stage == 'failed':
        return 'failed', (error.strip() + ' ' + last_line(log)).strip()
    if idle and stage != 'done':
        return 'stopped', last_line(log)
    return stage or 'install', last_line(log)


def server_key(shell, work):
    key = run(shell, f'cat "{work}/key"', timeout=12).stdout.decode().strip()
    if not re.fullmatch(r'[0-9a-f]{48}', key):
        raise ValueError('サーバーのAPIキーを読めませんでした。')
    return key


def saved_port(path):
    """A fixed local port, so the app's saved connection keeps working after a reconnect."""
    try:
        port = int(path.read_text())
        if 1024 <= port <= 65535:
            return port
    except (OSError, ValueError):
        pass
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    gpu.atomic_write(path, str(port))
    return port


def tunnel(ssh, port):
    return subprocess.Popen([*ssh[:-1], '-oExitOnForwardFailure=yes', '-N',
                             '-L', f'127.0.0.1:{port}:127.0.0.1:{POD_PORT}', ssh[-1]],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def port_free(port):
    with socket.socket() as probe:
        # Connections of a server stopped a moment ago linger in TIME_WAIT; only a listening program makes the port taken.
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(('127.0.0.1', port))
            return True
        except OSError:
            return False


def local_port():
    """This PC's server port: the saved one while it is free or still our server, else a new one."""
    path = gpu.PROFILE / 'strata-local-port'
    port = saved_port(path)
    if port_free(port):
        return port
    try:
        request(port, '/v1/models', key=(LOCAL_WORK / 'key').read_text().strip(), timeout=5)
        return port
    except (OSError, RuntimeError, ValueError):
        path.unlink(missing_ok=True)  # another program took it
        return saved_port(path)


def local_running():
    """The port of the server `strata launch` runs on this PC, or None."""
    result = run(LOCAL_SHELL, f'[ -x {STRATA} ] || exit 3; {STRATA} launch --status --output json', timeout=30)
    try:
        # The JSON is the first line; a human-readable summary follows it.
        running = json.loads(result.stdout.decode(errors='replace').partition('\n')[0]).get('running') or []
    except ValueError:
        return None
    return next((r.get('port') for r in running if r.get('state') == 'ready'), None)


def stop_local():
    """Stop this PC's preparation (the worker and the strata launch it runs) and the server it started."""
    result = run(LOCAL_SHELL, f'cd "{LOCAL_WORK}" 2>/dev/null && [ -s worker.pid ] && p=$(cat worker.pid) && '
                              'ps -o args= -p "$p" | grep -q "sh worker.sh" && pkill -TERM -s "$p"; '
                              'rm -f worker.pid stage; '
                              f'[ -x {STRATA} ] || exit 0; {STRATA} launch --stop --yes', timeout=60)
    if result.returncode:
        raise RuntimeError(last_line(result.stdout.decode(errors='replace') + result.stderr.decode(errors='replace'))
                           or 'このPCのAIを止められませんでした。')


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


def connect(stop, notify, pod=None, ssh=None, folder=None):
    """Prepare the model with the official tools, then keep the app's connection to it open until stopped.

    With a pod (and its ssh command and settings folder) it runs there, else on this PC.
    notify(stage, message): stage is 'preparing', 'ready' or 'failed'."""
    local = pod is None
    shell, work = (LOCAL_SHELL, str(LOCAL_WORK)) if local else (ssh, POD_WORK)
    place = 'このPC' if local else 'Pod'
    current = (lambda: not stop.is_set()) if local else \
        (lambda: not stop.is_set() and gpu.target_settings().get('id') == pod)
    forward = None
    try:
        card, free = preflight(shell, place)
        label, card = ('このPC', f'このPC · {card}') if local else ('RunPod（借りたGPU）', f'RunPod {card} · {pod}')
        if local and free < MIN_VRAM_GB - 1 and not local_running():
            notify('warning', f'このPCのGPUは空きが{free:.0f} GBです。ほかのAI（ComfyUIなど）を止めると、'
                              f'{TITLE}を全部GPUに載せられて速くなります。')
        port = local_port() if local else saved_port(folder / 'strata-port')
        start(shell, work, port if local else POD_PORT)
        stop.wait(2)  # let the worker take its lock before the first look
        key, ready, misses = None, False, 0
        while current():
            try:
                stage, detail = progress(shell, work)
                if stage == 'failed':
                    notify('failed', detail or '準備に失敗しました。')
                    return
                if stage == 'stopped':
                    # The worker ended early (the Pod restarted, for example): start it again.
                    start(shell, work, port if local else POD_PORT)
                    notify('preparing', '準備をやり直しています。')
                elif stage != 'done':
                    notify('preparing', STAGES.get(stage, '準備しています。') + (f'\n{detail[-160:]}' if detail else ''))
                else:
                    key = key or server_key(shell, work)
                    if not local and (forward is None or forward.poll() is not None):
                        forward = tunnel(ssh, port)
                        stop.attach(forward)
                        ready = False
                        if stop.wait(1.5):
                            break
                        if forward.poll() is not None:
                            raise ConnectionError('SSHの転送を開始できませんでした。')
                    if not ready:
                        notify('preparing', 'このPCのStrataアプリに接続を登録しています。')
                        host = open_app(lambda message: notify('preparing', message))
                        ready = bool(register(host, port, key, label, card))
                        notify('ready', label)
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
                        run(shell, f'rm -f "{work}/stage"', timeout=12)
                        start(shell, work, port if local else POD_PORT)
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
