#!/usr/bin/env python3
import base64
import hashlib
import json
import mimetypes
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

# ---- Загрузка .env ----
env_path = Path(__file__).parent / '.env'
load_dotenv(dotenv_path=env_path)

# ---- ТОКЕН (исправлено!) ----
TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
if not TOKEN:
    raise ValueError("Токен не найден! Проверьте файл .env")

# ---- Остальные переменные ----
BASE_URL = "https://usfeu.ru/sveden/schedule/"
SCHEDULE_API_URL = BASE_URL + "Default.aspx/ajaxGetLstSpr"
DOCUMENTS_URL = BASE_URL + "Documents/"

GROUP_NAME = os.getenv("GROUP_NAME", "КИП-101")
INSTITUTE_ID = int(os.getenv("INSTITUTE_ID", "7"))
COURSE = int(os.getenv("COURSE", "1"))
COURSES = [
    int(item.strip())
    for item in os.getenv("COURSES", "1,2,3,4").split(",")
    if item.strip()
]
CHECK_TIMES = [item.strip() for item in os.getenv("CHECK_TIMES", "08:00,18:00").split(",") if item.strip()]
CHECK_INTERVAL_HOURS = float(os.getenv("CHECK_INTERVAL_HOURS", "1"))
TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Asia/Yekaterinburg"))
STATE_FILE = Path(os.getenv("STATE_FILE", "state.json"))
SEND_INITIAL = os.getenv("SEND_INITIAL", "true").lower() in {"1", "true", "yes", "y", "да"}
POLL_TIMEOUT = int(os.getenv("POLL_TIMEOUT", "50"))
SCHEDULE_DIRECT = os.getenv("SCHEDULE_DIRECT", "false").lower() in {"1", "true", "yes", "y", "да"}
MULLVAD_EXCLUDE_BIN = os.getenv("MULLVAD_EXCLUDE_BIN", "/usr/bin/mullvad-exclude")
CURL_BIN = os.getenv("CURL_BIN", "/usr/bin/curl")
TELEGRAM_FILE_UPLOAD_CURL = os.getenv("TELEGRAM_FILE_UPLOAD_CURL", "true").lower() in {
    "1",
    "true",
    "yes",
    "y",
    "да",
}
COLLEGE_LOGO_PATH = Path(os.getenv("COLLEGE_LOGO_PATH", "college_logo.png")).expanduser()
CARD_BOT_ID = int(os.getenv("CARD_BOT_ID", "8682915895"))
CARD_BOT_USERNAME = os.getenv("CARD_BOT_USERNAME", "KotokrollCardsBot").lower().lstrip("@")
CARD_BOT_TRIGGERS = {
    item.strip().lower()
    for item in os.getenv("CARD_BOT_TRIGGERS", os.getenv("CARD_BOT_TRIGGER", "котокролл,cabbit")).split(",")
    if item.strip()
}
CARD_DELETE_DELAY_SECONDS = int(os.getenv("CARD_DELETE_DELAY_SECONDS", "5"))
CARD_DELETE_MESSAGE_OFFSETS = (0, 1)
CARD_DELETE_SLASH_COMMANDS = os.getenv("CARD_DELETE_SLASH_COMMANDS", "true").lower() in {
    "1",
    "true",
    "yes",
    "y",
    "да",
}
SIXTY_SEVEN_TRIGGER = os.getenv("SIXTY_SEVEN_TRIGGER", "67")
SIXTY_SEVEN_GIF = os.getenv("SIXTY_SEVEN_GIF", "").strip()
DEFAULT_SIXTY_SEVEN_GIF_BASE64 = (
    "R0lGODlhAQABAIAAAP///wAAACH/C05FVFNDQVBFMi4wAwEAAAAh+QQFAAAAACwAAAAAAQABAAACAkQBADs="
)
KNOWN_COMMANDS = {"/start", "/subscribe", "/check", "/now", "/rights"}

# ---- [ОТЛАДКА] Вывод доступных групп на указанном курсе (временно) ----
print(f"\n=== Доступные группы на {COURSE} курсе (INSTITUTE_ID={INSTITUTE_ID}) ===")
try:
    test_groups = fetch_course_groups(COURSE)
    for g in test_groups:
        print(f"  {g['name']}")
    print("=== Если вашей группы нет в списке, проверьте INSTITUTE_ID и COURSE ===\n")
except Exception as e:
    print(f"Не удалось получить список групп: {e}\n")

# ---- Класс ошибки ----
class BotError(RuntimeError):
    pass

# ---- Вспомогательные функции (все остальные) ----
def subscription_key(course, group):
    return f"{course}:{group}"

def parse_subscription_key(key):
    course_text, group = key.split(":", 1)
    return int(course_text), group

def default_state():
    return {
        "chats": {},
        "last_schedules": {},
        "pending_deletions": [],
        "update_offset": None,
    }

def normalize_state(state):
    if state is None:
        state = default_state()
    state.setdefault("chats", {})
    state.setdefault("last_schedules", {})
    if state.get("last_schedule") and not state["last_schedules"]:
        state["last_schedules"][subscription_key(COURSE, GROUP_NAME)] = state["last_schedule"]
    state.pop("last_schedule", None)
    state.setdefault("pending_deletions", [])
    state.setdefault("update_offset", None)

    for chat_id, chat_state in state["chats"].items():
        chat_state.setdefault("title", chat_id)
        chat_state.setdefault("subscriptions", [])
        chat_state.setdefault("pinned_message_ids_by_subscription", {})
        if not chat_state["subscriptions"] and (
            chat_state.get("last_sent_sha256") or chat_state.get("pinned_message_ids")
        ):
            key = subscription_key(COURSE, GROUP_NAME)
            chat_state["subscriptions"].append({"course": COURSE, "group": GROUP_NAME})
            chat_state["pinned_message_ids_by_subscription"][key] = chat_state.get("pinned_message_ids", [])
            if chat_state.get("last_sent_sha256"):
                chat_state.setdefault("last_sent_sha256_by_subscription", {})
                chat_state["last_sent_sha256_by_subscription"][key] = chat_state["last_sent_sha256"]
        chat_state.setdefault("last_sent_sha256_by_subscription", {})
        chat_state.pop("pinned_message_ids", None)
        chat_state.pop("last_sent_sha256", None)
    return state

def load_state():
    if not STATE_FILE.exists():
        return default_state()
    try:
        with STATE_FILE.open("r", encoding="utf-8") as file:
            state = json.load(file)
    except json.JSONDecodeError:
        print(f"[warn] Файл состояния {STATE_FILE} пустой или поврежден, начинаю с чистого состояния", flush=True)
        state = default_state()
    return normalize_state(state)

def save_state(state):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = STATE_FILE.with_suffix(".tmp")
    with tmp_file.open("w", encoding="utf-8") as file:
        json.dump(state, file, ensure_ascii=False, indent=2)
    tmp_file.replace(STATE_FILE)

def http_json(url, payload=None, headers=None, timeout=30):
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))

def http_bytes(url, timeout=60):
    request = urllib.request.Request(url, headers={"User-Agent": "KIP admin schedule bot"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()

def run_direct_curl(url, payload=None, headers=None, timeout=90):
    command = [
        MULLVAD_EXCLUDE_BIN,
        CURL_BIN,
        "--silent",
        "--show-error",
        "--location",
        "--fail",
        "--max-time",
        str(timeout),
    ]
    for header_name, header_value in (headers or {}).items():
        command.extend(["--header", f"{header_name}: {header_value}"])
    if payload is not None:
        command.extend(["--data", json.dumps(payload, ensure_ascii=False)])
    command.append(url)

    try:
        completed = subprocess.run(command, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError as error:
        raise BotError(
            "Не найден mullvad-exclude или curl. "
            "Проверь MULLVAD_EXCLUDE_BIN и CURL_BIN в .env"
        ) from error
    except subprocess.CalledProcessError as error:
        stderr = error.stderr.decode("utf-8", errors="replace").strip()
        raise BotError(f"curl через mullvad-exclude не смог открыть {url}: {stderr}") from error
    return completed.stdout

def schedule_json(url, payload=None, headers=None, timeout=90):
    if SCHEDULE_DIRECT:
        return json.loads(run_direct_curl(url, payload=payload, headers=headers, timeout=timeout).decode("utf-8"))
    return http_json(url, payload=payload, headers=headers, timeout=timeout)

def schedule_bytes(url, timeout=120):
    if SCHEDULE_DIRECT:
        return run_direct_curl(url, timeout=timeout)
    return http_bytes(url, timeout=timeout)

def telegram_form_value(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)

def telegram_file_request_with_curl(token, method, payload, files, timeout=120):
    command = [
        CURL_BIN,
        "--silent",
        "--show-error",
        "--location",
        "--max-time",
        str(timeout),
        f"https://api.telegram.org/bot{token}/{method}",
    ]
    for name, value in (payload or {}).items():
        command.extend(["--form", f"{name}={telegram_form_value(value)}"])
    for name, path in files.items():
        command.extend(["--form", f"{name}=@{Path(path)}"])

    try:
        completed = subprocess.run(command, check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError as error:
        raise BotError(f"Не найден curl для загрузки файла в Telegram: {CURL_BIN}") from error

    stdout = completed.stdout.decode("utf-8", errors="replace").strip()
    stderr = completed.stderr.decode("utf-8", errors="replace").strip()
    if completed.returncode != 0:
        detail = stderr or stdout or f"curl exit code {completed.returncode}"
        raise BotError(f"Telegram API {method} curl failed: {detail}")

    try:
        result = json.loads(stdout)
    except json.JSONDecodeError as error:
        raise BotError(f"Telegram API {method} вернул не JSON: {stdout or stderr}") from error

    if not result.get("ok"):
        raise BotError(f"Telegram API {method} failed: {result}")
    return result["result"]

def telegram_request(token, method, payload=None, files=None, timeout=60):
    if files and TELEGRAM_FILE_UPLOAD_CURL:
        return telegram_file_request_with_curl(token, method, payload or {}, files, timeout=max(timeout, 120))

    url = f"https://api.telegram.org/bot{token}/{method}"
    if files:
        body, content_type = encode_multipart(payload or {}, files)
        data = body
        headers = {"Content-Type": content_type}
    else:
        data = json.dumps(payload or {}).encode("utf-8")
        headers = {"Content-Type": "application/json"}

    request = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        body = error.read().decode("utf-8", errors="replace")
        if not body:
            body = error.reason or "empty response body"
        raise BotError(f"Telegram API {method} failed: HTTP {error.code}: {body}") from error

    if not result.get("ok"):
        raise BotError(f"Telegram API {method} failed: {result}")
    return result["result"]

def encode_multipart(fields, files):
    boundary = "----kipadminbot" + hashlib.sha256(os.urandom(16)).hexdigest()
    chunks = []

    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(telegram_form_value(value).encode("utf-8"))
        chunks.append(b"\r\n")

    for name, path in files.items():
        path = Path(path)
        mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(
            f'Content-Disposition: form-data; name="{name}"; filename="{path.name}"\r\n'.encode()
        )
        chunks.append(f"Content-Type: {mime_type}\r\n\r\n".encode())
        chunks.append(path.read_bytes())
        chunks.append(b"\r\n")

    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"

def fetch_course_groups(course):
    response = schedule_json(
        SCHEDULE_API_URL,
        payload={"qr": {"tip": 2, "dlt": 0, "inst": INSTITUTE_ID, "kurs": course}},
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    data = json.loads(response["d"])
    groups = []
    for item in data.get("el", []):
        name = item.get("name")
        filename = item.get("files")
        if name and filename:
            groups.append({"name": name, "filename": filename, "updated_at": item.get("datai")})
    groups.sort(key=lambda item: item["name"])
    return groups

def fetch_schedule_info(course, group):
    for item in fetch_course_groups(course):
        if item["name"] == group:
            filename = item["filename"]
            quoted_filename = urllib.parse.quote(filename)
            pdf_url = DOCUMENTS_URL + quoted_filename
            return {
                "course": course,
                "group": item["name"],
                "filename": filename,
                "updated_at": item.get("updated_at"),
                "pdf_url": pdf_url,
            }
    raise BotError(f"Группа {group} не найдена в расписании {course} курса")

def download_current_schedule(course, group):
    info = fetch_schedule_info(course, group)
    pdf = schedule_bytes(info["pdf_url"])
    fingerprint = hashlib.sha256(pdf).hexdigest()
    info["sha256"] = fingerprint
    return info, pdf

def render_pdf_to_pngs(pdf_bytes, group):
    with tempfile.TemporaryDirectory(prefix="kip_schedule_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        pdf_path = tmp_path / "schedule.pdf"
        output_prefix = tmp_path / "page"
        pdf_path.write_bytes(pdf_bytes)
        subprocess.run(
            ["pdftoppm", "-png", "-r", "180", str(pdf_path), str(output_prefix)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        files = sorted(tmp_path.glob("page-*.png"))
        if not files:
            raise BotError("pdftoppm не создал изображения из PDF")
        result = []
        safe_group = "".join(char for char in group if char.isalnum() or char in "-_") or "schedule"
        for index, file in enumerate(files, start=1):
            stable_path = tmp_path / f"{safe_group}_{index}.png"
            file.replace(stable_path)
            result.append(stable_path.read_bytes())
        return result

def write_temp_image(image_bytes):
    file = tempfile.NamedTemporaryFile(prefix="kip_", suffix=".png", delete=False)
    try:
        file.write(image_bytes)
        return Path(file.name)
    finally:
        file.close()

def write_temp_gif(gif_bytes):
    file = tempfile.NamedTemporaryFile(prefix="kip_67_", suffix=".gif", delete=False)
    try:
        file.write(gif_bytes)
        return Path(file.name)
    finally:
        file.close()

def register_chat(state, chat):
    chat_id = str(chat["id"])
    state["chats"].setdefault(
        chat_id,
        {
            "title": chat.get("title") or chat.get("username") or chat_id,
            "subscriptions": [],
            "pinned_message_ids_by_subscription": {},
            "last_sent_sha256_by_subscription": {},
        },
    )
    state["chats"][chat_id]["title"] = chat.get("title") or chat.get("username") or chat_id
    save_state(state)
    return state["chats"][chat_id]

def unregister_chat(state, chat_id):
    state["chats"].pop(str(chat_id), None)
    state["pending_deletions"] = [
        item for item in state.get("pending_deletions", []) if str(item.get("chat_id")) != str(chat_id)
    ]
    save_state(state)

def chat_subscription_keys(chat_state):
    return [
        subscription_key(item["course"], item["group"])
        for item in chat_state.get("subscriptions", [])
    ]

def has_subscription(chat_state, course, group):
    key = subscription_key(course, group)
    return key in chat_subscription_keys(chat_state)

def add_subscription(chat_state, course, group):
    if has_subscription(chat_state, course, group):
        return False
    chat_state.setdefault("subscriptions", []).append({"course": course, "group": group})
    chat_state["subscriptions"].sort(key=lambda item: (item["course"], item["group"]))
    return True

def remove_subscription(chat_state, index):
    subscriptions = chat_state.get("subscriptions", [])
    if index < 0 or index >= len(subscriptions):
        return None
    removed = subscriptions.pop(index)
    key = subscription_key(removed["course"], removed["group"])
    chat_state.setdefault("pinned_message_ids_by_subscription", {}).pop(key, None)
    chat_state.setdefault("last_sent_sha256_by_subscription", {}).pop(key, None)
    return removed

def unpin_previous_messages(token, chat_id, chat_state, key):
    pinned_by_sub = chat_state.setdefault("pinned_message_ids_by_subscription", {})
    for message_id in pinned_by_sub.get(key, []):
        try:
            telegram_request(token, "unpinChatMessage", {"chat_id": chat_id, "message_id": message_id})
        except BotError as error:
            print(f"[warn] Не удалось открепить {message_id} в {chat_id}: {error}", flush=True)

def is_pin_rights_error(error):
    return "not enough rights to manage pinned messages" in str(error)

def is_dead_chat_error(error):
    text = str(error).lower()
    dead_chat_markers = [
        "bot was blocked by the user",
        "bot was kicked",
        "chat not found",
        "user is deactivated",
        "forbidden",
        "kicked",
    ]
    return any(marker in text for marker in dead_chat_markers)

def send_schedule_to_chat(token, chat_id, chat_state, schedule_info, image_bytes_list, pin=True):
    key = subscription_key(schedule_info["course"], schedule_info["group"])
    if pin:
        unpin_previous_messages(token, chat_id, chat_state, key)
    pinned_message_ids = []
    total = len(image_bytes_list)

    for index, image_bytes in enumerate(image_bytes_list, start=1):
        image_path = write_temp_image(image_bytes)
        try:
            page_suffix = f" ({index}/{total})" if total > 1 else ""
            caption = (
                f"{schedule_info['group']}, {schedule_info['course']} курс\n"
                f"Обновлено на сайте: {schedule_info.get('updated_at') or 'не указано'}{page_suffix}"
            )
            try:
                message = telegram_request(
                    token,
                    "sendPhoto",
                    {"chat_id": chat_id, "caption": caption},
                    files={"photo": image_path},
                )
            except BotError as photo_error:
                print(f"[warn] sendPhoto не сработал, пробую sendDocument: {photo_error}", flush=True)
                message = telegram_request(
                    token,
                    "sendDocument",
                    {"chat_id": chat_id, "caption": caption},
                    files={"document": image_path},
                )
            if pin:
                message_id = message["message_id"]
                try:
                    telegram_request(
                        token,
                        "pinChatMessage",
                        {"chat_id": chat_id, "message_id": message_id, "disable_notification": True},
                    )
                    pinned_message_ids.append(message_id)
                except BotError as pin_error:
                    if is_pin_rights_error(pin_error):
                        print(f"[warn] Нет прав на закрепление в {chat_id}: {pin_error}", flush=True)
                    else:
                        raise
        finally:
            image_path.unlink(missing_ok=True)

    if pin:
        chat_state.setdefault("pinned_message_ids_by_subscription", {})[key] = pinned_message_ids

def send_current_schedule(token, chat_id, chat_state, course, group, pin):
    schedule_info, pdf = download_current_schedule(course, group)
    image_bytes_list = render_pdf_to_pngs(pdf, group)
    send_schedule_to_chat(token, chat_id, chat_state, schedule_info, image_bytes_list, pin=pin)
    chat_state.setdefault("last_sent_sha256_by_subscription", {})[
        subscription_key(course, group)
    ] = schedule_info["sha256"]
    print(f"[ok] Текущее расписание {group} отправлено в {chat_id}", flush=True)

def get_bot_rights_text(token, chat_id):
    me = telegram_request(token, "getMe")
    member = telegram_request(token, "getChatMember", {"chat_id": chat_id, "user_id": me["id"]})
    fields = [
        "status",
        "can_pin_messages",
        "can_manage_chat",
        "can_delete_messages",
        "can_invite_users",
        "can_restrict_members",
        "can_promote_members",
        "can_change_info",
        "can_post_messages",
        "can_edit_messages",
    ]
    lines = [f"Права бота @{me.get('username', me['id'])} в этом чате:"]
    for field in fields:
        if field in member:
            lines.append(f"{field}: {member[field]}")
    return "\n".join(lines)

def command_name(text):
    if not text.startswith("/"):
        return ""
    first_word = text.split(maxsplit=1)[0]
    return first_word.split("@", 1)[0].lower()

def send_command_error(token, chat_id, error):
    telegram_request(
        token,
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": (
                "Не получилось выполнить действие. "
                "Проверь интернет/DNS на сервере и права бота в группе.\n"
                f"Ошибка: {error}"
            ),
        },
    )

def delete_message_safely(token, chat_id, message_id):
    if not message_id:
        return
    print(f"[info] Пытаюсь удалить сообщение {message_id} в чате {chat_id}", flush=True)
    try:
        telegram_request(token, "deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        print(f"[ok] Удалено сообщение {message_id} в чате {chat_id}", flush=True)
    except BotError as error:
        error_text = str(error)
        level = "info" if "message to delete not found" in error_text.lower() else "warn"
        print(
            f"[{level}] Не удалось удалить сообщение {message_id} в чате {chat_id}: {error_text}",
            flush=True,
        )

def send_sixty_seven_gif(token, chat_id, message_id):
    payload = {
        "chat_id": chat_id,
        "reply_parameters": {
            "message_id": message_id,
            "quote": SIXTY_SEVEN_TRIGGER,
            "allow_sending_without_reply": True,
        },
    }
    if SIXTY_SEVEN_GIF:
        gif_path = Path(SIXTY_SEVEN_GIF).expanduser()
        if gif_path.exists():
            telegram_request(token, "sendAnimation", payload, files={"animation": gif_path})
        else:
            payload["animation"] = SIXTY_SEVEN_GIF
            telegram_request(token, "sendAnimation", payload)
        return

    gif_path = write_temp_gif(base64.b64decode(DEFAULT_SIXTY_SEVEN_GIF_BASE64))
    try:
        telegram_request(token, "sendAnimation", payload, files={"animation": gif_path})
    finally:
        gif_path.unlink(missing_ok=True)

def handle_sixty_seven_message(token, chat_id, message):
    if not SIXTY_SEVEN_TRIGGER:
        return
    content = message.get("text") or message.get("caption") or ""
    if SIXTY_SEVEN_TRIGGER not in content:
        return
    message_id = message.get("message_id")
    if not message_id:
        return
    send_sixty_seven_gif(token, chat_id, message_id)

def main_menu_text():
    interval_text = (
        f"каждые {CHECK_INTERVAL_HOURS:g} ч."
        if CHECK_INTERVAL_HOURS > 0
        else "по времени: " + ", ".join(CHECK_TIMES)
    )
    return (
        "Привет. Это бот расписания Уральского лесотехнического колледжа.\n\n"
        "Здесь можно подключить расписание нужной группы, посмотреть активные подписки "
        "и вручную запросить актуальное расписание.\n\n"
        f"Автопроверка идет {interval_text}. Бот проверяет только те группы, "
        "на которые подписан хотя бы один пользователь или чат."
    )

def inline_keyboard(rows):
    return {"inline_keyboard": rows}

def main_menu_keyboard():
    return inline_keyboard(
        [
            [{"text": "Активные подписки", "callback_data": "menu:subs"}],
            [{"text": "Добавить подписку", "callback_data": "menu:add"}],
            [{"text": "Проверить сейчас", "callback_data": "menu:check"}],
            [{"text": "Права бота", "callback_data": "menu:rights"}],
        ]
    )

def back_keyboard():
    return inline_keyboard([[{"text": "Назад", "callback_data": "menu:main"}]])

def send_main_menu(token, chat_id):
    payload = {
        "chat_id": chat_id,
        "caption": main_menu_text(),
        "reply_markup": main_menu_keyboard(),
    }
    if COLLEGE_LOGO_PATH.exists():
        telegram_request(token, "sendPhoto", payload, files={"photo": COLLEGE_LOGO_PATH})
        return
    telegram_request(
        token,
        "sendMessage",
        {"chat_id": chat_id, "text": main_menu_text(), "reply_markup": main_menu_keyboard()},
    )

def edit_menu_message(token, callback_query, text, reply_markup):
    message = callback_query.get("message") or {}
    payload = {
        "chat_id": message.get("chat", {}).get("id"),
        "message_id": message.get("message_id"),
        "reply_markup": reply_markup,
    }
    if not payload["chat_id"] or not payload["message_id"]:
        return
    try:
        if message.get("photo"):
            payload["caption"] = text
            telegram_request(token, "editMessageCaption", payload)
        else:
            payload["text"] = text
            telegram_request(token, "editMessageText", payload)
    except BotError as error:
        if "message is not modified" not in str(error).lower():
            raise

def active_subscriptions_text(chat_state):
    subscriptions = chat_state.get("subscriptions", [])
    if not subscriptions:
        return "Активных подписок пока нет."
    lines = ["Активные подписки:"]
    for index, item in enumerate(subscriptions, start=1):
        lines.append(f"{index}. {item['group']}, {item['course']} курс")
    lines.append("\nНажми на подписку, чтобы удалить ее.")
    return "\n".join(lines)

def active_subscriptions_keyboard(chat_state):
    rows = []
    for index, item in enumerate(chat_state.get("subscriptions", [])):
        rows.append(
            [
                {
                    "text": f"Удалить {item['group']}, {item['course']} курс",
                    "callback_data": f"del:{index}",
                }
            ]
        )
    rows.append([{"text": "Назад", "callback_data": "menu:main"}])
    return inline_keyboard(rows)

def course_keyboard():
    rows = [[{"text": f"{course} курс", "callback_data": f"addc:{course}"}] for course in COURSES]
    rows.append([{"text": "Назад", "callback_data": "menu:main"}])
    return inline_keyboard(rows)

def groups_keyboard(course):
    groups = fetch_course_groups(course)
    rows = []
    for index, item in enumerate(groups):
        rows.append([{"text": item["name"], "callback_data": f"addg:{course}:{index}"}])
    rows.append([{"text": "Назад", "callback_data": "menu:add"}])
    return inline_keyboard(rows)

def confirm_keyboard(course, group_index):
    return inline_keyboard(
        [
            [{"text": "Подтвердить", "callback_data": f"confirm:{course}:{group_index}"}],
            [{"text": "Назад", "callback_data": f"addc:{course}"}],
        ]
    )

def answer_callback(token, callback_query, text=None):
    payload = {"callback_query_id": callback_query["id"]}
    if text:
        payload["text"] = text
    telegram_request(token, "answerCallbackQuery", payload)

def handle_callback_query(token, state, callback_query):
    answer_callback(token, callback_query)
    message = callback_query.get("message") or {}
    chat = message.get("chat") or {}
    chat_state = register_chat(state, chat)
    data = callback_query.get("data") or ""

    if data == "menu:main":
        edit_menu_message(token, callback_query, main_menu_text(), main_menu_keyboard())
    elif data == "menu:subs":
        edit_menu_message(
            token,
            callback_query,
            active_subscriptions_text(chat_state),
            active_subscriptions_keyboard(chat_state),
        )
    elif data == "menu:add":
        edit_menu_message(token, callback_query, "Выбери курс:", course_keyboard())
    elif data == "menu:rights":
        edit_menu_message(token, callback_query, get_bot_rights_text(token, chat["id"]), back_keyboard())
    elif data == "menu:check":
        edit_menu_message(token, callback_query, "Проверяю активные подписки.", back_keyboard())
        check_chat_subscriptions_now(token, state, chat["id"], chat_state)
        save_state(state)
        edit_menu_message(token, callback_query, "Проверка завершена.", main_menu_keyboard())
    elif data.startswith("addc:"):
        course = int(data.split(":", 1)[1])
        edit_menu_message(token, callback_query, f"Выбери группу {course} курса:", groups_keyboard(course))
    elif data.startswith("addg:"):
        _, course_text, index_text = data.split(":", 2)
        course = int(course_text)
        group_index = int(index_text)
        groups = fetch_course_groups(course)
        group = groups[group_index]["name"]
        edit_menu_message(
            token,
            callback_query,
            f"Подключить расписание {group}, {course} курс?",
            confirm_keyboard(course, group_index),
        )
    elif data.startswith("confirm:"):
        _, course_text, index_text = data.split(":", 2)
        course = int(course_text)
        group_index = int(index_text)
        groups = fetch_course_groups(course)
        group = groups[group_index]["name"]
        added = add_subscription(chat_state, course, group)
        save_state(state)
        if added and SEND_INITIAL:
            send_current_schedule(token, chat["id"], chat_state, course, group, pin=True)
            save_state(state)
        status = "Подписка добавлена." if added else "Такая подписка уже активна."
        edit_menu_message(token, callback_query, status, main_menu_keyboard())
    elif data.startswith("del:"):
        index = int(data.split(":", 1)[1])
        removed = remove_subscription(chat_state, index)
        save_state(state)
        if removed:
            text = f"Подписка удалена: {removed['group']}, {removed['course']} курс."
        else:
            text = "Подписка уже не найдена."
        edit_menu_message(token, callback_query, text, main_menu_keyboard())

def active_subscription_recipients(state):
    recipients = {}
    for chat_id, chat_state in state.get("chats", {}).items():
        for item in chat_state.get("subscriptions", []):
            key = subscription_key(item["course"], item["group"])
            recipients.setdefault(key, []).append((chat_id, chat_state, item["course"], item["group"]))
    return recipients

def check_and_notify(token, state, force_initial=False):
    recipients_by_sub = active_subscription_recipients(state)
    if not recipients_by_sub:
        print("[ok] Активных подписок нет, расписание не проверяю", flush=True)
        return

    for key, recipients in recipients_by_sub.items():
        course, group = parse_subscription_key(key)
        try:
            schedule_info, pdf = download_current_schedule(course, group)
        except BotError as error:
            print(f"[warn] Не удалось проверить {group}, {course} курс: {error}", flush=True)
            continue

        current = {
            "sha256": schedule_info["sha256"],
            "filename": schedule_info["filename"],
            "updated_at": schedule_info.get("updated_at"),
            "checked_at": datetime.now(TIMEZONE).isoformat(timespec="seconds"),
        }
        previous = state["last_schedules"].get(key)
        changed = not previous or previous.get("sha256") != current["sha256"]
        targets = []
        for chat_id, chat_state, _, _ in recipients:
            sent_by_sub = chat_state.setdefault("last_sent_sha256_by_subscription", {})
            if changed or (force_initial and sent_by_sub.get(key) != current["sha256"]):
                targets.append((chat_id, chat_state))

        if not changed and not targets:
            current["notified_at"] = previous.get("notified_at") if previous else None
            state["last_schedules"][key] = current
            save_state(state)
            print(f"[ok] Изменений нет: {group} ({current['filename']})", flush=True)
            continue

        if previous is None and not (SEND_INITIAL or force_initial):
            state["last_schedules"][key] = current
            save_state(state)
            print(f"[ok] Первое расписание {group} запомнено без отправки", flush=True)
            continue

        image_bytes_list = render_pdf_to_pngs(pdf, group)
        for chat_id, chat_state in targets:
            try:
                send_schedule_to_chat(token, chat_id, chat_state, schedule_info, image_bytes_list)
                chat_state.setdefault("last_sent_sha256_by_subscription", {})[key] = current["sha256"]
                print(f"[ok] Расписание {group} отправлено в {chat_id}: {current['filename']}", flush=True)
            except BotError as error:
                if is_dead_chat_error(error):
                    unregister_chat(state, chat_id)
                    print(f"[warn] Чат {chat_id} удален из состояния: {error}", flush=True)
                else:
                    print(f"[warn] Не удалось отправить {group} в {chat_id}: {error}", flush=True)

        current["notified_at"] = datetime.now(TIMEZONE).isoformat(timespec="seconds")
        state["last_schedules"][key] = current
        save_state(state)

def notify_subscription_recipients(token, state, key, schedule_info, image_bytes_list, current):
    recipients = active_subscription_recipients(state).get(key, [])
    for chat_id, chat_state, _, _ in recipients:
        try:
            send_schedule_to_chat(token, chat_id, chat_state, schedule_info, image_bytes_list)
            chat_state.setdefault("last_sent_sha256_by_subscription", {})[key] = current["sha256"]
            print(f"[ok] Ручная проверка отправила {schedule_info['group']} в {chat_id}", flush=True)
        except BotError as error:
            if is_dead_chat_error(error):
                unregister_chat(state, chat_id)
                print(f"[warn] Чат {chat_id} удален из состояния: {error}", flush=True)
            else:
                print(f"[warn] Не удалось отправить {schedule_info['group']} в {chat_id}: {error}", flush=True)

def check_chat_subscriptions_now(token, state, chat_id, chat_state):
    subscriptions = chat_state.get("subscriptions", [])
    if not subscriptions:
        telegram_request(
            token,
            "sendMessage",
            {"chat_id": chat_id, "text": "Активных подписок пока нет. Сначала добавь подписку через меню."},
        )
        return

    changed_any = False
    checked_any = False
    for item in subscriptions:
        course = item["course"]
        group = item["group"]
        key = subscription_key(course, group)
        schedule_info, pdf = download_current_schedule(course, group)
        checked_any = True
        current = {
            "sha256": schedule_info["sha256"],
            "filename": schedule_info["filename"],
            "updated_at": schedule_info.get("updated_at"),
            "checked_at": datetime.now(TIMEZONE).isoformat(timespec="seconds"),
        }
        previous = state.setdefault("last_schedules", {}).get(key)
        changed = not previous or previous.get("sha256") != current["sha256"]
        if not changed:
            current["notified_at"] = previous.get("notified_at") if previous else None
            state["last_schedules"][key] = current
            continue

        changed_any = True
        image_bytes_list = render_pdf_to_pngs(pdf, group)
        notify_subscription_recipients(token, state, key, schedule_info, image_bytes_list, current)
        current["notified_at"] = datetime.now(TIMEZONE).isoformat(timespec="seconds")
        state["last_schedules"][key] = current

    if checked_any and not changed_any:
        send_all_current_schedules(token, chat_id, chat_state, pin=True)
    save_state(state)

def send_all_current_schedules(token, chat_id, chat_state, pin):
    subscriptions = chat_state.get("subscriptions", [])
    if not subscriptions:
        telegram_request(
            token,
            "sendMessage",
            {"chat_id": chat_id, "text": "Активных подписок пока нет. Сначала добавь подписку через меню."},
        )
        return
    for item in subscriptions:
        send_current_schedule(token, chat_id, chat_state, item["course"], item["group"], pin=pin)

def next_check_after(moment):
    if CHECK_INTERVAL_HOURS > 0:
        return moment + timedelta(hours=CHECK_INTERVAL_HOURS)

    candidates = []
    for time_text in CHECK_TIMES:
        hour_text, minute_text = time_text.split(":", 1)
        candidate = moment.replace(
            hour=int(hour_text), minute=int(minute_text), second=0, microsecond=0
        )
        if candidate <= moment:
            candidate += timedelta(days=1)
        candidates.append(candidate)
    return min(candidates)

def is_card_bot_message(message):
    sender = message.get("from") or {}
    if sender.get("id") == CARD_BOT_ID:
        return True
    if (sender.get("username") or "").lower() == CARD_BOT_USERNAME:
        return True
    return False

def has_exact_card_trigger(content):
    lower_content = content.lower()
    for trigger in CARD_BOT_TRIGGERS:
        if re.search(rf"(?<!\w){re.escape(trigger)}(?!\w)", lower_content):
            return True
    return False

def has_exact_card_bot_mention(content):
    return bool(re.search(rf"(?<!\w)@{re.escape(CARD_BOT_USERNAME)}(?!\w)", content.lower()))

def is_card_bot_request_message(message):
    content = (message.get("text") or message.get("caption") or "").strip()
    if not content:
        return False
    if has_exact_card_bot_mention(content):
        return True
    if has_exact_card_trigger(content):
        return True
    if CARD_DELETE_SLASH_COMMANDS and content.startswith("/"):
        command = command_name(content)
        if command not in KNOWN_COMMANDS:
            return True
    return False

def should_delete_card_related_message(message):
    if is_card_bot_message(message):
        return True
    return is_card_bot_request_message(message)

def schedule_message_deletion(state, chat_id, message_id):
    if not message_id:
        return
    pending = state.setdefault("pending_deletions", [])
    for item in pending:
        if str(item.get("chat_id")) == str(chat_id) and item.get("message_id") == message_id:
            print(f"[info] Удаление сообщения {message_id} в чате {chat_id} уже в очереди", flush=True)
            return
    due_at = datetime.now(TIMEZONE) + timedelta(seconds=CARD_DELETE_DELAY_SECONDS)
    pending.append(
        {
            "chat_id": chat_id,
            "message_id": message_id,
            "due_at": due_at.isoformat(timespec="seconds"),
        }
    )
    print(
        f"[info] Сообщение {message_id} в чате {chat_id} поставлено на удаление в {due_at.isoformat(timespec='seconds')}",
        flush=True,
    )
    save_state(state)

def schedule_card_request_deletions(state, chat_id, message_id):
    if not message_id:
        return
    for offset in CARD_DELETE_MESSAGE_OFFSETS:
        schedule_message_deletion(state, chat_id, message_id + offset)

def process_pending_deletions(token, state):
    pending = state.setdefault("pending_deletions", [])
    if not pending:
        return
    now = datetime.now(TIMEZONE)
    remaining = []
    changed = False
    for item in pending:
        try:
            due_at = datetime.fromisoformat(item["due_at"])
        except (KeyError, ValueError):
            changed = True
            continue
        if due_at > now:
            remaining.append(item)
            continue
        delete_message_safely(token, item.get("chat_id"), item.get("message_id"))
        changed = True
    if changed:
        state["pending_deletions"] = remaining
        save_state(state)

def handle_update(token, state, update):
    if "callback_query" in update:
        try:
            handle_callback_query(token, state, update["callback_query"])
        except Exception as error:
            callback_query = update["callback_query"]
            try:
                answer_callback(token, callback_query, "Ошибка. Подробности в логе.")
            except Exception:
                pass
            message = callback_query.get("message") or {}
            chat = message.get("chat") or {}
            if chat.get("id"):
                send_command_error(token, chat["id"], error)
        return

    if "my_chat_member" in update:
        chat = update["my_chat_member"]["chat"]
        new_status = update["my_chat_member"]["new_chat_member"]["status"]
        if new_status in {"member", "administrator"}:
            register_chat(state, chat)
            print(f"[ok] Бот добавлен в чат {chat['id']}", flush=True)
        elif new_status in {"left", "kicked"}:
            unregister_chat(state, chat["id"])
            print(f"[ok] Бот удален из чата {chat['id']}", flush=True)

    message = update.get("message") or update.get("channel_post")
    if not message:
        return

    chat = message["chat"]
    chat_state = register_chat(state, chat)
    text = message.get("text", "")
    command = command_name(text)

    if is_card_bot_message(message):
        schedule_message_deletion(state, chat["id"], message.get("message_id"))
    elif is_card_bot_request_message(message):
        schedule_card_request_deletions(state, chat["id"], message.get("message_id"))

    if command in {"/start", "/subscribe"}:
        send_main_menu(token, chat["id"])
    elif command == "/check":
        status_message = telegram_request(
            token,
            "sendMessage",
            {"chat_id": chat["id"], "text": "Проверяю активные подписки."},
        )
        try:
            check_chat_subscriptions_now(token, state, chat["id"], chat_state)
            save_state(state)
        except Exception as error:
            if is_dead_chat_error(error):
                unregister_chat(state, chat["id"])
                print(f"[warn] Чат {chat['id']} удален из состояния: {error}", flush=True)
            else:
                send_command_error(token, chat["id"], error)
        finally:
            delete_message_safely(token, chat["id"], status_message.get("message_id"))
    elif command == "/now":
        telegram_request(
            token,
            "sendMessage",
            {"chat_id": chat["id"], "text": "Отправляю текущее расписание без закрепления."},
        )
        try:
            send_all_current_schedules(token, chat["id"], chat_state, pin=False)
            save_state(state)
        except Exception as error:
            if is_dead_chat_error(error):
                unregister_chat(state, chat["id"])
                print(f"[warn] Чат {chat['id']} удален из состояния: {error}", flush=True)
            else:
                send_command_error(token, chat["id"], error)
    elif command == "/rights":
        try:
            telegram_request(
                token,
                "sendMessage",
                {"chat_id": chat["id"], "text": get_bot_rights_text(token, chat["id"])},
            )
        except Exception as error:
            send_command_error(token, chat["id"], error)
    else:
        try:
            handle_sixty_seven_message(token, chat["id"], message)
        except Exception as error:
            print(f"[warn] Не удалось обработать 67 в {chat['id']}: {error}", flush=True)

def poll_updates(token, state):
    payload = {
        "timeout": POLL_TIMEOUT,
        "allowed_updates": ["message", "channel_post", "my_chat_member", "callback_query"],
    }
    if state.get("update_offset") is not None:
        payload["offset"] = state["update_offset"]

    updates = telegram_request(token, "getUpdates", payload, timeout=POLL_TIMEOUT + 10)
    for update in updates:
        state["update_offset"] = update["update_id"] + 1
        save_state(state)
        handle_update(token, state, update)

def main():
    # Токен уже загружен глобально, используем его
    token = TOKEN
    if not token:
        raise SystemExit("Укажите TELEGRAM_BOT_TOKEN в переменных окружения")
    if not CHECK_TIMES:
        raise SystemExit("CHECK_TIMES пустой. Пример: CHECK_TIMES=08:00,18:00")

    state = load_state()
    planned_check = next_check_after(datetime.now(TIMEZONE) - timedelta(seconds=1))
    print(f"[ok] Бот запущен. Следующая проверка: {planned_check.isoformat(timespec='minutes')}", flush=True)

    while True:
        try:
            process_pending_deletions(token, state)
            now = datetime.now(TIMEZONE)
            if now >= planned_check:
                check_and_notify(token, state)
                planned_check = next_check_after(now)
                print(f"[ok] Следующая проверка: {planned_check.isoformat(timespec='minutes')}", flush=True)
            poll_updates(token, state)
        except KeyboardInterrupt:
            raise
        except Exception as error:
            print(f"[error] {error}", flush=True)
            time.sleep(10)

if __name__ == "__main__":
    main()