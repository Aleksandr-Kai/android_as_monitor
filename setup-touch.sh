#!/bin/sh
# Разрешает вошедшему пользователю создавать виртуальные устройства ввода (нужно для касаний).
# Учтите: это смогут делать все его программы. Отмена: sudo rm /etc/udev/rules.d/70-second-monitor.rules
set -eu
[ "$(id -u)" = 0 ] || { echo "Запустите: sudo ./setup-touch.sh"; exit 1; }
echo 'KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess", OPTIONS+="static_node=uinput"' \
    > /etc/udev/rules.d/70-second-monitor.rules
modprobe uinput
udevadm control --reload
udevadm trigger --name-match=uinput
echo "Готово."
