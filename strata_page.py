"""The Strata page: prepares the official Strata on the selected Pod and connects this PC's official app to it."""
import threading

import gpu
import inventory
import strata_remote as remote
from pod_web import GLib, Gtk


class StrataPage(Gtk.Box):
    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                         margin_start=24, margin_end=24, margin_top=18, margin_bottom=18)
        self.pod = self.cancel = None
        self.generation = 0
        self.closed = False
        self.indicator = Gtk.Label(label='GPU未接続', xalign=0)
        self.indicator.add_css_class('title-3')
        self.append(self.indicator)
        about = Gtk.Label(xalign=0, wrap=True, label=(
            f'選んだPodで、本家Strataの公式インストーラーと strata launch を使って {remote.MODEL_TITLE} を動かします。'
            'このPCの本家Strataアプリに「RunPod」の接続を追加するので、チャットはStrataの画面で行います。'))
        about.add_css_class('dim-label')
        self.append(about)
        self.auto = Gtk.CheckButton(label=f'VRAM {remote.MIN_VRAM_GB} GB以上のNVIDIA GPUを起動したら自動で準備する')
        self.auto.set_active(remote.OPTION.exists())
        self.auto.connect('toggled', self.preference)
        self.append(self.auto)
        buttons = Gtk.Box(spacing=8)
        self.setup_btn = Gtk.Button(label='AIセットアップ')
        self.setup_btn.add_css_class('suggested-action')
        self.setup_btn.connect('clicked', lambda _: self.activate(retry=True))
        buttons.append(self.setup_btn)
        self.open_btn = Gtk.Button(label='Strataを開く')
        self.open_btn.connect('clicked', lambda _: self.open_app())
        buttons.append(self.open_btn)
        self.append(buttons)
        self.note = Gtk.Label(xalign=0, wrap=True, selectable=True, valign=Gtk.Align.START, vexpand=True,
                              label='「GPU一覧・予約」でVRAM 24 GB以上のNVIDIA GPUを選んでください。')
        self.append(self.note)

    def setup(self):
        self.activate(retry=True)

    def working(self):
        """True while the Pod is being prepared, which takes minutes with almost no GPU use."""
        return not self.closed and self.cancel is not None and not self.setup_btn.get_sensitive()

    def preference(self, button):
        if button.get_active():
            remote.OPTION.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            remote.OPTION.touch(mode=0o600)
        else:
            remote.OPTION.unlink(missing_ok=True)

    def open_app(self):
        self.open_btn.set_sensitive(False)
        def work():
            try:
                remote.open_app(lambda message: GLib.idle_add(self.note.set_text, message))
                remote.show_app()
                message = None
            except Exception as exc:
                message = f'本家Strataを開けませんでした。{exc}'
            GLib.idle_add(done, message)
        def done(message):
            self.open_btn.set_sensitive(True)
            if message:
                self.note.set_text(message)
            return False
        threading.Thread(target=work, daemon=True).start()

    def reset(self):
        self.generation += 1
        if self.cancel:
            self.cancel.set()
        self.cancel = self.pod = None
        self.indicator.set_text('GPU未接続')
        self.setup_btn.set_sensitive(True)

    def shutdown(self):
        self.closed = True
        self.reset()

    def activate(self, retry=False):
        if self.closed:
            return
        target = gpu.target_settings()
        if self.cancel and target.get('id') == self.pod and not retry:
            return
        self.reset()
        if inventory.strata_candidate(target) is False:
            self.note.set_text('「GPU一覧・予約」でVRAM 24 GB以上のNVIDIA GPUを1枚選んでください。')
            return
        if not retry and not self.auto.get_active():
            self.note.set_text('「AIセットアップ」を押すと、Podで本家Strataを準備します。')
            return
        gpu.reload_target()
        self.pod = pod = target['id']
        try:
            ssh = gpu.ssh()
        except ValueError as exc:
            self.note.set_text(str(exc))
            return
        self.setup_btn.set_sensitive(False)
        self.indicator.set_text('準備中')
        self.note.set_text('Podの状態を確認しています。')
        self.cancel = cancel = remote.Stop()
        generation, folder, name = self.generation, gpu.STORE, target.get('model') or 'GPU'
        def notify(stage, message):
            GLib.idle_add(self.update_state, generation, stage, message)
        def run():
            try:
                state = gpu.rest(gpu.load_key(), '/v2/pods/' + pod)
                if state.get('id') != pod or state.get('status') != 'RUNNING':
                    notify('failed', 'Podは稼働していません。「Podの電源・状態」から起動できます。')
                    return
                if not state.get('gpu') or gpu.address_changed(state):
                    notify('failed', 'PodのSSH接続が準備できてから、もう一度「AIセットアップ」を押してください。')
                    return
                remote.connect(pod, name, ssh, folder, cancel, notify)
            except Exception as error:
                notify('failed', str(error)[:220])
        threading.Thread(target=run, daemon=True).start()

    def update_state(self, generation, stage, value):
        if generation != self.generation or self.closed:
            return False
        model = gpu.target_settings().get('model') or 'GPU'
        if stage == 'ready':
            self.setup_btn.set_sensitive(True)
            self.indicator.set_text(f'○　{model}　·　接続済み')
            self.note.set_text(f'本家Strataに「{value}」を追加しました。「Strataを開く」を押し、'
                               'チャットのモデル選択でこの接続を選んでください。\nこのアプリを開いている間、Podへの接続を保ちます。')
        elif stage == 'failed':
            self.setup_btn.set_sensitive(True)
            self.indicator.set_text('準備できませんでした')
            self.note.set_text(value)
        else:
            self.indicator.set_text(f'準備中　{model}')
            self.note.set_text(value)
        return False
