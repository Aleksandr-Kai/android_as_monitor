#!/bin/sh
# Разовая настройка: пакеты из репозитория Mint и виртуальный монитор evdi.
# Отмена: sudo rm /etc/modprobe.d/evdi.conf /etc/modules-load.d/evdi.conf
set -eu
[ "$(id -u)" = 0 ] || { echo "Запустите: sudo ./setup.sh"; exit 1; }

apt-get install -y "linux-modules-evdi-generic" libevdi1 \
    openjdk-21-jdk-headless android-sdk-platform-23 aapt apksigner zipalign dalvik-exchange

echo "options evdi initial_device_count=1" > /etc/modprobe.d/evdi.conf
echo "evdi" > /etc/modules-load.d/evdi.conf
modprobe -r evdi 2>/dev/null || true
modprobe evdi
echo "Готово."
