import asyncio
import html
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message
from dotenv import load_dotenv


load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("deadline-bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DATABASE_PATH = os.getenv("DATABASE_PATH", "deadlines.db")
TIMEZONE_NAME = os.getenv("TIMEZONE", "Asia/Almaty").strip()

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан. Создайте .env на основе .env.example.")

try:
    LOCAL_TZ = ZoneInfo(TIMEZONE_NAME)
except ZoneInfoNotFoundError as exc:
    raise RuntimeError(f"Неизвестный часовой пояс: {TIMEZONE_NAME}") from exc


class AddDeadline(StatesGroup):
    waiting_for_title = State()
    waiting_for_datetime = State()


def connect_db() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    return connection


def init_db() -> None:
    Path(DATABASE_PATH).parent.mkdir(parents=True, exist_ok=True)
    with connect_db() as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS deadlines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                due_at INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                notified INTEGER NOT NULL DEFAULT 0,
                done INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_deadlines_due "
            "ON deadlines(notified, done, due_at)"
        )


def add_deadline(chat_id: int, user_id: int, title: str, due_at: datetime) -> int:
    due_epoch = int(due_at.astimezone(timezone.utc).timestamp())
    now_epoch = int(datetime.now(timezone.utc).timestamp())
    with connect_db() as db:
        cursor = db.execute(
            """
            INSERT INTO deadlines (chat_id, user_id, title, due_at, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (chat_id, user_id, title, due_epoch, now_epoch),
        )
        return int(cursor.lastrowid)


def get_deadlines(chat_id: int) -> list[sqlite3.Row]:
    with connect_db() as db:
        return db.execute(
            """
            SELECT id, title, due_at
            FROM deadlines
            WHERE chat_id = ? AND done = 0
            ORDER BY due_at ASC
            """,
            (chat_id,),
        ).fetchall()


def mark_done(chat_id: int, deadline_id: int) -> bool:
    with connect_db() as db:
        cursor = db.execute(
            """
            UPDATE deadlines
            SET done = 1
            WHERE id = ? AND chat_id = ? AND done = 0
            """,
            (deadline_id, chat_id),
        )
        return cursor.rowcount > 0


def get_due_deadlines() -> list[sqlite3.Row]:
    now_epoch = int(datetime.now(timezone.utc).timestamp())
    with connect_db() as db:
        return db.execute(
            """
            SELECT id, chat_id, title, due_at
            FROM deadlines
            WHERE notified = 0 AND done = 0 AND due_at <= ?
            ORDER BY due_at ASC
            LIMIT 100
            """,
            (now_epoch,),
        ).fetchall()


def mark_notified(deadline_id: int) -> None:
    with connect_db() as db:
        db.execute(
            "UPDATE deadlines SET notified = 1 WHERE id = ?",
            (deadline_id,),
        )


def parse_local_datetime(value: str) -> datetime:
    formats = ("%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M")
    parsed = None
    for fmt in formats:
        try:
            parsed = datetime.strptime(value.strip(), fmt)
            break
        except ValueError:
            continue

    if parsed is None:
        raise ValueError("Неверный формат даты.")

    local_dt = parsed.replace(tzinfo=LOCAL_TZ)
    if local_dt <= datetime.now(LOCAL_TZ):
        raise ValueError("Дата и время должны быть в будущем.")
    return local_dt


def format_local_time(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).astimezone(LOCAL_TZ).strftime(
        "%d.%m.%Y в %H:%M"
    )


bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher(storage=MemoryStorage())


@dp.message(Command("start"))
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Привет! Я помогу не забыть учебные дедлайны.\n\n"
        "<b>Команды:</b>\n"
        "/add — добавить дедлайн\n"
        "/list — список активных дедлайнов\n"
        "/done ID — отметить задачу выполненной\n"
        "/test — тестовое напоминание через 2 минуты\n"
        "/cancel — отменить добавление"
    )


@dp.message(Command("add"))
async def add_start(message: Message, state: FSMContext) -> None:
    await state.set_state(AddDeadline.waiting_for_title)
    await message.answer("Как называется задание?")


@dp.message(AddDeadline.waiting_for_title, F.text & ~F.text.startswith("/"))
async def add_title(message: Message, state: FSMContext) -> None:
    title = message.text.strip()
    if not title or len(title) > 200:
        await message.answer("Название должно содержать от 1 до 200 символов.")
        return

    await state.update_data(title=title)
    await state.set_state(AddDeadline.waiting_for_datetime)
    await message.answer(
        "Укажи дату и время дедлайна по местному времени.\n"
        "Формат: <code>2026-12-20 18:30</code>\n"
        "Также принимается формат: <code>20.12.2026 18:30</code>"
    )


@dp.message(AddDeadline.waiting_for_datetime, F.text & ~F.text.startswith("/"))
async def add_datetime(message: Message, state: FSMContext) -> None:
    try:
        due_at = parse_local_datetime(message.text)
    except ValueError:
        await message.answer(
            "Не удалось распознать дату или она уже прошла. "
            "Введи будущую дату в формате <code>YYYY-MM-DD HH:MM</code>."
        )
        return

    data = await state.get_data()
    deadline_id = add_deadline(
        chat_id=message.chat.id,
        user_id=message.from_user.id,
        title=data["title"],
        due_at=due_at,
    )
    await state.clear()
    await message.answer(
        f"Дедлайн #{deadline_id} сохранён: "
        f"<b>{html.escape(data['title'])}</b>\n"
        f"Срок: {due_at.strftime('%d.%m.%Y в %H:%M')} "
        f"({TIMEZONE_NAME}).\n"
        "Я напомню, когда наступит срок."
    )


@dp.message(Command("list"))
async def list_deadlines(message: Message) -> None:
    rows = get_deadlines(message.chat.id)
    if not rows:
        await message.answer("Активных дедлайнов пока нет. Добавь первый через /add.")
        return

    lines = ["<b>Твои активные дедлайны:</b>"]
    for row in rows:
        status = "📅 Срок наступил" if row["due_at"] <= int(
            datetime.now(timezone.utc).timestamp()
        ) else "⏳ Ожидает"
        lines.append(
            f"\n<b>#{row['id']}</b> {html.escape(row['title'])}\n"
            f"   {format_local_time(row['due_at'])} · {status}"
        )
    await message.answer("\n".join(lines))


@dp.message(Command("done"))
async def done_deadline(message: Message, command: CommandObject) -> None:
    raw_id = (command.args or "").strip()
    if not raw_id.isdigit():
        await message.answer("Укажи ID задачи: <code>/done 3</code>. ID виден в /list.")
        return

    if mark_done(message.chat.id, int(raw_id)):
        await message.answer(f"Дедлайн #{raw_id} отмечен выполненным. ✅")
    else:
        await message.answer("Активная задача с таким ID не найдена. Проверь /list.")


@dp.message(Command("test"))
async def test_reminder(message: Message) -> None:
    due_at = datetime.now(LOCAL_TZ) + timedelta(minutes=2)
    deadline_id = add_deadline(
        chat_id=message.chat.id,
        user_id=message.from_user.id,
        title="Тестовое напоминание",
        due_at=due_at,
    )
    await message.answer(
        f"Тестовый дедлайн #{deadline_id} создан. "
        "Напоминание придёт примерно через 2 минуты. ⏱"
    )


@dp.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Добавление отменено.")


@dp.message(
    (AddDeadline.waiting_for_title | AddDeadline.waiting_for_datetime),
    ~F.text,
)
async def invalid_add_input(message: Message) -> None:
    await message.answer("Отправь текстовое сообщение или используй /cancel.")


async def reminder_worker() -> None:
    while True:
        try:
            for row in get_due_deadlines():
                try:
                    await bot.send_message(
                        chat_id=row["chat_id"],
                        text=(
                            "⏰ <b>Напоминание о дедлайне!</b>\n"
                            f"<b>{html.escape(row['title'])}</b>\n"
                            f"Срок: {format_local_time(row['due_at'])}\n\n"
                            f"Когда закончишь, отметь задачу: <code>/done {row['id']}</code>"
                        ),
                    )
                    mark_notified(row["id"])
                    logger.info("Reminder sent for deadline id=%s", row["id"])
                except Exception:
                    logger.exception("Failed to send reminder id=%s", row["id"])
        except Exception:
            logger.exception("Reminder worker iteration failed")

        await asyncio.sleep(5)


async def main() -> None:
    init_db()
    await bot.delete_webhook(drop_pending_updates=True)
    worker = asyncio.create_task(reminder_worker())
    try:
        await dp.start_polling(bot)
    finally:
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Bot stopped")
