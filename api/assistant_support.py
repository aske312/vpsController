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
from pydantic import BaseModel, Field, StrictBool

import assistant_contacts as contacts
import assistant_control as control
import assistant_privacy as privacy
import assistant_roles as roles
from assistant_campaigns import scope

STATES = {'new': 'Новая', 'in_progress': 'В работе', 'resolved': 'Решена'}
MIN_BOT_VERSION = (1, 25, 12)
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TICKET_FILES = 50


class Attachment(BaseModel):
    model_config = {'extra': 'forbid'}
    file_id: str = Field(min_length=1, max_length=512, pattern=r'^[A-Za-z0-9_=-]+$')
    name: str = Field(min_length=1, max_length=180, pattern=r'^[^\x00-\x1f/\\]+$')
    size: int = Field(strict=True, gt=0, le=MAX_FILE_BYTES)
    mime: str = Field(default='application/octet-stream', max_length=120)


class Input(BaseModel):
    model_config = {'extra': 'forbid'}
    text: str = Field(default='', max_length=4096)
    request_id: str = Field(pattern=r'^[0-9a-f]{32}$')
    attachments: list[Attachment] = Field(default_factory=list, max_length=4)
    reply_to: int = Field(default=0, strict=True, ge=0)
    in_dialog: StrictBool = False
    ticket_hint: str = Field(default='', pattern=r'^(|[0-9a-f]{8})$')


class Reply(BaseModel):
    model_config = {'extra': 'forbid'}
    id: str = Field(pattern=r'^[0-9a-f]{32}$')
    text: str = Field(min_length=1, max_length=3000)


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
          CREATE TABLE IF NOT EXISTS conversations (
            bot TEXT NOT NULL, actor TEXT NOT NULL, ticket TEXT NOT NULL, expires REAL NOT NULL,
            PRIMARY KEY(bot,actor));
          CREATE TABLE IF NOT EXISTS messages (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, ticket TEXT NOT NULL,
            direction TEXT NOT NULL, content TEXT NOT NULL, state TEXT NOT NULL,
            created REAL NOT NULL, due REAL NOT NULL, attempted REAL, telegram_id INTEGER,
            attachment_count INTEGER NOT NULL DEFAULT 0);
          CREATE INDEX IF NOT EXISTS support_messages ON messages(ticket,seq);
          CREATE INDEX IF NOT EXISTS support_message_reply ON messages(telegram_id) WHERE telegram_id IS NOT NULL;
          CREATE TABLE IF NOT EXISTS operator_actions (id TEXT PRIMARY KEY, ticket TEXT NOT NULL, status TEXT NOT NULL, revision INTEGER NOT NULL);
        ''')
        db.execute('PRAGMA max_page_count=' + str(128 * 1024 * 1024 // db.execute('PRAGMA page_size').fetchone()[0]))
        if not (control.directory(api) / '.privacy-key').exists() and any(
                db.execute('SELECT 1 FROM ' + table + ' LIMIT 1').fetchone() for table in ('tickets', 'drafts', 'receipts', 'messages')):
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
        return bool(db.execute('SELECT 1 FROM drafts WHERE bot=? AND actor=? UNION ALL SELECT 1 FROM conversations WHERE bot=? AND actor=?',
                              (scope(settings), actor, scope(settings), actor)).fetchone())


def public(api, row):
    value=unseal(api,row['id'],row['content'])
    return {**{key: row[key] for key in ('id', 'actor', 'status', 'revision', 'created', 'updated')},
            **value,'attachments':[{key:file[key] for key in ('name','size','mime')} for file in value.get('attachments',[])]}


def ready(settings):
    return bool(settings.get('bot_token') and settings.get('modules', {}).get('nodera-bot')
                and control.runtime_ready('nodera-bot')
                and control.version_at_least(control.runtime_directory('nodera-bot') / 'version', MIN_BOT_VERSION))


def allowed(settings, actor):
    return bool(roles.effective(settings,actor) & {'support_create','support_reply'})


def require_access(settings, actor):
    if not allowed(settings,actor):raise HTTPException(403,'Техподдержка недоступна для вашей роли')


def get_ticket(db, settings, identity, actor=None):
    row=db.execute('SELECT * FROM tickets WHERE id=? AND bot=?',(identity,scope(settings))).fetchone()
    if not row or actor is not None and row['actor']!=actor: raise HTTPException(404,'Заявка не найдена')
    return row


def ensure_initial(api, db, row):
    identity=hashlib.sha256(('initial:'+row['id']).encode()).hexdigest()[:32]
    if db.execute('SELECT 1 FROM messages WHERE id=?',(identity,)).fetchone(): return
    content=unseal(api,row['id'],row['content'])
    files=content.get('attachments',[])
    db.execute('INSERT INTO messages(id,ticket,direction,content,state,created,due,attachment_count) VALUES(?,?,?,?,?,?,?,?)',
        (identity,row['id'],'user',seal(api,'message/'+identity,{'text':content['text'],'attachments':files}),
         'received',row['created'],row['created'],len(files)))


def message_public(api, row):
    content=unseal(api,'message/'+row['id'],row['content'])
    return {**{key:row[key] for key in ('id','direction','state','created')},'text':content['text'],
            'attachments':[{key:file[key] for key in ('name','size','mime')} for file in content.get('attachments',[])]}


def thread(api, identity, before=0, limit=50):
    settings=control.read(api)
    with database(api) as db:
        row=get_ticket(db,settings,identity);ensure_initial(api,db,row)
        clause=' AND seq<?' if before else ''
        params=(identity,before) if before else (identity,)
        messages=db.execute('SELECT * FROM messages WHERE ticket=?'+clause+' ORDER BY seq DESC LIMIT ?',(*params,limit)).fetchall()
        oldest=messages[-1]['seq'] if messages else 0
        has_older=bool(oldest and db.execute('SELECT 1 FROM messages WHERE ticket=? AND seq<?',(identity,oldest)).fetchone())
        return {**public(api,row),'messages':[message_public(api,item) for item in reversed(messages)],
                'before':oldest if has_older else None,'reply_ready':ready(settings),'max_file_bytes':MAX_FILE_BYTES}


def get_message(api, identity, message):
    settings=control.read(api)
    with database(api) as db:
        get_ticket(db,settings,identity)
        row=db.execute('SELECT * FROM messages WHERE ticket=? AND id=?',(identity,message)).fetchone()
        if not row:raise HTTPException(404,'Сообщение не найдено')
        return message_public(api,row)


def reply(api, identity, payload):
    settings=control.read(api)
    text=payload.text.strip()
    if not text: raise HTTPException(422,'Напишите ответ')
    if len(text.encode('utf-16-le'))//2>3000:raise HTTPException(422,'Ответ — до 3000 символов Telegram')
    with database(api) as db:
        row=get_ticket(db,settings,identity)
        previous=db.execute('SELECT * FROM messages WHERE id=?',(payload.id,)).fetchone()
        if previous:
            content=unseal(api,'message/'+payload.id,previous['content'])
            if previous['ticket']!=identity or previous['direction']!='operator' or content['text']!=text:
                raise HTTPException(409,'ID ответа уже использован')
            return message_public(api,previous)
        if row['status']=='resolved': raise HTTPException(409,'Возобновите заявку перед ответом')
        if not ready(settings): raise HTTPException(409,'Включите NoderaBot и обновите Nodera для переписки')
        contacts.require_unblocked(api,settings,row['actor'])
        require_access(settings,row['actor'])
        ensure_initial(api,db,row)
        if db.execute('SELECT COUNT(*) FROM messages WHERE ticket=?',(identity,)).fetchone()[0]>=1000:
            raise HTTPException(409,'Достигнут лимит сообщений. Создайте новую заявку')
        now=time.time()
        db.execute('INSERT INTO messages(id,ticket,direction,content,state,created,due) VALUES(?,?,?,?,?,?,?)',
            (payload.id,identity,'operator',seal(api,'message/'+payload.id,{'text':text,'attachments':[]}), 'pending',now,now))
        db.execute("UPDATE tickets SET status=CASE WHEN status='new' THEN 'in_progress' ELSE status END,revision=revision+1,updated=? WHERE id=?",(now,identity))
        return message_public(api,db.execute('SELECT * FROM messages WHERE id=?',(payload.id,)).fetchone())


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
            for row in db.execute('SELECT * FROM tickets WHERE ' + where + ' ORDER BY updated DESC,created DESC', params):
                item = public(api, row)
                if needle in ' '.join(str(item[key]) for key in ('id', 'actor', 'name', 'username', 'text')).casefold():
                    if offset <= total < offset + 50: items.append(item)
                    total += 1
        else:
            total = sum(counts.values()) if not status else counts[status]
            items = [public(api, row) for row in db.execute('SELECT * FROM tickets WHERE ' + where + ' ORDER BY updated DESC,created DESC LIMIT 50 OFFSET ?', (*params, offset))]
        for item in items:
            item['message_count']=db.execute('SELECT COUNT(*) FROM messages WHERE ticket=?',(item['id'],)).fetchone()[0] or 1
            item['attachment_count']=db.execute('SELECT COALESCE(SUM(attachment_count),0) FROM messages WHERE ticket=?',(item['id'],)).fetchone()[0] or len(item['attachments'])
        return {'items': items, 'total': total, 'counts': counts, 'bot_ready': ready(settings),'max_file_bytes':MAX_FILE_BYTES}


def update(api, identity, payload, operation_id=None):
    settings = control.read(api)
    with database(api) as db:
        row = db.execute('SELECT * FROM tickets WHERE bot=? AND id=?', (scope(settings), identity)).fetchone()
        if not row: raise HTTPException(404, 'Заявка не найдена')
        if operation_id:
            previous=db.execute('SELECT * FROM operator_actions WHERE id=?',(operation_id,)).fetchone()
            if previous:
                if (previous['ticket'],previous['status'],previous['revision'])!=(identity,payload.status,payload.revision):raise HTTPException(409,'ID операции уже использован')
                return public(api,row)
        if row['revision'] != payload.revision: raise HTTPException(409, 'Заявка изменена. Обновите список и повторите.')
        db.execute('UPDATE tickets SET status=?,revision=revision+1,updated=? WHERE id=?', (payload.status, time.time(), identity))
        if operation_id:db.execute('INSERT INTO operator_actions VALUES(?,?,?,?)',(operation_id,identity,payload.status,payload.revision))
        return public(api, db.execute('SELECT * FROM tickets WHERE id=?', (identity,)).fetchone())


def button(text, command):
    return {'text': text, 'command': command}


def dialog(api, settings, actor, text, request_id, attachments=None, reply_to=0, in_dialog=False, ticket_hint=''):
    with control.operations.locked(api.DATA_DIR):
        return _dialog(api, settings, actor, text, request_id, attachments, reply_to, in_dialog, ticket_hint)


def _dialog(api, settings, actor, text, request_id, attachments=None, reply_to=0, in_dialog=False, ticket_hint=''):
    request_id = request_id or uuid.uuid4().hex
    if not re.fullmatch(r'[1-9][0-9]{0,15}', actor): raise HTTPException(403, 'Неверный отправитель')
    contacts.require_unblocked(api, settings, actor)
    bot = scope(settings)
    if not bot: raise HTTPException(409, 'Telegram-бот не настроен')
    text = text.strip()
    cancel=bool(re.fullmatch(r'/support(?:@\w+)?\s+cancel',text,re.IGNORECASE))
    if not cancel:require_access(settings,actor)
    files=[Attachment.model_validate(file).model_dump() for file in attachments or []]
    if files:roles.require(settings,actor,'support_attachments')
    if len(files)>4: raise HTTPException(422,'До 4 файлов за одно сообщение')
    fingerprint = hashlib.sha256(json.dumps({'text':text,'files':files,'reply_to':reply_to,'ticket_hint':ticket_hint},sort_keys=True).encode()).hexdigest()
    with database(api) as db:
        draft = db.execute('SELECT * FROM drafts WHERE bot=? AND actor=? AND expires>?', (bot, actor, time.time())).fetchone()
        conversation=db.execute('SELECT * FROM conversations WHERE bot=? AND actor=? AND expires>?',(bot,actor,time.time())).fetchone()
        target=None
        if reply_to:
            target=db.execute('''SELECT t.* FROM tickets t JOIN messages m ON m.ticket=t.id
                WHERE t.bot=? AND t.actor=? AND m.direction='operator' AND m.telegram_id=?''',(bot,actor,reply_to)).fetchone()
        if target is None and ticket_hint:
            candidates=db.execute('SELECT * FROM tickets WHERE bot=? AND actor=? AND id LIKE ?',(bot,actor,ticket_hint+'%')).fetchall()
            if len(candidates)==1:target=candidates[0]
        if target is None and conversation and not draft:
            target=get_ticket(db,settings,conversation['ticket'],actor)
        parts = text.split(maxsplit=2)
        command = parts[0].split('@')[0].lower() if parts else ''
        action = parts[1] if command == '/support' and len(parts) > 1 else ''
        nonce = parts[2] if len(parts) > 2 else ''
        if command=='/support' and action in ('new','send','edit') or command!='/support' and draft and not target:
            roles.require(settings,actor,'support_create')
        if command!='/support' and target and (text or files):roles.require(settings,actor,'support_reply')
        receipt = db.execute('SELECT * FROM receipts WHERE bot=? AND actor=? AND request=?', (bot, actor, request_id)).fetchone()
        if receipt:
            if receipt['fingerprint'] != fingerprint: raise HTTPException(409, 'ID сообщения уже использован')
            return unseal(api, 'receipt/' + bot + '/' + actor + '/' + request_id, receipt['content'])
        can_create=roles.allows(settings,actor,'support_create');can_reply=roles.allows(settings,actor,'support_reply')
        buttons = ([[button('Новая заявка', '/support new')]] if can_create else [])+[[button('Главное меню', '/menu')]]
        if command == '/support' and action == 'new':
            db.execute('DELETE FROM conversations WHERE bot=? AND actor=?',(bot,actor))
            profile = contacts.profile(api, settings, actor)
            if profile.get('admin_dialog') or profile.get('telegram_dialog'):
                profile.pop('admin_dialog', None)
                profile.pop('telegram_dialog', None)
                contacts.save_profile(api, settings, actor, profile)
            token = uuid.uuid4().hex
            db.execute('INSERT OR REPLACE INTO drafts VALUES(?,?,?,?,?)', (bot, actor, token, seal(api, token, {'text': ''}), time.time() + 1800))
            attachments_hint=' Можно прикрепить скриншоты и документы до 10 МБ каждый, до 4 файлов за сообщение.' if roles.allows(settings,actor,'support_attachments') else ' Вложения недоступны для вашей роли.'
            output = {'text': 'Новая заявка в техподдержку\nОпишите проблему: что произошло, на каком устройстве и когда. До 3000 символов.'+attachments_hint+' Не отправляйте пароли и ключи доступа.\n\nПосле этого можно проверить заявку и подтвердить отправку.',
                      'buttons': [[button('Отмена', '/support cancel')]]}
        elif command == '/support' and action == 'open':
            row=get_ticket(db,settings,nonce,actor)
            db.execute('DELETE FROM drafts WHERE bot=? AND actor=?',(bot,actor))
            db.execute('DELETE FROM conversations WHERE bot=? AND actor=?',(bot,actor))
            if can_reply:db.execute('INSERT INTO conversations VALUES(?,?,?,?)',(bot,actor,row['id'],time.time()+1800))
            hint=('\nОтправьте сообщение оператору'+(' или файл до 10 МБ' if roles.allows(settings,actor,'support_attachments') else '')+'. Ваши сообщения будут добавлены к этой заявке. Для выхода — /support cancel.') if can_reply else '\nПереписка по заявке недоступна для вашей роли. Ответ оператора придёт в Telegram.'
            output={'text':'Заявка №'+row['id'][:8]+' · '+STATES[row['status']]+hint,
                    'buttons':[[button('К списку заявок','/support')],[button('Главное меню','/menu')]]}
        elif command == '/support' and action == 'cancel':
            db.execute('DELETE FROM drafts WHERE bot=? AND actor=?', (bot, actor))
            db.execute('DELETE FROM conversations WHERE bot=? AND actor=?',(bot,actor))
            output = {'text': 'Диалог по заявке закрыт.' if conversation else 'Составление заявки отменено.', 'buttons': buttons}
        elif command == '/support' and action in ('send', 'edit'):
            if not draft or nonce != draft['nonce']:
                output = {'text': 'Этот черновик уже отправлен или устарел. Откройте техподдержку заново.', 'buttons': buttons}
            elif action == 'edit':
                output = {'text': 'Пришлите новый текст заявки одним сообщением.', 'buttons': [[button('Отмена', '/support cancel')]]}
            else:
                content = unseal(api, draft['nonce'], draft['content'])
                if content.get('attachments'):roles.require(settings,actor,'support_attachments')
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
                ensure_initial(api,db,db.execute('SELECT * FROM tickets WHERE id=?',(identity,)).fetchone())
                db.execute('DELETE FROM drafts WHERE bot=? AND actor=?', (bot, actor))
                output = {'text': 'Заявка №' + identity[:8] + ' принята. Оператор увидит её в Nodera. Ответ придёт сюда.'+(' Можно продолжить переписку через эту заявку.' if can_reply else ''), 'buttons': [[button('Открыть заявку №'+identity[:8],'/support open '+identity)],*buttons]}
        elif command == '/support':
            db.execute('DELETE FROM drafts WHERE bot=? AND actor=?', (bot, actor))
            db.execute('DELETE FROM conversations WHERE bot=? AND actor=?',(bot,actor))
            rows = db.execute('SELECT id,status FROM tickets WHERE bot=? AND actor=? ORDER BY created DESC LIMIT 5', (bot, actor)).fetchall()
            output = {'text': 'Техподдержка\n' + ('Ваши последние заявки:\n' + '\n'.join('№' + row['id'][:8] + ' — ' + STATES[row['status']] for row in rows) if rows else 'Здесь можно отправить администратору заявку о проблеме.'), 'buttons': [[button('№'+row['id'][:8]+' · '+STATES[row['status']],'/support open '+row['id'])] for row in rows]+buttons}
        elif target and (text or files):
            ensure_initial(api,db,target)
            identity=hashlib.sha256((bot+':'+actor+':'+request_id).encode()).hexdigest()[:32]
            existing=db.execute('SELECT * FROM messages WHERE id=?',(identity,)).fetchone()
            if existing:
                if existing['ticket']!=target['id'] or existing['direction']!='user':raise HTTPException(409,'ID сообщения уже использован для другой заявки')
                saved=unseal(api,'message/'+identity,existing['content'])
                if saved.get('fingerprint')!=fingerprint:raise HTTPException(409,'ID сообщения уже использован')
            else:
                total_files=db.execute('SELECT COALESCE(SUM(attachment_count),0) FROM messages WHERE ticket=?',(target['id'],)).fetchone()[0]
                if total_files+len(files)>MAX_TICKET_FILES:raise HTTPException(409,'В одной заявке допускается до 50 вложений')
                if db.execute('SELECT COUNT(*) FROM messages WHERE ticket=?',(target['id'],)).fetchone()[0]>=1000:raise HTTPException(409,'Создайте новую заявку: достигнут лимит сообщений')
                now=time.time()
                db.execute('INSERT INTO messages(id,ticket,direction,content,state,created,due,attachment_count) VALUES(?,?,?,?,?,?,?,?)',
                    (identity,target['id'],'user',seal(api,'message/'+identity,{'text':text,'attachments':files,'fingerprint':fingerprint}),'received',now,now,len(files)))
                db.execute("UPDATE tickets SET revision=revision+1,updated=?,status=CASE WHEN status='resolved' THEN 'new' ELSE status END WHERE id=?",(now,target['id']))
            if not draft: db.execute('INSERT OR REPLACE INTO conversations VALUES(?,?,?,?)',(bot,actor,target['id'],time.time()+1800))
            output={'text':'Сообщение добавлено к заявке №'+target['id'][:8]+'. Оператор ответит здесь в Telegram.',
                    'buttons':[[button('К списку заявок','/support')],[button('Главное меню','/menu')]]}
        elif draft and (text or files) and len(text) <= 3000:
            # Every text edit rotates the nonce: old preview buttons cannot send a newer text.
            token = uuid.uuid4().hex
            content=unseal(api,draft['nonce'],draft['content'])
            previous_files=content.get('attachments',[])
            combined=previous_files+[file for file in files if file['file_id'] not in {old['file_id'] for old in previous_files}]
            if len(combined)>MAX_TICKET_FILES:raise HTTPException(409,'В одной заявке допускается до 50 вложений')
            description=(content.get('text','')+('\n\n'+text if text else '')).strip() if files else text
            if len(description)>3000:raise HTTPException(422,'Описание заявки — до 3000 символов')
            db.execute('UPDATE drafts SET nonce=?,content=?,expires=? WHERE bot=? AND actor=?', (token, seal(api, token, {'text': description,'attachments':combined}), time.time() + 1800, bot, actor))
            file_list='\n\nВложения:\n'+'\n'.join(file['name']+' · '+str(round(file['size']/1024))+' КБ' for file in combined) if combined else ''
            output = {'text': 'Проверьте заявку\n\n' + (description or 'Добавьте текстовое описание проблемы.') + file_list + '\n\nОтправить в техподдержку?', 'buttons': ([[button('Отправить заявку', '/support send ' + token)]] if description else [])+[[button('Изменить текст', '/support edit ' + token), button('Отмена', '/support cancel')]]}
        else:
            known=bool(in_dialog or ticket_hint or db.execute('SELECT 1 FROM drafts WHERE bot=? AND actor=? UNION ALL SELECT 1 FROM conversations WHERE bot=? AND actor=?',(bot,actor,bot,actor)).fetchone())
            if not known and command!='/support':return {'handled':False}
            output = {'text': 'Пришлите описание до 3000 символов и вложения до 10 МБ.' if draft else 'Черновик или диалог истёк. Откройте заявку через /support.', 'buttons': [[button('Отмена', '/support cancel')]] if draft else buttons}
        output['handled']=True
        receipt_key = 'receipt/' + bot + '/' + actor + '/' + request_id
        db.execute('INSERT INTO receipts VALUES(?,?,?,?,?,?)', (bot, actor, request_id, fingerprint, seal(api, receipt_key, output), time.time()))
        db.execute('DELETE FROM receipts WHERE bot=? AND actor=? AND request NOT IN (SELECT request FROM receipts WHERE bot=? AND actor=? ORDER BY at DESC LIMIT 32)', (bot, actor, bot, actor))
        return output
