#!/usr/bin/env bash
# Разрегистрация службы twitch-watchdog: остановить, выключить автозапуск,
# удалить юнит из systemd.
#
#   sudo ./systemd/uninstall-service.sh
set -euo pipefail

UNIT_NAME="${SERVICE_UNIT_NAME:-twitch-watchdog}"
UNIT_DST="/etc/systemd/system/${UNIT_NAME}.service"

if [[ $EUID -ne 0 ]]; then
    echo "Ошибка: запускайте от root (sudo $0)" >&2
    exit 1
fi

if [[ ! -f "$UNIT_DST" ]] && ! systemctl list-unit-files "${UNIT_NAME}.service" --no-legend | grep -q .; then
    echo "Служба '${UNIT_NAME}.service' не установлена — нечего удалять."
    exit 0
fi

echo "Останавливаю и выключаю ${UNIT_NAME}.service ..."
systemctl stop "${UNIT_NAME}.service" 2>/dev/null || true
systemctl disable "${UNIT_NAME}.service" 2>/dev/null || true

rm -f "$UNIT_DST"
systemctl daemon-reload
systemctl reset-failed "${UNIT_NAME}.service" 2>/dev/null || true

echo "Готово: служба '${UNIT_NAME}' удалена из systemd."
