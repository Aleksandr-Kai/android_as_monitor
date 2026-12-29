#!/bin/sh
# Сборка APK инструментами из репозитория Mint, без Gradle. ./build.sh install - ещё и установить.
set -eu
cd "$(dirname "$0")"
JAR=/usr/lib/android-sdk/platforms/android-23/android.jar
KEY="$HOME/.android/debug.keystore"

rm -rf build
mkdir -p build/classes "$(dirname "$KEY")"
javac -source 8 -target 8 -nowarn -encoding utf-8 -bootclasspath "$JAR" \
    -d build/classes src/local/secondmonitor/*.java
dalvik-exchange --dex --min-sdk-version=26 --output=build/classes.dex build/classes
aapt package -f -M AndroidManifest.xml -A assets -S res -I "$JAR" -F build/unaligned.apk
(cd build && aapt add unaligned.apk classes.dex >/dev/null)
zipalign -f 4 build/unaligned.apk build/aligned.apk
[ -f "$KEY" ] || keytool -genkeypair -keystore "$KEY" -storepass android -keypass android \
    -alias androiddebugkey -keyalg RSA -keysize 2048 -validity 10000 -dname "CN=Android Debug"
apksigner sign --ks "$KEY" --ks-pass pass:android --out build/second-monitor.apk build/aligned.apk
echo "Готово: $(pwd)/build/second-monitor.apk"
[ "${1:-}" != install ] || adb install -r build/second-monitor.apk
