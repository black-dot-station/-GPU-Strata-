"""The AI page: runs Qwen4-35B-A3B (huihui-ai's abliterated UD-IQ3_XXS) with Strata on this PC or on the selected Pod.

Either way the chat page and the OpenAI-compatible API are at http://127.0.0.1:<port>/ on this PC, the port and
model name being those of the run config the user made in Strata (found with Strata's own tools).

Below the controls: how to connect, the inspection (has anything the app relies on changed since last time?)
and the activity log."""
import threading
import time

import checks
import gpu
import inventory
import setup_ai
import strata_ai as ai
from pod_web import GLib, Gtk
from gi.repository import Gdk, Pango

PLACES = (ai.LOCAL, ai.POD)

CSS = """
.aihero { background: #153b33; color: #f3faf6; border-radius: 17px; padding: 18px 22px; }
.aihero .subtitle { color: #b5d7c6; }
.aistate { font-size: 23px; font-weight: 750; }
.aidot { font-size: 21px; font-weight: bold; }
.dot-on { color: #7fe0a0; }
.dot-busy { color: #f2c66d; }
.dot-warn { color: #ffb48a; }
.dot-off { color: #8fa79c; }
.aihero button { background: rgba(255,255,255,0.13); color: #f3faf6; border: none; padding: 7px 14px; }
.aihero button:hover { background: rgba(255,255,255,0.22); }
.aihero button.lead { background: #8fdcae; color: #0f2e25; font-weight: bold; }
.aihero button.lead:hover { background: #a6e8c0; }
.aihero button:disabled { opacity: 0.45; }
.placecard { padding: 11px 14px; border-radius: 12px; background: #f7faf7; border: 1px solid #d3ddd5; color: #172f2a; }
.placecard:hover { background: #eef5f0; }
.placecard:checked { background: #e1f1e6; border: 2px solid #28764f; color: #123b2c; }
.placetitle { font-weight: bold; font-size: 15px; }
.aikey { color: #526b61; }
.aival { font-family: monospace; font-size: 13px; }
.checkrow { padding: 5px 0; border-bottom: 1px solid #edf2ee; }
.mark { font-weight: bold; font-size: 15px; min-width: 18px; }
.mark-ok { color: #097244; }
.mark-warn { color: #a86b00; }
.mark-bad { color: #b3261e; }
.mark-info { color: #7a8f86; }
.changed { background: #fff0c2; color: #6b4b00; border-radius: 6px; padding: 1px 7px; font-size: 12px; font-weight: bold; }
.sum-ok { color: #097244; font-weight: bold; }
.sum-warn { color: #8a5a00; font-weight: bold; }
.sum-bad { color: #b3261e; font-weight: bold; }
.ailog { font-family: monospace; font-size: 12px; color: #233c32; }
.ainote { margin: 0; }
"""
_css_loaded = False


def load_css():
    global _css_loaded
    display = Gdk.Display.get_default()
    if _css_loaded or display is None:
        return
    provider = Gtk.CssProvider()
    provider.load_from_string(CSS)
    Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
    _css_loaded = True


def text(value='', *styles, wrap=True, selectable=False, xalign=0):
    label = Gtk.Label(label=value, xalign=xalign, wrap=wrap, selectable=selectable)
    label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)   # long paths and URLs wrap too
    for style in styles:
        label.add_css_class(style)
    return label


class Note(Gtk.Box):
    """The message box: hidden while empty, and each new message goes to the activity log."""
    def __init__(self):
        super().__init__()
        self.add_css_class('rental-guide')
        self.add_css_class('ainote')
        self.label = text(selectable=True)
        self.label.set_hexpand(True)
        self.append(self.label)
        self.set_visible(False)
        self.last = ''

    def set_text(self, value, log=True):
        value = value or ''
        self.label.set_text(value)
        self.set_visible(bool(value))
        first = value.split('\n')[0]
        if log and first and first != self.last:
            checks.log(first)
        self.last = first
        return False

    def get_text(self):
        return self.label.get_text()


class AIPage(Gtk.Box):
    def __init__(self):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        load_css()
        self.pod = self.cancel = None
        self.place = None
        self.pod_label = ''
        self.generation = 0
        self.closed = False
        self.found = None
        self.gpu_name = None
        self.checking = False
        self.preparing = False
        scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.append(scroll)
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                       margin_start=20, margin_end=20, margin_top=8, margin_bottom=20)
        scroll.set_child(page)

        # ---- what runs now
        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        hero.add_css_class('aihero')
        hero.append(text(f'AI · {ai.TITLE}', 'subtitle'))
        row = Gtk.Box(spacing=10)
        self.dot = text('●', 'aidot', 'dot-off', wrap=False)
        self.indicator = text('確かめています', 'aistate')
        self.indicator.set_hexpand(True)
        row.append(self.dot)
        row.append(self.indicator)
        hero.append(row)
        self.where_line = text('', 'subtitle')
        hero.append(self.where_line)
        buttons = Gtk.Box(spacing=8, margin_top=6)
        self.open_btn = Gtk.Button(label='話しかける画面を開く')
        self.open_btn.add_css_class('lead')
        self.open_btn.connect('clicked', lambda _: ai.open_chat())
        buttons.append(self.open_btn)
        self.stop_btn = Gtk.Button(label='止める')
        self.stop_btn.connect('clicked', lambda _: self.stop())
        buttons.append(self.stop_btn)
        hero.append(buttons)
        page.append(hero)

        # ---- where to run it
        place = self.panel(page, '動かす場所')
        cards = Gtk.Box(spacing=10, homogeneous=True)
        self.local_card, self.local_sub = self.place_card('このPCのGPU', '探しています')
        self.pod_card, self.pod_sub = self.place_card('借りたGPU（RunPod）', '')
        self.pod_card.set_group(self.local_card)
        (self.local_card if ai.where() == ai.LOCAL else self.pod_card).set_active(True)
        self.local_card.connect('toggled', self.place_changed)
        cards.append(self.local_card)
        cards.append(self.pod_card)
        place.append(cards)
        self.place_hint = text('', 'caption', selectable=True)
        place.append(self.place_hint)
        self.auto = Gtk.CheckButton(label='借りたGPUを起動したら自動で準備する（借りた直後から用意を始めます）')
        self.auto.set_active(ai.OPTION.exists())
        self.auto.connect('toggled', self.preference)
        place.append(self.auto)
        start_row = Gtk.Box(spacing=8)
        self.setup_btn = Gtk.Button(label='AIを起動')
        self.setup_btn.add_css_class('action')
        self.setup_btn.connect('clicked', lambda _: self.activate(retry=True))
        start_row.append(self.setup_btn)
        self.prepare_btn = Gtk.Button(label='使えるようにする（導入・一式更新）')
        self.prepare_btn.connect('clicked', lambda _: self.prepare())
        start_row.append(self.prepare_btn)
        place.append(start_row)
        self.prepare_hint = text('', 'caption')
        place.append(self.prepare_hint)
        self.note = Note()
        page.append(self.note)

        # ---- how to connect
        connect = self.panel(page, 'つなぎ方（どちらで動かしても同じ）')
        grid = Gtk.Grid(column_spacing=12, row_spacing=6)
        self.connection = {}
        for row_index, (key, name) in enumerate((('url', '話しかける画面'), ('api', 'OpenAI 互換 API'),
                                                 ('model', 'モデル名'), ('key', 'APIキー'))):
            grid.attach(text(name, 'aikey', wrap=False), 0, row_index, 1, 1)
            value = text('', 'aival', selectable=True)
            value.set_hexpand(True)
            grid.attach(value, 1, row_index, 1, 1)
            self.connection[key] = value
            if key != 'key':
                copy = Gtk.Button(label='コピー', valign=Gtk.Align.CENTER)
                copy.connect('clicked', lambda _, v=value: self.copy(v.get_text()))
                grid.attach(copy, 2, row_index, 1, 1)
        connect.append(grid)

        # ---- inspection
        inspect = self.panel(page, None)
        head = Gtk.Box(spacing=10)
        title = text('点検と更新', 'heading', wrap=False)
        head.append(title)
        self.check_when = text('', 'caption', wrap=False)
        self.check_when.set_hexpand(True)
        head.append(self.check_when)
        self.check_btn = Gtk.Button(label='いま点検する')
        self.check_btn.connect('clicked', lambda _: self.run_checks())
        head.append(self.check_btn)
        inspect.append(head)
        inspect.append(text('Strata・モデルの置き場・RunPod・このPCが、このアプリの作られたときと同じ仕様のままかを確かめ、'
                            '前回と比べて変わったことに印を付けます。読むだけで、何も変えません（入れる・最新にするのは「使えるようにする」です）。前回から1日たつと、'
                            'この画面を開いたときに自動で点検します。', 'caption'))
        self.check_summary = text('', 'sum-ok')
        inspect.append(self.check_summary)
        self.check_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        inspect.append(self.check_list)

        # ---- activity log
        self.log_box = Gtk.Expander(label='これまでの記録（新しい順）')
        self.log_box.connect('notify::expanded', lambda *_: self.show_log())
        self.log_text = text('', 'ailog', selectable=True)
        frame = Gtk.Box()
        frame.add_css_class('output')
        frame.append(self.log_text)
        self.log_box.set_child(frame)
        page.append(self.log_box)

        self.show_found()
        self.place_changed(save=False)
        self.show_checks(*checks.load())
        self.look_for_model()
        self.auto_check()
        GLib.timeout_add_seconds(5, self.refresh)

    # ---------------------------------------------------------------- building blocks

    def panel(self, parent, title):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.add_css_class('panel')
        if title:
            box.append(text(title, 'heading', wrap=False))
        parent.append(box)
        return box

    def place_card(self, title, sub):
        card = Gtk.ToggleButton()
        card.add_css_class('placecard')
        inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        inner.append(text(title, 'placetitle', wrap=False))
        subtitle = text(sub, 'caption')
        inner.append(subtitle)
        card.set_child(inner)
        return card, subtitle

    def copy(self, value):
        self.get_clipboard().set(value)
        self.note.set_text(f'コピーしました：{value}')

    def chosen(self):
        return ai.LOCAL if self.local_card.get_active() else ai.POD

    def choose(self, place):
        (self.local_card if place == ai.LOCAL else self.pod_card).set_active(True)

    def set_indicator(self, value):
        """'○ …' running, '… …' busy, '△ …' a warning, anything else stopped: the dot shows which."""
        kinds = {'○': 'dot-on', '…': 'dot-busy', '△': 'dot-warn'}
        kind = kinds.get(value[:1], 'dot-off')
        for style in kinds.values():
            self.dot.remove_css_class(style)
        self.dot.remove_css_class('dot-off')
        self.dot.add_css_class(kind)
        self.indicator.set_text(value[1:].strip() if value[:1] in kinds else value)

    # ---------------------------------------------------------------- where

    def place_changed(self, *_, save=True):
        place = self.chosen()
        if save:
            try:
                ai.save_where(place)
            except OSError:
                pass
            checks.log(f'動かす場所を「{"このPCのGPU" if place == ai.LOCAL else "借りたGPU"}」にしました。')
        self.auto.set_visible(place == ai.POD)
        found = self.found or {}
        self.local_sub.set_text(found.get('problem') and 'このPCでは動かせません' or
                                (f'{self.gpu_name or "GPU"}・{found["label"]}' if found else '探しています'))
        target = {}
        try:
            target = gpu.target_settings()
        except (OSError, ValueError):
            pass
        pod_name = (target.get('model') or target.get('gpu_id') or '').removeprefix('NVIDIA ').removeprefix('GeForce ')
        self.pod_sub.set_text(f'{pod_name}・{target["id"]}' if target.get('id') else 'Podが選ばれていません')
        if place == ai.LOCAL:
            if found.get('problem'):
                hint = f'このPCでは動かせません：{found["problem"]}'
            elif found:
                hint = (f'Strata に登録した「{found["label"]}」の設定のまま動かします（GGUF：{found["folder"]}）。'
                        '起動と停止は Strata の runtime で行い、台本・アイコン・strata launch・Strataアプリなど、'
                        'ほかの方法で起動したものも見分けて止められます。ほかのAIとは GPU を取り合います。')
            else:
                hint = 'このPCの Strata に登録された設定を探しています（初めは GGUF の sha256 を確かめるので10秒ほどかかります）。'
        else:
            hint = (f'VRAM {ai.MIN_VRAM_GB} GB以上の GPU（RTX 4090・5090、L4・L40S、RTX A6000・PRO 6000 など。'
                    'A100・H100・B200 は Qwen4 用エンジンが対応していません）を「GPU一覧・予約」で借りてから押します。'
                    f'借りてから使えるまで約10分かかります（Pod には毎回なにも無いので、Strata と GGUF（{ai.SIZE}）を同時に用意し、'
                    '下ごしらえしてから読み込みます。その間も課金されます）。下の「自動で準備する」をオンにしておくと、SSH がつながった直後から用意を始めます。'
                    f'Pod に Strata を入れ、同じ GGUF（{ai.SIZE}）を Hugging Face から取って sha256 を照合し、このPCの設定と'
                    f'同じ選び方で起動します。このPCの{ai.PORT}番は SSH のトンネルで Pod につながり、このアプリを開いている間つながります。'
                    'Pod を止めるとディスクが消えるので、次はダウンロードからやり直します。「使っていないGPUを自動停止」は'
                    '会話の合間も数えるので、考えながら使うときはオフにするか時間を長くしてください。')
        self.place_hint.set_text(hint)
        if place == ai.LOCAL:
            self.prepare_hint.set_text(
                '「使えるようにする」は、Strata が無ければ公式インストーラーで入れ、古ければ最新にし（部品も）、'
                f'GGUF（{ai.SIZE}）が無いか違えば Hugging Face から取って sha256 を確かめ、Strata への登録とこのアプリの'
                '設定まで済ませてから起動します。そろっているものはそのまま使うので、何度押しても大丈夫です。sudo は要りません。')
        else:
            self.prepare_hint.set_text(
                '「使えるようにする」は、借りたGPUの Pod に Strata を入れるか最新にし、GGUF を取って起動します'
                '（「AIを起動」と同じ流れです。Pod を止めるとディスクが消えるので、毎回ここから用意します）。')
        unready = place == ai.LOCAL and bool(found.get('problem'))
        for button, lead in ((self.setup_btn, not unready), (self.prepare_btn, unready)):
            (button.add_css_class if lead else button.remove_css_class)('action')
        if self.place and self.place != place:
            self.reset()
        if save:
            self.note.set_text('')

    def look_for_model(self):
        """Find the run config (Strata's model list, the GGUF's sha256) without blocking the window."""
        def work():
            try:
                found = ai.find()
            except Exception as exc:
                found = dict(ai.DEFAULTS, problem=str(exc))
            name = ai.local_gpu_name()
            GLib.idle_add(done, found, name)
        def done(found, name):
            self.found, self.gpu_name = found, (name or '').removeprefix('NVIDIA ').removeprefix('GeForce ') or None
            self.show_found()
            self.place_changed(save=False)
            self.refresh()
            return False
        threading.Thread(target=work, daemon=True).start()

    def show_found(self):
        self.connection['url'].set_text(ai.URL)
        self.connection['api'].set_text(ai.API)
        self.connection['model'].set_text(ai.MODEL_ID)
        self.connection['key'].set_text('なし（このPCの中だけで待ち受けます）')

    def adopt_found(self):
        self.found = dict(ai.FOUND)
        self.show_found()
        return False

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

    # ---------------------------------------------------------------- what runs now

    def refresh(self):
        """Show where the model runs now (this PC, a Pod, or nowhere). Runs every 5 seconds."""
        if self.closed:
            return False
        def work():
            try:
                state = ai.status()
            except Exception:
                state = {'where': None, 'loaded': False, 'model': None}
            GLib.idle_add(self.show_state, state)
        threading.Thread(target=work, daemon=True).start()
        return True

    def show_state(self, state):
        if self.closed:
            return False
        busy = not self.setup_btn.get_sensitive() or self.preparing
        if not (busy and state['where'] is None):
            # While starting, keep the starting text until the server answers.
            self.set_indicator(ai.describe(state, self.pod_label if self.place == ai.POD else ''))
        if state['where'] == ai.LOCAL:
            line = f'このPC・{self.gpu_name or "GPU"}・{ai.URL}'
        elif state['where'] == ai.POD:
            line = f'{self.pod_label or "RunPod"} → このPCの {ai.URL}'
        elif state['where'] == ai.APP:
            line = 'Strataアプリの中で読み込まれています。ここから話すには「止める」を押してから「AIを起動」を押します。'
        elif state['where'] == 'other':
            line = f'{ai.URL} で別のサーバーが答えています。'
        else:
            line = '「動かす場所」を選んで「AIを起動」を押すと動きます。'
        self.where_line.set_text(line)
        self.open_btn.set_sensitive(state['loaded'])
        self.stop_btn.set_sensitive(state['where'] in (ai.LOCAL, ai.POD, ai.APP) or self.cancel is not None)
        if (state['where'], state['loaded']) != getattr(self, 'last_state', None):
            if getattr(self, 'last_state', None) is not None:
                checks.log('いまの状態：' + ai.describe(state, self.pod_label))
            self.last_state = (state['where'], state['loaded'])
        return False

    # ---------------------------------------------------------------- inspection and log

    def auto_check(self):
        _, last = checks.load()
        if not last or time.time() - last > checks.AUTO_AFTER:
            self.run_checks()

    def run_checks(self):
        if self.checking or self.closed:
            return
        self.checking = True
        self.check_btn.set_sensitive(False)
        self.check_when.set_text('点検しています…')
        def work():
            try:
                items, last = checks.check_all()
                GLib.idle_add(self.show_checks, [checks.asdict(i) for i in items], time.time(), last)
            except Exception as exc:
                GLib.idle_add(self.note.set_text, f'点検できませんでした。{exc}')
            GLib.idle_add(done)
        def done():
            self.checking = False
            self.check_btn.set_sensitive(True)
            self.show_log()
            return False
        threading.Thread(target=work, daemon=True).start()

    def show_checks(self, items, when, previous=None):
        if self.closed:
            return False
        rows = [checks.Item(**item) for item in items]
        self.check_when.set_text(f'前回の点検：{checks.ago(when)}' + (f'（その前：{checks.ago(previous)}）' if previous else ''))
        summary = checks.summary(rows) if rows else 'まだ点検していません。「いま点検する」を押してください。'
        self.check_summary.set_text(summary)
        for style in ('sum-ok', 'sum-warn', 'sum-bad'):
            self.check_summary.remove_css_class(style)
        worst = 'bad' if any(r.level == checks.BAD for r in rows) else 'warn' if any(r.level == checks.WARN for r in rows) else 'ok'
        self.check_summary.add_css_class(f'sum-{worst}')
        while (child := self.check_list.get_first_child()) is not None:
            self.check_list.remove(child)
        order = {checks.BAD: 0, checks.WARN: 1}
        grid = Gtk.Grid(column_spacing=10, row_spacing=0)
        for index, item in enumerate(sorted(rows, key=lambda r: (not r.changed, order.get(r.level, 2)))):
            loud = item.changed or item.level in (checks.BAD, checks.WARN)
            mark = text(checks.MARK[item.level], 'mark', f'mark-{item.level}', wrap=False)
            name = text(item.title, 'heading' if loud else 'aikey', wrap=False)
            for label in (mark, name):
                label.set_yalign(0)
            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
            body.set_hexpand(True)
            value = Gtk.Box(spacing=8)
            shown = text(item.value, selectable=True)
            shown.set_hexpand(True)
            value.append(shown)
            if item.changed:
                badge = text('前回から変わった', 'changed', wrap=False)
                badge.set_valign(Gtk.Align.START)
                value.append(badge)
            body.append(value)
            details = [item.detail] if item.detail and loud else []
            if item.changed:
                details.append(f'前回：{item.before}')
            if details:
                body.append(text('\n'.join(details), 'caption', selectable=True))
            elif item.detail:
                body.set_tooltip_text(item.detail)
            for column, widget in enumerate((mark, name, body)):
                widget.add_css_class('checkrow')
                grid.attach(widget, column, index, 1, 1)
        self.check_list.append(grid)
        return False

    def show_log(self):
        if self.log_box.get_expanded():
            lines = checks.recent(120)
            self.log_text.set_text('\n'.join(reversed(lines)) or 'まだ記録はありません。')
        return False

    # ---------------------------------------------------------------- buttons

    def background(self, button, work, failure):
        button.set_sensitive(False)
        def run():
            try:
                message = work()
            except Exception as exc:
                message = f'{failure}{exc}'
            GLib.idle_add(done, message)
        def done(message):
            button.set_sensitive(True)
            if message:
                self.note.set_text(message)
            self.refresh()
            self.show_log()
            return False
        threading.Thread(target=run, daemon=True).start()

    def setup_local(self):
        if (self.found or {}).get('problem'):
            self.prepare()
            return
        self.reset()
        self.place = ai.LOCAL
        self.set_indicator('…　このPCのGPUで起動しています')
        self.cancel = cancel = ai.Stop()
        def work():
            started = ai.start_local(lambda message: GLib.idle_add(self.note.set_text, message), cancel)
            GLib.idle_add(self.adopt_found)
            GLib.idle_add(self.forget_cancel, cancel)
            if started:
                return (f'このPCのGPUで動いています。「話しかける画面を開く」か、API（{ai.API}）で話せます。'
                        'このアプリを閉じても動き続けます。GPUを空けるときは「止める」を押します。')
            return 'やめました。'
        self.background(self.setup_btn, work, '起動できませんでした。')

    def forget_cancel(self, cancel):
        if self.cancel is cancel:
            self.cancel = None
        return False

    def prepare(self):
        """「使えるようにする」: install or update Strata, the GGUF and the registration, then start."""
        if self.preparing or self.closed:
            return
        place = self.chosen()
        if place == ai.POD:
            checks.log('使えるようにする：借りたGPUで用意します。')
            self.activate(retry=True)
            return
        self.reset()
        self.preparing = True
        self.place = ai.LOCAL
        self.set_indicator('…　使えるようにしています')
        self.note.set_text('Strata・モデルのファイル・登録を確かめています。')
        checks.log('使えるようにする：このPCを確かめ、足りないものを入れます。')
        self.cancel = cancel = ai.Stop()
        # Progress (sha256 checks, download percentages) is shown but not logged; the results are.
        say = lambda message: GLib.idle_add(self.note.set_text, message, False)
        def work():
            try:
                done = setup_ai.prepare(say, cancel)
            except setup_ai.Stopped:
                return 'やめました。もう一度押すと、取りかけのファイルの続きから用意します。'
            for line in done:
                checks.log('使えるようにする：' + line)
            GLib.idle_add(self.adopt_found)
            if cancel.is_set():
                return 'やめました。'
            started = ai.start_local(say, cancel)
            GLib.idle_add(self.forget_cancel, cancel)
            summary = ' '.join(done)
            if started:
                return (f'{summary} このPCのGPUで動いています。「話しかける画面を開く」か、API（{ai.API}）で話せます。')
            return f'{summary} 起動はやめました。'
        def finished():
            self.preparing = False
            self.prepare_btn.set_sensitive(True)
            self.look_for_model()
            self.run_checks()
            return False
        self.prepare_btn.set_sensitive(False)
        def run_and_finish():
            try:
                message = work()
            except Exception as exc:
                message = f'使えるようにできませんでした。{exc}'
                checks.log(message)
            GLib.idle_add(self.prepared, message)
            GLib.idle_add(finished)
        self.setup_btn.set_sensitive(False)
        threading.Thread(target=run_and_finish, daemon=True).start()

    def prepared(self, message):
        self.setup_btn.set_sensitive(True)
        self.note.set_text(message)
        self.refresh()
        self.show_log()
        return False

    def stop(self):
        place = ai.status()['where']
        if place == ai.POD or (self.place == ai.POD and self.cancel):
            self.reset()
            self.note.set_text('借りたGPUとのトンネルを切りました。Pod とその上の Qwen4 は動いたままです'
                               '（課金も続きます）。止めるときは「Podの電源・状態」で停止してください。')
            self.refresh()
            return
        if self.cancel:
            self.cancel.set()
        self.note.set_text('このPCの Qwen4 を止めています。')
        def work():
            return 'このPCの Qwen4 を止めました。GPUのメモリは空いています。' if ai.stop_local() else 'このPCの Qwen4 は動いていません。'
        self.background(self.stop_btn, work, '止められませんでした。')

    def reset(self):
        self.generation += 1
        if self.cancel:
            self.cancel.set()
        self.cancel = self.pod = self.place = None
        self.pod_label = ''
        self.setup_btn.set_sensitive(True)
        if not self.closed:
            self.set_indicator('確かめています')
            self.refresh()

    def pod_gone(self):
        """The Pod stopped, changed or its account signed out: a model running on this PC is not affected."""
        if self.place == ai.POD:
            self.reset()
            self.refresh()

    def shutdown(self):
        self.closed = True
        self.reset()

    def activate(self, retry=False):
        if self.closed:
            return
        if not retry:
            self.place_changed(save=False)
            self.auto_check()
        place = self.chosen()
        if place == ai.LOCAL:
            if retry:
                self.setup_local()
            else:
                self.refresh()
            return
        target = gpu.target_settings()
        if self.cancel and target.get('id') == self.pod and not retry:
            return
        if inventory.ai_candidate(target) is False:
            self.note.set_text(f'「GPU一覧・予約」で、Qwen4 用エンジンが動くVRAM {ai.MIN_VRAM_GB} GB以上のNVIDIA GPUを1枚選んでください。')
            return
        if not retry and not self.auto.get_active():
            return
        self.start(place, target)

    def start(self, place, target):
        self.reset()
        self.place = place
        gpu.reload_target()
        self.pod = pod = target['id']
        try:
            ssh = gpu.ssh()
        except ValueError as exc:
            self.note.set_text(str(exc))
            return
        self.setup_btn.set_sensitive(False)
        self.set_indicator('…　借りたGPUで準備しています')
        self.note.set_text('状態を確認しています。')
        self.cancel = cancel = ai.Stop()
        generation = self.generation
        def notify(stage, message):
            GLib.idle_add(self.update_state, generation, stage, message)
        def run():
            try:
                state = gpu.rest(gpu.load_key(), '/v2/pods/' + pod)
                if state.get('id') != pod or state.get('status') != 'RUNNING':
                    notify('failed', 'Podは稼働していません。「Podの電源・状態」から起動できます。')
                    return
                if not state.get('gpu') or gpu.address_changed(state):
                    notify('failed', 'PodのSSH接続が準備できてから、もう一度「AIを起動」を押してください。')
                    return
                ai.connect(cancel, notify, pod, ssh)
            except Exception as error:
                notify('failed', str(error)[:220])
        threading.Thread(target=run, daemon=True).start()

    def update_state(self, generation, stage, value):
        if generation != self.generation or self.closed:
            return False
        if stage == 'ready':
            self.setup_btn.set_sensitive(True)
            self.pod_label = value
            self.set_indicator(f'○　借りたGPU（{value}）で動いています')
            self.note.set_text(f'このPCの {ai.URL} が借りたGPUにつながりました。「話しかける画面を開く」か、'
                               f'API（{ai.API}）で話せます。このアプリを開いている間、つながります。')
            self.refresh()
        elif stage == 'failed':
            self.setup_btn.set_sensitive(True)
            self.set_indicator('準備できませんでした')
            self.note.set_text(value)
        else:
            self.set_indicator('…　借りたGPUで準備しています')
            self.note.set_text(value)
        self.show_log()
        return False
