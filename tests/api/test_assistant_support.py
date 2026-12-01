import asyncio
import os
import tempfile
import types
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from fastapi import HTTPException
from fastapi.testclient import TestClient
from tests.api.support import api, load_module
import assistant_contacts as contacts
import assistant_control as control
import assistant_support as support
import assistant_bot_history as history

bot = load_module('support_test_bot', 'protocol-images/nodera-bot/bot.py')


class SupportTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = types.SimpleNamespace(DATA_DIR=self.root)
        self.settings = {'bot_token': '123456:synthetic', 'accounts': [{'telegram_id':22,'role':'user'},{'telegram_id':33,'role':'user'}]}
        self.enterContext(patch.object(control, 'read', side_effect=lambda _: self.settings))
        contacts.save_profile(self.env, self.settings, '22', {'snapshot': {'name': 'Мария', 'username': 'maria'}})

    def dialog(self, text, actor='22', request=None):
        return support.dialog(self.env, self.settings, actor, text, request or uuid.uuid4().hex)

    def submit(self, text='Не подключается VPN на телефоне'):
        self.dialog('/support new')
        preview = self.dialog(text)
        self.dialog(preview['buttons'][0][0]['command'])
        return support.overview(self.env)['items'][0]

    def test_preview_confirm_persistence_and_no_duplicate_after_retry(self):
        self.dialog('/support new')
        preview = self.dialog('Не подключается VPN на телефоне')
        self.assertEqual(support.overview(self.env)['total'], 0)
        request = uuid.uuid4().hex
        command = preview['buttons'][0][0]['command']
        result = self.dialog(command, request=request)
        self.assertEqual(self.dialog(command, request=request), result)
        self.dialog(command)  # The old button, delivered as a new Telegram update.
        inbox = support.overview(self.env)
        self.assertEqual(inbox['total'], 1)
        ticket = inbox['items'][0]
        self.assertEqual(ticket['name'], 'Мария')
        self.assertEqual(ticket['status'], 'new')
        self.assertFalse(support.pending_dialog(self.env, self.settings, '22'))
        self.assertIn(ticket['id'][:8], self.dialog('/support')['text'])
        # A fresh connection reads the same ticket; private text is absent from the SQLite file.
        self.assertEqual(support.overview(self.env)['items'][0]['text'], ticket['text'])
        raw = (control.directory(self.env) / 'support' / 'tickets.sqlite3').read_bytes()
        self.assertNotIn(ticket['text'].encode(), raw)

    def test_edit_invalidates_old_button_and_cancel_never_submits(self):
        self.dialog('/support new')
        first = self.dialog('Первый текст')['buttons'][0][0]['command']
        second = self.dialog('Второй текст')['buttons'][0][0]['command']
        self.dialog(first)
        self.assertEqual(support.overview(self.env)['total'], 0)
        self.dialog('/support cancel')
        self.dialog(second)
        self.assertEqual(support.overview(self.env)['total'], 0)

    def test_draft_and_preview_are_excluded_from_ai_history(self):
        self.dialog('/support new')
        self.dialog('Личное описание проблемы')
        with patch.object(history, 'enabled', return_value=True):
            for role in ('user', 'assistant'):
                message = history.Message(message_id=100, role=role, text='Личное описание проблемы', date=1)
                self.assertEqual(history.append(self.env, self.settings, '22', message), {'stored': False})
        self.assertFalse(history.path(self.env, self.settings, '22').exists())

    def test_actor_and_bot_scope_token_rotation_and_revision_conflict(self):
        ticket = self.submit()
        self.assertNotIn(ticket['id'][:8], self.dialog('/support', actor='33')['text'])
        support.update(self.env, ticket['id'], support.Update(status='in_progress', revision=1))
        with self.assertRaises(HTTPException) as caught:
            support.update(self.env, ticket['id'], support.Update(status='resolved', revision=1))
        self.assertEqual(caught.exception.status_code, 409)
        self.settings['bot_token'] = '123456:rotated'
        self.assertIn('В работе', self.dialog('/support')['text'])
        self.assertEqual(support.overview(self.env, 'in_progress', 'телефоне')['total'], 1)
        self.settings['bot_token'] = '654321:other-bot'
        self.assertEqual(support.overview(self.env)['total'], 0)
        with self.assertRaises(HTTPException) as caught:
            support.update(self.env, ticket['id'], support.Update(status='resolved', revision=2))
        self.assertEqual(caught.exception.status_code, 404)

    def test_inbox_paginates_and_searches_encrypted_history(self):
        with support.database(self.env) as db:
            for index in range(55):
                identity = f'{index:032x}'
                content = {'name': 'Мария', 'username': 'maria', 'text': 'Проблема ' + str(index)}
                db.execute('INSERT INTO tickets VALUES(?,?,?,?,?,?,?,?)', (identity, support.scope(self.settings), '22', support.seal(self.env, identity, content), 'resolved', 1, index, index))
        with patch.object(support, 'public', wraps=support.public) as decrypt:
            page = support.overview(self.env, 'resolved', offset=50)
            self.assertEqual(page['total'], 55)
            self.assertEqual(len(page['items']), 5)
            self.assertEqual(decrypt.call_count, 5)
        self.assertEqual(support.overview(self.env, search='пРОБЛЕМА 54')['total'], 1)
        self.assertEqual(support.overview(self.env, 'new')['total'], 0)

    def test_expiry_blocking_limit_and_conflicting_receipt(self):
        request = uuid.uuid4().hex
        self.dialog('/support new', request=request)
        with self.assertRaises(HTTPException): self.dialog('/support cancel', request=request)
        with patch.object(support.time, 'time', return_value=4000000000):
            self.assertTrue(support.pending_dialog(self.env, self.settings, '22'))
            expired_request = uuid.uuid4().hex
            expired = self.dialog('Проблема', request=expired_request)
            self.assertIn('истёк', expired['text'])
            self.assertTrue(support.pending_dialog(self.env, self.settings, '22'))
            self.assertEqual(self.dialog('Проблема', request=expired_request), expired)
            self.dialog('/support cancel')
            self.assertFalse(support.pending_dialog(self.env, self.settings, '22'))
        for _ in range(10): self.submit()
        self.dialog('/support new')
        command = self.dialog('Ещё проблема')['buttons'][0][0]['command']
        with self.assertRaises(HTTPException) as caught: self.dialog(command)
        self.assertEqual(caught.exception.status_code, 409)
        contacts.save_profile(self.env, self.settings, '22', {'blocked': True})
        with self.assertRaises(HTTPException) as caught: self.dialog('/support')
        self.assertEqual(caught.exception.status_code, 403)

    def test_api_authentication_bot_input_and_admin_transition(self):
        self.enterContext(patch.object(api, 'DATA_DIR', self.root))
        self.addCleanup(api.app.dependency_overrides.clear)
        client = TestClient(api.app)
        for headers in ({}, {'Authorization': 'Bearer synthetic-bot', 'X-MCP-Actor': '22'}):
            self.assertEqual(client.get('/api/assistant/support', headers=headers).status_code, 401)
            self.assertEqual(client.patch('/api/assistant/support/' + 'a' * 32, json={'revision': 1, 'status': 'resolved'}, headers=headers).status_code, 401)
        api.app.dependency_overrides[api.require_nodera_bot_transport] = lambda: self.settings
        headers = {'X-MCP-Actor': '22'}
        def command(text):
            return client.post('/api/assistant/bot-command', headers=headers, json={'command': text, 'request_id': uuid.uuid4().hex})
        self.assertEqual(command('/support new').status_code, 200)
        preview = client.post('/api/assistant/bot-support', headers=headers, json={'text': 'Сбой подключения', 'request_id': uuid.uuid4().hex})
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(command(preview.json()['buttons'][0][0]['command']).status_code, 200)
        api.app.dependency_overrides[api.require_token] = lambda: None
        ticket = client.get('/api/assistant/support').json()['items'][0]
        response = client.patch('/api/assistant/support/' + ticket['id'], json={'revision': 1, 'status': 'resolved'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('Решена', command('/support').json()['text'])

    def test_running_bot_composes_and_confirms_ticket_through_real_gateway(self):
        self.enterContext(patch.object(api, 'DATA_DIR', self.root))
        self.addCleanup(api.app.dependency_overrides.clear)
        api.app.dependency_overrides[api.require_nodera_bot_transport] = lambda: self.settings
        gateway = TestClient(api.app)
        real_client = httpx.AsyncClient

        async def exercise():
            sent = asyncio.Queue()
            stage = 0
            settings = {**self.settings, 'control_token': 'synthetic', 'modules': {'nodera-bot': True, 'ai-agent': False}}

            async def identify(settings, sender):
                bot.access_details.set({'permissions': ['support_create','support_reply','support_attachments'], 'products': [], 'sections': {},
                                        'support_dialog': support.pending_dialog(api, settings, str(sender['id']))})
                bot.profile_state.set('done')
                return False

            async def gateway_request(request):
                response = gateway.request(request.method, str(request.url), headers=dict(request.headers), content=request.content)
                return httpx.Response(response.status_code, json=response.json())

            async def telegram(settings, method, **payload):
                nonlocal stage
                if method == 'getWebhookInfo': return {'url': ''}
                if method == 'getUpdates':
                    stage += 1
                    if stage == 1:
                        message = {'text': '/support new'}
                    else:
                        reply = await asyncio.wait_for(sent.get(), 5)
                        if stage == 2:
                            self.assertIn('Опишите проблему', reply['text'])
                            message = {'text': 'Не работает подключение на Android'}
                        elif stage == 3:
                            self.assertIn('Проверьте заявку', reply['text'])
                            key = reply['reply_markup']['inline_keyboard'][0][0]['callback_data']
                            return [{'update_id': stage, 'callback_query': {'id': 'callback', 'from': {'id': 22}, 'data': key,
                                'message': {'message_id': 900, 'from': {'id': 123456}, 'chat': {'id': 22, 'type': 'private'}}}}]
                        else:
                            self.assertIn('принята', reply['text'])
                            raise asyncio.CancelledError()
                    return [{'update_id': stage, 'message': {**message, 'message_id': stage, 'from': {'id': 22}, 'chat': {'id': 22, 'type': 'private'}}}]
                if method in ('sendMessage', 'editMessageText'):
                    await sent.put(payload)
                    return {'message_id': 900}
                return True

            with patch.dict(os.environ, {'STATE_DIRECTORY': str(self.root / 'bot-runtime')}), \
                    patch.object(bot, 'identify', identify), patch.object(bot, 'bot_api', telegram), \
                    patch.object(bot.httpx, 'AsyncClient', side_effect=lambda **kwargs: real_client(transport=httpx.MockTransport(gateway_request), **kwargs)), \
                    patch.object(bot, 'agent_request', AsyncMock(side_effect=AssertionError('Ticket reached AI'))):
                try:
                    await asyncio.wait_for(bot.bot(settings), 12)
                except asyncio.CancelledError:
                    pass
            self.assertEqual(stage, 4)

        asyncio.run(exercise())
        inbox = support.overview(self.env)
        self.assertEqual(inbox['total'], 1)
        self.assertEqual(inbox['items'][0]['text'], 'Не работает подключение на Android')


class BotSupportTests(unittest.IsolatedAsyncioTestCase):
    async def test_support_draft_keeps_text_replies_out_of_campaign_answers(self):
        detail = bot.access_details.set({'support_dialog': True})
        try:
            message = {'chat': {'id': 22, 'type': 'private'}, 'from': {'id': 22}, 'text': 'Проблема с сетью',
                       'reply_to_message': {'message_id': 123, 'from': {'id': 123456}}}
            with patch.object(bot, 'identify', AsyncMock(return_value=False)), patch.object(bot.httpx, 'AsyncClient') as client:
                self.assertFalse(await bot.campaign_update({'bot_token': '123456:synthetic'}, {'update_id': 1, 'message': message}))
                client.assert_not_called()
        finally:
            bot.access_details.reset(detail)

    async def test_guest_support_text_uses_ticket_endpoint_without_ai(self):
        detail = bot.access_details.set({'permissions': ['support_create','support_reply'], 'sections': {}, 'support_dialog': True})
        view = bot.command_view.set(None)
        client = AsyncMock()
        client.post.return_value = types.SimpleNamespace(status_code=200, json=lambda: {'text': 'Проверьте заявку', 'buttons': []})
        try:
            with patch.object(bot.httpx, 'AsyncClient') as factory, patch.object(bot, 'agent_request', AsyncMock()) as ai:
                factory.return_value.__aenter__.return_value = client
                answer = await bot.scoped_reply({'control_token': 'synthetic'}, {'id': 22}, 'Не работает сеть', False)
                self.assertEqual(answer, 'Проверьте заявку')
                self.assertTrue(client.post.call_args.args[0].endswith('/bot-support'))
                ai.assert_not_awaited()
        finally:
            bot.access_details.reset(detail); bot.command_view.reset(view)

    async def test_support_command_is_available_to_guest_and_menu_exits_draft(self):
        detail = bot.access_details.set({'permissions': ['support_create','support_reply'], 'sections': {}, 'support_dialog': True})
        view = bot.command_view.set(None)
        try:
            with patch.object(bot, 'server_command', AsyncMock(return_value='Техподдержка')) as command:
                self.assertEqual(await bot.scoped_reply({}, {'id': 22}, '/support', False), 'Техподдержка')
                await bot.scoped_reply({}, {'id': 22}, '/menu', False)
                self.assertEqual(command.await_args.args[-1], '/support cancel')
                actions = {}
                markup = bot.inline_keyboard_content('Меню', '/menu', False, actions)
                self.assertTrue(any(item['text'] == 'Техподдержка' for row in markup['inline_keyboard'] for item in row))
        finally:
            bot.access_details.reset(detail); bot.command_view.reset(view)
