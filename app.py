#!/usr/bin/env python3
"""
TaskMaster - Gerenciador de Tasks com IA
Roda localmente em http://localhost:5001
"""

from flask import (Flask, render_template, jsonify, request,
                   send_from_directory, session, redirect, url_for, Response)
import sqlite3
import os
import json
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timedelta
import anthropic
from apscheduler.schedulers.background import BackgroundScheduler
import base64
import uuid
import re
import threading
import tempfile
import secrets
import hashlib
import glob
from functools import wraps
import requests as http_requests
try:
    from google.oauth2 import id_token
    from google.auth.transport import requests as google_requests
    GOOGLE_AUTH_AVAILABLE = True
except ImportError:
    GOOGLE_AUTH_AVAILABLE = False

app = Flask(__name__)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# On cloud (Render), DATA_DIR env var points to the persistent disk mount.
# Locally it defaults to ./data next to app.py.
DATA_DIR = os.environ.get('DATA_DIR', os.path.join(BASE_DIR, 'data'))
AUTH_DB_PATH = os.path.join(DATA_DIR, 'auth.db')
UPLOADS_DIR = os.path.join(DATA_DIR, 'uploads')

os.makedirs(UPLOADS_DIR, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)

# ─── Secret key ───────────────────────────────────────────────────────────────
# Prefer SECRET_KEY env var (set on Render). Fall back to file-based key locally.
if os.environ.get('SECRET_KEY'):
    app.secret_key = os.environ['SECRET_KEY']
else:
    _secret_key_path = os.path.join(DATA_DIR, '.secret_key')
    if os.path.exists(_secret_key_path):
        app.secret_key = open(_secret_key_path).read().strip()
    else:
        app.secret_key = secrets.token_hex(32)
        with open(_secret_key_path, 'w') as f:
            f.write(app.secret_key)

scheduler = BackgroundScheduler(timezone='America/Sao_Paulo')

# ─── Auth DB (usuários) ───────────────────────────────────────────────────────

def get_auth_db():
    conn = sqlite3.connect(AUTH_DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_auth_db():
    conn = get_auth_db()
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL DEFAULT '',
            picture TEXT DEFAULT '',
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            last_login TEXT DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE IF NOT EXISTS auth_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL DEFAULT ''
        );
    ''')
    conn.execute("INSERT OR IGNORE INTO auth_settings (key, value) VALUES ('google_client_id', '')")
    conn.commit()
    conn.close()

def get_auth_setting(key):
    # Allow env var override (useful for cloud deployments)
    env_map = {'google_client_id': 'GOOGLE_CLIENT_ID'}
    if key in env_map:
        env_val = os.environ.get(env_map[key], '')
        if env_val:
            return env_val
    conn = get_auth_db()
    row = conn.execute('SELECT value FROM auth_settings WHERE key=?', (key,)).fetchone()
    conn.close()
    return row['value'] if row else ''

def set_auth_setting(key, value):
    conn = get_auth_db()
    conn.execute('INSERT OR REPLACE INTO auth_settings (key, value) VALUES (?,?)', (key, value))
    conn.commit()
    conn.close()

def get_or_create_user(email, name='', picture=''):
    conn = get_auth_db()
    row = conn.execute('SELECT * FROM users WHERE email = ?', (email,)).fetchone()
    if row:
        conn.execute("UPDATE users SET last_login=datetime('now','localtime'), name=COALESCE(NULLIF(?,''),name), picture=COALESCE(NULLIF(?,''),picture) WHERE email=?",
                     (name, picture, email))
        conn.commit()
        user = dict(conn.execute('SELECT * FROM users WHERE email=?', (email,)).fetchone())
    else:
        cursor = conn.execute('INSERT INTO users (email, name, picture) VALUES (?,?,?)',
                              (email, name or email.split('@')[0], picture))
        conn.commit()
        user = dict(conn.execute('SELECT * FROM users WHERE id=?', (cursor.lastrowid,)).fetchone())
    conn.close()
    return user

# ─── Per-user DB ──────────────────────────────────────────────────────────────

_initialized_dbs = set()

def _user_db_path(email):
    h = hashlib.sha256(email.lower().encode()).hexdigest()[:16]
    return os.path.join(DATA_DIR, f'user_{h}.db')

def get_db():
    email = session.get('user_email', '__default__')
    path = _user_db_path(email)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if path not in _initialized_dbs:
        _init_user_db(conn)
        _initialized_dbs.add(path)
    return conn

def _init_user_db(conn):
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS areas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE
        );
        CREATE TABLE IF NOT EXISTS responsibles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE
        );
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            area_id INTEGER,
            deadline TEXT,
            status TEXT DEFAULT 'open',
            priority TEXT DEFAULT 'medium',
            requester_id INTEGER,
            briefing TEXT DEFAULT '',
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            updated_at TEXT DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (area_id) REFERENCES areas(id),
            FOREIGN KEY (requester_id) REFERENCES responsibles(id)
        );
        CREATE TABLE IF NOT EXISTS task_responsibles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            responsible_id INTEGER NOT NULL,
            role TEXT DEFAULT 'secondary',
            UNIQUE(task_id, responsible_id),
            FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE,
            FOREIGN KEY (responsible_id) REFERENCES responsibles(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            note_type TEXT DEFAULT 'text',
            filename TEXT,
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS email_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            to_email TEXT NOT NULL,
            to_name TEXT NOT NULL,
            subject TEXT NOT NULL,
            body TEXT NOT NULL,
            original_suggestion TEXT,
            sent_at TEXT DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS pending_reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER NOT NULL,
            suggested_subject TEXT,
            suggested_body TEXT,
            responsible_id INTEGER,
            status TEXT DEFAULT 'pending',
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
        );
    ''')

    # Migrations for existing DBs
    existing_cols = [row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()]
    if 'priority' not in existing_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN priority TEXT DEFAULT 'medium'")
    if 'requester_id' not in existing_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN requester_id INTEGER")
    if 'briefing' not in existing_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN briefing TEXT DEFAULT ''")

    defaults = [
        ('gmail_user', ''), ('gmail_password', ''), ('anthropic_key', ''),
        ('openai_key', ''), ('user_name', ''), ('user_email', ''),
        ('reminder_time', '08:00'), ('reminder_days_before', '3'),
    ]
    for key, val in defaults:
        conn.execute('INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)', (key, val))
    conn.commit()

# ─── Auth helpers ─────────────────────────────────────────────────────────────

def verify_google_token(credential):
    """Verifica o JWT do Google Identity Services e retorna user_info ou lança exceção."""
    client_id = get_auth_setting('google_client_id')
    if not client_id:
        raise ValueError("Google Client ID não configurado.")
    if GOOGLE_AUTH_AVAILABLE:
        info = id_token.verify_oauth2_token(credential, google_requests.Request(), client_id)
    else:
        # Fallback: decodifica o JWT manualmente via JWKS do Google
        import base64 as b64, json as _json
        parts = credential.split('.')
        padding = 4 - len(parts[1]) % 4
        payload = b64.urlsafe_b64decode(parts[1] + '=' * padding)
        info = _json.loads(payload)
        if info.get('aud') != client_id:
            raise ValueError("Token inválido: audience não confere.")
    if not info.get('email_verified', True):
        raise ValueError("Email Google não verificado.")
    return info

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_email' not in session:
            if request.path.startswith('/api/'):
                return jsonify({'error': 'Não autenticado', 'redirect': '/login'}), 401
            return redirect('/login')
        return f(*args, **kwargs)
    return decorated

def current_user():
    return {
        'email': session.get('user_email', ''),
        'name': session.get('user_name', ''),
    }

# ─── Helpers ──────────────────────────────────────────────────────────────────

def get_setting(key):
    conn = get_db()
    row = conn.execute('SELECT value FROM settings WHERE key = ?', (key,)).fetchone()
    conn.close()
    return row['value'] if row else ''

def get_all_settings():
    conn = get_db()
    rows = conn.execute('SELECT key, value FROM settings').fetchall()
    conn.close()
    return {r['key']: r['value'] for r in rows}

def get_task_full(task_id, conn=None):
    should_close = conn is None
    if conn is None:
        conn = get_db()

    task = conn.execute('''
        SELECT t.*, a.name as area_name,
               req.name as requester_name, req.email as requester_email
        FROM tasks t
        LEFT JOIN areas a ON t.area_id = a.id
        LEFT JOIN responsibles req ON t.requester_id = req.id
        WHERE t.id = ?
    ''', (task_id,)).fetchone()

    if not task:
        if should_close: conn.close()
        return None

    task_dict = dict(task)

    responsibles = conn.execute('''
        SELECT r.*, tr.role FROM responsibles r
        JOIN task_responsibles tr ON r.id = tr.responsible_id
        WHERE tr.task_id = ?
        ORDER BY CASE tr.role WHEN 'primary' THEN 0 ELSE 1 END
    ''', (task_id,)).fetchall()
    task_dict['responsibles'] = [dict(r) for r in responsibles]

    notes = conn.execute('SELECT * FROM notes WHERE task_id = ? ORDER BY created_at ASC', (task_id,)).fetchall()
    task_dict['notes'] = [dict(n) for n in notes]

    emails = conn.execute('SELECT * FROM email_history WHERE task_id = ? ORDER BY sent_at DESC LIMIT 10', (task_id,)).fetchall()
    task_dict['email_history'] = [dict(e) for e in emails]

    if should_close: conn.close()
    return task_dict

def build_task_context(task_data):
    ctx = f"Task: {task_data['title']}\n"
    ctx += f"Área: {task_data.get('area_name') or 'Não definida'}\n"
    ctx += f"Prioridade: {task_data.get('priority', 'medium')}\n"
    ctx += f"Status: {'Concluída' if task_data['status'] == 'done' else 'Em aberto'}\n"
    ctx += f"Criada em: {task_data.get('created_at', '')}\n"

    if task_data.get('requester_name'):
        ctx += f"Solicitante: {task_data['requester_name']} ({task_data.get('requester_email', '')})\n"

    if task_data.get('deadline'):
        try:
            deadline_dt = datetime.strptime(task_data['deadline'], '%Y-%m-%d')
            days_diff = (deadline_dt - datetime.now()).days
            if days_diff < 0:
                ctx += f"Prazo: {task_data['deadline']} ⚠️ ATRASADA há {abs(days_diff)} dias\n"
            elif days_diff == 0:
                ctx += f"Prazo: {task_data['deadline']} ⚠️ VENCE HOJE\n"
            else:
                ctx += f"Prazo: {task_data['deadline']} (em {days_diff} dias)\n"
        except Exception:
            ctx += f"Prazo: {task_data['deadline']}\n"

    if task_data.get('description'):
        ctx += f"Descrição: {task_data['description']}\n"
    if task_data.get('briefing'):
        ctx += f"\nBriefing:\n{task_data['briefing']}\n"

    responsibles = task_data.get('responsibles', [])
    primary = [r for r in responsibles if r['role'] == 'primary']
    secondary = [r for r in responsibles if r['role'] == 'secondary']
    if primary:
        ctx += f"Responsável principal: {primary[0]['name']} ({primary[0]['email']})\n"
    if secondary:
        ctx += "Responsáveis secundários: " + ', '.join(f"{r['name']} ({r['email']})" for r in secondary) + "\n"

    notes = task_data.get('notes', [])
    if notes:
        ctx += "\nAnotações:\n"
        for note in notes:
            if note['note_type'] == 'text':
                ctx += f"  - {note['content']}\n"
            elif note['note_type'] == 'link':
                ctx += f"  - Link: {note['content']}\n"
            elif note['note_type'] == 'image':
                ctx += f"  - [Imagem: {note.get('filename', '')}]\n"

    email_history = task_data.get('email_history', [])
    if email_history:
        ctx += "\nHistórico de emails:\n"
        for i, email in enumerate(reversed(email_history[:3])):
            ctx += f"\n--- Email {i+1} ({email['sent_at']}) ---\n"
            ctx += f"Para: {email['to_name']} ({email['to_email']})\n"
            ctx += f"Assunto: {email['subject']}\n"
            body_preview = email['body'][:600] + '...' if len(email['body']) > 600 else email['body']
            ctx += f"Corpo:\n{body_preview}\n"

    return ctx

def get_style_hints(conn):
    rows = conn.execute('''
        SELECT original_suggestion, body FROM email_history
        WHERE original_suggestion IS NOT NULL AND original_suggestion != '' AND original_suggestion != body
        ORDER BY sent_at DESC LIMIT 5
    ''').fetchall()
    if not rows:
        return ""
    shorter = sum(1 for r in rows if len(r['body'] or '') < len(r['original_suggestion'] or '') * 0.85)
    longer = sum(1 for r in rows if len(r['body'] or '') > len(r['original_suggestion'] or '') * 1.15)
    hint = "\nDicas de estilo baseadas em edições anteriores:\n"
    if shorter > longer:
        hint += "- O usuário prefere emails curtos e diretos\n"
    elif longer > shorter:
        hint += "- O usuário prefere emails com mais contexto\n"
    hint += "- Mantenha tom profissional em português brasileiro\n"
    return hint

# ─── IA ───────────────────────────────────────────────────────────────────────

def ai_suggest_email(task_data, responsible):
    api_key = get_setting('anthropic_key')
    if not api_key:
        raise ValueError("Chave Anthropic não configurada em Configurações.")
    client = anthropic.Anthropic(api_key=api_key)
    user_name = get_setting('user_name') or session.get('user_name', 'Equipe')
    conn = get_db()
    style_hints = get_style_hints(conn)
    conn.close()
    task_context = build_task_context(task_data)

    prompt = f"""Você é um assistente que redige emails profissionais em português brasileiro para cobrar status de tasks.

Contexto da task:
{task_context}

Email para: {responsible['name']} ({responsible['email']})
Remetente: {user_name}
{style_hints}

Instruções:
- Email profissional, cordial mas direto
- Se atrasada, mencione com tato
- Não repita emails anteriores
- Finalize com assinatura do remetente ({user_name})
- NÃO use placeholders — use os dados reais

Responda APENAS com JSON:
{{"subject": "...", "body": "..."}}"""

    message = client.messages.create(
        model="claude-opus-4-6", max_tokens=1500,
        messages=[{"role": "user", "content": prompt}]
    )
    content = message.content[0].text.strip()
    m = re.search(r'\{[\s\S]*\}', content)
    if m:
        return json.loads(m.group())
    return {"subject": "Atualização de status da task", "body": content}

def ai_generate_report(tasks_data, task_id=None):
    api_key = get_setting('anthropic_key')
    if not api_key:
        raise ValueError("Chave Anthropic não configurada em Configurações.")
    client = anthropic.Anthropic(api_key=api_key)
    today = datetime.now().date()

    if task_id:
        task = next((t for t in tasks_data if t['id'] == task_id), None)
        if not task:
            raise ValueError("Task não encontrada")
        context = f"Relatório da Task:\n\n{build_task_context(task)}"
    else:
        open_tasks = [t for t in tasks_data if t['status'] == 'open']
        done_tasks = [t for t in tasks_data if t['status'] == 'done']
        overdue = [t for t in open_tasks if t.get('deadline') and datetime.strptime(t['deadline'], '%Y-%m-%d').date() < today]
        context = f"Relatório Geral — Total: {len(tasks_data)} | Abertas: {len(open_tasks)} | Concluídas: {len(done_tasks)} | Atrasadas: {len(overdue)}\nData: {today.strftime('%d/%m/%Y')}\n\n"
        for task in tasks_data:
            context += f"\n{'='*50}\n{build_task_context(task)}\n"

    prompt = f"""Analise os dados e gere um relatório executivo em português brasileiro.

{context}

Seções obrigatórias:
## 1. Resumo Executivo
## 2. Análise de Prazos
## 3. Estatísticas de Execução
## 4. Possíveis Causas de Atraso/Adiantamento
## 5. Insights e Observações
## 6. Sugestões de Melhoria
## 7. Conclusão

Use markdown. Seja específico e baseie-se nos dados."""

    message = client.messages.create(
        model="claude-opus-4-6", max_tokens=3000,
        messages=[{"role": "user", "content": prompt}]
    )
    return message.content[0].text

def ai_organize_briefing(raw_text, task_title):
    api_key = get_setting('anthropic_key')
    if not api_key:
        return raw_text
    client = anthropic.Anthropic(api_key=api_key)
    prompt = f"""Organize a transcrição abaixo como um briefing estruturado em português brasileiro.

Task: {task_title}

Transcrição:
{raw_text}

Use seções relevantes (Objetivo, Contexto, Requisitos, Prazo, etc.). Remova vícios de linguagem. Use markdown."""

    message = client.messages.create(
        model="claude-opus-4-6", max_tokens=2000,
        messages=[{"role": "user", "content": prompt}]
    )
    return message.content[0].text

def transcribe_audio(audio_path):
    openai_key = get_setting('openai_key')
    if not openai_key:
        raise ValueError("Chave OpenAI não configurada em Configurações.")
    try:
        import openai
        client = openai.OpenAI(api_key=openai_key)
        with open(audio_path, 'rb') as f:
            transcript = client.audio.transcriptions.create(model="whisper-1", file=f, language="pt")
        return transcript.text
    except ImportError:
        raise ValueError("Biblioteca 'openai' não instalada. Execute: pip install openai")

# ─── Email ────────────────────────────────────────────────────────────────────

def send_gmail(to_email, to_name, subject, body, task_id=None, original_suggestion=None):
    gmail_user = get_setting('gmail_user')
    gmail_pass = get_setting('gmail_password')
    user_name = get_setting('user_name') or session.get('user_name', gmail_user)
    if not gmail_user or not gmail_pass:
        raise ValueError("Credenciais do Gmail não configuradas em Configurações.")

    msg = MIMEMultipart('alternative')
    msg['From'] = f"{user_name} <{gmail_user}>"
    msg['To'] = f"{to_name} <{to_email}>"
    msg['Subject'] = subject
    msg.attach(MIMEText(body, 'plain', 'utf-8'))

    with smtplib.SMTP_SSL('smtp.gmail.com', 465) as server:
        server.login(gmail_user, gmail_pass)
        server.send_message(msg)

    if task_id:
        conn = get_db()
        conn.execute('INSERT INTO email_history (task_id, to_email, to_name, subject, body, original_suggestion) VALUES (?,?,?,?,?,?)',
                     (task_id, to_email, to_name, subject, body, original_suggestion))
        conn.commit()
        conn.close()

# ─── Scheduler ────────────────────────────────────────────────────────────────

def check_and_create_reminders():
    """Processa lembretes para todos os usuários com DBs existentes."""
    db_files = glob.glob(os.path.join(DATA_DIR, 'user_*.db'))
    for db_path in db_files:
        try:
            _process_reminders_for_db(db_path)
        except Exception as e:
            print(f"Erro nos lembretes ({db_path}): {e}")

def _process_reminders_for_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")

    settings = {r['key']: r['value'] for r in conn.execute('SELECT key, value FROM settings').fetchall()}
    days_before = int(settings.get('reminder_days_before', 3))
    today = datetime.now().date()
    threshold = (today + timedelta(days=days_before)).isoformat()

    tasks = conn.execute('''
        SELECT t.id FROM tasks t
        WHERE t.status = 'open' AND t.deadline IS NOT NULL AND date(t.deadline) <= ?
          AND NOT EXISTS (
            SELECT 1 FROM pending_reminders pr
            WHERE pr.task_id = t.id AND pr.status = 'pending'
              AND date(pr.created_at) = date('now', 'localtime')
          )
    ''', (threshold,)).fetchall()

    for task_row in tasks:
        task_data = _get_task_full_from_conn(task_row['id'], conn)
        if not task_data or not task_data.get('responsibles'):
            continue
        primary = next((r for r in task_data['responsibles'] if r['role'] == 'primary'),
                       task_data['responsibles'][0] if task_data['responsibles'] else None)
        if not primary:
            continue
        try:
            api_key = settings.get('anthropic_key', '')
            if api_key:
                from anthropic import Anthropic
                client_ai = Anthropic(api_key=api_key)
                user_name = settings.get('user_name', 'Equipe')
                ctx = build_task_context(task_data)
                prompt = f"Redija email profissional de cobrança em português.\n\n{ctx}\n\nPara: {primary['name']}\nRemetente: {user_name}\n\nResponda APENAS com JSON: {{\"subject\": \"...\", \"body\": \"...\"}}"
                msg = client_ai.messages.create(model="claude-opus-4-6", max_tokens=1000, messages=[{"role": "user", "content": prompt}])
                content = msg.content[0].text.strip()
                m = re.search(r'\{[\s\S]*\}', content)
                suggestion = json.loads(m.group()) if m else {"subject": "", "body": content}
                conn.execute('INSERT INTO pending_reminders (task_id, suggested_subject, suggested_body, responsible_id) VALUES (?,?,?,?)',
                             (task_row['id'], suggestion['subject'], suggestion['body'], primary['id']))
            else:
                conn.execute('INSERT INTO pending_reminders (task_id, responsible_id) VALUES (?,?)',
                             (task_row['id'], primary['id']))
        except Exception as e:
            print(f"Erro gerando lembrete task {task_row['id']}: {e}")
            try:
                conn.execute('INSERT INTO pending_reminders (task_id, responsible_id) VALUES (?,?)',
                             (task_row['id'], primary['id']))
            except Exception:
                pass
    conn.commit()
    conn.close()
    if tasks:
        print(f"[{datetime.now().strftime('%d/%m/%Y %H:%M')}] {len(tasks)} lembretes em {os.path.basename(db_path)}")

def _get_task_full_from_conn(task_id, conn):
    task = conn.execute('''
        SELECT t.*, a.name as area_name, req.name as requester_name, req.email as requester_email
        FROM tasks t LEFT JOIN areas a ON t.area_id = a.id
        LEFT JOIN responsibles req ON t.requester_id = req.id
        WHERE t.id = ?
    ''', (task_id,)).fetchone()
    if not task:
        return None
    d = dict(task)
    d['responsibles'] = [dict(r) for r in conn.execute('''
        SELECT r.*, tr.role FROM responsibles r
        JOIN task_responsibles tr ON r.id = tr.responsible_id
        WHERE tr.task_id = ? ORDER BY CASE tr.role WHEN 'primary' THEN 0 ELSE 1 END
    ''', (task_id,)).fetchall()]
    d['notes'] = [dict(n) for n in conn.execute('SELECT * FROM notes WHERE task_id = ? ORDER BY created_at', (task_id,)).fetchall()]
    d['email_history'] = [dict(e) for e in conn.execute('SELECT * FROM email_history WHERE task_id = ? ORDER BY sent_at DESC LIMIT 5', (task_id,)).fetchall()]
    return d

def reschedule_reminders(time_str):
    try:
        hour, minute = map(int, time_str.split(':'))
        scheduler.add_job(check_and_create_reminders, 'cron', hour=hour, minute=minute,
                          id='daily_reminder', replace_existing=True)
        print(f"Lembretes agendados para {time_str}")
    except Exception as e:
        print(f"Erro ao agendar lembretes: {e}")

# ─── Rotas: Auth ──────────────────────────────────────────────────────────────

@app.route('/login', methods=['GET'])
def login_page():
    if 'user_email' in session:
        return redirect('/')
    client_id = get_auth_setting('google_client_id')
    return render_template('login.html', google_client_id=client_id)

@app.route('/api/google-login', methods=['POST'])
def google_login():
    data = request.json or {}
    credential = data.get('credential', '')
    if not credential:
        return jsonify({'error': 'Token ausente.'}), 400
    try:
        info = verify_google_token(credential)
        email = info['email']
        name = info.get('name', email.split('@')[0])
        picture = info.get('picture', '')
        user = get_or_create_user(email, name, picture)
        session['user_email'] = email
        session['user_name'] = user['name']
        session['user_picture'] = picture
        session.permanent = True
        # Pre-popula gmail_user nas configurações do usuário
        conn = get_db()
        conn.execute('INSERT OR IGNORE INTO settings (key, value) VALUES (?,?)', ('gmail_user', email))
        if not conn.execute("SELECT value FROM settings WHERE key='user_name'").fetchone()['value']:
            conn.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)', ('user_name', name))
        if not conn.execute("SELECT value FROM settings WHERE key='user_email'").fetchone()['value']:
            conn.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)', ('user_email', email))
        conn.commit()
        conn.close()
        return jsonify({'ok': True, 'name': name, 'email': email})
    except Exception as e:
        return jsonify({'error': f'Falha na autenticação: {str(e)}'}), 401

@app.route('/api/setup-google', methods=['POST'])
def setup_google():
    data = request.json or {}
    client_id = (data.get('client_id') or '').strip()
    if not client_id:
        return jsonify({'error': 'Informe o Client ID.'}), 400
    set_auth_setting('google_client_id', client_id)
    return jsonify({'ok': True})

@app.route('/logout')
def logout():
    session.clear()
    return redirect('/login')

@app.route('/api/me')
@login_required
def api_me():
    conn = get_auth_db()
    user = conn.execute('SELECT * FROM users WHERE email=?', (session['user_email'],)).fetchone()
    conn.close()
    task_count = 0
    open_count = 0
    try:
        conn = get_db()
        task_count = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        open_count = conn.execute("SELECT COUNT(*) FROM tasks WHERE status='open'").fetchone()[0]
        conn.close()
    except Exception:
        pass
    return jsonify({
        'email': session['user_email'],
        'name': session['user_name'],
        'picture': session.get('user_picture', ''),
        'created_at': user['created_at'] if user else '',
        'last_login': user['last_login'] if user else '',
        'task_count': task_count,
        'tasks_open': open_count,
    })

# ─── Rotas: Estático ─────────────────────────────────────────────────────────

@app.route('/')
@login_required
def index():
    return render_template('index.html')

@app.route('/static/uploads/<filename>')
@login_required
def uploaded_file(filename):
    return send_from_directory(UPLOADS_DIR, filename)

# ─── Rotas: Tasks ────────────────────────────────────────────────────────────

@app.route('/api/tasks', methods=['GET'])
@login_required
def get_tasks():
    status_filter = request.args.get('status', 'all')
    search = request.args.get('q', '').strip()
    priority_filter = request.args.get('priority', '')
    area_filter = request.args.get('area_id', '')
    responsible_filter = request.args.get('responsible_id', '')

    conn = get_db()
    where_clauses = []
    params = []
    today = datetime.now().date().isoformat()

    if status_filter == 'open':
        where_clauses.append("t.status = 'open'")
    elif status_filter == 'done':
        where_clauses.append("t.status = 'done'")
    elif status_filter == 'overdue':
        where_clauses.append("t.status = 'open'")
        where_clauses.append(f"t.deadline < '{today}'")
    if priority_filter:
        where_clauses.append("t.priority = ?"); params.append(priority_filter)
    if area_filter:
        where_clauses.append("t.area_id = ?"); params.append(int(area_filter))
    if responsible_filter:
        where_clauses.append("EXISTS (SELECT 1 FROM task_responsibles tr2 WHERE tr2.task_id = t.id AND tr2.responsible_id = ?)"); params.append(int(responsible_filter))
    if search:
        where_clauses.append("(t.title LIKE ? OR a.name LIKE ? OR t.description LIKE ?)")
        params += [f'%{search}%', f'%{search}%', f'%{search}%']

    where_sql = ('WHERE ' + ' AND '.join(where_clauses)) if where_clauses else ''
    prio_order = "CASE t.priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 WHEN 'low' THEN 2 ELSE 1 END"

    tasks = conn.execute(f'''
        SELECT t.*, a.name as area_name, req.name as requester_name,
            (SELECT COUNT(*) FROM task_responsibles WHERE task_id = t.id) as responsible_count
        FROM tasks t LEFT JOIN areas a ON t.area_id = a.id
        LEFT JOIN responsibles req ON t.requester_id = req.id
        {where_sql}
        ORDER BY CASE t.status WHEN 'open' THEN 0 ELSE 1 END, {prio_order},
                 CASE WHEN t.deadline IS NULL THEN 1 ELSE 0 END, t.deadline ASC, t.created_at DESC
    ''', params).fetchall()

    result = []
    today_date = datetime.now().date()
    for task in tasks:
        t = dict(task)
        if t.get('deadline'):
            try:
                t['days_until_deadline'] = (datetime.strptime(t['deadline'], '%Y-%m-%d').date() - today_date).days
            except Exception:
                pass
        primary = conn.execute('''
            SELECT r.name FROM responsibles r JOIN task_responsibles tr ON r.id = tr.responsible_id
            WHERE tr.task_id = ? AND tr.role = 'primary' LIMIT 1
        ''', (t['id'],)).fetchone()
        t['primary_responsible'] = primary['name'] if primary else None
        pending = conn.execute("SELECT COUNT(*) as cnt FROM pending_reminders WHERE task_id = ? AND status = 'pending'", (t['id'],)).fetchone()
        t['pending_reminders'] = pending['cnt'] if pending else 0
        result.append(t)

    conn.close()
    return jsonify(result)

@app.route('/api/tasks', methods=['POST'])
@login_required
def create_task():
    data = request.json
    conn = get_db()
    cursor = conn.execute('''
        INSERT INTO tasks (title, description, area_id, deadline, priority, requester_id, briefing)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    ''', (data['title'], data.get('description',''), data.get('area_id'), data.get('deadline') or None,
          data.get('priority','medium'), data.get('requester_id') or None, data.get('briefing','')))
    task_id = cursor.lastrowid
    for resp in data.get('responsibles', []):
        conn.execute('INSERT OR IGNORE INTO task_responsibles (task_id, responsible_id, role) VALUES (?,?,?)',
                     (task_id, resp['id'], resp.get('role','secondary')))
    conn.commit()
    task = get_task_full(task_id, conn)
    conn.close()
    return jsonify(task), 201

@app.route('/api/tasks/<int:task_id>', methods=['GET'])
@login_required
def get_task(task_id):
    task = get_task_full(task_id)
    if not task:
        return jsonify({'error': 'Task não encontrada'}), 404
    return jsonify(task)

@app.route('/api/tasks/<int:task_id>', methods=['PUT'])
@login_required
def update_task(task_id):
    data = request.json
    conn = get_db()
    conn.execute('''
        UPDATE tasks SET title=?, description=?, area_id=?, deadline=?, priority=?, requester_id=?, briefing=?,
        updated_at=datetime('now','localtime') WHERE id=?
    ''', (data['title'], data.get('description',''), data.get('area_id'), data.get('deadline') or None,
          data.get('priority','medium'), data.get('requester_id') or None, data.get('briefing',''), task_id))
    if 'responsibles' in data:
        conn.execute('DELETE FROM task_responsibles WHERE task_id = ?', (task_id,))
        for resp in data['responsibles']:
            conn.execute('INSERT OR IGNORE INTO task_responsibles (task_id, responsible_id, role) VALUES (?,?,?)',
                         (task_id, resp['id'], resp.get('role','secondary')))
    conn.commit()
    task = get_task_full(task_id, conn)
    conn.close()
    return jsonify(task)

@app.route('/api/tasks/<int:task_id>', methods=['DELETE'])
@login_required
def delete_task(task_id):
    conn = get_db()
    conn.execute('DELETE FROM tasks WHERE id = ?', (task_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})

@app.route('/api/tasks/<int:task_id>/status', methods=['PUT'])
@login_required
def update_task_status(task_id):
    data = request.json
    status = data.get('status', 'open')
    conn = get_db()
    conn.execute("UPDATE tasks SET status=?, updated_at=datetime('now','localtime') WHERE id=?", (status, task_id))
    conn.commit()
    conn.close()
    return jsonify({'success': True, 'status': status})

# ─── Rotas: Áreas ────────────────────────────────────────────────────────────

@app.route('/api/areas', methods=['GET'])
@login_required
def get_areas():
    conn = get_db()
    areas = conn.execute('SELECT * FROM areas ORDER BY name').fetchall()
    conn.close()
    return jsonify([dict(a) for a in areas])

@app.route('/api/areas', methods=['POST'])
@login_required
def create_area():
    data = request.json
    conn = get_db()
    try:
        cursor = conn.execute('INSERT INTO areas (name) VALUES (?)', (data['name'].strip(),))
        area_id = cursor.lastrowid
        conn.commit()
        conn.close()
        return jsonify({'id': area_id, 'name': data['name'].strip()}), 201
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({'error': 'Área já existe'}), 400

@app.route('/api/areas/<int:area_id>', methods=['DELETE'])
@login_required
def delete_area(area_id):
    conn = get_db()
    conn.execute('DELETE FROM areas WHERE id = ?', (area_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})

# ─── Rotas: Responsáveis ─────────────────────────────────────────────────────

@app.route('/api/responsibles', methods=['GET'])
@login_required
def get_responsibles():
    conn = get_db()
    rows = conn.execute('SELECT * FROM responsibles ORDER BY name').fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

@app.route('/api/responsibles', methods=['POST'])
@login_required
def create_responsible():
    data = request.json
    conn = get_db()
    try:
        cursor = conn.execute('INSERT INTO responsibles (name, email) VALUES (?,?)',
                              (data['name'].strip(), data['email'].strip().lower()))
        rid = cursor.lastrowid
        conn.commit()
        conn.close()
        return jsonify({'id': rid, 'name': data['name'].strip(), 'email': data['email'].strip().lower()}), 201
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({'error': 'Email já cadastrado'}), 400

@app.route('/api/responsibles/<int:rid>', methods=['PUT'])
@login_required
def update_responsible(rid):
    data = request.json
    conn = get_db()
    try:
        conn.execute('UPDATE responsibles SET name=?, email=? WHERE id=?',
                     (data['name'].strip(), data['email'].strip().lower(), rid))
        conn.commit()
        conn.close()
        return jsonify({'success': True})
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({'error': 'Email já cadastrado'}), 400

@app.route('/api/responsibles/<int:rid>', methods=['DELETE'])
@login_required
def delete_responsible(rid):
    conn = get_db()
    conn.execute('DELETE FROM responsibles WHERE id = ?', (rid,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})

# ─── Rotas: Notas ────────────────────────────────────────────────────────────

@app.route('/api/tasks/<int:task_id>/notes', methods=['POST'])
@login_required
def add_note(task_id):
    data = request.json
    note_type = data.get('type', 'text')
    content = data.get('content', '')
    filename = None

    if note_type == 'image' and data.get('data'):
        raw = data['data']
        img_data = raw.split(',')[1] if ',' in raw else raw
        ext = data.get('ext', 'png')
        filename = f"{uuid.uuid4().hex}.{ext}"
        filepath = os.path.join(UPLOADS_DIR, filename)
        with open(filepath, 'wb') as f:
            f.write(base64.b64decode(img_data))
        content = filename

    conn = get_db()
    cursor = conn.execute('INSERT INTO notes (task_id, content, note_type, filename) VALUES (?,?,?,?)',
                          (task_id, content, note_type, filename))
    note_id = cursor.lastrowid
    conn.commit()
    note = conn.execute('SELECT * FROM notes WHERE id = ?', (note_id,)).fetchone()
    conn.close()
    return jsonify(dict(note)), 201

@app.route('/api/notes/<int:note_id>', methods=['DELETE'])
@login_required
def delete_note(note_id):
    conn = get_db()
    note = conn.execute('SELECT * FROM notes WHERE id = ?', (note_id,)).fetchone()
    if note and note['note_type'] == 'image' and note['filename']:
        filepath = os.path.join(UPLOADS_DIR, note['filename'])
        if os.path.exists(filepath):
            try:
                os.remove(filepath)
            except Exception:
                pass
    conn.execute('DELETE FROM notes WHERE id = ?', (note_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})

# ─── Rotas: Briefing ─────────────────────────────────────────────────────────

@app.route('/api/tasks/<int:task_id>/transcribe-briefing', methods=['POST'])
@login_required
def transcribe_briefing(task_id):
    task = get_task_full(task_id)
    if not task:
        return jsonify({'error': 'Task não encontrada'}), 404
    data = request.json or {}
    audio_data = data.get('audio')
    audio_ext = data.get('ext', 'mp3')
    if not audio_data:
        return jsonify({'error': 'Nenhum áudio enviado'}), 400
    try:
        raw = audio_data.split(',')[1] if ',' in audio_data else audio_data
        audio_bytes = base64.b64decode(raw)
        with tempfile.NamedTemporaryFile(suffix=f'.{audio_ext}', delete=False) as tmp:
            tmp.write(audio_bytes)
            tmp_path = tmp.name
        try:
            transcript = transcribe_audio(tmp_path)
            briefing = ai_organize_briefing(transcript, task['title'])
            conn = get_db()
            conn.execute("UPDATE tasks SET briefing=?, updated_at=datetime('now','localtime') WHERE id=?", (briefing, task_id))
            conn.commit()
            conn.close()
            return jsonify({'briefing': briefing, 'transcript': transcript})
        finally:
            os.unlink(tmp_path)
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/tasks/<int:task_id>/briefing', methods=['PUT'])
@login_required
def update_briefing(task_id):
    data = request.json
    conn = get_db()
    conn.execute("UPDATE tasks SET briefing=?, updated_at=datetime('now','localtime') WHERE id=?",
                 (data.get('briefing',''), task_id))
    conn.commit()
    conn.close()
    return jsonify({'success': True})

# ─── Rotas: Email ─────────────────────────────────────────────────────────────

@app.route('/api/tasks/<int:task_id>/suggest-email', methods=['POST'])
@login_required
def suggest_email(task_id):
    data = request.json or {}
    task_data = get_task_full(task_id)
    if not task_data:
        return jsonify({'error': 'Task não encontrada'}), 404
    responsible_id = data.get('responsible_id')
    if responsible_id:
        responsible = next((r for r in task_data['responsibles'] if r['id'] == int(responsible_id)), None)
    else:
        responsible = next((r for r in task_data['responsibles'] if r['role'] == 'primary'), None)
        if not responsible and task_data['responsibles']:
            responsible = task_data['responsibles'][0]
    if not responsible:
        return jsonify({'error': 'Nenhum responsável definido'}), 400
    try:
        suggestion = ai_suggest_email(task_data, responsible)
        return jsonify({**suggestion, 'responsible': responsible})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/tasks/<int:task_id>/send-email', methods=['POST'])
@login_required
def send_email_route(task_id):
    data = request.json
    try:
        send_gmail(data['to_email'], data['to_name'], data['subject'], data['body'],
                   task_id=task_id, original_suggestion=data.get('original_suggestion'))
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/tasks/<int:task_id>/email-history', methods=['GET'])
@login_required
def get_email_history(task_id):
    conn = get_db()
    emails = conn.execute('SELECT * FROM email_history WHERE task_id = ? ORDER BY sent_at DESC', (task_id,)).fetchall()
    conn.close()
    return jsonify([dict(e) for e in emails])

# ─── Rotas: Lembretes ────────────────────────────────────────────────────────

@app.route('/api/pending-reminders', methods=['GET'])
@login_required
def get_pending_reminders():
    conn = get_db()
    reminders = conn.execute('''
        SELECT pr.*, t.title as task_title, t.deadline, t.status as task_status,
               a.name as area_name, r.name as responsible_name, r.email as responsible_email
        FROM pending_reminders pr JOIN tasks t ON pr.task_id = t.id
        LEFT JOIN areas a ON t.area_id = a.id LEFT JOIN responsibles r ON pr.responsible_id = r.id
        WHERE pr.status = 'pending' ORDER BY t.deadline ASC, pr.created_at DESC
    ''').fetchall()
    conn.close()
    return jsonify([dict(r) for r in reminders])

@app.route('/api/pending-reminders/count', methods=['GET'])
@login_required
def count_pending_reminders():
    conn = get_db()
    row = conn.execute("SELECT COUNT(*) as cnt FROM pending_reminders WHERE status = 'pending'").fetchone()
    conn.close()
    return jsonify({'count': row['cnt'] if row else 0})

@app.route('/api/pending-reminders/<int:reminder_id>', methods=['PUT'])
@login_required
def update_reminder(reminder_id):
    data = request.json
    conn = get_db()
    conn.execute('UPDATE pending_reminders SET status=? WHERE id=?', (data['status'], reminder_id))
    conn.commit()
    conn.close()
    return jsonify({'success': True})

@app.route('/api/pending-reminders/<int:reminder_id>', methods=['DELETE'])
@login_required
def delete_reminder(reminder_id):
    conn = get_db()
    conn.execute('DELETE FROM pending_reminders WHERE id = ?', (reminder_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})

@app.route('/api/trigger-reminders', methods=['POST'])
@login_required
def trigger_reminders():
    t = threading.Thread(target=check_and_create_reminders, daemon=True)
    t.start()
    return jsonify({'success': True})

# ─── Rotas: Relatório ────────────────────────────────────────────────────────

@app.route('/api/report', methods=['GET'])
@login_required
def generate_report():
    task_id = request.args.get('task_id')
    conn = get_db()
    task_ids = conn.execute('SELECT id FROM tasks').fetchall()
    conn.close()
    all_tasks = [get_task_full(t['id']) for t in task_ids]
    all_tasks = [t for t in all_tasks if t]
    if not all_tasks:
        return jsonify({'error': 'Nenhuma task encontrada'}), 404
    try:
        report = ai_generate_report(all_tasks, int(task_id) if task_id else None)
        return jsonify({'report': report})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/report/print', methods=['GET'])
@login_required
def print_report():
    task_id = request.args.get('task_id')
    conn = get_db()
    task_ids = conn.execute('SELECT id FROM tasks').fetchall()
    conn.close()
    all_tasks = [get_task_full(t['id']) for t in task_ids]
    all_tasks = [t for t in all_tasks if t]
    if not all_tasks:
        return "Nenhuma task encontrada", 404
    try:
        report_md = ai_generate_report(all_tasks, int(task_id) if task_id else None)
        today = datetime.now().strftime('%d/%m/%Y %H:%M')
        user_name = session.get('user_name', '')
        title = "Relatório TaskMaster"
        if task_id:
            task = next((t for t in all_tasks if t['id'] == int(task_id)), None)
            if task:
                title = f"Relatório — {task['title']}"
        html = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="UTF-8"><title>{title}</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/marked/9.1.6/marked.min.js"></script>
<style>body{{font-family:Georgia,serif;max-width:860px;margin:40px auto;padding:0 20px;color:#1a1a1a;line-height:1.7}}h1{{font-size:28px;border-bottom:2px solid #2563eb;padding-bottom:10px}}h2{{font-size:20px;color:#2563eb;margin-top:32px}}.meta{{color:#666;font-size:13px;margin-bottom:32px}}@media print{{.no-print{{display:none}}}}</style>
</head>
<body>
<div class="no-print" style="margin-bottom:20px">
  <button onclick="window.print()" style="padding:8px 18px;background:#2563eb;color:white;border:none;border-radius:6px;cursor:pointer;font-size:14px">Imprimir / Salvar PDF</button>
</div>
<h1>{title}</h1>
<p class="meta">Gerado em {today} por {user_name}</p>
<div id="content"></div>
<script>document.getElementById('content').innerHTML=marked.parse({json.dumps(report_md)});</script>
</body></html>"""
        return Response(html, mimetype='text/html')
    except Exception as e:
        return str(e), 500

# ─── Rotas: Configurações ────────────────────────────────────────────────────

@app.route('/api/settings', methods=['GET'])
@login_required
def get_settings():
    settings = get_all_settings()
    pwd = settings.get('gmail_password', '')
    if pwd:
        settings['gmail_password_masked'] = '••••' + pwd[-2:]
        settings['gmail_password'] = ''
    openai_key = settings.get('openai_key', '')
    if openai_key:
        settings['openai_key_masked'] = '••••' + openai_key[-4:]
        settings['openai_key'] = ''
    return jsonify(settings)

@app.route('/api/settings', methods=['PUT'])
@login_required
def update_settings():
    data = request.json
    conn = get_db()
    for key, value in data.items():
        if key in ('gmail_password_masked', 'openai_key_masked'):
            continue
        if key == 'gmail_password' and not value:
            continue
        if key == 'openai_key' and not value:
            continue
        conn.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)', (key, str(value)))
    conn.commit()
    conn.close()
    if 'reminder_time' in data and data['reminder_time']:
        reschedule_reminders(data['reminder_time'])
    return jsonify({'success': True})

@app.route('/api/status', methods=['GET'])
@login_required
def api_status():
    conn = get_db()
    task_count = conn.execute("SELECT COUNT(*) as c FROM tasks").fetchone()['c']
    open_count = conn.execute("SELECT COUNT(*) as c FROM tasks WHERE status='open'").fetchone()['c']
    pending_rem = conn.execute("SELECT COUNT(*) as c FROM pending_reminders WHERE status='pending'").fetchone()['c']
    conn.close()
    return jsonify({'ok': True, 'tasks_total': task_count, 'tasks_open': open_count,
                    'pending_reminders': pending_rem, 'scheduler_running': scheduler.running})

# ─── Main ─────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    print("Iniciando TaskMaster...")
    init_auth_db()

    # Init scheduler with default reminder time (updated per user on login)
    reschedule_reminders('08:00')
    scheduler.start()

    print("TaskMaster rodando em http://localhost:5001")
    print("Pressione Ctrl+C para encerrar.\n")
    port = int(os.environ.get('PORT', 5001))
    host = os.environ.get('HOST', '127.0.0.1')
    app.run(debug=False, port=port, host=host, use_reloader=False)
