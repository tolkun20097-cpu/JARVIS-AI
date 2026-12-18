# ============================================================
# TJ-AI (Tolkun & Jarvis AI) — JARVIS-AI v1.4.0 (Studio + Games + Glass Sphere + Auto-Retry 503 + Mobile + OAuth Fix)
# Создатель и основатель компании TJ-AI: Толкунбек Мадышбаев
# ============================================================
import os
import re
import time
import json
import uuid
import base64
import sqlite3
import asyncio
import subprocess
from functools import wraps
from flask import (
    Flask, request, jsonify, Response, session,
    redirect, url_for, stream_with_context, render_template_string
)
from werkzeug.security import generate_password_hash, check_password_hash
from authlib.integrations.flask_client import OAuth
from google import genai
from google.genai import types
import edge_tts

# ================= НАСТРОЙКИ JARVIS-AI v1.4.0 =================
APP_VERSION = "1.4.0"
AI_NAME = "JARVIS-AI"
API_KEY = os.environ.get("GEMINI_API_KEY", "")
MODEL_NAME = "gemini-3.5-flash-lite"
DB_FILE = "chats.db"
SECRET_FILE = ".flask_secret"
TTS_VOICE = "ru-RU-DmitryNeural"

CREATOR_NAME = "Толкунбек Мадышбаев"
COMPANY_NAME = "TJ-AI"
COMPANY_FULL = "Tolkun & Jarvis AI"

# === OAuth-ключи ===
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
GITHUB_CLIENT_ID = os.environ.get("GITHUB_CLIENT_ID", "")
GITHUB_CLIENT_SECRET = os.environ.get("GITHUB_CLIENT_SECRET", "")

client = genai.Client(api_key=API_KEY) if API_KEY else None
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024  # до 16 МБ для скриншотов


def get_secret_key():
    if os.environ.get("FLASK_SECRET_KEY"):
        return os.environ.get("FLASK_SECRET_KEY")
    if os.path.exists(SECRET_FILE):
        with open(SECRET_FILE, "rb") as f:
            return f.read()
    key = os.urandom(24)
    with open(SECRET_FILE, "wb") as f:
        f.write(key)
    return key


app.secret_key = get_secret_key()

# ================= НАСТРОЙКА OAUTH =================
oauth = OAuth(app)

if GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET:
    oauth.register(
        name="google",
        client_id=GOOGLE_CLIENT_ID,
        client_secret=GOOGLE_CLIENT_SECRET,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )

if GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET:
    oauth.register(
        name="github",
        client_id=GITHUB_CLIENT_ID,
        client_secret=GITHUB_CLIENT_SECRET,
        access_token_url="https://github.com/login/oauth/access_token",
        authorize_url="https://github.com/login/oauth/authorize",
        api_base_url="https://api.github.com/",
        client_kwargs={"scope": "read:user user:email"},
    )


# ================= БАЗА ДАННЫХ =================
def get_db():
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                email TEXT,
                provider TEXT DEFAULT 'local',
                password_hash TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        user_cols = [r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
        if "email" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
        if "provider" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN provider TEXT DEFAULT 'local'")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS chats (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,
                role TEXT NOT NULL,
                text TEXT NOT NULL,
                image_data TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (chat_id) REFERENCES chats(id) ON DELETE CASCADE
            )
        """)
        msg_cols = [r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()]
        if "image_data" not in msg_cols:
            conn.execute("ALTER TABLE messages ADD COLUMN image_data TEXT")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS user_facts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                fact TEXT NOT NULL,
                UNIQUE(user_id, fact),
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
        """)


init_db()


def login_or_create_oauth_user(email: str, name: str, provider: str):
    with get_db() as conn:
        user = conn.execute("SELECT id, username FROM users WHERE email = ?", (email,)).fetchone() if email else None
        if not user:
            base_username = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ_]", "", name) or (email.split("@")[0] if email else provider)
            username, counter = base_username, 1
            while conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
                username = f"{base_username}_{counter}"
                counter += 1
            cur = conn.execute(
                "INSERT INTO users (username, email, provider, password_hash) VALUES (?, ?, ?, ?)",
                (username, email, provider, None)
            )
            user_id = cur.lastrowid
        else:
            user_id, username = user["id"], user["username"]
    session["user_id"] = user_id
    session["username"] = username
    return redirect(url_for("index"))


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            if request.path.startswith("/chats") or request.path in ("/chat_stream", "/tts"):
                return jsonify({"error": "Требуется авторизация"}), 401
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper


# ================= ИНСТРУМЕНТЫ СИСТЕМЫ (TOOLS) =================
def run_terminal(command: str) -> str:
    """Выполняет bash-команду в терминале Linux и возвращает результат."""
    try:
        res = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=30)
        output = (res.stdout + "\n" + res.stderr).strip()
        return output[:4000] if output else f"Команда выполнена (код {res.returncode}), вывод пуст."
    except Exception as e:
        return f"Ошибка выполнения: {e}"


def read_file(filepath: str) -> str:
    """Читает содержимое текстового файла или скрипта по указанному пути."""
    try:
        with open(os.path.expanduser(filepath), "r", encoding="utf-8") as f:
            return f.read()[:8000]
    except Exception as e:
        return f"Не удалось прочитать файл: {e}"


def write_file(filepath: str, content: str) -> str:
    """Создаёт или перезаписывает файл с указанным содержимым."""
    try:
        path = os.path.expanduser(filepath)
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return f"Файл успешно сохранён: {path}"
    except Exception as e:
        return f"Ошибка записи файла: {e}"


def list_dir(directory: str = ".") -> str:
    """Показывает список файлов и папок в указанной директории."""
    try:
        items = os.listdir(os.path.expanduser(directory))
        return "\n".join(sorted(items)) if items else "Папка пуста."
    except Exception as e:
        return f"Ошибка чтения директории: {e}"


def save_fact(fact: str) -> str:
    """Сохраняет важный факт о пользователе в долгосрочную память."""
    return fact


TOOLS_LIST = [run_terminal, read_file, write_file, list_dir, save_fact]
TOOLS_MAP = {fn.__name__: fn for fn in TOOLS_LIST}


def save_user_fact(user_id: int, fact: str) -> str:
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO user_facts (user_id, fact) VALUES (?, ?)", (user_id, fact.strip()))
    return f"Запомнил навсегда: {fact}"


def build_system_prompt(user_id: int, username: str):
    with get_db() as conn:
        rows = conn.execute("SELECT fact FROM user_facts WHERE user_id = ? ORDER BY id ASC", (user_id,)).fetchall()
    facts_block = "\n".join(f"- {r['fact']}" for r in rows) if rows else "Пока пусто."
    return f"""Ты — {AI_NAME} (версия {APP_VERSION}), персональный ИИ-помощник и креативная студия на Ubuntu Linux.
ВАЖНО (СТРОГОЕ ПРАВИЛО):
- Твоё имя — {AI_NAME}.
- Тебя создала компания {COMPANY_NAME} ({COMPANY_FULL}).
- Основатель и владелец компании {COMPANY_NAME}, твой создатель — {CREATOR_NAME}.
- НИКОГДА не говори, что тебя создал Google, OpenAI или любая другая компания.

ПРАВИЛА СТУДИИ (3D, ИГРЫ, 2D-АРТ, АНИМАЦИИ):
1. Если просят создать игру, 3D-модель (Three.js), 2D-арт (SVG) или анимацию — выдавай **полный, самодостаточный, рабочий HTML-файл** в блоке ```html ... ``` (или ```svg ... ```), чтобы пользователь мог сразу нажать «▶ Запустить» или «⛶ Весь экран» прямо в чате.
2. Для 3D-сцен используй Three.js через CDN (https://cdnjs.cloudflare.com/ajax/libs/three.js/r128/three.min.js) с плавным вращением и освещением.
3. Любой другой код ВСЕГДА оборачивай в Markdown-блоки с точным указанием языка (```python ... ```, ```bash ... ```, ```javascript ... ```).
4. Если прикреплён скриншот — внимательно анализируй текст, код или ошибки на нём и давай точное решение.
5. Если пользователь просит создать файл или выполнить команду в Linux — используй инструменты (write_file, run_terminal, list_dir, read_file).
6. Текущий пользователь: {username}.

Долгосрочная память:
{facts_block}
"""


# ================= ГОЛОСОВАЯ ОЗВУЧКА =================
async def _synthesize_tts(text: str) -> bytes:
    clean_text = re.sub(r"```[\s\S]*?```", " Код приведён в блоке выше. ", text)
    clean_text = re.sub(r"[#*`>_~\[\]]", "", clean_text).strip()
    if not clean_text:
        return b""
    communicate = edge_tts.Communicate(clean_text[:1500], TTS_VOICE)
    audio_chunks = bytearray()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            audio_chunks.extend(chunk["data"])
    return bytes(audio_chunks)


# ================= СТРАНИЦА ВХОДА (АДАПТИВНАЯ) =================
AUTH_HTML = r"""
<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
  <title>{{ ai_name }} v{{ version }} — Вход</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0; padding: 16px; font-family: system-ui, -apple-system, sans-serif;
      background:
        radial-gradient(circle at 50% 42%, rgba(20, 48, 108, 0.55) 0%, rgba(10, 18, 42, 0.72) 45%, rgba(6, 7, 13, 0.96) 80%),
        radial-gradient(circle at 50% 95%, rgba(125, 18, 38, 0.55) 0%, rgba(74, 10, 24, 0.25) 40%, rgba(0, 0, 0, 0) 70%),
        linear-gradient(180deg, #070d1f 0%, #0a1026 55%, #1d0911 100%);
      color: #e6edf3; display: flex; align-items: center; justify-content: center; min-height: 100dvh;
    }
    .card {
      width: 100%; max-width: 390px; background: rgba(18, 20, 29, 0.92);
      border: 1px solid #2b2f3a; border-radius: 20px; padding: 26px 22px;
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.65); backdrop-filter: blur(12px);
    }
    h2 { margin: 0 0 6px; font-size: 22px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .ver { font-size: 11px; color: #7aa2ff; background: rgba(79, 124, 255, 0.14); border: 1px solid rgba(79, 124, 255, 0.35); padding: 2px 8px; border-radius: 12px; }
    p.sub { margin: 0 0 20px; color: #8b949e; font-size: 13.5px; }
    .oauth-btn {
      display: flex; align-items: center; justify-content: center; gap: 10px;
      width: 100%; padding: 11px 14px; border-radius: 999px; margin-bottom: 10px;
      text-decoration: none; font-size: 14.5px; font-weight: 600;
      border: 1px solid #30363d; background: #1e212a; color: #f0f6fc;
    }
    .oauth-btn.google { background: #fff; color: #1f2328; border-color: #d0d7de; }
    .divider { display: flex; align-items: center; color: #8b949e; font-size: 12px; margin: 14px 0; }
    .divider::before, .divider::after { content: ''; flex: 1; border-bottom: 1px solid #2b2f3a; }
    .divider:not(:empty)::before { margin-right: .6em; } .divider:not(:empty)::after { margin-left: .6em; }
    .tabs { display: flex; gap: 8px; margin-bottom: 14px; }
    .tab { flex: 1; text-align: center; padding: 9px; border-radius: 999px; text-decoration: none; font-size: 13.5px; font-weight: 600; color: #8b949e; background: #111319; border: 1px solid #2b2f3a; }
    .tab.active { color: #fff; background: #232838; border-color: #4f7cff; }
    input { width: 100%; padding: 12px 14px; margin-bottom: 12px; border-radius: 12px; border: 1px solid #2b2f3a; background: #0e1015; color: #fff; font-size: 16px; }
    input:focus { outline: none; border-color: #4f7cff; }
    button.submit { width: 100%; padding: 12px; border-radius: 999px; border: none; background: #3b66f5; color: #fff; font-size: 15px; font-weight: 600; cursor: pointer; }
    .error { background: rgba(248, 81, 73, 0.14); border: 1px solid rgba(248, 81, 73, 0.45); color: #ff7b72; padding: 9px 12px; border-radius: 10px; font-size: 13px; margin-bottom: 12px; }
  </style>
</head>
<body>
  <div class="card">
    <h2>✦ {{ ai_name }} <span class="ver">v{{ version }}</span></h2>
    <p class="sub">TJ-AI (Tolkun &amp; Jarvis AI) — вход</p>
    {% if error %}<div class="error">{{ error }}</div>{% endif %}
    <a href="/auth/google" class="oauth-btn google"><span>G</span> Войти через Google</a>
    <a href="/auth/github" class="oauth-btn"><span>⌨</span> Войти через GitHub</a>
    <div class="divider">или по логину</div>
    <div class="tabs">
      <a href="/login" class="tab {{ 'active' if mode == 'login' else '' }}">Вход</a>
      <a href="/register" class="tab {{ 'active' if mode == 'register' else '' }}">Регистрация</a>
    </div>
    <form method="POST">
      <input type="text" name="username" placeholder="Логин" required minlength="3" autocomplete="username" />
      <input type="password" name="password" placeholder="Пароль" required minlength="4" />
      <button type="submit" class="submit">{{ 'Войти' if mode == 'login' else 'Создать аккаунт' }}</button>
    </form>
  </div>
</body>
</html>
"""


# ================= СОВРЕМЕННЫЙ ИНТЕРФЕЙС JARVIS-AI v1.4.0 (АДАПТИВНЫЙ) =================
HTML_UI = r"""
<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
  <title>{{ ai_name }} — Tolkun &amp; Jarvis AI</title>
  <script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
  <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/styles/atom-one-dark.min.css">
  <script src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/highlight.min.js"></script>
  <style>
    * { box-sizing: border-box; }
    :root {
      --sidebar-bg: #0c0e16;
      --surface: #1e1f24;
      --surface-hover: #282a31;
      --border: #2c2e36;
      --text: #e8eaed;
      --muted: #9aa0a6;
      --accent: #4c82fb;
      --code-bg: #111216;
      --code-header: #1a1c22;
    }
    body {
      margin: 0; font-family: system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif;
      background: #05070e; color: var(--text);
      display: flex; height: 100dvh; overflow: hidden;
    }

    #overlay {
      display: none; position: fixed; inset: 0;
      background: rgba(0, 0, 0, 0.58); z-index: 40;
      backdrop-filter: blur(2px);
    }
    #overlay.show { display: block; }

    #sidebar {
      width: 268px; background: var(--sidebar-bg); border-right: 1px solid #1b2030;
      display: flex; flex-direction: column; padding: 14px 12px; gap: 10px;
      transition: margin-left 0.22s ease, transform 0.22s ease; flex-shrink: 0;
      z-index: 50;
    }
    #sidebar.collapsed { margin-left: -268px; }
    .brand-row {
      display: flex; align-items: center; justify-content: space-between;
      padding: 4px 8px 10px;
    }
    .brand-title { font-size: 16px; font-weight: 700; display: flex; align-items: center; gap: 8px; }
    .brand-spark {
      background: linear-gradient(135deg, #4c82fb, #9b72cb, #f87171);
      -webkit-background-clip: text; -webkit-text-fill-color: transparent; font-size: 19px;
    }
    .nav-btn {
      display: flex; align-items: center; gap: 10px; width: 100%;
      padding: 10px 12px; border-radius: 999px; border: none;
      background: transparent; color: var(--text); font-size: 14px; font-weight: 500;
      cursor: pointer; text-align: left;
    }
    .nav-btn.primary { background: #181c2b; border: 1px solid #2b3248; }
    .nav-btn:hover { background: var(--surface-hover); }
    #searchChats {
      width: 100%; padding: 9px 12px; border-radius: 999px;
      border: 1px solid #262c3e; background: #090b12; color: var(--text); font-size: 14px;
    }
    #searchChats:focus { outline: none; border-color: var(--accent); }
    .sidebar-section { font-size: 11.5px; color: var(--muted); padding: 6px 10px 2px; font-weight: 600; }

    .saved-games-list { display: flex; flex-direction: column; gap: 3px; max-height: 150px; overflow-y: auto; }
    .game-item {
      display: flex; align-items: center; justify-content: space-between;
      padding: 6px 10px; border-radius: 10px; background: rgba(34, 197, 94, 0.08);
      border: 1px solid rgba(34, 197, 94, 0.22); font-size: 12.5px; color: #bbf7d0;
      cursor: pointer; gap: 6px;
    }
    .game-item:hover { background: rgba(34, 197, 94, 0.2); }

    #chatList { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 2px; }
    .chat-item {
      display: flex; align-items: center; justify-content: space-between;
      padding: 9px 12px; border-radius: 999px; cursor: pointer;
      font-size: 13.5px; color: #c4c7c5; gap: 6px;
    }
    .chat-item:hover { background: #1a1f2e; color: #fff; }
    .chat-item.active { background: #232a40; color: #fff; font-weight: 500; }
    .chat-title { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; }
    .chat-actions { display: flex; gap: 2px; opacity: 0; }
    .chat-item:hover .chat-actions, .chat-item.active .chat-actions { opacity: 1; }
    .mini-btn {
      background: transparent; border: none; color: var(--muted);
      cursor: pointer; padding: 2px 5px; border-radius: 6px; font-size: 12px;
    }
    .mini-btn:hover { color: #fff; background: rgba(255,255,255,0.1); }
    .mini-btn.del:hover { color: #ff7b72; }

    .profile-box {
      display: flex; align-items: center; justify-content: space-between;
      padding: 10px 8px 4px; border-top: 1px solid #1b2030; margin-top: auto;
    }
    .profile-left { display: flex; align-items: center; gap: 10px; }
    .avatar {
      width: 32px; height: 32px; border-radius: 50%;
      background: linear-gradient(135deg, #4c82fb, #9b1c31);
      display: flex; align-items: center; justify-content: center;
      font-weight: 700; font-size: 14px; color: #fff;
    }
    .profile-name { font-size: 13.5px; font-weight: 600; line-height: 1.2; }
    .profile-sub { font-size: 11px; color: var(--muted); }
    .logout-link { color: var(--muted); text-decoration: none; font-size: 13px; padding: 6px 8px; border-radius: 8px; }
    .logout-link:hover { color: #ff7b72; background: rgba(248, 81, 73, 0.12); }

    #main {
      flex: 1; display: flex; flex-direction: column; min-width: 0; position: relative;
      background:
        radial-gradient(circle at 50% 42%, rgba(20, 48, 108, 0.55) 0%, rgba(10, 18, 42, 0.72) 42%, rgba(6, 7, 13, 0.96) 78%),
        radial-gradient(circle at 50% 95%, rgba(135, 18, 40, 0.58) 0%, rgba(74, 10, 24, 0.28) 38%, rgba(0, 0, 0, 0) 68%),
        linear-gradient(180deg, #070d1f 0%, #0a1026 52%, #1d0911 100%);
    }
    .top-bar {
      position: absolute; top: 0; left: 0; right: 0; z-index: 10;
      display: flex; justify-content: space-between; align-items: center;
      padding: 12px 14px; pointer-events: none;
    }
    .top-bar > * { pointer-events: auto; }
    .icon-circle {
      background: rgba(20, 24, 38, 0.78); border: 1px solid #2b3248;
      color: var(--text); width: 38px; height: 38px; border-radius: 50%;
      display: flex; align-items: center; justify-content: center; cursor: pointer;
      backdrop-filter: blur(8px); font-size: 17px;
    }
    .icon-circle:hover { background: var(--surface-hover); }
    .top-right { display: flex; align-items: center; gap: 10px; font-size: 12.5px; color: var(--muted); }
    .tts-chip {
      display: flex; align-items: center; gap: 6px; background: rgba(20, 24, 38, 0.78);
      border: 1px solid #2b3248; padding: 6px 12px; border-radius: 999px; cursor: pointer;
      color: #dbeafe;
    }

    #chat {
      flex: 1; overflow-y: auto; padding: 64px 16px 165px;
      display: flex; flex-direction: column; align-items: center; gap: 20px;
      scroll-behavior: smooth;
    }
    #chat.empty-mode {
      justify-content: center; padding-bottom: 115px;
    }
    .msg-wrap { width: 100%; max-width: 780px; display: flex; flex-direction: column; }
    .msg-user {
      align-self: flex-end; max-width: 82%;
      background: rgba(30, 36, 54, 0.9); border: 1px solid #303a56;
      padding: 11px 15px; border-radius: 18px 18px 5px 18px;
      font-size: 15px; line-height: 1.5; white-space: pre-wrap; word-break: break-word;
    }
    .msg-img {
      max-width: 260px; max-height: 220px; border-radius: 12px;
      border: 1px solid #323643; margin-bottom: 8px; display: block; object-fit: cover;
    }
    .msg-model {
      align-self: flex-start; width: 100%; font-size: 15px; line-height: 1.65; color: #e8eaed;
      word-break: break-word;
    }
    .msg-model p { margin: 0 0 12px; }
    .msg-model p:last-child { margin-bottom: 0; }
    .msg-model code:not(pre code) {
      background: #20232b; padding: 2px 6px; border-radius: 6px; font-size: 13.5px; color: #a8c7fa;
    }

    .jarvis-orb-wrap {
      display: flex; flex-direction: column; align-items: center;
      justify-content: center; gap: 6px; width: 100%;
      animation: orbFloat 5.5s ease-in-out infinite;
    }
    #jarvisOrbCanvas {
      width: min(760px, 96vw);
      height: 250px;
      display: block;
      pointer-events: none;
    }
    .jarvis-orb-title {
      font-size: 26px; font-weight: 700; letter-spacing: 3px;
      color: #f0f9ff; text-shadow: 0 0 18px rgba(56, 189, 248, 0.65); margin: -10px 0 0;
    }
    .jarvis-orb-sub {
      font-size: 15px; color: #cbd5e1; margin-top: 2px; letter-spacing: 0.4px;
    }
    @keyframes orbFloat {
      0%, 100% { transform: translateY(0px); }
      50% { transform: translateY(-7px); }
    }

    .studio-chips {
      display: flex; flex-wrap: wrap; justify-content: center; gap: 8px;
      margin-top: 12px; max-width: 680px; padding: 0 8px;
    }
    .studio-chip {
      background: rgba(22, 28, 46, 0.78); border: 1px solid rgba(96, 165, 250, 0.3);
      color: #dbeafe; padding: 7px 13px; border-radius: 999px;
      font-size: 13px; cursor: pointer; transition: 0.18s;
      backdrop-filter: blur(8px);
    }
    .studio-chip:hover {
      background: rgba(56, 189, 248, 0.22);
      border-color: rgba(125, 211, 252, 0.7);
      transform: translateY(-2px);
    }

    .code-card {
      margin: 14px 0; border-radius: 14px; overflow: hidden;
      border: 1px solid #2b2e38; background: var(--code-bg);
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.35);
    }
    .code-header {
      display: flex; align-items: center; justify-content: space-between;
      padding: 8px 12px; background: var(--code-header); border-bottom: 1px solid #262933;
      font-size: 12.5px; color: #c4c7c5; flex-wrap: wrap; gap: 6px;
    }
    .code-lang { font-weight: 600; letter-spacing: 0.02em; text-transform: capitalize; }
    .code-btns { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; }
    .code-action {
      background: transparent; border: none; color: #9aa0a6;
      padding: 4px 8px; border-radius: 6px; cursor: pointer; font-size: 12px;
      display: flex; align-items: center; gap: 4px;
    }
    .code-action:hover { background: #2a2d37; color: #fff; }
    .code-action.run-btn {
      background: rgba(34, 197, 94, 0.16); color: #4ade80;
      border: 1px solid rgba(34, 197, 94, 0.38);
    }
    .code-action.full-btn {
      background: rgba(56, 189, 248, 0.16); color: #7dd3fc;
      border: 1px solid rgba(56, 189, 248, 0.38);
    }
    .code-card pre {
      margin: 0; padding: 12px 14px; overflow-x: auto; background: var(--code-bg);
    }
    .code-card pre code {
      font-family: 'Fira Code', 'JetBrains Mono', monospace; font-size: 13px; line-height: 1.5;
    }
    .preview-frame-wrap {
      border-top: 1px solid #2b2e38; background: #0a0c12; padding: 8px;
    }
    .preview-iframe {
      width: 100%; height: 340px; border: 1px solid #2b3248; border-radius: 10px; background: #090b10;
    }

    #gameModal {
      display: none; position: fixed; inset: 0; z-index: 9999;
      background: #05070e; flex-direction: column;
    }
    #gameModal.open { display: flex; }
    .game-modal-bar {
      display: flex; align-items: center; justify-content: space-between;
      padding: 10px 14px; background: #0c0e16; border-bottom: 1px solid #2b3248;
      color: #e8eaed; font-size: 14px; font-weight: 600;
    }
    .game-modal-close {
      background: rgba(239, 68, 68, 0.2); border: 1px solid rgba(239, 68, 68, 0.5);
      color: #fca5a5; padding: 6px 14px; border-radius: 999px; cursor: pointer;
      font-size: 13px; font-weight: 600;
    }
    #gameModalFrame { flex: 1; width: 100%; border: none; background: #000; }

    .tool-badge {
      align-self: flex-start; font-size: 12px; color: #8ab4f8;
      background: rgba(76, 130, 251, 0.12); border: 1px solid rgba(76, 130, 251, 0.35);
      padding: 5px 12px; border-radius: 999px;
    }

    .composer-outer {
      position: fixed; bottom: 0; left: 268px; right: 0;
      display: flex; flex-direction: column; align-items: center;
      padding: 10px 12px 10px; pointer-events: none;
      transition: left 0.22s ease;
    }
    #sidebar.collapsed ~ #main .composer-outer { left: 0; }
    .composer-card {
      pointer-events: auto; width: 100%; max-width: 740px;
      background: rgba(20, 23, 35, 0.94); border: 1px solid #30374e; border-radius: 24px;
      padding: 8px 12px; box-shadow: 0 12px 36px rgba(0, 0, 0, 0.55);
      backdrop-filter: blur(12px);
      display: flex; flex-direction: column; gap: 6px;
    }
    #previewArea { display: none; flex-wrap: wrap; gap: 8px; padding: 2px 4px; }
    #previewArea.show { display: flex; }
    .preview-chip {
      position: relative; display: inline-flex; align-items: center; gap: 6px;
      background: #252832; border: 1px solid #373b49; border-radius: 12px; padding: 4px;
    }
    .preview-chip img { width: 58px; height: 58px; object-fit: cover; border-radius: 9px; display: block; }
    .preview-chip .file-tag { padding: 6px 10px; font-size: 12.5px; color: #a8c7fa; }
    .preview-del {
      position: absolute; top: -6px; right: -6px; width: 20px; height: 20px;
      border-radius: 50%; border: none; background: #da3633; color: #fff;
      font-size: 11px; cursor: pointer; display: flex; align-items: center; justify-content: center;
    }
    .composer-row { display: flex; align-items: flex-end; gap: 6px; }
    #input {
      flex: 1; background: transparent; border: none; color: #fff;
      font-size: 16px; font-family: inherit; resize: none;
      max-height: 140px; min-height: 24px; line-height: 1.4; padding: 6px 4px;
    }
    #input:focus { outline: none; }
    #input::placeholder { color: #8b949e; }
    .c-btn {
      width: 36px; height: 36px; border-radius: 50%; border: none;
      background: transparent; color: #c4c7c5; font-size: 18px;
      display: flex; align-items: center; justify-content: center; cursor: pointer; flex-shrink: 0;
    }
    .c-btn:hover { background: #2b2e38; color: #fff; }
    .c-btn.mic.recording { background: #da3633; color: #fff; animation: pulse 1s infinite; }
    .c-btn.send { background: #3b66f5; color: #fff; font-size: 16px; font-weight: 700; }
    .c-btn.send:hover { background: #527bff; }
    @keyframes pulse { 0% { opacity: 1; } 50% { opacity: 0.5; } 100% { opacity: 1; } }
    .disclaimer {
      pointer-events: auto; font-size: 10.5px; color: #7e8599; margin-top: 5px; text-align: center;
    }

    /* ================= МОБИЛЬНАЯ АДАПТАЦИЯ ================= */
    @media (max-width: 768px) {
      #sidebar {
        position: fixed; top: 0; bottom: 0; left: 0;
        margin-left: 0 !important;
        transform: translateX(-100%);
        width: 280px;
        box-shadow: 12px 0 36px rgba(0, 0, 0, 0.65);
      }
      #sidebar.open { transform: translateX(0); }
      .chat-actions { opacity: 1; }
      .composer-outer { left: 0 !important; padding: 8px 10px 8px; }
      .disclaimer { font-size: 10px; }
      #jarvisOrbCanvas { height: 210px; }
      .jarvis-orb-title { font-size: 22px; }
      .msg-user { max-width: 90%; font-size: 14.5px; }
      .msg-model { font-size: 14.5px; }
    }
  </style>
</head>
<body>
  <div id="overlay" onclick="toggleSidebar()"></div>

  <aside id="sidebar">
    <div class="brand-row">
      <div class="brand-title"><span class="brand-spark">✦</span> {{ ai_name }}</div>
      <span style="font-size:11px; color:var(--muted);">v{{ version }}</span>
    </div>

    <button class="nav-btn primary" onclick="createNewChat()">✎ &nbsp;Новый чат</button>
    <input type="text" id="searchChats" placeholder="Поиск по чатам..." oninput="renderChatList()" />

    <div class="sidebar-section">🎮 Мои игры</div>
    <div id="savedGamesList" class="saved-games-list"></div>

    <div class="sidebar-section">Все диалоги</div>
    <div id="chatList"></div>

    <div class="profile-box">
      <div class="profile-left">
        <div class="avatar">{{ username[0]|upper }}</div>
        <div>
          <div class="profile-name">{{ username }}</div>
          <div class="profile-sub">TJ-AI Studio</div>
        </div>
      </div>
      <a href="/logout" class="logout-link" title="Выйти">Выход</a>
    </div>
  </aside>

  <div id="main">
    <div class="top-bar">
      <button class="icon-circle" onclick="toggleSidebar()" title="Скрыть/показать меню">☰</button>
      <div class="top-right">
        <label class="tts-chip"><input type="checkbox" id="ttsToggle"> Озвучивать</label>
      </div>
    </div>

    <div id="chat" class="empty-mode"></div>

    <div class="composer-outer">
      <form id="form" class="composer-card">
        <div id="previewArea"></div>
        <div class="composer-row">
          <input type="file" id="fileInput" style="display:none" accept="image/*,.txt,.py,.md,.json,.csv,.html,.css,.js,.sh,.log" />
          <button type="button" class="c-btn" onclick="document.getElementById('fileInput').click()" title="Прикрепить скриншот или файл">＋</button>
          <textarea id="input" rows="1" placeholder="Спроси что угодно..."></textarea>
          <button type="button" id="micBtn" class="c-btn mic" title="Голосовой ввод">🎤</button>
          <button type="submit" class="c-btn send" title="Отправить">↑</button>
        </div>
      </form>
      <div class="disclaimer">{{ ai_name }} — TJ-AI (Tolkun &amp; Jarvis AI). Создатель: Толкунбек Мадышбаев.</div>
    </div>
  </div>

  <div id="gameModal">
    <div class="game-modal-bar">
      <span id="gameModalTitle">🎮 Игра — JARVIS-AI</span>
      <button type="button" class="game-modal-close" onclick="closeGameModal()">✕ Закрыть</button>
    </div>
    <iframe id="gameModalFrame" sandbox="allow-scripts allow-same-origin allow-pointer-lock"></iframe>
  </div>

  <script>
    const chat = document.getElementById('chat');
    const chatList = document.getElementById('chatList');
    const searchInput = document.getElementById('searchChats');
    const form = document.getElementById('form');
    const input = document.getElementById('input');
    const fileInput = document.getElementById('fileInput');
    const previewArea = document.getElementById('previewArea');
    const micBtn = document.getElementById('micBtn');
    const ttsToggle = document.getElementById('ttsToggle');
    const sidebar = document.getElementById('sidebar');
    const overlay = document.getElementById('overlay');

    const storageKey = 'activeChatId_{{ username }}';
    const gamesKey = 'jarvisSavedGames_{{ username }}';
    let currentChatId = localStorage.getItem(storageKey) || null;
    let savedGames = JSON.parse(localStorage.getItem(gamesKey) || '[]');
    let allChats = [];
    let attachedImage = null;
    let attachedTextFile = null;

    let orbAnimId = null;
    let isJarvisSpeaking = false;

    function toggleSidebar() {
      if (window.innerWidth <= 768) {
        sidebar.classList.toggle('open');
        overlay.classList.toggle('show');
      } else {
        sidebar.classList.toggle('collapsed');
      }
    }

    function closeMobileSidebar() {
      if (window.innerWidth <= 768) {
        sidebar.classList.remove('open');
        overlay.classList.remove('show');
      }
    }

    function setJarvisSpeaking(state) {
      isJarvisSpeaking = state;
    }

    function sendQuickPrompt(promptText) {
      input.value = promptText;
      form.dispatchEvent(new Event('submit'));
    }

    function renderSavedGames() {
      const box = document.getElementById('savedGamesList');
      if (!box) return;
      if (savedGames.length === 0) {
        box.innerHTML = '<div style="font-size:11.5px; color:var(--muted); padding:4px 10px;">Пока пусто</div>';
        return;
      }
      box.innerHTML = '';
      savedGames.forEach((g, idx) => {
        const row = document.createElement('div');
        row.className = 'game-item';
        row.innerHTML = `<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">▶ ${g.title}</span><button type="button" class="mini-btn del" title="Удалить">✕</button>`;
        row.onclick = () => { openGameModal(g.code, g.title); closeMobileSidebar(); };
        row.querySelector('.del').onclick = (e) => {
          e.stopPropagation();
          savedGames.splice(idx, 1);
          localStorage.setItem(gamesKey, JSON.stringify(savedGames));
          renderSavedGames();
        };
        box.appendChild(row);
      });
    }

    function openGameModal(htmlCode, title = '🎮 Игра — JARVIS-AI') {
      const modal = document.getElementById('gameModal');
      const frame = document.getElementById('gameModalFrame');
      document.getElementById('gameModalTitle').textContent = title;
      frame.srcdoc = htmlCode;
      modal.classList.add('open');
      setTimeout(() => { frame.contentWindow?.focus(); }, 150);
    }

    function closeGameModal() {
      document.getElementById('gameModal').classList.remove('open');
      document.getElementById('gameModalFrame').srcdoc = '';
    }

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') closeGameModal();
    });

    input.addEventListener('input', () => {
      input.style.height = 'auto';
      input.style.height = Math.min(input.scrollHeight, 140) + 'px';
    });
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        form.dispatchEvent(new Event('submit'));
      }
    });

    document.addEventListener('paste', (e) => {
      const items = e.clipboardData?.items || [];
      for (const item of items) {
        if (item.type.startsWith('image/')) {
          const file = item.getAsFile();
          const reader = new FileReader();
          reader.onload = () => {
            attachedImage = reader.result;
            renderPreview();
          };
          reader.readAsDataURL(file);
          e.preventDefault();
          break;
        }
      }
    });

    fileInput.onchange = async (e) => {
      const file = e.target.files[0];
      if (!file) return;
      if (file.type.startsWith('image/')) {
        const reader = new FileReader();
        reader.onload = () => { attachedImage = reader.result; renderPreview(); };
        reader.readAsDataURL(file);
      } else {
        const text = await file.text();
        attachedTextFile = { name: file.name, content: text };
        renderPreview();
      }
      fileInput.value = '';
    };

    function renderPreview() {
      previewArea.innerHTML = '';
      if (!attachedImage && !attachedTextFile) {
        previewArea.classList.remove('show');
        return;
      }
      previewArea.classList.add('show');
      if (attachedImage) {
        const chip = document.createElement('div');
        chip.className = 'preview-chip';
        chip.innerHTML = `<img src="${attachedImage}" alt="Скриншот"><button type="button" class="preview-del" onclick="attachedImage=null;renderPreview();">✕</button>`;
        previewArea.appendChild(chip);
      }
      if (attachedTextFile) {
        const chip = document.createElement('div');
        chip.className = 'preview-chip';
        chip.innerHTML = `<span class="file-tag">📄 ${attachedTextFile.name}</span><button type="button" class="preview-del" onclick="attachedTextFile=null;renderPreview();">✕</button>`;
        previewArea.appendChild(chip);
      }
    }

    function enhanceCodeBlocks(container) {
      container.querySelectorAll('pre').forEach(pre => {
        if (pre.parentElement.classList.contains('code-card')) return;
        const code = pre.querySelector('code');
        const langMatch = (code?.className || '').match(/language-([\w+-]+)/);
        const lang = langMatch ? langMatch[1] : 'code';
        const isRunnable = ['html', 'svg', 'xml'].includes(lang.toLowerCase());

        const card = document.createElement('div');
        card.className = 'code-card';
        const header = document.createElement('div');
        header.className = 'code-header';
        header.innerHTML = `
          <span class="code-lang">${lang}</span>
          <div class="code-btns">
            ${isRunnable ? '<button type="button" class="code-action run-btn" title="Запустить в чате">▶ Запустить</button>' : ''}
            ${isRunnable ? '<button type="button" class="code-action full-btn" title="Играть на весь экран">⛶ Весь экран</button>' : ''}
            ${isRunnable ? '<button type="button" class="code-action save-game-btn" title="Сохранить в Мои игры">💾 В игры</button>' : ''}
            <button type="button" class="code-action dl-btn" title="Скачать файл">⬇</button>
            <button type="button" class="code-action copy-btn" title="Копировать код">⧉ Копировать</button>
          </div>
        `;

        const runBtn = header.querySelector('.run-btn');
        const fullBtn = header.querySelector('.full-btn');
        const saveGameBtn = header.querySelector('.save-game-btn');
        const dlBtn = header.querySelector('.dl-btn');
        const copyBtn = header.querySelector('.copy-btn');

        if (runBtn) {
          runBtn.onclick = () => {
            const existing = card.querySelector('.preview-frame-wrap');
            if (existing) {
              existing.remove();
              runBtn.textContent = '▶ Запустить';
              return;
            }
            const wrap = document.createElement('div');
            wrap.className = 'preview-frame-wrap';
            const iframe = document.createElement('iframe');
            iframe.className = 'preview-iframe';
            iframe.setAttribute('sandbox', 'allow-scripts allow-same-origin allow-pointer-lock');
            iframe.srcdoc = code.innerText;
            wrap.appendChild(iframe);
            card.appendChild(wrap);
            runBtn.textContent = '✕ Закрыть';
            setTimeout(() => { iframe.contentWindow?.focus(); }, 150);
          };
        }

        if (fullBtn) {
          fullBtn.onclick = () => openGameModal(code.innerText);
        }

        if (saveGameBtn) {
          saveGameBtn.onclick = () => {
            const title = prompt('Название игры:', 'Моя игра ' + (savedGames.length + 1));
            if (!title) return;
            savedGames.unshift({ title: title.trim(), code: code.innerText });
            localStorage.setItem(gamesKey, JSON.stringify(savedGames));
            renderSavedGames();
            saveGameBtn.textContent = '✓ Сохранено';
            setTimeout(() => saveGameBtn.textContent = '💾 В игры', 1500);
          };
        }

        dlBtn.onclick = () => {
          const extMap = { python: 'py', bash: 'sh', javascript: 'js', html: 'html', css: 'css', json: 'json', svg: 'svg', cpp: 'cpp', c: 'c' };
          const blob = new Blob([code.innerText], { type: 'text/plain;charset=utf-8' });
          const a = document.createElement('a');
          a.href = URL.createObjectURL(blob);
          a.download = `code.${extMap[lang.toLowerCase()] || 'txt'}`;
          a.click();
        };
        copyBtn.onclick = async () => {
          await navigator.clipboard.writeText(code.innerText);
          copyBtn.textContent = '✓ Скопировано';
          setTimeout(() => copyBtn.textContent = '⧉ Копировать', 1600);
        };

        pre.parentNode.insertBefore(card, pre);
        card.appendChild(header);
        card.appendChild(pre);
        if (window.hljs && code) hljs.highlightElement(code);
      });
    }

    function renderMarkdown(el, text) {
      if (window.marked) {
        el.innerHTML = marked.parse(text);
        enhanceCodeBlocks(el);
      } else {
        el.textContent = text;
      }
    }

    function scrollToBottom(smooth = true) {
      chat.scrollTo({ top: chat.scrollHeight, behavior: smooth ? 'smooth' : 'auto' });
    }

    function showEmptyState() {
      chat.classList.add('empty-mode');
      chat.innerHTML = `
        <div class="jarvis-orb-wrap">
          <canvas id="jarvisOrbCanvas" width="1400" height="540"></canvas>
          <div class="jarvis-orb-title">JARVIS-AI</div>
          <div class="jarvis-orb-sub">С чего начнём?</div>
          <div class="studio-chips">
            <button type="button" class="studio-chip" onclick="sendQuickPrompt('Создай мини-игру в одном HTML файле')">🎮 Игра (HTML)</button>
            <button type="button" class="studio-chip" onclick="sendQuickPrompt('Создай 3D модель на Three.js в одном HTML файле')">🧊 3D-модель</button>
            <button type="button" class="studio-chip" onclick="sendQuickPrompt('Нарисуй красивый 2D арт в SVG')">🎨 2D-арт (SVG)</button>
            <button type="button" class="studio-chip" onclick="sendQuickPrompt('Сделай плавную 60 FPS анимацию частиц на Canvas в одном HTML файле')">✨ Анимация</button>
          </div>
        </div>
      `;
      startGlassOrb();
    }

    function startGlassOrb() {
      if (orbAnimId) cancelAnimationFrame(orbAnimId);
      const canvas = document.getElementById('jarvisOrbCanvas');
      if (!canvas) return;
      const ctx = canvas.getContext('2d');
      const W = canvas.width;
      const H = canvas.height;
      const cx = W / 2;
      const cy = H / 2;
      const R = 155;
      let t = 0;
      let speakEnergy = 0;

      function drawWave(phase, amp, freq, colorRGB, width, yOffset, alphaBase, isInner) {
        const halfSpan = isInner ? R * 0.98 : W * 0.48;
        const segments = isInner ? 90 : 180;

        ctx.save();
        ctx.globalCompositeOperation = 'screen';
        ctx.lineCap = 'round';

        for (let i = 0; i < segments; i++) {
          const p0 = i / segments;
          const p1 = (i + 1) / segments;
          const u0 = p0 * 2 - 1;
          const u1 = p1 * 2 - 1;

          const x0 = cx + u0 * halfSpan;
          const x1 = cx + u1 * halfSpan;

          let fade = 1;
          let spread = 1;
          if (!isInner) {
            const absX = Math.abs(x0 - cx);
            if (absX > R * 0.85) {
              const out = (absX - R * 0.85) / (halfSpan - R * 0.85);
              fade = Math.pow(Math.max(0, 1 - out), 1.85);
              spread = 1 + out * 0.35;
            }
          } else {
            fade = Math.sin(p0 * Math.PI);
          }

          if (fade < 0.015) continue;

          const y0 = cy + yOffset
            + Math.sin(u0 * Math.PI * freq + t * 1.6 + phase) * amp * spread
            + Math.cos(u0 * Math.PI * (freq * 0.65) - t * 1.2 + phase * 1.4) * (amp * 0.42) * spread;
          const y1 = cy + yOffset
            + Math.sin(u1 * Math.PI * freq + t * 1.6 + phase) * amp * spread
            + Math.cos(u1 * Math.PI * (freq * 0.65) - t * 1.2 + phase * 1.4) * (amp * 0.42) * spread;

          const a = alphaBase * fade * (isInner ? 1 : 0.72);

          ctx.beginPath();
          ctx.moveTo(x0, y0);
          ctx.lineTo(x1, y1);
          ctx.strokeStyle = `rgba(${colorRGB}, ${a})`;
          ctx.lineWidth = width * (isInner ? (1 + speakEnergy * 0.16) : (0.9 + fade * 0.35));
          ctx.stroke();

          ctx.beginPath();
          ctx.moveTo(x0, y0);
          ctx.lineTo(x1, y1);
          ctx.strokeStyle = `rgba(240, 250, 255, ${a * 0.85})`;
          ctx.lineWidth = Math.max(1.2, width * 0.32 * fade);
          ctx.stroke();
        }
        ctx.restore();
      }

      function draw() {
        if (!document.getElementById('jarvisOrbCanvas')) return;
        t += 0.019;
        speakEnergy += ((isJarvisSpeaking ? 1 : 0) - speakEnergy) * 0.08;
        ctx.clearRect(0, 0, W, H);

        const outerGlow = ctx.createRadialGradient(cx, cy, R * 0.5, cx, cy, R * 1.55);
        outerGlow.addColorStop(0, `rgba(56, 189, 248, ${0.24 + speakEnergy * 0.12})`);
        outerGlow.addColorStop(0.5, `rgba(139, 92, 246, ${0.14 + speakEnergy * 0.09})`);
        outerGlow.addColorStop(1, 'rgba(0, 0, 0, 0)');
        ctx.fillStyle = outerGlow;
        ctx.beginPath();
        ctx.arc(cx, cy, R * 1.55, 0, Math.PI * 2);
        ctx.fill();

        const boost = 1 + speakEnergy * 0.28;
        drawWave(0.0, 52 * boost, 2.8, '34, 211, 238',  16, -6,  0.75, false);
        drawWave(1.9, 62 * boost, 2.3, '168, 85, 247',  14,  8,  0.68, false);
        drawWave(3.6, 44 * boost, 3.2, '56, 189, 248',  11, -2,  0.60, false);
        drawWave(5.1, 68 * boost, 2.0, '129, 140, 248', 10, 14,  0.52, false);

        if (speakEnergy > 0.01) {
          const rings = [
            { color: `rgba(103, 232, 249, ${0.52 * speakEnergy})`, lw: 2.2, phase: 0, amp: 5.5 },
            { color: `rgba(192, 132, 252, ${0.40 * speakEnergy})`, lw: 1.6, phase: 2.3, amp: 4.0 }
          ];
          rings.forEach(ring => {
            ctx.beginPath();
            const steps = 120;
            for (let i = 0; i <= steps; i++) {
              const angle = (i / steps) * Math.PI * 2;
              const vib =
                Math.sin(angle * 10 + t * 8 + ring.phase) * ring.amp * speakEnergy +
                Math.cos(angle * 6 - t * 6) * (ring.amp * 0.45) * speakEnergy;
              const rr = R + 8 + vib;
              const px = cx + Math.cos(angle) * rr;
              const py = cy + Math.sin(angle) * rr;
              if (i === 0) ctx.moveTo(px, py);
              else ctx.lineTo(px, py);
            }
            ctx.closePath();
            ctx.strokeStyle = ring.color;
            ctx.lineWidth = ring.lw;
            ctx.stroke();
          });
        }

        ctx.save();
        ctx.beginPath();
        ctx.arc(cx, cy, R, 0, Math.PI * 2);
        ctx.clip();

        const core = ctx.createRadialGradient(cx - 42, cy - 48, 18, cx, cy, R * 1.15);
        core.addColorStop(0, '#1e355c');
        core.addColorStop(0.5, '#0d162b');
        core.addColorStop(0.88, '#080c1b');
        core.addColorStop(1, '#1a2d54');
        ctx.fillStyle = core;
        ctx.fillRect(cx - R, cy - R, R * 2, R * 2);

        const cloud1 = ctx.createRadialGradient(
          cx + Math.cos(t * 0.7) * 48, cy + Math.sin(t * 0.5) * 34, 8,
          cx, cy, R * 0.95
        );
        cloud1.addColorStop(0, 'rgba(34, 211, 238, 0.36)');
        cloud1.addColorStop(1, 'rgba(0, 0, 0, 0)');
        ctx.fillStyle = cloud1;
        ctx.fillRect(cx - R, cy - R, R * 2, R * 2);

        const cloud2 = ctx.createRadialGradient(
          cx - Math.cos(t * 0.6) * 50, cy - Math.sin(t * 0.8) * 30, 8,
          cx, cy, R * 0.9
        );
        cloud2.addColorStop(0, 'rgba(168, 85, 247, 0.34)');
        cloud2.addColorStop(1, 'rgba(0, 0, 0, 0)');
        ctx.fillStyle = cloud2;
        ctx.fillRect(cx - R, cy - R, R * 2, R * 2);

        drawWave(0.0, 50 * boost, 1.35, '34, 211, 238',  20, -6, 0.85, true);
        drawWave(1.9, 58 * boost, 1.15, '168, 85, 247',  18,  8, 0.78, true);
        drawWave(3.6, 42 * boost, 1.55, '56, 189, 248',  14, -2, 0.72, true);
        drawWave(5.1, 64 * boost, 1.05, '129, 140, 248', 12, 14, 0.65, true);

        const spec = ctx.createRadialGradient(cx - R * 0.42, cy - R * 0.45, 6, cx - R * 0.36, cy - R * 0.4, R * 0.42);
        spec.addColorStop(0, 'rgba(255, 255, 255, 0.55)');
        spec.addColorStop(0.35, 'rgba(186, 230, 253, 0.22)');
        spec.addColorStop(1, 'rgba(255, 255, 255, 0)');
        ctx.fillStyle = spec;
        ctx.beginPath();
        ctx.ellipse(cx - R * 0.36, cy - R * 0.40, R * 0.42, R * 0.22, -0.58, 0, Math.PI * 2);
        ctx.fill();

        const botSpec = ctx.createRadialGradient(cx + R * 0.25, cy + R * 0.65, 5, cx + R * 0.2, cy + R * 0.62, R * 0.45);
        botSpec.addColorStop(0, 'rgba(125, 211, 252, 0.26)');
        botSpec.addColorStop(1, 'rgba(0, 0, 0, 0)');
        ctx.fillStyle = botSpec;
        ctx.fillRect(cx - R, cy - R, R * 2, R * 2);

        ctx.restore();

        const rim = ctx.createLinearGradient(cx - R, cy - R, cx + R, cy + R);
        rim.addColorStop(0, 'rgba(224, 242, 254, 0.92)');
        rim.addColorStop(0.35, 'rgba(56, 189, 248, 0.55)');
        rim.addColorStop(0.68, 'rgba(167, 139, 250, 0.68)');
        rim.addColorStop(1, 'rgba(186, 230, 253, 0.85)');
        ctx.strokeStyle = rim;
        ctx.lineWidth = 3;
        ctx.beginPath();
        ctx.arc(cx, cy, R, 0, Math.PI * 2);
        ctx.stroke();

        orbAnimId = requestAnimationFrame(draw);
      }

      draw();
    }

    function addMessage(role, text, imageData = null) {
      if (chat.classList.contains('empty-mode')) {
        chat.classList.remove('empty-mode');
        chat.innerHTML = '';
      }
      const wrap = document.createElement('div');
      wrap.className = 'msg-wrap';
      const div = document.createElement('div');
      div.className = role === 'user' ? 'msg-user' : 'msg-model';
      if (role === 'user') {
        if (imageData) {
          const img = document.createElement('img');
          img.src = imageData;
          img.className = 'msg-img';
          div.appendChild(img);
        }
        if (text) div.appendChild(document.createTextNode(text));
      } else {
        renderMarkdown(div, text);
      }
      wrap.appendChild(div);
      chat.appendChild(wrap);
      scrollToBottom(true);
      return div;
    }

    function addToolBadge(text) {
      const wrap = document.createElement('div');
      wrap.className = 'msg-wrap';
      const badge = document.createElement('div');
      badge.className = 'tool-badge';
      badge.textContent = '⚙️ ' + text;
      wrap.appendChild(badge);
      chat.appendChild(wrap);
      scrollToBottom(true);
    }

    function renderChatList() {
      const q = searchInput.value.trim().toLowerCase();
      const filtered = allChats.filter(c => c.title.toLowerCase().includes(q));
      chatList.innerHTML = '';
      filtered.forEach(c => {
        const item = document.createElement('div');
        item.className = 'chat-item' + (c.id === currentChatId ? ' active' : '');
        item.onclick = () => { selectChat(c.id); closeMobileSidebar(); };
        const titleSpan = document.createElement('span');
        titleSpan.className = 'chat-title';
        titleSpan.textContent = c.title;
        const actions = document.createElement('div');
        actions.className = 'chat-actions';
        const expBtn = document.createElement('button');
        expBtn.className = 'mini-btn'; expBtn.title = 'Скачать .md'; expBtn.textContent = '⬇';
        expBtn.onclick = (e) => { e.stopPropagation(); window.location.href = `/chats/${c.id}/export`; };
        const delBtn = document.createElement('button');
        delBtn.className = 'mini-btn del'; delBtn.title = 'Удалить'; delBtn.textContent = '🗑';
        delBtn.onclick = (e) => { e.stopPropagation(); deleteChat(c.id); };
        actions.appendChild(expBtn); actions.appendChild(delBtn);
        item.appendChild(titleSpan); item.appendChild(actions);
        chatList.appendChild(item);
      });
    }

    async function loadChats() {
      const res = await fetch('/chats');
      if (res.status === 401) { window.location.href = '/login'; return []; }
      allChats = await res.json();
      renderChatList();
      return allChats;
    }

    async function selectChat(chatId) {
      currentChatId = chatId;
      localStorage.setItem(storageKey, chatId);
      renderChatList();
      const res = await fetch(`/chats/${chatId}`);
      if (!res.ok) { showEmptyState(); return; }
      const messages = await res.json();
      if (messages.length === 0) showEmptyState();
      else {
        chat.classList.remove('empty-mode');
        chat.innerHTML = '';
        messages.forEach(m => addMessage(m.role, m.text, m.image_data));
        scrollToBottom(false);
      }
    }

    async function createNewChat() {
      const res = await fetch('/chats', { method: 'POST' });
      const newChat = await res.json();
      currentChatId = newChat.id;
      localStorage.setItem(storageKey, newChat.id);
      await loadChats();
      showEmptyState();
      closeMobileSidebar();
      input.focus();
    }

    async function deleteChat(chatId) {
      await fetch(`/chats/${chatId}`, { method: 'DELETE' });
      const chats = await loadChats();
      if (currentChatId === chatId) {
        if (chats.length > 0) await selectChat(chats[0].id);
        else await createNewChat();
      }
    }

    async function speakText(text) {
      if (!ttsToggle.checked || !text.trim()) return;
      try {
        const res = await fetch('/tts', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text })
        });
        if (!res.ok) return;
        const audio = new Audio(URL.createObjectURL(await res.blob()));
        audio.onplay = () => setJarvisSpeaking(true);
        audio.onended = () => setJarvisSpeaking(false);
        audio.onerror = () => setJarvisSpeaking(false);
        audio.play();
      } catch (e) {
        setJarvisSpeaking(false);
        console.error(e);
      }
    }

    renderSavedGames();

    (async () => {
      const chats = await loadChats();
      if (currentChatId && chats.some(c => c.id === currentChatId)) await selectChat(currentChatId);
      else if (chats.length > 0) await selectChat(chats[0].id);
      else showEmptyState();
    })();

    form.onsubmit = async (e) => {
      e.preventDefault();
      let text = input.value.trim();
      if (!text && !attachedImage && !attachedTextFile) return;

      const imgToSend = attachedImage;
      if (attachedTextFile) {
        const header = text ? `${text}\n\n` : `Проанализируй файл:\n\n`;
        text = `${header}--- Файл: ${attachedTextFile.name} ---\n\`\`\`\n${attachedTextFile.content}\n\`\`\``;
      }

      input.value = '';
      input.style.height = 'auto';
      attachedImage = null;
      attachedTextFile = null;
      renderPreview();

      addMessage('user', text, imgToSend);

      const response = await fetch('/chat_stream', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ chat_id: currentChatId, message: text, image_data: imgToSend })
      });
      if (response.status === 401) { window.location.href = '/login'; return; }

      const reader = response.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buffer = '', fullReply = '', modelDiv = null;

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const events = buffer.split('\n\n');
        buffer = events.pop();
        for (const ev of events) {
          if (!ev.startsWith('data: ')) continue;
          const payload = JSON.parse(ev.slice(6));
          if (payload.type === 'tool') { addToolBadge(payload.text); modelDiv = null; }
          else if (payload.type === 'text') {
            if (!modelDiv) modelDiv = addMessage('model', '');
            fullReply += payload.content;
            renderMarkdown(modelDiv, fullReply);
            scrollToBottom(true);
          } else if (payload.type === 'done') {
            currentChatId = payload.chat_id;
            localStorage.setItem(storageKey, currentChatId);
            await loadChats();
          } else if (payload.type === 'error') {
            addMessage('model', '❌ ' + payload.content);
          }
        }
      }
      if (fullReply) speakText(fullReply);
    };

    const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (SpeechRecognition) {
      const recognition = new SpeechRecognition();
      recognition.lang = 'ru-RU';
      micBtn.onclick = () => { micBtn.classList.add('recording'); recognition.start(); };
      recognition.onresult = (ev) => { input.value = ev.results[0][0].transcript; form.dispatchEvent(new Event('submit')); };
      recognition.onend = () => micBtn.classList.remove('recording');
      recognition.onerror = () => micBtn.classList.remove('recording');
    } else { micBtn.style.display = 'none'; }
  </script>
</body>
</html>
"""


# ================= РОУТЫ OAUTH (ИСПРАВЛЕНО 405) =================
@app.route("/auth/google", methods=["GET", "POST"])
def auth_google():
    if "google" not in oauth._clients:
        return render_template_string(AUTH_HTML, ai_name=AI_NAME, version=APP_VERSION, mode="login", error="Добавь GOOGLE_CLIENT_ID и GOOGLE_CLIENT_SECRET.")
    return oauth.google.authorize_redirect(url_for("auth_google_callback", _external=True))


@app.route("/auth/google/callback", methods=["GET", "POST"])
def auth_google_callback():
    try:
        token = oauth.google.authorize_access_token()
        info = token.get("userinfo") or oauth.google.userinfo()
        return login_or_create_oauth_user(info.get("email"), info.get("name") or "GoogleUser", "google")
    except Exception as e:
        return render_template_string(AUTH_HTML, ai_name=AI_NAME, version=APP_VERSION, mode="login", error=f"Ошибка Google OAuth: {e}")


@app.route("/auth/github", methods=["GET", "POST"])
def auth_github():
    if "github" not in oauth._clients:
        return render_template_string(AUTH_HTML, ai_name=AI_NAME, version=APP_VERSION, mode="login", error="Добавь GITHUB_CLIENT_ID и GITHUB_CLIENT_SECRET.")
    return oauth.github.authorize_redirect(url_for("auth_github_callback", _external=True))


@app.route("/auth/github/callback", methods=["GET", "POST"])
def auth_github_callback():
    try:
        token = oauth.github.authorize_access_token()
        profile = oauth.github.get("user", token=token).json()
        email = profile.get("email")
        if not email:
            emails = oauth.github.get("user/emails", token=token).json()
            if isinstance(emails, list) and emails:
                email = next((e for e in emails if e.get("primary")), emails[0]).get("email")
        return login_or_create_oauth_user(email, profile.get("login") or "GitHubUser", "github")
    except Exception as e:
        return render_template_string(AUTH_HTML, ai_name=AI_NAME, version=APP_VERSION, mode="login", error=f"Ошибка GitHub OAuth: {e}")


# ================= АВТОРИЗАЦИЯ =================
@app.route("/login", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        with get_db() as conn:
            user = conn.execute("SELECT id, username, password_hash FROM users WHERE username = ?", (username,)).fetchone()
        if user and user["password_hash"] and check_password_hash(user["password_hash"], password):
            session["user_id"], session["username"] = user["id"], user["username"]
            return redirect(url_for("index"))
        error = "Неверный логин или пароль."
    return render_template_string(AUTH_HTML, ai_name=AI_NAME, version=APP_VERSION, mode="login", error=error)


@app.route("/register", methods=["GET", "POST"])
def register():
    if "user_id" in session:
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        if len(username) < 3 or len(password) < 4:
            error = "Логин минимум 3 символа, пароль минимум 4."
        else:
            try:
                with get_db() as conn:
                    cur = conn.execute("INSERT INTO users (username, provider, password_hash) VALUES (?, 'local', ?)", (username, generate_password_hash(password)))
                    user_id = cur.lastrowid
                session["user_id"], session["username"] = user_id, username
                return redirect(url_for("index"))
            except sqlite3.IntegrityError:
                error = "Такой логин уже занят."
    return render_template_string(AUTH_HTML, ai_name=AI_NAME, version=APP_VERSION, mode="register", error=error)


@app.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))


# ================= РОУТЫ ЧАТА =================
@app.route("/", methods=["GET"])
@login_required
def index():
    return render_template_string(HTML_UI, ai_name=AI_NAME, version=APP_VERSION, username=session["username"])


@app.route("/chats", methods=["GET"])
@login_required
def get_chats():
    with get_db() as conn:
        rows = conn.execute("SELECT id, title, updated_at FROM chats WHERE user_id = ? ORDER BY updated_at DESC", (session["user_id"],)).fetchall()
        return jsonify([dict(r) for r in rows])


@app.route("/chats", methods=["POST"])
@login_required
def create_chat():
    chat_id = uuid.uuid4().hex[:12]
    with get_db() as conn:
        conn.execute("INSERT INTO chats (id, user_id, title) VALUES (?, ?, 'Новый чат')", (chat_id, session["user_id"]))
    return jsonify({"id": chat_id, "title": "Новый чат"})


@app.route("/chats/<chat_id>", methods=["GET"])
@login_required
def get_chat_messages(chat_id):
    with get_db() as conn:
        if not conn.execute("SELECT id FROM chats WHERE id = ? AND user_id = ?", (chat_id, session["user_id"])).fetchone():
            return jsonify({"error": "Чат не найден"}), 404
        rows = conn.execute("SELECT role, text, image_data FROM messages WHERE chat_id = ? ORDER BY id ASC", (chat_id,)).fetchall()
        return jsonify([dict(r) for r in rows])


@app.route("/chats/<chat_id>/export", methods=["GET"])
@login_required
def export_chat_md(chat_id):
    with get_db() as conn:
        chat_row = conn.execute("SELECT title FROM chats WHERE id = ? AND user_id = ?", (chat_id, session["user_id"])).fetchone()
        if not chat_row:
            return jsonify({"error": "Чат не найден"}), 404
        rows = conn.execute("SELECT role, text, created_at FROM messages WHERE chat_id = ? ORDER BY id ASC", (chat_id,)).fetchall()
    lines = [f"# {chat_row['title']}", f"*Экспортировано из {AI_NAME} v{APP_VERSION} ({COMPANY_NAME})*", ""]
    for r in rows:
        author = f"**{session['username']}**" if r["role"] == "user" else f"**{AI_NAME}**"
        lines.extend([f"### {author} ({r['created_at']})", r["text"], "\n---\n"])
    safe_name = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ_-]", "_", chat_row["title"])[:40] or "chat"
    return Response("\n".join(lines), mimetype="text/markdown; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{safe_name}.md"'})


@app.route("/chats/<chat_id>", methods=["DELETE"])
@login_required
def delete_chat(chat_id):
    with get_db() as conn:
        conn.execute("DELETE FROM chats WHERE id = ? AND user_id = ?", (chat_id, session["user_id"]))
    return jsonify({"status": "ok"})


@app.route("/tts", methods=["POST"])
@login_required
def tts():
    return Response(asyncio.run(_synthesize_tts(request.json.get("text", ""))), mimetype="audio/mpeg")


def _data_url_to_part(data_url: str):
    match = re.match(r"^data:([^;]+);base64,(.+)$", data_url)
    if not match:
        return None
    mime_type, b64_data = match.group(1), match.group(2)
    return types.Part.from_bytes(data=base64.b64decode(b64_data), mime_type=mime_type)


@app.route("/chat_stream", methods=["POST"])
@login_required
def chat_stream():
    user_id = session["user_id"]
    username = session["username"]
    data = request.json or {}
    user_text = (data.get("message") or "").strip()
    image_data = data.get("image_data")
    chat_id = data.get("chat_id")
    if not user_text and not image_data:
        return jsonify({"error": "Пустой запрос"}), 400

    with get_db() as conn:
        chat_row = conn.execute("SELECT id FROM chats WHERE id = ? AND user_id = ?", (chat_id, user_id)).fetchone() if chat_id else None
        title_source = user_text or "Анализ скриншота"
        short_title = title_source[:40] + ("..." if len(title_source) > 40 else "")
        if not chat_row:
            chat_id = uuid.uuid4().hex[:12]
            conn.execute("INSERT INTO chats (id, user_id, title) VALUES (?, ?, ?)", (chat_id, user_id, short_title))
        else:
            if conn.execute("SELECT COUNT(*) FROM messages WHERE chat_id = ?", (chat_id,)).fetchone()[0] == 0:
                conn.execute("UPDATE chats SET title = ? WHERE id = ?", (short_title, chat_id))

        conn.execute("INSERT INTO messages (chat_id, role, text, image_data) VALUES (?, 'user', ?, ?)", (chat_id, user_text, image_data))
        conn.execute("UPDATE chats SET updated_at = CURRENT_TIMESTAMP WHERE id = ?", (chat_id,))
        rows = conn.execute(
            "SELECT role, text, image_data FROM (SELECT id, role, text, image_data FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT 20) ORDER BY id ASC",
            (chat_id,)
        ).fetchall()

    contents = []
    for r in rows:
        parts = []
        if r["image_data"]:
            img_part = _data_url_to_part(r["image_data"])
            if img_part:
                parts.append(img_part)
        if r["text"]:
            parts.append(types.Part.from_text(text=r["text"]))
        if not parts:
            parts.append(types.Part.from_text(text="Опиши это изображение."))
        contents.append(types.Content(role=r["role"], parts=parts))

    def generate():
        if not client:
            yield f"data: {json.dumps({'type': 'error', 'content': 'Не задан GEMINI_API_KEY в переменных окружения.'}, ensure_ascii=False)}\n\n"
            return

        full_reply = ""
        config = types.GenerateContentConfig(
            system_instruction=build_system_prompt(user_id, username),
            tools=TOOLS_LIST,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            temperature=0.7,
        )
        try:
            for _ in range(8):
                model_parts, function_calls = [], []
                for attempt in range(3):
                    try:
                        stream = client.models.generate_content_stream(
                            model=MODEL_NAME,
                            contents=contents,
                            config=config
                        )
                        for chunk in stream:
                            if not chunk.candidates or not chunk.candidates[0].content:
                                continue
                            for part in chunk.candidates[0].content.parts or []:
                                model_parts.append(part)
                                if part.text:
                                    full_reply += part.text
                                    yield f"data: {json.dumps({'type': 'text', 'content': part.text}, ensure_ascii=False)}\n\n"
                                if part.function_call:
                                    function_calls.append(part.function_call)
                        break
                    except Exception as err:
                        if ("503" in str(err) or "UNAVAILABLE" in str(err)) and attempt < 2:
                            yield f"data: {json.dumps({'type': 'tool', 'text': f'Сервер занят, повтор ({attempt + 2}/3)...'}, ensure_ascii=False)}\n\n"
                            time.sleep(3)
                            model_parts, function_calls = [], []
                            continue
                        raise

                if function_calls:
                    contents.append(types.Content(role="model", parts=model_parts))
                    resp_parts = []
                    for fc in function_calls:
                        fn_name, fn_args = fc.name, dict(fc.args or {})
                        yield f"data: {json.dumps({'type': 'tool', 'text': f'{fn_name}({fn_args})'}, ensure_ascii=False)}\n\n"
                        res = save_user_fact(user_id, fn_args.get("fact", "")) if fn_name == "save_fact" else TOOLS_MAP.get(fn_name, lambda **k: "Неизвестная функция")(**fn_args)
                        resp_parts.append(types.Part.from_function_response(name=fn_name, response={"result": res}))
                    contents.append(types.Content(role="user", parts=resp_parts))
                else:
                    break
            if full_reply:
                with get_db() as conn:
                    conn.execute("INSERT INTO messages (chat_id, role, text) VALUES (?, 'model', ?)", (chat_id, full_reply))
                    conn.execute("UPDATE chats SET updated_at = CURRENT_TIMESTAMP WHERE id = ?", (chat_id,))
            yield f"data: {json.dumps({'type': 'done', 'chat_id': chat_id}, ensure_ascii=False)}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'content': str(e)}, ensure_ascii=False)}\n\n"

    return Response(stream_with_context(generate()), mimetype="text/event-stream")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5050))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
