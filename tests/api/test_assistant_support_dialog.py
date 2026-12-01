"""Support conversations use synthetic Telegram traffic only."""
import asyncio
import base64
import os
import types
import unittest
import uuid
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tests.api import test_assistant_support as existing
from tests.api.support import api
import assistant_contacts as contacts
import assistant_support as support
import assistant_support_delivery as delivery

bot=existing.bot


class ConversationTests(unittest.TestCase):
    setUp = existing.SupportTests.setUp
    dialog = existing.SupportTests.dialog
    submit = existing.SupportTests.submit

    def incoming(self, text='', **kwargs):
        return support.dialog(self.env, self.settings, kwargs.pop('actor','22'), text, kwargs.pop('request',uuid.uuid4().hex), **kwargs)

    def queue(self, ticket, text='Ответ оператора', identity=None):
        with patch.object(support,'ready',return_value=True):
            return support.reply(self.env,ticket['id'],support.Reply(id=identity or uuid.uuid4().hex,text=text))

    def test_initial_files_caption_nonce_and_encrypted_metadata(self):
        self.dialog('/support new')
        old=self.dialog('Проблема на телефоне')['buttons'][0][0]['command']
        file={'file_id':'synthetic-file_1','name':'screen.png','mime':'image/png','size':support.MAX_FILE_BYTES}
        preview=self.incoming('Ошибка подключения',attachments=[file])
        self.assertIn('screen.png',preview['text'])
        self.assertIn('Проблема на телефоне',preview['text'])
        self.dialog(old)
        self.assertEqual(support.overview(self.env)['total'],0)
        self.dialog(preview['buttons'][0][0]['command'])
        ticket=support.overview(self.env)['items'][0]
        thread=support.thread(self.env,ticket['id'])
        self.assertEqual(thread['messages'][0]['attachments'],[{k:file[k] for k in ('name','size','mime')}])
        self.assertNotIn('file_id',str(thread))
        with support.database(self.env) as db:
            raw=db.execute('SELECT content FROM messages').fetchone()[0]
        self.assertNotIn(file['file_id'],raw)
        self.assertNotIn('Ошибка подключения',raw)
        self.assertEqual(ticket['attachment_count'],1)

    def test_file_validation_and_file_only_draft_requires_description(self):
        for size in (0,-1,True,support.MAX_FILE_BYTES+1):
            with self.assertRaises(ValidationError):support.Attachment(file_id='file',name='x.pdf',size=size)
        for name in ('../secret','bad\\name','bad\nname'):
            with self.assertRaises(ValidationError):support.Attachment(file_id='file',name=name,size=1)
        self.dialog('/support new')
        value=self.incoming(attachments=[{'file_id':'file','name':'x.pdf','size':1}])
        self.assertFalse(any(b['command'].startswith('/support send') for row in value['buttons'] for b in row))
        value=self.dialog('Описание')
        self.dialog(value['buttons'][0][0]['command'])
        self.assertEqual(support.overview(self.env)['items'][0]['attachment_count'],1)

    def test_operator_idempotence_scope_and_resolved_rules(self):
        ticket=self.submit();identity=uuid.uuid4().hex
        with self.assertRaises(HTTPException) as caught:self.queue(ticket,'\U0001f600'*1600)
        self.assertEqual(caught.exception.status_code,422)
        first=self.queue(ticket,identity=identity)
        self.assertEqual(self.queue(ticket,identity=identity),first)
        self.assertEqual(support.thread(self.env,ticket['id'])['status'],'in_progress')
        with self.assertRaises(HTTPException) as caught:self.queue(ticket,'Другой ответ',identity)
        self.assertEqual(caught.exception.status_code,409)
        row=support.thread(self.env,ticket['id'])
        support.update(self.env,ticket['id'],support.Update(status='resolved',revision=row['revision']))
        self.assertEqual(self.queue(ticket,identity=identity),first)
        with self.assertRaises(HTTPException):self.queue(ticket)
        self.settings['bot_token']='999999:other'
        with self.assertRaises(HTTPException) as caught:support.thread(self.env,ticket['id'])
        self.assertEqual(caught.exception.status_code,404)

    def test_delivery_reply_routing_and_reopen_stay_in_one_ticket(self):
        ticket=self.submit();outgoing=self.queue(ticket)
        with patch.object(support,'ready',return_value=True),patch.object(delivery.delivery,'telegram',return_value={'state':'sent','message_id':72}) as send:
            delivery.deliver(self.env);delivery.deliver(self.env)
        send.assert_called_once()
        payload=send.call_args.args[2]
        self.assertTrue(payload['reply_markup']['force_reply'])
        self.assertIn(ticket['id'][:8],payload['text'])
        self.assertEqual(support.get_message(self.env,ticket['id'],outgoing['id'])['state'],'sent')
        row=support.thread(self.env,ticket['id'])
        support.update(self.env,ticket['id'],support.Update(status='resolved',revision=row['revision']))
        request=uuid.uuid4().hex
        result=self.incoming('Всё ещё не работает',reply_to=72,request=request)
        self.assertEqual(self.incoming('Всё ещё не работает',reply_to=72,request=request),result)
        # Survives receipt pruning and cannot append a duplicate message.
        with support.database(self.env) as db:db.execute('DELETE FROM receipts')
        self.incoming('Всё ещё не работает',reply_to=72,request=request)
        thread=support.thread(self.env,ticket['id'])
        self.assertEqual(len(thread['messages']),3)
        self.assertEqual(thread['status'],'new')
        self.assertEqual(support.overview(self.env)['total'],1)
        self.assertFalse(self.incoming('Чужая заявка',reply_to=72,actor='33')['handled'])

    def test_uncertain_sends_are_not_repeated_and_hint_routes_reply(self):
        ticket=self.submit();outgoing=self.queue(ticket)
        with patch.object(support,'ready',return_value=True),patch.object(delivery.delivery,'telegram',return_value={'state':'unknown'}) as send:
            delivery.deliver(self.env);delivery.deliver(self.env)
        send.assert_called_once()
        self.assertEqual(support.get_message(self.env,ticket['id'],outgoing['id'])['state'],'unknown')
        self.incoming('Ответ на полученное сообщение',ticket_hint=ticket['id'][:8],reply_to=777)
        self.assertEqual(len(support.thread(self.env,ticket['id'])['messages']),3)
        self.assertTrue(self.incoming('Не моя заявка',actor='33',ticket_hint=ticket['id'][:8])['handled'])
        self.assertEqual(len(support.thread(self.env,ticket['id'])['messages']),3)

    def test_rate_limit_restart_recovery_and_blocked_delivery(self):
        ticket=self.submit();outgoing=self.queue(ticket)
        with patch.object(support,'ready',return_value=True),patch.object(delivery.delivery,'telegram',return_value={'state':'pending','retry_after':60}) as send:
            delivery.deliver(self.env);delivery.deliver(self.env)
        send.assert_called_once()
        with support.database(self.env) as db:db.execute("UPDATE messages SET state='sending' WHERE id=?",(outgoing['id'],))
        with patch.object(support,'ready',return_value=True),patch.object(delivery.delivery,'telegram') as send:
            delivery.deliver(self.env)
        send.assert_not_called()
        self.assertEqual(support.get_message(self.env,ticket['id'],outgoing['id'])['state'],'unknown')
        second=self.queue(ticket)
        contacts.save_profile(self.env,self.settings,'22',{'blocked':True})
        with patch.object(support,'ready',return_value=True),patch.object(delivery.delivery,'telegram') as send:
            delivery.deliver(self.env)
        send.assert_not_called()
        self.assertEqual(support.get_message(self.env,ticket['id'],second['id'])['state'],'cancelled')

    def test_conversation_expiry_and_paging(self):
        ticket=self.submit()
        self.dialog('/support open '+ticket['id'])
        with patch.object(support.time,'time',return_value=4000000000):
            self.assertTrue(support.pending_dialog(self.env,self.settings,'22'))
            self.assertIn('истёк',self.incoming('Личное сообщение')['text'])
        for n in range(52):self.queue(ticket,'Ответ '+str(n))
        page=support.thread(self.env,ticket['id'])
        older=support.thread(self.env,ticket['id'],page['before'])
        self.assertEqual(len(page['messages']),50)
        self.assertEqual(len(older['messages']),3)
        self.assertFalse({m['id'] for m in page['messages']}&{m['id'] for m in older['messages']})

    def test_download_bounded_fixed_origin_scoped_and_safe_image(self):
        self.dialog('/support new')
        image=b'\x89PNG\r\n\x1a\nsynthetic'
        preview=self.incoming('Скриншот',attachments=[{'file_id':'synthetic-file','name':'screen.png','mime':'image/png','size':len(image)}])
        self.dialog(preview['buttons'][0][0]['command'])
        ticket=support.overview(self.env)['items'][0];message=support.thread(self.env,ticket['id'])['messages'][0]
        real_client=httpx.Client
        metadata={'file_size':len(image),'file_path':'photos/file.png'}
        content=image;status=200;calls=[]
        def transport(request):
            calls.append(request)
            self.assertEqual(request.url.host,'api.telegram.org')
            if request.method=='POST':return httpx.Response(200,json={'ok':True,'result':metadata})
            return httpx.Response(status,content=content)
        def fetch():return delivery.download(self.env,ticket['id'],message['id'],0)
        with patch.object(delivery.httpx,'Client',side_effect=lambda **kw:real_client(transport=httpx.MockTransport(transport),**kw)):
            self.assertEqual(base64.b64decode(fetch()['data']),image)
            metadata['file_path']='../secret'
            with self.assertRaises(HTTPException):fetch()
            metadata['file_path']='photos/file.png'
            metadata['file_size']=support.MAX_FILE_BYTES+1
            with self.assertRaises(HTTPException) as caught:fetch()
            self.assertEqual(caught.exception.status_code,413)
            metadata['file_size']=len(image);content=b'X'*len(image)
            with self.assertRaises(HTTPException) as caught:fetch()
            self.assertEqual(caught.exception.status_code,422)
            content=b'X'*(support.MAX_FILE_BYTES+1)
            with self.assertRaises(HTTPException) as caught:fetch()
            self.assertEqual(caught.exception.status_code,413)
            status=302;content=b''
            with self.assertRaises(HTTPException):fetch()
            before=len(calls);self.settings['bot_token']='999999:other'
            with self.assertRaises(HTTPException):fetch()
            self.assertEqual(len(calls),before)

    def test_owner_routes_reject_anonymous_and_bot_credentials(self):
        ticket=self.submit();message=support.thread(self.env,ticket['id'])['messages'][0]['id']
        self.enterContext(patch.object(api,'DATA_DIR',self.root))
        client=TestClient(api.app)
        for headers in ({},{'Authorization':'Bearer synthetic-bot','X-MCP-Actor':'22'}):
            root='/api/assistant/support/'+ticket['id']
            self.assertEqual(client.get(root,headers=headers).status_code,401)
            self.assertEqual(client.get(root+'/messages/'+message,headers=headers).status_code,401)
            self.assertEqual(client.post(root+'/reply',headers=headers,json={'id':uuid.uuid4().hex,'text':'test'}).status_code,401)
            self.assertEqual(client.post(root+'/messages/'+message+'/attachments/0',headers=headers).status_code,401)

    def test_running_bot_routes_reply_album_to_ticket_before_ai_history(self):
        ticket=self.submit();outgoing=self.queue(ticket)
        with support.database(self.env) as db:db.execute("UPDATE messages SET state='sent',telegram_id=72 WHERE id=?",(outgoing['id'],))
        self.enterContext(patch.object(api,'DATA_DIR',self.root))
        self.addCleanup(api.app.dependency_overrides.clear)
        api.app.dependency_overrides[api.require_nodera_bot_transport]=lambda:self.settings
        gateway=TestClient(api.app);real_client=httpx.AsyncClient

        async def exercise():
            sent=asyncio.Queue();stage=0
            settings={**self.settings,'control_token':'synthetic','modules':{'nodera-bot':True,'ai-agent':True}}
            async def identify(settings,sender):
                bot.access_details.set({'permissions':['chat','memory','support_create','support_reply','support_attachments'],'products':[],'sections':{},'support_dialog':support.pending_dialog(api,settings,'22')})
                bot.profile_state.set('done')
                return True
            async def gateway_request(request):
                response=gateway.request(request.method,str(request.url),headers=dict(request.headers),content=request.content)
                return httpx.Response(response.status_code,json=response.json())
            async def telegram(settings,method,**payload):
                nonlocal stage
                if method=='getWebhookInfo':return {'url':''}
                if method=='getFile':return {'file_size':1024}
                if method=='getUpdates':
                    stage+=1
                    if stage==1:
                        parent={'message_id':72,'from':{'id':123456},'text':'Заявка №'+ticket['id'][:8]+'\nОтвет поддержки:\nПроверяем'}
                        return [{'update_id':n,'message':{'message_id':n,'from':{'id':22},'chat':{'id':22,'type':'private'},'media_group_id':'synthetic-album',
                            'caption':'Скриншот ошибки' if n==1 else '', 'photo':[{'file_id':'photo'+str(n),'file_size':1024,'width':100,'height':100}],
                            'reply_to_message':parent}} for n in (1,2)]
                    answer=await asyncio.wait_for(sent.get(),6)
                    self.assertIn('добавлено к заявке',answer['text'])
                    raise asyncio.CancelledError()
                if method=='sendMessage':await sent.put(payload);return {'message_id':900}
                return True
            with patch.dict(os.environ,{'STATE_DIRECTORY':str(self.root/'bot-runtime')}),patch.object(bot,'identify',identify),patch.object(bot,'bot_api',telegram), \
                    patch.object(bot,'campaign_update',AsyncMock(return_value=False)),patch.object(bot,'remember_incoming',AsyncMock()) as remember, \
                    patch.object(bot,'agent_request',AsyncMock(side_effect=AssertionError('Support reached AI'))) as ai, \
                    patch.object(bot.httpx,'AsyncClient',side_effect=lambda **kw:real_client(transport=httpx.MockTransport(gateway_request),**kw)):
                try:await asyncio.wait_for(bot.bot(settings),10)
                except asyncio.CancelledError:pass
                remember.assert_not_awaited();ai.assert_not_awaited()
        asyncio.run(exercise())
        thread=support.thread(self.env,ticket['id'])
        self.assertEqual(len(thread['messages']),3)
        self.assertEqual(len(thread['messages'][-1]['attachments']),2)
        self.assertEqual(support.overview(self.env)['total'],1)


class BotFilesTests(unittest.IsolatedAsyncioTestCase):
    async def test_reply_to_support_is_not_consumed_as_a_campaign_answer(self):
        detail=bot.access_details.set({'support_dialog':False})
        message={'message_id':10,'from':{'id':22},'chat':{'id':22,'type':'private'},'text':'Мой ответ',
                 'reply_to_message':{'message_id':72,'from':{'id':123456},'text':'Заявка №abcdef12\nОтвет поддержки:\nТекст'}}
        try:
            with patch.object(bot,'identify',AsyncMock(return_value=True)),patch.object(bot.httpx,'AsyncClient') as client:
                self.assertFalse(await bot.campaign_update({'bot_token':'123456:synthetic'},{'update_id':10,'message':message}))
                client.assert_not_called()
        finally:bot.access_details.reset(detail)

    async def test_support_document_limit_actual_metadata_and_reply_hint(self):
        settings={'bot_token':'123456:synthetic','control_token':'synthetic'}
        message={'document':{'file_id':'synthetic-file','file_name':'report.docx','file_size':support.MAX_FILE_BYTES},
                 'reply_to_message':{'message_id':72,'from':{'id':123456},'text':'Заявка №abcdef12\nОтвет поддержки:\nТекст'}}
        client=AsyncMock();client.post.return_value=types.SimpleNamespace(status_code=200,json=lambda:{'text':'Добавлено','handled':True})
        view=bot.command_view.set(None)
        try:
            with patch.object(bot,'bot_api',AsyncMock(return_value={'file_size':support.MAX_FILE_BYTES})) as telegram,patch.object(bot.httpx,'AsyncClient') as factory:
                factory.return_value.__aenter__.return_value=client
                self.assertEqual(await bot.support_reply(settings,{'id':22},'',messages=[message]),'Добавлено')
                payload=client.post.call_args.kwargs['json']
                self.assertEqual(payload['attachments'][0]['size'],support.MAX_FILE_BYTES)
                self.assertEqual(payload['reply_to'],72)
                self.assertEqual(payload['ticket_hint'],'abcdef12')
                client.post.reset_mock();telegram.return_value={'file_size':support.MAX_FILE_BYTES+1}
                self.assertIn('10 МБ',await bot.support_reply(settings,{'id':22},'',messages=[message]))
                client.post.assert_not_awaited()
                message['document']['file_size']=support.MAX_FILE_BYTES+1;telegram.reset_mock()
                self.assertIn('10 МБ',await bot.support_reply(settings,{'id':22},'',messages=[message]))
                telegram.assert_not_awaited()
        finally:bot.command_view.reset(view)

    async def test_support_photo_limit_does_not_change_ai_file_limit(self):
        photo={'photo':[{'file_id':'photo','file_size':3*1024*1024,'width':100,'height':100}]}
        self.assertEqual(bot.message_file(photo,support.MAX_FILE_BYTES)['file_id'],'photo')
        with self.assertRaises(bot.AttachmentError):bot.message_file(photo)
