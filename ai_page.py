"""The AI page: prepares Ternary Bonsai 2.5 27B on the selected Pod and shows its chat page."""
import threading
from urllib.parse import urlsplit

import ai_remote as remote
import gpu
import inventory
from pod_web import Gio, GLib, Gtk, WebKit

CHAT_DATA = gpu.PROFILE / 'ai-chat'


class AIPage(Gtk.Box):
    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.pod = self.cancel = self.chats = None
        self.views, self.origins = [], set()
        self.session = None
        self.generation = 0
        self.closed = False
        bar = Gtk.Box(spacing=10, margin_start=14, margin_end=14, margin_top=6)
        self.indicator = Gtk.Label(label='GPU未接続', xalign=0, hexpand=True)
        self.indicator.add_css_class('heading')
        bar.append(self.indicator)
        self.auto = Gtk.CheckButton(label='GPUを起動したら自動で準備')
        self.auto.set_active(remote.OPTION.exists())
        self.auto.connect('toggled', self.preference)
        bar.append(self.auto)
        bar.append(Gtk.Label(label='同時に動かす数'))
        self.copies = Gtk.DropDown.new_from_strings([str(n) for n in range(1, remote.MAX_COPIES + 1)])
        self.copies.set_selected(remote.copies() - 1)
        self.copies.set_tooltip_text('同じモデルを複数起動して、別々の作業に同時に使えます。'
                                     'モデルファイルは1つを共有するので、ディスクは増えません。1つあたりVRAM約8 GBを使います。')
        self.copies.connect('notify::selected', self.copies_changed)
        bar.append(self.copies)
        self.setup_btn = Gtk.Button(label='AIセットアップ')
        self.setup_btn.add_css_class('suggested-action')
        self.setup_btn.connect('clicked', lambda _: self.activate(retry=True))
        bar.append(self.setup_btn)
        self.append(bar)
        self.pages = Gtk.Stack(vexpand=True, hexpand=True)
        status = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_start=24, margin_end=24, margin_top=12)
        about = Gtk.Label(xalign=0, wrap=True, label=(
            f'選んだPodで、PrismMLの {remote.NAME}（約6 GB）を、PrismML版のllama.cppで動かします。'
            f'VRAM {remote.MIN_VRAM_GB} GB以上のNVIDIA GPUで使えます。準備には数分かかります。'))
        about.add_css_class('dim-label')
        status.append(about)
        self.note = Gtk.Label(xalign=0, wrap=True, selectable=True,
                              label='「GPU一覧・予約」でGPUを選び、「AIセットアップ」を押してください。')
        status.append(self.note)
        self.pages.add_named(status, 'status')
        self.append(self.pages)

    # ---------------------------------------------------------------- state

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

    def copies_changed(self, dropdown, _param):
        remote.save_copies(dropdown.get_selected() + 1)
        if self.pod:
            self.activate(retry=True)

    def reset(self):
        self.generation += 1
        if self.cancel:
            self.cancel.set()
        self.cancel = self.pod = None
        self.indicator.set_text('GPU未接続')
        self.setup_btn.set_sensitive(True)
        self.pages.set_visible_child_name('status')
        for view in self.views:
            view.stop_loading()
        if self.chats:
            self.pages.remove(self.chats)
        self.chats, self.views, self.origins = None, [], set()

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
        if inventory.ai_candidate(target) is False:
            self.note.set_text(f'「GPU一覧・予約」でVRAM {remote.MIN_VRAM_GB} GB以上のNVIDIA GPUを1枚選んでください。')
            return
        if not retry and not self.auto.get_active():
            self.note.set_text(f'「AIセットアップ」を押すと、Podで{remote.NAME}を準備します。')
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
        generation, folder = self.generation, gpu.STORE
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
                remote.connect(pod, ssh, folder, cancel, notify)
            except Exception as error:
                notify('failed', str(error)[:220])
        threading.Thread(target=run, daemon=True).start()

    def update_state(self, generation, stage, value):
        if generation != self.generation or self.closed:
            return False
        model = gpu.target_settings().get('model') or 'GPU'
        if stage == 'ready':
            self.setup_btn.set_sensitive(True)
            self.indicator.set_text(f'○　{model}　·　{remote.NAME}')
            self.show_chat(value)
        elif stage == 'failed':
            self.setup_btn.set_sensitive(True)
            self.indicator.set_text('準備できませんでした')
            self.note.set_text(value)
            self.pages.set_visible_child_name('status')
        else:
            self.indicator.set_text(f'準備中　{model}')
            self.note.set_text(value)
            if self.chats is None:
                self.pages.set_visible_child_name('status')
        return False

    # ---------------------------------------------------------------- the chat page

    def show_chat(self, urls):
        if self.session is None:
            # Conversations live in the page's own storage (one per copy); keep them between app starts.
            CHAT_DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.session = WebKit.NetworkSession.new(str(CHAT_DATA / 'data'), str(CHAT_DATA / 'cache'))
        if self.chats is None or len(self.views) != len(urls):
            if self.chats:
                self.pages.remove(self.chats)
            self.chats = Gtk.Box(spacing=6, homogeneous=True)
            self.views = []
            for index in range(len(urls)):
                column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
                if len(urls) > 1:
                    title = Gtk.Label(label=f'{index + 1}つ目', xalign=0, margin_start=8)
                    title.add_css_class('dim-label')
                    column.append(title)
                view = WebKit.WebView(network_session=self.session, vexpand=True, hexpand=True)
                view.connect('decide-policy', self.navigation)
                view.connect('load-failed', self.load_failed)
                column.append(view)
                self.chats.append(column)
                self.views.append(view)
            self.pages.add_named(self.chats, 'chat')
        self.origins = {urlsplit(url).netloc for url in urls}
        self.pages.set_visible_child_name('chat')
        for view, url in zip(self.views, urls):
            view.load_uri(url)

    def navigation(self, view, decision, kind):
        if kind in (WebKit.PolicyDecisionType.NAVIGATION_ACTION, WebKit.PolicyDecisionType.NEW_WINDOW_ACTION):
            url = urlsplit(decision.get_navigation_action().get_request().get_uri())
            if url.scheme != 'http' or url.netloc not in self.origins:
                decision.ignore()
                if url.scheme == 'https':   # links in answers open in the normal browser
                    Gio.AppInfo.launch_default_for_uri(url.geturl(), None)
                return True
        return False

    def load_failed(self, view, event, uri, error):
        if view in self.views and not error.matches(Gio.io_error_quark(), Gio.IOErrorEnum.CANCELLED):
            self.note.set_text('チャット画面に接続できませんでした。「AIセットアップ」で再接続できます。')
            self.pages.set_visible_child_name('status')
        return False
