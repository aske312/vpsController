"""Bounded support downloads and a durable operator reply outbox."""
import asyncio
import base64
import fcntl
import logging
import os
import re
import threading
import time

import httpx

import assistant_campaign_delivery as delivery
import assistant_contacts as contacts
import assistant_control as control
import assistant_support as support

_guard=threading.Lock()


def download(api, ticket, identity, index):
    settings=control.read(api)
    with support.database(api) as db:
        support.get_ticket(db,settings,ticket)
        row=db.execute('SELECT * FROM messages WHERE id=? AND ticket=?',(identity,ticket)).fetchone()
        if not row: raise support.HTTPException(404,'Сообщение не найдено')
        files=support.unseal(api,'message/'+identity,row['content']).get('attachments',[])
        if not 0<=index<len(files): raise support.HTTPException(404,'Вложение не найдено')
        file=support.Attachment.model_validate(files[index])
    try:
        with httpx.Client(timeout=40,trust_env=False,follow_redirects=False) as client:
            response=client.post('https://api.telegram.org/bot'+settings['bot_token']+'/getFile',json={'file_id':file.file_id})
            if response.status_code!=200: raise support.HTTPException(502,'Telegram не выдал файл')
            result=response.json()
            if not isinstance(result,dict):raise support.HTTPException(502,'Telegram не выдал файл')
            metadata=result.get('result',{}) if result.get('ok') else {}
            if not isinstance(metadata,dict):raise support.HTTPException(502,'Telegram не выдал файл')
            size=metadata.get('file_size')
            if type(size)is not int or not 0<size<=support.MAX_FILE_BYTES:
                raise support.HTTPException(413,'Файл превышает лимит 10 МБ или его размер неизвестен')
            path=metadata.get('file_path','')
            if not isinstance(path,str) or not re.fullmatch(r'(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_.-]+',path) or path.rsplit('/',1)[-1] in ('.','..'):
                raise support.HTTPException(502,'Telegram выдал недопустимый путь файла')
            data=bytearray()
            with client.stream('GET','https://api.telegram.org/file/bot'+settings['bot_token']+'/'+path) as stream:
                if stream.status_code!=200:raise support.HTTPException(502,'Не удалось скачать вложение')
                for chunk in stream.iter_bytes(chunk_size=65536):
                    if len(data)+len(chunk)>support.MAX_FILE_BYTES:raise support.HTTPException(413,'Файл превышает лимит 10 МБ')
                    data.extend(chunk)
            if len(data)!=size:raise support.HTTPException(502,'Размер скачанного файла не совпадает с данными Telegram')
    except (httpx.HTTPError,ValueError,KeyError):
        raise support.HTTPException(502,'Вложение временно недоступно в Telegram') from None
    mime='application/octet-stream'
    if file.mime in ('image/png','image/jpeg','image/webp'):
        valid=(data.startswith(b'\x89PNG\r\n\x1a\n') if file.mime=='image/png' else data.startswith(b'\xff\xd8\xff') if file.mime=='image/jpeg'
               else data[:4]==b'RIFF' and data[8:12]==b'WEBP')
        if not valid:raise support.HTTPException(422,'Содержимое изображения не соответствует формату')
        mime=file.mime
    return {'name':file.name,'size':len(data),'mime':mime,'data':base64.b64encode(data).decode('ascii')}


def _deliver(api):
    settings=control.read(api)
    with support.database(api) as db:
        # A cross-process lease proves these unfinished claims have no surviving sender.
        db.execute("UPDATE messages SET state='unknown' WHERE state='sending'")
        db.execute("UPDATE messages SET state='cancelled' WHERE state='pending' AND ticket IN (SELECT id FROM tickets WHERE bot<>?)",(support.scope(settings),))
        if not support.ready(settings):return
        row=db.execute('''SELECT m.*,t.actor,t.bot FROM messages m JOIN tickets t ON t.id=m.ticket
            WHERE t.bot=? AND m.direction='operator' AND m.state='pending' AND m.due<=?
            AND NOT EXISTS (SELECT 1 FROM messages prior JOIN tickets pt ON pt.id=prior.ticket
                WHERE prior.direction='operator' AND prior.state IN ('pending','sending')
                AND prior.seq<m.seq AND pt.bot=t.bot AND pt.actor=t.actor)
            ORDER BY m.seq LIMIT 1''',(support.scope(settings),time.time())).fetchone()
        if not row:return
        row=dict(row)
        try:
            contacts.require_unblocked(api,settings,row['actor'])
            support.require_access(settings,row['actor'])
        except support.HTTPException:
            db.execute("UPDATE messages SET state='cancelled' WHERE id=?",(row['id'],));return
        content=support.unseal(api,'message/'+row['id'],row['content'])
        db.execute("UPDATE messages SET state='sending',attempted=? WHERE id=?",(time.time(),row['id']))
    payload={'chat_id':int(row['actor']),'text':'Заявка №'+row['ticket'][:8]+'\nОтвет поддержки:\n'+content['text'], 'protect_content':True}
    if support.roles.allows(settings,row['actor'],'support_reply'):
        payload['reply_markup']={'force_reply':True,'input_field_placeholder':'Ответ по заявке'}
    result=delivery.telegram(settings['bot_token'],'sendMessage',payload)
    state=result['state']
    message_id=result.get('message_id')
    if state=='sent' and (type(message_id)is not int or message_id<=0):state='unknown'
    with support.database(api) as db:
        db.execute("UPDATE messages SET state=?,telegram_id=?,due=? WHERE id=? AND state='sending'",
                   (state,message_id if state=='sent' else None,time.time()+result.get('retry_after',0),row['id']))


def deliver(api):
    root=control.directory(api)/'support'
    if not (root/'tickets.sqlite3').exists() or not _guard.acquire(blocking=False):return
    try:
        lease=root/'delivery.lock'
        if root.is_symlink() or lease.is_symlink():return
        with lease.open('a+b') as lock:
            os.chmod(lease,0o600)
            try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:return
            _deliver(api)
    finally:_guard.release()


async def monitor(api):
    while True:
        try:await asyncio.to_thread(deliver,api)
        except Exception:logging.getLogger(__name__).warning('Support reply delivery unavailable')
        await asyncio.sleep(1)
