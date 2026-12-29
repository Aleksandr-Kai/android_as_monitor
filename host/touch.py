"""Виртуальный тачскрин (uinput), привязанный в Cinnamon к экрану планшета."""
import fcntl
import os
import queue
import struct
import threading
import time

from gi.repository import Gio

VENDOR, PRODUCT = 0x1209, 0x5D01
SLOTS = 10
RANGE = 65535  # координаты от планшета

UI_DEV_CREATE, UI_DEV_DESTROY = 0x5501, 0x5502
UI_DEV_SETUP, UI_ABS_SETUP = 0x405C5503, 0x401C5504
UI_SET_EVBIT, UI_SET_KEYBIT, UI_SET_ABSBIT, UI_SET_PROPBIT = (
    0x40045564, 0x40045565, 0x40045567, 0x4004556E)
EV_SYN, EV_KEY, EV_ABS = 0, 1, 3
BTN_TOUCH, INPUT_PROP_DIRECT = 0x14A, 1
ABS_X, ABS_Y, MT_SLOT, MT_X, MT_Y, MT_ID = 0, 1, 0x2F, 0x35, 0x36, 0x39


def bind_to_monitor():
    """Указывает Cinnamon, что касания относятся к экрану планшета."""
    state = Gio.bus_get_sync(Gio.BusType.SESSION).call_sync(
        "org.cinnamon.Muffin.DisplayConfig", "/org/cinnamon/Muffin/DisplayConfig",
        "org.cinnamon.Muffin.DisplayConfig", "GetCurrentState",
        None, None, 0, 5000, None).unpack()
    for (_, vendor, product, serial), _, _ in state[1]:
        if vendor == "LNX" and product == "AndroidMon":
            settings = Gio.Settings.new_with_path(
                "org.cinnamon.desktop.peripherals.touchscreen",
                f"/org/cinnamon/desktop/peripherals/touchscreens/{VENDOR:04x}:{PRODUCT:04x}/")
            settings.set_strv("output", [vendor, product, serial])
            Gio.Settings.sync()
            return True
    return False


class Touchscreen:
    """Виртуальный сенсор, который появляется только при первом касании.

    Увидев новый сенсор, Cinnamon прячет курсор, и движение уже работающей мыши его
    не возвращает. Поэтому до касания сенсора в системе нет.
    """

    def __init__(self, width_mm, height_mm):
        if not os.access("/dev/uinput", os.W_OK):
            raise PermissionError("нет доступа к /dev/uinput")
        self.size = width_mm, height_mm
        self.queue = queue.Queue()  # состояния пальцев, None - конец
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def update(self, fingers):
        """fingers: {номер: (x, y)} - все пальцы, которые сейчас касаются экрана."""
        self.queue.put(fingers)

    def close(self):
        self.queue.put(None)
        self.thread.join()

    def _run(self):
        device = None
        try:
            while (fingers := self.queue.get()) is not None:
                if device is None:
                    if not fingers:
                        continue
                    # привязка здесь, а не при подключении: пока Cinnamon настраивает
                    # новый экран, он не отвечает, а экран ждёт наш главный цикл
                    if not bind_to_monitor():
                        print("Касания отключены: экран планшета не найден в настройках")
                        return
                    device = Device(*self.size)
                    time.sleep(0.5)  # иначе Cinnamon пропустит первое касание
                device.update(fingers)
                time.sleep(0.005)  # накопившееся за паузу не должно слиться в один миг
        except Exception as error:  # без касаний монитор всё равно должен работать
            print("Касания отключены:", error)
        finally:
            if device:
                device.close()


class Device:
    def __init__(self, width_mm, height_mm):
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        self.slots = {}  # номер пальца на планшете -> слот
        self.next_id = 0
        for request, values in ((UI_SET_EVBIT, (EV_KEY, EV_ABS)),
                                (UI_SET_KEYBIT, (BTN_TOUCH,)),
                                (UI_SET_PROPBIT, (INPUT_PROP_DIRECT,))):
            for value in values:
                fcntl.ioctl(self.fd, request, value)
        axes = ((ABS_X, RANGE, width_mm), (ABS_Y, RANGE, height_mm),
                (MT_X, RANGE, width_mm), (MT_Y, RANGE, height_mm),
                (MT_SLOT, SLOTS - 1, 0), (MT_ID, RANGE, 0))
        for code, maximum, mm in axes:
            fcntl.ioctl(self.fd, UI_SET_ABSBIT, code)
            resolution = maximum // mm if mm else 0
            fcntl.ioctl(self.fd, UI_ABS_SETUP,
                        struct.pack("H2x6i", code, 0, 0, maximum, 0, 0, resolution))
        fcntl.ioctl(self.fd, UI_DEV_SETUP, struct.pack(
            "4H80sI", 3, VENDOR, PRODUCT, 1, b"Second Monitor Touch", 0))
        fcntl.ioctl(self.fd, UI_DEV_CREATE)

    def _emit(self, kind, code, value):
        os.write(self.fd, struct.pack("llHHi", 0, 0, kind, code, value))

    def update(self, fingers):
        """fingers: {номер: (x, y)} - все пальцы, которые сейчас касаются экрана."""
        for finger in [f for f in self.slots if f not in fingers]:
            self._emit(EV_ABS, MT_SLOT, self.slots.pop(finger))
            self._emit(EV_ABS, MT_ID, -1)
        for finger, (x, y) in fingers.items():
            new = finger not in self.slots
            if new:
                free = set(range(SLOTS)) - set(self.slots.values())
                if not free:
                    continue
                self.slots[finger] = min(free)
            self._emit(EV_ABS, MT_SLOT, self.slots[finger])
            if new:
                self.next_id = (self.next_id + 1) % RANGE
                self._emit(EV_ABS, MT_ID, self.next_id)
            self._emit(EV_ABS, MT_X, x)
            self._emit(EV_ABS, MT_Y, y)
        self._emit(EV_KEY, BTN_TOUCH, int(bool(self.slots)))
        if self.slots:
            x, y = fingers[min(self.slots, key=self.slots.get)]
            self._emit(EV_ABS, ABS_X, x)
            self._emit(EV_ABS, ABS_Y, y)
        self._emit(EV_SYN, 0, 0)

    def close(self):
        self.update({})
        fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        os.close(self.fd)


def parse(data):
    """Разбирает сообщения планшета из bytearray, оставляя в нём неполный хвост.

    1 - кадр показан; 2, n, n * (номер u8, x u16, y u16) - касания.
    Возвращает (число подтверждений, список состояний пальцев).
    """
    acks, touches, i = 0, [], 0
    while i < len(data):
        if data[i] == 1:
            acks, i = acks + 1, i + 1
        elif data[i] == 2:
            if i + 2 > len(data) or i + 2 + data[i + 1] * 5 > len(data):
                break
            end = i + 2 + data[i + 1] * 5
            touches.append({f: (x, y) for f, x, y in struct.iter_unpack(">BHH", bytes(data[i + 2:end]))})
            i = end
        else:
            raise RuntimeError("Неизвестное сообщение от планшета")
    del data[:i]
    return acks, touches
