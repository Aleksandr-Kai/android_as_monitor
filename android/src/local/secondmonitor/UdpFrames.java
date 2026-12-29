package local.secondmonitor;

import java.io.IOException;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.SocketTimeoutException;
import java.nio.ByteBuffer;
import java.util.HashMap;

/** Приём кадров по UDP с запросом потерянных пакетов (протокол описан в host/link.py). */
final class UdpFrames {
    private static final int PAYLOAD = 1400;

    private static final class Frame {
        final byte[][] parts;
        int missing;

        Frame(int count) {
            parts = new byte[count][];
            missing = count;
        }
    }

    private final DatagramSocket socket = new DatagramSocket();
    private final byte[] hello = new byte[17];
    private final HashMap<Integer, Frame> frames = new HashMap<Integer, Frame>();
    private final DatagramPacket packet = new DatagramPacket(new byte[2048], 2048);
    private int expected;          // следующий кадр для декодера
    private volatile int shown = -1;
    private long lastRequest;
    private boolean started;

    UdpFrames(InetAddress host, int port, byte[] token) throws IOException {
        socket.setReceiveBufferSize(4 << 20);
        socket.connect(host, port);
        socket.setSoTimeout(8);
        hello[0] = 'H';
        System.arraycopy(token, 0, hello, 1, 16);
        send(hello);
    }

    private void send(byte[] data) throws IOException {
        socket.send(new DatagramPacket(data, data.length));
    }

    /** Кадр показан (вызывается из потока вывода). */
    void shown(int frame) throws IOException {
        shown = frame;
        send(ByteBuffer.allocate(5).put((byte) 'A').putInt(frame).array());
    }

    /** Следующий по порядку кадр целиком. Бросает исключение, когда сокет закрыт. */
    byte[] next() throws IOException {
        while (true) {
            Frame frame = frames.get(expected);
            if (frame != null && frame.missing == 0) {
                frames.remove(expected++);
                return join(frame);
            }
            try {
                socket.receive(packet);
            } catch (SocketTimeoutException e) {
                if (!started) {
                    send(hello);
                } else if (!frames.isEmpty()) {
                    request();
                }
                continue;
            }
            if (packet.getLength() < 8) {
                continue;
            }
            started = true;
            ByteBuffer data = ByteBuffer.wrap(packet.getData(), 0, packet.getLength());
            int id = data.getInt();
            int index = data.getShort() & 0xffff;
            int count = data.getShort() & 0xffff;
            if (id < expected) {
                // сервер напоминает о старом кадре: значит, подтверждение потерялось
                if (shown >= 0) {
                    shown(shown);
                }
                continue;
            }
            if (id > expected + 8 || index >= count) {
                continue;
            }
            Frame target = frames.get(id);
            if (target == null) {
                target = new Frame(count);
                frames.put(id, target);
            }
            if (index < target.parts.length && target.parts[index] == null) {
                byte[] part = new byte[data.remaining()];
                data.get(part);
                target.parts[index] = part;
                target.missing--;
            }
            Frame wanted = frames.get(expected);
            boolean gap = wanted == null || wanted.missing > 0;
            if (gap && (id > expected || index == count - 1)) {
                request();
            }
        }
    }

    private void request() throws IOException {
        long now = System.nanoTime();
        if (now - lastRequest < 10_000_000) {
            return;
        }
        lastRequest = now;
        Frame frame = frames.get(expected);
        int missing = frame == null ? 0 : Math.min(frame.missing, 600);
        ByteBuffer message = ByteBuffer.allocate(7 + 2 * missing);
        message.put((byte) 'N').putInt(expected).putShort((short) missing);
        for (int i = 0, n = 0; n < missing; i++) {
            if (frame.parts[i] == null) {
                message.putShort((short) i);
                n++;
            }
        }
        send(message.array());
    }

    private static byte[] join(Frame frame) {
        int length = 0;
        for (byte[] part : frame.parts) {
            length += part.length;
        }
        byte[] result = new byte[length];
        int at = 0;
        for (byte[] part : frame.parts) {
            System.arraycopy(part, 0, result, at, part.length);
            at += part.length;
        }
        return result;
    }

    void close() {
        socket.close();
    }
}
