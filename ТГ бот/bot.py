import asyncio
import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import aiohttp
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler


# ================= НАСТРОЙКИ =================
TOKEN = "9272570678:AAGgTHyZVX8ZsjT_hOBjvZkFRSr6H69CRJw"

# Данные для синхронизации с Journal
JOURNAL_LOGIN = "Tolst_ac51"
JOURNAL_PASSWORD = "0JvCS592"
JOURNAL_APP_KEY = "6a56a5df2667e65aab73ce76d1dd737f7d1faef9c52e8b8c55ac75f565d8e8a6"

# Telegram ID (кому слать уведомления об изменениях)
OWNER_TG_ID = 479258308

DATA_FILE = Path("study_data.json")
# =============================================

bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode="Markdown"))
dp = Dispatcher()
scheduler = AsyncIOScheduler()


# 1. СОСТОЯНИЯ (FSM)
class StudyStates(StatesGroup):
    waiting_for_day = State()
    waiting_for_lessons = State()
    waiting_for_rem_time = State()
    waiting_for_rem_text = State()


# 2. КЛАВИАТУРЫ
main_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="📅 Расписание"), KeyboardButton(text="✏️ Изменить расписание")],
        [KeyboardButton(text="🔄 Синхронизировать с Journal"), KeyboardButton(text="🗑 Очистить расписание")],
        [KeyboardButton(text="⏰ Добавить напоминание"), KeyboardButton(text="📋 Мои напоминания")],
    ],
    resize_keyboard=True,
)

days_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="Пн"), KeyboardButton(text="Вт"), KeyboardButton(text="Ср")],
        [KeyboardButton(text="Чт"), KeyboardButton(text="Пт"), KeyboardButton(text="Сб")],
        [KeyboardButton(text="❌ Отмена")],
    ],
    resize_keyboard=True,
)

cancel_kb = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="❌ Отмена")]],
    resize_keyboard=True,
)


# 3. РАБОТА С ДАННЫМИ
def load_data() -> dict:
    if DATA_FILE.exists():
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if "schedules" not in data:
            data["schedules"] = {}
        return data
    return {"schedules": {}, "reminders": []}


def save_data(data: dict) -> None:
    DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# 4. ИНТЕГРАЦИЯ С API JOURNAL.TOP-ACADEMY.RU
async def fetch_journal_week_schedule() -> dict[str, str]:
    """Авторизуется по схеме из скрипта преподавателя и забирает расписание на неделю."""
    base_url = "https://msapi.top-academy.ru/api/v2"
    login_headers = {
        "accept": "application/json, text/plain, */*",
        "accept-language": "ru_RU, ru",
        "content-type": "application/json",
        "origin": "https://journal.top-academy.ru",
        "referer": "https://journal.top-academy.ru/",
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }

    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        # 1. Авторизация (без лишнего заголовка Authorization, как в примере преподавателя)
        login_payload = {
            "application_key": JOURNAL_APP_KEY,
            "id_city": None,
            "password": JOURNAL_PASSWORD.strip(),
            "username": JOURNAL_LOGIN.strip(),
        }
        async with session.post(
            f"{base_url}/auth/login", headers=login_headers, json=login_payload
        ) as resp:
            if resp.status != 200:
                err_text = await resp.text()
                raise RuntimeError(f"Ошибка авторизации ({resp.status}): {err_text[:100]}")

            auth_data = await resp.json()
            # Проверяем оба возможных поля, как подсказал преподаватель
            token = auth_data.get("token") or auth_data.get("access_token")
            if not token:
                raise RuntimeError("Не удалось найти токен в ответе сервера")

        # 2. Заголовки для дальнейших запросов с полученным токеном
        auth_headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/144.0.0.0 YaBrowser/26.3.0.0 Safari/537.36",
            "referer": "https://journal.top-academy.ru/",
        }

        # 3. Забираем расписание с понедельника по субботу текущей недели
        today = datetime.now().date()
        monday = today - timedelta(days=today.weekday())
        days_names = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб"]
        week_schedule: dict[str, str] = {}

        for i, day_name in enumerate(days_names):
            target_date = (monday + timedelta(days=i)).strftime("%Y-%m-%d")
            url = f"{base_url}/schedule/operations/get-by-date?date_filter={target_date}"

            async with session.get(url, headers=auth_headers) as sched_resp:
                if sched_resp.status != 200:
                    continue
                lessons = await sched_resp.json()

                if lessons:
                    formatted_lessons = []
                    for item in lessons:
                        num = item.get("lesson", "?")
                        subj = item.get("subject_name", "Предмет не указан")
                        room = item.get("room_name", "")
                        teacher = item.get("teacher_name", "")
                        start = item.get("started_at", "")
                        end = item.get("finished_at", "")

                        time_part = f"({start}-{end}) " if start and end else ""
                        room_part = f" [ауд. {room}]" if room else ""
                        teacher_part = f" — {teacher}" if teacher else ""
                        formatted_lessons.append(
                            f"{num}. {time_part}{subj}{room_part}{teacher_part}"
                        )
                    week_schedule[day_name] = "\n".join(formatted_lessons)
                else:
                    week_schedule[day_name] = "Пар нет 🎉"

        return week_schedule

async def auto_check_journal_changes() -> None:
    """Фоновая задача: проверяет, не изменилось ли расписание в Journal."""
    if JOURNAL_LOGIN == "ТВОЙ_ЛОГИН_JOURNAL" or OWNER_TG_ID == 123456789:
        return

    try:
        new_schedule = await fetch_journal_week_schedule()
        data = load_data()
        user_id = str(OWNER_TG_ID)
        old_schedule = data["schedules"].get(user_id, {})

        if old_schedule and old_schedule != new_schedule:
            changed_days = [
                day for day in new_schedule
                if old_schedule.get(day) != new_schedule.get(day)
            ]
            data["schedules"][user_id] = new_schedule
            save_data(data)

            days_str = ", ".join(changed_days)
            await bot.send_message(
                OWNER_TG_ID,
                f"⚠️ **Обновление в Journal!**\n"
                f"Изменилось расписание на дни: **{days_str}**.\n"
                f"Нажми «📅 Расписание», чтобы посмотреть актуальные пары.",
            )
    except Exception:
        pass


# 5. ПЛАНИРОВЩИК НАПОМИНАНИЙ
async def send_reminder(chat_id: int, rem_id: str, text: str) -> None:
    await bot.send_message(chat_id, f"🔔 **НАПОМИНАНИЕ О ДЕДЛАЙНЕ!**\n\n📌 {text}")
    data = load_data()
    data["reminders"] = [r for r in data["reminders"] if r["id"] != rem_id]
    save_data(data)


def restore_reminders() -> None:
    data = load_data()
    now = datetime.now()
    active = []

    for item in data.get("reminders", []):
        remind_time = datetime.strptime(item["time"], "%d.%m.%Y %H:%M")
        if remind_time > now:
            scheduler.add_job(
                send_reminder,
                trigger="date",
                run_date=remind_time,
                id=item["id"],
                args=[item["chat_id"], item["id"], item["text"]],
            )
            active.append(item)

    data["reminders"] = active
    save_data(data)


# 6. ОБРАБОТЧИКИ КОМАНД И КНОПОК
@dp.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Привет! Я твой персональный учебный помощник.\n"
        "Твоё расписание и напоминания изолированы от других пользователей 👇",
        reply_markup=main_kb,
    )


@dp.message(F.text == "❌ Отмена")
async def cancel_action(message: types.Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Действие отменено.", reply_markup=main_kb)


# --- Ручная синхронизация с Journal по кнопке ---
@dp.message(F.text == "🔄 Синхронизировать с Journal")
async def sync_journal_handler(message: types.Message) -> None:
    if JOURNAL_LOGIN == "ТВОЙ_ЛОГИН_JOURNAL":
        await message.answer(
            "⚙️ Синхронизация ещё не настроена: укажи логин, пароль и `application_key` в начале файла `bot.py`."
        )
        return

    status_msg = await message.answer("⏳ Подключаюсь к `journal.top-academy.ru`...")
    try:
        week_schedule = await fetch_journal_week_schedule()
        user_id = str(message.from_user.id)

        data = load_data()
        data["schedules"][user_id] = week_schedule
        save_data(data)

        await status_msg.edit_text(
            "✅ **Расписание успешно загружено из Journal!**\n"
            "Нажми «📅 Расписание», чтобы посмотреть."
        )
    except Exception as e:
        # Старое расписание не затирается, бот не падает
        await status_msg.edit_text(
            f"❌ Не удалось связаться с порталом Journal.\n"
            f"Причина: `{e}`\n\n"
            f"Твоё предыдущее расписание сохранено без изменений."
        )


#  Просмотр и ручное редактирование расписания 
@dp.message(F.text == "📅 Расписание")
async def show_schedule(message: types.Message) -> None:
    user_id = str(message.from_user.id)
    data = load_data()
    user_schedule = data["schedules"].get(user_id, {})

    if not user_schedule:
        await message.answer(
            "Твоё расписание пока пустое.\n"
            "Заполни его вручную («✏️ Изменить расписание») или нажми «🔄 Синхронизировать с Journal»."
        )
        return

    days_order = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб"]
    lines = []
    for day in days_order:
        if day in user_schedule:
            lines.append(f"**{day}:**\n{user_schedule[day]}")

    await message.answer("📅 **Твоё расписание:**\n\n" + "\n\n".join(lines))


@dp.message(F.text == "✏️ Изменить расписание")
async def edit_schedule_start(message: types.Message, state: FSMContext) -> None:
    await state.set_state(StudyStates.waiting_for_day)
    await message.answer("Выбери день недели:", reply_markup=days_kb)


@dp.message(StudyStates.waiting_for_day)
async def process_day(message: types.Message, state: FSMContext) -> None:
    if message.text not in ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб"]:
        await message.answer("Пожалуйста, выбери день с помощью кнопок ниже.")
        return

    await state.update_data(chosen_day=message.text)
    await state.set_state(StudyStates.waiting_for_lessons)
    await message.answer(
        f"Напиши предметы для **{message.text}** (можно списком с новой строки):",
        reply_markup=cancel_kb,
    )


@dp.message(StudyStates.waiting_for_lessons)
async def process_lessons(message: types.Message, state: FSMContext) -> None:
    user_id = str(message.from_user.id)
    user_data = await state.get_data()
    day = user_data["chosen_day"]

    data = load_data()
    if user_id not in data["schedules"]:
        data["schedules"][user_id] = {}

    data["schedules"][user_id][day] = message.text
    save_data(data)

    await state.clear()
    await message.answer(f"✅ Твоё расписание на **{day}** сохранено!", reply_markup=main_kb)


#  Безопасная очистка персонального расписания 
@dp.message(F.text == "🗑 Очистить расписание")
async def clear_schedule_confirm(message: types.Message) -> None:
    user_id = str(message.from_user.id)
    data = load_data()

    if not data["schedules"].get(user_id):
        await message.answer("Твоё расписание и так пустое — удалять нечего.")
        return

    confirm_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Да, очистить", callback_data="clear_sched_yes"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="clear_sched_no"),
            ]
        ]
    )
    await message.answer(
        "⚠️ Точно хочешь полностью удалить **своё** расписание? Это действие нельзя отменить.",
        reply_markup=confirm_kb,
    )


@dp.callback_query(F.data == "clear_sched_yes")
async def clear_schedule_execute(callback: types.CallbackQuery) -> None:
    user_id = str(callback.from_user.id)
    data = load_data()

    if user_id in data["schedules"]:
        del data["schedules"][user_id]
        save_data(data)

    await callback.message.edit_text("🗑 **Твоё расписание полностью очищено.**")
    await callback.answer("Расписание удалено")


@dp.callback_query(F.data == "clear_sched_no")
async def clear_schedule_cancel(callback: types.CallbackQuery) -> None:
    await callback.message.edit_text("Очистка отменена. Твоё расписание на месте 👍")
    await callback.answer("Отменено")


# --- Напоминания ---
@dp.message(F.text == "⏰ Добавить напоминание")
async def add_rem_start(message: types.Message, state: FSMContext) -> None:
    await state.set_state(StudyStates.waiting_for_rem_time)
    await message.answer(
        "Введи дату и время напоминания в формате `ДД.ММ.ГГГГ ЧЧ:ММ`\n"
        "Например: `05.12.2026 18:30`",
        reply_markup=cancel_kb,
    )


@dp.message(StudyStates.waiting_for_rem_time)
async def process_rem_time(message: types.Message, state: FSMContext) -> None:
    try:
        remind_time = datetime.strptime(message.text.strip(), "%d.%m.%Y %H:%M")
    except ValueError:
        await message.answer("Ошибка формата! Попробуй ещё раз: `ДД.ММ.ГГГГ ЧЧ:ММ`")
        return

    if remind_time <= datetime.now():
        await message.answer("Это время уже прошло. Введи будущую дату:")
        return

    await state.update_data(rem_time=message.text.strip())
    await state.set_state(StudyStates.waiting_for_rem_text)
    await message.answer("Что нужно напомнить? (Например: *Сдать лабу по Python*)")


@dp.message(StudyStates.waiting_for_rem_text)
async def process_rem_text(message: types.Message, state: FSMContext) -> None:
    user_data = await state.get_data()
    time_str = user_data["rem_time"]
    remind_time = datetime.strptime(time_str, "%d.%m.%Y %H:%M")
    rem_id = str(uuid.uuid4())[:8]

    scheduler.add_job(
        send_reminder,
        trigger="date",
        run_date=remind_time,
        id=rem_id,
        args=[message.chat.id, rem_id, message.text],
    )

    data = load_data()
    data["reminders"].append(
        {
            "id": rem_id,
            "chat_id": message.chat.id,
            "time": time_str,
            "text": message.text,
        }
    )
    save_data(data)

    await state.clear()
    await message.answer(
        f"✅ Напоминание создано на **{time_str}**!", reply_markup=main_kb
    )


@dp.message(F.text == "📋 Мои напоминания")
async def list_reminders(message: types.Message) -> None:
    data = load_data()
    user_rems = [r for r in data["reminders"] if r["chat_id"] == message.chat.id]

    if not user_rems:
        await message.answer("Активных напоминаний нет.")
        return

    await message.answer("📋 **Твои активные напоминания:**")
    for rem in user_rems:
        inline_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🗑 Удалить", callback_data=f"del_{rem['id']}")]
            ]
        )
        await message.answer(f"⏰ **{rem['time']}**\n📌 {rem['text']}", reply_markup=inline_kb)


@dp.callback_query(F.data.startswith("del_"))
async def delete_reminder(callback: types.CallbackQuery) -> None:
    rem_id = callback.data.split("_", 1)[1]

    if scheduler.get_job(rem_id):
        scheduler.remove_job(rem_id)

    data = load_data()
    data["reminders"] = [r for r in data["reminders"] if r["id"] != rem_id]
    save_data(data)

    await callback.message.edit_text("❌ *Напоминание удалено.*")
    await callback.answer("Удалено")


# ЗАПУСК
async def main() -> None:
    restore_reminders()
    scheduler.add_job(auto_check_journal_changes, trigger="interval", hours=2)
    scheduler.start()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())

