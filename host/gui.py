#!/usr/bin/env python3
"""Окно управления вторым монитором: запускает monitor.py и показывает его состояние."""
import os
import re
import signal
import sys

# через XWayland окно может само себя переставить, на чистом Wayland это запрещено
os.environ["GDK_BACKEND"] = "x11"

import gi  # noqa: E402

gi.require_version("Gdk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Gtk", "3.0")
gi.require_version("XApp", "1.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, Gtk, XApp  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "monitor.py")
ICON = os.path.join(HERE, "icon.svg")
SETTINGS = os.path.expanduser("~/.config/second-monitor/gui.ini")
STATS = re.compile(r"кадров/с:\s*([\d.]+).*?: (\d+) мс \(95%: (\d+) мс\)")


def load_wifi():
    keys = GLib.KeyFile()
    try:
        keys.load_from_file(SETTINGS, GLib.KeyFileFlags.NONE)
        return keys.get_boolean("gui", "wifi")
    except GLib.Error:
        return False


def save_wifi(value):
    keys = GLib.KeyFile()
    keys.set_boolean("gui", "wifi", value)
    os.makedirs(os.path.dirname(SETTINGS), exist_ok=True)
    keys.save_to_file(SETTINGS)


def tablet_connector():
    """Имя выхода виртуального монитора (DVI-I-1 и т. п.) или None."""
    try:
        state = Gio.bus_get_sync(Gio.BusType.SESSION).call_sync(
            "org.cinnamon.Muffin.DisplayConfig", "/org/cinnamon/Muffin/DisplayConfig",
            "org.cinnamon.Muffin.DisplayConfig", "GetCurrentState",
            None, None, 0, 1000, None).unpack()
    except GLib.Error:
        return None
    return next((spec[0] for spec, _, _ in state[1] if spec[2] == "AndroidMon"), None)


class Window(Gtk.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="Второй монитор", resizable=False)
        self.process = None
        self.restart = False  # перезапустить после остановки
        self.closing = False
        if os.path.exists(ICON):
            self.set_icon_from_file(ICON)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, margin=24)
        box.set_size_request(360, -1)
        self.add(box)
        if os.path.exists(ICON):
            box.add(Gtk.Image.new_from_pixbuf(
                GdkPixbuf.Pixbuf.new_from_file_at_size(ICON, 96, 96)))

        self.status = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=36)
        self.details = Gtk.Label()
        self.details.get_style_context().add_class("dim-label")
        box.add(self.status)
        box.add(self.details)

        self.button = Gtk.Button()
        self.button.set_size_request(-1, 44)
        self.button.connect("clicked", self.toggle)
        box.add(self.button)

        row = Gtk.Box(spacing=12)
        row.pack_start(Gtk.Label(label="Wi-Fi (экспериментально)", xalign=0), True, True, 0)
        self.wifi = Gtk.Switch(active=load_wifi(), valign=Gtk.Align.CENTER)
        self.wifi.connect("notify::active", self.wifi_changed)
        row.add(self.wifi)
        box.add(row)
        self.address = Gtk.Label(selectable=True, no_show_all=True)
        box.add(self.address)

        expander = Gtk.Expander(label="Журнал")
        scroll = Gtk.ScrolledWindow(min_content_height=160)
        view = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self.log = view.get_buffer()
        view.connect("size-allocate", lambda *_: scroll.get_vadjustment().set_value(
            scroll.get_vadjustment().get_upper()))
        scroll.add(view)
        expander.add(scroll)
        box.add(expander)

        self.tray = self.make_tray()
        self.connect("delete-event", self.on_close)
        GLib.timeout_add(500, self.leave_tablet)
        self.stopped("Сервер остановлен")

    # --- сервер ---

    def make_tray(self):
        """Значок в трее есть всё время, пока программа запущена; выход только из его меню."""
        tray = XApp.StatusIcon(name="second-monitor")
        tray.set_icon_name(ICON)
        tray.set_tooltip_text("Второй монитор")
        menu = Gtk.Menu()
        for label, action in (("Открыть", self.present),
                              ("Остановить и выйти", self.quit)):
            item = Gtk.MenuItem(label=label)
            item.connect("activate", lambda _, run=action: run())
            menu.add(item)
        menu.show_all()
        tray.set_secondary_menu(menu)  # правая кнопка
        tray.connect("activate", lambda *_: self.present())  # левая
        return tray

    def quit(self):
        if not self.process:
            self.destroy()
            return
        self.closing = True  # сначала убрать виртуальный экран, потом закрыться
        self.stop()

    def toggle(self, _button):
        if self.process:
            self.stop()
        else:
            self.start()

    def start(self):
        command = [sys.executable, "-u", SERVER, "--stats"]
        if self.wifi.get_active():
            command.append("--wifi")
        launcher = Gio.SubprocessLauncher.new(
            Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE)
        try:
            self.process = launcher.spawnv(command)
        except GLib.Error as error:
            self.stopped(f"Не удалось запустить: {error.message}")
            return
        self.failure = None
        self.log.set_text("")
        self.button.set_label("Остановить")
        self.button.get_style_context().remove_class("suggested-action")
        self.set_status("Запускаю…")
        self.read(self.process.get_stdout_pipe())

    def stop(self):
        self.set_status("Останавливаю…")
        process = self.process
        process.send_signal(signal.SIGINT)

        def force():  # на случай, если сервер не завершился сам
            if self.process is process:
                process.force_exit()
            return False

        GLib.timeout_add_seconds(8, force)

    def read(self, stream, rest=b""):
        stream.read_bytes_async(4096, GLib.PRIORITY_DEFAULT, None, self.on_output, rest)

    def on_output(self, stream, result, rest):
        chunk = stream.read_bytes_finish(result).get_data()
        if not chunk:  # конец вывода: сервер завершается
            self.process.wait_async(None, self.on_exit)
            return
        *lines, rest = (rest + chunk).split(b"\n")
        for line in lines:
            self.handle(line.decode(errors="replace"))
        self.read(stream, rest)

    def handle(self, line):
        stats = STATS.search(line)
        if stats:
            fps, delay, worst = stats.groups()
            self.details.set_text(f"{fps} кадров/с · {delay} мс (95%: {worst} мс)")
            return
        self.log.insert(self.log.get_end_iter(), line + "\n")
        if line.startswith("Жду планшет"):
            self.set_status("Жду планшет")
        elif line.startswith("Планшет подключён: "):
            how = line.split(": ", 1)[1]
            self.set_status("Планшет подключён " + ("по USB" if how == "USB" else f"по Wi-Fi ({how})"))
        elif line.startswith("Планшет отключён"):
            self.set_status("Жду планшет")
            self.details.set_text("")
        elif line.startswith("Wi-Fi: "):
            self.address.set_text(line[len("Wi-Fi: "):].capitalize())
            self.address.show()
        elif line.startswith("Сервер уже запущен"):
            self.failure = "Сервер уже запущен в другом месте, например в терминале"
        elif line.startswith(("Нет ", "Не удалось открыть")):
            self.failure = line
        elif line.startswith(("Ошибка:", "Касания отключены", "Неверный код")):
            self.details.set_text(line)

    def on_exit(self, process, result):
        process.wait_finish(result)
        ok = process.get_if_exited() and process.get_exit_status() == 0
        self.process = None
        if not self.get_visible() and not self.closing and not self.restart:
            self.present()  # сервер остановился сам: показать, что случилось
        if self.closing:
            self.destroy()
        elif self.restart:
            self.restart = False
            self.start()
        else:
            self.stopped(self.failure or ("Сервер остановлен" if ok else
                                          "Сервер завершился с ошибкой, подробности в журнале"))

    # --- окно ---

    def leave_tablet(self):
        """Не даёт окну остаться на экране планшета: там его легко потерять."""
        connector = tablet_connector()
        window = self.get_window()
        if not connector or not window or not self.get_visible():
            return True
        display = Gdk.Display.get_default()
        monitors = [display.get_monitor(i) for i in range(display.get_n_monitors())]
        tablet = next((m for m in monitors if m.get_model() == connector), None)
        others = [m for m in monitors if m is not tablet]
        frame = window.get_frame_extents()
        if tablet and others and frame.intersect(tablet.get_geometry())[0]:
            home = next((m for m in others if m.is_primary()), others[0]).get_workarea()
            self.move(home.x + max(0, home.width - frame.width) // 2,
                      home.y + max(0, home.height - frame.height) // 2)
        return True

    def set_status(self, text):
        self.status.set_markup(f"<big><b>{GLib.markup_escape_text(text)}</b></big>")

    def stopped(self, text):
        self.set_status(text)
        self.details.set_text("")
        self.address.hide()
        self.button.set_label("Запустить")
        self.button.get_style_context().add_class("suggested-action")

    def wifi_changed(self, *_):
        save_wifi(self.wifi.get_active())
        self.address.hide()
        if self.process:
            self.restart = True
            self.stop()

    def on_close(self, *_):
        self.hide()  # сервер продолжает работать, значок остаётся в трее
        return True


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="local.secondmonitor.Server")

    def do_activate(self):
        windows = self.get_windows()  # спрятанное в трей окно тоже здесь
        if windows:
            windows[0].present()
        else:
            Window(self).show_all()


if __name__ == "__main__":
    GLib.set_prgname("second-monitor")
    app = App()
    app.register()
    if app.get_is_remote():  # второй экземпляр только поднимает окно первого и выходит
        print("«Второй монитор» уже запущен, открываю его окно.")
    app.run(sys.argv)
