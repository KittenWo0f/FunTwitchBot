"""Класс бота на TwitchIO 3.x.

Главные отличия от 2.x:
  * IRC удалён — сообщения чата приходят через EventSub (channel.chat.message), на каждый
    канал нужна подписка (см. setup_hook);
  * нужны client_id/client_secret и числовые id бота/владельца;
  * команды живут в Component'ах; вместо ctx.author / ctx.channel используются
    ctx.chatter / ctx.broadcaster; бакеты кулдаунов — commands.BucketType.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time

import aiohttp
import twitchio
from twitchio import eventsub
from twitchio.ext import commands

from bot import config
from bot.context import BotContext
from bot.db import Database
from bot.messages import USAGE
from bot.services.telegram_notifier import TelegramAdminNotifier

log = logging.getLogger(__name__)
_ONLINE_TTL = 30.0  # сек: кэш статуса стрима, чтобы не дёргать API на каждую команду


_RECONNECT_DELAY_START = 5.0    # сек: первая пауза перед переподключением
_RECONNECT_DELAY_MAX = 300.0    # сек: максимальная пауза (экспоненциальный рост до этого предела)

# Heartbeat для внешнего сторожа (watchdog.py): живой event loop обновляет файл
# каждые HEARTBEAT_INTERVAL секунд. Если метка устарела — процесс завис и сторож
# перезапустит службу. Путь/интервал можно переопределить переменными окружения.
HEARTBEAT_FILE = os.environ.get("BOT_HEARTBEAT_FILE", "bot_heartbeat.json")
HEARTBEAT_INTERVAL = float(os.environ.get("BOT_HEARTBEAT_INTERVAL", "30"))


class TwitchBot(commands.Bot):
    def __init__(self, db: Database, notifier: TelegramAdminNotifier) -> None:
        super().__init__(
            client_id=config.CLIENT_ID,
            client_secret=config.CLIENT_SECRET,
            bot_id=config.BOT_ID,
            owner_id=config.OWNER_ID,
            prefix=config.PREFIX,
        )
        self.db = db
        self.notifier = notifier
        self.session: aiohttp.ClientSession | None = None
        self.bot_login: str = ""
        self.channels: dict[str, str] = {}        # login -> broadcaster id
        self.muted_channels: set[str] = set()     # каналы, где команды отключены (!отбой)
        self._online_cache: dict[str, tuple[float, bool]] = {}
        self._components_added = False            # компоненты добавляем один раз за процесс
        self._manual_stop = False                 # True при штатном завершении (не реконнектимся)

    # ---------- отказоустойчивость ----------
    def run_forever(self, *, with_adapter: bool = True) -> None:
        """Запуск бота с автоматическим переподключением.

        В отличие от Bot.run(), который завершается при первой же ошибке/разрыве,
        этот метод поднимает бота заново с экспоненциальной задержкой. Используется,
        когда systemd/другой супервизор недоступен; перезапуск больше не требуется.
        """
        delay = _RECONNECT_DELAY_START
        attempt = 0
        while not self._manual_stop:
            try:
                # при разрыве Bot.run() завершается (или падает с исключением) —
                # просто повторяем запуск; setup_hook заново подключается и оформляет подписки
                super().run(with_adapter=with_adapter)
            except KeyboardInterrupt:
                break
            except Exception:
                log.exception("Бот упал с исключением")
            if self._manual_stop:
                break
            attempt += 1
            logging.critical("Бот остановлен (попытка %d), перезапуск через %.0f сек", attempt, delay)
            self._notify_async(f"⚠️ Бот отвалился (попытка {attempt}). Перезапуск через {delay:.0f} сек.")
            time.sleep(delay)
            delay = min(delay * 2, _RECONNECT_DELAY_MAX)

    def stop(self) -> None:
        """Штатное завершение без последующего переподключения (вызывать из event loop)."""
        self._manual_stop = True
        asyncio.create_task(super().close())

    def _notify_async(self, text: str) -> None:
        """Уведомление админу из синхронного контекста (между перезапусками)."""
        try:
            asyncio.run(self.notifier.send_message(text))
        except Exception:
            log.exception("Не удалось отправить уведомление в Telegram")

    # ---------- запуск ----------
    async def setup_hook(self) -> None:
        # Вызывается twitchio при каждом login, то есть и после каждого переподключения.
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()
        if not await asyncio.to_thread(self.db.connect):
            log.warning("Не удалось подключиться к БД при запуске — будут работать функции без БД")

        # Токены: файл .tio.tokens.json содержит самые свежие (после автообновления),
        # поэтому токены из настроек добавляем только при первом запуске.
        if self.bot_id not in self.tokens and config.ACCESS_TOKEN and config.REFRESH_TOKEN:
            await self.add_token(config.ACCESS_TOKEN, config.REFRESH_TOKEN)

        me = (await self.fetch_users(ids=[self.bot_id]))[0]
        self.bot_login = me.name

        users = await self.fetch_users(logins=config.INITIAL_CHANNELS)
        self.channels = {u.name: u.id for u in users}
        for missing in set(config.INITIAL_CHANNELS) - set(self.channels):
            log.warning("Канал %s не найден", missing)

        # Компоненты (импорт здесь — чтобы избежать циклических импортов).
        # Добавляем только один раз: Bot не удаляет компоненты при close,
        # повторное add_component при реконнекте вызвало бы дублирование обработчиков.
        if not self._components_added:
            from bot.components import ALL_COMPONENTS
            for cls in ALL_COMPONENTS:
                await self.add_component(cls(self))
            self._components_added = True

        for user in users:
            await self.subscribe_websocket(
                eventsub.ChatMessageSubscription(broadcaster_user_id=user.id, user_id=self.bot_id))
            log.info("Подписка на чат %s оформлена", user.name)

    async def _heartbeat_routine(self) -> None:
        """Каждые HEARTBEAT_INTERVAL сек записывать «я жив» в heartbeat-файл."""
        while True:
            try:
                tmp = f"{HEARTBEAT_FILE}.tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(f"{os.getpid()},{time.time()}")
                os.replace(tmp, HEARTBEAT_FILE)   # атомарно, чтобы сторож не прочитал полфайла
            except OSError:
                log.exception("Не удалось записать heartbeat-файл %s", HEARTBEAT_FILE)
            await asyncio.sleep(HEARTBEAT_INTERVAL)

    async def event_ready(self) -> None:
        log.warning("Бот запущен как %s (id=%s), каналы: %s", self.bot_login, self.bot_id, ", ".join(self.channels))

    async def _setup(self) -> None:
        # TwitchIO вызывает setup_hook только из login(), а login() при повторных
        # запусках одного и того же экземпляра пропускается (флаг _login_called).
        # Поэтому heartbeat поднимаем здесь — _setup вызывается на каждом старте/
        # переподключении, и задача переживает reconnect.
        await super()._setup()
        if getattr(self, "_heartbeat_task", None) is None or self._heartbeat_task.done():
            self._heartbeat_task = asyncio.create_task(self._heartbeat_routine())

    async def close(self, **options) -> None:
        # Останавливаем heartbeat, чтобы сторож не видел «живую» метку от мёртвого процесса
        task = getattr(self, "_heartbeat_task", None)
        if task is not None and not task.done():
            task.cancel()
            self._heartbeat_task = None
        try:
            os.remove(HEARTBEAT_FILE)
        except OSError:
            pass
        if self.session:
            await self.session.close()
            self.session = None
        # БД не закрываем: экземпляр переживает переподключения. При обрыве соединения
        # с PostgreSQL Database сам пересоздаёт пул (см. _cursor в bot/db/repository.py),
        # а connect() при реконнеке не должен плодить лишние пулы.
        await super().close(**options)

    # ---------- обработка сообщений ----------
    async def event_message(self, payload: twitchio.ChatMessage) -> None:
        # !отбой: в канале не работают никакие команды, кроме !подъём
        channel = payload.broadcaster.name
        if channel in self.muted_channels and not payload.text.startswith(f"{config.PREFIX}подъём"):
            return
        await super().event_message(payload)  # пропускает свои сообщения и вызывает process_commands

    async def event_command_error(self, payload: commands.CommandErrorPayload) -> None:
        ctx, err = payload.context, payload.exception
        if isinstance(err, commands.CommandOnCooldown):
            if not await self.is_stream_online(ctx.broadcaster.id):
                await ctx.reply(f'Команда "{ctx.command.name}" заряжается, ещё {int(err.remaining)} сек.')
            return
        if isinstance(err, (commands.MissingRequiredArgument, commands.BadArgument)):
            usage = USAGE.get(ctx.command.name)
            await ctx.reply(f"Неверный формат! Используй: {config.PREFIX}{usage}" if usage else "Неверный формат команды")
            return
        if isinstance(err, (commands.CommandNotFound, commands.GuardFailure)):
            return
        await super().event_command_error(payload)

    def get_context(self, payload, *, cls=None):
        return super().get_context(payload, cls=cls or BotContext)

    async def say(self, broadcaster: twitchio.PartialUser, text: str, *, reply_to: str | None = None) -> None:
        """Отправка сообщения от имени бота user-токеном (вне команд: рутины, реакции чата)."""
        await broadcaster.send_message(text, sender=self.bot_id, token_for=self.bot_id, reply_to_message_id=reply_to)

    # ---------- общие помощники ----------
    async def is_stream_online(self, broadcaster_id: str) -> bool:
        cached = self._online_cache.get(broadcaster_id)
        if cached and time.monotonic() - cached[0] < _ONLINE_TTL:
            return cached[1]
        streams = await self.fetch_streams(user_ids=[broadcaster_id], type="live")
        online = bool(streams)
        self._online_cache[broadcaster_id] = (time.monotonic(), online)
        return online
