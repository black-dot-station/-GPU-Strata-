"""Run Ternary Bonsai 2.5 27B on the selected Pod and reach its chat page from this PC.

Only the publisher's own files are used, pinned and checked with SHA-256:
- the PrismML llama.cpp fork's release build (the fork carries the ternary kernels the model needs);
- the PTQ1_0 model with its MTP draft head, from PrismML's Hugging Face repository;
- the server settings of the model card's CUDA preset (presets/llama.cpp/mtp-cuda.json).
The server listens on 127.0.0.1 inside the Pod; this PC reaches it through an SSH tunnel.
"""
import http.client
import re
import socket
import subprocess
import threading

import gpu

NAME = 'Ternary Bonsai 2.5 27B'
MIN_VRAM_GB = 12                  # 5.9 GB model + draft head + 16K context used about 8 GB on the GPU
POD_PORT = 18697
OPTION = gpu.PROFILE / 'ai-auto.enabled'
COPIES_FILE = gpu.PROFILE / 'ai-copies'
MAX_COPIES = 3
VRAM_PER_COPY_GB = 10             # one server used about 8 GB; leave room for long answers

BUILD = 'prism-b12128-d7b2896'    # the build the model card's CUDA preset names
ENGINE = (f'https://github.com/PrismML-Eng/llama.cpp/releases/download/{BUILD}/'
          f'llama-{BUILD}-bin-linux-cuda-12.8-x64.tar.gz',
          'd800a807295e73742d4dff7d3aa3a3438d6147882c9b609ef8bacba333bead01')
REVISION = '28a7093cc25bc151cc2b284c5570f12ce343fdcf'
MODEL_FILE = 'Ternary-Bonsai-2.5-27B-PTQ1_0-mtp.gguf'
MODEL = (f'https://huggingface.co/prism-ml/Ternary-Bonsai-2.5-27B-GGUF/resolve/{REVISION}/{MODEL_FILE}',
         'e0fc5f3d47b9c926d52677d303b19df356a2376614b3e1cb9973865fc04ca431')
# The preset's "cuda-datacenter-and-blackwell" command, plus the sampling the model card recommends.
SERVER_ARGS = ('-ngl 99 -fa on -c 16384 -np 1 --spec-type draft-mtp --spec-draft-n-min 0 --spec-draft-n-max 3 '
               '--spec-draft-p-min 0.1 --min-p 0 --temp 1.0 --top-p 0.95 --top-k 20')

WORK = '$HOME/.runpod-ai'
WORKER = f"""set -u
umask 077
cd "{WORK}"
exec 9>worker.lock
flock -n 9 || exit 0
stage() {{ printf '%s\\n' "$1" > stage.tmp && mv stage.tmp stage; }}
fail() {{ stage failed; printf '%s\\n' "$1" > error; exit 1; }}
fetch() {{  # url file sha256
  if [ -f "$2" ] && echo "$3  $2" | sha256sum -c --status; then return 0; fi
  curl -fL --retry 3 -C - --progress-bar -o "$2.part" "$1" || fail "ダウンロードに失敗しました（$2）。"
  echo "$3  $2.part" | sha256sum -c --status || {{ rm -f "$2.part"; fail "ファイルの照合に失敗しました（$2）。"; }}
  mv "$2.part" "$2"
}}
healthy() {{ curl -fs --max-time 3 http://127.0.0.1:$1/health >/dev/null; }}
all_healthy() {{ i=0; while [ $i -lt "$COPIES" ]; do healthy $(({POD_PORT} + i)) || return 1; i=$((i + 1)); done; }}
COPIES=${{COPIES:-1}}
rm -f error
# Copies beyond the chosen number are stopped.
for p in $(seq $(({POD_PORT} + COPIES)) $(({POD_PORT} + {MAX_COPIES} - 1))); do pkill -f -- "--port $p " 2>/dev/null; done
if all_healthy; then stage done; exit 0; fi
stage engine
fetch {ENGINE[0]} engine.tar.gz {ENGINE[1]}
if [ ! -x bin/llama-server ]; then
  rm -rf bin && mkdir bin && tar -xzf engine.tar.gz -C bin --strip-components=1 || fail "llama.cppを展開できませんでした。"
fi
stage model
fetch {MODEL[0]} {MODEL_FILE} {MODEL[1]}
stage start
# Every copy maps the same model file: the disk holds it once and the page cache feeds each GPU load from RAM.
i=0
while [ $i -lt "$COPIES" ]; do
  p=$(({POD_PORT} + i))
  if ! healthy $p; then
    LD_LIBRARY_PATH="$PWD/bin" setsid nohup bin/llama-server -m {MODEL_FILE} --host 127.0.0.1 --port $p \\
      {SERVER_ARGS} </dev/null >server-$p.log 2>&1 &
  fi
  i=$((i + 1))
done
n=0
while ! all_healthy; do
  n=$((n + 1))
  [ $n -gt 120 ] && fail "サーバーが起動しませんでした。$(tail -q -n 2 server-*.log | tr '\\n' ' ')"
  sleep 2
done
stage done
"""
STAGES = {'engine': 'PrismML版のllama.cppをダウンロードしています。',
          'model': f'{NAME}（約6 GB）をダウンロードしています。',
          'start': 'GPUにモデルを読み込んでいます。'}


def copies():
    try:
        return max(1, min(MAX_COPIES, int(COPIES_FILE.read_text())))
    except (OSError, ValueError):
        return 1


def save_copies(n):
    gpu.atomic_write(COPIES_FILE, str(max(1, min(MAX_COPIES, int(n)))))


def run(ssh, command, *, input=None, timeout=20):
    result = subprocess.run(ssh + [command], input=input, capture_output=True, timeout=timeout)
    if result.returncode == 255:
        raise ConnectionError('PodへのSSH接続を待っています。')
    return result


def preflight(ssh, count=1):
    result = run(ssh, 'nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits | head -1', timeout=25)
    line = result.stdout.decode(errors='replace').strip()
    if not line or 'failed' in line.lower() or ',' not in line:
        raise ValueError('PodでNVIDIAのGPUを確認できませんでした。')
    vram = int(float(line.rsplit(',', 1)[1])) / 1000
    if vram < MIN_VRAM_GB:
        raise ValueError(f'{NAME}にはVRAM {MIN_VRAM_GB} GB以上のNVIDIA GPUが必要です。')
    if count > 1 and vram < VRAM_PER_COPY_GB * count:
        raise ValueError(f'{count}つ同時に動かすにはVRAM約{VRAM_PER_COPY_GB * count} GBが必要です（このGPUは{vram:.0f} GB）。'
                         '同時に動かす数を減らしてください。')


def start(ssh, count=1):
    """Start (or rejoin) the Pod's worker. It holds a lock, so a second start does nothing."""
    command = (f'umask 077 && mkdir -p "{WORK}" && cd "{WORK}" && cat > worker.sh && '
               f'{{ COPIES={int(count)} setsid nohup sh worker.sh </dev/null >>worker.log 2>&1 & }}')
    result = run(ssh, command, input=WORKER.encode(), timeout=20)
    if result.returncode:
        raise RuntimeError('Podで準備を開始できませんでした。' + result.stderr.decode(errors='replace')[-200:])


def last_line(log):
    """The newest line of a log that redraws progress with carriage returns and colours."""
    text = re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', log)
    lines = [line.split('\r')[-1].strip() for line in text.split('\n')]
    return next((line for line in reversed(lines) if line), '')


def progress(ssh):
    """(stage, detail): engine, model, start, done, failed, or stopped (the worker is gone before done)."""
    result = run(ssh, f'cd "{WORK}" 2>/dev/null || exit 4; cat stage 2>/dev/null; echo; cat error 2>/dev/null; echo "--"; '
                      'tail -c 2000 worker.log 2>/dev/null; echo; flock -n worker.lock true && echo "#idle"', timeout=15)
    if result.returncode == 4:
        return 'stopped', ''
    head, _, log = result.stdout.decode(errors='replace').partition('\n--\n')
    stage, _, error = head.partition('\n')
    log = log.rstrip()
    idle = log.endswith('#idle')
    log = log.removesuffix('#idle')
    stage = stage.strip()
    if stage == 'failed':
        return 'failed', error.strip() or last_line(log)
    if idle and stage != 'done':
        return 'stopped', ''
    detail = last_line(log)
    return stage or 'engine', detail if '%' in detail else ''


def local_port(folder, index=0):
    """A fixed local port per Pod and copy, so each chat page keeps its saved conversations across reconnects."""
    saved = folder / ('ai-port' if index == 0 else f'ai-port-{index + 1}')
    if saved.is_file():
        port = int(saved.read_text())
        if 1024 <= port <= 65535:
            return port
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    gpu.atomic_write(saved, str(port))
    return port


def tunnel(ssh, port, remote_port):
    return subprocess.Popen([*ssh[:-1], '-oExitOnForwardFailure=yes', '-N',
                             '-L', f'127.0.0.1:{port}:127.0.0.1:{remote_port}', ssh[-1]],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def healthy(port):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=6)
    try:
        conn.request('GET', '/health')
        return conn.getresponse().status == 200
    finally:
        conn.close()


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


def connect(pod, ssh, folder, stop, notify):
    """Prepare the Pod, then keep the tunnel to its chat page open until stopped.

    notify(stage, message): stage is 'preparing', 'ready' (message = the local URLs, one per copy) or 'failed'."""
    count = copies()
    forwards = [None] * count
    current = lambda: not stop.is_set() and gpu.target_settings().get('id') == pod
    try:
        preflight(ssh, count)
        start(ssh, count)
        stop.wait(2)  # let the worker take its lock before the first look
        ports = [local_port(folder, i) for i in range(count)]
        ready, misses, stage = False, 0, None
        while current():
            try:
                stage, detail = progress(ssh)
                if stage == 'failed':
                    notify('failed', detail or 'Podでの準備に失敗しました。')
                    return
                if stage == 'stopped':
                    start(ssh, count)  # the worker ended early (the Pod restarted, for example)
                    notify('preparing', '準備をやり直しています。')
                elif stage != 'done':
                    notify('preparing', STAGES.get(stage, '準備しています。') + (f'　{detail}' if detail else ''))
                else:
                    for i, port in enumerate(ports):
                        if forwards[i] is None or forwards[i].poll() is not None:
                            forwards[i] = tunnel(ssh, port, POD_PORT + i)
                            stop.attach(forwards[i])
                            ready = False
                    if not ready and stop.wait(1.5):
                        break
                    for i, port in enumerate(ports):
                        if forwards[i].poll() is not None:
                            raise ConnectionError('SSHの転送を開始できませんでした。')
                        if not healthy(port):
                            raise ConnectionError('サーバーが応答しません。')
                    misses = 0
                    if not ready:
                        ready = True
                        notify('ready', [f'http://127.0.0.1:{port}/' for port in ports])
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
                if ready:
                    notify('preparing', f'接続を確認しています。{error}'[:200])
                ready = False
                misses += 1
                if misses == 3 and stage == 'done':
                    # The server stopped answering: run the worker again, which restarts it.
                    try:
                        run(ssh, f'rm -f "{WORK}/stage"', timeout=12)
                        start(ssh, count)
                    except (OSError, RuntimeError, subprocess.TimeoutExpired):
                        pass
            stop.wait(20 if ready else 4)
    except Exception as error:
        notify('failed', str(error)[:220])
    finally:
        for forward in forwards:
            if forward is not None and forward.poll() is None:
                forward.terminate()
                try:
                    forward.wait(3)
                except subprocess.TimeoutExpired:
                    forward.kill()
