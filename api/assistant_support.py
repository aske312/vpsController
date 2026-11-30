"""Durable, bot-scoped support tickets. Drafts never enter the AI conversation."""
import hashlib
import json
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field

import assistant_contacts as contacts
import assistant_control as control
import assistant_privacy as privacy
from assistant_campaigns import scope

STATES = {'new': 'Новая', 'in_progress': 'В работе', 'resolved': 'Решена'}
MIN_BOT_VERSION = (1, 25, 10)


class Update(BaseModel):
    model_config = {'extra': 'forbid'}
    status: Literal['new', 'in_progress', 'resolved']
    revision: int = Field(strict=True, ge=1)


@contextmanager
def database(api):
    root = control.directory(api) / 'support'
    file = root / 'tickets.sqlite3'
    if root.is_symlink() or file.is_symlink():
        raise HTTPException(503, 'Хранилище заявок недоступно')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(file, timeout=5, isolation_level=None)
    file.chmod(0o600)
    db.row_factory = sqlite3.Row
    try:
        db.executescript('''
          CREATE TABLE IF NOT EXISTS tickets (
            id TEXT PRIMARY KEY, bot TEXT NOT NULL, actor TEXT NOT NULL, content TEXT NOT NULL,
            status TEXT NOT NULL, revision INTEGER NOT NULL, created REAL NOT NULL, updated REAL NOT NULL);
          CREATE INDEX IF NOT EXISTS support_bot ON tickets(bot,created);
          CREATE TABLE IF NOT EXISTS drafts (
            bot TEXT NOT NULL, actor TEXT NOT NULL, nonce TEXT NOT NULL, content TEXT NOT NULL,
            expires REAL NOT NULL, PRIMARY KEY(bot,actor));
          CREATE TABLE IF NOT EXISTS receipts (
            bot TEXT NOT NULL, actor TEXT NOT NULL, request TEXT NOT NULL, fingerprint TEXT NOT NULL,
            content TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(bot,actor,request));
        ''')
        db.execute('PRAGMA max_page_count=' + str(128 * 1024 * 1024 // db.execute('PRAGMA page_size').fetchone()[0]))
        if not (control.directory(api) / '.privacy-key').exists() and any(
                db.execute('SELECT 1 FROM ' + table + ' LIMIT 1').fetchone() for table in ('tickets', 'drafts', 'receipts')):
            raise HTTPException(503, 'Восстановите ключ защищённого хранилища Nodera')
        db.execute('BEGIN IMMEDIATE')
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def seal(api, identity, value):
    return json.dumps(privacy.seal_record(control.directory(api), ('support/' + identity).encode(), value))


def unseal(api, identity, value):
    encoded = json.loads(value)
    if 'private_storage' not in encoded: raise HTTPException(503, 'Повреждено защищённое содержимое заявки')
    return privacy.unseal_record(control.directory(api), ('support/' + identity).encode(), encoded)


def pending_dialog(api, settings, actor):
    file = control.directory(api) / 'support' / 'tickets.sqlite3'
    if not file.exists(): return False
    with database(api) as db:
        # Keep an expired dialog routed here until the user acknowledges it;
        # their next problem description must not silently become an AI prompt.
        return bool(db.execute('SELECT 1 FROM drafts WHERE bot=? AND actor=?',
                              (scope(settings), actor)).fetchone())


def public(api, row):
    return {**{key: row[key] for key in ('id', 'actor', 'status', 'revision', 'created', 'updated')},
            **unseal(api, row['id'], row['content'])}


def overview(api, status='', search='', offset=0):
    settings = control.read(api)
    with database(api) as db:
        bot = scope(settings)
        counts = dict.fromkeys(STATES, 0)
        counts.update({row['status']: row['n'] for row in db.execute('SELECT status,COUNT(*) n FROM tickets WHERE bot=? GROUP BY status', (bot,))})
        where, params = ('bot=? AND status=?', (bot, status)) if status else ('bot=?', (bot,))
        needle = search.casefold().strip()
        items = []
        if needle:
            total = 0
            for row in db.execute('SELECT * FROM tickets WHERE ' + where + ' ORDER BY created DESC', params):
                item = public(api, row)
                if needle in ' '.join(str(item[key]) for key in ('id', 'actor', 'name', 'username', 'text')).casefold():
                    if offset <= total < offset + 50: items.append(item)
                    total += 1
        else:
            total = sum(counts.values()) if not status else counts[status]
            items = [public(api, row) for row in db.execute('SELECT * FROM tickets WHERE ' + where + ' ORDER BY created DESC LIMIT 50 OFFSET ?', (*params, offset))]
        ready = bool(settings.get('modules', {}).get('nodera-bot') and control.runtime_ready('nodera-bot')
                     and control.version_at_least(control.runtime_directory('nodera-bot') / 'version', MIN_BOT_VERSION))
        return {'items': items, 'total': total, 'counts': counts, 'bot_ready': ready}


def update(api, identity, payload):
    settings = control.read(api)
    with database(api) as db:
        row = db.execute('SELECT * FROM tickets WHERE bot=? AND id=?', (scope(settings), identity)).fetchone()
        if not row: raise HTTPException(404, 'Заявка не найдена')
        if row['revision'] != payload.revision: raise HTTPException(409, 'Заявка изменена. Обновите список и повторите.')
        db.execute('UPDATE tickets SET status=?,revision=revision+1,updated=? WHERE id=?', (payload.status, time.time(), identity))
        return public(api, db.execute('SELECT * FROM tickets WHERE id=?', (identity,)).fetchone())


def button(text, command):
    return {'text': text, 'command': command}


def dialog(api, settings, actor, text, request_id):
    with control.operations.locked(api.DATA_DIR):
        return _dialog(api, settings, actor, text, request_id)


def _dialog(api, settings, actor, text, request_id):
    request_id = request_id or uuid.uuid4().hex
    if not re.fullmatch(r'[1-9][0-9]{0,15}', actor): raise HTTPException(403, 'Неверный отправитель')
    contacts.require_unblocked(api, settings, actor)
    bot = scope(settings)
    if not bot: raise HTTPException(409, 'Telegram-бот не настроен')
    text = text.strip()
    fingerprint = hashlib.sha256(text.encode()).hexdigest()
    with database(api) as db:
        receipt = db.execute('SELECT * FROM receipts WHERE bot=? AND actor=? AND request=?', (bot, actor, request_id)).fetchone()
        if receipt:
            if receipt['fingerprint'] != fingerprint: raise HTTPException(409, 'ID сообщения уже использован')
            return unseal(api, 'receipt/' + bot + '/' + actor + '/' + request_id, receipt['content'])
        draft = db.execute('SELECT * FROM drafts WHERE bot=? AND actor=? AND expires>?', (bot, actor, time.time())).fetchone()
        parts = text.split(maxsplit=2)
        command = parts[0].split('@')[0].lower() if parts else ''
        action = parts[1] if command == '/support' and len(parts) > 1 else ''
        nonce = parts[2] if len(parts) > 2 else ''
        buttons = [[button('Новая заявка', '/support new')], [button('Главное меню', '/menu')]]
        if command == '/support' and action == 'new':
            profile = contacts.profile(api, settings, actor)
            if profile.get('admin_dialog') or profile.get('telegram_dialog'):
                profile.pop('admin_dialog', None)
                profile.pop('telegram_dialog', None)
                contacts.save_profile(api, settings, actor, profile)
            token = uuid.uuid4().hex
            db.execute('INSERT OR REPLACE INTO drafts VALUES(?,?,?,?,?)', (bot, actor, token, seal(api, token, {'text': ''}), time.time() + 1800))
            output = {'text': 'Новая заявка в техподдержку\nОпишите проблему одним сообщением: что произошло, на каком устройстве и когда. До 3000 символов. Не отправляйте пароли и ключи доступа.\n\nПосле этого можно проверить текст и подтвердить отправку.',
                      'buttons': [[button('Отмена', '/support cancel')]]}
        elif command == '/support' and action == 'cancel':
            db.execute('DELETE FROM drafts WHERE bot=? AND actor=?', (bot, actor))
            output = {'text': 'Составление заявки отменено.', 'buttons': buttons}
        elif command == '/support' and action in ('send', 'edit'):
            if not draft or nonce != draft['nonce']:
                output = {'text': 'Этот черновик уже отправлен или устарел. Откройте техподдержку заново.', 'buttons': buttons}
            elif action == 'edit':
                output = {'text': 'Пришлите новый текст заявки одним сообщением.', 'buttons': [[button('Отмена', '/support cancel')]]}
            else:
                content = unseal(api, draft['nonce'], draft['content'])
                if not content['text']: raise HTTPException(422, 'Сначала опишите проблему')
                if db.execute("SELECT COUNT(*) FROM tickets WHERE bot=? AND actor=? AND status!='resolved'", (bot, actor)).fetchone()[0] >= 10:
                    raise HTTPException(409, 'У вас уже 10 открытых заявок. Дождитесь их обработки.')
                if db.execute('SELECT COUNT(*) FROM tickets').fetchone()[0] >= 10000:
                    raise HTTPException(409, 'Приём заявок временно недоступен')
                snapshot = contacts.profile(api, settings, actor)
                person = snapshot.get('snapshot', {})
                content.update(name=snapshot.get('display_name') or person.get('name') or actor, username=person.get('username', ''))
                identity = uuid.uuid4().hex
                now = time.time()
                db.execute('INSERT INTO tickets VALUES(?,?,?,?,?,?,?,?)', (identity, bot, actor, seal(api, identity, content), 'new', 1, now, now))
                db.execute('DELETE FROM drafts WHERE bot=? AND actor=?', (bot, actor))
                output = {'text': 'Заявка №' + identity[:8] + ' принята. Администратор увидит её в Nodera.\nСтатус можно посмотреть в разделе «Техподдержка».', 'buttons': buttons}
        elif command == '/support':
            db.execute('DELETE FROM drafts WHERE bot=? AND actor=?', (bot, actor))
            rows = db.execute('SELECT id,status FROM tickets WHERE bot=? AND actor=? ORDER BY created DESC LIMIT 5', (bot, actor)).fetchall()
            output = {'text': 'Техподдержка\n' + ('Ваши последние заявки:\n' + '\n'.join('№' + row['id'][:8] + ' — ' + STATES[row['status']] for row in rows) if rows else 'Здесь можно отправить администратору заявку о проблеме.'), 'buttons': buttons}
        elif draft and text and len(text) <= 3000:
            # Every text edit rotates the nonce: old preview buttons cannot send a newer text.
            token = uuid.uuid4().hex
            db.execute('UPDATE drafts SET nonce=?,content=?,expires=? WHERE bot=? AND actor=?', (token, seal(api, token, {'text': text}), time.time() + 1800, bot, actor))
            output = {'text': 'Проверьте заявку\n\n' + text + '\n\nОтправить в техподдержку?', 'buttons': [[button('Отправить заявку', '/support send ' + token)], [button('Изменить текст', '/support edit ' + token), button('Отмена', '/support cancel')]]}
        else:
            output = {'text': 'Пришлите описание одним текстовым сообщением до 3000 символов.' if draft else 'Черновик истёк. Начните новую заявку.', 'buttons': [[button('Отмена', '/support cancel')]] if draft else buttons}
        receipt_key = 'receipt/' + bot + '/' + actor + '/' + request_id
        db.execute('INSERT INTO receipts VALUES(?,?,?,?,?,?)', (bot, actor, request_id, fingerprint, seal(api, receipt_key, output), time.time()))
        db.execute('DELETE FROM receipts WHERE bot=? AND actor=? AND request NOT IN (SELECT request FROM receipts WHERE bot=? AND actor=? ORDER BY at DESC LIMIT 32)', (bot, actor, bot, actor))
        db.execute('DELETE FROM drafts WHERE bot=? AND actor=? AND expires<?', (bot, actor, time.time()))
        return output
