package local.secondmonitor;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.ComponentName;
import android.content.DialogInterface;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.res.ColorStateList;
import android.graphics.BitmapFactory;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.media.MediaCodec;
import android.media.MediaFormat;
import android.os.Bundle;
import android.text.InputType;
import android.view.Gravity;
import android.view.MotionEvent;
import android.view.Surface;
import android.view.SurfaceHolder;
import android.view.SurfaceView;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.EditText;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.TextView;

import java.io.BufferedInputStream;
import java.io.DataInputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.Arrays;
import java.util.Locale;
import java.security.GeneralSecurityException;
import java.util.concurrent.ConcurrentLinkedQueue;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

public class MainActivity extends Activity implements SurfaceHolder.Callback {
    private static final int PORT = 7110;
    private TextView status;
    private LinearLayout panel; // экран ожидания: надпись и кнопки
    private SharedPreferences prefs;
    private volatile boolean running;
    private volatile Socket socket;
    private Thread worker;
    // касания ждут отправки; принимаются, только пока идёт картинка по USB
    private final ConcurrentLinkedQueue<byte[]> touches = new ConcurrentLinkedQueue<byte[]>();
    private volatile boolean touchEnabled;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);

        SurfaceView view = new SurfaceView(this);
        view.getHolder().addCallback(this);
        view.setOnTouchListener(new View.OnTouchListener() {
            public boolean onTouch(View v, MotionEvent event) {
                if (touchEnabled) {
                    int action = event.getActionMasked();
                    if (action == MotionEvent.ACTION_UP || action == MotionEvent.ACTION_POINTER_UP) {
                        // сначала конечное положение пальца, затем - что он отпущен
                        touches.add(encodeTouch(v, event, -1));
                        touches.add(encodeTouch(v, event, event.getActionIndex()));
                    } else {
                        touches.add(encodeTouch(v, event, -1));
                    }
                }
                return true;
            }
        });
        status = new TextView(this);
        status.setTextColor(0xffe8eaed);
        status.setTextSize(22);
        status.setGravity(Gravity.CENTER);
        // имя задано явно: getPreferences() назвал бы файл по входу (MainActivity или Setup)
        prefs = getSharedPreferences("MainActivity", MODE_PRIVATE);
        applySetup(getIntent());

        LinearLayout buttons = new LinearLayout(this);
        buttons.addView(button("Wi-Fi", 0xff3d6df2, new View.OnClickListener() {
            public void onClick(View v) {
                wifiDialog();
            }
        }));
        buttons.addView(button("Закрыть", 0xff2c2f36, new View.OnClickListener() {
            public void onClick(View v) {
                finishAndRemoveTask();
            }
        }));

        panel = new LinearLayout(this);
        panel.setOrientation(LinearLayout.VERTICAL);
        panel.setGravity(Gravity.CENTER);
        panel.setBackgroundColor(0xff15181a); // цвет подложки логотипа
        ImageView logo = new ImageView(this);
        try {
            logo.setImageBitmap(BitmapFactory.decodeStream(getAssets().open("logo.png")));
        } catch (IOException e) {
            logo.setVisibility(View.GONE); // без картинки приложение всё равно работает
        }
        panel.addView(logo, new LinearLayout.LayoutParams(dp(260), dp(260)));
        panel.addView(status);
        LinearLayout.LayoutParams below = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.WRAP_CONTENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        below.topMargin = dp(32);
        panel.addView(buttons, below);

        FrameLayout root = new FrameLayout(this);
        root.addView(view);
        root.addView(panel);
        setContentView(root);
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        applySetup(intent);
    }

    /** Сохраняет адрес и код, присланные компьютером по кабелю (только через вход Setup). */
    private void applySetup(Intent intent) {
        ComponentName entry = intent.getComponent();
        String host = intent.getStringExtra("host");
        String code = intent.getStringExtra("code");
        if (entry != null && entry.getClassName().endsWith(".Setup") && host != null && code != null) {
            prefs.edit().putString("host", host).putString("code", code).apply();
        }
    }

    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    /** Скруглённая кнопка с откликом на нажатие. */
    private Button button(String text, int color, View.OnClickListener action) {
        Button b = new Button(this);
        b.setText(text);
        b.setAllCaps(false);
        b.setTextSize(17);
        b.setTextColor(0xffffffff);
        GradientDrawable shape = new GradientDrawable();
        shape.setColor(color);
        shape.setCornerRadius(dp(28));
        b.setBackground(new RippleDrawable(ColorStateList.valueOf(0x40ffffff), shape, null));
        b.setStateListAnimator(null);
        b.setOnClickListener(action);
        LinearLayout.LayoutParams size = new LinearLayout.LayoutParams(dp(180), dp(56));
        size.setMargins(dp(8), 0, dp(8), 0);
        b.setLayoutParams(size);
        return b;
    }

    @Override
    public void onWindowFocusChanged(boolean focus) {
        super.onWindowFocusChanged(focus);
        getWindow().getDecorView().setSystemUiVisibility(
                View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                        | View.SYSTEM_UI_FLAG_FULLSCREEN
                        | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                        | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                        | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION
                        | View.SYSTEM_UI_FLAG_LAYOUT_STABLE);
    }

    @Override
    public void surfaceCreated(SurfaceHolder holder) {
        final Surface surface = holder.getSurface();
        running = true;
        worker = new Thread(new Runnable() {
            public void run() {
                connectLoop(surface);
            }
        });
        worker.start();
    }

    @Override
    public void surfaceChanged(SurfaceHolder holder, int format, int width, int height) {
    }

    @Override
    public void surfaceDestroyed(SurfaceHolder holder) {
        running = false;
        close(socket);
        worker.interrupt();
        try {
            worker.join(2000);
        } catch (InterruptedException ignored) {
        }
    }

    private void show(final String text) {
        runOnUiThread(new Runnable() {
            public void run() {
                status.setText(text);
                // пустой текст - идёт картинка, экран ожидания не нужен
                panel.setVisibility(text.length() == 0 ? View.GONE : View.VISIBLE);
            }
        });
    }

    private static void close(Socket s) {
        if (s != null) {
            try {
                s.close();
            } catch (IOException ignored) {
            }
        }
    }

    /** Все пальцы на экране: 2, n, n * (номер, x, y); координаты 0..65535. */
    private static byte[] encodeTouch(View view, MotionEvent event, int lifted) {
        int count = event.getActionMasked() == MotionEvent.ACTION_CANCEL ? 0 : event.getPointerCount();
        ByteBuffer message = ByteBuffer.allocate(2 + 5 * count);
        message.put((byte) 2).put((byte) 0);
        int sent = 0;
        for (int i = 0; i < count; i++) {
            if (i != lifted) {
                message.put((byte) event.getPointerId(i));
                message.putShort(scale(event.getX(i), view.getWidth()));
                message.putShort(scale(event.getY(i), view.getHeight()));
                sent++;
            }
        }
        message.put(1, (byte) sent);
        byte[] result = new byte[message.position()];
        message.flip();
        message.get(result);
        return result;
    }

    private static short scale(float value, int size) {
        return (short) Math.max(0, Math.min(65535, Math.round(value * 65535 / Math.max(1, size - 1))));
    }

    private void wifiDialog() {
        // поля берут оформление из темы окна, а не из старой темы приложения
        AlertDialog.Builder dialogBuilder =
                new AlertDialog.Builder(this, android.R.style.Theme_Material_Dialog_Alert);
        final EditText host = new EditText(dialogBuilder.getContext());
        host.setHint("Адрес компьютера");
        host.setSingleLine(true);
        host.setText(prefs.getString("host", ""));
        final EditText code = new EditText(dialogBuilder.getContext());
        code.setHint("Код");
        code.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_VISIBLE_PASSWORD);
        code.setText(prefs.getString("code", ""));
        LinearLayout fields = new LinearLayout(dialogBuilder.getContext());
        fields.setOrientation(LinearLayout.VERTICAL);
        fields.setPadding(dp(20), dp(8), dp(20), 0);
        fields.addView(host);
        fields.addView(code);
        dialogBuilder
                .setTitle("Подключение по Wi-Fi")
                .setView(fields)
                .setPositiveButton("Сохранить", new DialogInterface.OnClickListener() {
                    public void onClick(DialogInterface dialog, int which) {
                        prefs.edit().putString("host", host.getText().toString().trim())
                                .putString("code", code.getText().toString().trim()).apply();
                    }
                })
                .setNegativeButton("Отмена", null)
                .show();
    }

    private void connectLoop(Surface surface) {
        String problem = "";
        while (running) {
            show("Нет подключения" + problem);
            // сначала кабель, затем сохранённый адрес Wi-Fi, затем поиск по сети
            try {
                connect(surface, "127.0.0.1");
                String saved = prefs.getString("host", "");
                if (running && (saved.length() == 0 || !connect(surface, saved))) {
                    String found = search();
                    if (running && found != null) {
                        // ответ проверен кодом, так что адрес можно запомнить сразу
                        prefs.edit().putString("host", found).apply();
                        connect(surface, found);
                    }
                }
                problem = "";
            } catch (WrongCode e) {
                problem = "\n\nWi-Fi: компьютер не принял код";
            }
            try {
                Thread.sleep(500);
            } catch (InterruptedException e) {
                return;
            }
        }
    }

    /** true, если соединение установилось (даже если потом оборвалось). */
    private boolean connect(Surface surface, String host) throws WrongCode {
        if (!running) {
            return false;
        }
        boolean connected = false;
        try {
            socket = new Socket();
            socket.connect(new InetSocketAddress(host, PORT), 1500);
            connected = true;
            socket.setTcpNoDelay(true);
            stream(surface, socket);
        } catch (WrongCode e) {
            throw e;
        } catch (Exception ignored) {
            // компьютер ещё не готов или связь оборвалась: пробуем снова
        } finally {
            close(socket);
        }
        return connected;
    }

    private byte[] key() throws IOException {
        String code = prefs.getString("code", "").trim().toLowerCase(Locale.ROOT);
        return (code.length() == 0 ? " " : code).getBytes("UTF-8");
    }

    private byte[] sign(byte[] data) throws IOException {
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(key(), "HmacSHA256"));
            return mac.doFinal(data);
        } catch (GeneralSecurityException e) {
            throw new IOException(e);
        }
    }

    /** Адрес своего компьютера в локальной сети или null (протокол - в monitor.py). */
    private String search() {
        if (prefs.getString("code", "").length() == 0) {
            return null;
        }
        DatagramSocket udp = null;
        try {
            byte[] nonce = new byte[16];
            new SecureRandom().nextBytes(nonce);
            byte[] question = ByteBuffer.allocate(19).put("SM?".getBytes("UTF-8")).put(nonce).array();
            byte[] expected = sign(ByteBuffer.allocate(20).put("find".getBytes("UTF-8")).put(nonce).array());
            udp = new DatagramSocket();
            udp.setBroadcast(true);
            udp.setSoTimeout(700);
            udp.send(new DatagramPacket(question, question.length,
                    InetAddress.getByName("255.255.255.255"), PORT));
            DatagramPacket answer = new DatagramPacket(new byte[64], 64);
            while (true) {
                udp.receive(answer); // по истечении времени бросит исключение
                if (answer.getLength() == 35 && MessageDigest.isEqual(expected,
                        Arrays.copyOfRange(answer.getData(), 3, 35))) {
                    return answer.getAddress().getHostAddress();
                }
            }
        } catch (IOException e) {
            return null;
        } finally {
            if (udp != null) {
                udp.close();
            }
        }
    }

    private static class WrongCode extends IOException {
    }

    private void authorize(DataInputStream in, OutputStream out) throws IOException {
        byte[] nonce = new byte[16];
        in.readFully(nonce);
        out.write(sign(nonce));
        out.flush();
    }

    private void stream(Surface surface, final Socket s) throws IOException {
        s.setSoTimeout(5000); // только на приветствие: дальше неподвижный экран молчит
        DataInputStream in = new DataInputStream(new BufferedInputStream(s.getInputStream(), 1 << 16));
        final OutputStream out = s.getOutputStream();
        int magic = in.readInt();
        if (magic == 0x41555448) { // "AUTH"
            authorize(in, out);
            try {
                magic = in.readInt();
            } catch (java.io.EOFException e) {
                throw new WrongCode();
            }
        }
        boolean overUdp = magic == 0x414d4f55; // "AMOU"
        if (!overUdp && magic != 0x414d4f4e) { // "AMON"
            throw new IOException("bad header");
        }
        int width = in.readInt();
        int height = in.readInt();
        final UdpFrames udp;
        if (overUdp) {
            int port = in.readUnsignedShort();
            byte[] token = new byte[16];
            in.readFully(token);
            udp = new UdpFrames(s.getInetAddress(), port, token);
        } else {
            udp = null;
        }
        s.setSoTimeout(0);
        if (udp != null) {
            watch(in, udp);
        }

        MediaFormat format = MediaFormat.createVideoFormat("video/avc", width, height);
        format.setInteger("low-latency", 1);
        format.setInteger(MediaFormat.KEY_PRIORITY, 0);
        format.setInteger(MediaFormat.KEY_OPERATING_RATE, Short.MAX_VALUE);
        format.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, width * height * 3 / 2);

        final MediaCodec codec = MediaCodec.createDecoderByType("video/avc");
        Thread output = null;
        try {
            codec.configure(format, surface, null, 0);
            codec.start();
            show("");
            touches.clear();
            touchEnabled = s.getInetAddress().isLoopbackAddress();
            // отдельный поток выводит кадры, чтобы декодер не ждал следующего пакета
            output = new Thread(new Runnable() {
                public void run() {
                    MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
                    try {
                        while (!Thread.currentThread().isInterrupted()) {
                            // этот поток - единственный, кто пишет в сокет
                            byte[] touch;
                            while ((touch = touches.poll()) != null) {
                                out.write(touch);
                            }
                            int index = codec.dequeueOutputBuffer(info, 4000);
                            if (index >= 0) {
                                codec.releaseOutputBuffer(index, true);
                                if (udp == null) {
                                    out.write(1);
                                } else {
                                    udp.shown((int) (info.presentationTimeUs / 16666));
                                }
                            }
                        }
                    } catch (Exception e) {
                        close(s);
                    }
                }
            });
            output.start();

            byte[] data = new byte[1 << 16];
            long frame = 0;
            while (running) {
                int length;
                if (udp != null) {
                    data = udp.next();
                    length = data.length;
                } else {
                    length = in.readInt();
                    if (length <= 0 || length > 1 << 24) {
                        throw new IOException("bad frame length");
                    }
                    if (length > data.length) {
                        data = new byte[length * 2];
                    }
                    in.readFully(data, 0, length);
                }
                int index = -1;
                while (running && index < 0) {
                    index = codec.dequeueInputBuffer(10000);
                }
                if (index < 0) {
                    break;
                }
                ByteBuffer buffer = codec.getInputBuffer(index);
                buffer.clear();
                buffer.put(data, 0, length);
                codec.queueInputBuffer(index, 0, length, frame++ * 16666, 0);
            }
        } finally {
            touchEnabled = false;
            if (output != null) {
                output.interrupt();
                try {
                    output.join(1000);
                } catch (InterruptedException ignored) {
                }
            }
            codec.release();
            if (udp != null) {
                udp.close();
            }
        }
    }

    /** В режиме UDP по TCP ничего не идёт: его закрытие означает конец сеанса. */
    private static void watch(final DataInputStream in, final UdpFrames udp) {
        new Thread(new Runnable() {
            public void run() {
                try {
                    while (in.read() >= 0) {
                        // ждём конца потока
                    }
                } catch (IOException ignored) {
                }
                udp.close();
            }
        }).start();
    }
}
