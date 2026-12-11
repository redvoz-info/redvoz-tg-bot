import hmac
import html
import os
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import requests
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

# Часовой пояс Сербии для расчёта расписания и статусов
TIMEZONE = ZoneInfo("Europe/Belgrade")

# Базовый URL сырых JSON-файлов основного репозитория с расписаниями и статусами
DATA_BASE_URL = "https://raw.githubusercontent.com/redvoz-info/rs/main/data"
DATA_URLS = {
    "bg_voz": f"{DATA_BASE_URL}/schedule/bg_voz.json",
    "soko_regio": f"{DATA_BASE_URL}/schedule/soko_regio.json",
    "cancellations": f"{DATA_BASE_URL}/status/cancellations.json",
    "delays": f"{DATA_BASE_URL}/status/delays.json",
    "replacements": f"{DATA_BASE_URL}/status/replacements.json",
    "changes": f"{DATA_BASE_URL}/status/changes.json",
}

# Кэш в памяти: ключ -> (время_загрузки_timestamp, словарь_данных)
CACHE_TTL_SECONDS = 60
_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}

# Рекомендуемый порядок станций БГ:ВОЗ по ходу веток (главная ветка, затем ветка на Лазаревац)
PREFERRED_BG_VOZ_ORDER = [
    "Батајница",
    "Камендин",
    "Земунско поље",
    "Алтина",
    "Земун",
    "Тошин бунар",
    "Нови Београд",
    "Београд Центар",
    "Карађорђев парк",
    "Вуков споменик",
    "Панчевачки мост",
    "Крњача мост",
    "Крњача укрсница",
    "Себеш",
    "Овча",
    "Раковица",
    "Кнежевац",
    "Кијево",
    "Ресник",
    "Бела река",
    "Барајево укрсница",
    "Барајево Центар",
    "Велики Борак",
    "Лесковац Колубарски",
    "Степојевац",
    "Вреоци",
    "Лазаревац",
]

# Фиксированные ежегодные государственные праздники Сербии (месяц, день)
SERBIAN_FIXED_HOLIDAYS = {
    (1, 1),   # Новый год
    (1, 2),   # Новый год
    (1, 7),   # Рождество
    (2, 15),  # День государственности
    (2, 16),  # День государственности
    (5, 1),   # День труда
    (5, 2),   # День труда
    (11, 11), # День перемирия
}

# Переходящие и перенесённые государственные праздники Сербии (включая список из расписания БГ:ВОЗ)
SERBIAN_EXTRA_HOLIDAYS = {
    # 2026 год (по официальному расписанию БГ:ВОЗ)
    date(2026, 2, 17),
    date(2026, 4, 10),
    date(2026, 4, 12),
    date(2026, 4, 13),
    # 2027 год (Православная Пасха и перенесённый выходной за День труда)
    date(2027, 4, 30),
    date(2027, 5, 2),
    date(2027, 5, 3),
    date(2027, 5, 4),
}

# Порядок проверки статусов и их отображаемые префиксы
STATUS_KINDS = [
    ("cancellations", "❌ ОТМЕНА"),
    ("replacements", "🚌 ЗАМЕНА"),
    ("delays", "⏳ ОПОЗДАНИЕ"),
    ("changes", "⚠️ ИЗМЕНЕНИЕ"),
]

MODE_TITLES = {
    "bg": "🚆 БГ:ВОЗ (Белград)",
    "sr": "⚡ Соко / Регио",
}

START_DISCLAIMER = (
    "<i>Независимый сервис для пассажиров. "
    "Не является официальным ботом «Srbijavoz» a.d.</i>"
)

SUPPORT_URL = "https://buymeacoffee.com/avsaraev"
CONTACT_EMAIL = "redvoz.info@gmail.com"
FOOTER_ACTION_ROW = [
    {"text": "☕ Поддержать проект", "url": SUPPORT_URL},
    {"text": "✉️ Обратная связь", "callback_data": "feedback"},
]

app = FastAPI(title="redvoz-tg-bot")


def _get_tg_token() -> str:
    # Токен Telegram берётся строго из переменной окружения
    return os.environ["TG_BOT_TOKEN"]


def fetch_json(key: str, force_refresh: bool = False) -> dict[str, Any]:
    # Загружаем JSON с GitHub с простым in-memory кэшем на 60 секунд
    now_ts = time.monotonic()
    cached = _CACHE.get(key)
    if not force_refresh and cached is not None:
        cached_ts, cached_data = cached
        if now_ts - cached_ts < CACHE_TTL_SECONDS:
            return cached_data

    url = DATA_URLS[key]
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            data = {}
        _CACHE[key] = (now_ts, data)
        return data
    except Exception as exc:
        print(f"Ошибка загрузки {key} ({url}): {exc}")
        # Если есть устаревший кэш — возвращаем его, чтобы бот не падал при сбое сети
        if cached is not None:
            return cached[1]
        return {}


def get_schedule(mode: str, force_refresh: bool = False) -> dict[str, Any]:
    data_key = "bg_voz" if mode == "bg" else "soko_regio"
    return fetch_json(data_key, force_refresh=force_refresh)


def get_ordered_stations(schedule: dict[str, Any], mode: str) -> list[str]:
    # Собираем уникальный список станций, сохраняя логический порядок веток
    present: set[str] = set()
    for train in schedule.values():
        for stop in train.get("stops", []):
            station = stop.get("station")
            if station:
                present.add(station)

    if mode == "bg":
        ordered = [st for st in PREFERRED_BG_VOZ_ORDER if st in present]
        extras = sorted(present - set(ordered))
        return ordered + extras
    return sorted(present)


def get_reachable_destinations(schedule: dict[str, Any], from_station: str) -> set[str]:
    # Возвращаем станции, до которых можно доехать без пересадки (строго позже станции посадки)
    reachable: set[str] = set()
    for train in schedule.values():
        stops = train.get("stops", [])
        from_idx = None
        for idx, stop in enumerate(stops):
            if stop.get("station") == from_station:
                from_idx = idx
                break
        if from_idx is not None:
            for stop in stops[from_idx + 1 :]:
                st = stop.get("station")
                if st:
                    reachable.add(st)
    return reachable


def is_serbian_holiday(target_date: date) -> bool:
    return (
        (target_date.month, target_date.day) in SERBIAN_FIXED_HOLIDAYS
        or target_date in SERBIAN_EXTRA_HOLIDAYS
    )


def train_runs_on_date(days_rule: str, target_date: date) -> bool:
    # Проверяем календарь курсирования поезда на указанную дату
    rule = (days_rule or "daily").strip().lower()
    if rule == "daily":
        return True
    is_weekend = target_date.weekday() >= 5  # 5 = суббота, 6 = воскресенье
    is_holiday = is_serbian_holiday(target_date)
    if rule == "workdays":
        return not is_weekend and not is_holiday
    if rule == "weekends":
        return is_weekend or is_holiday
    return True


def _time_to_minutes(hhmm: str) -> int:
    hours, minutes = map(int, hhmm.split(":"))
    return hours * 60 + minutes


def find_upcoming_trains(
    schedule: dict[str, Any],
    from_station: str,
    to_station: str,
    now_dt: datetime,
    limit: int = 5,
) -> list[dict[str, Any]]:
    # Ищем прямые рейсы от from_station до to_station
    candidates: list[dict[str, Any]] = []
    for train_num, info in schedule.items():
        stops = info.get("stops", [])
        from_stop = None
        to_stop = None
        for stop in stops:
            st = stop.get("station")
            if from_stop is None:
                if st == from_station:
                    from_stop = stop
            elif st == to_station:
                to_stop = stop
                break
        if from_stop and to_stop:
            dep_time = from_stop["time"]
            arr_time = to_stop["time"]
            dep_min = _time_to_minutes(dep_time)
            arr_min = _time_to_minutes(arr_time)
            # Если прибытие после полуночи — корректируем длительность
            duration = arr_min - dep_min
            if duration < 0:
                duration += 24 * 60
            candidates.append(
                {
                    "train_num": str(train_num),
                    "line": info.get("line", f"{from_station} — {to_station}"),
                    "days": info.get("days", "daily"),
                    "dep_time": dep_time,
                    "arr_time": arr_time,
                    "dep_min": dep_min,
                    "duration": duration,
                }
            )

    if not candidates:
        return []

    today_date = now_dt.date()
    tomorrow_date = today_date + timedelta(days=1)
    now_minutes = now_dt.hour * 60 + now_dt.minute
    min_today_minutes = max(0, now_minutes - 5)

    # Рейсы на сегодня (не раньше чем за 5 минут до текущего времени)
    today_trains = [
        {**c, "service_date": today_date, "is_tomorrow": False}
        for c in candidates
        if train_runs_on_date(c["days"], today_date) and c["dep_min"] >= min_today_minutes
    ]
    today_trains.sort(key=lambda x: (x["dep_min"], x["duration"], x["train_num"]))

    result = today_trains[:limit]

    # Если до конца суток осталось меньше 5 рейсов — добавляем утренние рейсы на завтра
    if len(result) < limit:
        tomorrow_trains = [
            {**c, "service_date": tomorrow_date, "is_tomorrow": True}
            for c in candidates
            if train_runs_on_date(c["days"], tomorrow_date)
        ]
        tomorrow_trains.sort(key=lambda x: (x["dep_min"], x["duration"], x["train_num"]))
        result.extend(tomorrow_trains[: limit - len(result)])

    return result


def get_train_status_lines(
    train_num: str,
    service_date: date,
    dep_min: int,
    statuses: dict[str, dict[str, Any]],
) -> list[str]:
    # Проверяем статус поезда на дату рейса (и дополнительно за вчера для ночного окна 00:00–03:30)
    dates_to_check = [service_date.isoformat()]
    if dep_min <= 3 * 60 + 30:
        yesterday_key = (service_date - timedelta(days=1)).isoformat()
        dates_to_check.append(yesterday_key)

    found: list[str] = []
    for status_key, label in STATUS_KINDS:
        status_map = statuses.get(status_key, {})
        matched_reason = None
        for dkey in dates_to_check:
            day_entries = status_map.get(dkey)
            if isinstance(day_entries, dict) and train_num in day_entries:
                matched_reason = str(day_entries[train_num]).strip()
                break
        if matched_reason is not None:
            if matched_reason:
                found.append(f"{label} — {html.escape(matched_reason)}")
            else:
                found.append(label)

    if not found:
        return ["✅ По расписанию"]
    return found


def build_two_col_keyboard(buttons: list[dict[str, str]]) -> list[list[dict[str, str]]]:
    # Раскладываем inline-кнопки по 2 в ряд
    rows: list[list[dict[str, str]]] = []
    for i in range(0, len(buttons), 2):
        rows.append(buttons[i : i + 2])
    return rows


def build_home_view(
    force_refresh: bool = False, include_disclaimer: bool = False
) -> tuple[str, dict[str, Any]]:
    # Если soko_regio.json пустой — сразу открываем выбор станции отправления БГ:ВОЗ
    soko_schedule = fetch_json("soko_regio", force_refresh=force_refresh)
    if soko_schedule:
        text = (
            "🚆 <b>RED VOZ • Расписание поездов</b>\n\n"
            "Выберите категорию поездов:"
        )
        if include_disclaimer:
            text += f"\n\n{START_DISCLAIMER}"
        keyboard = {
            "inline_keyboard": [
                [{"text": MODE_TITLES["bg"], "callback_data": "m:bg"}],
                [{"text": MODE_TITLES["sr"], "callback_data": "m:sr"}],
                FOOTER_ACTION_ROW,
            ]
        }
        return text, keyboard

    return build_departure_view(
        "bg", force_refresh=force_refresh, include_disclaimer=include_disclaimer
    )


def build_departure_view(
    mode: str, force_refresh: bool = False, include_disclaimer: bool = False
) -> tuple[str, dict[str, Any]]:
    schedule = get_schedule(mode, force_refresh=force_refresh)
    stations = get_ordered_stations(schedule, mode)

    if not stations:
        text = "⚠️ Расписание временно недоступно. Попробуйте обновить чуть позже."
        if include_disclaimer:
            text += f"\n\n{START_DISCLAIMER}"
        keyboard = {
            "inline_keyboard": [
                [{"text": "🏠 В начало", "callback_data": "home"}],
                FOOTER_ACTION_ROW,
            ]
        }
        return text, keyboard

    buttons = [
        {"text": st, "callback_data": f"f:{mode}:{idx}"}
        for idx, st in enumerate(stations)
    ]
    rows = build_two_col_keyboard(buttons)

    # Если активен выбор режима (soko_regio не пуст), добавляем кнопку возврата к выбору режима
    if fetch_json("soko_regio"):
        rows.append([{"text": "🏠 В начало", "callback_data": "home"}])

    # Нижний ряд стартового меню: поддержка проекта и обратная связь
    rows.append(FOOTER_ACTION_ROW)

    title = MODE_TITLES.get(mode, MODE_TITLES["bg"])
    text = (
        f"<b>RED VOZ • {title}</b>\n"
        "Шаг 1/2: выберите станцию <b>отправления</b>:"
    )
    if include_disclaimer:
        text += f"\n\n{START_DISCLAIMER}"
    return text, {"inline_keyboard": rows}


def build_feedback_view() -> tuple[str, dict[str, Any]]:
    # Экран обратной связи с почтой проекта и возвратом в начало
    text = (
        "✉️ Обратная связь\n\n"
        "Если вы заметили неточность в расписании или хотите предложить улучшение для RED VOZ, "
        f"напишите на почту проекта:\n{CONTACT_EMAIL}"
    )
    keyboard = {
        "inline_keyboard": [
            [{"text": "🏠 В начало", "callback_data": "home"}],
        ]
    }
    return text, keyboard


def build_arrival_view(
    mode: str, from_idx: int, force_refresh: bool = False
) -> tuple[str, dict[str, Any]]:
    schedule = get_schedule(mode, force_refresh=force_refresh)
    stations = get_ordered_stations(schedule, mode)

    if not (0 <= from_idx < len(stations)):
        return build_departure_view(mode, force_refresh=force_refresh)

    from_station = stations[from_idx]
    reachable = get_reachable_destinations(schedule, from_station)

    buttons = [
        {"text": st, "callback_data": f"t:{mode}:{from_idx}:{idx}"}
        for idx, st in enumerate(stations)
        if st in reachable
    ]
    rows = build_two_col_keyboard(buttons)
    rows.append([{"text": "⬅️ Назад к выбору отправления", "callback_data": f"m:{mode}"}])

    title = MODE_TITLES.get(mode, MODE_TITLES["bg"])
    if not buttons:
        text = (
            f"<b>RED VOZ • {title}</b>\n"
            f"От станции <b>{html.escape(from_station)}</b> нет прямых рейсов отправления."
        )
    else:
        text = (
            f"<b>RED VOZ • {title}</b>\n"
            f"Отправление: <b>{html.escape(from_station)}</b>\n"
            "Шаг 2/2: выберите станцию <b>прибытия</b>:"
        )
    return text, {"inline_keyboard": rows}


def build_route_view(
    mode: str,
    from_idx: int,
    to_idx: int,
    force_refresh: bool = False,
) -> tuple[str, dict[str, Any]]:
    schedule = get_schedule(mode, force_refresh=force_refresh)
    stations = get_ordered_stations(schedule, mode)

    if not (0 <= from_idx < len(stations)) or not (0 <= to_idx < len(stations)):
        return build_departure_view(mode, force_refresh=force_refresh)

    from_station = stations[from_idx]
    to_station = stations[to_idx]
    now_dt = datetime.now(TIMEZONE)

    upcoming = find_upcoming_trains(schedule, from_station, to_station, now_dt, limit=5)

    # Загружаем все 4 файла статусов (сброс кэша при нажатии «Обновить»)
    statuses = {
        status_key: fetch_json(status_key, force_refresh=force_refresh)
        for status_key, _ in STATUS_KINDS
    }

    lines = [
        f"<b>{html.escape(from_station)} → {html.escape(to_station)}</b>",
        f"🕒 Время в Белграде: <b>{now_dt.strftime('%H:%M')}</b> ({now_dt.strftime('%d.%m.%Y')})",
        "",
    ]

    if not upcoming:
        lines.append("Прямых рейсов между выбранными станциями не найдено.")
    else:
        for item in upcoming:
            tomorrow_tag = " <i>(завтра)</i>" if item["is_tomorrow"] else ""
            status_lines = get_train_status_lines(
                item["train_num"],
                item["service_date"],
                item["dep_min"],
                statuses,
            )
            lines.append(
                f"🚆 <b>{item['dep_time']} → {item['arr_time']}</b> "
                f"({item['duration']} мин){tomorrow_tag}\n"
                f"Поезд № <b>{html.escape(item['train_num'])}</b> "
                f"({html.escape(item['line'])})\n"
                + "\n".join(status_lines)
            )
            lines.append("")

    lines.append(f"<i>Обновлено: {now_dt.strftime('%H:%M:%S')}</i>")

    keyboard = {
        "inline_keyboard": [
            [
                {"text": "🔄 Обновить", "callback_data": f"r:{mode}:{from_idx}:{to_idx}"},
                {"text": "⇄ Обратно", "callback_data": f"t:{mode}:{to_idx}:{from_idx}"},
            ],
            [
                {"text": "🏠 В начало", "callback_data": "home"},
            ],
        ]
    }
    return "\n".join(lines).strip(), keyboard


def telegram_api(method: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    token = _get_tg_token()
    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        resp = requests.post(url, json=payload, timeout=10)
        data = resp.json()
        if not data.get("ok"):
            desc = str(data.get("description", ""))
            # Игнорируем штатную ситуацию, когда текст сообщения не изменился
            if "message is not modified" not in desc.lower():
                print(f"Telegram API {method} ошибка: {data}")
        return data
    except Exception as exc:
        print(f"Telegram API {method} сбой запроса: {exc}")
        return None


def send_message(chat_id: int, text: str, reply_markup: dict[str, Any]):
    telegram_api(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": reply_markup,
        },
    )


def edit_message(chat_id: int, message_id: int, text: str, reply_markup: dict[str, Any]):
    telegram_api(
        "editMessageText",
        {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": reply_markup,
        },
    )


def answer_callback(callback_query_id: str, text: str | None = None):
    payload: dict[str, Any] = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text
    telegram_api("answerCallbackQuery", payload)


def handle_callback(callback_query: dict[str, Any]):
    cb_id = callback_query.get("id")
    data = str(callback_query.get("data", ""))
    message = callback_query.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")

    if not chat_id or not message_id:
        if cb_id:
            answer_callback(cb_id)
        return

    parts = data.split(":")
    action = parts[0] if parts else ""

    try:
        if action == "home":
            text, markup = build_home_view()
            edit_message(chat_id, message_id, text, markup)
            if cb_id:
                answer_callback(cb_id)
        elif action == "feedback":
            text, markup = build_feedback_view()
            edit_message(chat_id, message_id, text, markup)
            if cb_id:
                answer_callback(cb_id)
        elif action == "m" and len(parts) == 2 and parts[1] in ("bg", "sr"):
            text, markup = build_departure_view(parts[1])
            edit_message(chat_id, message_id, text, markup)
            if cb_id:
                answer_callback(cb_id)
        elif action == "f" and len(parts) == 3 and parts[1] in ("bg", "sr"):
            text, markup = build_arrival_view(parts[1], int(parts[2]))
            edit_message(chat_id, message_id, text, markup)
            if cb_id:
                answer_callback(cb_id)
        elif action in ("t", "r") and len(parts) == 4 and parts[1] in ("bg", "sr"):
            force = action == "r"
            text, markup = build_route_view(
                parts[1], int(parts[2]), int(parts[3]), force_refresh=force
            )
            edit_message(chat_id, message_id, text, markup)
            if cb_id:
                answer_callback(cb_id, "Обновлено" if force else None)
        else:
            text, markup = build_home_view()
            edit_message(chat_id, message_id, text, markup)
            if cb_id:
                answer_callback(cb_id)
    except Exception as exc:
        print(f"Ошибка обработки callback ({data}): {exc}")
        if cb_id:
            answer_callback(cb_id)


def handle_message(message: dict[str, Any]):
    chat_id = (message.get("chat") or {}).get("id")
    text_in = str(message.get("text", "")).strip()
    if not chat_id:
        return

    if text_in.startswith("/start") or text_in in ("🏠 В начало", "/help"):
        text, markup = build_home_view(include_disclaimer=True)
        send_message(chat_id, text, markup)


def process_update(update: dict[str, Any]):
    if "callback_query" in update:
        handle_callback(update["callback_query"])
    elif "message" in update:
        handle_message(update["message"])


@app.get("/")
@app.get("/api/webhook")
async def healthcheck():
    return JSONResponse({"status": "ok", "bot": "redvoz-tg-bot"})


@app.post("/")
@app.post("/api/webhook")
@app.post("/{full_path:path}")
async def telegram_webhook(request: Request, full_path: str = ""):
    # Опциональная проверка секретного токена Telegram Webhook (если задан TG_WEBHOOK_SECRET)
    expected_secret = os.environ.get("TG_WEBHOOK_SECRET", "").strip()
    if expected_secret:
        received_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(received_secret, expected_secret):
            return JSONResponse({"ok": False}, status_code=403)

    # Всегда возвращаем HTTP 200 OK, чтобы Telegram не ставил обновления на повтор
    try:
        update = await request.json()
        if isinstance(update, dict):
            await run_in_threadpool(process_update, update)
    except Exception as exc:
        print(f"Ошибка обработки webhook: {exc}")
    return JSONResponse({"ok": True}, status_code=200)
