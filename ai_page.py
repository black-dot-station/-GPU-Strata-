"""The AI page: runs Inkling 2 Mini SQ-10 with the official Strata on the selected Pod or on this PC."""
import threading

import gpu
import inventory
import strata_ai as ai
from pod_web import GLib, Gtk

PLACES = (ai.POD, ai.LOCAL)


class AIPage(Gtk.Box):
    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                         margin_start=24, margin_end=24, margin_top=18, margin_bottom=18)
        self.pod = self.cancel = None
        self.place = self.warning = None
        self.local_on = False
        self.generation = 0
        self.closed = False
        self.indicator = Gtk.Label(label='未接続', xalign=0)
        self.indicator.add_css_class('title-3')
        self.append(self.indicator)
        about = Gtk.Label(xalign=0, wrap=True, label=(
            f'{ai.TITLE}（{ai.SIZE}）を、Strata公式のインストーラーと strata launch で動かします。'
            'このPCのStrataアプリに接続を追加するので、チャットはStrataの画面で行います。'
            f'VRAM {ai.MIN_VRAM_GB} GB以上のNVIDIA GPUで動きます。'))
        about.add_css_class('dim-label')
        self.append(about)
        row = Gtk.Box(spacing=8)
        row.append(Gtk.Label(label='動かす場所'))
        self.where = Gtk.DropDown.new_from_strings(['借りたGPU（RunPodのPod）', 'このPCのGPU'])
        self.where.set_selected(PLACES.index(ai.where()))
        self.where.connect('notify::selected', self.place_changed)
        row.append(self.where)
        self.append(row)
        self.auto = Gtk.CheckButton(label='借りたGPUを起動したら自動で準備する')
        self.auto.set_active(ai.OPTION.exists())
        self.auto.connect('toggled', self.preference)
        self.append(self.auto)
        self.pod_hint = Gtk.Label(xalign=0, wrap=True, label=(
            '借りたGPUで使うときは、「Podの電源・状態」の「使っていないGPUを自動停止」が、チャットの合間（GPUをほとんど使わない時間）も'
            '数えます。考えながら使うときは、自動停止をオフにするか時間を長くしてください。止まるとPodのディスクが消え、次は約11 GBを'
            'ダウンロードし直します。'))
        self.pod_hint.add_css_class('dim-label')
        self.append(self.pod_hint)
        buttons = Gtk.Box(spacing=8)
        self.setup_btn = Gtk.Button(label='AIセットアップ')
        self.setup_btn.add_css_class('suggested-action')
        self.setup_btn.connect('clicked', lambda _: self.activate(retry=True))
        buttons.append(self.setup_btn)
        self.open_btn = Gtk.Button(label='Strataを開く')
        self.open_btn.connect('clicked', lambda _: self.open_app())
        buttons.append(self.open_btn)
        self.stop_btn = Gtk.Button(label='このPCのAIを止める')
        self.stop_btn.connect('clicked', lambda _: self.stop_local())
        buttons.append(self.stop_btn)
        self.append(buttons)
        self.note = Gtk.Label(xalign=0, wrap=True, selectable=True, valign=Gtk.Align.START, vexpand=True)
        self.append(self.note)
        self.place_changed(save=False)
        self.check_local()

    def chosen(self):
        return PLACES[self.where.get_selected()]

    def place_changed(self, *_, save=True):
        place = self.chosen()
        if save:
            try:
                ai.save_where(place)
            except OSError:
                pass
        self.auto.set_visible(place == ai.POD)
        self.pod_hint.set_visible(place == ai.POD)
        self.stop_btn.set_visible(place == ai.LOCAL or self.local_on)
        if self.place and self.place != place:
            self.reset()
        self.note.set_text('「AIセットアップ」を押すと準備します。' if place == ai.LOCAL else
                           f'「GPU一覧・予約」でVRAM {ai.MIN_VRAM_GB} GB以上のNVIDIA GPUを選び、「AIセットアップ」を押してください。')

    def setup(self):
        self.activate(retry=True)

    def wants_auto(self):
        return self.chosen() == ai.POD and self.auto.get_active()

    def working(self):
        """True while a Pod is being prepared, which takes minutes with almost no GPU use."""
        return not self.closed and self.pod is not None and not self.setup_btn.get_sensitive()

    def preference(self, button):
        if button.get_active():
            ai.OPTION.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            ai.OPTION.touch(mode=0o600)
        else:
            ai.OPTION.unlink(missing_ok=True)

    def background(self, button, work, failure):
        button.set_sensitive(False)
        def run():
            try:
                work()
                message = None
            except Exception as exc:
                message = f'{failure}{exc}'
            GLib.idle_add(done, message)
        def done(message):
            button.set_sensitive(True)
            if message:
                self.note.set_text(message)
            return False
        threading.Thread(target=run, daemon=True).start()

    def open_app(self):
        def work():
            ai.open_app(lambda message: GLib.idle_add(self.note.set_text, message))
            ai.show_app()
        self.background(self.open_btn, work, 'Strataアプリを開けませんでした。')

    def check_local(self):
        """Show whether a model already runs on this PC (it keeps running after this app closes)."""
        def work():
            try:
                port = ai.local_running()
            except Exception:
                port = None
            GLib.idle_add(self.show_local, port)
        threading.Thread(target=work, daemon=True).start()

    def show_local(self, port):
        self.local_on = bool(port)
        self.stop_btn.set_visible(self.chosen() == ai.LOCAL or self.local_on)
        if self.place is None and not self.closed:
            self.indicator.set_text('○　このPCで動いています' if self.local_on else '未接続')
        return False

    def stop_local(self):
        if self.place == ai.LOCAL:
            self.reset()  # the watcher would start the server again
        self.note.set_text('このPCのAIを止めています。')
        def work():
            ai.stop_local()
            GLib.idle_add(self.note.set_text, 'このPCのAIを止めました。GPUのメモリは空いています。')
            GLib.idle_add(self.show_local, None)
        self.background(self.stop_btn, work, 'このPCのAIを止められませんでした。')

    def reset(self):
        self.generation += 1
        if self.cancel:
            self.cancel.set()
        self.cancel = self.pod = self.place = self.warning = None
        self.indicator.set_text('○　このPCで動いています' if self.local_on else '未接続')
        self.setup_btn.set_sensitive(True)

    def pod_gone(self):
        """The Pod stopped, changed or its account signed out: a model running on this PC is not affected."""
        if self.place == ai.POD:
            self.reset()

    def shutdown(self):
        self.closed = True
        self.reset()

    def activate(self, retry=False):
        if self.closed:
            return
        place = self.chosen()
        if place == ai.LOCAL:
            if retry:
                self.start(place)
            elif self.place is None:
                self.check_local()
            return
        target = gpu.target_settings()
        if self.cancel and target.get('id') == self.pod and not retry:
            return
        self.reset()
        if inventory.ai_candidate(target) is False:
            self.note.set_text(f'「GPU一覧・予約」でVRAM {ai.MIN_VRAM_GB} GB以上のNVIDIA GPUを1枚選んでください。')
            return
        if not retry and not self.auto.get_active():
            self.note.set_text('「AIセットアップ」を押すと、Podで準備します。')
            return
        self.start(place, target)

    def start(self, place, target=None):
        self.reset()
        self.place = place
        if place == ai.POD:
            gpu.reload_target()
            self.pod = pod = target['id']
            try:
                ssh = gpu.ssh()
            except ValueError as exc:
                self.note.set_text(str(exc))
                return
        self.setup_btn.set_sensitive(False)
        self.indicator.set_text('準備中')
        self.note.set_text('状態を確認しています。')
        self.cancel = cancel = ai.Stop()
        generation = self.generation
        def notify(stage, message):
            GLib.idle_add(self.update_state, generation, stage, message)
        def run():
            try:
                if place == ai.LOCAL:
                    ai.connect(cancel, notify)
                    return
                state = gpu.rest(gpu.load_key(), '/v2/pods/' + pod)
                if state.get('id') != pod or state.get('status') != 'RUNNING':
                    notify('failed', 'Podは稼働していません。「Podの電源・状態」から起動できます。')
                    return
                if not state.get('gpu') or gpu.address_changed(state):
                    notify('failed', 'PodのSSH接続が準備できてから、もう一度「AIセットアップ」を押してください。')
                    return
                ai.connect(cancel, notify, pod, ssh, gpu.STORE)
            except Exception as error:
                notify('failed', str(error)[:220])
        threading.Thread(target=run, daemon=True).start()

    def update_state(self, generation, stage, value):
        if generation != self.generation or self.closed:
            return False
        if stage == 'warning':
            self.warning = value
            return False
        after = f'\n\n{self.warning}' if self.warning else ''
        if stage == 'ready':
            self.setup_btn.set_sensitive(True)
            if self.place == ai.LOCAL:
                self.show_local(True)
            self.indicator.set_text('○　接続済み')
            self.note.set_text(f'Strataアプリに「{value}」の接続を追加しました。「Strataを開く」を押し、'
                               'チャットのモデル選択でこの接続を選んでください。\nこのアプリを開いている間、接続を保ちます。' + after)
        elif stage == 'failed':
            self.setup_btn.set_sensitive(True)
            self.indicator.set_text('準備できませんでした')
            self.note.set_text(value + after)
        else:
            self.indicator.set_text('準備中')
            self.note.set_text(value + after)
        return False
