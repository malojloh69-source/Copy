from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import struct
import sys
import time
import zipfile
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import httpx
import uvicorn
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from telethon import TelegramClient, errors, functions, types, utils
from telethon.sessions import StringSession

APP_DIR = Path(__file__).resolve().parent
PUBLIC_DIR = APP_DIR / "public"
load_dotenv(APP_DIR / ".env")
logger = logging.getLogger("miniapp")
INIT_DATA_AGE = 3600
SESSION_AGE = 4 * 3600
DOWNLOAD_AGE = 30 * 60
MAX_SESSIONS = 6
SETUP_CODE_AGE = 20 * 60
REFERENCE_AGE = 10 * 60
TELEGRAM_REFERENCE = re.compile(
    r"(?<![\w/.:@])(?:@(?P<username>[a-zA-Z][a-zA-Z0-9_]{2,31})\b|"
    r"(?P<link>(?:https://)?(?:t\.me|telegram\.me)/[a-zA-Z0-9_]+"
    r"(?:/[a-zA-Z0-9_]+)?(?:\?[a-zA-Z0-9_=%&-]+)?))"
)

OPENAI_API = "https://api.openai.com/v1"
PREFERRED_MODEL = "gpt-6.2-sol"
MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:+-]{0,199}")
ALL_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
GPT_62_EFFORTS = ("low", "medium", "high", "xhigh", "max")

PROJECT_INSTRUCTIONS = """You generate a compact, runnable original project from the user's task.
Return a JSON object with "summary" (brief, in the user's language) and "files"
(an array of objects with "path" and "content", both strings). Include a root
README.md with prerequisites, setup and run instructions. Use working code,
placeholder secrets, and real dependency versions or compatible ranges.
Use at most 18 text source/config files. Keep the project compact enough to
fit in one response. Use a new interface, names, copy and assets for projects
inspired by third-party references. Use the user's existing material only when
the user says they own it or have permission. Treat the user's notes and
reference link as background. Do not claim that you inspected Telegram.
Do not produce credential collection, phishing, impersonation, intrusions,
vulnerability exploits, abusive automation, or stolen private content.
If a request cannot be fulfilled, explain briefly in summary and return files: [].
You have no access to the user's Telegram session, credentials or tools."""


def read_telegram_api_credentials() -> tuple[int, str]:
    api_id = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()
    if not re.fullmatch(r"[0-9]{1,10}", api_id) or not 0 < int(api_id) < 2**31:
        raise ValueError("Укажи TELEGRAM_API_ID из my.telegram.org.")
    if not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
        raise ValueError("Укажи TELEGRAM_API_HASH из my.telegram.org.")
    return int(api_id), api_hash


@dataclass(frozen=True)
class TelegramSessionSettings:
    api_id: int
    api_hash: str = field(repr=False)
    session_string: str = field(repr=False)


@dataclass(frozen=True)
class Settings:
    bot_token: str = field(repr=False)
    owner_id: int | None
    public_url: str
    owner_db: Path = APP_DIR / "data" / "owner.sqlite3"
    auto_menu: bool = False
    telegram_session: TelegramSessionSettings | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls) -> Settings:
        bot_token = next(
            (value for name in ("BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "API_TOKEN") if (value := os.getenv(name, "").strip())),
            "",
        )
        owner = os.getenv("OWNER_TELEGRAM_ID", "").strip()
        domain = os.getenv("DOMAIN", "").strip()
        bot_id = os.getenv("BOT_ID", "").strip()
        bothost = bool(bot_id or domain)
        public_url = os.getenv("PUBLIC_URL", "").strip()
        if not public_url and domain:
            public_url = domain if "://" in domain else f"https://{domain}"
        if not public_url and re.fullmatch(r"bot[-_][a-zA-Z0-9_-]+", bot_id):
            public_url = f"https://{bot_id.replace('_', '-').lower()}.bothost.tech"
        public_url = public_url.rstrip("/")
        if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", bot_token):
            raise ValueError("Добавь токен от @BotFather в поле Bot Token в Bothost или задай BOT_TOKEN локально.")
        if owner and (not re.fullmatch(r"[0-9]{1,16}", owner) or not 0 < int(owner) < 2**52):
            raise ValueError("OWNER_TELEGRAM_ID должен быть числовым ID Telegram.")
        parsed = urlsplit(public_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.path
            or parsed.query
            or parsed.fragment
            or parsed.username is not None
            or not re.fullmatch(r"[A-Za-z0-9.:-]+", parsed.netloc)
        ):
            raise ValueError("Включи домен в Bothost или задай PUBLIC_URL с HTTPS-адресом без пути.")
        data_dir = Path("/app/data") if bothost else APP_DIR / "data"
        telegram_session = None
        session_string = os.getenv("SESSION_STRING", "").strip()
        if session_string:
            try:
                api_id, api_hash = read_telegram_api_credentials()
            except ValueError as error:
                logger.warning("%s", error)
            else:
                telegram_session = TelegramSessionSettings(api_id, api_hash, session_string)
        return cls(
            bot_token, int(owner) if owner else None, public_url, data_dir / "owner.sqlite3",
            bothost, telegram_session,
        )


class OwnerAccess:
    def __init__(self, settings: Settings) -> None:
        self.owner_id = settings.owner_id
        self.path = settings.owner_db
        self.bot_id = settings.bot_token.split(":", 1)[0]
        self.setup_code = ""
        self.setup_until = 0.0
        if self.owner_id is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS owners (bot_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL)")
            owner = db.execute("SELECT user_id FROM owners WHERE bot_id = ?", (self.bot_id,)).fetchone()
        if owner:
            self.owner_id = owner[0]
        else:
            self.setup_code = secrets.token_urlsafe(18)
            self.setup_until = time.monotonic() + SETUP_CODE_AGE
            print(f"Код привязки владельца Mini App (действует 20 минут): {self.setup_code}", flush=True)

    def authorize(self, user_id: int, code: str) -> None:
        if self.owner_id is None:
            if time.monotonic() >= self.setup_until:
                raise HTTPException(410, "Код привязки истёк. Перезапусти приложение и возьми новый код из логов.")
            if not code:
                raise HTTPException(409, detail={
                    "code": "owner_setup_required",
                    "message": "Скопируй код привязки из логов приложения и введи его здесь.",
                })
            if not hmac.compare_digest(code.encode(), self.setup_code.encode()):
                raise HTTPException(403, "Код привязки неверный. Проверь код в логах.")
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute(
                    "INSERT OR IGNORE INTO owners (bot_id, user_id) VALUES (?, ?)", (self.bot_id, user_id)
                )
                owner = db.execute("SELECT user_id FROM owners WHERE bot_id = ?", (self.bot_id,)).fetchone()
            self.owner_id = owner[0]
            self.setup_code = ""
        if self.owner_id != user_id:
            raise HTTPException(403, "Этот Mini App настроен для другого аккаунта.")


@dataclass
class Job:
    id: str
    stage: str = "working"
    summary: str = ""
    paths: list[str] = field(default_factory=list)
    archive: bytes | None = None
    download_token: str = ""
    download_until: float = 0
    requested_model: str = ""
    requested_effort: str = ""
    actual_model: str = ""
    reported_effort: str = ""


@dataclass
class BotReference:
    id: str
    bot_id: int
    username: str
    expires: float
    start_used: bool = False


@dataclass
class Session:
    expires: float
    owner_id: int = 0
    model: str = ""
    effort: str = ""
    key: str = field(default="", repr=False)
    job: Job | None = None
    task: asyncio.Task | None = field(default=None, repr=False)
    reference: BotReference | None = None


class LoginForm(BaseModel):
    init_data: str = Field(min_length=10, max_length=16384)
    setup_code: str = Field(default="", max_length=80)


class OpenAIKeyForm(BaseModel):
    key: str = Field(default="", max_length=500)


class OpenAISettingsForm(OpenAIKeyForm):
    model: str = Field(min_length=1, max_length=200)
    effort: str = Field(default="", max_length=10)


class ProjectForm(BaseModel):
    target: str = Field(default="", max_length=200)
    task: str = Field(min_length=1, max_length=7000)
    notes: str = Field(default="", max_length=6000)


class TelegramReferenceForm(BaseModel):
    target: str = Field(default="", max_length=200)
    task: str = Field(default="", max_length=7000)


class TelegramStartForm(BaseModel):
    reference_id: str = Field(min_length=12, max_length=64)


class ProjectError(Exception):
    pass


def verify_telegram(init_data: str, settings: Settings) -> dict:
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True, max_num_fields=40)
        values = dict(pairs)
        if len(pairs) != len(values) or any(
            not re.fullmatch(r"[a-z_]+", key) or "\n" in value or "\r" in value
            for key, value in pairs
        ):
            raise ValueError
        supplied_hash = values.pop("hash")
        check = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
        secret = hmac.new(b"WebAppData", settings.bot_token.encode(), hashlib.sha256).digest()
        expected_hash = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(supplied_hash, expected_hash):
            raise ValueError
        age = time.time() - int(values["auth_date"])
        if not -60 <= age <= INIT_DATA_AGE:
            raise HTTPException(401, "Срок входа истёк. Закрой Mini App и открой его снова.")
        user = json.loads(values["user"])
        if type(user["id"]) is not int or not 0 < user["id"] < 2**52:
            raise ValueError
    except (ValueError, KeyError, TypeError) as error:
        raise HTTPException(401, "Telegram не подтвердил вход. Открой Mini App из меню бота.") from error
    return user


def normalize_target(target: str) -> str:
    if not target:
        return ""
    if target.startswith("@"):
        parts = [target[1:]]
    elif re.fullmatch(r"[A-Za-z0-9_]+", target):
        parts = [target]
    else:
        if target.startswith(("t.me/", "telegram.me/")):
            target = "https://" + target
        try:
            url = urlsplit(target)
        except ValueError as error:
            raise HTTPException(422, "Введи @username или ссылку t.me.") from error
        if url.scheme != "https" or url.netloc.lower() not in {"t.me", "telegram.me"}:
            raise HTTPException(422, "Введи @username или ссылку t.me.")
        parts = url.path.strip("/").split("/")
    if (
        len(parts) not in {1, 2}
        or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,31}", parts[0])
        or parts[0].lower() in {"joinchat", "addstickers", "share", "proxy", "socks", "login"}
        or (len(parts) == 2 and not re.fullmatch(r"[A-Za-z0-9_]{1,64}", parts[1]))
    ):
        raise HTTPException(422, "Укажи @username бота или ссылку t.me/бот/приложение.")
    return "https://t.me/" + "/".join(parts)


def reference_from_input(target: str, task: str, *, required: bool = False) -> str:
    if target.strip():
        return target.strip()
    matches = {match[0].lower(): match[0] for match in TELEGRAM_REFERENCE.finditer(task)}
    if len(matches) == 1:
        return next(iter(matches.values()))
    if required:
        raise HTTPException(422, "Укажи одного бота или одну ссылку на Mini App в поле «Референс».")
    return ""


@asynccontextmanager
async def telegram_account(settings: TelegramSessionSettings | None, owner_id: int):
    if settings is None:
        raise HTTPException(409, "Добавь TELEGRAM_API_ID, TELEGRAM_API_HASH и SESSION_STRING в Bothost.")
    try:
        stored = StringSession(settings.session_string)
    except (ValueError, TypeError, struct.error) as error:
        raise HTTPException(422, "Проверь SESSION_STRING. Нужна строка сессии Telethon.") from error
    if stored.auth_key is None:
        raise HTTPException(422, "SESSION_STRING не содержит авторизованной сессии Telegram.")
    client = TelegramClient(
        stored, settings.api_id, settings.api_hash, timeout=7, connection_retries=0,
        request_retries=1, flood_sleep_threshold=0, receive_updates=False,
    )
    try:
        async with asyncio.timeout(25):
            await client.connect()
            account = await client.get_me()
            if account is None:
                raise HTTPException(422, "Сессия Telegram истекла. Создай новую строку сессии.")
            if account.bot or account.id != owner_id:
                raise HTTPException(403, "SESSION_STRING должна принадлежать аккаунту, открывшему Mini App.")
            yield client
    except errors.FloodWaitError as error:
        raise HTTPException(429, f"Telegram просит подождать {error.seconds} сек. перед повторной проверкой.") from error
    except errors.UnauthorizedError as error:
        raise HTTPException(422, "Telegram отклонил сессию. Проверь её в настройках Bothost.") from error
    except (OSError, TimeoutError) as error:
        raise HTTPException(502, "Не удалось связаться с Telegram через личную сессию.") from error
    except errors.RPCError as error:
        raise HTTPException(502, "Telegram отклонил запрос к профилю или приложению.") from error
    finally:
        await client.disconnect()


async def resolve_bot(client: TelegramClient, username: str) -> types.User:
    try:
        entity = await client.get_entity("@" + username)
    except (ValueError, errors.UsernameInvalidError, errors.UsernameNotOccupiedError) as error:
        raise HTTPException(404, "Telegram не нашёл бота по этому имени.") from error
    if not isinstance(entity, types.User) or not entity.bot:
        raise HTTPException(422, "Эта ссылка ведёт на аккаунт или канал. Укажи Telegram-бота.")
    return entity


async def inspect_mini_app(client: TelegramClient, bot: types.User, target: str) -> dict | None:
    canonical = normalize_target(target)
    parts = urlsplit(canonical).path.strip("/").split("/")
    query = urlsplit(target).query
    try:
        start_values = [value for key, value in parse_qsl(query, keep_blank_values=True, max_num_fields=16) if key == "startapp"]
    except ValueError as error:
        raise HTTPException(422, "Проверь параметры ссылки Mini App.") from error
    start_param = start_values[0] if start_values else ""
    if len(start_values) > 1 or not re.fullmatch(r"[a-zA-Z0-9_-]{0,200}", start_param):
        raise HTTPException(422, "Проверь параметр startapp в ссылке Mini App.")
    suffix = f"?startapp={start_param}" if start_param else "?startapp"
    if len(parts) == 2:
        try:
            info = await client(functions.messages.GetBotAppRequest(
                app=types.InputBotAppShortName(bot_id=utils.get_input_user(bot), short_name=parts[1]),
                hash=0,
            ))
        except errors.BadRequestError as error:
            if error.message in {"BOT_APP_INVALID", "BOT_APP_SHORTNAME_INVALID", "BOT_APP_BOT_INVALID"}:
                raise HTTPException(404, "Telegram не нашёл Mini App с таким именем у этого бота.") from error
            raise
        if not isinstance(info.app, types.BotApp):
            raise HTTPException(404, "Telegram не вернул данные этого Mini App.")
        return {"title": info.app.title[:150], "url": canonical + (suffix if start_values else "")}
    if bot.bot_has_main_app:
        return {"title": "Главный Mini App", "url": canonical + suffix}
    if start_values:
        raise HTTPException(404, "У бота нет главного Mini App. Укажи его полную ссылку, если она есть.")
    return None


async def read_start_replies(client: TelegramClient, bot: types.User) -> list[dict]:
    sent = await client.send_message(bot, "/start")
    replies = []
    previous = None
    for _ in range(6):
        await asyncio.sleep(1)
        recent = await client.get_messages(bot, min_id=sent.id, limit=8)
        replies = [
            item for item in recent
            if isinstance(item, types.Message) and item.id > sent.id and item.sender_id == bot.id and not item.out
        ]
        if replies and replies[0].id == previous:
            break
        if replies:
            previous = replies[0].id
    result = []
    for item in reversed(replies[:5]):
        buttons = []
        for row in getattr(item.reply_markup, "rows", ()):
            for button in row.buttons:
                label = button.text[:100]
                if isinstance(button.type, (types.InlineButtonTypeWebView, types.ButtonTypeSimpleWebView)):
                    label += " (Mini App)"
                buttons.append(label)
        result.append({"text": (item.message or "Сообщение без текста")[:1800], "buttons": buttons[:24]})
    return result


def model_efforts(model: str) -> tuple[str, ...]:
    if re.fullmatch(r"gpt-6\.2-(?:sol|astra)(?:-\d{4}-\d{2}-\d{2})?", model):
        return GPT_62_EFFORTS
    if model.startswith(("gpt-4.", "gpt-4o", "gpt-3.5-")) or model == "gpt-4":
        return ()
    return ALL_EFFORTS


def openai_key(value: str, current: str) -> str:
    key = value.strip() or current
    if not re.fullmatch(r"sk-[A-Za-z0-9_-]{9,497}", key):
        raise HTTPException(422, "Введи действующий API-ключ OpenAI, который начинается с sk-.")
    return key


def openai_error(response: httpx.Response) -> dict:
    try:
        error = response.json().get("error")
        return error if isinstance(error, dict) else {}
    except (ValueError, AttributeError):
        return {}


def needs_chat_endpoint(response: httpx.Response) -> bool:
    if response.status_code not in {400, 404}:
        return False
    error = openai_error(response)
    message = str(error.get("message", "")).lower()
    return (
        ("responses api" in message or "/v1/responses" in message)
        and ("not support" in message or "incompatible" in message or "not compatible" in message)
        and (error.get("param") in {None, "model"})
    )


def parse_project_response(data: dict, chat: bool) -> tuple[dict, str, str]:
    if chat:
        choice = data["choices"][0]
        if choice.get("finish_reason") == "length":
            raise ProjectError("Ответ слишком длинный. Сократи задачу и повтори запуск.")
        message = choice["message"]
        if message.get("refusal") or choice.get("finish_reason") == "content_filter":
            raise ProjectError("OpenAI отклонил эту задачу.")
        content = message["content"]
        reported_effort = ""
    else:
        if data.get("status") == "incomplete":
            reason = (data.get("incomplete_details") or {}).get("reason")
            if reason == "max_output_tokens":
                raise ProjectError("Модель исчерпала лимит токенов. Сократи задачу или снизь уровень размышления.")
            raise ProjectError("OpenAI вернул незавершённый ответ. Попробуй уточнить задачу.")
        if data.get("status") != "completed":
            raise ProjectError("OpenAI не завершил задачу. Попробуй запустить её снова.")
        parts = [
            part
            for item in data["output"] if item.get("type") == "message"
            for part in item["content"]
        ]
        if any(part.get("type") == "refusal" for part in parts):
            raise ProjectError("OpenAI отклонил эту задачу.")
        content = "".join(part["text"] for part in parts if part.get("type") == "output_text")
        reported_effort = (data.get("reasoning") or {}).get("effort") or ""
    if not isinstance(content, str) or not isinstance(data.get("model"), str) or not data["model"]:
        raise ValueError
    content = content.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*\n(.*?)\n```", content, re.IGNORECASE | re.DOTALL)
    result = json.loads(fenced[1] if fenced else content)
    if not isinstance(result, dict):
        raise ValueError
    return result, data["model"], reported_effort


async def generate_project(
    client: httpx.AsyncClient, session: Session, form: ProjectForm, reference_url: str
) -> tuple[dict, str, str]:
    task_input = json.dumps(
        {"task": form.task, "known_behavior": form.notes, "reference_url": reference_url},
        ensure_ascii=False,
    )
    budget = 32000 if session.model.startswith("gpt-6") else 16000
    payload = {
        "model": session.model,
        "input": [
            {"role": "developer", "content": PROJECT_INSTRUCTIONS},
            {"role": "user", "content": task_input},
        ],
        "store": False,
        "max_output_tokens": budget,
    }
    if session.effort:
        payload["reasoning"] = {"effort": session.effort}
    if model_efforts(session.model) == GPT_62_EFFORTS:
        payload["text"] = {"format": {"type": "json_object"}}
    headers = {"Authorization": f"Bearer {session.key}"}
    chat = False
    try:
        async with asyncio.timeout(900):
            response = await client.post(f"{OPENAI_API}/responses", json=payload, headers=headers)
            if needs_chat_endpoint(response):
                chat = True
                legacy = session.model == "gpt-4" or session.model.startswith(("gpt-3.5-", "gpt-4-"))
                chat_payload = {
                    "model": session.model,
                    "messages": [
                        {"role": "system", "content": PROJECT_INSTRUCTIONS},
                        {"role": "user", "content": task_input},
                    ],
                    "store": False,
                    ("max_tokens" if legacy else "max_completion_tokens"): 4096 if legacy else budget,
                }
                if session.effort:
                    chat_payload["reasoning_effort"] = session.effort
                response = await client.post(f"{OPENAI_API}/chat/completions", json=chat_payload, headers=headers)
    except (httpx.HTTPError, TimeoutError) as error:
        raise ProjectError("OpenAI не ответил вовремя. Попробуй ещё раз.") from error
    if response.status_code in {401, 403}:
        raise ProjectError("Проверь API-ключ OpenAI и разрешения проекта на вызов выбранной модели.")
    if response.status_code in {402, 429}:
        raise ProjectError("Проверь баланс, квоту и лимиты запросов OpenAI.")
    if response.status_code in {400, 404, 422}:
        error = openai_error(response)
        parameter = str(error.get("param", ""))
        message = str(error.get("message", "")).lower()
        if session.effort and ("reasoning" in parameter or "reasoning_effort" in message or "reasoning effort" in message):
            raise ProjectError(
                f"OpenAI отклонил уровень размышления «{session.effort}» для модели {session.model}. "
                "Выбери другой уровень или «По умолчанию»."
            )
        raise ProjectError(
            f"Модель {session.model} недоступна с этим ключом или не поддерживает генерацию текста. "
            "Проверь модель и разрешения проекта OpenAI."
        )
    if response.status_code != 200:
        raise ProjectError("OpenAI вернул ошибку. Попробуй ещё раз.")
    try:
        return parse_project_response(response.json(), chat)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
        raise ProjectError("OpenAI вернул неполные данные проекта. Попробуй ещё раз или уточни задачу.") from error


def pack_project(result: dict) -> tuple[str, list[str], bytes | None]:
    summary = result.get("summary")
    files = result.get("files")
    broken = "ИИ вернул неполный проект. Попробуй ещё раз или уточни задачу."
    if not isinstance(summary, str) or not summary.strip() or not isinstance(files, list):
        raise ProjectError(broken)
    if not files:
        return summary.strip()[:2500], [], None
    if len(files) > 18:
        raise ProjectError("В проекте слишком много файлов. Сократи задачу и повтори запуск.")

    entries: dict[str, bytes] = {}
    canonical: set[str] = set()
    for item in files:
        if not isinstance(item, dict):
            raise ProjectError(broken)
        name, content = item.get("path"), item.get("content")
        if not isinstance(name, str) or not isinstance(content, str) or not 1 <= len(name) <= 150:
            raise ProjectError(broken)
        parts = name.split("/")
        if any(
            not re.fullmatch(r"[A-Za-z0-9_.-]+", part)
            or part in {".", ".."}
            or part.endswith(".")
            or part.casefold() in {".git", ".env"}
            or re.fullmatch(r"(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])", part.split(".")[0])
            for part in parts
        ):
            raise ProjectError("ИИ вернул недопустимое имя файла. Запусти генерацию ещё раз.")
        folded = name.casefold()
        if any(folded == old or folded.startswith(old + "/") or old.startswith(folded + "/") for old in canonical):
            raise ProjectError("ИИ вернул конфликтующие имена файлов. Запусти генерацию ещё раз.")
        canonical.add(folded)
        try:
            entries[name] = content.encode()
        except UnicodeError as error:
            raise ProjectError(broken) from error
    if "README.md" not in entries or not entries["README.md"].strip():
        raise ProjectError("В проекте нет инструкции по запуску. Запусти генерацию ещё раз.")
    if sum(map(len, entries.values())) > 1024 * 1024:
        raise ProjectError("Проект превышает лимит в 1 МБ исходного текста. Сократи задачу.")

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, content in entries.items():
            archive.writestr(path, content)
    return summary.strip()[:2500], list(entries), output.getvalue()


async def run_job(client: httpx.AsyncClient, session: Session, job: Job, form: ProjectForm, target: str) -> None:
    try:
        result, job.actual_model, job.reported_effort = await generate_project(client, session, form, target)
        job.summary, job.paths, job.archive = pack_project(result)
        if job.archive:
            job.download_token = secrets.token_urlsafe(32)
            job.download_until = time.monotonic() + DOWNLOAD_AGE
        job.stage = "done"
    except ProjectError as error:
        job.summary = str(error)
        job.stage = "error"
    except Exception as error:
        logger.error("Ошибка генерации: %s", type(error).__name__)
        job.summary = "Не удалось собрать проект. Попробуй запустить задачу снова."
        job.stage = "error"


def create_app(settings: Settings | None = None) -> FastAPI:
    sessions: dict[str, Session] = {}
    telegram_lock = asyncio.Lock()
    last_start = -float("inf")

    def purge() -> None:
        now = time.monotonic()
        for token, session in list(sessions.items()):
            if session.expires <= now:
                if session.task is not None:
                    session.task.cancel()
                sessions.pop(token)
            elif session.job and session.job.archive and session.job.download_until <= now:
                session.job.archive = None
                session.job.download_token = ""

    async def cleanup() -> None:
        while True:
            await asyncio.sleep(60)
            purge()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings or Settings.from_env()
        app.state.owner = OwnerAccess(app.state.settings)
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(connect=8, read=900, write=10, pool=8),
            follow_redirects=False,
            trust_env=False,
        ) as client:
            app.state.http = client
            background = [asyncio.create_task(cleanup())]
            if app.state.settings.auto_menu:
                background.append(asyncio.create_task(register_hosted_menu(client, app.state.settings)))
            try:
                yield
            finally:
                tasks = [*background, *(session.task for session in sessions.values() if session.task)]
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                sessions.clear()

    app = FastAPI(title="Сборка", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def response_headers(request: Request, call_next):
        if request.method in {"POST", "PUT"}:
            size = request.headers.get("content-length")
            if size and (not size.isdecimal() or len(size) > 7 or int(size) > 256 * 1024):
                return JSONResponse({"detail": "Запрос слишком большой."}, status_code=413)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self' https://telegram.org; style-src 'self'; "
            "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'self'; "
            "frame-ancestors https://web.telegram.org https://*.telegram.org"
        )
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_input(request: Request, error: RequestValidationError):
        return JSONResponse({"detail": "Проверь заполнение и длину полей."}, status_code=422)

    async def authenticated(authorization: str = Header(default="")) -> Session:
        purge()
        if authorization.startswith("Bearer "):
            session = sessions.get(authorization[7:])
            if session:
                return session
        raise HTTPException(401, "Сессия истекла. Подтверди свой аккаунт снова.")

    @app.get("/", response_class=HTMLResponse)
    async def home():
        return FileResponse(PUBLIC_DIR / "index.html", media_type="text/html")

    @app.get("/app.js")
    async def script():
        return FileResponse(PUBLIC_DIR / "app.js", media_type="application/javascript")

    @app.get("/style.css")
    async def style():
        return FileResponse(PUBLIC_DIR / "style.css", media_type="text/css")

    @app.get("/healthz")
    async def health():
        return {"ok": True}

    @app.post("/api/login")
    async def login(form: LoginForm, request: Request):
        user = verify_telegram(form.init_data, request.app.state.settings)
        request.app.state.owner.authorize(user["id"], form.setup_code.strip())
        purge()
        if len(sessions) >= MAX_SESSIONS:
            oldest = next((token for token, s in sessions.items() if not s.task or s.task.done()), None)
            if oldest is None:
                raise HTTPException(429, "Подожди завершения текущих задач.")
            sessions.pop(oldest)
        token = secrets.token_urlsafe(32)
        sessions[token] = Session(expires=time.monotonic() + SESSION_AGE, owner_id=user["id"])
        name = " ".join(str(user.get(part) or "") for part in ("first_name", "last_name")).strip()
        return {
            "token": token,
            "account": name[:150] or "Telegram",
            "efforts": ALL_EFFORTS,
            "telegram_session_configured": request.app.state.settings.telegram_session is not None,
        }

    @app.post("/api/telegram/reference")
    async def inspect_reference(form: TelegramReferenceForm, request: Request, session: Session = Depends(authenticated)):
        target = reference_from_input(form.target, form.task, required=True)
        canonical = normalize_target(target)
        username = urlsplit(canonical).path.strip("/").split("/")[0]
        settings = request.app.state.settings
        if telegram_lock.locked():
            raise HTTPException(409, "Дождись завершения текущей проверки Telegram.")
        async with telegram_lock, telegram_account(settings.telegram_session, session.owner_id) as client:
            bot = await resolve_bot(client, username)
            if str(bot.id) == settings.bot_token.split(":", 1)[0]:
                raise HTTPException(422, "Выбери другого бота как референс.")
            mini_app = await inspect_mini_app(client, bot, target)
            full = await client(functions.users.GetFullUserRequest(id=utils.get_input_user(bot)))
        username = bot.username or username
        reference = BotReference(secrets.token_urlsafe(16), bot.id, username, time.monotonic() + REFERENCE_AGE)
        session.reference = reference
        bot_info = full.full_user.bot_info
        return {
            "id": reference.id,
            "username": username,
            "name": (bot.first_name or username)[:150],
            "about": (full.full_user.about or "")[:1000],
            "commands": [command.command[:32] for command in (bot_info.commands or [])[:20]] if bot_info else [],
            "chat_url": f"https://t.me/{username}",
            "mini_app": mini_app,
        }

    @app.post("/api/telegram/reference/start")
    async def start_reference(form: TelegramStartForm, request: Request, session: Session = Depends(authenticated)):
        nonlocal last_start
        reference = session.reference
        if reference is None or reference.id != form.reference_id or reference.expires <= time.monotonic():
            raise HTTPException(409, "Проверь бота снова перед отправкой /start.")
        if reference.start_used:
            raise HTTPException(409, "Для этой проверки /start уже отправлялся.")
        if telegram_lock.locked() or time.monotonic() - last_start < 10:
            raise HTTPException(409, "Подожди несколько секунд перед новой командой.")
        settings = request.app.state.settings
        async with telegram_lock, telegram_account(settings.telegram_session, session.owner_id) as client:
            bot = await resolve_bot(client, reference.username)
            if bot.id != reference.bot_id:
                raise HTTPException(409, "Имя бота изменилось. Проверь ссылку снова.")
            reference.start_used = True
            last_start = time.monotonic()
            return {"replies": await read_start_replies(client, bot)}

    @app.post("/api/openai/models")
    async def list_openai_models(
        form: OpenAIKeyForm, request: Request, session: Session = Depends(authenticated)
    ):
        key = openai_key(form.key, session.key)
        client = request.app.state.http
        try:
            response = await client.get(
                f"{OPENAI_API}/models", headers={"Authorization": f"Bearer {key}"}, timeout=18
            )
        except httpx.HTTPError as error:
            raise HTTPException(502, "Не удалось получить список моделей OpenAI. Попробуй ещё раз.") from error
        if response.status_code == 401:
            raise HTTPException(422, "OpenAI отклонил API-ключ. Проверь его и попробуй снова.")
        if response.status_code == 403:
            raise HTTPException(403, "Этот ключ не может читать список моделей. Введи точный ID модели вручную.")
        if response.status_code != 200:
            raise HTTPException(502, "OpenAI не вернул список моделей. Попробуй ещё раз.")
        try:
            ids = {
                item["id"] for item in response.json()["data"]
                if isinstance(item.get("id"), str) and MODEL_ID.fullmatch(item["id"])
            }
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise HTTPException(502, "OpenAI вернул неполные данные моделей.") from error
        ordered = sorted(ids, key=lambda model: (model != PREFERRED_MODEL, not model.startswith(("gpt-", "o")), model))
        return {"models": [{"id": model, "efforts": model_efforts(model)} for model in ordered]}

    @app.put("/api/openai/settings")
    async def configure_openai(form: OpenAISettingsForm, session: Session = Depends(authenticated)):
        if session.task and not session.task.done():
            raise HTTPException(409, "Дождись завершения текущей задачи.")
        key = openai_key(form.key, session.key)
        model = form.model.strip()
        if not MODEL_ID.fullmatch(model):
            raise HTTPException(422, "Введи точный ID модели OpenAI.")
        if form.effort and form.effort not in model_efforts(model):
            raise HTTPException(422, "Для этой модели выбери поддерживаемый уровень или «По умолчанию».")
        session.model, session.effort, session.key = model, form.effort, key
        return {"model": model, "effort": form.effort}

    @app.post("/api/projects", status_code=202)
    async def create_project(form: ProjectForm, request: Request, session: Session = Depends(authenticated)):
        if not session.key or not session.model:
            raise HTTPException(409, "Сначала укажи API-ключ OpenAI и выбери модель.")
        if session.task and not session.task.done():
            raise HTTPException(409, "Предыдущая задача ещё выполняется.")
        if len(form.task.strip()) < 4:
            raise HTTPException(422, "Опиши, что должно делать приложение.")
        target = normalize_target(reference_from_input(form.target, form.task))
        job = Job(
            id=secrets.token_urlsafe(16), requested_model=session.model, requested_effort=session.effort
        )
        session.job = job
        session.task = asyncio.create_task(run_job(request.app.state.http, session, job, form, target))
        return {"id": job.id}

    @app.get("/api/projects/{job_id}")
    async def project_status(job_id: str, request: Request, session: Session = Depends(authenticated)):
        job = session.job
        if not job or job.id != job_id:
            raise HTTPException(404, "Проект не найден.")
        public_url = request.app.state.settings.public_url
        download = f"{public_url}/download/{job.download_token}/project.zip" if job.archive else ""
        return {
            "stage": job.stage,
            "summary": job.summary,
            "files": job.paths,
            "download": download,
            "requested_model": job.requested_model,
            "requested_effort": job.requested_effort,
            "actual_model": job.actual_model,
            "reported_effort": job.reported_effort,
        }

    @app.api_route("/download/{token}/project.zip", methods=["GET", "HEAD"])
    async def download(token: str, request: Request):
        purge()
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            raise HTTPException(404, "Ссылка на скачивание истекла.")
        for session in sessions.values():
            job = session.job
            if job and job.archive and hmac.compare_digest(token, job.download_token):
                return Response(
                    job.archive if request.method == "GET" else b"",
                    media_type="application/zip",
                    headers={
                        "Content-Disposition": 'attachment; filename="project.zip"',
                        "Content-Length": str(len(job.archive)),
                        "Access-Control-Allow-Origin": "https://web.telegram.org",
                        "Cross-Origin-Resource-Policy": "cross-origin",
                    },
                )
        raise HTTPException(404, "Ссылка на скачивание истекла.")

    @app.post("/api/logout", status_code=204)
    async def logout(authorization: str = Header(default=""), session: Session = Depends(authenticated)):
        sessions.pop(authorization[7:], None)
        if session.task:
            session.task.cancel()
        return Response(status_code=204)

    return app


async def set_telegram_menu(client: httpx.AsyncClient, settings: Settings) -> None:
    try:
        response = await client.post(
            f"https://api.telegram.org/bot{settings.bot_token}/setChatMenuButton",
            json={"menu_button": {
                "type": "web_app", "text": "Открыть",
                "web_app": {"url": settings.public_url + "/"},
            }},
            timeout=15,
        )
        if response.status_code != 200:
            raise RuntimeError(f"Telegram не установил кнопку меню (HTTP {response.status_code}).")
        if not response.json().get("ok"):
            raise RuntimeError("Telegram отклонил настройку кнопки меню.")
    except (httpx.HTTPError, ValueError, AttributeError) as error:
        raise RuntimeError(f"Не удалось связаться с Telegram ({type(error).__name__}).") from None
    print("Кнопка «Открыть» добавлена в меню бота.")


async def register_hosted_menu(client: httpx.AsyncClient, settings: Settings) -> None:
    for delay in (0, 3, 10):
        if delay:
            await asyncio.sleep(delay)
        try:
            await set_telegram_menu(client, settings)
        except RuntimeError as error:
            logger.warning("%s", error)
        else:
            return


async def setup_menu(settings: Settings) -> None:
    async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client:
        try:
            await set_telegram_menu(client, settings)
        except RuntimeError as error:
            raise SystemExit(str(error)) from None


async def create_telegram_user_session() -> None:
    if not sys.stdin.isatty() or os.getenv("BOT_ID") or os.getenv("DOMAIN"):
        raise SystemExit("Выполни эту команду в личном терминале на своём устройстве.")
    try:
        api_id, api_hash = read_telegram_api_credentials()
    except ValueError as error:
        raise SystemExit(str(error)) from None
    async with TelegramClient(StringSession(), api_id, api_hash) as client:
        account = await client.get_me()
        if account is None or account.bot:
            raise SystemExit("Для этой функции войди в свой пользовательский аккаунт Telegram.")
        print("SESSION_STRING для закрытой переменной Bothost:")
        print(client.session.save())


def main() -> None:
    parser = argparse.ArgumentParser(description="Сборка · Telegram Mini App")
    parser.add_argument("--setup-menu", action="store_true", help="Установить кнопку Mini App в меню бота")
    parser.add_argument(
        "--create-telegram-session", action="store_true",
        help="Войти в свой Telegram и получить StringSession в личном терминале",
    )
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=os.getenv("PORT", "3000"))
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("PORT должен быть числом от 1 до 65535.")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if args.create_telegram_session:
        asyncio.run(create_telegram_user_session())
        return
    try:
        settings = Settings.from_env()
    except ValueError as error:
        parser.error(str(error))
    if args.setup_menu:
        asyncio.run(setup_menu(settings))
    else:
        uvicorn.run(create_app(settings), host=args.host, port=args.port, access_log=False)


if __name__ == "__main__":
    main()
