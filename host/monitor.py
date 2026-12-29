#!/usr/bin/env python3
"""Второй монитор: виртуальный экран (evdi) -> H.264 -> планшет по USB.

Протокол: сервер шлёт "AMON", ширину и высоту (u32 BE), затем кадры
[u32 длина][H.264 access unit]. Планшет отвечает байтом на каждый показанный кадр,
по USB присылает ещё и касания (формат - в touch.parse).
По Wi-Fi кадры идут по UDP (см. link.py).

По Wi-Fi (--wifi, экспериментально) перед этим идёт проверка кода: сервер шлёт
"AUTH" и 16 случайных байт, планшет отвечает HMAC-SHA256(код, эти байты).
Видео не шифруется.
"""
import argparse
import errno
import ctypes as C
import hashlib
import hmac
import os
import secrets
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

import link  # noqa: E402
import touch  # noqa: E402

MAX_IN_FLIGHT = 2  # больше кадров в пути = больше задержка


def make_edid(width, height, fps=60):
    """EDID с одним режимом (CVT reduced blanking)."""
    hblank, hfront, hsync = 160, 48, 32
    vfront, vsync = 3, 6
    vblank = max(int(height * fps * 0.00046 / (1 - fps * 0.00046)) + 1, vfront + vsync + 6)
    clock = round((width + hblank) * (height + vblank) * fps / 10000)  # в 10 кГц
    if clock > 0xFFFF:
        sys.exit("Слишком большое разрешение или частота для EDID")
    # размер больше настоящего, иначе Cinnamon включает масштаб 200%
    mm_w, mm_h = width * 254 // 1400, height * 254 // 1400

    e = bytearray(128)
    e[0:8] = b"\x00\xff\xff\xff\xff\xff\xff\x00"
    e[8:10] = struct.pack(">H", (12 << 10) | (14 << 5) | 24)  # "LNX"
    e[10:12] = struct.pack("<H", 1)
    e[16:25] = bytes([1, 36, 1, 3, 0x80, mm_w // 10, mm_h // 10, 120, 0x0A])
    e[25:35] = bytes.fromhex("ee91a3544c99260f5054")
    e[38:54] = b"\x01" * 16
    e[54:72] = struct.pack(
        "<H16B", clock,
        width & 0xFF, hblank & 0xFF, (width >> 8) << 4 | hblank >> 8,
        height & 0xFF, vblank & 0xFF, (height >> 8) << 4 | vblank >> 8,
        hfront, hsync, (vfront & 0xF) << 4 | vsync, 0,
        mm_w & 0xFF, mm_h & 0xFF, (mm_w >> 8) << 4 | mm_h >> 8,
        0, 0, 0x1A)
    e[72:90] = b"\x00\x00\x00\xfc\x00" + b"AndroidMon\n".ljust(13)
    khz = clock * 10 // (width + hblank)
    e[90:108] = bytes([0, 0, 0, 0xFD, 0, fps - 10, fps + 15, 30, min(khz + 10, 255),
                       clock // 1000 + 2, 0, 0x0A]) + b" " * 6
    e[108:126] = b"\x00\x00\x00\x10\x00".ljust(18, b"\x00")
    e[127] = -sum(e) & 0xFF
    return bytes(e)


class Rect(C.Structure):
    _fields_ = [("x1", C.c_int), ("y1", C.c_int), ("x2", C.c_int), ("y2", C.c_int)]


class Buffer(C.Structure):
    _fields_ = [("id", C.c_int), ("buffer", C.c_void_p), ("width", C.c_int),
                ("height", C.c_int), ("stride", C.c_int),
                ("rects", C.POINTER(Rect)), ("rect_count", C.c_int)]


class Mode(C.Structure):
    _fields_ = [("width", C.c_int), ("height", C.c_int), ("refresh_rate", C.c_int),
                ("bits_per_pixel", C.c_int), ("pixel_format", C.c_uint)]


ModeHandler = C.CFUNCTYPE(None, Mode, C.c_void_p)
UpdateHandler = C.CFUNCTYPE(None, C.c_int, C.c_void_p)


class EventContext(C.Structure):
    _fields_ = [("dpms", C.c_void_p), ("mode_changed", ModeHandler),
                ("update_ready", UpdateHandler), ("crtc_state", C.c_void_p),
                ("cursor_set", C.c_void_p), ("cursor_move", C.c_void_p),
                ("ddcci_data", C.c_void_p), ("user_data", C.c_void_p)]


class EvdiSource:
    """Отдаёт кадры BGRx виртуального монитора. Кадр появляется только при изменениях."""

    def __init__(self, width, height, fps):
        try:
            lib = C.CDLL("libevdi.so.1")
        except OSError:
            sys.exit("Нет libevdi. Установите пакет .deb или выполните: sudo ./setup.sh")
        h = C.c_void_p
        lib.evdi_check_device.argtypes = [C.c_int]
        lib.evdi_open.argtypes, lib.evdi_open.restype = [C.c_int], h
        lib.evdi_connect.argtypes = [h, C.c_char_p, C.c_uint, C.c_uint32]
        lib.evdi_disconnect.argtypes = lib.evdi_close.argtypes = [h]
        lib.evdi_register_buffer.argtypes = [h, Buffer]
        lib.evdi_unregister_buffer.argtypes = [h, C.c_int]
        lib.evdi_request_update.argtypes = [h, C.c_int]
        lib.evdi_request_update.restype = C.c_bool
        lib.evdi_grab_pixels.argtypes = [h, C.POINTER(Rect), C.POINTER(C.c_int)]
        lib.evdi_handle_events.argtypes = [h, C.POINTER(EventContext)]
        lib.evdi_get_event_ready.argtypes = [h]
        self.lib = lib

        cards = [i for i in range(16) if lib.evdi_check_device(i) == 0]
        if not cards:
            sys.exit("Нет устройства evdi. Перезагрузите компьютер (из исходников: sudo ./setup.sh)")
        self.handle = lib.evdi_open(cards[0])
        if not self.handle:
            sys.exit(f"Не удалось открыть /dev/dri/card{cards[0]}")

        self.rects = (Rect * 16)()
        self.memory = None
        self.size = None
        self.pending = False  # запрошено обновление, ждём update_ready
        self.fresh = False    # в буфере есть неотправленный кадр
        self.context = EventContext()
        self.context.mode_changed = ModeHandler(self._mode_changed)
        self.context.update_ready = UpdateHandler(lambda *_: self._grab())
        self.fd = lib.evdi_get_event_ready(self.handle)
        edid = make_edid(width, height, fps)
        lib.evdi_connect(self.handle, edid, len(edid), width * height)

    def _mode_changed(self, mode, _):
        if self.memory is not None:
            self.lib.evdi_unregister_buffer(self.handle, 0)
        stride = mode.width * 4
        self.memory = (C.c_ubyte * (stride * mode.height))()
        self.size = (mode.width, mode.height)
        self.pending = self.fresh = False
        self.lib.evdi_register_buffer(self.handle, Buffer(
            0, C.addressof(self.memory), mode.width, mode.height, stride, self.rects, 16))
        print(f"Режим экрана: {mode.width}x{mode.height}@{mode.refresh_rate}")

    def _grab(self):
        count = C.c_int(16)
        self.lib.evdi_grab_pixels(self.handle, self.rects, C.byref(count))
        self.pending = False
        self.fresh = self.fresh or count.value > 0

    def poll(self, timeout):
        if self.memory is not None and not self.pending:
            self.pending = True
            if self.lib.evdi_request_update(self.handle, 0):
                self._grab()
                return
        if select.select([self.fd], [], [], timeout)[0]:
            self.lib.evdi_handle_events(self.handle, C.byref(self.context))

    def take(self, force=False):
        """Копия кадра, если он изменился (force - в любом случае)."""
        if self.memory is None or not (self.fresh or force):
            return None
        self.fresh = False
        return bytes(self.memory)

    def close(self):
        self.lib.evdi_disconnect(self.handle)
        self.lib.evdi_close(self.handle)


class TestSource:
    """Движущаяся картинка вместо экрана: проверка планшета без evdi."""

    def __init__(self, width, height, fps):
        self.size, self.period, self.next, self.n = (width, height), 1 / fps, 0, 0

    def poll(self, timeout):
        time.sleep(max(0, min(timeout, self.next - time.monotonic())))

    def take(self, force=False):
        if time.monotonic() < self.next and not force:
            return None
        self.next = time.monotonic() + self.period
        width, height = self.size
        x = self.n * 16 % width
        self.n += 1
        row = bytearray(b"\x40\x20\x20\x00" * width)
        row[x * 4:(x + 32) * 4] = b"\xff" * len(row[x * 4:(x + 32) * 4])
        return bytes(row) * height

    def close(self):
        pass


class Encoder:
    def __init__(self, width, height, fps, name):
        if name == "va":
            chain = ("vapostproc ! video/x-raw(memory:VAMemory),format=NV12 ! "
                     "vah264lpenc rate-control=cqp qpi=23 qpp=23 key-int-max=600 "
                     "b-frames=0 ref-frames=1 target-usage=7 ! "
                     # без этого профиля декодер планшета придерживает кадры
                     "video/x-h264,profile=constrained-baseline")
        else:
            chain = ("videoconvert n-threads=4 ! video/x-raw,format=NV12 ! "
                     "x264enc tune=zerolatency speed-preset=ultrafast key-int-max=600 pass=qual quantizer=21 bitrate=40000")
        self.pipeline = Gst.parse_launch(
            "appsrc name=in is-live=true format=time do-timestamp=true "
            f"caps=video/x-raw,format=BGRx,width={width},height={height},framerate={fps}/1 ! "
            f"{chain} ! h264parse config-interval=-1 ! "
            "video/x-h264,stream-format=byte-stream,alignment=au ! "
            "appsink name=out sync=false")
        self.source = self.pipeline.get_by_name("in")
        self.sink = self.pipeline.get_by_name("out")
        self.pipeline.set_state(Gst.State.PLAYING)

    def encode(self, frame):
        self.source.emit("push-buffer", Gst.Buffer.new_wrapped(frame))
        sample = self.sink.emit("try-pull-sample", Gst.SECOND)
        if sample is None:
            raise RuntimeError("Кодировщик не отдал кадр. Попробуйте --encoder x264")
        buf = sample.get_buffer()
        return buf.extract_dup(0, buf.get_size())

    def close(self):
        self.pipeline.set_state(Gst.State.NULL)


def open_touchscreen(width, height):
    try:
        # те же миллиметры, что в EDID
        return touch.Touchscreen(width * 254 // 1400, height * 254 // 1400)
    except PermissionError:
        print("Касания отключены: нет доступа к /dev/uinput. Выполните: sudo ./setup-touch.sh")
    except Exception as error:  # без касаний монитор всё равно должен работать
        print("Касания отключены:", error)
    return None


# Ctrl+C и «Остановить» только ставят флаг, а циклы его проверяют: исключение
# KeyboardInterrupt терялось внутри вызовов libevdi, и сервер продолжал работать
stop = threading.Event()


def serve(channel, source, args, allow_touch):
    encoder = size = screen = None
    delays, report, first = [], time.monotonic(), True
    try:
        while not stop.is_set():
            source.poll(0.004)
            received = channel.poll()
            if received is None:
                return
            shown, touches = received
            if screen:
                for fingers in touches:
                    screen.update(fingers)
            if args.stats:
                delays += shown
            if source.size != size:
                if size is not None:
                    return  # планшет переподключится и получит новый размер
                if source.size is None:
                    continue
                size = source.size
                encoder = Encoder(*size, args.fps, args.encoder)
                channel.start(*size)
                if allow_touch:
                    screen = open_touchscreen(*size)
            if channel.pending() < MAX_IN_FLIGHT:
                started = time.monotonic()
                frame = source.take(force=first)
                if frame is not None:
                    data = encoder.encode(frame)
                    channel.send(data, started)
                    first = False
            if args.stats and delays and time.monotonic() - report >= 2:
                delays.sort()
                print(f"кадров/с: {len(delays) / (time.monotonic() - report):5.1f}   "
                      f"задержка ПК->планшет->ПК: {delays[len(delays) // 2]:.0f} мс "
                      f"(95%: {delays[int(len(delays) * 0.95)]:.0f} мс)")
                delays, report = [], time.monotonic()
    finally:
        if screen:
            screen.close()  # заодно отпускает все пальцы
        if encoder:
            encoder.close()
        channel.close()


APP = "local.secondmonitor/.MainActivity"
# через этот вход приложение принимает адрес и код; открыть его может только adb
SETUP = "local.secondmonitor/.Setup"
CODE_FILE = os.path.expanduser("~/.config/second-monitor/code")


def adb(*args):
    return subprocess.run(["adb", *args], capture_output=True, text=True, timeout=15)


def watch_usb(port):
    """Пробрасывает порт на планшеты по USB и открывает приложение при подключении."""
    started = set()
    while True:
        try:
            lines = adb("devices", "-l").stdout.splitlines()[1:]
            present = {line.split()[0] for line in lines
                       if line.split()[1:2] == ["device"] and " usb:" in line}
            started &= present  # после отключения кабеля запустим снова
            for serial in present:
                # повторяем каждый раз: проброс пропадает вместе с подключением
                adb("-s", serial, "reverse", f"tcp:{port}", f"tcp:{port}")
                if serial in started:
                    continue
                started.add(serial)
                if adb("-s", serial, "shell", "pm", "path", APP.split("/")[0]).returncode:
                    continue  # на этом устройстве приложения нет
                adb("-s", serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
                # заодно передаём по кабелю настройки для Wi-Fi
                adb("-s", serial, "shell", "am", "start", "-n", SETUP,
                    "--es", "host", lan_address(), "--es", "code", pairing_code())
                print("Открываю приложение на планшете")
        except (OSError, subprocess.TimeoutExpired) as error:
            print("adb:", error)
        time.sleep(2)


def pairing_code():
    """Код для Wi-Fi: создаётся один раз и хранится только для владельца.

    Он длинный, чтобы его нельзя было подобрать по перехваченному обмену.
    """
    try:
        with open(CODE_FILE) as f:
            code = f.read().strip()
        if len(code) >= 12:
            return code
    except FileNotFoundError:
        pass
    code = "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(12))
    os.makedirs(os.path.dirname(CODE_FILE), exist_ok=True)
    with os.fdopen(os.open(CODE_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(code)
    return code


def answer_search(port, code):
    """Отвечает планшету, который ищет компьютер в локальной сети.

    Запрос: "SM?" и 16 случайных байт. Ответ: "SM!" и HMAC(код, "find" + эти байты),
    чтобы планшет отличил свой компьютер от чужого.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("0.0.0.0", port))
    except OSError as error:
        print("Поиск по сети не работает:", error)
        return
    while True:
        try:
            data, peer = sock.recvfrom(64)
            if len(data) == 19 and data.startswith(b"SM?"):
                proof = hmac.new(code.encode(), b"find" + data[3:], hashlib.sha256).digest()
                sock.sendto(b"SM!" + proof, peer)
        except OSError as error:
            print("Поиск по сети:", error)
            time.sleep(1)


def lan_address():
    """Адрес в локальной сети (пакеты не отправляются)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
        except OSError:
            return "не найден"


def authorized(conn, code):
    nonce = secrets.token_bytes(16)
    conn.sendall(b"AUTH" + nonce)
    expected = hmac.new(code.encode(), nonce, hashlib.sha256).digest()
    answer = b""
    while len(answer) < len(expected):
        part = conn.recv(len(expected) - len(answer))
        if not part:
            return False
        answer += part
    return hmac.compare_digest(answer, expected)


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--size", default="1920x1200")
    p.add_argument("--fps", type=int, default=60)
    p.add_argument("--port", type=int, default=7110)
    p.add_argument("--encoder", choices=["va", "x264"], default="va")
    p.add_argument("--test", action="store_true", help="тестовая картинка вместо экрана")
    p.add_argument("--wifi", action="store_true",
                   help="принимать подключения по сети (экспериментально)")
    p.add_argument("--stats", action="store_true",
                   help="каждые 2 с печатать кадры/с и задержку")
    args = p.parse_args()
    width, height = map(int, args.size.split("x"))

    Gst.init(None)
    # занятый порт = уже работающий сервер; проверка идёт до создания виртуального экрана
    try:
        server = socket.create_server(("0.0.0.0" if args.wifi else "127.0.0.1", args.port))
    except OSError as error:
        if error.errno != errno.EADDRINUSE:
            raise
        sys.exit(f"Сервер уже запущен (порт {args.port} занят): в окне «Второй монитор» или в терминале.")
    source = (TestSource if args.test else EvdiSource)(width, height, args.fps)
    if args.wifi:
        code = pairing_code()
        print(f"Wi-Fi: адрес {lan_address()}, код {code}")
        threading.Thread(target=answer_search, args=(args.port, code), daemon=True).start()
    if shutil.which("adb"):
        threading.Thread(target=watch_usb, args=(args.port,), daemon=True).start()
    blocked = {}  # адрес -> до какого времени не принимать после неверного кода
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    print("Жду планшет.")
    try:
        server.settimeout(0.01)
        while not stop.is_set():
            source.poll(0.05)
            try:
                conn, (host, _) = server.accept()
            except TimeoutError:
                continue
            with conn:
                try:
                    if host != "127.0.0.1":
                        if time.monotonic() < blocked.get(host, 0):
                            continue
                        conn.settimeout(3)
                        if not authorized(conn, code):
                            blocked[host] = time.monotonic() + 10
                            print("Неверный код от", host)
                            continue
                    conn.settimeout(5)
                    print("Планшет подключён:", "USB" if host == "127.0.0.1" else host)
                    # касания только по кабелю и только на настоящем виртуальном экране
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    usb = host == "127.0.0.1"
                    channel = link.TcpLink(conn) if usb else link.UdpLink(conn)
                    serve(channel, source, args, usb and not args.test)
                    print("Планшет отключён")
                except (OSError, RuntimeError) as error:
                    print("Ошибка:", error)
    finally:
        source.close()


if __name__ == "__main__":
    main()
