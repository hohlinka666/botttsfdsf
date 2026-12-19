"""PERC BOT — точка входа. Запуск: python main.py"""
from __future__ import annotations

import asyncio
import logging

from perc import app, config, db, emoji, routing, scheduler


async def main() -> None:
    from aiogram import Bot, Dispatcher
    from aiogram.client.default import DefaultBotProperties
    from aiogram.enums import ParseMode
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.types import BotCommand, BotCommandScopeChat

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("perc")
    if not config.TOKEN:
        raise SystemExit("Укажите BOT_TOKEN в файле .env (см. .env.example)")
    if not config.ADMIN_IDS:
        log.warning("ADMIN_IDS пуст — админ-панель и уведомления о заявках не будут работать!")
    if not config.PROFILE_IMAGE.exists():
        log.warning("Нет файла %s — профиль будет показан без картинки", config.PROFILE_IMAGE)

    bot = Bot(config.TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True))
    me = await bot.get_me()
    app.set_bot(bot, me.username)
    db.init_db()
    emoji.set_enabled(config.PREMIUM_EMOJI)
    if config.PREMIUM_EMOJI:
        await emoji.load_pack(bot, config.CUSTOM_EMOJI_SET, config.CUSTOM_EMOJI_MAP_FILE)

    dp = Dispatcher(storage=MemoryStorage())
    from perc import handlers  # noqa: F401  (регистрирует обработчики)
    routing.install(dp)

    @dp.error()
    async def on_error(event):
        log.exception("Необработанная ошибка: %s", event.exception)
        return True

    await bot.set_my_commands([BotCommand(command="start", description="Профиль и главное меню"),
                               BotCommand(command="menu", description="Главное меню"),
                               BotCommand(command="help", description="Справка")])
    for admin in config.ADMIN_IDS:
        try:
            await bot.set_my_commands(
                [BotCommand(command="start", description="Профиль и главное меню"), BotCommand(command="admin", description="Админ-панель"),
                 BotCommand(command="pay", description="Начислить/списать баланс"), BotCommand(command="emojis", description="Состояние premium-эмодзи"),
                 BotCommand(command="help", description="Справка")], scope=BotCommandScopeChat(chat_id=admin))
        except Exception as exc:  # noqa: BLE001
            log.warning("Не удалось задать команды админу %s: %s", admin, exc)

    log.info("PERC BOT @%s запущен", me.username)
    job = asyncio.create_task(scheduler.run())
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        job.cancel()


if __name__ == "__main__":
    asyncio.run(main())
