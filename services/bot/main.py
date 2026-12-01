# -*- coding: utf-8 -*-
import discord
from discord import app_commands
import os
from dotenv import load_dotenv
import threading
from http.server import SimpleHTTPRequestHandler, HTTPServer
from deep_translator import GoogleTranslator

import sqlite3
import datetime
import time
from discord.ext import tasks
import google.generativeai as genai
import asyncio
import re
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Optional

load_dotenv()

DB_PATH = "bot_data.db"
# DATABASE_URL が設定されている時だけ Postgres を使い、未設定時は従来通り SQLite を使う。
# Render の無料プランには永続ディスクがないため、再起動で消える問題は
# 外部の無料 Postgres（Neon 等）の URL を DATABASE_URL に入れることで解消する。
DATABASE_URL = os.getenv("DATABASE_URL", "")
USE_POSTGRES = bool(DATABASE_URL)

def _translate_sql(sql):
    if not USE_POSTGRES:
        return sql
    sql = sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")
    m = re.match(r"\s*INSERT OR REPLACE INTO (\w+)\s*\(([^)]+)\)\s*VALUES\s*\((.*)\)\s*$", sql, re.IGNORECASE | re.DOTALL)
    if m:
        table, cols_raw, vals_raw = m.group(1), m.group(2), m.group(3)
        cols = [c.strip() for c in cols_raw.split(",")]
        pk = {"settings": "key", "users": "user_id", "sticky_messages": "channel_id"}.get(table)
        if pk:
            rest = [c for c in cols if c != pk]
            sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in rest)
            vals_raw = vals_raw.replace("?", "%s")
            return f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({vals_raw}) ON CONFLICT ({pk}) DO UPDATE SET {sets}"
    return sql.replace("?", "%s")

class _Cursor:
    def __init__(self, cur):
        self._cur = cur
    def execute(self, sql, params=()):
        return self._cur.execute(_translate_sql(sql), params)
    def __getattr__(self, name):
        return getattr(self._cur, name)

class _Connection:
    def __init__(self, conn):
        self._conn = conn
    def cursor(self):
        return _Cursor(self._conn.cursor())
    def __getattr__(self, name):
        return getattr(self._conn, name)

def db_connect():
    if USE_POSTGRES:
        import psycopg2
        # connect_timeout: Neonがスリープ/不調のとき無限待機し、イベントループごと
        # 凍結するのを防ぐ（2026/12/1のDM無返信・約30分のgateway停止の原因）。
        return _Connection(psycopg2.connect(DATABASE_URL, connect_timeout=10))
    return _Connection(sqlite3.connect(DB_PATH))
def init_db():
    conn = db_connect()
    c = conn.cursor()
    c.execute('CREATE TABLE IF NOT EXISTS users (user_id BIGINT PRIMARY KEY, xp INTEGER DEFAULT 0, level INTEGER DEFAULT 1)')
    c.execute('CREATE TABLE IF NOT EXISTS knowledge (id INTEGER PRIMARY KEY AUTOINCREMENT, content TEXT)')
    c.execute('CREATE TABLE IF NOT EXISTS schedules (id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id BIGINT, send_at TEXT, message TEXT)')
    c.execute('CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)')
    c.execute('CREATE TABLE IF NOT EXISTS event_reminders (event_id TEXT PRIMARY KEY, reminded_at TEXT)')
    c.execute('CREATE TABLE IF NOT EXISTS sticky_messages (channel_id TEXT PRIMARY KEY, message_id TEXT)')
    if USE_POSTGRES:
        # 旧INTEGER(int4)スキーマは19桁のDiscord IDを格納できず、XP付与や予約登録が
        # NumericValueOutOfRangeで失敗していた。既存DBもBIGINTへ移行する。
        for table, column in (("users", "user_id"), ("schedules", "channel_id")):
            try:
                c.execute(
                    "SELECT data_type FROM information_schema.columns WHERE table_name = ? AND column_name = ?",
                    (table, column),
                )
                row = c.fetchone()
                if row and row[0] == "integer":
                    c.execute(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE BIGINT")
                    conn.commit()
                    print(f"Migrated {table}.{column} to BIGINT", flush=True)
            except Exception as e:
                print(f"Schema migration skipped for {table}.{column}: {e}", flush=True)
    conn.commit()
    conn.close()
init_db()

try:
    genai.configure(api_key=os.getenv("GEMINI_API_KEY", ""))
    generation_config = {"temperature": 0.2}
except:
    pass

def get_knowledge_context():
    conn = db_connect()
    c = conn.cursor()
    c.execute('SELECT content FROM knowledge')
    rows = c.fetchall()
    conn.close()
    return "\n---\n".join([r[0] for r in rows])

def embed_query(text: str):
    """質問文を意味ベクトルに変換する。失敗時はNone。"""
    try:
        # request_options timeout: APIが無応答のときに無限に待たない
        r = genai.embed_content(
            model="models/gemini-embedding-001",
            content=text[:1500],
            task_type="retrieval_query",
            request_options={"timeout": 10},
        )
        return "[" + ",".join(str(float(x)) for x in r["embedding"]) + "]"
    except Exception:
        return None

def search_discord_history(query: str, limit: int = 8):
    """過去のDiscord投稿から関連するものを探す（意味検索→言葉検索の順）。Postgres専用。"""
    try:
        conn = db_connect()
        c = conn.cursor()
        vec = embed_query(query)
        if vec:
            c.execute('SELECT place, author, ts, content FROM discord_messages WHERE embedding IS NOT NULL ORDER BY embedding <=> ?::vector LIMIT ?', (vec, limit))
            rows = c.fetchall()
            if rows:
                conn.close()
                return rows
        c.execute('SELECT place, author, ts, content FROM discord_messages WHERE similarity(content, ?) > 0.05 ORDER BY similarity(content, ?) DESC LIMIT ?', (query, query, limit))
        rows = c.fetchall()
        conn.close()
        return rows
    except Exception:
        return []

def log_discord_message(message) -> None:
    """新しい投稿をRAG用に記録する（Bot自身の投稿は除く）。"""
    content = (message.content or "").strip()
    if not content:
        return
    ch = message.channel
    is_thread = isinstance(ch, discord.Thread)
    name = getattr(ch, 'name', None) or str(ch.id)
    guild_name = message.guild.name if message.guild else "DM"
    author_name = getattr(message.author, 'global_name', None) or getattr(message.author, 'name', 'unknown')
    conn = db_connect()
    c = conn.cursor()
    c.execute('INSERT INTO discord_messages (msg_id, guild_name, place, place_id, is_thread, author, is_bot, ts, content) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (msg_id) DO NOTHING',
              (str(message.id), guild_name, "#" + name, str(ch.id), is_thread, author_name, False, message.created_at.isoformat(), message.content))
    conn.commit()
    try:
        vec = embed_query(message.content)
        if vec:
            c.execute('UPDATE discord_messages SET embedding = ?::vector WHERE msg_id = ?', (vec, str(message.id)))
            conn.commit()
    except Exception as e:
        print(f"Embed log failed: {e}")
    conn.close()

async def _log_message_background(message) -> None:
    """DB保存+埋め込みをワーカースレッドで行う（イベントループを塞がない）。"""
    try:
        await asyncio.to_thread(log_discord_message, message)
    except Exception as e:
        print(f"History log failed: {type(e).__name__}: {e}")

def run_recovery_merge(old_url: str):
    """旧NeonDBが読めるようになったら設定・予約・投稿・意味ベクトルを新DBへ統合する。戻り値=(完了bool, 要約str)。"""
    import psycopg2
    from psycopg2.extras import execute_values
    try:
        old = psycopg2.connect(old_url, connect_timeout=10)
    except Exception:
        return (False, "old DB still unreachable")
    try:
        o = old.cursor()
        o.execute("SELECT 1")
        o.execute("SELECT count(*) FROM discord_messages")
        old_total = o.fetchone()[0]
    except Exception as e:
        old.close()
        return (False, f"old DB error: {e}")

    conn = db_connect()
    c = conn.cursor()
    # 既に完了印があるなら二度としない
    c.execute("SELECT value FROM settings WHERE key='recovery_done'")
    if c.fetchone():
        conn.close()
        old.close()
        return (True, "already merged")

    # --- settings（完了印以外を取り込む） ---
    o.execute("SELECT key, value FROM settings")
    old_settings = [r for r in o.fetchall() if r[0] != 'recovery_done']
    for k, v in old_settings:
        c.execute("INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (k, v,))
    conn.commit()

    # --- イベント発報済み（重複防止） ---
    o.execute("SELECT event_id, reminded_at FROM event_reminders")
    rem = o.fetchall()
    if rem:
        execute_values(c, "INSERT INTO event_reminders (event_id, reminded_at) VALUES %s ON CONFLICT (event_id) DO NOTHING", rem)
        conn.commit()

    # --- 予約送信（未来のものだけ。過去の遅延分は送らない） ---
    jst = datetime.timezone(datetime.timedelta(hours=9))
    now_str = datetime.datetime.now(jst).strftime("%Y-%m-%d %H:%M")
    o.execute("SELECT id, channel_id, send_at, message FROM schedules WHERE send_at > %s", (now_str,))
    sch = o.fetchall()
    sch_n = 0
    if sch:
        execute_values(c, "INSERT INTO schedules (id, channel_id, send_at, message) VALUES %s ON CONFLICT (id) DO NOTHING",
                       [(int(r[0]), int(r[1]), r[2], r[3]) for r in sch])
        conn.commit()
        sch_n = len(sch)

    # --- 投稿＋意味ベクトル復元（欠けているmsg_idのみ追加・既存は温存） ---
    o.execute("""SELECT msg_id, guild_name, place, place_id, is_thread, author, is_bot, ts, content, embedding
                 FROM discord_messages ORDER BY msg_id""")
    added = 0
    vectors = 0
    while True:
        batch = o.fetchmany(500)
        if not batch:
            break
        for r in batch:
            if r[9] is None:
                c.execute("INSERT INTO discord_messages (msg_id, guild_name, place, place_id, is_thread, author, is_bot, ts, content) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (msg_id) DO NOTHING",
                          (r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8]))
            else:
                c.execute("INSERT INTO discord_messages (msg_id, guild_name, place, place_id, is_thread, author, is_bot, ts, content, embedding) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::vector) ON CONFLICT (msg_id) DO NOTHING",
                          (r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], str(r[9])))
                vectors += 1
            if c.rowcount and c.rowcount > 0:
                added += 1
        conn.commit()
    conn.autocommit = True

    c.execute("INSERT INTO settings (key, value) VALUES ('recovery_done', %s)", (datetime.datetime.now(jst).isoformat(),))
    conn.commit()
    conn.close()
    old.close()
    summary = f"settings={len(old_settings)} reminders={len(rem)} schedules={sch_n} old_msgs={old_total} added={added} vectors={vectors}"
    return (True, summary)

def embed_backfill_once(max_rows: int = 150):
    """未埋め込みの投稿をまとめて意味化する。戻り値=(処理数, 残り数)。429時は休憩込みで自動継続。"""
    conn = db_connect()
    c = conn.cursor()
    c.execute("SELECT count(*) FROM discord_messages WHERE embedding IS NULL AND content <> '';")
    remaining = c.fetchone()[0]
    if remaining == 0:
        conn.close()
        return (0, 0)
    c.execute("SELECT msg_id, left(content, 1500) FROM discord_messages WHERE embedding IS NULL AND content <> '' LIMIT ?", (max_rows,))
    rows = c.fetchall()
    done = 0
    for mid, text in rows:
        vec = None
        for attempt in range(3):
            try:
                r = genai.embed_content(
                    model="models/gemini-embedding-001",
                    content=text,
                    task_type="retrieval_document",
                    request_options={"timeout": 15},
                )
                vec = "[" + ",".join(str(float(x)) for x in r["embedding"]) + "]"
                break
            except Exception as e:
                if "429" in str(e):
                    break  # 上限中：この周期はここまで
                time.sleep(20)
        if not vec:
            break  # 上限中：この周期はここまで
        c.execute("UPDATE discord_messages SET embedding = ?::vector WHERE msg_id = ?", (vec, mid))
        conn.commit()
        done += 1
        time.sleep(1.0)
    c.execute("SELECT count(*) FROM discord_messages WHERE embedding IS NULL AND content <> '';")
    remaining_after = c.fetchone()[0]
    conn.close()
    return (done, remaining_after)

def get_server_structure_context(guild: discord.Guild = None) -> str:
    if not guild:
        return ""
    lines = ["【現在のDiscordサーバーの構造・チャンネル・ロール情報】"]
    lines.append("■ チャンネル一覧 (名前 & ID):")
    for cat in guild.categories:
        lines.append(f"・カテゴリ「{cat.name}」")
        for ch in cat.channels:
            lines.append(f"  - #{ch.name} (ID: {ch.id})")
    no_cat = [c for c in guild.channels if c.category is None and not isinstance(c, discord.CategoryChannel)]
    if no_cat:
        lines.append("・カテゴリなし:")
        for ch in no_cat:
            lines.append(f"  - #{ch.name} (ID: {ch.id})")
            
    lines.append("■ ロール一覧 (名前 & ID):")
    for r in guild.roles:
        if not r.is_default():
            lines.append(f"  - @{r.name} (ID: {r.id})")
            
    return "\n".join(lines)

# --- Gemini生成の多段フォールバック ---
# 新flash系モデルは無料枠が「1日20リクエスト/モデル」のため、上限到達で429になったら
# 異なるモデルIDへ切り替えて日次リクエスト枠を稼ぐ（リセット日内で有効）。
_GEN_EXHAUSTED = {"date": "", "models": set()}

def _gen_model_candidates():
    today = datetime.date.today().isoformat()
    if _GEN_EXHAUSTED["date"] != today:
        _GEN_EXHAUSTED["date"] = today
        _GEN_EXHAUSTED["models"] = set()
    base = GEMINI_MODEL or 'gemini-flash-latest'
    ordered = []
    # 2026/12時点で gemini-flash-latest / gemini-3.5-flash は504が頻発するため、
    # 安定して1秒前後で応答するliteを第一候補にし、baseを品質フォールバックにする。
    for m in ['gemini-flash-lite-latest', base, 'gemini-3.5-flash']:
        if m and m not in _GEN_EXHAUSTED["models"] and m not in ordered:
            ordered.append(m)
    if not ordered:
        _GEN_EXHAUSTED["models"] = set()
        ordered = [base]
    return ordered

def generate_with_fallback(prompt, system_instruction=None):
    """別モデルへの切替を試みる。日次上限429だけでなく504等の一時障害でも次へ。"""
    last_err = None
    for name in _gen_model_candidates():
        try:
            if system_instruction is not None:
                model = genai.GenerativeModel(name, system_instruction=system_instruction, generation_config=generation_config)
            else:
                model = genai.GenerativeModel(name, generation_config=generation_config)
            # timeout: 生成が無応答のままワーカースレッドを占有し続けるのを防ぐ
            response = model.generate_content(prompt, request_options={"timeout": 90})
            return response.text
        except Exception as e:
            last_err = e
            es = str(e)
            if "429" in es and "GenerateRequestsPerDay" in es:
                _GEN_EXHAUSTED["models"].add(name)
            # 旧: 429以外は即raise → 先頭モデルの504で正常なliteを使わず失敗していた。
            # 504/タイムアウト/404等でも次のモデルを試す。
            print(f"Gemini model {name} failed: {type(e).__name__}: {es[:120]}", flush=True)
            continue
    raise last_err if last_err else RuntimeError("No available Gemini model")

# --- 毎朝のAIニュース: Google News RSS連携 ---
# Geminiの学習データに頼ると数ヶ月前の話題が混じるため、キー不要のGoogle News RSSから
# 直近48時間のAI関連見出しを取得し、その事実ベースでGeminiに要約させる。
def fetch_latest_ai_news(limit: int = 24):
    """Google News RSSから直近48時間のAI関連見出しを取得する。戻り値=[(title, link, source), ...]、失敗時は空リスト。"""
    query = "AI OR 生成AI OR LLM OR ChatGPT when:2d"
    url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=ja&gl=JP&ceid=JP:ja"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (HackathonBot; +https://github.com/taku010201040/HackathonBot)"})
    items = []
    try:
        with urllib.request.urlopen(req, timeout=25) as res:
            root = ET.fromstring(res.read())
        for el in root.iter("item"):
            title = (el.findtext("title") or "").strip()
            link = (el.findtext("link") or "").strip()
            src_el = el.find("source")
            source = (src_el.text or "").strip() if src_el is not None else ""
            if title and link:
                items.append((title, link, source))
            if len(items) >= limit:
                break
    except Exception as e:
        print(f"Google News RSS fetch error: {e}")
        return []
    return items

async def ask_gemini(prompt: str, guild: discord.Guild = None) -> str:
    if not os.getenv("GEMINI_API_KEY"):
        return "Gemini APIキーが設定されていません。"
    # DB/埋め込みは同期I/O。イベントループ上で直接呼ぶとNeonやGeminiの応答待ちで
    # heartbeat含む全処理が止まるため、ワーカースレッドに逃がし、待ち時間にも上限を設ける。
    # 失敗・タイムアウト時は空コンテキストで続行し、必ず返信する。
    try:
        context = await asyncio.wait_for(asyncio.to_thread(get_knowledge_context), timeout=8)
    except Exception as e:
        print(f"Knowledge context failed: {type(e).__name__}: {e}")
        context = ""
    try:
        server_struct = get_server_structure_context(guild)
    except Exception as e:
        print(f"Server structure failed: {e}")
        server_struct = ""
    try:
        discord_hits = await asyncio.wait_for(asyncio.to_thread(search_discord_history, prompt), timeout=12)
    except Exception as e:
        print(f"Discord history search skipped: {type(e).__name__}")
        discord_hits = []

    full_context = f"{context}\n\n{server_struct}".strip()
    if discord_hits:
        excerpts = "\n".join(f"・{place} {author}: {content[:200]}" for place, author, _ts, content in discord_hits)
        full_context += f"\n\n【過去のDiscordのやり取り（参考）】\n{excerpts}"
    system_instruction = f"あなたはハッカソンのサポートAIです。以下のナレッジおよびサーバー情報を参考にして回答してください。\n【情報】\n{full_context}"
    try:
        # Gemini生成(5〜30秒)は同期ブロッキング呼び出しなので必ずワーカースレッドへ。
        # そのまま実行するとイベントループが止まり、Discordのheartbeatが途切れて
        # 「一瞬切れて再接続」が起きる（11/7〜11/10の毎朝8時03分のセッション無効化と一致）。
        answer = await asyncio.to_thread(generate_with_fallback, prompt, system_instruction)
        return answer
    except Exception as e:
        es = str(e)
        if "429" in es and "GenerateRequestsPerDay" in es:
            m = re.search(r"Please retry in\s*(\S+)", es)
            wait = ""
            if m:
                wait = f"\n復旧予定: 約 `{m.group(1)}` 後"
            return f"⚠️ 今日のAI利用枠（無料）を使い切りました。枠回復後にまた呼び出してください。{wait}"
        return f"AIエラー: {e}"


load_dotenv(os.path.join(os.path.dirname(__file__), '..', '..', '.env'))

TOKEN = os.getenv('DISCORD_TOKEN')
GUILD_ID = os.getenv('DISCORD_SERVER_ID')
GEMINI_MODEL = os.getenv('GEMINI_MODEL', 'gemini-flash-latest')

def get_guild_ids():
    raw = os.getenv('DISCORD_SERVER_ID') or os.getenv('DISCORD_SERVER_IDS') or ""
    return [int(gid.strip()) for gid in re.split(r'[,;\s]+', raw) if gid.strip().isdigit()]

class RoleDropdown(discord.ui.Select):
    def __init__(self, placeholder: str, options: list[discord.SelectOption], min_values=0, max_values=1, custom_id=None, row=None):
        super().__init__(placeholder=placeholder, min_values=min_values, max_values=max_values, options=options, custom_id=custom_id, row=row)

    async def callback(self, interaction: discord.Interaction):
        # 即座に処理中状態にしてタイムアウト（3秒制限）を防止
        await interaction.response.defer(ephemeral=True)
        
        selected_role_names = self.values
        added = []
        removed = []
        for name in selected_role_names:
            role = discord.utils.get(interaction.guild.roles, name=name)
            if role:
                if role in interaction.user.roles:
                    removed.append(role)
                else:
                    added.append(role)
        if added:
            await interaction.user.add_roles(*added)
        if removed:
            await interaction.user.remove_roles(*removed)
        
        msg = f"{self.placeholder.replace('▼ ', '')} を更新しました！\n"
        if added:
            msg += f"✅ 追加: " + ", ".join([r.name for r in added]) + "\n"
        if removed:
            msg += f"❌ 解除: " + ", ".join([r.name for r in removed])
            
        # deferしているため、followup.send を使って完了を通知
        await interaction.followup.send(msg, ephemeral=True, silent=True)


class RuleVerifyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        
    @discord.ui.button(label="🟢 ルールに同意して参加する", style=discord.ButtonStyle.success, custom_id="rule_verify_accept")
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        participant_role = discord.utils.get(guild.roles, name="参加者")
        
        if not participant_role:
            try:
                participant_role = await guild.create_role(name="参加者")
            except Exception as e:
                await interaction.followup.send("エラー: 参加者ロールの取得/作成に失敗しました。管理者にお問い合わせください。", ephemeral=True, silent=True)
                return
                
        if participant_role in interaction.user.roles:
            await interaction.followup.send("既に登録が完了しています！すべてのチャンネルをご利用いただけます。", ephemeral=True, silent=True)
        else:
            try:
                await interaction.user.add_roles(participant_role)
                await interaction.followup.send("ルールへの同意を確認しました！「参加者」ロールが付与され、すべてのチャンネルが解放されました 🎉", ephemeral=True, silent=True)
            except Exception as e:
                await interaction.followup.send(f"ロールの付与に失敗しました: {e}", ephemeral=True, silent=True)

class MentorAcceptView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        
    @discord.ui.button(label="対応する", style=discord.ButtonStyle.success, custom_id="mentor_accept")
    async def accept(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(f"{interaction.user.mention} メンターが対応を開始しました！", ephemeral=False)
        button.disabled = True
        button.label = f"{interaction.user.display_name}さんが対応中"
        await interaction.message.edit(view=self)

class MentorSummonView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        
    @discord.ui.button(label="🆘 メンターを呼ぶ", style=discord.ButtonStyle.danger, custom_id="mentor_summon")
    async def summon(self, interaction: discord.Interaction, button: discord.ui.Button):
        mentor_role = discord.utils.get(interaction.guild.roles, name="メンター")
        m = mentor_role.mention if mentor_role else "メンターの皆さん"
        await interaction.channel.send(f"{m} {interaction.user.mention} さんがヘルプを求めています！", view=MentorAcceptView())
        await interaction.response.send_message("メンターを呼び出しました。", ephemeral=True)

class BasicProfileView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        
        self.add_item(RoleDropdown(
            placeholder="▼ 役割（複数選択可）", custom_id="select_job", max_values=3, row=0,
            options=[
                discord.SelectOption(label="デザイン", value="🎨 デザイン", emoji="🎨", description="UI/UX, グラフィック等"),
                discord.SelectOption(label="エンジニア", value="💻 エンジニア", emoji="💻", description="Web, アプリ, インフラ等"),
                discord.SelectOption(label="ビジネス・企画", value="📊 ビジネス・企画", emoji="📊", description="PdM, マーケ, リサーチ等"),
            ]
        ))
        self.add_item(RoleDropdown(
            placeholder="▼ 性別を選択", custom_id="select_gender", row=1,
            options=[
                discord.SelectOption(label="男", value="🚹 男", emoji="🚹"),
                discord.SelectOption(label="女", value="🚺 女", emoji="🚺"),
            ]
        ))
        self.add_item(RoleDropdown(
            placeholder="▼ 卒業年度・属性を選択", custom_id="select_grad", row=2,
            options=[
                discord.SelectOption(label="27卒", value="🎓 27卒", emoji="🎓"),
                discord.SelectOption(label="28卒", value="🎓 28卒", emoji="🎓"),
                discord.SelectOption(label="29卒", value="🎓 29卒", emoji="🎓"),
                discord.SelectOption(label="30卒", value="🎓 30卒", emoji="🎓"),
                discord.SelectOption(label="31卒以降", value="🎓 31卒以降", emoji="🎓"),
                discord.SelectOption(label="社会人", value="💼 社会人", emoji="💼"),
            ]
        ))
        self.add_item(RoleDropdown(
            placeholder="▼ 興味ある分野・職種【IT・開発系】", custom_id="select_interest_it", max_values=15, row=3,
            options=[
                discord.SelectOption(label="フロントエンドエンジニア", value="💻 フロントエンド"),
                discord.SelectOption(label="バックエンドエンジニア", value="💻 バックエンド"),
                discord.SelectOption(label="インフラ・クラウド", value="💻 インフラ・クラウド"),
                discord.SelectOption(label="モバイルアプリエンジニア", value="💻 モバイルアプリ"),
                discord.SelectOption(label="AI・機械学習エンジニア", value="💻 AI・機械学習"),
                discord.SelectOption(label="データサイエンティスト", value="💻 データサイエンス"),
                discord.SelectOption(label="セキュリティエンジニア", value="💻 セキュリティ"),
                discord.SelectOption(label="ゲームエンジニア", value="💻 ゲームエンジニア"),
                discord.SelectOption(label="QA・テスター", value="💻 QA・テスター"),
                discord.SelectOption(label="UI/UXデザイナー", value="💻 UI/UXデザイナー"),
                discord.SelectOption(label="PdM (プロダクトマネージャー)", value="💻 PdM"),
                discord.SelectOption(label="PM (プロジェクトマネージャー)", value="💻 PM"),
                discord.SelectOption(label="SRE", value="💻 SRE"),
                discord.SelectOption(label="DevRel", value="💻 DevRel"),
                discord.SelectOption(label="社内SE・情シス", value="💻 社内SE・情シス"),
            ]
        ))
        self.add_item(RoleDropdown(
            placeholder="▼ 興味ある分野・職種【ビジネス・その他】", custom_id="select_interest_biz", max_values=22, row=4,
            options=[
                discord.SelectOption(label="営業", value="🏢 営業"),
                discord.SelectOption(label="企画・マーケティング", value="🏢 企画・マーケティング"),
                discord.SelectOption(label="人事・総務・法務", value="🏢 人事・総務・法務"),
                discord.SelectOption(label="経理・財務", value="🏢 経理・財務"),
                discord.SelectOption(label="事務・アシスタント", value="🏢 事務・アシスタント"),
                discord.SelectOption(label="コンサルティング", value="🏢 コンサルティング"),
                discord.SelectOption(label="クリエイター・デザイン", value="🏢 クリエイター・デザイン"),
                discord.SelectOption(label="メディア・マスコミ", value="🏢 メディア・マスコミ"),
                discord.SelectOption(label="研究・開発", value="🏢 研究・開発"),
                discord.SelectOption(label="製造・生産管理", value="🏢 製造・生産管理"),
                discord.SelectOption(label="建築・土木", value="🏢 建築・土木"),
                discord.SelectOption(label="医療・福祉・介護", value="🏢 医療・福祉・介護"),
                discord.SelectOption(label="教育・保育", value="🏢 教育・保育"),
                discord.SelectOption(label="金融・保険", value="🏢 金融・保険"),
                discord.SelectOption(label="不動産", value="🏢 不動産"),
                discord.SelectOption(label="販売・サービス", value="🏢 販売・サービス"),
                discord.SelectOption(label="飲食・フード", value="🏢 飲食・フード"),
                discord.SelectOption(label="運輸・物流", value="🏢 運輸・物流"),
                discord.SelectOption(label="農林水産", value="🏢 農林水産"),
                discord.SelectOption(label="公務員・団体職員", value="🏢 公務員・団体職員"),
                discord.SelectOption(label="専門職（士業等）", value="🏢 専門職（士業等）"),
                discord.SelectOption(label="その他", value="🏢 その他"),
            ]
        ))

class SkillsToolsView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        
        self.add_item(RoleDropdown(
            placeholder="▼ 使用経験のある言語（複数選択可）", custom_id="select_lang", max_values=15, row=0,
            options=[
                discord.SelectOption(label="Python", value="💻 Python"),
                discord.SelectOption(label="JavaScript", value="💻 JavaScript"),
                discord.SelectOption(label="TypeScript", value="💻 TypeScript"),
                discord.SelectOption(label="Go", value="💻 Go"),
                discord.SelectOption(label="Rust", value="💻 Rust"),
                discord.SelectOption(label="C / C++", value="💻 C/C++"),
                discord.SelectOption(label="C#", value="💻 C#"),
                discord.SelectOption(label="Java", value="💻 Java"),
                discord.SelectOption(label="Ruby", value="💻 Ruby"),
                discord.SelectOption(label="PHP", value="💻 PHP"),
                discord.SelectOption(label="Swift", value="💻 Swift"),
                discord.SelectOption(label="Kotlin", value="💻 Kotlin"),
                discord.SelectOption(label="HTML/CSS", value="💻 HTML/CSS"),
                discord.SelectOption(label="SQL", value="💻 SQL"),
                discord.SelectOption(label="Dart", value="💻 Dart"),
            ]
        ))
        self.add_item(RoleDropdown(
            placeholder="▼ AI①：テキスト・開発・Google系（複数可）", custom_id="select_ai_dev", max_values=15, row=1,
            options=[
                discord.SelectOption(label="Antigravity", value="🤖 Antigravity"),
                discord.SelectOption(label="Gemini", value="🤖 Gemini"),
                discord.SelectOption(label="Google AI Studio", value="🤖 Google AI Studio"),
                discord.SelectOption(label="Vertex AI", value="🤖 Vertex AI"),
                discord.SelectOption(label="ChatGPT", value="🤖 ChatGPT"),
                discord.SelectOption(label="Claude", value="🤖 Claude"),
                discord.SelectOption(label="Perplexity", value="🤖 Perplexity"),
                discord.SelectOption(label="GitHub Copilot", value="🤖 GitHub Copilot"),
                discord.SelectOption(label="Cursor", value="🤖 Cursor"),
                discord.SelectOption(label="v0 (Vercel)", value="🤖 v0"),
                discord.SelectOption(label="Devin", value="🤖 Devin"),
                discord.SelectOption(label="Cline", value="🤖 Cline"),
                discord.SelectOption(label="Dify", value="🤖 Dify"),
                discord.SelectOption(label="Coze", value="🤖 Coze"),
                discord.SelectOption(label="Notion AI", value="🤖 Notion AI"),
            ]
        ))
        self.add_item(RoleDropdown(
            placeholder="▼ AI②：画像・動画・デザイン・自動化（複数可）", custom_id="select_ai_creative", max_values=15, row=2,
            options=[
                discord.SelectOption(label="Midjourney", value="🤖 Midjourney"),
                discord.SelectOption(label="Stable Diffusion", value="🤖 Stable Diffusion"),
                discord.SelectOption(label="DALL-E 3", value="🤖 DALL-E 3"),
                discord.SelectOption(label="Adobe Firefly", value="🤖 Adobe Firefly"),
                discord.SelectOption(label="Runway", value="🤖 Runway"),
                discord.SelectOption(label="Sora", value="🤖 Sora"),
                discord.SelectOption(label="Luma Dream Machine", value="🤖 Luma Dream Machine"),
                discord.SelectOption(label="Suno", value="🤖 Suno"),
                discord.SelectOption(label="Udio", value="🤖 Udio"),
                discord.SelectOption(label="Vrew", value="🤖 Vrew"),
                discord.SelectOption(label="HeyGen", value="🤖 HeyGen"),
                discord.SelectOption(label="Canva AI", value="🤖 Canva AI"),
                discord.SelectOption(label="Figma AI", value="🤖 Figma AI"),
                discord.SelectOption(label="Make", value="🤖 Make"),
                discord.SelectOption(label="Zapier", value="🤖 Zapier"),
            ]
        ))

class ScheduleCreateModal(discord.ui.Modal, title="📅 メッセージ予約送信作成"):
    def __init__(self, send_at: str, channel: discord.TextChannel, mention_prefix: str = ""):
        super().__init__()
        self.send_at = send_at
        self.channel = channel
        self.mention_prefix = mention_prefix
        
        self.message_input = discord.ui.TextInput(
            label="送信メッセージ本文（改行入力可能）",
            style=discord.TextStyle.paragraph,
            placeholder="送信したいメッセージを入力してください。\nEnterキーでそのまま改行できます。",
            required=True,
            max_length=2000
        )
        self.add_item(self.message_input)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        raw_msg = self.message_input.value.strip()
        
        final_msg = f"{self.mention_prefix}\n{raw_msg}" if self.mention_prefix else raw_msg
        
        conn = db_connect()
        c = conn.cursor()
        c.execute("INSERT INTO schedules (channel_id, send_at, message) VALUES (?, ?, ?)", (self.channel.id, self.send_at, final_msg))
        conn.commit()
        conn.close()
        if 'client' in globals():
            client.mark_schedules_dirty()
        
        mention_info = f"\n• メンション: `{self.mention_prefix}`" if self.mention_prefix else ""
        await interaction.followup.send(
            f"✅ {self.channel.mention} 宛に **{self.send_at}** のメッセージ送信予約を完了しました！{mention_info}\n\n"
            f"📝 **予約メッセージ内容:**\n```\n{final_msg}\n```",
            ephemeral=True,
            silent=True
        )

class ScheduleEditModal(discord.ui.Modal, title="📅 予約メッセージの編集"):
    def __init__(self, schedule_id: int, current_send_at: str, current_message: str):
        super().__init__()
        self.schedule_id = schedule_id
        
        self.send_at_input = discord.ui.TextInput(
            label="送信日時 (YYYY-MM-DD HH:MM)",
            default=current_send_at,
            max_length=16,
            required=True
        )
        self.message_input = discord.ui.TextInput(
            label="送信メッセージ内容",
            style=discord.TextStyle.paragraph,
            default=current_message,
            required=True
        )
        self.add_item(self.send_at_input)
        self.add_item(self.message_input)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        send_at_str = self.send_at_input.value.strip()
        new_msg = self.message_input.value.strip()
        
        try:
            datetime.datetime.strptime(send_at_str, "%Y-%m-%d %H:%M")
        except ValueError:
            await interaction.followup.send("エラー: 日時のフォーマットが正しくありません。例: 2026-07-30 18:00", ephemeral=True, silent=True)
            return

        conn = db_connect()
        c = conn.cursor()
        c.execute("UPDATE schedules SET send_at = ?, message = ? WHERE id = ?", (send_at_str, new_msg, self.schedule_id))
        conn.commit()
        conn.close()
        if 'client' in globals():
            client.mark_schedules_dirty()
        
        await interaction.followup.send(f"✅ 予約メッセージ（ID: {self.schedule_id}）を更新しました！\n• 予約日時: `{send_at_str}`", ephemeral=True, silent=True)

class ScheduleActionView(discord.ui.View):
    def __init__(self, schedule_id: int, send_at: str, message: str):
        super().__init__(timeout=180)
        self.schedule_id = schedule_id
        self.send_at = send_at
        self.message = message

    @discord.ui.button(label="✏️ 予約を編集", style=discord.ButtonStyle.primary)
    async def edit_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        modal = ScheduleEditModal(self.schedule_id, self.send_at, self.message)
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="🗑️ 予約を削除", style=discord.ButtonStyle.danger)
    async def delete_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        conn = db_connect()
        c = conn.cursor()
        c.execute("DELETE FROM schedules WHERE id = ?", (self.schedule_id,))
        conn.commit()
        conn.close()
        if 'client' in globals():
            client.mark_schedules_dirty()
        
        button.disabled = True
        button.label = "削除済み"
        await interaction.response.edit_message(content=f"🗑️ 予約メッセージ（ID: {self.schedule_id}）を取り消し・削除しました。", embed=None, view=None)

class ScheduleSelectDropdown(discord.ui.Select):
    def __init__(self, schedules_data):
        options = []
        for sid, ch_id, send_at, msg in schedules_data[:25]:
            label = f"ID:{sid} [{send_at}]"
            desc = msg[:45] + ("..." if len(msg) > 45 else "")
            options.append(discord.SelectOption(label=label, value=str(sid), description=desc))
            
        super().__init__(placeholder="▼ 編集・削除する予約を選択してください", options=options, custom_id="select_schedule")

    async def callback(self, interaction: discord.Interaction):
        sid = int(self.values[0])
        conn = db_connect()
        c = conn.cursor()
        c.execute("SELECT id, channel_id, send_at, message FROM schedules WHERE id = ?", (sid,))
        row = c.fetchone()
        conn.close()
        
        if not row:
            await interaction.response.send_message("指定された予約メッセージは見つかりませんでした（既に送信された可能性があります）。", ephemeral=True, silent=True)
            return

        sid, ch_id, send_at, msg = row
        ch = interaction.guild.get_channel(ch_id)
        ch_name = ch.mention if ch else f"ID: {ch_id}"
        
        embed = discord.Embed(
            title=f"📅 予約メッセージ詳細 (ID: {sid})",
            color=0x5865F2
        )
        embed.add_field(name="📌 送信先チャンネル", value=ch_name, inline=True)
        embed.add_field(name="⏰ 送信予定日時", value=f"`{send_at}`", inline=True)
        embed.add_field(name="📝 メッセージ内容", value=f"```\n{msg}\n```", inline=False)
        
        view = ScheduleActionView(sid, send_at, msg)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True, silent=True)

class ScheduleManageView(discord.ui.View):
    def __init__(self, schedules_data):
        super().__init__(timeout=180)
        self.add_item(ScheduleSelectDropdown(schedules_data))

class MyClient(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        # DB負荷削減: settings / schedules / 発報済みイベントをメモリキャッシュで持つ
        self._settings_cache = {}
        self._settings_cache_ok = False
        self._settings_cache_at = 0.0
        self._schedules_cache = []
        self._schedules_cache_at = 0.0
        self._schedules_dirty = True
        self._reminded_events = set()
        self._reminded_events_ok = False
        # AIニュースの多重投稿・再試行制御
        self._ai_news_posted_date = ""
        self._ai_news_running = False
        self._ai_news_last_attempt = 0.0
        self._ai_news_attempts_date = ""
        self._ai_news_attempts = 0

    def get_setting(self, key):
        """settingsをメモリキャッシュ経由で読む（3時間TTL、DB直クエリを1分ループから無くす）。
        Neon無料枠は常時接続だと月末にクォータ超過で全クエリが失敗するため、
        キャッシュTTLを長めにしてDBを眠らせ、compute時間を節約する。
        設定変更コマンドは invalidate_settings_cache() で即時反映する。"""
        now = time.time()
        if (not self._settings_cache_ok) or (now - self._settings_cache_at > 10800):
            try:
                conn = db_connect()
                c = conn.cursor()
                c.execute("SELECT key, value FROM settings")
                d = {}
                for row in c.fetchall():
                    d[row[0]] = row[1]
                conn.close()
                self._settings_cache = d
                self._settings_cache_ok = True
                self._settings_cache_at = now
            except Exception:
                # 失敗時は30秒後に再試行、それまでは既存キャッシュ値を返す
                self._settings_cache_at = now - 30
                return self._settings_cache.get(key)
        return self._settings_cache.get(key)

    def mark_schedules_dirty(self):
        self._schedules_dirty = True

    def invalidate_settings_cache(self):
        """設定変更コマンド用: 次の読み込みでDBから取り直す。"""
        self._settings_cache_ok = False

    def refresh_schedules(self):
        try:
            conn = db_connect()
            c = conn.cursor()
            c.execute("SELECT id, channel_id, send_at, message FROM schedules")
            rows = c.fetchall()
            conn.close()
            data = []
            for r in rows:
                try:
                    data.append((int(r[0]), int(r[1]), r[2], r[3]))
                except Exception:
                    continue
            self._schedules_cache = data
            self._schedules_dirty = False
            self._schedules_cache_at = time.time()
        except Exception as e:
            print(f"Schedules cache reload failed: {e}")

    @tasks.loop(minutes=60)
    async def deadline_loop(self):
        target_gids = get_guild_ids()
        guilds = [self.get_guild(gid) for gid in target_gids if self.get_guild(gid)] if target_gids else self.guilds
        if not guilds: return
        
        for guild in guilds:
            conn = db_connect()
            c = conn.cursor()
            c.execute("SELECT value FROM settings WHERE key='deadline'")
            row = c.fetchone()
            conn.close()
            
            if row:
                try:
                    deadline = datetime.datetime.fromisoformat(row[0])
                    now = datetime.datetime.now()
                    diff = deadline - now
                    hours = int(diff.total_seconds() // 3600)
                    
                    ch = discord.utils.find(lambda c: "⏳｜" in c.name, guild.voice_channels)
                    if hours >= 0:
                        new_name = f"⏳｜残り {hours}時間"
                    else:
                        new_name = "⏳｜ハッカソン終了！"
                        
                    if ch and ch.name != new_name:
                        await ch.edit(name=new_name)
                    elif not ch:
                        # Create one at the top
                        await guild.create_voice_channel(name=new_name, position=0)
                except Exception as e:
                    print(f"Deadline loop error: {e}")
            else:
                try:
                    # 提出期限が設定されていない場合は、残っているカウントダウン用VCを自動で削除
                    for ch in guild.voice_channels:
                        if "⏳｜" in ch.name:
                            await ch.delete()
                except Exception as e:
                    print(f"Deadline loop cleanup error: {e}")

    @tasks.loop(minutes=60)
    async def embed_backfill_loop(self):
        """未埋め込みの投稿を徐々に意味化する（自動継続・上限回復後も勝手に進む）。"""
        try:
            done, remaining = await asyncio.to_thread(embed_backfill_once, 150)
            if done or remaining:
                print(f"Embed backfill: +{done}, remaining {remaining}")
            if remaining == 0:
                # 全部埋め終わったらループ停止（毎時のDB接続自体を止めてNeon無料枠を節約）
                self.embed_backfill_loop.stop()
                print("Embed backfill complete. Loop stopped.")
        except Exception as e:
            print(f"Embed backfill error: {e}")

    @tasks.loop(hours=1)
    async def recovery_loop(self):
        """旧NeonDBの月枠回復を待って、設定・予約・投稿・意味ベクトルを自動統合する（一度成功したら停止）。"""
        old_url = os.getenv("RECOVERY_DATABASE_URL", "")
        if not old_url:
            return
        try:
            done, summary = await asyncio.to_thread(run_recovery_merge, old_url)
            if done or "error" not in summary:
                print(f"Recovery check: {summary}")
            if done:
                self.recovery_loop.stop()
        except Exception as e:
            print(f"Recovery check failed: {e}")

    @tasks.loop(minutes=1)
    async def schedule_loop(self):
        jst = datetime.timezone(datetime.timedelta(hours=9))
        now_str = datetime.datetime.now(jst).strftime("%Y-%m-%d %H:%M")
        # 予約一覧はメモリキャッシュで管理（Neon接続を毎分打たない）。更新は発報時と3時間毎・登録変更時のみ。
        if self._schedules_dirty or time.time() - self._schedules_cache_at > 10800:
            self.refresh_schedules()
        if self._schedules_dirty:
            return
        due = [s for s in self._schedules_cache if s[2] and s[2] <= now_str]
        for sid, ch_id, _, msg in due:
            ch = self.get_channel(ch_id)
            if not ch:
                try:
                    ch = await self.fetch_channel(ch_id)
                except Exception as e:
                    print(f"Could not fetch channel {ch_id} for schedule {sid}: {e}")
            if ch:
                try:
                    await ch.send(msg)
                except Exception as e:
                    print(f"Failed to send schedule {sid}: {e}")
                    continue
                self._schedules_cache = [s for s in self._schedules_cache if s[0] != sid]
                try:
                    conn = db_connect()
                    c = conn.cursor()
                    c.execute("DELETE FROM schedules WHERE id = ?", (sid,))
                    conn.commit()
                    conn.close()
                except Exception as e:
                    print(f"Schedule delete failed for {sid}: {e}")

    @tasks.loop(minutes=1)
    async def event_reminder_loop(self):
        target_gids = get_guild_ids()
        guilds = [self.get_guild(gid) for gid in target_gids if self.get_guild(gid)] if target_gids else self.guilds
        if not guilds: return

        for guild in guilds:
            try:
                events = await guild.fetch_scheduled_events()
                if not events:
                    continue
                now = datetime.datetime.now(datetime.timezone.utc)

                # DB負荷削減: 設定読み取りはキャッシュ経由（5分TTL）。イベントが無い時はDBに触らない。
                if self.get_setting("event_reminder_enabled") == "false":
                    continue

                ch_id_val = self.get_setting("event_reminder_channel_id")
                role_id_val = self.get_setting("event_reminder_role_id")
                tpl_val = self.get_setting("event_reminder_template")
                mins_val = self.get_setting("event_reminder_minutes_before")
                target_minutes = int(mins_val) if mins_val else 60
                target_seconds = target_minutes * 60

                # 発報すべきイベントだけ先に確定（この段階ではDB未接続）
                due_events = []
                for event in events:
                    if event.status != discord.EventStatus.scheduled:
                        continue
                    diff = event.start_time - now
                    if 0 <= diff.total_seconds() <= target_seconds:
                        due_events.append(event)
                if not due_events:
                    continue

                conn = db_connect()
                c = conn.cursor()

                # 発報済みリストはプロセス内で1回だけ読む
                if not self._reminded_events_ok:
                    try:
                        c.execute("SELECT event_id FROM event_reminders")
                        self._reminded_events = {r[0] for r in c.fetchall()}
                        self._reminded_events_ok = True
                    except Exception as e:
                        print(f"Event reminders load failed: {e}")
                        conn.close()
                        continue

                for event in due_events:
                    if str(event.id) in self._reminded_events:
                        continue
                    announce_ch = None
                    if ch_id_val:
                        try:
                            announce_ch = guild.get_channel(int(ch_id_val))
                        except:
                            pass
                    if not announce_ch:
                        announce_ch = discord.utils.get(guild.text_channels, name="📢｜全体アナウンス")
                    if not announce_ch:
                        announce_ch = discord.utils.get(guild.text_channels, name="📅｜イベントカレンダー")
                    if not announce_ch:
                        announce_ch = discord.utils.find(lambda ch: "アナウンス" in ch.name, guild.text_channels)
                    if not announce_ch:
                        announce_ch = guild.system_channel

                    if announce_ch:
                        mention_str = ""
                        if role_id_val:
                            try:
                                role = guild.get_role(int(role_id_val))
                                if role:
                                    mention_str = role.mention
                            except:
                                pass
                        if not mention_str:
                            participant_role = discord.utils.get(guild.roles, name="参加者")
                            mention_str = participant_role.mention if participant_role else "@everyone"

                        timestamp = int(event.start_time.timestamp())
                        time_str = f"<t:{timestamp}:F> (<t:{timestamp}:R>)"
                        location_str = event.location or "Discord内"

                        if tpl_val and tpl_val.strip():
                            template = tpl_val.replace("\\n", "\n")
                            msg = template.replace("{name}", event.name)\
                                          .replace("{time}", time_str)\
                                          .replace("{location}", location_str)\
                                          .replace("{url}", event.url)
                            if "{role}" in msg:
                                msg = msg.replace("{role}", mention_str)
                            else:
                                msg = f"{mention_str}\n{msg}"
                        else:
                            msg = (
                                f"{mention_str} 📢 **イベント開催{target_minutes}分前リマインド**\n\n"
                                f"イベント「**{event.name}**」がまもなく開始されます！\n\n"
                                f"📅 **開始時刻**: {time_str}\n"
                                f"📍 **場所**: {location_str}\n"
                                f"🔗 **詳細・参加表明はこちら**: {event.url}"
                            )

                        await announce_ch.send(msg)
                        self._reminded_events.add(str(event.id))
                        c.execute("INSERT INTO event_reminders (event_id, reminded_at) VALUES (?, ?)", (str(event.id), now.isoformat()))
                        conn.commit()
                conn.close()
            except Exception as e:
                print(f"Event reminder loop error: {e}")

    @tasks.loop(minutes=1)
    async def ai_news_loop(self):
        """毎分呼ばれ、8時以降にその日のニュースを1回だけ投稿する。
        tasks.loopは例外1回で永久に停止するため、ここで全例外を受け止める。"""
        try:
            await self._ai_news_once()
        except Exception as e:
            print(f"AI news loop error: {type(e).__name__}: {e}")
        finally:
            self._ai_news_running = False

    async def _ai_news_once(self):
        # 配信ON/OFFスイッチ: 環境変数 AI_NEWS_ENABLED=0 で毎朝のニュース配信を停止できる
        # （Render側のenv変更だけで切替可能。デフォルトは配信ON）
        if os.getenv("AI_NEWS_ENABLED", "1").strip() != "1":
            return
        jst = datetime.timezone(datetime.timedelta(hours=9))
        now_jst = datetime.datetime.now(jst)
        # 旧: 「8時00分の1分間だけ」判定 → ループ位相のズレや再起動で配信日を逃した。
        # 新: 8時以降なら未投稿の日にいつでも投稿する（catch-upできて再起動にも強い）。
        if now_jst.hour >= 8:
            today_str = now_jst.strftime("%Y-%m-%d")
            if self._ai_news_posted_date == today_str:
                return
            if self.get_setting("ai_news_last_posted_date") == today_str:
                self._ai_news_posted_date = today_str
                return
            if self._ai_news_running:
                return
            # 失敗時の連打を防ぐ（30分間隔・1日4回まで）
            if self._ai_news_attempts_date != today_str:
                self._ai_news_attempts_date = today_str
                self._ai_news_attempts = 0
            if self._ai_news_attempts >= 4:
                return
            if time.time() - self._ai_news_last_attempt < 1800:
                return
            self._ai_news_attempts += 1
            self._ai_news_last_attempt = time.time()
            self._ai_news_running = True

            if not os.getenv("GEMINI_API_KEY"):
                return

            # RSSから直近48時間の見出しを取り、その事実ベースで要約させる。
            # （旧: Geminiの学習知識だけで生成 → 数ヶ月前の話題が混じる問題の解消）
            # RSSが取れないときは従来どおりGeminiの知識で生成してフォールバック。
            news_items = await asyncio.to_thread(fetch_latest_ai_news)
            if news_items:
                headlines = "\n".join(f"{i + 1}. {t}" for i, (t, _l, _s) in enumerate(news_items))
                news_prompt = (
                    "以下はGoogle News RSSから取得した直近48時間のAI関連の最新見出しです。\n"
                    "エンジニアやハッカソン参加者がワクワクするニュースを3〜5つ選び、要約してください。\n"
                    "構成条件:\n"
                    "・各ニュースに絵文字タイトル、概要、注目ポイントを分かりやすくまとめてください。\n"
                    "・見出しに書かれていない事実は作り込まないでください。\n"
                    "・日本語で丁寧かつ読みやすいレイアウトで作成してください。\n\n"
                    f"【最新見出し一覧】\n{headlines}"
                )
            else:
                news_prompt = (
                    "最新の注目のAI技術トレンド、LLM、生成AIツール、オープンソースモデル、AI業界の話題など、"
                    "エンジニアやハッカソン参加者がワクワクするようなAIニュースを3〜5つ厳選して要約してください。\n"
                    "構成条件:\n"
                    "・各ニュースに絵文字タイトル、概要、注目ポイントを分かりやすくまとめてください。\n"
                    "・日本語で丁寧かつ読みやすいレイアウトで作成してください。"
                )
            try:
                # 生成をワーカースレッドで実行（8時のループ凍結→セッション無効化を防止）
                news_content = await asyncio.to_thread(generate_with_fallback, news_prompt)
                if not news_content or len(news_content.strip()) < 20:
                    raise RuntimeError("AI news generation returned empty/short text")

                # 生成できたら「今日は配信済み」を先に記録する。
                # 送信だけ失敗した場合に毎分再生成してGeminiの無料枠を無駄に消費するのを防ぐ。
                self._ai_news_posted_date = today_str
                self._settings_cache["ai_news_last_posted_date"] = today_str
                try:
                    conn = db_connect()
                    c = conn.cursor()
                    c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('ai_news_last_posted_date', ?)", (today_str,))
                    conn.commit()
                    conn.close()
                except Exception as e:
                    print(f"AI news date save failed: {type(e).__name__}: {e}")

                target_gids = get_guild_ids()
                guilds = [self.get_guild(gid) for gid in target_gids if self.get_guild(gid)] if target_gids else self.guilds
                
                for guild in guilds:
                    if not guild: continue
                    news_ch = discord.utils.get(guild.text_channels, name="📰｜aiテックニュース")
                    if not news_ch:
                        news_ch = discord.utils.find(lambda c: "テックニュース" in c.name or "aiニュース" in c.name, guild.text_channels)
                    if news_ch:
                        # 出典リンクを本文に追記（要約の根拠記事を開けるように）
                        desc = news_content
                        if news_items:
                            seen, src_lines = set(), []
                            for _t, link, source in news_items:
                                label = source or "Google News"
                                if label in seen:
                                    continue
                                seen.add(label)
                                src_lines.append(f"[{len(src_lines) + 1}] [{label}]({link})")
                                if len(src_lines) >= 8:
                                    break
                            if src_lines:
                                desc += "\n\n**出典**\n" + "\n".join(src_lines)
                        embed = discord.Embed(
                            title=f"📰 【毎朝のAIニュースダイジェスト】 {now_jst.strftime('%Y年%m月%d日')}",
                            description=desc[:4000],
                            color=0x448AFF
                        )
                        embed.set_footer(text="🤖 Gemini AI × Google News | 毎朝8時配信")
                        await news_ch.send(embed=embed, silent=True)
            except Exception as e:
                print(f"AI news loop error: {e}")

    async def setup_hook(self):
        self.add_view(BasicProfileView())
        self.add_view(SkillsToolsView())
        self.add_view(MentorSummonView())
        self.add_view(MentorAcceptView())
        self.add_view(RuleVerifyView())
        self.deadline_loop.start()
        if os.getenv("RECOVERY_DATABASE_URL", "") and USE_POSTGRES:
            self.recovery_loop.start()
        self.schedule_loop.start()
        self.event_reminder_loop.start()
        self.ai_news_loop.start()

        target_gids = get_guild_ids()
        if target_gids:
            for gid in target_gids:
                try:
                    guild = discord.Object(id=gid)
                    self.tree.copy_global_to(guild=guild)
                    synced = await self.tree.sync(guild=guild)
                    print(f"サーバー (ID: {gid}) に {len(synced)} 個のコマンドを即時同期しました。")
                except Exception as e:
                    print(f"サーバー (ID: {gid}) への同期エラー: {e}")
        else:
            await self.tree.sync()

client = MyClient()

TEMPLATES = {
    "intro": """**【自己紹介テンプレート】**
```text
■ お名前（ニックネーム）：
■ 職種・得意なこと（例：デザイン、Python、企画）：
■ ハッカソンでの目標：
■ ひとこと：
```
※コピーして自己紹介チャンネルに貼り付けてください！""",
    "recruit": """**【メンバー募集テンプレート】**
```text
■ チーム名 / プロジェクト名：
■ どんなプロダクトを作りたいか：
■ 募集しているポジション（例：フロントエンジニア1名）：
■ 開発環境・ツール：
■ 連絡方法（メンションやDMなど）：
```
※コピーしてメンバー募集チャンネルに貼り付けてください！""",
    "idea": """**【アイデア共有・壁打ちテンプレート】**
```text
■ 解決したい課題：
■ ターゲット（誰に向けたものか）：
■ 解決のアイデア・機能：
■ 悩んでいること・欲しいアドバイス：
```
※コピーしてアイデア共有チャンネルに貼り付けてください！"""
}

async def ensure_channel(guild: discord.Guild, name: str, category_keyword: str, is_voice: bool = False):
    if is_voice:
        ch = discord.utils.get(guild.voice_channels, name=name)
    else:
        ch = discord.utils.get(guild.text_channels, name=name)
        
    if ch:
        return ch
        
    category = discord.utils.find(lambda c: category_keyword in c.name, guild.categories)
    
    if is_voice:
        if category:
            ch = await guild.create_voice_channel(name=name, category=category)
        else:
            ch = await guild.create_voice_channel(name=name)
    else:
        if category:
            ch = await guild.create_text_channel(name=name, category=category)
        else:
            ch = await guild.create_text_channel(name=name)
    return ch

@client.tree.command(name="setup_onboarding", description="【運営用】案内チャンネルのメッセージを自動セットアップします")
@app_commands.default_permissions(administrator=True)
async def setup_onboarding(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    results = []

    def m(ch, fallback: str) -> str:
        return ch.mention if ch else f"**{fallback}**"

    # --- チャンネルの取得・作成 ---
    lounge_ch = await ensure_channel(guild, "☕｜雑談ラウンジ", "COMMUNITY")
    sos_ch = await ensure_channel(guild, "🆘｜SOS窓口", "SUPPORT")
    rule_ch = await ensure_channel(guild, "📜｜ルール・ガイドライン", "WELCOME")
    role_ch = await ensure_channel(guild, "✅｜ロール付与", "WELCOME")
    intro_ch = await ensure_channel(guild, "👋｜自己紹介", "COMMUNITY")
    guide_ch = await ensure_channel(guild, "🗺️｜歩き方ガイド", "WELCOME")
    welcome_ch = await ensure_channel(guild, "🏁｜ようこそ", "WELCOME")
    question_ch = await ensure_channel(guild, "❓｜運営への質問", "SUPPORT")

    announce_ch = await ensure_channel(guild, "📢｜全体アナウンス", "ANNOUNCEMENTS")
    calendar_ch = await ensure_channel(guild, "📅｜イベントカレンダー", "ANNOUNCEMENTS")
    award_ch = await ensure_channel(guild, "🏆｜審査・アワード情報", "ANNOUNCEMENTS")
    sponsor_info_ch = await ensure_channel(guild, "🎁｜協賛企業からのお知らせ", "ANNOUNCEMENTS")
    
    news_ai_ch = await ensure_channel(guild, "📰｜aiテックニュース", "COMMUNITY")
    news_youth_ch = await ensure_channel(guild, "📰｜若手ニュース", "COMMUNITY")
    resource_ch = await ensure_channel(guild, "📚｜リソース共有", "COMMUNITY")
    photo_ch = await ensure_channel(guild, "📸｜写真・スクショ共有", "COMMUNITY")
    level_notify_ch = await ensure_channel(guild, "🏆｜レベル・通知", "COMMUNITY")

    recruit_ch = await ensure_channel(guild, "🤝｜メンバー募集", "TEAM BUILDING")
    join_ch = await ensure_channel(guild, "🙋‍♀️｜チーム加入希望", "TEAM BUILDING")
    idea_ch = await ensure_channel(guild, "💡｜アイデア共有・壁打ち", "TEAM BUILDING")
    
    mentor_intro_ch = await ensure_channel(guild, "👨‍🏫｜メンター紹介", "SPONSORS")
    mentor_reserve_ch = await ensure_channel(guild, "🙋‍♂️｜メンタリング予約", "SPONSORS")
    sponsor_booth_ch = await ensure_channel(guild, "🏢｜スポンサーブース", "SPONSORS")
    
    tech_ai_ch = await ensure_channel(guild, "🛠️｜技術サポート_ai", "SUPPORT")
    tech_nocode_ch = await ensure_channel(guild, "🛠️｜技術サポート_ノーコード", "SUPPORT")
    
    # コミュニティアップデートチャンネル
    community_updates_ch = await ensure_channel(guild, "📢｜コミュニティ・アップデート", "ANNOUNCEMENTS")

    # 運営班用のテキスト＆VCチャンネル
    planning_txt = await ensure_channel(guild, "📁｜企画進行", "運営")
    planning_vc = await ensure_channel(guild, "🔊｜企画進行VC", "運営", is_voice=True)
    pr_txt = await ensure_channel(guild, "📁｜広報", "運営")
    pr_vc = await ensure_channel(guild, "🔊｜広報VC", "運営", is_voice=True)
    ext_txt = await ensure_channel(guild, "📁｜外部連携", "運営")
    ext_vc = await ensure_channel(guild, "🔊｜外部連携VC", "運営", is_voice=True)

    results.append("✅ 必要な全チャンネルの存在確認・作成を完了しました")

    if welcome_ch:
        try:
            await welcome_ch.purge(limit=50)
            results.append("🧹 🏁｜ようこそ の過去メッセージを清掃しました")
        except Exception as e:
            results.append(f"⚠️ 🏁｜ようこそ の清掃に失敗しました: {e}")
        embed1 = discord.Embed(
            title="🎉 DISRUPT AI Hackathon コミュニティへようこそ！",
            description=(
                "このサーバーに参加してくれた皆さん、本当にありがとうございます！\n"
                "ここは、AIやテクノロジーを活用して新しいプロダクト作りに挑む仲間が集まるコミュニティです。\n\n"
                "直近では **DISRUPT AI Hackathon 2026** のメイン会場として稼働しますが、"
                "その後も文系・理系、職種を問わず、本気でものづくりをする人たちが継続して交流できる場を目指しています。\n"
                "エンジニアだけの戦場ではありません。企画力、デザイン力、プレゼン力——すべてが武器になります。"
            ),
            color=0x00E676,
        )

        embed2 = discord.Embed(
            title="📝 まずやること（3ステップ）",
            description=(
                "サーバーに参加したら、以下の3つをお願いします！\n\n"
                f"**Step 1** 📜  **ルールを読む**\n"
                f"→ {m(rule_ch, '📜ルール・ガイドライン')} で行動規範を確認してください。\n"
                "　全員が安心して参加できる環境を一緒に作りましょう。\n\n"
                f"**Step 2** ✅  **ロールを取得する**\n"
                f"→ {m(role_ch, '✅ロール付与')} で、自分の基本情報や得意分野を選択！\n"
                "　スキルや使えるツールを登録しておくと、交流やチームビルディングで声をかけられやすくなります。\n\n"
                f"**Step 3** 👋  **自己紹介をする**\n"
                f"→ {m(intro_ch, '👋自己紹介')} で、あなたのことを教えてください。\n"
                "　*※チャンネルの下部に専用の自己紹介テンプレートが用意されていますので、コピーして簡単にご利用いただけます！✨*"
            ),
            color=0x00E676,
        )
        embed2.set_footer(text=f"困ったことがあれば {question_ch.name if question_ch else '運営への質問'} チャンネルでいつでも聞いてください 🙌")

        await welcome_ch.send(embeds=[embed1, embed2], silent=True)
    
    if rule_ch:
        try:
            await rule_ch.purge(limit=50)
        except Exception:
            pass
        rule_embed1 = discord.Embed(
            title="📜 サーバー利用ルール ＆ 行動規範（Code of Conduct）",
            description="本サーバーに参加された時点で、以下のルールに同意いただいたものとみなします。\n全員が安心して開発に集中できる環境を、一緒に守っていきましょう。",
            color=0xFF5252,
        )
        rule_embed1.add_field(name="\u200b", value="━━━━━━━━━━━━━━━━━━━━━━━━", inline=False)
        rule_embed1.add_field(
            name="🤝 1. 敬意あるコミュニケーション",
            value="• すべての参加者・メンター・スポンサー・運営に対し、**敬意を持って**接してください。\n• 人種・性別・年齢・宗教・性的指向・障がい・国籍に基づく差別的な発言は一切禁止です。\n• 相手が不快に感じる行為は、たとえ「冗談」であっても**ハラスメント**に該当します。\n• 建設的な批判は歓迎しますが、人格否定や攻撃的な言葉遣いは控えてください。",
            inline=False,
        )
        rule_embed1.add_field(
            name="💬 2. チャンネルの適切な利用",
            value=f"• 各チャンネルは目的ごとに分かれています。**チャンネルの趣旨に沿った投稿**をお願いします。\n• 迷ったら {m(lounge_ch, '☕雑談ラウンジ')} へ！ハッカソンに関係ない話題もOKです。",
            inline=False,
        )
        rule_embed1.add_field(
            name="🚫 3. スパム・宣伝の禁止",
            value="• 無許可の宣伝・勧誘・営業活動は禁止です。\n• 同じ内容の連投、不必要な `@everyone` や `@here` の使用はおやめください。\n• 外部サーバーへの招待リンクの無断投稿も禁止です。",
            inline=False,
        )

        rule_embed2 = discord.Embed(color=0xFF5252)
        rule_embed2.add_field(
            name="🔒 4. プライバシーとセキュリティ",
            value="• 他の参加者の**個人情報**（本名・住所・電話番号・写真等）を本人の同意なく公開することは厳禁です。\n• スクリーンショットの無断転載、DM内容の外部公開もお控えください。\n• 不審なリンクやファイルの共有を発見した場合は、すぐに運営へ報告をお願いします。",
            inline=False,
        )
        rule_embed2.add_field(
            name="©️ 5. 著作権の尊重",
            value="• 第三者の著作物（コード・画像・音楽等）を使用する場合は、**ライセンスを必ず確認**してください。\n• 海賊版ソフトウェアや不正に入手したAPIキーの使用は厳禁です。\n• オープンソースライセンス（MIT, Apache等）の活用を推奨します。",
            inline=False,
        )
        rule_embed2.add_field(
            name="👨‍🏫 6. メンター・スタッフへの相談マナー",
            value="• メンターやスタッフへの質問は、原則として**公開チャンネル**をご利用ください。\n• DMでの直接連絡は、相手から許可がない限りお控えください。\n• 質問の際は「何を試したか」「どこで詰まっているか」を具体的に伝えると、スムーズです。",
            inline=False,
        )

        rule_embed3 = discord.Embed(color=0xFF5252)
        rule_embed3.add_field(
            name="⚠️ 7. 違反時の対応",
            value="ルール違反が確認された場合、運営チームは以下の措置を取る場合があります。\n\n`\n🟡 軽度 → 注意・警告（DM or チャンネル内）\n🟠 中度 → 一時的なミュート・チャンネルアクセス制限\n🔴 重度 → サーバーからのキック / 永久BAN\n`\n※悪質なハラスメントや脅迫行為は、**即座にBAN**とし、必要に応じて関係機関に通報します。",
            inline=False,
        )
        rule_embed3.add_field(
            name="📋 8. Discordの利用規約",
            value="• 本サーバーのすべてのユーザーは、[Discord利用規約](https://discord.com/terms) および [コミュニティガイドライン](https://discord.com/guidelines) を遵守する義務があります。\n• 13歳未満の方はDiscordの利用規約に基づきご利用いただけません。",
            inline=False,
        )
        
        sos_target = sos_ch.mention if sos_ch else (question_ch.mention if question_ch else '運営への質問')
        rule_embed3.add_field(
            name="🆘 困ったとき・報告したいとき",
            value=f"• ルール違反を目撃した場合、または自身が被害を受けた場合は、\n　{sos_target} チャンネルまたは運営メンバーへのDMでご連絡ください。\n• 報告者のプライバシーは厳守します。安心してご相談ください。\n\n━━━━━━━━━━━━━━━━━━━━━━━━\n📌 *本ルールは運営の判断により予告なく更新される場合があります。*\n📌 *最終更新: 2026年5月30日*",
            inline=False,
        )

        await rule_ch.send(embeds=[rule_embed1, rule_embed2, rule_embed3], view=RuleVerifyView(), silent=True)

    if guide_ch:
        try:
            await guide_ch.purge(limit=50)
            results.append("🧹 🗺️｜歩き方ガイド の過去メッセージを清掃しました")
        except Exception as e:
            pass
        guide_embed1 = discord.Embed(
            title="🗺️ サーバーの歩き方ガイド",
            description="「チャンネルが多くてどこを見ればいいかわからない！」\nそんな方のために、このサーバーの全体マップをお届けします。\n目的に合ったチャンネルを活用して、コミュニティを最大限楽しみましょう！\n\n━━━━━━━━━━━━━━━━━━━━━━━━",
            color=0x448AFF,
        )
        guide_embed1.add_field(
            name="🚀 WELCOME & ONBOARDING — まずはここから",
            value=f"🏁 {m(welcome_ch, 'ようこそ')} — 最初に読むサーバーの紹介\n📜 {m(rule_ch, 'ルール・ガイドライン')} — 必ず最初に目を通してください\n✅ {m(role_ch, 'ロール付与')} — 自分の基本情報とスキルを登録しよう\n🗺️ {m(guide_ch, '歩き方ガイド')} — このページです",
            inline=False,
        )
        guide_embed1.add_field(
            name="📢 ANNOUNCEMENTS — 見逃し厳禁！運営からのお知らせ",
            value=f"🔔 {m(announce_ch, '全体アナウンス')} — 最重要の連絡事項（※書き込み不可・閲覧専用）\n📅 {m(calendar_ch, 'イベントカレンダー')} — フェーズごとの日程、〆切リマインド\n🏆 {m(award_ch, '審査・アワード情報')} — 審査基準・賞金・賞品の詳細\n🎁 {m(sponsor_info_ch, '協賛企業からのお知らせ')} — API無料枠・企業賞などの情報",
            inline=False,
        )

        comm_lines = [
            f"👋 {m(intro_ch, '自己紹介')} — 挨拶をして他のメンバーに自分を知ってもらおう！",
            f"☕ {m(lounge_ch, '雑談ラウンジ')} — テーマ自由のフリートーク（息抜きに最適）",
            f"📰 {m(news_ai_ch, 'aiテックニュース')} — 最新のAI動向や使えそうなツールの共有",
            f"📰 {m(news_youth_ch, '若手ニュース')} — 若手向けの有益な情報",
            f"📚 {m(resource_ch, 'リソース共有')} — 便利な記事・テンプレートの共有",
        ]
        if photo_ch:
            comm_lines.append(f"📸 {photo_ch.mention} — 開発中の画面やイベントの思い出")

        guide_embed1.add_field(
            name="💬 COMMUNITY & NETWORKING — 仲間をつくろう",
            value="\n".join(comm_lines),
            inline=False,
        )

        guide_embed2 = discord.Embed(color=0x448AFF)
        guide_embed2.add_field(
            name="🤝 TEAM BUILDING — チームを結成しよう",
            value=f"🤝 {m(recruit_ch, 'メンバー募集')} — 「エンジニア求む！」の募集投稿\n🙋‍♀️ {m(join_ch, 'チーム加入希望')} — 「こんなスキルあります！」のアピール投稿\n💡 {m(idea_ch, 'アイデア共有・壁打ち')} — アイデアを投げてフィードバックをもらう\n\n💡 **ヒント**: 募集チャンネル等で発言すると、Botがフォーマットを自動で案内してくれます！",
            inline=False,
        )

        support_lines = [
            f"❓ {m(question_ch, '運営への質問')} — 日程・ルールに関する一般的な質問",
            f"🛠️ {m(tech_ai_ch, '技術サポート_ai')} — ChatGPT/Claude等のAPI連携やプロンプトの相談",
            f"🛠️ {m(tech_nocode_ch, '技術サポート_ノーコード')} — Make, Bubble, Glide等の使い方の質問",
        ]
        if sos_ch:
            support_lines.append(f"🆘 {sos_ch.mention} — 緊急トラブル（チームとの連絡不通・機材故障等）")

        guide_embed2.add_field(
            name="❓ SUPPORT & HELPDESK — 困ったらここ",
            value="\n".join(support_lines),
            inline=False,
        )
        guide_embed2.add_field(
            name="🏢 SPONSORS & MENTORS — 心強い味方たち",
            value=f"👨‍🏫 {m(mentor_intro_ch, 'メンター紹介')} — 参加メンターの得意領域・プロフィール\n🙋‍♂️ {m(mentor_reserve_ch, 'メンタリング予約')} — メンターへの壁打ち・技術相談の予約\n🏢 {m(sponsor_booth_ch, 'スポンサーブース')} — 各協賛企業との交流・質問",
            inline=False,
        )

        guide_embed3 = discord.Embed(
            title="🎯 おすすめの行動フロー",
            description=(
                "`\n"
                "📜 ルール確認  →  ✅ ロール取得  →  👋 自己紹介\n"
                "      ↓\n"
                "💡 アイデア壁打ち  →  🤝 チーム結成  →  🛠️ 開発開始！\n"
                "      ↓\n"
                "👨‍🏫 メンタリング活用  →  🏆 成果発表  →  🎉 打ち上げ！\n"
                "`\n\n"
                f"分からないことがあれば、いつでも {m(question_ch, '❓運営への質問')} で聞いてください。\n"
                "「こんな初歩的なこと聞いていいのかな…」と思う必要はありません。\n"
                "**どんな質問も大歓迎です！** 🙌"
            ),
            color=0x448AFF,
        )
        guide_embed3.set_footer(text="DISRUPT AI Hackathon 2026 運営チーム")

        await guide_ch.send(embeds=[guide_embed1, guide_embed2, guide_embed3], silent=True)

    if role_ch:
        try:
            await role_ch.purge(limit=50)
        except Exception:
            pass
        role_embed1 = discord.Embed(
            title="✅ STEP 1：基本プロフィールと興味ある職種を登録しよう",
            description="サーバー内での交流やチームビルディング（仲間探し）を円滑にするための大切な登録です！\n下のプルダウンメニューから、あなたに当てはまるものや興味のある分野を登録してください。\n\n📌 **【超重要】興味のある職種は『全部チェック』が断然おすすめ！**\nチームメンバーを募集したり探したりする際、ここで選んだ職種ロールが最大の目印になります。\n「本職はエンジニアだけど、ビジネスや企画にも関わってみたい」「デザインを勉強中・少し興味がある」といった場合も、**少しでも関心があれば【すべて】チェックを入れておくのがおすすめです！**\n\n💡 **どれを選べばいいか迷ったら？**\n「自分に何ができるか分からない…」「まだ未経験だし…」という場合でも、**少しでも面白そう、関係しそうだと思う職種には【全部チェック】を入れておくことを強くお勧めします！**\nチェックを多く入れておくことで、他のメンバーから声をかけてもらえるチャンスが格段に増え、新しい挑戦への第一歩になります！✨\n\n※プルダウンは複数選択が可能です（タップ/クリックするたびに追加・解除が切り替わります）。",
            color=0xFFAB00,
        )
        await role_ch.send(embed=role_embed1, view=BasicProfileView(), silent=True)

        role_embed2 = discord.Embed(
            title="🛠️ STEP 2：スキル・ツールを登録しよう",
            description="さらに、使用経験のあるプログラミング言語やAIツールを選択してアピールしましょう！\n\n💡 **Tip**: 「少しだけ触ったことがある」程度のツールでも、とりあえずチェックを入れておくのがオススメです！思わぬ共通点で会話が弾むかも？🙌",
            color=0xFFAB00,
        )
        await role_ch.send(embed=role_embed2, view=SkillsToolsView(), silent=True)

    summary = "\n".join(results)
    await interaction.followup.send(f"**オンボーディング セットアップ完了！**\n\n{summary}\n\n各チャンネルを確認してください。", silent=True)

@client.tree.command(name="setup_permissions", description="【運営用】ロールとチャンネルの権限を一括設定します")
@app_commands.default_permissions(administrator=True)
async def setup_permissions(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    
    # === ロールの取得・作成 ===
    def get_or_create_role(name):
        return discord.utils.get(guild.roles, name=name)
        
    ume_role = get_or_create_role("運営統括")
    mgmt_role = get_or_create_role("運営メンバー")
    kikaku_role = get_or_create_role("企画進行班")
    koho_role = get_or_create_role("広報班")
    renkei_role = get_or_create_role("外部連携班")
    staff_role = get_or_create_role("スタッフ")
    
    sponsor_role = get_or_create_role("スポンサー")
    kyosai_role = get_or_create_role("共催")
    judge_role = get_or_create_role("審査員")
    mentor_role = get_or_create_role("メンター")
    
    participant_role = get_or_create_role("参加者")
    
    # 万が一ロールが無ければ作成（今回は作成済み前提とするが最低限のフォロー）
    for r_name in ["運営統括", "運営メンバー", "企画進行班", "広報班", "外部連携班", "企画進行班リーダー", "広報班リーダー", "外部連携班リーダー", "企画進行班リーダー", "広報班リーダー", "外部連携班リーダー", "広報班", "外部連携班", "スタッフ", "スポンサー", "共催", "審査員", "メンター", "参加者"]:
        if not get_or_create_role(r_name):
            try:
                await guild.create_role(name=r_name)
            except Exception:
                pass

    ume_role = get_or_create_role("運営統括")
    mgmt_role = get_or_create_role("運営メンバー")
    kikaku_role = get_or_create_role("企画進行班")
    koho_role = get_or_create_role("広報班")
    renkei_role = get_or_create_role("外部連携班")
    staff_role = get_or_create_role("スタッフ")
    sponsor_role = get_or_create_role("スポンサー")
    kyosai_role = get_or_create_role("共催")
    judge_role = get_or_create_role("審査員")
    mentor_role = get_or_create_role("メンター")
    participant_role = get_or_create_role("参加者")

    # === ロール権限の基本設定 ===
    if ume_role:
        try:
            perms = discord.Permissions.all()
            await ume_role.edit(permissions=perms)
        except Exception:
            pass

    # 削除権限などを消すためのベース権限
    base_perms = discord.Permissions.general()
    base_perms.manage_channels = False
    base_perms.manage_roles = False
    base_perms.manage_webhooks = False
    base_perms.manage_messages = False
    base_perms.manage_guild = False
    base_perms.administrator = False

    for r in [mgmt_role, kikaku_role, koho_role, renkei_role, staff_role]:
        if r:
            try:
                await r.edit(permissions=base_perms)
            except Exception:
                pass
                
    # === チャンネルごとの権限設定 ===
    # 運営系チャンネル
    planning_txt = discord.utils.get(guild.text_channels, name="📁｜企画進行")
    planning_vc = discord.utils.get(guild.voice_channels, name="🔊｜企画進行vc")
    pr_txt = discord.utils.get(guild.text_channels, name="📁｜広報")
    pr_vc = discord.utils.get(guild.voice_channels, name="🔊｜広報vc")
    ext_txt = discord.utils.get(guild.text_channels, name="📁｜外部連携")
    ext_vc = discord.utils.get(guild.voice_channels, name="🔊｜外部連携vc")
    
    admin_channels = [planning_txt, planning_vc, pr_txt, pr_vc, ext_txt, ext_vc]
    
    # 運営系チャンネルへの共通設定（一般参加者、スポンサー等は完全不可視）
    for ch in admin_channels:
        if ch:
            try:
                await ch.set_permissions(guild.default_role, view_channel=False)
                for r in [sponsor_role, kyosai_role, judge_role, mentor_role, participant_role]:
                    if r:
                        await ch.set_permissions(r, view_channel=False)
                
                # 運営メンバー全体は見れる
                if mgmt_role:
                    await ch.set_permissions(mgmt_role, view_channel=True, send_messages=True)
                if ume_role:
                    await ch.set_permissions(ume_role, view_channel=True, send_messages=True, manage_messages=True)
            except Exception:
                pass
                
    # 各班専用の設定（他の班は見る専）
    # 企画進行班
    for ch in [planning_txt, planning_vc]:
        if ch:
            if kikaku_role:
                await ch.set_permissions(kikaku_role, send_messages=True, manage_messages=True)
            if koho_role:
                await ch.set_permissions(koho_role, send_messages=False)
            if renkei_role:
                await ch.set_permissions(renkei_role, send_messages=False)
                
    # 広報班
    for ch in [pr_txt, pr_vc]:
        if ch:
            if koho_role:
                await ch.set_permissions(koho_role, send_messages=True, manage_messages=True)
            if kikaku_role:
                await ch.set_permissions(kikaku_role, send_messages=False)
            if renkei_role:
                await ch.set_permissions(renkei_role, send_messages=False)
                
    # 外部連携班
    for ch in [ext_txt, ext_vc]:
        if ch:
            if renkei_role:
                await ch.set_permissions(renkei_role, send_messages=True, manage_messages=True)
            if kikaku_role:
                await ch.set_permissions(kikaku_role, send_messages=False)
            if koho_role:
                await ch.set_permissions(koho_role, send_messages=False)

    # === カテゴリーごとの認証・非表示設定 ===
    welcome_category = discord.utils.find(lambda c: "WELCOME" in c.name, guild.categories)
    if welcome_category:
        # @everyone は閲覧可能、書き込み不可
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=True, send_messages=False, add_reactions=False)
        }
        if ume_role:
            overwrites[ume_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_messages=True)
        if mgmt_role:
            overwrites[mgmt_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True)
            
        for ch in welcome_category.channels:
            try:
                await ch.edit(overwrites=overwrites)
            except Exception as e:
                print(f"Failed to set welcome channel permissions: {e}")

    # WELCOME 以外のカテゴリー（参加者・運営のみ閲覧・書き込み可能）
    for category in guild.categories:
        if "WELCOME" in category.name or "運営" in category.name:
            continue
            
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False)
        }
        
        if participant_role:
            overwrites[participant_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, add_reactions=True, read_message_history=True)
        if mentor_role:
            overwrites[mentor_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, add_reactions=True, read_message_history=True)
        if sponsor_role:
            overwrites[sponsor_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, add_reactions=True, read_message_history=True)
        if judge_role:
            overwrites[judge_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, add_reactions=True, read_message_history=True)
        if mgmt_role:
            overwrites[mgmt_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_messages=True)
        if ume_role:
            overwrites[ume_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_messages=True)
            
        for ch in category.channels:
            try:
                await ch.edit(overwrites=overwrites)
            except Exception as e:
                print(f"Failed to set category channel permissions: {e}")

    await interaction.followup.send("✅ 権限のセットアップが完了しました！（未同意者向けの非表示設定も適用されました）", silent=True)

@client.tree.command(name="server_info", description="【運営用】現在の全チャンネル・ロール一覧とID・権限状況を取得表示します")
@app_commands.default_permissions(administrator=True)
async def inspect_server(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    if not guild:
        await interaction.followup.send("エラー: サーバー内で実行してください。", ephemeral=True, silent=True)
        return

    categories = guild.categories
    text_channels = guild.text_channels
    voice_channels = guild.voice_channels
    
    ch_summary = []
    for cat in categories:
        ch_summary.append(f"📁 **{cat.name}** (ID: `{cat.id}`)")
        for ch in cat.channels:
            type_icon = "💬" if isinstance(ch, discord.TextChannel) else ("🔊" if isinstance(ch, discord.VoiceChannel) else "📢")
            ch_summary.append(f"  └ {type_icon} {ch.name} (ID: `{ch.id}`)")
            
    no_cat = [c for c in guild.channels if c.category is None and not isinstance(c, discord.CategoryChannel)]
    if no_cat:
        ch_summary.append("📂 **(カテゴリなし)**")
        for ch in no_cat:
            type_icon = "💬" if isinstance(ch, discord.TextChannel) else ("🔊" if isinstance(ch, discord.VoiceChannel) else "📢")
            ch_summary.append(f"  └ {type_icon} {ch.name} (ID: `{ch.id}`)")

    roles = guild.roles
    role_summary = []
    for r in sorted(roles, key=lambda x: x.position, reverse=True):
        if r.is_default():
            role_summary.append(f"👥 **{r.name}** (ID: `{r.id}`) - @everyone")
        else:
            perms = []
            if r.permissions.administrator: perms.append("管理者")
            if r.permissions.manage_channels: perms.append("チャンネル管理")
            if r.permissions.manage_roles: perms.append("ロール管理")
            if r.permissions.mention_everyone: perms.append("全体メンション可")
            perm_str = f" [{', '.join(perms)}]" if perms else ""
            role_summary.append(f"🎖️ {r.name} (ID: `{r.id}`){perm_str}")

    embed1 = discord.Embed(
        title=f"📊 サーバー設定状況: {guild.name}",
        description=f"• **サーバーID**: `{guild.id}`\n• **メンバー数**: {guild.member_count} 人\n• **チャンネル総数**: {len(guild.channels)} (テキスト: {len(text_channels)}, VC: {len(voice_channels)})\n• **ロール総数**: {len(roles)} 個",
        color=0x5865F2
    )

    ch_text = "\n".join(ch_summary)
    if len(ch_text) > 3900:
        ch_text = ch_text[:3900] + "\n... (以下省略)"
        
    embed2 = discord.Embed(
        title="📺 チャンネル一覧 & IDマップ",
        description=ch_text or "チャンネルはありません",
        color=0x448AFF
    )

    role_text = "\n".join(role_summary)
    if len(role_text) > 3900:
        role_text = role_text[:3900] + "\n... (以下省略)"

    embed3 = discord.Embed(
        title="🎖️ ロール一覧 & 主要権限",
        description=role_text or "ロールはありません",
        color=0x00E676
    )

    await interaction.followup.send(embeds=[embed1, embed2, embed3], ephemeral=True, silent=True)

@client.tree.command(name="create_missing_roles", description="不足しているロールをすべて作成します")
@app_commands.default_permissions(administrator=True)
async def create_missing_roles(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    
    roles_to_create = [
        "🎨 デザイン", "💻 エンジニア", "📊 ビジネス・企画",
        "🚹 男", "🚺 女",
        "🎓 27卒", "🎓 28卒", "🎓 29卒", "🎓 30卒", "🎓 31卒以降", "💼 社会人",
        "💻 フロントエンド", "💻 バックエンド", "💻 インフラ・クラウド", "💻 モバイルアプリ", "💻 AI・機械学習", "💻 データサイエンス", "💻 セキュリティ", "💻 ゲームエンジニア", "💻 QA・テスター", "💻 UI/UXデザイナー", "💻 PdM", "💻 PM", "💻 SRE", "💻 DevRel", "💻 社内SE・情シス", "🏢 営業", "🏢 企画・マーケティング", "🏢 人事・総務・法務", "🏢 経理・財務", "🏢 事務・アシスタント", "🏢 コンサルティング", "🏢 クリエイター・デザイン", "🏢 メディア・マスコミ", "🏢 研究・開発", "🏢 製造・生産管理", "🏢 建築・土木", "🏢 医療・福祉・介護", "🏢 教育・保育", "🏢 金融・保険", "🏢 不動産", "🏢 販売・サービス", "🏢 飲食・フード", "🏢 運輸・物流", "🏢 農林水産", "🏢 公務員・団体職員", "🏢 専門職（士業等）", "🏢 その他",
        "💻 Python", "💻 JavaScript", "💻 TypeScript", "💻 Go", "💻 Rust", "💻 C/C++", "💻 C#", 
        "💻 Java", "💻 Ruby", "💻 PHP", "💻 Swift", "💻 Kotlin", "💻 HTML/CSS", "💻 SQL", "💻 Dart",
        "🤖 Antigravity", "🤖 Gemini", "🤖 Google AI Studio", "🤖 Vertex AI", "🤖 ChatGPT", "🤖 Claude", 
        "🤖 Perplexity", "🤖 GitHub Copilot", "🤖 Cursor", "🤖 v0", "🤖 Devin", "🤖 Cline", "🤖 Dify", 
        "🤖 Coze", "🤖 Notion AI",
        "🤖 Midjourney", "🤖 Stable Diffusion", "🤖 DALL-E 3", "🤖 Adobe Firefly", "🤖 Runway", "🤖 Sora", 
        "🤖 Luma Dream Machine", "🤖 Suno", "🤖 Udio", "🤖 Vrew", "🤖 HeyGen", "🤖 Canva AI", "🤖 Figma AI", 
        "🤖 Make", "🤖 Zapier"
    ]
    
    created = []
    for rname in roles_to_create:
        if not discord.utils.get(guild.roles, name=rname):
            try:
                await guild.create_role(name=rname)
                created.append(rname)
            except Exception as e:
                print(f"Failed to create role {rname}: {e}")
            
    if created:
        await interaction.followup.send(f"以下のロールを作成しました！\n{', '.join(created)}", silent=True)
    else:
        await interaction.followup.send("すべてのロールは既に存在しています。", silent=True)

@client.tree.command(name="template", description="各種テンプレートを呼び出します")
@app_commands.describe(type="呼び出したいテンプレートの種類を選択してください")
@app_commands.choices(type=[
    app_commands.Choice(name="👋 自己紹介", value="intro"),
    app_commands.Choice(name="🤝 メンバー募集", value="recruit"),
    app_commands.Choice(name="💡 アイデア共有", value="idea"),
])
async def template_command(interaction: discord.Interaction, type: app_commands.Choice[str]):
    template_text = TEMPLATES.get(type.value, "テンプレートが見つかりませんでした。")
    await interaction.response.send_message(template_text, ephemeral=True, silent=True)

sticky_messages = {}
STICKY_PREFIX = "📌 **【テンプレート】** このチャンネルでは以下をコピーしてご活用ください！"

def _match_template(channel_name: str):
    if "自己紹介" in channel_name:
        return TEMPLATES["intro"]
    if "メンバー募集" in channel_name:
        return TEMPLATES["recruit"]
    if "アイデア" in channel_name:
        return TEMPLATES["idea"]
    return None

async def _cleanup_old_sticky(channel: discord.TextChannel):
    try:
        async for msg in channel.history(limit=50):
            if msg.author == client.user and STICKY_PREFIX in msg.content:
                await msg.delete()
    except Exception:
        pass

STICKY_INITIALIZED = False
_STICKY_LOCK = asyncio.Lock()

def _sticky_db_load_all() -> dict:
    """全stickyの保存状態を一括取得（起動1回だけの同期呼び出し用）。"""
    try:
        conn = db_connect()
        c = conn.cursor()
        c.execute('SELECT channel_id, message_id FROM sticky_messages')
        rows = c.fetchall()
        conn.close()
        return {int(cid): int(mid) for cid, mid in rows if cid and mid}
    except Exception:
        return {}

def _sticky_db_save(channel_id, message_id):
    try:
        conn = db_connect()
        c = conn.cursor()
        c.execute('INSERT OR REPLACE INTO sticky_messages (channel_id, message_id) VALUES (?, ?)',
                  (str(channel_id), str(message_id)))
        conn.commit()
        conn.close()
    except Exception:
        pass

async def initialize_sticky_messages():
    # 起動時のsticky処理。DBに保存済みのメッセージIDが生きている場合はそれを引継ぎ、
    # 再起動・再接続時に「削除→再貼り」を一切行わない（重複通知の完全防止）。
    # 生存しない（削除された）場合のみ、清掃して1回だけ新規投稿する。
    # フラグはawaitより前に立てる（送信中にREADYが再発火したときの同時投稿レース防止）。
    global STICKY_INITIALIZED
    if STICKY_INITIALIZED:
        return
    async with _STICKY_LOCK:
        if STICKY_INITIALIZED:
            return
        STICKY_INITIALIZED = True
        saved_map = await asyncio.to_thread(_sticky_db_load_all)
        for guild in client.guilds:
            for channel in guild.text_channels:
                template_text = _match_template(channel.name)
                if not template_text:
                    continue
                try:
                    if channel.id in saved_map:
                        try:
                            await channel.fetch_message(saved_map[channel.id])
                            sticky_messages[channel.id] = saved_map[channel.id]
                            continue
                        except Exception:
                            pass  # 保存済みメッセージが消されている→再作成へ
                    # DB未登録の場合は、直近50件から既存のBot stickyを探して引継ぐ
                    # （再起動・再接続時に一切投稿しない=重複通知ゼロ）
                    existing_id = None
                    try:
                        async for m in channel.history(limit=50):
                            if m.author == client.user and STICKY_PREFIX in (m.content or ""):
                                existing_id = m.id  # historyは新しい順
                                break
                    except Exception:
                        existing_id = None
                    if existing_id:
                        sticky_messages[channel.id] = existing_id
                        await asyncio.to_thread(_sticky_db_save, channel.id, existing_id)
                        # 引継ぎ以外の重複stickyがあれば掃除
                        try:
                            async for m in channel.history(limit=50):
                                if m.author == client.user and STICKY_PREFIX in (m.content or "") and m.id != existing_id:
                                    await m.delete()
                        except Exception:
                            pass
                        continue
                    await _cleanup_old_sticky(channel)
                    new_msg = await channel.send(f"{STICKY_PREFIX}\n\n{template_text}", silent=True)
                    sticky_messages[channel.id] = new_msg.id
                    await asyncio.to_thread(_sticky_db_save, channel.id, new_msg.id)
                except Exception as e:
                    print(f"Error initializing sticky for {channel.name}: {e}")


@client.event
async def on_voice_state_update(member, before, after):
    # Dynamic VC logic
    if after.channel:
        cat = after.channel.category
        if cat:
            empty_vcs = [vc for vc in cat.voice_channels if len(vc.members) == 0]
            if len(empty_vcs) == 0:
                base_name = after.channel.name
                import re
                base_name = re.sub(r' \d+$', '', base_name)
                new_name = f"{base_name} {len(cat.voice_channels) + 1}"
                try:
                    await cat.create_voice_channel(name=new_name)
                except:
                    pass
                
    if before.channel:
        cat = before.channel.category
        if cat and len(before.channel.members) == 0:
            empty_vcs = [vc for vc in cat.voice_channels if len(vc.members) == 0]
            if len(empty_vcs) > 1:
                import re
                if re.search(r' \d+$', before.channel.name):
                    try:
                        await before.channel.delete()
                    except:
                        pass

@client.event
async def on_reaction_add(reaction, user):
    if user.bot: return
    if reaction.message.author == user: return
    target_user = reaction.message.author
    if target_user.bot: return
    
    conn = db_connect()
    c = conn.cursor()
    c.execute('SELECT xp, level FROM users WHERE user_id = ?', (target_user.id,))
    row = c.fetchone()
    if row:
        xp = row[0] + 10
        level = row[1]
    else:
        xp = 10
        level = 1
        
    new_level = (xp // 50) + 1
    leveled_up = new_level > level
    
    c.execute('INSERT OR REPLACE INTO users (user_id, xp, level) VALUES (?, ?, ?)', (target_user.id, xp, new_level))
    conn.commit()
    conn.close()
    
    if leveled_up:
        try:
            guild = reaction.message.guild
            # 🏆｜レベル・通知 チャンネルを検索
            level_ch = discord.utils.get(guild.text_channels, name="🏆｜レベル・通知")
            if not level_ch:
                # 無ければ自動で作成 (COMMUNITYカテゴリーを探す)
                category = discord.utils.find(lambda c: "COMMUNITY" in c.name or "WELCOME" in c.name, guild.categories)
                if category:
                    level_ch = await guild.create_text_channel(name="🏆｜レベル・通知", category=category)
                else:
                    level_ch = await guild.create_text_channel(name="🏆｜レベル・通知")
            
            await level_ch.send(f"🎉 {target_user.mention} がレベルアップしました！ (Lv.{new_level}) 🚀", silent=True, allowed_mentions=discord.AllowedMentions.none())
        except Exception as e:
            print(f"Level notification error: {e}")

@client.event
async def on_ready():
    print(f'Logged in as {client.user} (ID: {client.user.id})')
    print('------')
    await initialize_sticky_messages()
    print('Bot is ready and slash commands are synced!')

@client.event
async def on_message(message: discord.Message):
    # コミュニティ・アップデートの翻訳
    ch_name = getattr(message.channel, 'name', '').lower()
    if "コミュニティ・アップデート" in ch_name or "community-updates" in ch_name or "コミュニティアップデート" in ch_name:
        # 英語のメッセージが来たら翻訳する (botでもwebhookでもユーザーでも翻訳)
        # ただし自分自身の翻訳返信は対象外（再翻訳→返信→再翻訳の無限ループ防止）
        if message.author != client.user:
            content_text = message.content or ""
            # Embedがある場合はEmbedの説明文も対象にする
            for emb in message.embeds:
                if emb.description:
                    content_text += "\n" + emb.description

            if content_text.strip():
                try:
                    translated = GoogleTranslator(source='auto', target='ja').translate(content_text)
                    if translated:
                        await message.reply(f"🇯🇵 **自動翻訳:**\n{translated}", silent=True)
                except Exception as e:
                    print(f"Translation failed: {e}")

    if message.author.bot:
        return
    # DB保存+埋め込みは重いのでバックグラウンドへ（返信を遅らせない）
    asyncio.create_task(_log_message_background(message))
    # AI技術サポート/チャット (DMまたはメンションされた場合)
    is_dm = isinstance(message.channel, discord.DMChannel)
    if is_dm or client.user.mentioned_in(message):
        prompt = message.content.replace(f'<@{client.user.id}>', '').replace(f'<@!{client.user.id}>', '').strip()
        started = time.monotonic()
        try:
            async with message.channel.typing():
                answer = await ask_gemini(prompt, guild=message.guild)
        except Exception as e:
            # 何があっても無返信にはしない（ユーザーに状況を伝える）
            print(f"ask_gemini failed: {type(e).__name__}: {e}")
            answer = "⚠️ 一時的なエラーで回答できませんでした。少し時間をおいて、もう一度メンションしてください。"
        if not answer:
            answer = "⚠️ 回答を生成できませんでした。もう一度メンションしてください。"
        # Discordの1メッセージ上限2000文字を超えると送信自体が失敗して無返信になるため、安全に切る
        if len(answer) > 1950:
            answer = answer[:1950] + "\n…（長いため省略）"
        try:
            await message.reply(answer, silent=True)
            print(f"AI reply sent: dm={is_dm} user={message.author.id} in {time.monotonic() - started:.1f}s")
        except Exception as e:
            print(f"AI reply failed: {type(e).__name__}: {e}")

    # スレッドやダイレクトメッセージなど、通常のテキストチャンネル以外はスキップ
    if not isinstance(message.channel, discord.TextChannel):
        return

    template_text = _match_template(getattr(message.channel, 'name', ''))
    if not template_text:
        return
    old_id = sticky_messages.get(message.channel.id)
    if old_id:
        try:
            old_msg = await message.channel.fetch_message(old_id)
            await old_msg.delete()
        except Exception:
            pass
    else:
        await _cleanup_old_sticky(message.channel)
    try:
        new_msg = await message.channel.send(f"{STICKY_PREFIX}\n\n{template_text}", silent=True)
        sticky_messages[message.channel.id] = new_msg.id
        # 再起動時に再投稿しないよう、新しいIDを永続化（バックグラウンドで書き込み）
        asyncio.create_task(asyncio.to_thread(_sticky_db_save, message.channel.id, new_msg.id))
    except Exception as e:
        print(f"Error sending sticky message: {e}")


@client.tree.command(name="task", description="【リーダー・運営専用】タスク用のチャンネルを生成します")
@app_commands.describe(assignees="アサインするメンバーを @メンション で指定（複数指定可）", title="タスク名")
async def create_task(interaction: discord.Interaction, assignees: str, title: str):
    allowed_roles = ["運営統括", "企画進行班リーダー", "広報班リーダー", "外部連携班リーダー"]
    has_role = any(r.name in allowed_roles for r in interaction.user.roles)
    if not has_role and not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("このコマンドを実行する権限がありません。", ephemeral=True, silent=True)
        return
        
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    
    import re
    # 文字列からユーザーIDをすべて抽出
    user_ids = [int(uid) for uid in re.findall(r'<@!?(\d+)>', assignees)]
    
    members = []
    for uid in set(user_ids):
        member = guild.get_member(uid)
        if not member:
            try:
                member = await guild.fetch_member(uid)
            except Exception:
                pass
        if member:
            members.append(member)
            
    if not members:
        await interaction.followup.send("エラー: アサインするメンバーを @メンション で1人以上指定してください。", ephemeral=True, silent=True)
        return
        
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(read_messages=False),
        interaction.user: discord.PermissionOverwrite(read_messages=True, send_messages=True),
    }
    for member in members:
        overwrites[member] = discord.PermissionOverwrite(read_messages=True, send_messages=True)
        
    cat = interaction.channel.category
    new_ch = await guild.create_text_channel(name=f"📝-{title}", category=cat, overwrites=overwrites)
    
    mentions_str = " ".join(m.mention for m in members)
    await new_ch.send(f"@silent {mentions_str} 新しいタスク「{title}」が割り当てられました！\n進捗が変わったら `/status` コマンドで状態を更新してください。", silent=True)
    await interaction.followup.send(f"タスクチャンネル {new_ch.mention} を作成しました。", silent=True)

@client.tree.command(name="status", description="タスクチャンネルの進捗ステータスを更新します")
@app_commands.choices(state=[
    app_commands.Choice(name="順調", value="🟢"),
    app_commands.Choice(name="やや遅れ", value="🟡"),
    app_commands.Choice(name="SOS", value="🔴"),
    app_commands.Choice(name="完了", value="✅")
])
async def update_status(interaction: discord.Interaction, state: app_commands.Choice[str]):
    ch = interaction.channel
    old_name = ch.name
    import re
    clean_name = re.sub(r'^[🟢🟡🔴✅📝]-', '', old_name)
    new_name = f"{state.value}-{clean_name}"
    await ch.edit(name=new_name)
    await interaction.response.send_message(f"ステータスを {state.name} に更新しました！", silent=True)

@client.tree.command(name="timer", description="指定分数後にメンションでお知らせします")
async def timer_cmd(interaction: discord.Interaction, minutes: int, message: str = "時間です！"):
    await interaction.response.send_message(f"{minutes}分後にアラームをセットしました。", silent=True)
    await asyncio.sleep(minutes * 60)
    await interaction.channel.send(f"{interaction.user.mention} ⏰ {message}", silent=True)

@client.tree.command(name="level", description="現在の自分のレベルと経験値（XP）を確認します")
async def check_level(interaction: discord.Interaction):
    user = interaction.user
    conn = db_connect()
    c = conn.cursor()
    c.execute('SELECT xp, level FROM users WHERE user_id = ?', (user.id,))
    row = c.fetchone()
    conn.close()
    
    if row:
        xp = row[0]
        level = row[1]
    else:
        xp = 0
        level = 1
        
    next_level = level + 1
    next_level_total_xp_required = level * 50
    xp_needed_for_next = next_level_total_xp_required - xp
    
    current_level_base = (level - 1) * 50
    current_level_progress = xp - current_level_base
    progress_percent = min(max(int((current_level_progress / 50) * 100), 0), 100)
    
    bar_length = 10
    filled_blocks = min(max(int(progress_percent / 10), 0), bar_length)
    empty_blocks = bar_length - filled_blocks
    progress_bar = "🟩" * filled_blocks + "⬜" * empty_blocks
    
    embed = discord.Embed(
        title=f"📊 {user.display_name} さんのレベルステータス",
        color=0xFFAB00
    )
    embed.set_thumbnail(url=user.display_avatar.url if user.display_avatar else None)
    embed.add_field(name="🏆 現在のレベル", value=f"**Lv. {level}**", inline=True)
    embed.add_field(name="✨ 累積経験値 (XP)", value=f"**{xp} XP**", inline=True)
    embed.add_field(name="📈 次のレベルまで", value=f"残り **{xp_needed_for_next} XP** (合計 {next_level_total_xp_required} XP で Lv.{next_level}へ)", inline=False)
    embed.add_field(name="🗺️ 進捗状況", value=f"{progress_bar} ({progress_percent}%)", inline=False)
    
    await interaction.response.send_message(embed=embed, ephemeral=True, silent=True)

@client.tree.command(name="set_deadline", description="【運営用】提出期限（カウントダウン目標日時）を設定します")
@app_commands.default_permissions(administrator=True)
async def set_deadline(interaction: discord.Interaction, target_time: str):
    # format: YYYY-MM-DD HH:MM
    try:
        dt = datetime.datetime.strptime(target_time, "%Y-%m-%d %H:%M")
        conn = db_connect()
        c = conn.cursor()
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('deadline', ?)", (dt.isoformat(),))
        conn.commit()
        conn.close()
        await interaction.response.send_message(f"提出期限を {target_time} に設定しました。", silent=True)
    except Exception:
        await interaction.response.send_message("フォーマットが違います。例: 2026-06-30 18:00", ephemeral=True, silent=True)

@client.tree.command(name="cancel_deadline", description="【運営用】提出期限の設定をクリアし、カウントダウンチャンネルをすべて削除します")
@app_commands.default_permissions(administrator=True)
async def cancel_deadline(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        conn = db_connect()
        c = conn.cursor()
        c.execute("DELETE FROM settings WHERE key='deadline'")
        conn.commit()
        conn.close()
        
        # 既存のカウントダウン用VCをすべて削除する
        guild = interaction.guild
        deleted_count = 0
        for ch in guild.voice_channels:
            if "⏳｜" in ch.name:
                try:
                    await ch.delete()
                    deleted_count += 1
                except Exception as e:
                    print(f"Failed to delete channel {ch.name}: {e}")
                    
        await interaction.followup.send(f"提出期限の設定を解除し、カウントダウンチャンネルを削除しました（削除件数: {deleted_count}件）。", silent=True)
    except Exception as e:
        await interaction.followup.send(f"エラーが発生しました: {e}", silent=True)

@client.tree.command(name="schedule_message", description="【運営用】指定日時にメッセージを予約送信します（メンション選択＆改行対応）")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(
    target_time="送信予定日時 (例: 2026-07-30 18:00)",
    channel="送信先のテキストチャンネル",
    mention_type="メンションの種類 (指定しない場合はメンションなし)",
    role="メンションするロール (mention_typeで『指定ロール』を選ぶか直接ロールを指定)",
    message="メッセージ本文 (省略すると改行入力ができる専用画面が開きます)"
)
@app_commands.choices(mention_type=[
    app_commands.Choice(name="なし (メンション不要)", value="none"),
    app_commands.Choice(name="@everyone (全体)", value="everyone"),
    app_commands.Choice(name="@here (アクティブメンバー)", value="here"),
    app_commands.Choice(name="特定ロール指定", value="role"),
])
async def schedule_message(
    interaction: discord.Interaction,
    target_time: str,
    channel: discord.TextChannel,
    mention_type: Optional[str] = None,
    role: Optional[discord.Role] = None,
    message: Optional[str] = None
):
    try:
        dt = datetime.datetime.strptime(target_time, "%Y-%m-%d %H:%M")
        send_at_str = dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        await interaction.response.send_message("❌ 送信日時のフォーマットが間違っています。例: `2026-07-30 18:00`", ephemeral=True, silent=True)
        return

    # メンション文字列の組み立て
    mention_prefix = ""
    if mention_type == "everyone":
        mention_prefix = "@everyone"
    elif mention_type == "here":
        mention_prefix = "@here"
    elif mention_type == "role" or role is not None:
        if role:
            mention_prefix = role.mention
        else:
            await interaction.response.send_message("❌ 『特定ロール指定』を選ぶ場合は、ロール引数でロールを選択してください。", ephemeral=True, silent=True)
            return

    # メッセージ本文が空の場合は Modal ポップアップ入力画面を開く
    if not message:
        modal = ScheduleCreateModal(send_at_str, channel, mention_prefix)
        await interaction.response.send_modal(modal)
        return

    # 直接入力された場合は \n を実際の改行コードに変換
    raw_msg = message.replace("\\n", "\n").strip()
    final_msg = f"{mention_prefix}\n{raw_msg}" if mention_prefix else raw_msg

    conn = db_connect()
    c = conn.cursor()
    c.execute("INSERT INTO schedules (channel_id, send_at, message) VALUES (?, ?, ?)", (channel.id, send_at_str, final_msg))
    conn.commit()
    conn.close()
    client.mark_schedules_dirty()

    mention_info = f"\n• メンション: `{mention_prefix}`" if mention_prefix else ""
    await interaction.response.send_message(
        f"✅ {channel.mention} 宛に **{send_at_str}** のメッセージ送信予約を完了しました！{mention_info}\n\n"
        f"📝 **予約メッセージ内容:**\n```\n{final_msg}\n```",
        ephemeral=True,
        silent=True
    )

@client.tree.command(name="add_knowledge", description="【運営用】AIのナレッジベース（RAG）に情報を追加します")
@app_commands.default_permissions(administrator=True)
async def add_knowledge(interaction: discord.Interaction, text: str):
    conn = db_connect()
    c = conn.cursor()
    c.execute("INSERT INTO knowledge (content) VALUES (?)", (text,))
    conn.commit()
    conn.close()
    await interaction.response.send_message("ナレッジを追加しました！AIがこれを参考に回答するようになります。", silent=True)

@client.tree.command(name="spawn_sos_button", description="【運営用】SOS窓口にメンター呼び出しボタンを設置します")
@app_commands.default_permissions(administrator=True)
async def spawn_sos_button(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🆘 メンター呼び出し窓口", 
        description="技術的に詰まった、または運営に緊急で相談したい場合は、下のボタンを押してください。\n待機中のメンター・スタッフに通知が飛びます！", 
        color=0xFF5252
    )
    await interaction.channel.send(embed=embed, view=MentorSummonView())
    await interaction.response.send_message("ボタンを設置しました。", ephemeral=True)

@client.tree.command(name="events", description="【運営用】現在登録されているDiscordイベントの一覧を取得・表示します")
@app_commands.default_permissions(administrator=True)
async def list_events(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    try:
        events = await guild.fetch_scheduled_events()
        if not events:
            await interaction.followup.send("現在スケジュールされているイベントはありません。", ephemeral=True, silent=True)
            return
            
        embeds = []
        for event in events:
            embed = discord.Embed(
                title=event.name,
                description=event.description or "（説明なし）",
                color=0x5865F2,
                url=event.url
            )
            timestamp = int(event.start_time.timestamp())
            embed.add_field(name="📅 開始時刻", value=f"<t:{timestamp}:F> (<t:{timestamp}:R>)", inline=False)
            embed.add_field(name="📍 場所", value=event.location or "Discord内", inline=True)
            embed.add_field(name="👥 参加予定者数", value=f"{event.user_count or 0} 人", inline=True)
            embed.set_footer(text=f"ステータス: {event.status.name} | ID: {event.id}")
            embeds.append(embed)
            
        await interaction.followup.send(f"📅 **取得したイベント一覧 ({len(events)}件)**:", embeds=embeds[:10], ephemeral=True, silent=True)
    except Exception as e:
        await interaction.followup.send(f"イベントの取得中にエラーが発生しました: {e}", ephemeral=True, silent=True)

@client.tree.command(name="setup_event_reminder", description="【運営用】イベント自動リマインダーの通知先・ロール・文面を設定します")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(
    channel="リマインドを送信するテキストチャンネル",
    role="メンションするロール（指定しない場合は @everyone または 参加者）",
    template="文面。プレースホルダー: {name}, {time}, {location}, {url}, {role}",
    minutes_before="何分前に通知を送るか (例: 60 で1時間前、30 で30分前、120 で2時間前)"
)
async def setup_event_reminder(
    interaction: discord.Interaction, 
    channel: discord.TextChannel = None, 
    role: discord.Role = None, 
    template: str = None,
    minutes_before: int = None
):
    await interaction.response.defer(ephemeral=True)
    conn = db_connect()
    c = conn.cursor()
    
    updated = []
    if channel:
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('event_reminder_channel_id', ?)", (str(channel.id),))
        updated.append(f"• **通知チャンネル**: {channel.mention}")
    if role:
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('event_reminder_role_id', ?)", (str(role.id),))
        updated.append(f"• **メンションロール**: {role.mention}")
    if template:
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('event_reminder_template', ?)", (template,))
        display_tpl = template.replace("\\n", "\n")
        updated.append(f"• **テンプレート文面**:\n```\n{display_tpl}\n```")
    if minutes_before is not None:
        if minutes_before <= 0:
            await interaction.followup.send("エラー: minutes_before は正の整数を指定してください。", ephemeral=True, silent=True)
            conn.close()
            return
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('event_reminder_minutes_before', ?)", (str(minutes_before),))
        updated.append(f"• **通知タイミング**: イベント開始の **{minutes_before} 分前**")
        
    conn.commit()
    conn.close()
    client.invalidate_settings_cache()

    if not updated:
        await interaction.followup.send("パラメータが指定されていません。設定は変更されていません。", ephemeral=True, silent=True)
    else:
        await interaction.followup.send("✅ **イベントリマインダー設定を更新しました：**\n\n" + "\n".join(updated), ephemeral=True, silent=True)

@client.tree.command(name="cancel_event_reminder", description="【運営用】イベント自動リマインダーを一時停止・再開、または設定リセットします")
@app_commands.default_permissions(administrator=True)
@app_commands.choices(action=[
    app_commands.Choice(name="⏸️ 自動リマインダーを一時停止・無効化", value="disable"),
    app_commands.Choice(name="▶️ 自動リマインダーを再開・有効化", value="enable"),
    app_commands.Choice(name="🔄 設定（チャンネル・ロール・文面）を初期リセット", value="reset"),
])
async def cancel_event_reminder(interaction: discord.Interaction, action: app_commands.Choice[str]):
    await interaction.response.defer(ephemeral=True)
    conn = db_connect()
    c = conn.cursor()
    
    if action.value == "disable":
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('event_reminder_enabled', 'false')")
        conn.commit()
        conn.close()
        await interaction.followup.send("⏸️ **イベント自動リマインダーを一時停止（無効化）しました。**\nイベントが開催されても自動リマインドは送信されません。", ephemeral=True, silent=True)
    elif action.value == "enable":
        c.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('event_reminder_enabled', 'true')")
        conn.commit()
        conn.close()
        await interaction.followup.send("▶️ **イベント自動リマインダーを再開（有効化）しました。**", ephemeral=True, silent=True)
    elif action.value == "reset":
        c.execute("DELETE FROM settings WHERE key IN ('event_reminder_channel_id', 'event_reminder_role_id', 'event_reminder_template', 'event_reminder_enabled', 'event_reminder_minutes_before')")
        conn.commit()
        conn.close()
        client.invalidate_settings_cache()
        await interaction.followup.send("🔄 **イベントリマインダーの設定（通知先・ロール・テンプレート・タイマー）を初期状態にリセットしました。**", ephemeral=True, silent=True)

    client.invalidate_settings_cache()

@client.tree.command(name="schedules", description="【運営用】予約メッセージおよびイベントリマインダー設定の確認・編集を行います")
@app_commands.default_permissions(administrator=True)
async def list_schedules(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    conn = db_connect()
    c = conn.cursor()
    
    # 1. イベントリマインダー設定の取得
    c.execute("SELECT value FROM settings WHERE key='event_reminder_channel_id'")
    ch_row = c.fetchone()
    c.execute("SELECT value FROM settings WHERE key='event_reminder_role_id'")
    role_row = c.fetchone()
    c.execute("SELECT value FROM settings WHERE key='event_reminder_template'")
    tpl_row = c.fetchone()
    c.execute("SELECT value FROM settings WHERE key='event_reminder_enabled'")
    enabled_row = c.fetchone()
    c.execute("SELECT value FROM settings WHERE key='event_reminder_minutes_before'")
    minutes_row = c.fetchone()
    
    guild = interaction.guild
    
    # チャンネル表示
    ch_str = "未指定 (自動判定)"
    if ch_row:
        ch = guild.get_channel(int(ch_row[0])) if guild else None
        if ch:
            ch_str = ch.mention
        else:
            ch_str = f"<#{ch_row[0]}>"
        
    # ロール表示
    role_str = "未指定 (@everyone または 参加者)"
    if role_row:
        role = guild.get_role(int(role_row[0])) if guild else None
        if role:
            role_str = role.mention
        else:
            role_str = f"<@&{role_row[0]}>"
        
    # ステータス表示
    is_enabled = (enabled_row[0] != 'false') if enabled_row else True
    status_str = "🟢 有効（稼働中）" if is_enabled else "🔴 一時停止中"
    
    # タイマー表示
    minutes_str = f"{minutes_row[0]} 分前" if minutes_row else "60 分前 (1時間前)"
    
    # テンプレート表示
    tpl_str = tpl_row[0].replace("\\n", "\n") if tpl_row else "（デフォルトテンプレート）"
    
    embed = discord.Embed(
        title="⚙️ イベント自動リマインダーの現在の設定",
        color=0x5865F2 if is_enabled else 0x95A5A6
    )
    embed.add_field(name="📊 稼働ステータス", value=status_str, inline=True)
    embed.add_field(name="⏰ 送信タイマー", value=minutes_str, inline=True)
    embed.add_field(name="📌 通知チャンネル", value=ch_str, inline=True)
    embed.add_field(name="👥 メンション対象", value=role_str, inline=True)
    embed.add_field(name="📝 テンプレート文面", value=f"```\n{tpl_str}\n```", inline=False)
    
    # 2. 予約送信メッセージ一覧
    c.execute("SELECT id, channel_id, send_at, message FROM schedules ORDER BY send_at ASC")
    rows = c.fetchall()
    conn.close()
    
    msg_content = "📅 **スケジュール管理パネル**"
    if rows:
        msg_content += f"\n\n📨 **個別予約送信メッセージ ({len(rows)}件):**\n下のドロップダウンから選択して修正・削除が行えます。"
        view = ScheduleManageView(rows)
        await interaction.followup.send(content=msg_content, embed=embed, view=view, ephemeral=True, silent=True)
    else:
        msg_content += "\n\n📨 **個別予約送信メッセージ:** 現在登録されている個別予約メッセージはありません。\n（`/schedule_message` で追加できます）"
        await interaction.followup.send(content=msg_content, embed=embed, ephemeral=True, silent=True)


class _HealthHandler(SimpleHTTPRequestHandler):
    """ヘルスチェック専用ハンドラ。ルート以外のファイル一覧・ソース露出を防ぎ、
    /debug/messages でBotから見えたDiscord実状態（直近メッセージ）を確認できる。"""

    def _reply(self, code: int, body: bytes, ctype: str = "text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_GET(self):
        try:
            if self.path == "/" or self.path.startswith("/health"):
                self._reply(200, b"OK")
                return
            if self.path.startswith("/debug/messages"):
                self._serve_debug_messages()
                return
            if self.path.startswith("/debug/whoami"):
                body = f"bot_id={getattr(client.user, 'id', '?')} name={getattr(client.user, 'name', '?')}".encode("utf-8", "replace")
                self._reply(200, body)
                return
            if self.path.startswith("/debug/news_status"):
                jst = datetime.timezone(datetime.timedelta(hours=9))
                now_jst = datetime.datetime.now(jst)
                body = (
                    f"now_jst={now_jst.strftime('%Y-%m-%d %H:%M:%S')}\n"
                    f"posted_today={getattr(client, '_ai_news_posted_date', '')}\n"
                    f"running={getattr(client, '_ai_news_running', '')}\n"
                    f"attempts_date={getattr(client, '_ai_news_attempts_date', '')}\n"
                    f"attempts={getattr(client, '_ai_news_attempts', '')}\n"
                    f"last_attempt_epoch={getattr(client, '_ai_news_last_attempt', 0):.0f}\n"
                    f"enabled={os.getenv('AI_NEWS_ENABLED', '1')}\n"
                ).encode("utf-8", "replace")
                self._reply(200, body)
                return
            self._reply(404, b"not found")
        except Exception as e:
            self._reply(500, f"health handler error: {e}".encode("utf-8", "replace"))

    def _serve_debug_messages(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        match = (q.get("q", [""])[0] or "").lower()
        try:
            limit = max(2, min(int(q.get("n", ["12"])[0]), 20))
        except Exception:
            limit = 12

        async def collect():
            lines = []
            for g in client.guilds:
                for ch in g.text_channels:
                    if match and match not in ch.name.lower() and match not in str(ch.id):
                        continue
                    try:
                        msgs = [m async for m in ch.history(limit=limit)]
                    except Exception as e:
                        lines.append(f"== #{ch.name}: ERROR {type(e).__name__}")
                        continue
                    if not msgs:
                        continue
                    lines.append(f"== {g.name} >> #{ch.name} (id={ch.id})")
                    for m in reversed(msgs):
                        content = (m.content or "")[:110].replace("\n", " / ")
                        tag = f"[BOT:{m.author.id}]" if m.author.bot else (getattr(m.author, "display_name", None) or m.author.name)
                        ext = ""
                        for e2 in m.embeds:
                            ext += " |EMB:" + (e2.title or "")[:40]
                        lines.append(f"{m.created_at.strftime('%m-%d %H:%M:%S')} {tag}{ext} {content}")
            return "\n".join(lines) or "no channel matched"

        try:
            # ヘルスサーバーは別スレッドで動くため、Discord操作はイベントループへ投げる
            fut = asyncio.run_coroutine_threadsafe(collect(), client.loop)
            body = fut.result(timeout=25).encode("utf-8", "replace")
        except Exception as e:
            body = f"debug error: {e}".encode("utf-8", "replace")
        self._reply(200, body)

def run_health_check_server():
    port = int(os.getenv("PORT", "8080"))
    server = HTTPServer(('0.0.0.0', port), _HealthHandler)
    print(f"Health check server running on port {port}...")
    server.serve_forever()

if __name__ == '__main__':
    if not TOKEN:
        print("エラー: .env に DISCORD_TOKEN が設定されていません。")
    else:
        # バックグラウンドスレッドで生存確認用サーバーを起動（Koyeb/Render等の無料サーバー用）
        threading.Thread(target=run_health_check_server, daemon=True).start()
        client.run(TOKEN)







