#!/usr/bin/python3
import codecs
import datetime
import os
from pathlib import Path
import subprocess
from contextlib import suppress
import sys
import threading
import time
from time import monotonic

# The GL renderer keeps about twice the memory for this form-style window (WebKit pages scroll as fast with cairo).
# Programs started from here (terminal, file manager) get the user's own choice back: see gpu.child_env().
if "GSK_RENDERER" not in os.environ:
    os.environ["GSK_RENDERER"] = "cairo"
    os.environ["RUNPOD_DESKTOP_RENDERER"] = "1"
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk
import gpu
import account
import brand
import guide
import idle
import market
import pod_web
import ai_page
import rental

CSS = """
window.gpu { background: #f2f5f2; color: #172f2a; }
.gpu headerbar { background: #f2f5f2; color: #213d33; box-shadow: none; }
.markettitle { font-size: 25px; font-weight: bold; }
.stocktable, .stocklist, .stocklist row { background: #ffffff; color: #17392c; }
.stocktable { border: 1px solid #cedbd2; border-radius: 10px; }
.tablehead { background: #deebe1; color: #274b3b; font-weight: bold; border-radius: 9px 9px 0 0; padding: 8px 12px; }
.stockrow { padding: 5px 12px; border-bottom: 1px solid #e5ece7; }
.stockname { font-weight: bold; }
.stockyes { color: #097244; font-weight: bold; }
.stockno { color: #9c4541; }
.ordertray { padding: 9px 13px; border-radius: 9px; background: #e1ebe4; color: #254939; }
.hero { background: #153b33; color: #f3faf6; border-radius: 17px; padding: 18px 23px; }
.hero .subtitle { color: #b5d7c6; }
.gputitle { font-size: 29px; font-weight: 750; }
.caption { color: #526b61; font-size: 13px; }
.status { color: #c4efb4; font-weight: bold; }
.panel { background: #ffffff; color: #172f2a; border: 1px solid #d8e1d9; border-radius: 12px; padding: 12px 15px; }
.figure { color: #193b31; font-size: 23px; font-weight: 700; }
.heading { font-size: 16px; font-weight: bold; }
.gpu button { border-radius: 8px; }
.gpu button.action { padding: 8px 14px; background: #186849; color: white; font-weight: bold; }
.gpu button.action:hover { background: #125739; }
.gpu button:disabled { opacity: 0.50; }
.rental-guide { margin: 6px 18px 8px; padding: 10px 12px; background: #e5f1e8; color: #193b31; border-left: 3px solid #28764f; border-radius: 7px; }
.output { background: #e7ede8; border-radius: 8px; padding: 8px; }
.output textview, .output text { background: #e7ede8; color: #233c32; font-family: monospace; font-size: 12px; }
.tabs button { padding: 4px 14px; }
.tabs button:checked { background: #1a5a43; color: #ffffff; font-weight: bold; }
.barpod { padding: 2px 10px; border-radius: 14px; border: none; }
.barpod-on { background: #dcefe2; color: #0d5b3a; font-weight: bold; }
.barpod-off { background: #eceeec; color: #4f5f58; }
.gpu button.action:disabled { background: #c7d5cb; color: #4f665b; opacity: 1; }
.stockrow { padding: 7px 12px; }
.stockrow button { padding: 3px 12px; min-height: 30px; }
.row-free { background: #f3faf5; }
.row-full .stockname, .row-full .vram, .row-full .price-in, .row-full .price-over { color: #7c8f86; }
.row-full .stockname { font-weight: 600; }
.stockno { color: #9a8b86; }
.stockyes { color: #097244; font-weight: bold; }
.tag { background: #e8eee9; color: #4c6359; border-radius: 6px; padding: 0 7px; font-size: 11px; }
.tag-ai { background: #dcefe2; color: #12603f; border-radius: 6px; padding: 0 7px; font-size: 11px; font-weight: bold; }
.price-in { color: #0b6b40; font-weight: bold; font-size: 15px; }
.price-over { color: #355247; font-weight: bold; font-size: 15px; }
.gpu button.quiet { background: transparent; border: 1px solid #d3ddd5; color: #3f584d; }
.gpu button.quiet:hover { background: #eef3ef; }
.summaryline { color: #2c4a3d; font-weight: 600; }
.hero button { background: rgba(255,255,255,0.14); color: #f3faf6; border: none; padding: 6px 16px; }
.hero button:hover { background: rgba(255,255,255,0.24); }
.hero button.lead { background: #8fdcae; color: #0f2e25; font-weight: bold; }
.hero button:disabled { opacity: 0.4; }
"""


def label(text, style=None, right=False):
    obj = Gtk.Label(label=text, xalign=1 if right else 0)
    if style:
        obj.add_css_class(style)
    return obj


def box(spacing=8, vertical=False, style=None):
    obj = Gtk.Box(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL,
                  spacing=spacing)
    if style:
        obj.add_css_class(style)
    return obj


def button(text, callback, style=None):
    obj = Gtk.Button(label=text)
    if style:
        obj.add_css_class(style)
    obj.connect("clicked", lambda _: callback())
    return obj


def background(task, callback):
    def worker():
        try:
            value, error = task(), None
        except Exception as exc:
            value, error = None, str(exc)
        GLib.idle_add(callback, value, error)
    threading.Thread(target=worker, daemon=True).start()


STATE = {"RUNNING": "稼働中", "EXITED": "停止中", "STARTING": "起動中",
         "PROVISIONING": "準備中", "TERMINATED": "削除済み", "ERROR": "エラー"}


class Manager(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title=f"RunPod GPU マネージャー {brand.VERSION}")
        self.set_default_size(835, 635)
        self.add_css_class("gpu")
        self.state = {}
        self.key = None
        self.online = self.busy = self.polling = self.power_busy = False
        self.lock = threading.Lock()
        self.pending_log = ""
        bar = Gtk.HeaderBar()
        self.last_pod_check = float("-inf")
        self.follow_pod = self.follow_source = self.stopping_pod = None
        self.start_grace_until = 0
        self.bar = bar
        self.set_titlebar(bar)
        body = box(11, True)
        for side in ("bottom", "start", "end"):
            getattr(body, "set_margin_" + side)(18)
        body.set_margin_top(4)
        self.stack = Gtk.Stack()
        self.market = market.Market()
        self.account_ready = False
        self.console_return = None
        self.signing_out = False
        self.market.require_account = self.require_account
        self.stack.add_titled(self.market, "market", "GPU一覧・予約")
        self.stack.add_titled(body, "pod", "Podを操作")
        self.console_page = pod_web.PodWeb(True, self.leave_console)
        self.lab_page = pod_web.PodWeb(False, self.stack.set_visible_child_name, self.lab_state_changed)
        self.console_window = self.build_console_window()
        self.stack.add_titled(self.lab_page, "lab", "JupyterLab")
        self.ai = ai_page.AIPage()
        self.stack.add_titled(self.ai, "ai", "AI · Qwen4")
        self.account_page = account.Account(self.account_finished, self.open_credentials, self.request_sign_out,
            signup=lambda: self.open_console_section("https://console.runpod.io/signup", "account"))
        self.market.billing_btn.connect("clicked", lambda _: self.open_console_section("https://console.runpod.io/user/billing", "market"))
        self.market.account_btn.connect("clicked", lambda _: self.select_page(None, GLib.Variant("s", "account")))
        self.stack.add_named(self.account_page, "account")
        self.navigation = Gio.Menu()
        self.navigation.append("RunPodの接続設定", "win.page::account")
        console_action = Gio.SimpleAction.new("console", None)
        console_action.connect("activate", lambda *_: self.open_console())
        self.add_action(console_action)
        self.navigation.append("RunPod公式管理画面（別の窓）", "win.console")
        self.logout_action = Gio.SimpleAction.new("sign-out", None)
        self.logout_action.connect("activate", self.request_sign_out)
        self.logout_action.set_enabled(bool(gpu.connection().get("slot") or gpu.connection().get("pending_clear")))
        self.add_action(self.logout_action)
        self.navigation.append("サインアウト", "win.sign-out")
        self.guide = guide.RentalGuide(self)
        show_page = Gio.SimpleAction.new("page", GLib.VariantType.new("s"))
        show_page.connect("activate", self.select_page)
        self.add_action(show_page)
        # The bar: the Pod at a glance (left), the four screens as tabs (middle), refresh and the menu (right).
        self.bar_pod = Gtk.Button()
        self.bar_pod.add_css_class("barpod")
        self.bar_pod.set_tooltip_text("いま選んでいるPod。押すと「電源・状態」を開きます。")
        self.bar_pod.connect("clicked", lambda _: self.select_page(None, GLib.Variant("s", "pod")))
        self.bar_pod_label = label("Pod を確認中…")
        self.bar_pod.set_child(self.bar_pod_label)
        bar.pack_start(self.bar_pod)
        tabs = box(0)
        tabs.add_css_class("linked")
        tabs.add_css_class("tabs")
        self.tabs = {}
        for page, title, tip in (("market", "GPU一覧", "GPUの空きと料金・予約"), ("pod", "電源・状態", "Podの起動・停止・GPUの様子"),
                                 ("lab", "作業画面", "Pod の JupyterLab"), ("ai", "AI · Qwen4", "Qwen4 を動かす・点検と更新")):
            tab = Gtk.ToggleButton(label=title, tooltip_text=tip)
            if self.tabs:
                tab.set_group(next(iter(self.tabs.values())))
            tab.connect("toggled", self.tab_toggled, page)
            tabs.append(tab)
            self.tabs[page] = tab
        bar.set_title_widget(tabs)
        menu = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=self.navigation)
        menu.set_tooltip_text(f"{brand.PUBLIC_NAME}　バージョン {brand.VERSION}")
        bar.pack_end(menu)
        refresh = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="表示中の画面を更新")
        refresh.connect("clicked", lambda _: self.refresh_page(manual=True))
        bar.pack_end(refresh)
        version = label("v" + brand.VERSION, "caption")
        version.set_tooltip_text(f"{brand.PUBLIC_NAME}　バージョン {brand.VERSION}\n{Path(__file__).resolve().parent}")
        bar.pack_end(version)
        content = box(0, True)
        content.append(self.guide)
        self.stack.set_vexpand(True)
        content.append(self.stack)
        self.set_child(content)
        hero = box(12, style="hero")
        ident = box(3, True)
        ident.set_hexpand(True)
        ident.append(label("RunPod", "subtitle"))
        self.model = label(gpu.MODEL, "gputitle")
        ident.append(self.model)
        self.status = label("接続を確認中…", "status")
        ident.append(self.status)
        hero.append(ident)
        detail = box(5, True)
        detail.set_valign(Gtk.Align.CENTER)
        self.rate = label("GPU単価を確認中", "subtitle", True)
        detail.append(self.rate)
        self.pod_label = label("Pod  " + gpu.POD, "subtitle", True)
        detail.append(self.pod_label)
        self.repair_btn = button("SSH 再接続", self.repair)
        self.start_btn = button("起動", lambda: self.confirm_power("start"), "lead")
        self.stop_btn = button("停止", lambda: self.confirm_power("stop"))
        power_buttons = box(8)
        power_buttons.set_halign(Gtk.Align.END)
        power_buttons.set_margin_top(6)
        for item in (self.repair_btn, self.start_btn, self.stop_btn):
            power_buttons.append(item)
        detail.append(power_buttons)
        hero.append(detail)
        body.append(hero)

        metrics = box(9)
        metrics.set_homogeneous(True)
        self.values = []
        for name, tip in (("GPU 使用率", "GPUコアの使用率"), ("空き GPU メモリ", "空き容量 / 総容量（GiB）"),
                          ("GPU 温度", "GPUコアの温度")):
            card = box(4, True, "panel")
            card.set_tooltip_text(tip)
            card.append(label(name, "caption"))
            value = label("—", "figure")
            card.append(value)
            self.values.append(value)
            metrics.append(card)
        body.append(metrics)

        actions = box(8)
        self.script_btn = button("Python ファイルを実行…", self.select_script, "action")
        self.test_btn = button("GPU テスト", self.test_gpu)
        self.shell_btn = button("SSH 端末", self.terminal)
        self.lab_btn = button("JupyterLabを開く", lambda: self.stack.set_visible_child_name("lab"))
        self.folder_btn = button("結果フォルダー", self.results)
        for item in (self.script_btn, self.test_btn, self.lab_btn, self.shell_btn, self.folder_btn):
            actions.append(item)
        body.append(actions)

        power = box(9)
        self.notice = label("", "caption")
        self.notice.set_wrap(True)
        self.notice.set_hexpand(True)
        power.append(self.notice)
        body.append(power)
        idle_row = box(8)
        enabled, minutes = idle.settings()
        self.idle_check = Gtk.CheckButton(label="使っていないGPUを自動停止", active=enabled)
        self.idle_check.set_tooltip_text("GPU使用率がほぼ0%の状態が続いたら、ウィンドウを閉じていても自動で停止します。")
        idle_row.append(self.idle_check)
        self.idle_minutes = Gtk.DropDown.new_from_strings([f"{m}分" for m in idle.CHOICES])
        self.idle_minutes.set_selected(idle.CHOICES.index(minutes))
        idle_row.append(self.idle_minutes)
        self.idle_status = label("", "caption")
        self.idle_status.set_wrap(True)
        self.idle_status.set_hexpand(True)
        idle_row.append(self.idle_status)
        body.append(idle_row)
        self.idle_check.connect("toggled", lambda *_: self.idle_changed())
        self.idle_minutes.connect("notify::selected", lambda *_: self.idle_changed())
        self.show_idle()
        if enabled:
            background(idle.ensure_timer, lambda *_: None)
        self.ssh_panel = Gtk.Expander(label="SSH接続の詳細")
        details = box(8, True, "panel")
        grid = Gtk.Grid(column_spacing=14, row_spacing=5)
        self.ssh_fields = {}
        for line, (key, name) in enumerate((("address", "接続先"), ("identity", "このPCの鍵"),
                                            ("host_fp", "Podのホスト鍵"))):
            grid.attach(label(name, "caption"), 0, line, 1, 1)
            value = label("—")
            value.set_selectable(True)
            value.set_wrap(True)
            value.set_hexpand(True)
            grid.attach(value, 1, line, 1, 1)
            self.ssh_fields[key] = value
        details.append(grid)
        ssh_actions = box(8)
        self.ssh_result = label("", "caption")
        self.ssh_result.set_wrap(True)
        self.ssh_result.set_hexpand(True)
        ssh_actions.append(self.ssh_result)
        self.ssh_test_btn = button("接続テスト", self.ssh_test)
        ssh_actions.append(self.ssh_test_btn)
        self.ssh_copy_btn = button("接続コマンドをコピー", self.copy_ssh_command)
        self.ssh_copy_btn.set_tooltip_text("このアプリと同じ鍵・接続先・ホスト鍵の照合で入る ssh コマンドをコピーします。")
        ssh_actions.append(self.ssh_copy_btn)
        details.append(ssh_actions)
        self.ssh_panel.set_child(details)
        self.ssh_panel.connect("notify::expanded", lambda *_: self.show_ssh_details())
        self.ssh_command = None
        body.append(self.ssh_panel)
        log_panel = box(6, True, "panel")
        log_panel.set_vexpand(True)
        log_header = box(6)
        title = label("実行ログ", "heading")
        title.set_hexpand(True)
        log_header.append(title)
        self.stamp = label("", "caption")
        log_header.append(self.stamp)
        log_panel.append(log_header)
        self.view = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                                 wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self.buf = self.view.get_buffer()
        self.buf.set_text("Python ファイルを選ぶと、処理結果をこのPCに保存します。")
        scroll = Gtk.ScrolledWindow(min_content_height=80, vexpand=True)
        scroll.add_css_class("output")
        scroll.set_child(self.view)
        log_panel.append(scroll)
        body.append(log_panel)
        self.connect("close-request", self.on_close)
        self.sync_buttons()
        self.stack.connect("notify::visible-child-name", self.page_changed)
        self.sync_tabs()
        self.market.connect("order-changed", lambda *_: self.follow_order())
        self.stack.connect("notify::visible-child-name", self.guide.refresh)
        self.market.connect("order-changed", self.guide.refresh)
        self.market.balance_label.connect("notify::label", self.guide.refresh)
        self.account_page.title.connect("notify::label", self.guide.refresh)
        self.poll_timer = GLib.timeout_add_seconds(12, self.poll_pod)
        self.hold_timer = GLib.timeout_add_seconds(30, self.keep_awake)
        if not gpu.connection().get("configured"):
            self.stack.set_visible_child_name("account")
        GLib.idle_add(self.check_connection)

    def request_sign_out(self, *_):
        if self.signing_out:
            return
        if self.busy or self.power_busy or self.market.changing or self.account_page.busy:
            Gtk.AlertDialog(message="操作の完了後にサインアウトできます。").show(self)
            return
        dialog = Gtk.AlertDialog(message="このPCのRunPodからサインアウトしますか？",
            detail="保存したAPIキーと管理画面のログイン情報をこのPCから消します。空き待ちの予約は取り消します。稼働中のPodはサインアウト後も課金されます。")
        dialog.set_buttons(["戻る", "サインアウト"])
        dialog.set_default_button(0)
        dialog.set_cancel_button(0)
        def decided(alert, result):
            try:
                if alert.choose_finish(result) == 1:
                    self.perform_sign_out()
            except GLib.Error:
                pass
        dialog.choose(self, None, decided)

    def perform_sign_out(self):
        if self.signing_out:
            return
        self.signing_out = True
        self.set_sensitive(False)
        self.ai.pod_gone()
        self.console_window.set_visible(False)
        self.console_page.discard()
        self.lab_page.discard()
        self.follow_pod = self.follow_source = None
        def finished(_, error):
            self.signing_out = False
            self.set_sensitive(True)
            if error and not gpu.connection().get("signed_out"):
                self.refresh_page()
                Gtk.AlertDialog(message="サインアウトできませんでした。", detail=error).show(self)
                return
            self.key = None
            self.account_ready = False
            app = self.get_application()
            fresh = Manager(app)
            fresh.present()
            self.close()
            if error:
                fresh.account_page.note.set_text("キーリングまたはブラウザデータの消去を再試行してください。")
        background(account.sign_out, finished)

    def check_connection(self):
        def check():
            if gpu.connection().get("pending_clear"):
                account.sign_out()
            key = gpu.load_key()
            if not key:
                return False
            if not gpu.connection().get("configured"):
                return True
            try:
                gpu.rest(key, "/v2/pods?limit=1")
            except gpu.ApiError as exc:
                if exc.status in (401, 403):
                    return False
            except OSError:
                pass
            return True
        def checked(ok, error):
            if self.market.closed or self.signing_out:
                return
            if error or not ok:
                self.stack.set_visible_child_name("account")
                if error:
                    self.account_page.note.set_text("このPCのキーリングを確認してください。")
            elif not gpu.connection().get("configured"):
                self.stack.set_visible_child_name("account")
                self.account_page.discover()
            else:
                self.account_finished()
        background(check, checked)

    def account_finished(self):
        self.logout_action.set_enabled(True)
        self.console_page.discard()
        self.account_ready = True
        if self.lab_page.pod != gpu.POD:
            self.lab_page.discard()
        self.key = None
        self.state = {}
        self.online = False
        self.model.set_text(gpu.MODEL)
        self.pod_label.set_text("Pod  " + gpu.POD if gpu.POD else "Pod未選択")
        self.sync_buttons()
        self.market.show_billing(not gpu.POD)
        self.stack.set_visible_child_name("market")
        self.guide.refresh()
        self.initial_page()

    def require_account(self):
        if not self.account_ready:
            self.stack.set_visible_child_name("account")
        return self.account_ready

    def open_credentials(self):
        self.open_console_section("https://console.runpod.io/user/settings", "account")

    def build_console_window(self):
        """RunPod's own console in a window of its own, beside this one (hidden, not destroyed, when closed)."""
        window = Gtk.Window(title="RunPod公式管理画面", default_width=1150, default_height=820)
        window.add_css_class("gpu")
        head = Gtk.HeaderBar()
        reload = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="読み込み直す")
        reload.connect("clicked", lambda _: self.console_page.activate(True))
        head.pack_start(reload)
        self.console_done = Gtk.Button(label="閉じる")
        self.console_done.add_css_class("action")
        self.console_done.connect("clicked", lambda _: self.close_console())
        head.pack_end(self.console_done)
        window.set_titlebar(head)
        window.set_child(self.console_page)
        window.connect("close-request", lambda *_: self.close_console() or True)
        return window

    def open_console(self, url=None, return_page=None):
        self.console_return = return_page
        self.console_done.set_label({"market": "残高を再確認して閉じる", "account": "接続設定に戻る"}.get(return_page, "閉じる"))
        self.console_window.present()
        self.console_page.activate(url=url)
        self.guide.refresh()

    def open_console_section(self, url, return_page):
        self.open_console(url, return_page)

    def console_open(self):
        return self.console_window.get_visible()

    def close_console(self):
        page, self.console_return = self.console_return, None
        self.console_page.section_url = None
        self.console_window.set_visible(False)
        if page:
            self.stack.set_visible_child_name(page)
            if page == "market":
                self.market.check_balance()
        self.present()
        self.guide.refresh()

    def leave_console(self, page):
        """The console's own buttons ("Podを操作", "GPU一覧・予約") bring this window forward on that screen."""
        self.console_return = None
        self.close_console()
        self.stack.set_visible_child_name(page)

    def tab_toggled(self, tab, page):
        if tab.get_active() and self.stack.get_visible_child_name() != page:
            self.select_page(None, GLib.Variant("s", page))
            if self.stack.get_visible_child_name() != page:
                self.page_changed()

    def show_bar_pod(self, key, status):
        name = (self.model.get_text() or "Pod").removeprefix("NVIDIA ")
        rate = self.state.get("cost")
        text = f"{'●' if key == 'RUNNING' else '○'}  {name}　{status}"
        if key == "RUNNING" and isinstance(rate, (int, float)):
            text += f"　${rate:.2f}/時"
        self.bar_pod_label.set_text(text)
        for style in ("barpod-on", "barpod-off"):
            self.bar_pod.remove_css_class(style)
        self.bar_pod.add_css_class("barpod-on" if key == "RUNNING" else "barpod-off")

    def initial_page(self):
        if self.market.closed:
            return
        order = self.market.order or {}
        if (order.get("state") == "ready" and order.get("pod") == pod_web.target()) or (
                order and order.get("state") not in rental.TERMINAL):
            self.follow_order()
        elif pod_web.target():
            self.begin_work(pod_web.target(), "startup")

    def follow_order(self):
        order = self.market.order or {}
        if order.get("pod") and self.market.first_gpu:
            self.market.show_billing(False)
        self.follow_pod = self.follow_source = None
        if order.get("state") == "ready" and order.get("pod") == pod_web.target():
            self.begin_work(order["pod"], order["name"])

    def begin_work(self, pod, source):
        if self.signing_out:
            return
        order = self.market.order or {}
        jupyter_only = order.get("pod") == pod and order.get("connection_mode") == "jupyter"
        if not jupyter_only and self.ai.wants_auto() and rental.inventory.ai_candidate(gpu.target_settings()) is not False:
            self.follow_pod = self.follow_source = None
            self.stack.set_visible_child_name("ai")
            self.ai.activate()
            return
        self.follow_pod, self.follow_source = pod, source
        if source == "start":
            self.start_grace_until = monotonic() + 90
            self.lab_page.discard()
        self.lab_page.next_check = 0
        self.lab_page.activate()

    def lab_state_changed(self, pod, state):
        if pod != pod_web.target():
            return
        page = self.stack.get_visible_child_name()
        if state in ("EXITED", "TERMINATED"):
            if state == "EXITED" and self.follow_source == "start" and monotonic() < self.start_grace_until:
                return
            if page == "lab" or self.follow_source not in (None, "startup"):
                self.market.message.set_text("Podは停止中です。次に使うGPUを選べます。")
            self.follow_pod = self.follow_source = None
            if page == "lab":
                self.stack.set_visible_child_name("market")
            return
        if self.follow_pod != pod:
            return
        if state == "RUNNING":
            order = rental.read_order()
            if order and (order["state"] not in rental.TERMINAL or
                          (self.follow_source not in ("start", "startup") and
                           (order.get("name") != self.follow_source or order.get("state") != "ready"))):
                self.follow_pod = self.follow_source = None
                return
            self.follow_pod = self.follow_source = None
            self.market.message.set_text("GPUに接続しました。作業画面を開けます。")
            self.stack.set_visible_child_name("lab")
        elif state in ("ERROR", "NO_PORT") or (self.follow_source == "startup" and state == "RETRY"):
            if self.follow_source != "startup":
                self.market.message.set_text(self.lab_page.message.get_text())
            self.follow_pod = self.follow_source = None
        else:
            self.market.message.set_text(self.lab_page.message.get_text())

    def select_page(self, _, value):
        if self.follow_source == "startup":
            self.follow_pod = self.follow_source = None
        page = value.get_string()
        if page == "account" and (self.busy or self.power_busy):
            self.notice.set_text("実行中の操作が完了したら、接続設定を開けます。")
            self.stack.set_visible_child_name("pod")
            return
        if page == "account" and self.account_ready and not self.account_page.busy:
            self.account_page.discover(auto=False)
        if page in ("pod", "lab") and not self.require_account():
            return
        self.stack.set_visible_child_name(page)

    def page_changed(self, *_):
        page = self.stack.get_visible_child_name()
        titles = {"market": "GPU一覧", "lab": "作業画面", "pod": "電源・状態", "account": "接続設定", "ai": "AI · Qwen4"}
        self.set_title(f"RunPod GPU マネージャー · {titles.get(page, '')}")
        self.sync_tabs()
        self.refresh_page()

    def sync_tabs(self):
        page = self.stack.get_visible_child_name()
        for name, tab in self.tabs.items():
            if (name == page) != tab.get_active():
                tab.set_active(name == page)

    def refresh_page(self, manual=False):
        page = self.stack.get_visible_child()
        if page is self.lab_page:
            page.activate(manual)
        elif page == self.ai:
            self.ai.activate()
        elif page == self.market:
            if manual:
                self.market.fetch(manual=True)
            else:
                self.market.update_order()
        else:
            self.poll_pod()

    def poll_pod(self):
        if self.ai.pod and self.ai.pod != pod_web.target():
            self.ai.pod_gone()
        if self.signing_out:
            return True
        if self.follow_pod or (self.stack.get_visible_child_name() == "lab" and market.on_screen(self)):
            self.lab_page.activate()
        if self.stack.get_visible_child_name() == "pod" and market.on_screen(self):
            if monotonic() - self.last_pod_check >= 5:
                self.refresh()
        return True

    def on_close(self, *_):
        if self.busy or self.power_busy or self.signing_out:
            self.notice.set_text("処理中です。完了までこのウィンドウを最小化できます。")
            return True
        self.ai.shutdown()
        self.market.shutdown()
        self.console_page.shutdown()
        self.console_window.destroy()
        self.lab_page.shutdown()
        GLib.source_remove(self.poll_timer)
        GLib.source_remove(self.hold_timer)
        return False

    def keep_awake(self):
        # Python jobs, GPU tests and preparing the AI on a Pod can run for minutes with little GPU use.
        if self.busy or self.power_busy or self.ai.working():
            with suppress(OSError):
                idle.hold()
        return True

    def idle_changed(self):
        enabled = self.idle_check.get_active()
        minutes = idle.CHOICES[self.idle_minutes.get_selected()]
        try:
            idle.save_settings(enabled, minutes)
        except OSError as exc:
            self.idle_status.set_text(f"設定を保存できませんでした。{exc}")
            return
        self.show_idle()
        if enabled:
            def started(_, error):
                if error:
                    self.idle_status.set_text("自動停止のタイマーを開始できませんでした。" + error[:120])
            background(idle.ensure_timer, started)

    def show_idle(self):
        enabled, minutes = idle.settings()
        self.idle_minutes.set_sensitive(enabled)
        if not enabled:
            self.idle_status.set_text("自動停止はオフです。使い終わったら「停止」を押してください。")
            return
        entry = idle.read_state().get(gpu.POD) or {}
        stop_at = entry.get("stop_at")
        if isinstance(stop_at, (int, float)) and self.state.get("status") == "RUNNING":
            left = max(0, int((stop_at - time.time() + 59) // 60))
            self.idle_status.set_text(f"GPUが使われていません。あと約{left}分で自動停止します。")
        else:
            self.idle_status.set_text(f"GPU使用率0%が{minutes}分続くと自動停止します。")

    def sync_buttons(self):
        allowed = self.state.get("actions") or []
        idle = not self.power_busy and not self.busy
        for b in (self.test_btn, self.script_btn):
            b.set_sensitive(idle and self.online)
        proxy = not self.online and gpu.proxy_shell(self.state)
        self.shell_btn.set_sensitive(bool(idle and (self.online or proxy)))
        self.shell_btn.set_label("SSH 端末（RunPod経由）" if proxy else "SSH 端末")
        direct = (self.state.get("ssh") or {}).get("direct") or {}
        self.repair_btn.set_visible(bool(self.key and self.state.get("status") == "RUNNING" and not self.online
                                         and direct.get("host") and direct.get("port")))
        self.repair_btn.set_sensitive(idle)
        order = rental.read_order()
        self.start_btn.set_sensitive(idle and "start" in allowed and (not order or order.get("state") in rental.TERMINAL))
        self.stop_btn.set_sensitive(idle and "stop" in allowed)

    def refresh(self):
        if self.polling or self.power_busy:
            return True
        self.last_pod_check = monotonic()
        if not self.busy:
            previous = gpu.POD
            gpu.reload_target()
            if gpu.POD != previous:
                self.online = False
                self.state = {}
                self.sync_buttons()
                self.model.set_text(gpu.MODEL)
                self.pod_label.set_text("Pod  " + gpu.POD)
        self.polling = True
        def read():
            key = None
            state = {}
            issues = []
            try:
                key = gpu.load_key()
                if key and gpu.POD:
                    state = gpu.api(key)
                elif key:
                    issues.append("GPU一覧から使うGPUを選んでください。")
                else:
                    issues.append("電源操作には専用キーの登録が必要です。")
            except Exception as exc:
                issues.append(str(exc))
            data = None
            if state.get("status") == "RUNNING" or (not state and gpu.POD and gpu.POD == gpu.LEGACY_POD):
                try:
                    if state and gpu.address_changed(state):
                        raise RuntimeError("SSH接続先が更新されました。")
                    data = gpu.telemetry()
                except Exception as exc:
                    direct = (state.get("ssh") or {}).get("direct") or {}
                    if state and not (direct.get("host") and direct.get("port")):
                        issues.append("RunPodから直接SSHの公開アドレスとポートが割り当てられていません。")
                    else:
                        issues.append("SSHの接続を確認してください。")
                    if not key:
                        issues.append(str(exc)[:110])
            return key, state, data, issues
        background(read, self.show_state)
        return True

    def show_state(self, result, error):
        self.polling = False
        if self.power_busy or self.signing_out or self.market.closed:
            return
        if error:
            self.notice.set_text(error)
            return
        self.key, self.state, data, issues = result
        self.online = bool(data)
        key = self.state.get("status")
        if data:
            name, usage, used, total, temp = data
            self.model.set_text(name.removeprefix("NVIDIA "))
            numbers = (f"{usage} %", f"{(total-used)/1024:.1f} GiB", f"{temp} °C")
            self.values[1].set_tooltip_text(f"空き {total-used:,} MiB ／ 合計 {total:,} MiB")
        else:
            numbers = ("—", "—", "—")
        for metric, value in zip(self.values, numbers):
            metric.set_text(value)
        status = STATE.get(key, "電源状態不明")
        self.status.set_text(f"●  {status}　·　SSH 接続済み" if data else f"○  {status}")
        self.show_bar_pod(key, status)
        order = rental.read_order()
        if (not data and key == "RUNNING" and order.get("pod") == gpu.POD and
                order.get("state") == "ready" and order.get("connection_mode") == "jupyter"):
            self.status.set_text(f"●  {status}　·　JupyterでGPU計算確認済み")
        rate = self.state.get("cost")
        self.rate.set_text(f"GPUの時間単価　＄{rate:.2f} / 時間" if isinstance(rate, (int,float)) else "GPU単価　—")
        note = {"RUNNING": "ウィンドウを閉じてもPodは稼働を続けます（停止するまで課金されます）。",
                "EXITED": "止まっています。上の「起動」で同じPodを動かせます（動かすと課金が始まります）。"}.get(key, f"Podの状態：{status}")
        self.notice.set_text("  ".join(issues) or note)
        self.stamp.set_text(datetime.datetime.now().strftime("%H:%M:%S 更新"))
        self.sync_buttons()
        self.show_idle()
        self.show_ssh_details()
        if self.stopping_pod == gpu.POD and key in ("EXITED", "TERMINATED"):
            self.stopping_pod = None
            self.ai.pod_gone()
            self.lab_page.discard()
            self.stack.set_visible_child_name("market")
            self.market.message.set_text("GPUを停止しました。次に使うGPUを選べます。")

    def show_ssh_details(self):
        if not self.ssh_panel.get_expanded():
            return
        def shown(info, error):
            if error:
                self.ssh_result.set_text(error)
                return
            if info["pod"] != gpu.POD:
                return
            fields = self.ssh_fields
            fields["address"].set_text(info["address"] or "未設定（Podの起動後に自動で設定されます）")
            fields["identity"].set_text(info["identity"] + "\n" + (info["identity_fp"] or "公開鍵を読めません"))
            fields["host_fp"].set_text(info["host_fp"] or "未記録")
            self.ssh_command = info["command"]
            self.ssh_copy_btn.set_sensitive(bool(info["command"]))
        background(gpu.ssh_details, shown)

    def ssh_test(self):
        self.ssh_test_btn.set_sensitive(False)
        self.ssh_result.set_text("このPCの鍵でPodにログインしています…")
        pod = gpu.POD
        def done(value, error):
            self.ssh_test_btn.set_sensitive(True)
            if error:
                reason = error.strip().splitlines()[-1] if error.strip() else ""
                self.ssh_result.set_text(f"接続できませんでした。{reason[:160]}")
                return
            answered, seconds = value
            if answered and answered != pod:
                self.ssh_result.set_text(f"別のPod（{answered}）が応答しました。「SSH 再接続」で接続先を更新してください。")
            elif answered:
                self.ssh_result.set_text(f"Pod {answered} にログインできました（{seconds:.1f}秒）。")
            else:
                self.ssh_result.set_text(f"ログインできました（{seconds:.1f}秒）。Pod IDは確認できませんでした。")
        background(gpu.ssh_check, done)

    def copy_ssh_command(self):
        if self.ssh_command:
            self.get_clipboard().set(self.ssh_command)
            self.ssh_result.set_text("接続コマンドをコピーしました。端末に貼り付けて使えます。")

    def queue_log(self, text):
        with self.lock:
            idle = not self.pending_log
            self.pending_log = (self.pending_log + text)[-32000:]
        if idle:
            GLib.timeout_add(180, self.flush_log)

    def flush_log(self):
        with self.lock:
            text, self.pending_log = self.pending_log, ""
        if text:
            self.buf.insert(self.buf.get_end_iter(), text)
            count = self.buf.get_char_count()
            if count > 40000:
                self.buf.delete(self.buf.get_start_iter(), self.buf.get_iter_at_offset(count - 32000))
            self.view.scroll_to_iter(self.buf.get_end_iter(), 0, False, 0, 0)
        return False

    def perform(self, message, task):
        if self.busy or self.power_busy:
            return
        self.busy = True
        self.sync_buttons()
        self.buf.set_text(message + "\n")
        def done(value, error):
            self.flush_log()
            self.queue_log((error or value or "完了しました。") + "\n")
            self.flush_log()
            self.busy = False
            self.sync_buttons()
            self.refresh()
        background(task, done)

    def test_gpu(self):
        self.perform(f"{gpu.MODEL} で計算しています…", gpu.gpu_test)

    def select_script(self):
        fil = Gtk.FileFilter(name="Python ファイル")
        fil.add_pattern("*.py")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(fil)
        dialog = Gtk.FileDialog(title="Podで実行するPythonファイルを選択", filters=filters)
        def selected(dlg, result):
            try:
                item = dlg.open_finish(result)
            except GLib.Error:
                return
            if item and item.get_path():
                self.run_script(Path(item.get_path()))
        dialog.open(self, None, selected)

    def run_script(self, path):
        def task():
            cmd = [sys.executable, "-u", str(Path(__file__).with_name("gpu.py")), str(path)]
            with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  stdin=subprocess.DEVNULL) as proc:
                decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                while chunk := proc.stdout.read1(4096):
                    self.queue_log(decoder.decode(chunk))
                self.queue_log(decoder.decode(b"", final=True))
                code = proc.wait()
            return "実行完了" if code == 0 else f"終了コード {code}。実行ログを確認してください。"
        self.perform(f"{path.name} を実行しています…", task)

    def results(self):
        gpu.RESULTS.mkdir(parents=True, exist_ok=True)
        context, env = Gio.AppLaunchContext(), gpu.child_env()
        for name in ("GSK_RENDERER", "RUNPOD_DESKTOP_RENDERER"):
            if name not in env:
                context.unsetenv(name)
        Gio.AppInfo.launch_default_for_uri(gpu.RESULTS.as_uri(), context)

    def terminal(self):
        if not self.online:
            command = gpu.proxy_shell(self.state)
            if command:
                subprocess.Popen(["ptyxis", "--new-window", "--", *command], env=gpu.child_env())
            return
        subprocess.Popen(["ptyxis", "--new-window", "--", "ssh", "-t", *gpu.ssh_options(), gpu.HOST,
                          "cd /workspace && exec bash -l"], env=gpu.child_env())

    def repair(self):
        self.busy = True
        self.sync_buttons()
        self.buf.set_text("現在のPod接続先を照合しています…")
        def finished(_, error):
            self.busy = False
            self.sync_buttons()
            if error:
                self.buf.set_text(error)
                self.recovery_window()
            else:
                self.buf.set_text("SSH接続を更新しました。")
                self.refresh()
        background(lambda: gpu.reconnect(self.key), finished)

    def recovery_window(self):
        win = Gtk.Window(title="PodのSSH接続を復元", transient_for=self, modal=True,
                         default_width=480)
        content = box(12, True, "panel")
        win.set_child(content)
        note = label("Podの再作成などでSSH鍵が変わった場合は、対象PodのJupyterLabで「Terminal」を開き、下のコマンドを貼り付けて実行してください。")
        note.set_wrap(True)
        content.append(note)
        links = box()
        def open_lab():
            win.close()
            self.stack.set_visible_child_name("lab")
        links.append(button("アプリ内でJupyterLabを開く", open_lab))
        links.append(button("復元コマンドをコピー", lambda: self.get_clipboard().set(gpu.recovery_command())))
        content.append(links)
        entry = Gtk.Entry(placeholder_text="表示された ssh-ed25519 で始まるホスト公開鍵")
        content.append(entry)
        msg = label("")
        msg.set_wrap(True)
        content.append(msg)
        def apply():
            value = entry.get_text().strip()
            if not value:
                msg.set_text("Podに表示されたホスト公開鍵を貼ってください。")
                return
            confirm.set_sensitive(False)
            def finished(_, error):
                confirm.set_sensitive(True)
                if error:
                    msg.set_text(error)
                else:
                    win.close()
                    self.buf.set_text("Podのホスト鍵を照合してSSH接続を更新しました。")
                    self.refresh()
            background(lambda: gpu.reconnect(self.key, value), finished)
        confirm = button("照合して再接続", apply, "action")
        content.append(confirm)
        win.present()

    def confirm_power(self, action):
        start = action == "start"
        name = "起動" if start else "停止"
        cost = self.state.get("cost")
        if start:
            desc = f"このPodのGPU計算料金（＄{cost:.2f} / 時間）が発生します。" if isinstance(cost,(int,float)) else "このPodのGPU計算料金が発生します。"
        else:
            desc = "実行中の処理が終了します。Podの一時ディスクにあるファイルは失われる場合があります。このPCに必要な結果を保存してから停止してください。"
        dialog = Gtk.AlertDialog(message=f"{gpu.MODEL} を{name}しますか？", detail=desc)
        dialog.set_buttons(["キャンセル", name])
        dialog.set_cancel_button(0)
        dialog.set_default_button(0)
        def chosen(dlg, result):
            try:
                if dlg.choose_finish(result) != 1:
                    return
            except GLib.Error:
                return
            if self.busy or self.power_busy:
                return
            self.power_busy = True
            self.sync_buttons()
            self.buf.set_text(f"RunPodに{name}を要求しています…")
            def finish(value, error):
                self.power_busy = False
                self.state = value or {}
                self.online = False
                self.sync_buttons()
                self.buf.set_text(error or f"{name}要求を受け付けました。Podの状態を更新しています。")
                if not error:
                    if start:
                        order = rental.read_order()
                        if order.get("pod") == gpu.POD and order.get("state") == "booting":
                            self.stack.set_visible_child_name("market")
                            self.market.set_order(order)
                        else:
                            self.begin_work(gpu.POD, "start")
                    else:
                        self.follow_pod = self.follow_source = None
                        self.stopping_pod = gpu.POD
                self.refresh()
            background(lambda: gpu.change_power(self.key, action), finish)
        dialog.choose(self, None, chosen)


class Desktop(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="jp.local.RunpodDesktop")
    def do_activate(self):
        window = self.get_active_window()
        if not window:
            css = Gtk.CssProvider()
            css.load_from_string(CSS)
            Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            window = Manager(self)
            window.present()
            # Nothing is focused at first: a focused search box blinks its cursor and redraws the window all the time.
            window.set_focus(None)
            return
        window.present()


if __name__ == "__main__":
    sys.exit(Desktop().run(sys.argv))
