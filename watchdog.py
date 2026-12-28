"""Локальный сторож (watchdog) для чат-бота.

Проверяет, что бот жив, и при зависании/падении перезапускает его.
Запуск:  python watchdog.py          (или systemctl start twitch-watchdog)

Как это работает:
  1. Бот пишет heartbeat-файл (см. TwitchBot._heartbeat_routine в bot/core.py)
     каждые HEARTBEAT_INTERVAL секунд с текущим Unix-временем.
  2. Сторож раз в CHECK_INTERVAL секунд читает файл:
       * если время метки устарело больше чем на STALE_AFTER — процесс «завис»
         (event loop заблокирован, соединение потеряно без восстановления);
       * если PID из файла мёртв — процесс упал.
  3. В обоих случаях сторож убивает старое дерево процесса (если оно ещё живо)
     и запускает `python main.py` заново; stdout/stderr — в logs/watchdog.log.

Сторож рассчитан в том числе на случай, когда run_forever() в самом боте не
спасает (мёртвая гонка/блокировка event loop): здесь перезапуск на уровне ОС.

Конфигурация через переменные окружения (см. systemd/twitch-watchdog.service).
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PYTHON = os.environ.get("WATCHDOG_PYTHON", sys.executable)
MAIN_SCRIPT = BASE_DIR / "main.py"
HEARTBEAT_FILE = Path(os.environ.get("WATCHDOG_HEARTBEAT_FILE", str(BASE_DIR / "bot_heartbeat.json")))
LOG_FILE = BASE_DIR / "logs" / "watchdog.log"

CHECK_INTERVAL = float(os.environ.get("WATCHDOG_CHECK_INTERVAL", "30"))    # как часто проверять
STALE_AFTER = float(os.environ.get("WATCHDOG_STALE_AFTER", "180"))         # метка старше N сек -> завис
TERM_GRACE = float(os.environ.get("WATCHDOG_TERM_GRACE", "10"))            # сек до SIGKILL
STARTUP_GRACE = float(os.environ.get("WATCHDOG_STARTUP_GRACE", "90"))      # сек ожидания первого heartbeat после старта
MAX_RESTARTS_WINDOW = float(os.environ.get("WATCHDOG_MAX_RESTARTS_WINDOW", "600"))
MAX_RESTARTS = int(os.environ.get("WATCHDOG_MAX_RESTARTS", "5"))           # рестартов в окне; дальше долгая пауза
BACKOFF_PAUSE = float(os.environ.get("WATCHDOG_BACKOFF_PAUSE", "300"))     # пауза при превышении лимита


def _setup_logging() -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
    handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
    handler.setFormatter(fmt)
    root = logging.getLogger("watchdog")
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)


log = logging.getLogger("watchdog")


def read_heartbeat() -> tuple[int, float] | None:
    """(pid, unix-время последней метки) или None, если файла нет/он битый."""
    try:
        text = HEARTBEAT_FILE.read_text(encoding="utf-8").strip()
        pid_str, ts_str = text.split(",", 1)
        return int(pid_str), float(ts_str)
    except (OSError, ValueError):
        return None


def is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def kill_tree(pid: int) -> None:
    """Остановить процесс и его детей (SIGTERM, затем SIGKILL)."""
    procs = [pid]
    try:
        out = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True, timeout=5).stdout
        procs += [int(x) for x in out.split()]
    except Exception:
        pass
    for p in procs:
        try:
            os.kill(p, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + TERM_GRACE
    while time.monotonic() < deadline:
        if not any(is_pid_alive(p) for p in procs):
            return
        time.sleep(0.5)
    for p in procs:
        try:
            os.kill(p, signal.SIGKILL)
        except ProcessLookupError:
            pass


def start_bot() -> subprocess.Popen | None:
    """Запустить main.py; stdout/stderr — в logs/bot.out.

    Флаг O_APPEND гарантирует, что записи двух последовательных запусков бота
    не перетирают друг друга (в отличие от режима "w").
    """
    log_file = open(BASE_DIR / "logs" / "bot.out", "ab")
    try:
        proc = subprocess.Popen([PYTHON, str(MAIN_SCRIPT)], cwd=str(BASE_DIR),
                                stdout=log_file, stderr=subprocess.STDOUT,
                                start_new_session=True)
        log.info("Бот запущен, pid=%d", proc.pid)
        return proc
    except OSError:
        log.exception("Не удалось запустить %s", MAIN_SCRIPT)
        return None
    finally:
        # Popen дублирует дескриптор себе; наш можно закрыть сразу
        log_file.close()


class Watchdog:
    def __init__(self) -> None:
        self.child: subprocess.Popen | None = None   # если бот запущен нами
        self.restart_times: list[float] = []
        self.last_start = 0.0

    def _note_restart(self) -> None:
        now = time.monotonic()
        self.restart_times = [t for t in self.restart_times if now - t < MAX_RESTARTS_WINDOW]
        self.restart_times.append(now)
        if len(self.restart_times) >= MAX_RESTARTS:
            log.critical("Слишком много перезапусков (%d за %.0f сек) — пауза %.0f сек",
                         len(self.restart_times), MAX_RESTARTS_WINDOW, BACKOFF_PAUSE)
            time.sleep(BACKOFF_PAUSE)
            self.restart_times.clear()

    def _kill_child(self) -> None:
        if self.child is not None and self.child.poll() is None:
            kill_tree(self.child.pid)
        self.child = None

    def check_once(self) -> None:
        hb = read_heartbeat()
        now = time.time()

        if hb is None:
            # heartbeat-файла никогда не было (например, первый запуск) — даём время подняться
            if self.child is not None and now - self.last_start < STARTUP_GRACE:
                return
            log.warning("Heartbeat-файл отсутствует (%s) — перезапуск бота", HEARTBEAT_FILE)
            self._restart(reason="no heartbeat file")
            return

        pid, ts = hb
        alive = is_pid_alive(pid)

        if not alive:
            log.warning("Процесс бота (pid=%d) мёртв — перезапуск", pid)
            self._restart(reason=f"process {pid} dead")
            return

        if self.child is not None and self.child.poll() is not None:
            # наш ребёнок завершился, но pid из heartbeat жив (например, рестартнули вручную) —
            # перестаём считать себя родителем, дальше следим только по heartbeat
            self.child = None

        age = now - ts
        if age > STALE_AFTER:
            # если только что запустили — ждём первый heartbeat
            if self.child is not None and now - self.last_start < STARTUP_GRACE:
                return
            log.warning("Метка heartbeat устарела на %.0f сек (pid=%d жив, вероятно завис) — принудительный перезапуск",
                        age, pid)
            self._restart(reason=f"heartbeat stale {age:.0f}s")

    def _restart(self, *, reason: str) -> None:
        self._note_restart()
        hb = read_heartbeat()
        if hb and is_pid_alive(hb[0]):
            kill_tree(hb[0])          # зависимый процесс: сначала корректно снять старое
        self._kill_child()
        self.child = start_bot()
        self.last_start = time.time()

    def run(self) -> None:
        log.info("=== Watchdog запущен (interval=%.0fs, stale_after=%.0fs, heartbeat=%s) ===",
                 CHECK_INTERVAL, STALE_AFTER, HEARTBEAT_FILE)
        # если бота вообще нет — поднимаем сразу
        hb = read_heartbeat()
        if hb is None or not is_pid_alive(hb[0]):
            self._restart(reason="initial start")
        while True:
            try:
                self.check_once()
            except Exception:
                log.exception("Ошибка в цикле сторожа")
            time.sleep(CHECK_INTERVAL)


def main() -> None:
    _setup_logging()
    wd = Watchdog()
    try:
        wd.run()
    except KeyboardInterrupt:
        wd._kill_child()


if __name__ == "__main__":
    main()
