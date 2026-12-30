#!/usr/bin/env bash
# Регистрация службы twitch-watchdog в systemd.
#
# Установка кладёт юнит в /etc/systemd/system/ и включает автозапуск:
#   sudo ./systemd/install-service.sh
#
# Пути можно переопределить переменными окружения (см. ниже SERVICE_*),
# чтобы не править сам .service-файл под каждый сервер.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

UNIT_NAME="${SERVICE_UNIT_NAME:-twitch-watchdog}"
UNIT_SRC="$SCRIPT_DIR/${UNIT_NAME}.service"
UNIT_DST="/etc/systemd/system/${UNIT_NAME}.service"

# Значения по умолчанию — как в README (Raspberry Pi, пользователь pi)
SERVICE_USER="${SERVICE_USER:-pi}"
SERVICE_WORKDIR="${SERVICE_WORKDIR:-$PROJECT_DIR}"
SERVICE_PYTHON="${SERVICE_PYTHON:-$SERVICE_WORKDIR/.venv/bin/python}"
SERVICE_HEARTBEAT="${SERVICE_HEARTBEAT:-$SERVICE_WORKDIR/bot_heartbeat.json}"

if [[ $EUID -ne 0 ]]; then
    echo "Ошибка: запускайте от root (sudo $0)" >&2
    exit 1
fi

if [[ ! -f "$UNIT_SRC" ]]; then
    echo "Ошибка: не найден файл юнита: $UNIT_SRC" >&2
    exit 1
fi

if ! id "$SERVICE_USER" >/dev/null 2>&1; then
    echo "Ошибка: пользователь '$SERVICE_USER' не существует." >&2
    echo "Укажите существующего: sudo SERVICE_USER=username $0" >&2
    exit 1
fi

if [[ ! -x "$SERVICE_PYTHON" ]]; then
    echo "Внимание: интерпретатор не найден или не исполняемый: $SERVICE_PYTHON" >&2
    echo "Создайте venv и установите зависимости:" >&2
    echo "  python3 -m venv $SERVICE_WORKDIR/.venv && $SERVICE_WORKDIR/.venv/bin/pip install -r $SERVICE_WORKDIR/requirements.txt" >&2
    echo "Или укажите путь: sudo SERVICE_PYTHON=/path/to/python $0" >&2
fi

echo "Регистрирую службу '$UNIT_NAME':"
echo "  пользователь : $SERVICE_USER"
echo "  рабочий каталог: $SERVICE_WORKDIR"
echo "  python       : $SERVICE_PYTHON"
echo "  heartbeat    : $SERVICE_HEARTBEAT"

# Подставляем пути в шаблон юнита и ставим его в systemd
sed \
    -e "s|__USER__|$SERVICE_USER|g" \
    -e "s|__WORKDIR__|$SERVICE_WORKDIR|g" \
    -e "s|__PYTHON__|$SERVICE_PYTHON|g" \
    -e "s|__HEARTBEAT__|$SERVICE_HEARTBEAT|g" \
    "$UNIT_SRC" > "$UNIT_DST"

# Каталог логов создаём заранее (Watchdog.py пишет logs/watchdog.log)
mkdir -p "$SERVICE_WORKDIR/logs"
chown -R "$SERVICE_USER":"$(id -gn "$SERVICE_USER")" "$SERVICE_WORKDIR/logs" || true

systemctl daemon-reload
systemctl enable --now "$UNIT_NAME".service

echo
echo "Готово. Состояние:"
systemctl status "$UNIT_NAME".service --no-pager -l || true
echo
echo "Логи: journalctl -u $UNIT_NAME.service -f"
