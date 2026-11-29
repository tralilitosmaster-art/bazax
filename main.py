import os
import re
import time
import secrets
import sqlite3
import datetime
import threading
from collections import defaultdict, deque
from contextlib import closing
from urllib.parse import urlencode

import requests
from flask import Flask, render_template, render_template_string, request, jsonify, redirect, session
from jinja2 import TemplateNotFound
from werkzeug.middleware.proxy_fix import ProxyFix
import discord
from discord.ext import commands
from discord.ui import Button, View
from dotenv import load_dotenv

load_dotenv()

# ==========================================
# НАСТРОЙКИ
# ==========================================
TOKEN = os.getenv("DISCORD_BOT_TOKEN")
CHANNEL_ID = int(os.getenv("ACCOUNT_CHANNEL_ID", 0))
GUILD_ID = int(os.getenv("GUILD_ID", 0))
CLIENT_ID = os.getenv("CLIENT_ID")
CLIENT_SECRET = os.getenv("CLIENT_SECRET")
REDIRECT_URI = os.getenv("REDIRECT_URI")
VERIFIED_ROLE_ID = int(os.getenv("VERIFIED_ROLE_ID", 0))
ANTIRAID_LOG_ID = int(os.getenv("ANTIRAID_LOG_ID", 0))

# Новые переменные (все необязательные, кроме SECRET_KEY для стабильных сессий)
ADMIN_ID = os.getenv("ADMIN_ID", "1465756682566242325")
PUBLIC_URL = os.getenv("PUBLIC_URL", "https://bazax.onrender.com").rstrip("/")
TRUST_PROXY = os.getenv("TRUST_PROXY", "1") == "1"   # Render стоит за прокси
ANTIRAID_TRUSTED_IDS = {int(x) for x in os.getenv("ANTIRAID_TRUSTED_IDS", "").replace(" ", "").split(",") if x.isdigit()}

SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY:
    SECRET_KEY = secrets.token_hex(32)
    print("[!] SECRET_KEY не задан: сессии сбросятся при каждом перезапуске. Задай SECRET_KEY в переменных окружения.")

DB_PATH = "/data/bazax_users.db" if os.path.exists("/data") else "bazax_users.db"

VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,31}$")
FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
SID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

# ==========================================
# ЖИВАЯ СТАТИСТИКА (В ПАМЯТИ)
# ==========================================
# Один вызов API = +1 в счётчике. Запись живёт SESSION_TTL секунд, повторный вызов
# с тем же идентификатором только продлевает её (клиент шлёт пинг раз в ~60 секунд).
SESSION_TTL = 120
MAX_TRACKED = 5000
_stats_lock = threading.Lock()
ACTIVE_SITE_USERS = {}      # sid посетителя -> timestamp
ACTIVE_INJECTOR_USERS = {}  # "discord_id:hwid" -> timestamp


def clean_old_sessions():
    now = time.time()
    with _stats_lock:
        for store in (ACTIVE_SITE_USERS, ACTIVE_INJECTOR_USERS):
            for ident in [i for i, ts in store.items() if now - ts > SESSION_TTL]:
                del store[ident]


def _touch(store, ident):
    clean_old_sessions()
    with _stats_lock:
        if ident not in store and len(store) >= MAX_TRACKED:
            return False
        store[ident] = time.time()
    return True


_rate = defaultdict(deque)
_rate_lock = threading.Lock()


def rate_limited(bucket, limit, window=60):
    key = (bucket, request.remote_addr or "?")
    now = time.time()
    with _rate_lock:
        if len(_rate) > 20000:
            _rate.clear()
        q = _rate[key]
        while q and now - q[0] > window:
            q.popleft()
        if len(q) >= limit:
            return True
        q.append(now)
    return False


# ==========================================
# БАЗА ДАННЫХ
# ==========================================
def db():
    return sqlite3.connect(DB_PATH, timeout=10)


def generate_key():
    return "baza-" + secrets.token_urlsafe(18)


def init_db():
    with closing(db()) as conn, conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS users (discord_id TEXT PRIMARY KEY, plan TEXT, key TEXT UNIQUE, cloud_limit INTEGER, devices TEXT)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS deleted_users (discord_id TEXT PRIMARY KEY, delete_time INTEGER)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS key_history (key TEXT PRIMARY KEY, discord_id TEXT, created_at INTEGER)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS releases (id INTEGER PRIMARY KEY AUTOINCREMENT, version TEXT, filename TEXT, changelog TEXT, is_beta INTEGER, date_added TEXT)''')
        # Миграция: общеизвестный ключ "bazabystit" заменяем на уникальный
        for (uid,) in conn.execute("SELECT discord_id FROM users WHERE key = 'bazabystit'").fetchall():
            new_key = generate_key()
            conn.execute("UPDATE users SET key = ? WHERE discord_id = ?", (new_key, uid))
            conn.execute("INSERT INTO key_history VALUES (?, ?, ?)", (new_key, uid, int(time.time())))


def get_user(user_id):
    with closing(db()) as conn:
        return conn.execute("SELECT plan, key, cloud_limit, devices FROM users WHERE discord_id = ?", (str(user_id),)).fetchone()


def delete_user(user_id):
    with closing(db()) as conn, conn:
        conn.execute("DELETE FROM users WHERE discord_id = ?", (str(user_id),))
        conn.execute("INSERT OR REPLACE INTO deleted_users VALUES (?, ?)", (str(user_id), int(time.time())))


def get_or_create_user(user_id):
    with closing(db()) as conn, conn:
        row = conn.execute("SELECT plan, key FROM users WHERE discord_id = ?", (user_id,)).fetchone()
        if row:
            return row
        for _ in range(5):
            key = generate_key()
            try:
                conn.execute("INSERT INTO users VALUES (?, ?, ?, ?, ?)", (user_id, "FREE", key, 5, ""))
                conn.execute("INSERT INTO key_history VALUES (?, ?, ?)", (key, user_id, int(time.time())))
                return ("FREE", key)
            except sqlite3.IntegrityError:
                conn.rollback()
                row = conn.execute("SELECT plan, key FROM users WHERE discord_id = ?", (user_id,)).fetchone()
                if row:
                    return row
        raise RuntimeError("could not create a unique key")


init_db()

# ==========================================
# FLASK СЕРВЕР
# ==========================================
app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=bool(REDIRECT_URI and REDIRECT_URI.startswith("https://")),
    PERMANENT_SESSION_LIFETIME=datetime.timedelta(days=30),
    MAX_CONTENT_LENGTH=64 * 1024,
)
if TRUST_PROXY:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


@app.after_request
def add_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route('/')
def index():
    try:
        return render_template('index.html')
    except TemplateNotFound:
        return "BazaX API is alive", 200


@app.route('/dashboard')
def dashboard():
    try:
        return render_template('dashboard.html')
    except TemplateNotFound:
        return "Dashboard not found", 404


@app.route('/logout')
def logout():
    session.clear()
    return redirect('/')


@app.route('/login')
def login():
    state = secrets.token_urlsafe(24)
    session['oauth_state'] = state
    params = urlencode({
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": "identify",
        "state": state,
    })
    return redirect(f"https://discord.com/api/oauth2/authorize?{params}")


CALLBACK_PAGE = """<html><head><meta charset="UTF-8"></head>
<body style="background: #09090b; color: white; text-align: center; padding-top: 50px; font-family: sans-serif;">
    <h2 style="color: #e6192a;">Авторизация успешна!</h2>
    <p>Перенаправляем...</p>
    <script>
        localStorage.setItem('bazax_id', {{ uid|tojson }});
        localStorage.setItem('bazax_user', JSON.stringify({{ profile|tojson }}));
        window.location.href = "/dashboard";
    </script>
</body></html>"""


@app.route('/callback')
def callback():
    code = request.args.get('code')
    state = request.args.get('state') or ""
    expected = session.pop('oauth_state', "")
    if not code:
        return "Ошибка: Код не получен", 400
    if not expected or not secrets.compare_digest(state, expected):
        return "Ошибка: неверный state, начни вход заново через /login", 400

    data = {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI}
    try:
        r = requests.post("https://discord.com/api/oauth2/token", data=data, timeout=10)
        if r.status_code != 200:
            return "Ошибка токена Discord", 400
        access_token = r.json()['access_token']
        user_resp = requests.get("https://discord.com/api/users/@me", headers={"Authorization": f"Bearer {access_token}"}, timeout=10)
        user_data = user_resp.json()
        user_id = str(user_data['id'])
        username = str(user_data['username'])
    except (requests.RequestException, KeyError, ValueError):
        return "Ошибка связи с Discord, попробуй ещё раз", 502
    avatar_hash = user_data.get('avatar')

    plan, key = get_or_create_user(user_id)

    if GUILD_ID and VERIFIED_ROLE_ID and TOKEN:
        bot_headers = {"Authorization": f"Bot {TOKEN}", "Content-Type": "application/json"}
        try:
            requests.put(f"https://discord.com/api/guilds/{GUILD_ID}/members/{user_id}/roles/{VERIFIED_ROLE_ID}", headers=bot_headers, timeout=10)
        except requests.RequestException:
            pass

    avatar_url = f"https://cdn.discordapp.com/avatars/{user_id}/{avatar_hash}.png" if avatar_hash else "https://cdn.discordapp.com/embed/avatars/0.png"

    session.clear()
    session['uid'] = user_id
    session.permanent = True
    return render_template_string(CALLBACK_PAGE, uid=user_id, profile={"username": username, "avatar": avatar_url})


# --- API СТАТИСТИКИ ---
@app.route('/api/stats', methods=['GET'])
def get_stats():
    clean_old_sessions()
    with closing(db()) as conn:
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    with _stats_lock:
        playing, online = len(ACTIVE_INJECTOR_USERS), len(ACTIVE_SITE_USERS)
    # total = сколько Discord-аккаунтов привязано (строк в users)
    return jsonify({"playing": playing, "online": online, "total": total_users})


@app.route('/api/ping', methods=['POST'])
def ping_site():
    """Сайт: один вызов = +1 Online. Тело: {"sid": "<случайный id браузера, 8-64 символа>"}"""
    if rate_limited('ping', 120):
        return jsonify({"status": "error", "message": "Too many requests"}), 429
    data = request.get_json(silent=True) or {}
    sid = str(data.get('sid') or data.get('id') or "")
    if not SID_RE.match(sid):
        return jsonify({"status": "error", "message": "Invalid sid"}), 400
    if not _touch(ACTIVE_SITE_USERS, sid):
        return jsonify({"status": "error", "message": "Server busy"}), 503
    return jsonify({"status": "ok"})


def _injector_ident(data):
    key = str(data.get('key') or "")
    if not key or len(key) > 128:
        return None, (jsonify({"status": "error", "message": "Key is required"}), 400)
    with closing(db()) as conn:
        row = conn.execute("SELECT discord_id FROM users WHERE key = ?", (key,)).fetchone()
    if not row:
        return None, (jsonify({"status": "error", "message": "Invalid key"}), 401)
    hwid = str(data.get('hwid') or "default").strip()[:128] or "default"
    return f"{row[0]}:{hwid}", None


@app.route('/api/ping_injector', methods=['POST'])
def ping_injector():
    """Инжектор: один вызов = +1 Playing. Тело: {"key": "...", "hwid": "..."} (hwid необязателен).
    Один и тот же key+hwid считается один раз, повторный вызов продлевает запись на 2 минуты."""
    if rate_limited('inj', 120):
        return jsonify({"status": "error", "message": "Too many requests"}), 429
    ident, err = _injector_ident(request.get_json(silent=True) or {})
    if err:
        return err
    if not _touch(ACTIVE_INJECTOR_USERS, ident):
        return jsonify({"status": "error", "message": "Server busy"}), 503
    return jsonify({"status": "ok"})


@app.route('/api/injector_offline', methods=['POST'])
def injector_offline():
    """Инжектор закрылся: сразу убрать из Playing (иначе запись исчезнет сама через 2 минуты)."""
    if rate_limited('inj', 120):
        return jsonify({"status": "error", "message": "Too many requests"}), 429
    ident, err = _injector_ident(request.get_json(silent=True) or {})
    if err:
        return err
    with _stats_lock:
        ACTIVE_INJECTOR_USERS.pop(ident, None)
    return jsonify({"status": "ok"})


# --- СИСТЕМА ВЕРСИЙ ---
@app.route('/api/releases', methods=['GET'])
def get_releases():
    with closing(db()) as conn:
        rows = conn.execute("SELECT id, version, filename, changelog, is_beta, date_added FROM releases ORDER BY date_added DESC, id DESC").fetchall()
    return jsonify([{"id": r[0], "version": r[1], "filename": r[2], "changelog": r[3], "is_beta": bool(r[4]), "date": r[5]} for r in rows])


@app.route('/api/add_release', methods=['POST'])
def add_release():
    uid = session.get('uid')
    if not uid:
        return jsonify({"status": "error", "message": "Login required"}), 401
    if str(uid) != ADMIN_ID:
        return jsonify({"status": "error", "message": "Access Denied"}), 403

    data = request.get_json(silent=True) or {}
    version = str(data.get('version') or "").strip()
    filename = str(data.get('filename') or "").strip()
    changelog = str(data.get('changelog') or "")[:2000]
    if not VERSION_RE.match(version):
        return jsonify({"status": "error", "message": "Bad version (letters, digits, . _ + -, up to 32 chars)"}), 400
    if not FILENAME_RE.match(filename) or ".." in filename:
        return jsonify({"status": "error", "message": "Bad filename (letters, digits, . _ -, no folders)"}), 400

    with closing(db()) as conn, conn:
        conn.execute("INSERT INTO releases (version, filename, changelog, is_beta, date_added) VALUES (?, ?, ?, ?, ?)",
                     (version, filename, changelog, 1 if data.get('is_beta') is True else 0, time.strftime("%Y-%m-%d")))
    file_found = os.path.isfile(os.path.join(app.static_folder or "static", filename))
    return jsonify({"status": "success", "file_found": file_found})


@app.route('/api/dashboard_data', methods=['GET'])
def dashboard_data():
    uid = session.get('uid')
    if not uid:
        return jsonify({"error": "Not authorized"}), 401
    with closing(db()) as conn:
        row = conn.execute("SELECT plan, key, cloud_limit, devices FROM users WHERE discord_id = ?", (str(uid),)).fetchone()
    if not row:
        session.clear()
        return jsonify({"error": "User not found"}), 404
    return jsonify({"plan": row[0], "key": row[1], "cloud_limit": row[2], "devices": row[3] if row[3] else "Нет устройств",
                    "used_cloud": 0, "is_admin": str(uid) == ADMIN_ID})


@app.route('/api/get_info', methods=['GET'])
def get_info():
    if rate_limited('info', 60):
        return jsonify({"status": "error", "message": "Too many requests"}), 429
    key = request.args.get('key')
    hwid = (request.args.get('hwid') or 'Unknown_Device').strip()[:128] or 'Unknown_Device'
    if not key or len(key) > 128:
        return jsonify({"status": "error", "message": "Key is required"}), 400
    with closing(db()) as conn, conn:
        row = conn.execute("SELECT discord_id, plan, cloud_limit, devices FROM users WHERE key = ?", (key,)).fetchone()
        if not row:
            return jsonify({"status": "error", "message": "Invalid key"}), 401
        discord_id, plan, cloud_limit, devices = row
        device_list = [d for d in (devices or "").split(", ") if d]
        if hwid not in device_list:
            device_list.append(hwid)
            conn.execute("UPDATE users SET devices = ? WHERE key = ?", (", ".join(device_list), key))
    features = {"internal": True, "beta_test": plan == "BOOST", "all_functions": plan == "BOOST"}
    return jsonify({"status": "success", "plan": plan, "cloud_limit_mb": cloud_limit, "features": features})


# --- SCRIPT HUB (прокси к ScriptBlox) ---
SCRIPTHUB_ALLOWED = {"q", "page", "max", "mode", "patched", "key", "universal", "verified", "sortBy", "order"}


@app.route('/api/scripthub', methods=['GET'])
def scripthub():
    if rate_limited('hub', 60):
        return jsonify({"message": "Too many requests"}), 429
    params = {k: v for k, v in request.args.items() if k in SCRIPTHUB_ALLOWED}
    q = params.get("q", "").strip()
    if not q or len(q) > 100:
        return jsonify({"message": "q is required (max 100 chars)"}), 400
    try:
        r = requests.get("https://scriptblox.com/api/script/search", params=params, timeout=10)
    except requests.RequestException:
        return jsonify({"message": "upstream unavailable"}), 502
    return r.content, r.status_code, {"Content-Type": "application/json"}


def run_web():
    port = int(os.environ.get("PORT", 8080))
    app.run(host='0.0.0.0', port=port)


# ==========================================
# DISCORD БОТ И АНТИРЕЙД
# ==========================================
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
intents.guilds = True
intents.moderation = True

bot = commands.Bot(command_prefix="!", intents=intents)
panel_posted = False


async def log_raid(guild, action, target, moderator):
    if not ANTIRAID_LOG_ID:
        return
    channel = guild.get_channel(ANTIRAID_LOG_ID)
    if channel:
        embed = discord.Embed(title="🚨 АНТИРЕЙД СРАБОТАЛ", color=0xff0000)
        embed.add_field(name="Действие", value=action, inline=False)
        embed.add_field(name="Цель", value=target, inline=False)
        embed.add_field(name="Нарушитель", value=f"{moderator.mention} (`{moderator.id}`)", inline=False)
        try:
            await channel.send(embed=embed)
        except discord.HTTPException:
            pass


async def find_actor(guild, action, target_id):
    """Кто на самом деле совершил действие: ищем свежую запись аудита именно про этот объект."""
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        async for entry in guild.audit_logs(limit=6, action=action):
            if entry.target is not None and entry.target.id == target_id and (now - entry.created_at).total_seconds() < 15:
                return entry.user
    except discord.HTTPException:
        pass
    return None


def is_exempt(guild, user):
    if user.id in (bot.user.id, guild.owner_id) or user.id in ANTIRAID_TRUSTED_IDS:
        return True
    member = guild.get_member(user.id)
    return bool(member and member.guild_permissions.administrator)


async def punish(guild, actor, reason, action, target, cleanup=None):
    if cleanup:
        try:
            await cleanup()
        except discord.HTTPException as e:
            print(f"[antiraid] cleanup failed: {e}")
    try:
        await guild.ban(actor, reason=reason)
    except discord.HTTPException as e:
        print(f"[antiraid] ban failed for {actor.id}: {e}")
        return
    await log_raid(guild, action, target, actor)


@bot.event
async def on_guild_channel_delete(channel):
    guild = channel.guild
    actor = await find_actor(guild, discord.AuditLogAction.channel_delete, channel.id)
    if actor is None or is_exempt(guild, actor):
        return
    await punish(guild, actor, "BazaX Anti-Raid: Unauthorized channel deletion", "Удаление канала", channel.name)


@bot.event
async def on_guild_channel_create(channel):
    guild = channel.guild
    actor = await find_actor(guild, discord.AuditLogAction.channel_create, channel.id)
    if actor is None or is_exempt(guild, actor):
        return
    await punish(guild, actor, "BazaX Anti-Raid: Channel spamming", "Создание канала (Спам)", channel.name, cleanup=channel.delete)


@bot.event
async def on_guild_role_delete(role):
    guild = role.guild
    actor = await find_actor(guild, discord.AuditLogAction.role_delete, role.id)
    if actor is None or is_exempt(guild, actor):
        return
    await punish(guild, actor, "BazaX Anti-Raid: Unauthorized role deletion", "Удаление роли", role.name)


class AccountView(View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Login / Create", style=discord.ButtonStyle.success, custom_id="btn_login")
    async def btn_login(self, interaction: discord.Interaction, button: Button):
        await interaction.response.send_message(f"🔗 **Авторизация**\n{PUBLIC_URL}/login", ephemeral=True)

    @discord.ui.button(label="Your Plan", style=discord.ButtonStyle.secondary, custom_id="btn_plan")
    async def btn_plan(self, interaction: discord.Interaction, button: Button):
        user = get_user(interaction.user.id)
        if not user:
            await interaction.response.send_message("❌ Сначала авторизуйся.", ephemeral=True)
            return
        plan = user[0]
        desc = "5 MB Cloud\nInternal\n❌ Beta" if plan == "FREE" else "100 MB Cloud\nInternal\n✅ Beta"
        embed = discord.Embed(title=f"💎 Plan: {plan}", description=desc, color=0x5865F2)
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def _setup_hook():
    bot.add_view(AccountView())


bot.setup_hook = _setup_hook


@bot.event
async def on_ready():
    global panel_posted
    print(f"[+] Бот {bot.user} запущен! Антирейд активен.")
    if panel_posted:
        return  # on_ready может сработать повторно при переподключении
    channel = bot.get_channel(CHANNEL_ID)
    if channel:
        panel_posted = True
        async for message in channel.history(limit=10):
            if message.author == bot.user:
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass
        embed = discord.Embed(title="**ACCOUNT**", description="Your system is already open here! Where do we start?", color=0x2b2d31)
        await channel.send(embed=embed, view=AccountView())


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("DISCORD_BOT_TOKEN не задан")
    threading.Thread(target=run_web, daemon=True).start()
    bot.run(TOKEN)

