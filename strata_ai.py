"""Qwen4-35B-A3B（huihui-ai の断る仕組みを外した版、UD-IQ3_XXS）を Strata で動かす。

動かす場所は2つ。どちらでも、このPCの http://127.0.0.1:<ポート>/ に同じ話しかける画面と同じ OpenAI 互換 API
（/v1/chat/completions、キーなし）が出る。ポートとモデル名は、その人が Strata に登録した設定に合わせる。
- このPCのGPU：Strata 公式の `strata models list` から、この GGUF（sha256 で確かめる）を「手元のファイル」として
  登録した設定を探し、そこからプロファイルを作って `strata runtime start/stop` で動かす。台本やアイコンには頼らない。
- 借りたGPU（RunPod）：Pod に Strata 公式の install.sh を入れ、同じ GGUF を Hugging Face から取って sha256 を照合し、
  このPCの設定と同じ選び方で `strata launch --model-path` を立てる。このPCからは SSH のトンネルでつなぐ。

コマンドとしても使える：python3 strata_ai.py status | find | start-local | stop-local
"""
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

import gpu

# ---------------------------------------------------------------- the one model offered

TITLE = 'Qwen4-35B-A3B 外した版（UD-IQ3_XXS）'
SIZE = '約29.6 GB'
REPO = 'huihui-ai/Huihui-Qwen4-35B-A3B-abliterated-GGUF'
MODEL_FOLDER = 'huihui-qwen4-35b-a3b-abliterated-UD-IQ3_XXS'
FAMILY, BUILD = 'qwen4-35b-a3b', 'UD-IQ3_XXS'
# (path in the repo, bytes, sha256). The first file is what tells this build from Unsloth's official one:
# same name, same size and same GGUF header, only its sha256 differs.
FILES = (
    ('unsloth/UD-IQ3_XXS/Qwen4-35B-A3B-UD-IQ3_XXS-00001-of-00002.gguf', 17214963808,
     '3a85f7f0f05de65cd2fded85d732eddeba26f4a8c5039ecc1ccc8911f3963834'),
    ('unsloth/UD-IQ3_XXS/Qwen4-35B-A3B-UD-IQ3_XXS-00002-of-00002.gguf', 11520258240,
     '419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4'),
    ('unsloth/mmproj-BF16.gguf', 902822144,
     'db3ccef727493272bd338ca87a3e186caaf5fe442118de1c561f7e07ac15a70e'),
)

# What a run config found on this PC sets; these defaults are used when there is none (a Pod-only user).
DEFAULTS = {'id': 'qwen4-35b-a3b-custom-huihui-qwen4-abliterated-iq3xxs', 'label': 'huihui-qwen4-abliterated-iq3xxs',
            'port': 8080, 'context': '32768', 'effort': 'high', 'mtp': 'off', 'kv': 'int8',
            'config': None, 'folder': None, 'problem': None}
MODEL_ID = LABEL = URL = API = LAUNCH = None
PORT = 8080
POD_PORT = 8080                   # the server's port on the Pod (only reachable through the tunnel)
PROFILE_NAME = 'runpod-gpu-qwen4' # the Strata serving profile this app keeps pointed at the run config it found

MIN_VRAM_GB = 16                  # a 16 GB card runs it with part of the experts in RAM
DISK_NEEDED = 60 * 10**9          # GGUF 29.6 GB + Strata's prepared trunk 16 GB + pack, engine, picture reader
MIN_DRIVER = (580, 65)            # the Qwen4 engine (strata-q4-lite) is a CUDA 13 build
# The engine carries kernels for these compute capabilities only (sm_75, sm_86, sm_89, sm_120).
ARCHS = ('7.5', '8.6', '8.7', '8.9', '12.0', '12.1')
UNSUPPORTED = re.compile(r'A100|A800|A30\b|H100|H800|H200|GH200|B200|B300|GB200|V100|P100|P40|MIG', re.I)

POD, LOCAL, APP = 'pod', 'local', 'app'
WHERE_FILE = gpu.PROFILE / 'ai-where'
OPTION = gpu.PROFILE / 'ai-auto.enabled'
HASHES = gpu.PROFILE / 'qwen4-file-check.json'   # sha256 of the user's first GGUF file, by path, size and time
POD_WORK = '$HOME/.runpod-qwen4'
OLD_POD_WORK = '$HOME/.runpod-strata'     # 1.9.x (Inkling) worker folder
RELEASES = 'https://github.com/Niko1221/Strata/releases/latest/download/'
STRATA = '"$HOME/.local/bin/strata"'      # where the official installer puts it (on a Pod)
LOCAL_SHELL = ['sh', '-c']
APP_SESSION = Path.home() / '.strata/app-session.json'   # the Strata desktop app, when it is running
CLIENT = {'Content-Type': 'application/json', 'X-Strata-Client': 'runpod-desktop'}


def use(found):
    """Make the module's names follow a run config (or the defaults)."""
    global MODEL_ID, LABEL, PORT, URL, API, LAUNCH, FOUND
    FOUND = found
    MODEL_ID, LABEL, PORT = found['id'], found['label'], int(found['port'])
    URL = f'http://127.0.0.1:{PORT}/'
    API = URL + 'v1'
    LAUNCH = (f'--family {FAMILY} --model {BUILD} --custom-label {shlex.quote(LABEL)} '
              f'--context {shlex.quote(str(found["context"]))} --mtp {found["mtp"]} '
              f'--effort {shlex.quote(found["effort"])} --kv {shlex.quote(found["kv"])}')


use(dict(DEFAULTS))


def where():
    try:
        return LOCAL if WHERE_FILE.read_text().strip() == LOCAL else POD
    except OSError:
        return LOCAL


def save_where(value):
    WHERE_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    gpu.atomic_write(WHERE_FILE, value)


def gpu_ok(name, memory):
    """Whether a RunPod GPU type can run the model: False, or True (None when the memory is unknown)."""
    if not name.upper().startswith('NVIDIA') or UNSUPPORTED.search(name):
        return False
    return None if memory is None else memory >= MIN_VRAM_GB


# ---------------------------------------------------------------- finding the user's own setup (Strata's tools)

def strata_cli():
    found = shutil.which('strata')
    local = Path.home() / '.local/bin/strata'
    return found or (str(local) if local.exists() else None)


def strata_json(*args, timeout=90):
    """Run a `strata ... --json` command and return its JSON (ok or not)."""
    cli = strata_cli()
    if not cli:
        raise FileNotFoundError('このPCに Strata が入っていません。')
    result = subprocess.run([cli, *args, '--json'], capture_output=True, text=True, errors='replace',
                            timeout=timeout, env=gpu.child_env(), stdin=subprocess.DEVNULL)
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise RuntimeError(f'strata {" ".join(args)} が答えませんでした。'
                           + (result.stderr or result.stdout).strip()[-200:]) from None


def file_sha(path):
    """sha256 of one big file, remembered by path, size and change time (the first look reads 17 GB: ~10 s)."""
    stat = path.stat()
    key = f'{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}'
    try:
        known = json.loads(HASHES.read_text())
    except (OSError, ValueError):
        known = {}
    if key not in known:
        with open(path, 'rb') as handle:
            known = {k: v for k, v in known.items() if not k.startswith(f'{path.resolve()}|')}
            known[key] = hashlib.file_digest(handle, 'sha256').hexdigest()
        HASHES.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        gpu.atomic_write(HASHES, json.dumps(known))
    return known[key]


def args_value(args, flag, default):
    try:
        return str(args[args.index(flag) + 1])
    except (ValueError, IndexError):
        return default


def read_config(row):
    """A run config of Strata's `models list` -> this app's settings, or None when it is not this model."""
    if not row.get('custom') or row.get('base_family') != FAMILY or str(row.get('base_model', '')).upper() != BUILD:
        return None
    config = Path(row['source_config'])
    data = json.loads(config.read_text())
    source = Path(data.get('custom_source') or data.get('own_gguf_dir') or '')
    folder = source if source.is_dir() else source.parent
    name, size, sha = FILES[0][0].rsplit('/', 1)[1], FILES[0][1], FILES[0][2]
    first = folder / name
    if not first.is_file() or first.stat().st_size != size:
        return {'problem': f'{folder} に {name} が見つかりません（Strata に登録した GGUF が動かされたかもしれません）。'}
    if file_sha(first) != sha:
        return {'problem': f'{folder} の GGUF は huihui-ai の外した版ではありません（sha256 が違います。Unsloth の公式版かもしれません）。'}
    args = [str(a) for a in data.get('args') or []]
    return {'id': row['id'], 'label': row.get('display_name') or row.get('name') or row['id'],
            'port': int(data.get('port') or 8080), 'config': str(config), 'folder': str(folder),
            'context': args_value(args, '--max-context', DEFAULTS['context']),
            'effort': str(data.get('effort') or DEFAULTS['effort']),
            'mtp': 'on' if data.get('mtp') else 'off',
            'kv': args_value(args, '--kv', DEFAULTS['kv']), 'problem': None}


def find():
    """Look for this model among the run configs Strata has on this PC, and use the one found.

    Returns the settings; 'problem' says why this PC cannot run it (the Pod still works with the defaults)."""
    found, problems = None, []
    try:
        listing = strata_json('models', 'list', '--installed')
        for row in listing.get('models') or []:
            try:
                result = read_config(row)
            except (OSError, ValueError, KeyError) as error:
                result = {'problem': f'{row.get("source_config")} を読めません（{error}）。'}
            if result is None:
                continue
            if result['problem']:
                problems.append(result['problem'])
            elif found is None or health_of(result['port']).get('model') == result['id']:
                found = result
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
        problems.append(str(error))
    if found is None:
        found = dict(DEFAULTS)
        found['problem'] = (problems[0] if problems else
                            f'このPCの Strata に {TITLE} が登録されていません。「使えるようにする」で、'
                            f'Strata・GGUF（{SIZE}）・登録までまとめて用意できます（借りたGPUはこのままで使えます）。')
    use(found)
    return found



# ---------------------------------------------------------------- what serves 127.0.0.1:<port>

def health_of(port, timeout=2):
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=timeout) as response:
            return json.load(response) or {}
    except (OSError, ValueError):
        return {}


def health(timeout=2):
    """The server's /health, or None when nothing answers."""
    return health_of(PORT, timeout) or None


def processes():
    for entry in Path('/proc').iterdir():
        if entry.name.isdigit():
            try:
                argv = (entry / 'cmdline').read_bytes().decode(errors='replace').split('\0')
            except OSError:
                continue
            if argv and argv[0]:
                yield int(entry.name), argv


def listener(port):
    """The PID listening on 127.0.0.1:<port> or any address, or None."""
    inodes = set()
    for table in ('/proc/net/tcp', '/proc/net/tcp6'):
        try:
            rows = Path(table).read_text().split('\n')[1:]
        except OSError:
            continue
        for row in rows:
            cols = row.split()
            if len(cols) > 9 and cols[3] == '0A' and int(cols[1].rsplit(':', 1)[1], 16) == port:
                inodes.add(f'socket:[{cols[9]}]')
    if not inodes:
        return None
    for pid, _ in processes():
        try:
            for fd in Path(f'/proc/{pid}/fd').iterdir():
                if os.readlink(fd) in inodes:
                    return pid
        except OSError:
            continue
    return None


def is_strata_server(argv):
    """Strata's server, however it was started: the run script, `strata runtime`, `strata launch` or `strata serve`."""
    return (any(a.endswith('serve/server.py') for a in argv) or 'serve.server' in argv
            or (Path(argv[0]).name == 'strata' and 'serve' in argv))


def local_pids():
    """This PC's Strata servers for the model: started from its run config (any way), or serving it on the port."""
    pids = [pid for pid, argv in processes() if is_strata_server(argv) and FOUND['config'] and FOUND['config'] in argv]
    owner = listener(PORT)
    if owner and owner not in pids and (health() or {}).get('model') == MODEL_ID:
        try:
            argv = (Path(f'/proc/{owner}/cmdline').read_bytes().decode(errors='replace').split('\0'))
            if is_strata_server(argv):
                pids.append(owner)
        except OSError:
            pass
    return pids


def tunnel_pids():
    """SSH tunnels that bring a Pod's server to this PC's port."""
    forward = f'127.0.0.1:{PORT}:127.0.0.1:{POD_PORT}'
    return [pid for pid, argv in processes() if Path(argv[0]).name == 'ssh' and forward in argv]


def app_request(path, body=None, timeout=3):
    session = json.loads(APP_SESSION.read_text())
    request = urllib.request.Request(f'http://127.0.0.1:{int(session["port"])}{path}', headers=CLIENT,
                                     data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.load(response)


def app_model():
    """The model the Strata desktop app runs itself, or None (also when the app is not running)."""
    try:
        status = app_request('/api/engine/status', timeout=2)
        return status.get('modelId') if status.get('running') else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def status():
    """{'where': 'local' | 'pod' | 'app' | 'other' | None, 'loaded': bool, 'model': str or None}."""
    info = health()
    model = info.get('model') if info else None
    if tunnel_pids():
        place = POD
    elif model == MODEL_ID or local_pids():
        place = LOCAL
    elif info is not None:
        place = 'other'
    elif APP_SESSION.exists() and app_model() == MODEL_ID:
        place = APP
    else:
        place = None
    loaded = bool(info and info.get('loaded') and (model == MODEL_ID or (place == POD and str(model).startswith(FAMILY))))
    return {'where': place, 'loaded': loaded, 'model': model}


def describe(state, pod_label=''):
    if state['where'] == LOCAL:
        return '○　このPCのGPUで動いています' if state['loaded'] else '…　このPCのGPUで読み込んでいます'
    if state['where'] == POD:
        place = f'借りたGPU（{pod_label}）' if pod_label else '借りたGPU（RunPod）'
        return f'○　{place}で動いています' if state['loaded'] else f'…　{place}につないでいます'
    if state['where'] == APP:
        return f'△　Strataアプリの中で動いています（{PORT}番では話せません）'
    if state['where'] == 'other':
        return f'{PORT}番を別のもの（{state["model"] or "不明"}）が使っています'
    return '止まっています'


def wait_ready(stop, notify, seconds):
    """Wait until /health reports the model loaded. Returns True, or False when stopped or out of time."""
    for _ in range(int(seconds / 2)):
        if status()['loaded']:
            return True
        notify(f'{TITLE}を読み込んでいます。')
        if stop.wait(2):
            return False
    return False


# ---------------------------------------------------------------- this PC

def local_free_vram():
    """Free graphics memory in GB, or None when it cannot be read (not an NVIDIA card, for example)."""
    try:
        result = subprocess.run(['nvidia-smi', '--query-gpu=memory.total,memory.used', '--format=csv,noheader,nounits'],
                                capture_output=True, text=True, timeout=15)
        total, used = (float(x) for x in result.stdout.split('\n')[0].split(','))
        return (total - used) / 1024
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def local_gpu_name():
    try:
        result = subprocess.run(['nvidia-smi', '--query-gpu=name', '--format=csv,noheader'],
                                capture_output=True, text=True, timeout=15)
        return result.stdout.split('\n')[0].strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


def ensure_profile(found):
    """Keep this app's Strata profile pointed at the run config found, on 127.0.0.1 and its own port."""
    shown = strata_json('profile', 'show', PROFILE_NAME)
    if shown.get('profile', {}).get('source_config') != found['config']:
        if 'profile' in shown:
            answer = strata_json('profile', 'use-config', '--from-config', found['config'], PROFILE_NAME)
        else:
            answer = strata_json('profile', 'create', '--from-config', found['config'], PROFILE_NAME)
        if not answer.get('ok'):
            raise RuntimeError('Strata のプロファイルを作れませんでした。' + str(answer.get('error', ''))[:200])
        shown = strata_json('profile', 'show', PROFILE_NAME)
    overrides = shown.get('profile', {}).get('overrides', {})
    if overrides.get('host') != '127.0.0.1' or overrides.get('port') != found['port']:
        answer = strata_json('profile', 'set', PROFILE_NAME, 'host=127.0.0.1', f'port={found["port"]}')
        if not answer.get('ok'):
            raise RuntimeError('Strata のプロファイルを設定できませんでした。' + str(answer.get('error', ''))[:200])


def start_local(notify=lambda message: None, stop=None):
    """Start this PC's Qwen4 with Strata's own `runtime start` and wait until it answers."""
    stop = stop or threading.Event()
    found = find()
    if found['problem']:
        raise RuntimeError(found['problem'])
    state = status()
    if state['where'] == POD:
        raise RuntimeError('いまは借りたGPUにつながっています。先に「止める」で切ってください。')
    if state['where'] == 'other':
        raise RuntimeError(f'{PORT}番を別のもの（{state["model"] or "不明"}）が使っているので起動できません。')
    if state['where'] == APP:
        raise RuntimeError('Strataアプリが同じモデルを読み込んでいます。「止める」でStrataアプリのモデルを止めてから起動してください。')
    if state['where'] != LOCAL:
        free = local_free_vram()
        if free is not None and free < 6:
            raise RuntimeError(f'このPCのGPUの空きが{free:.1f} GBしかありません。ほかのAIを止めてから起動してください。')
        if free is not None and free < 14:
            notify(f'GPUの空きが{free:.0f} GBなので、全部をGPUに載せられず遅くなるかもしれません（ほかのAIが動いています）。')
        notify(f'このPCのGPUで{TITLE}を起動しています（初めは数分、2回目からは30秒ほど）。')
        ensure_profile(found)
        answer = strata_json('runtime', 'start', '--profile', PROFILE_NAME, timeout=120)
        if not answer.get('ok') and not status()['where']:
            raise RuntimeError('strata runtime start が失敗しました。' + str(answer.get('error', answer))[:240])
    if not wait_ready(stop, notify, 600):
        if stop.is_set():
            return False
        raise RuntimeError('10分待っても読み込みが終わりませんでした。`strata logs` で記録を見られます。')
    return True


def stop_local():
    """Stop this PC's Qwen4 however it was started, which frees the card's memory. Returns whether one ran."""
    if FOUND['config'] is None:
        find()
    stopped = False
    try:
        if strata_json('runtime', 'status', '--profile', PROFILE_NAME).get('state') not in (None, 'stopped'):
            strata_json('runtime', 'stop', '--profile', PROFILE_NAME, timeout=120)
            stopped = True
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        pass
    for attempt in range(40):
        pids = local_pids()
        if not pids:
            break
        stopped = True
        if attempt in (0, 10):   # started another way (the run script, `strata launch`, an icon): end the server
            for pid in pids:
                try:
                    os.kill(pid, 15)
                except ProcessLookupError:
                    pass
        threading.Event().wait(.5)
    else:
        raise RuntimeError('このPCの Qwen4 が止まりませんでした。')
    if APP_SESSION.exists() and app_model() == MODEL_ID:
        app_request('/api/engine/stop', {}, timeout=60)
        stopped = True
    return stopped


def open_chat():
    subprocess.Popen(['xdg-open', URL], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True, env=gpu.child_env())


# ---------------------------------------------------------------- a Pod over SSH

def worker(work):
    """The script that runs on the Pod: Strata and the GGUF (sha256 checked) side by side, then `strata launch`.

    Installing Strata and fetching each of the three files run at the same time; the launch waits for all.
    While they run, the log gets one line a few seconds with the bytes fetched so far."""
    folder = f'{work}/{MODEL_FOLDER}'
    total = sum(size for _, size, _ in FILES)
    jobs = []
    for path, size, sha in FILES:
        name = path.rsplit('/', 1)[1]
        url = f'https://huggingface.co/{REPO}/resolve/main/{path}'
        jobs.append(f"""( if [ ! -e "{folder}/{name}.ok" ]; then
    if [ "$(stat -c %s "{folder}/{name}" 2>/dev/null || echo 0)" != {size} ]; then
      curl -sSfL --retry 5 --retry-delay 5 --connect-timeout 20 -C - -o "{folder}/{name}" {shlex.quote(url)} \\
        || {{ echo "{name} を Hugging Face から取れませんでした。" > part.failed.{name}; exit 1; }}
    fi
    echo "{sha}  {folder}/{name}" | sha256sum -c --status \\
      || {{ rm -f "{folder}/{name}"; echo "{name} の sha256 が合いません。" > part.failed.{name}; exit 1; }}
    : > "{folder}/{name}.ok"
  fi ) 9>&- &
jobs="$jobs $!\"""")
    fetch = '\n'.join(jobs)
    return f"""set -u
umask 077
cd "{work}"
exec 9>worker.lock
flock -n 9 || exit 0
stage() {{ printf '%s\\n' "$1" > stage.tmp && mv stage.tmp stage; }}
fail() {{ stage failed; printf '%s\\n' "$1" > error; exit 1; }}
rm -f error part.failed.*
mkdir -p "{folder}"
stage prepare
jobs=""
( if [ ! -x {STRATA} ]; then
    curl -fsSL --connect-timeout 15 --max-time 120 {RELEASES}install.sh -o install.sh \\
      || {{ echo "Strata の公式インストーラーを取得できませんでした。" > part.failed.install; exit 1; }}
    sh install.sh > install.log 2>&1 || {{ echo "Strata の公式インストーラーが失敗しました。" > part.failed.install; exit 1; }}
  else
    {STRATA} update --yes --stop-model --quiet > install.log 2>&1 || true
  fi
  if [ -d "{OLD_POD_WORK}" ]; then
    {STRATA} launch --stop --yes >/dev/null 2>&1
    rm -rf "{OLD_POD_WORK}"
  fi ) 9>&- &
jobs="$jobs $!"
{fetch}
( while :; do
    got=$(stat -c %s "{folder}"/*.gguf 2>/dev/null | awk '{{s += $1}} END {{print s + 0}}')
    awk -v g="$got" -v t={total} 'BEGIN {{printf "ダウンロード %.1f / %.1f GB（%d%%）\\n", g / 1e9, t / 1e9, g * 100 / t}}'
    sleep 3
  done ) 9>&- &
reporter=$!
for job in $jobs; do wait "$job"; done
kill "$reporter" 2>/dev/null
if ls part.failed.* >/dev/null 2>&1; then
  fail "$(cat part.failed.* | head -1)"
fi
echo "Strata の用意と、ダウンロード・sha256 の照合が終わりました。"
stage launch
{STRATA} launch {LAUNCH} --model-path "{folder}" --yes --no-tui --restart \\
  --access local --port {POD_PORT} 9>&- || fail "strata launch が失敗しました。"
stage done
"""


STAGES = {'prepare': f'Strata の導入と、Hugging Face からの{TITLE}（{SIZE}）のダウンロードと sha256 の照合を同時に進めています。',
          'install': '公式インストーラーで Strata を入れています。',
          'update': 'Pod に前から入っている Strata を最新にしています。',
          'download': f'Hugging Face から {TITLE}（{SIZE}）を取っています。',
          'verify': 'ダウンロードしたファイルの sha256 を確かめています。',
          'launch': 'strata launch で Qwen4 用エンジンを用意して起動しています（初回はモデルの下ごしらえに数分かかります）。'}


def run(shell, command, *, input=None, timeout=20):
    result = subprocess.run(shell + [command], input=input, capture_output=True, timeout=timeout)
    if result.returncode == 255 and shell is not LOCAL_SHELL:
        raise ConnectionError('PodへのSSH接続を待っています。')
    return result


def preflight(shell):
    """A card the Qwen4 engine runs on, a new enough driver and room for the files. Returns the card's name."""
    result = run(shell, 'nvidia-smi --query-gpu=name,memory.total,compute_cap,driver_version --format=csv,noheader,nounits'
                        f' | head -1; mkdir -p "{POD_WORK}" && df -B1 --output=avail "{POD_WORK}" | tail -1; '
                        f'du -sb "{POD_WORK}/{MODEL_FOLDER}" 2>/dev/null | cut -f1', timeout=25)
    lines = result.stdout.decode(errors='replace').split('\n')
    card = lines[0].strip()
    if not card or 'failed' in card.lower() or card.count(',') < 3:
        raise ValueError('PodでNVIDIAのGPUを確認できませんでした。')
    name, vram, cap, driver = (part.strip() for part in card.rsplit(',', 3))
    if cap not in ARCHS or UNSUPPORTED.search(name):
        raise ValueError(f'{name}（compute {cap}）は Strata の Qwen4 用エンジンが対応していません。'
                         'RTX 4090・5090、L4・L40S、RTX A6000・PRO 6000 などを選んでください。')
    if float(vram) / 1024 < MIN_VRAM_GB - .5:
        raise ValueError(f'{TITLE}にはVRAM {MIN_VRAM_GB} GB以上が要ります（{name}は{float(vram) / 1024:.0f} GB）。')
    version = tuple(int(x) for x in re.findall(r'\d+', driver)[:2])
    if version < MIN_DRIVER:
        raise ValueError(f'Podのドライバー {driver} では Qwen4 用エンジン（CUDA 13）が動きません。'
                         f'{MIN_DRIVER[0]}.{MIN_DRIVER[1]} 以上のPodが要ります。')
    free = int(lines[1].strip()) if len(lines) > 1 and lines[1].strip().isdigit() else 0
    have = int(lines[2].strip()) if len(lines) > 2 and lines[2].strip().isdigit() else 0
    if free + have < DISK_NEEDED:
        raise ValueError(f'Podのディスク空きが{free / 1e9:.0f} GBで、{TITLE}（{SIZE}）と下ごしらえの分を置けません。'
                         'ディスク100 GBで借り直してください。')
    return name.removeprefix('NVIDIA ').removeprefix('GeForce ')


def start(shell, work):
    """Start (or rejoin) the worker. It holds a lock, so a second start does nothing."""
    command = (f'umask 077 && mkdir -p "{work}" && cd "{work}" && cat > worker.sh && '
               '{ setsid nohup sh worker.sh </dev/null >>worker.log 2>&1 & echo $! > worker.pid; }')
    result = run(shell, command, input=worker(work).encode(), timeout=20)
    if result.returncode:
        raise RuntimeError('準備を開始できませんでした。' + result.stderr.decode(errors='replace')[-200:])


def last_line(log):
    """The newest line of a log that redraws progress with carriage returns and colours."""
    text = re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', log)
    lines = [part.strip() for line in text.split('\n') for part in line.split('\r')[-1:]]
    return next((line for line in reversed(lines) if line), '')


def progress(shell, work):
    """(stage, detail) from the worker: install, download, verify, launch, done, failed, or stopped."""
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


def tunnel_command(ssh):
    return [*ssh[:-1], '-oExitOnForwardFailure=yes', '-N', '-L', f'127.0.0.1:{PORT}:127.0.0.1:{POD_PORT}', ssh[-1]]


def tunnel(ssh):
    return subprocess.Popen(tunnel_command(ssh), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def free_port(notify):
    """Make this PC's port free for the tunnel: stop this PC's own Qwen4, refuse anything else."""
    state = status()
    if state['where'] in (LOCAL, APP):
        notify('preparing', f'このPCで動いている Qwen4 を止めます（{PORT}番を借りたGPUにつなぐため）。')
        stop_local()
    elif state['where'] == 'other':
        raise RuntimeError(f'{PORT}番を別のもの（{state["model"] or "不明"}）が使っているので、借りたGPUにつなげません。')
    elif state['where'] == POD:
        raise RuntimeError(f'ほかのトンネルがすでに{PORT}番を借りたGPUにつないでいます。')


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


def connect(stop, notify, pod, ssh):
    """Prepare the model on a Pod, then keep this PC's port tunnelled to it until stopped.

    notify(stage, message): stage is 'preparing', 'ready' or 'failed'."""
    shell, work = ssh, POD_WORK
    current = lambda: not stop.is_set() and gpu.target_settings().get('id') == pod
    forward = None
    try:
        card = preflight(shell)
        label = f'RunPod {card} · {pod}'
        if not current():
            return
        start(shell, work)
        stop.wait(2)  # let the worker take its lock before the first look
        ready, misses = False, 0
        while current():
            try:
                stage, detail = progress(shell, work)
                if stage == 'failed':
                    notify('failed', detail or '準備に失敗しました。')
                    return
                if stage == 'stopped':
                    # The worker ended early (the Pod restarted, for example): start it again.
                    start(shell, work)
                    notify('preparing', '準備をやり直しています。')
                elif stage != 'done':
                    notify('preparing', STAGES.get(stage, '準備しています。') + (f'\n{detail[-160:]}' if detail else ''))
                else:
                    if forward is None or forward.poll() is not None:
                        free_port(notify)
                        forward = tunnel(ssh)
                        stop.attach(forward)
                        ready = False
                        if stop.wait(1.5):
                            break
                        if forward.poll() is not None:
                            raise ConnectionError('SSHのトンネルを開けませんでした。')
                    state = health(timeout=8)
                    if not state or not str(state.get('model')).startswith(FAMILY):
                        raise ConnectionError('トンネルの先のサーバーが答えません。')
                    if not state.get('loaded'):
                        notify('preparing', f'借りたGPUで{TITLE}を読み込んでいます。')
                    elif not ready:
                        ready = True
                        notify('ready', label)
                    misses = 0
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
                ready = False
                misses += 1
                if misses == 3:
                    # The server stopped answering: run the worker again. strata launch restarts nothing
                    # that still serves and starts the server again if it is gone.
                    try:
                        run(shell, f'rm -f "{work}/stage"', timeout=12)
                        start(shell, work)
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


# ---------------------------------------------------------------- command line

def main(argv):
    command = argv[1] if len(argv) > 1 else 'status'
    if command in ('status', 'find'):
        found = find()
        if command == 'find' or found['problem']:
            print(f'見つけた設定：{found["config"] or "なし"}\nGGUF：{found["folder"] or "なし"}'
                  + (f'\nこのPCでは動かせません：{found["problem"]}' if found['problem'] else ''))
        state = status()
        print(describe(state))
        if state['loaded'] or command == 'find':
            print(f'話しかける画面：{URL}\nOpenAI 互換 API：{API}（モデル名 {MODEL_ID}、キーなし）')
        return 0
    if command == 'start-local':
        start_local(print)
        print(f'動いています：{URL}')
        return 0
    if command == 'stop-local':
        print('止めました。' if stop_local() else 'このPCの Qwen4 は動いていません。')
        return 0
    print('使い方：strata_ai.py status | find | start-local | stop-local', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv))
