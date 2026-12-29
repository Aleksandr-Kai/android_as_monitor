"""Доставка кадров планшету: по кабелю TCP, по Wi-Fi - UDP с досылкой потерь.

UDP. TCP-соединение остаётся для проверки кода и закрытия сеанса. Сервер шлёт по нему
"AMOU", ширину, высоту (u32), UDP-порт (u16) и 16 байт метки. Дальше всё по UDP:
  планшет: "H" метка - свой адрес; "A" кадр(u32) - этот и все прежние показаны;
           "N" кадр(u32) n(u16) n*номер(u16) - дослать пакеты (n = 0: все)
  сервер:  кадр(u32) номер(u16) всего(u16) данные
Если подтверждения долго нет, сервер повторяет последний пакет кадра: увидев его,
планшет запрашивает недостающее. Кадры не пропускаются, поэтому картинка не портится.
"""
import secrets
import select
import socket
import struct
import time

import touch

PAYLOAD = 1400
PROBE = 0.03   # через сколько секунд тишины напоминать о кадре
GIVE_UP = 3.0  # столько без подтверждения - связь потеряна


class TcpLink:
    def __init__(self, conn):
        self.conn = conn
        self.incoming = bytearray()
        self.sent = []  # время отправки кадров без подтверждения

    def start(self, width, height):
        self.conn.sendall(b"AMON" + struct.pack(">II", width, height))

    def send(self, data, started):
        self.conn.sendall(struct.pack(">I", len(data)) + data)
        self.sent.append(started)

    def pending(self):
        return len(self.sent)

    def poll(self):
        """(задержки показанных кадров в мс, касания); None, если планшет отключился."""
        delays, touches = [], []
        if select.select([self.conn], [], [], 0)[0]:
            data = self.conn.recv(4096)
            if not data:
                return None
            self.incoming += data
            acks, touches = touch.parse(self.incoming)
            for _ in range(acks):
                if self.sent:
                    delays.append((time.monotonic() - self.sent.pop(0)) * 1000)
        return delays, touches

    def close(self):
        pass


class UdpLink:
    def __init__(self, conn):
        self.conn = conn
        self.peer_host = conn.getpeername()[0]
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 << 20)
        self.sock.bind(("0.0.0.0", 0))
        self.frame = 0
        self.frames = {}  # номер -> [пакеты, начало, последняя отправка]

    def start(self, width, height):
        token = secrets.token_bytes(16)
        self.conn.sendall(b"AMOU" + struct.pack(">IIH", width, height,
                                                self.sock.getsockname()[1]) + token)
        self.sock.settimeout(0.2)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                data, peer = self.sock.recvfrom(64)
            except TimeoutError:
                continue
            if peer[0] == self.peer_host and data == b"H" + token:
                self.peer = peer
                self.sock.settimeout(1)
                return
        raise OSError("планшет не ответил по UDP (брандмауэр?)")

    def _transmit(self, packet):
        self.sock.sendto(packet, self.peer)

    def send(self, data, started):
        count = (len(data) + PAYLOAD - 1) // PAYLOAD
        packets = [struct.pack(">IHH", self.frame, i, count) + data[i * PAYLOAD:(i + 1) * PAYLOAD]
                   for i in range(count)]
        self.frames[self.frame] = [packets, started, time.monotonic()]
        self.frame += 1
        for packet in packets:
            self._transmit(packet)

    def pending(self):
        return len(self.frames)

    def poll(self):
        if select.select([self.conn], [], [], 0)[0] and not self.conn.recv(64):
            return None
        delays = []
        while select.select([self.sock], [], [], 0)[0]:
            data, peer = self.sock.recvfrom(4096)
            if peer != self.peer or len(data) < 5:
                continue
            kind, frame = data[:1], struct.unpack_from(">I", data, 1)[0]
            if kind == b"A":
                for done in [f for f in self.frames if f <= frame]:
                    delays.append((time.monotonic() - self.frames.pop(done)[1]) * 1000)
            elif kind == b"N" and frame in self.frames and len(data) >= 7:
                packets = self.frames[frame][0]
                n = struct.unpack_from(">H", data, 5)[0]
                wanted = struct.unpack_from(f">{n}H", data, 7) if n else range(len(packets))
                for i in wanted:
                    if i < len(packets):
                        self._transmit(packets[i])
                self.frames[frame][2] = time.monotonic()
        if self.frames:
            oldest = self.frames[min(self.frames)]
            now = time.monotonic()
            if now - oldest[1] > GIVE_UP:
                raise OSError("планшет перестал отвечать")
            if now - oldest[2] > PROBE:
                self._transmit(oldest[0][-1])
                oldest[2] = now
        return delays, []  # касаний по Wi-Fi нет

    def close(self):
        self.sock.close()
