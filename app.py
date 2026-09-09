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
import glob
import requests as http_requests

app = Flask(__name__)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get('DATA_DIR', os.path.join(BASE_DIR, 'data'))
UPLOADS_DIR = os.path.join(DATA_DIR, 'uploads')
DB_PATH = os.path.join(DATA_DIR, 'taskmaster.db')

os.makedirs(UPLOADS_DIR, exist_ok=True)
os.makedirs(DATA_DIR, exist_ok=True)

app.secret_key = secrets.token_hex(32)

scheduler = BackgroundScheduler(timezone='America/Sao_Paulo')

# ─── DB ───────────────────────────────────────────────────────────────────────

_db_initialized = False

def get_db():
    global _db_initialized
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if not _db_initialized:
        _init_db(conn)
        _db_initialized = True
    return conn

def _init_db(conn):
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
        ('google_client_id', ''), ('google_client_secret', ''), ('google_calendar_token', ''),
    ]
    for key, val in defaults:
        conn.execute('INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)', (key, val))
    conn.commit()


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

def _anthropic_call(client, **kwargs):
    """Chama client.messages.create com retry automático em rate limit (429)."""
    import time as _t
    delays = [10, 30, 60]
    last_err = None
    for attempt, delay in enumerate(delays + [None]):
        try:
            return client.messages.create(**kwargs)
        except Exception as e:
            err_str = str(e)
            is_rate_limit = '429' in err_str or 'rate_limit' in err_str or 'overloaded' in err_str
            if is_rate_limit and delay is not None:
                print(f"[Anthropic] Rate limit — aguardando {delay}s (tentativa {attempt+1})")
                _t.sleep(delay)
                last_err = e
                continue
            raise
    raise last_err

def ai_suggest_email(task_data, responsible):
    api_key = get_setting('anthropic_key')
    if not api_key:
        raise ValueError("Chave Anthropic não configurada em Configurações.")
    client = anthropic.Anthropic(api_key=api_key)
    user_name = get_setting('user_name') or 'Equipe'
    conn = get_db()
    style_hints = get_style_hints(conn)
    conn.close()
    task_context = build_task_context(task_data)

    user_msg = f"""Contexto da task:
{task_context}
Email para: {responsible['name']} ({responsible['email']})
Remetente: {user_name}
{style_hints}
Responda APENAS com JSON: {{"subject": "...", "body": "..."}}"""

    message = _anthropic_call(client,
        model="claude-haiku-4-5", max_tokens=400,
        system=[{
            "type": "text",
            "text": (
                "Você é um assistente que redige emails profissionais em português brasileiro "
                "para cobrar status de tasks. Instruções: email profissional, cordial mas direto; "
                "se atrasada, mencione com tato; não repita emails anteriores; "
                "finalize com assinatura do remetente; NÃO use placeholders — use os dados reais."
            ),
            "cache_control": {"type": "ephemeral"}
        }],
        messages=[{"role": "user", "content": user_msg}]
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

    user_msg = f"""{context}

Seções obrigatórias:
## 1. Resumo Executivo
## 2. Análise de Prazos
## 3. Estatísticas de Execução
## 4. Possíveis Causas de Atraso/Adiantamento
## 5. Insights e Observações
## 6. Sugestões de Melhoria
## 7. Conclusão

Use markdown. Seja específico e baseie-se nos dados."""

    message = _anthropic_call(client,
        model="claude-sonnet-4-6", max_tokens=2000,
        output_config={"effort": "medium"},
        system=[{
            "type": "text",
            "text": (
                "Você é um analista de gestão de projetos especialista em relatórios executivos "
                "em português brasileiro. Analise os dados fornecidos e gere relatórios estruturados, "
                "específicos e baseados em fatos. Seja objetivo e direto."
            ),
            "cache_control": {"type": "ephemeral"}
        }],
        messages=[{"role": "user", "content": user_msg}]
    )
    return message.content[0].text

def ai_organize_briefing(raw_text, task_title):
    api_key = get_setting('anthropic_key')
    if not api_key:
        return raw_text
    client = anthropic.Anthropic(api_key=api_key)

    user_msg = f"""Task: {task_title}

Transcrição:
{raw_text}"""

    message = _anthropic_call(client,
        model="claude-haiku-4-5", max_tokens=800,
        system=[{
            "type": "text",
            "text": (
                "Você organiza transcrições de reuniões em briefings estruturados em português brasileiro. "
                "Use seções relevantes (Objetivo, Contexto, Requisitos, Prazo, etc.). "
                "Remova vícios de linguagem e fala coloquial. Use markdown limpo e objetivo."
            ),
            "cache_control": {"type": "ephemeral"}
        }],
        messages=[{"role": "user", "content": user_msg}]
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
                prompt = f"Para: {primary['name']}\nRemetente: {user_name}\n\n{ctx}\n\nResponda APENAS com JSON: {{\"subject\": \"...\", \"body\": \"...\"}}"
                msg = _anthropic_call(client_ai,
                    model="claude-haiku-4-5", max_tokens=400,
                    system=[{
                        "type": "text",
                        "text": "Você redige emails profissionais de cobrança de tasks em português brasileiro. Seja cordial, direto e profissional. Responda somente com JSON.",
                        "cache_control": {"type": "ephemeral"}
                    }],
                    messages=[{"role": "user", "content": prompt}])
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


# ─── Rotas: Estático ─────────────────────────────────────────────────────────

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/static/uploads/<filename>')
def uploaded_file(filename):
    return send_from_directory(UPLOADS_DIR, filename)

# ─── Rotas: Tasks ────────────────────────────────────────────────────────────

@app.route('/api/tasks', methods=['GET'])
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
def get_task(task_id):
    task = get_task_full(task_id)
    if not task:
        return jsonify({'error': 'Task não encontrada'}), 404
    return jsonify(task)

@app.route('/api/tasks/<int:task_id>', methods=['PUT'])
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
def delete_task(task_id):
    conn = get_db()
    conn.execute('DELETE FROM tasks WHERE id = ?', (task_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})

@app.route('/api/tasks/<int:task_id>/status', methods=['PUT'])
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
def get_areas():
    conn = get_db()
    areas = conn.execute('SELECT * FROM areas ORDER BY name').fetchall()
    conn.close()
    return jsonify([dict(a) for a in areas])

@app.route('/api/areas', methods=['POST'])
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

@app.route('/api/areas/<int:area_id>', methods=['PUT'])
def update_area(area_id):
    data = request.json
    conn = get_db()
    try:
        conn.execute('UPDATE areas SET name=? WHERE id=?', (data['name'].strip(), area_id))
        conn.commit()
        conn.close()
        return jsonify({'success': True})
    except sqlite3.IntegrityError:
        conn.close()
        return jsonify({'error': 'Área já existe'}), 400

@app.route('/api/areas/<int:area_id>', methods=['DELETE'])
def delete_area(area_id):
    conn = get_db()
    conn.execute('DELETE FROM areas WHERE id = ?', (area_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})

# ─── Rotas: Responsáveis ─────────────────────────────────────────────────────

@app.route('/api/responsibles', methods=['GET'])
def get_responsibles():
    conn = get_db()
    rows = conn.execute('SELECT * FROM responsibles ORDER BY name').fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])

@app.route('/api/responsibles', methods=['POST'])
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
def delete_responsible(rid):
    conn = get_db()
    conn.execute('DELETE FROM responsibles WHERE id = ?', (rid,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})

# ─── Rotas: Notas ────────────────────────────────────────────────────────────

@app.route('/api/tasks/<int:task_id>/notes', methods=['POST'])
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
        err = str(e)
        if 'rate_limit' in err or '429' in err or 'overloaded' in err:
            return jsonify({'error': 'Limite de requisições da API atingido. O sistema tentará novamente automaticamente — aguarde alguns segundos e tente de novo.'}), 429
        return jsonify({'error': err}), 500

@app.route('/api/tasks/<int:task_id>/send-email', methods=['POST'])
def send_email_route(task_id):
    data = request.json
    try:
        send_gmail(data['to_email'], data['to_name'], data['subject'], data['body'],
                   task_id=task_id, original_suggestion=data.get('original_suggestion'))
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/tasks/<int:task_id>/email-history', methods=['GET'])
def get_email_history(task_id):
    conn = get_db()
    emails = conn.execute('SELECT * FROM email_history WHERE task_id = ? ORDER BY sent_at DESC', (task_id,)).fetchall()
    conn.close()
    return jsonify([dict(e) for e in emails])

# ─── Rotas: Lembretes ────────────────────────────────────────────────────────

@app.route('/api/pending-reminders', methods=['GET'])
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
def count_pending_reminders():
    conn = get_db()
    row = conn.execute("SELECT COUNT(*) as cnt FROM pending_reminders WHERE status = 'pending'").fetchone()
    conn.close()
    return jsonify({'count': row['cnt'] if row else 0})

@app.route('/api/pending-reminders/<int:reminder_id>', methods=['PUT'])
def update_reminder(reminder_id):
    data = request.json
    conn = get_db()
    conn.execute('UPDATE pending_reminders SET status=? WHERE id=?', (data['status'], reminder_id))
    conn.commit()
    conn.close()
    return jsonify({'success': True})

@app.route('/api/pending-reminders/<int:reminder_id>', methods=['DELETE'])
def delete_reminder(reminder_id):
    conn = get_db()
    conn.execute('DELETE FROM pending_reminders WHERE id = ?', (reminder_id,))
    conn.commit()
    conn.close()
    return jsonify({'success': True})

@app.route('/api/trigger-reminders', methods=['POST'])
def trigger_reminders():
    t = threading.Thread(target=check_and_create_reminders, daemon=True)
    t.start()
    return jsonify({'success': True})

# ─── Rotas: Relatório ────────────────────────────────────────────────────────

@app.route('/api/report', methods=['GET'])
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
        err = str(e)
        if 'rate_limit' in err or '429' in err or 'overloaded' in err:
            return jsonify({'error': 'Limite de requisições da API atingido. Aguarde 30 segundos e tente novamente.'}), 429
        return jsonify({'error': err}), 500

@app.route('/api/report/print', methods=['GET'])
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
        user_name = get_setting('user_name')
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
def api_status():
    conn = get_db()
    task_count = conn.execute("SELECT COUNT(*) as c FROM tasks").fetchone()['c']
    open_count = conn.execute("SELECT COUNT(*) as c FROM tasks WHERE status='open'").fetchone()['c']
    pending_rem = conn.execute("SELECT COUNT(*) as c FROM pending_reminders WHERE status='pending'").fetchone()['c']
    conn.close()
    return jsonify({'ok': True, 'tasks_total': task_count, 'tasks_open': open_count,
                    'pending_reminders': pending_rem, 'scheduler_running': scheduler.running})

# ─── Calendar via macOS Calendar.app (AppleScript + background cache) ─────────

import subprocess
import time as _time

# Cache: {date_str: (events, error, timestamp)}
_calendar_cache = {}
_calendar_lock = threading.Lock()
_calendar_fetching = False

CALENDAR_SCRIPT = '''\
tell application "Calendar"
    set n to current date
    set d1 to n - ((hours of n) * 3600) - ((minutes of n) * 60) - (seconds of n)
    set d2 to d1 + 86400
    set out to ""
    repeat with c in calendars
        try
            set ev to (every event of c whose start date >= d1 and start date < d2)
            repeat with e in ev
                set t to start date of e
                set evH to text -2 thru -1 of ("0" & ((hours of t) as string))
                set evM to text -2 thru -1 of ("0" & ((minutes of t) as string))
                set tStr to evH & ":" & evM
                if (allday event of e) then set tStr to "allday"
                set loc to ""
                try
                    set loc to location of e
                    if loc is missing value then set loc to ""
                end try
                set out to out & (summary of e) & "§" & tStr & "§" & loc & "¶"
            end repeat
        end try
    end repeat
    return out
end tell'''

def _fetch_calendar_bg():
    """Run AppleScript in background, store result in cache. Never blocks callers."""
    global _calendar_fetching
    today = datetime.now().strftime('%Y-%m-%d')
    try:
        result = subprocess.run(
            ['osascript', '-e', CALENDAR_SCRIPT],
            capture_output=True, text=True, timeout=120
        )
        if result.returncode != 0:
            err = result.stderr.strip() or 'AppleScript error'
            with _calendar_lock:
                _calendar_cache[today] = (None, err, _time.time())
            return
        events = []
        for line in result.stdout.strip().split('¶'):
            line = line.strip()
            if not line:
                continue
            parts = line.split('§')
            if len(parts) < 2:
                continue
            title, time_str = parts[0].strip(), parts[1].strip()
            location = parts[2].strip() if len(parts) > 2 else ''
            if location in ('missing value', ''):
                location = ''
            events.append({'title': title, 'time': time_str, 'location': location,
                           'allday': time_str == 'allday'})
        events.sort(key=lambda e: '00:00' if e['allday'] else e['time'])
        with _calendar_lock:
            _calendar_cache[today] = (events, None, _time.time())
    except subprocess.TimeoutExpired:
        with _calendar_lock:
            _calendar_cache[today] = (None, 'timeout', _time.time())
    except Exception as ex:
        with _calendar_lock:
            _calendar_cache[today] = (None, str(ex), _time.time())
    finally:
        _calendar_fetching = False

def _read_macos_calendar():
    """Returns (events, error). Uses cache; triggers background refresh if stale."""
    global _calendar_fetching
    today = datetime.now().strftime('%Y-%m-%d')
    with _calendar_lock:
        cached = _calendar_cache.get(today)

    # Fresh cache (< 5 min) → return immediately
    if cached and (_time.time() - cached[2]) < 300:
        return cached[0], cached[1]

    # Stale or missing → kick off background fetch (non-blocking)
    with _calendar_lock:
        if not _calendar_fetching:
            _calendar_fetching = True
            t = threading.Thread(target=_fetch_calendar_bg, daemon=True)
            t.start()

    # Return stale cache if available, else "loading"
    if cached:
        return cached[0], cached[1]
    return None, 'loading'

@app.route('/api/calendar/events')
def get_calendar_events():
    events, err = _read_macos_calendar()
    if err == 'loading':
        return jsonify({'connected': False, 'loading': True, 'events': [],
                        'error': 'Carregando eventos da agenda...'})
    if events is None:
        return jsonify({'connected': False, 'events': [], 'error': err})
    return jsonify({'connected': True, 'events': events})

# ─── Google Calendar OAuth ────────────────────────────────────────────────────

_GCAL_AUTH_URL  = 'https://accounts.google.com/o/oauth2/auth'
_GCAL_TOKEN_URL = 'https://oauth2.googleapis.com/token'
_GCAL_API_URL   = 'https://www.googleapis.com/calendar/v3'
_GCAL_SCOPE     = 'https://www.googleapis.com/auth/calendar.readonly'
_GCAL_REDIRECT  = 'http://localhost:5001/api/google-calendar/callback'

def _gcal_get_tokens():
    raw = get_setting('google_calendar_token')
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None

def _gcal_save_tokens(tokens):
    conn = get_db()
    conn.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)',
                 ('google_calendar_token', json.dumps(tokens)))
    conn.commit()
    conn.close()

def _gcal_refresh_token(tokens):
    client_id     = get_setting('google_client_id')
    client_secret = get_setting('google_client_secret')
    refresh_token = tokens.get('refresh_token')
    if not refresh_token or not client_id or not client_secret:
        return None
    resp = http_requests.post(_GCAL_TOKEN_URL, data={
        'grant_type':    'refresh_token',
        'refresh_token': refresh_token,
        'client_id':     client_id,
        'client_secret': client_secret,
    }, timeout=10)
    new_tokens = resp.json()
    if 'access_token' not in new_tokens:
        return None
    if 'refresh_token' not in new_tokens:
        new_tokens['refresh_token'] = refresh_token
    _gcal_save_tokens(new_tokens)
    return new_tokens

def _gcal_authed_get(path, params=None):
    """GET com refresh automático em 401."""
    tokens = _gcal_get_tokens()
    if not tokens:
        return None, 'not_connected'
    headers = {'Authorization': f'Bearer {tokens.get("access_token","")}'}
    r = http_requests.get(_GCAL_API_URL + path, headers=headers, params=params, timeout=10)
    if r.status_code == 401:
        refreshed = _gcal_refresh_token(tokens)
        if not refreshed:
            return None, 'token_expired'
        headers = {'Authorization': f'Bearer {refreshed["access_token"]}'}
        r = http_requests.get(_GCAL_API_URL + path, headers=headers, params=params, timeout=10)
    if r.status_code != 200:
        return None, r.text
    return r.json(), None

@app.route('/api/google-calendar/auth')
def gcal_auth():
    client_id = get_setting('google_client_id')
    if not client_id:
        return jsonify({'error': 'Configure o Client ID do Google nas Configurações'}), 400
    from urllib.parse import urlencode
    params = {
        'client_id':     client_id,
        'redirect_uri':  _GCAL_REDIRECT,
        'response_type': 'code',
        'scope':         _GCAL_SCOPE,
        'access_type':   'offline',
        'prompt':        'consent',
    }
    return jsonify({'url': f'{_GCAL_AUTH_URL}?{urlencode(params)}'})

@app.route('/api/google-calendar/callback')
def gcal_callback():
    code  = request.args.get('code')
    error = request.args.get('error')
    if error or not code:
        return f'<script>window.close()</script><p>Erro: {error or "código ausente"}</p>', 400
    client_id     = get_setting('google_client_id')
    client_secret = get_setting('google_client_secret')
    resp = http_requests.post(_GCAL_TOKEN_URL, data={
        'code':          code,
        'client_id':     client_id,
        'client_secret': client_secret,
        'redirect_uri':  _GCAL_REDIRECT,
        'grant_type':    'authorization_code',
    }, timeout=10)
    tokens = resp.json()
    if 'access_token' not in tokens:
        return f'<script>window.close()</script><p>Erro ao obter tokens: {tokens}</p>', 400
    _gcal_save_tokens(tokens)
    return '''<!DOCTYPE html><html><body style="font-family:-apple-system;text-align:center;padding:60px;background:#f8fafc">
    <h2 style="color:#16a34a;margin-bottom:12px">✅ Google Calendar conectado!</h2>
    <p style="color:#64748b">Pode fechar esta janela e voltar ao TaskMaster.</p>
    <script>setTimeout(()=>window.close(),2000)</script>
    </body></html>'''

@app.route('/api/google-calendar/status')
def gcal_status():
    tokens = _gcal_get_tokens()
    if not tokens:
        return jsonify({'connected': False})
    headers = {'Authorization': f'Bearer {tokens.get("access_token","")}'}
    try:
        r = http_requests.get('https://www.googleapis.com/oauth2/v2/userinfo',
                              headers=headers, timeout=8)
        if r.status_code == 401:
            refreshed = _gcal_refresh_token(tokens)
            if not refreshed:
                return jsonify({'connected': False})
            headers = {'Authorization': f'Bearer {refreshed["access_token"]}'}
            r = http_requests.get('https://www.googleapis.com/oauth2/v2/userinfo',
                                  headers=headers, timeout=8)
        if r.status_code == 200:
            info = r.json()
            return jsonify({'connected': True, 'email': info.get('email', '')})
        return jsonify({'connected': False})
    except Exception as e:
        return jsonify({'connected': False, 'error': str(e)})

@app.route('/api/google-calendar/disconnect', methods=['POST'])
def gcal_disconnect():
    conn = get_db()
    conn.execute("INSERT OR REPLACE INTO settings (key,value) VALUES ('google_calendar_token','')")
    conn.commit()
    conn.close()
    return jsonify({'success': True})

def _gcal_fetch_today_events():
    """Retorna lista de eventos do Google Calendar para hoje, ou []."""
    try:
        now = datetime.now()
        time_min = now.strftime('%Y-%m-%dT00:00:00') + '+00:00'
        time_max = now.strftime('%Y-%m-%dT23:59:59') + '+00:00'
        data, err = _gcal_authed_get('/calendars/primary/events', params={
            'timeMin': time_min, 'timeMax': time_max,
            'singleEvents': 'true', 'orderBy': 'startTime',
        })
        if err or not data:
            return []
        events = []
        for item in data.get('items', []):
            start = item.get('start', {})
            if 'dateTime' in start:
                from datetime import timezone
                dt_str = start['dateTime']
                try:
                    import re as _re
                    dt_str_clean = _re.sub(r'([+-]\d{2}):(\d{2})$', r'+\1\2', dt_str)
                    dt = datetime.strptime(dt_str_clean[:19], '%Y-%m-%dT%H:%M:%S')
                except Exception:
                    dt = datetime.fromisoformat(dt_str[:19])
                time_str = dt.strftime('%H:%M')
                allday = False
            else:
                time_str = 'allday'
                allday = True
            events.append({
                'title':    item.get('summary', '(sem título)'),
                'time':     time_str,
                'location': item.get('location', ''),
                'allday':   allday,
                'source':   'google',
            })
        return events
    except Exception:
        return []

# ─── Rotas: Daily ────────────────────────────────────────────────────────────

@app.route('/api/daily')
def get_daily():
    today = datetime.now().strftime('%Y-%m-%d')
    conn = get_db()
    rows = conn.execute("""
        SELECT t.*, a.name as area_name,
               req.name as requester_name
        FROM tasks t
        LEFT JOIN areas a ON t.area_id = a.id
        LEFT JOIN responsibles req ON t.requester_id = req.id
        WHERE (t.deadline <= ? AND t.status = 'open')
           OR (t.deadline = ? )
           OR (substr(t.updated_at,1,10) = ? AND t.status = 'done')
        ORDER BY CASE t.status WHEN 'open' THEN 0 ELSE 1 END, t.deadline ASC
    """, (today, today, today)).fetchall()
    conn.close()
    tasks = []
    for r in rows:
        t = dict(r)
        resp_conn = get_db()
        resps = resp_conn.execute("""
            SELECT r.name, r.email, tr.role FROM responsibles r
            JOIN task_responsibles tr ON r.id = tr.responsible_id
            WHERE tr.task_id = ? ORDER BY CASE tr.role WHEN 'primary' THEN 0 ELSE 1 END
        """, (t['id'],)).fetchall()
        resp_conn.close()
        t['responsibles'] = [dict(r) for r in resps]
        tasks.append(t)
    cal_events, cal_err = _read_macos_calendar()
    mac_events = cal_events or []

    # Merge Google Calendar events (only if connected)
    gcal_events = []
    if _gcal_get_tokens():
        gcal_events = _gcal_fetch_today_events()

    # Merge, sort, deduplicate by title+time
    seen = set()
    merged = []
    for ev in mac_events + gcal_events:
        key = (ev.get('title',''), ev.get('time',''))
        if key not in seen:
            seen.add(key)
            merged.append(ev)
    merged.sort(key=lambda e: ('00:00' if e.get('allday') else e.get('time','99:99')))

    events = merged
    calendar_connected = bool(mac_events) or bool(gcal_events)

    days_pt = ['segunda-feira','terça-feira','quarta-feira','quinta-feira','sexta-feira','sábado','domingo']
    months_pt = ['janeiro','fevereiro','março','abril','maio','junho','julho','agosto','setembro','outubro','novembro','dezembro']
    now = datetime.now()
    date_str = f"{days_pt[now.weekday()]}, {now.day} de {months_pt[now.month-1]} de {now.year}"

    return jsonify({
        'date': date_str,
        'tasks': tasks,
        'events': events,
        'calendar_connected': calendar_connected,
        'calendar_error': cal_err,
    })

# ─── Rotas: Export Drive ─────────────────────────────────────────────────────

@app.route('/api/export/drive', methods=['POST'])
def export_to_drive():
    access_token = get_setting('google_drive_token')
    if not access_token:
        return jsonify({'error': 'Google Drive não conectado. Configure em Configurações.'}), 400
    task_id = request.json.get('task_id') if request.json else None
    conn = get_db()
    task_ids = conn.execute('SELECT id FROM tasks').fetchall()
    conn.close()
    all_tasks = [get_task_full(t['id']) for t in task_ids]
    all_tasks = [t for t in all_tasks if t]
    try:
        report_md = ai_generate_report(all_tasks, int(task_id) if task_id else None)
        today = datetime.now().strftime('%d/%m/%Y')
        filename = f"TaskMaster — Relatório {today}.md"
        resp = http_requests.post(
            'https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart',
            headers={'Authorization': f'Bearer {access_token}'},
            files={
                'metadata': (None, json.dumps({'name': filename, 'mimeType': 'application/vnd.google-apps.document'}), 'application/json'),
                'file': (filename, report_md.encode('utf-8'), 'text/plain'),
            }
        )
        data = resp.json()
        if 'id' in data:
            link = f"https://docs.google.com/document/d/{data['id']}"
            return jsonify({'ok': True, 'link': link, 'name': filename})
        return jsonify({'error': data.get('error', {}).get('message', 'Erro ao enviar para Drive')}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ─── Rotas: Export/Import JSON ───────────────────────────────────────────────

@app.route('/api/export', methods=['GET'])
def export_all_data():
    conn = get_db()
    settings = {r['key']: r['value'] for r in conn.execute('SELECT key, value FROM settings').fetchall()}
    areas = [dict(a) for a in conn.execute('SELECT * FROM areas ORDER BY name').fetchall()]
    responsibles = [dict(r) for r in conn.execute('SELECT * FROM responsibles ORDER BY name').fetchall()]
    task_ids = [r['id'] for r in conn.execute('SELECT id FROM tasks ORDER BY created_at').fetchall()]
    conn.close()
    tasks = [get_task_full(tid) for tid in task_ids]
    tasks = [t for t in tasks if t]
    payload = {
        'version': 1,
        'exported_at': datetime.now().isoformat(),
        'profile': settings,
        'areas': areas,
        'responsibles': responsibles,
        'tasks': tasks,
    }
    date_str = datetime.now().strftime('%Y%m%d')
    resp = Response(
        json.dumps(payload, ensure_ascii=False, indent=2),
        mimetype='application/json'
    )
    resp.headers['Content-Disposition'] = f'attachment; filename="taskmaster-backup-{date_str}.json"'
    return resp

@app.route('/api/import', methods=['POST'])
def import_all_data():
    data = request.json
    if not data or data.get('version') != 1:
        return jsonify({'error': 'Arquivo inválido ou versão incompatível'}), 400
    conn = get_db()
    try:
        # Profile / settings
        for key, value in data.get('profile', {}).items():
            conn.execute('INSERT OR REPLACE INTO settings (key, value) VALUES (?,?)', (key, str(value or '')))

        # Areas — map old id → new id
        area_id_map = {}
        for area in data.get('areas', []):
            old_id = area['id']
            try:
                cur = conn.execute('INSERT OR IGNORE INTO areas (name) VALUES (?)', (area['name'],))
                if cur.lastrowid:
                    area_id_map[old_id] = cur.lastrowid
                else:
                    row = conn.execute('SELECT id FROM areas WHERE name=?', (area['name'],)).fetchone()
                    if row:
                        area_id_map[old_id] = row['id']
            except Exception:
                pass

        # Responsibles — map old id → new id
        resp_id_map = {}
        for resp in data.get('responsibles', []):
            old_id = resp['id']
            try:
                cur = conn.execute('INSERT OR IGNORE INTO responsibles (name, email) VALUES (?,?)',
                                   (resp['name'], resp['email']))
                if cur.lastrowid:
                    resp_id_map[old_id] = cur.lastrowid
                else:
                    row = conn.execute('SELECT id FROM responsibles WHERE email=?', (resp['email'],)).fetchone()
                    if row:
                        resp_id_map[old_id] = row['id']
            except Exception:
                pass

        # Tasks
        imported_tasks = 0
        for task in data.get('tasks', []):
            area_id = area_id_map.get(task.get('area_id'))
            requester_id = resp_id_map.get(task.get('requester_id'))
            cur = conn.execute('''
                INSERT INTO tasks (title, description, area_id, deadline, status, priority,
                                   requester_id, briefing, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
            ''', (
                task['title'], task.get('description', ''),
                area_id, task.get('deadline'),
                task.get('status', 'open'), task.get('priority', 'medium'),
                requester_id, task.get('briefing', ''),
                task.get('created_at'), task.get('updated_at')
            ))
            new_task_id = cur.lastrowid
            imported_tasks += 1

            for r in task.get('responsibles', []):
                new_resp_id = resp_id_map.get(r['id'])
                if new_resp_id:
                    conn.execute('INSERT OR IGNORE INTO task_responsibles (task_id, responsible_id, role) VALUES (?,?,?)',
                                 (new_task_id, new_resp_id, r.get('role', 'secondary')))

            for note in task.get('notes', []):
                if note.get('note_type') in ('text', 'link'):
                    conn.execute('INSERT INTO notes (task_id, content, note_type, created_at) VALUES (?,?,?,?)',
                                 (new_task_id, note['content'], note['note_type'], note.get('created_at')))

            for email in task.get('email_history', []):
                conn.execute('INSERT INTO email_history (task_id, to_email, to_name, subject, body, sent_at) VALUES (?,?,?,?,?,?)',
                             (new_task_id, email['to_email'], email['to_name'],
                              email['subject'], email['body'], email.get('sent_at')))

        conn.commit()
        conn.close()
        return jsonify({
            'success': True,
            'imported_tasks': imported_tasks,
            'imported_areas': len(data.get('areas', [])),
            'imported_responsibles': len(data.get('responsibles', [])),
        })
    except Exception as e:
        conn.close()
        return jsonify({'error': str(e)}), 500

# ─── Main ─────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    print("Iniciando TaskMaster...")
    get_db().close()

    # Pré-carrega calendário em background para ter cache pronto quando o usuário abrir
    _calendar_fetching = True
    threading.Thread(target=_fetch_calendar_bg, daemon=True).start()

    # Init scheduler
    reschedule_reminders('08:00')
    scheduler.start()

    print("TaskMaster rodando em http://localhost:5001")
    print("Pressione Ctrl+C para encerrar.\n")
    port = int(os.environ.get('PORT', 5001))
    host = os.environ.get('HOST', '127.0.0.1')
    app.run(debug=False, port=port, host=host, use_reloader=False)
