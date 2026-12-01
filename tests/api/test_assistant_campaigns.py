import copy
import json
import tempfile
import threading
import types
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from tests.api.support import api, load_module
import assistant_campaigns as campaigns
import assistant_campaign_delivery as delivery
import assistant_contacts as contacts
import assistant_control as control
import assistant_campaign_schedule as schedules

bot=load_module('campaign_test_bot','protocol-images/nodera-bot/bot.py')


def question(kind='choice'):
    return {'kind':kind,'text':'Как работает подключение?','options':['Хорошо','Плохо'] if kind=='choice' else [],'multiple':False}


class CampaignReadinessTests(unittest.TestCase):
    def test_real_runtime_version_check_and_owner_list(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);env=types.SimpleNamespace(DATA_DIR=root)
            settings={'bot_token':'123456:synthetic','modules':{'nodera-bot':True},'accounts':[]}
            with patch.object(control,'read',return_value=settings),patch.object(control,'runtime_directory',return_value=root),patch.object(control,'runtime_ready',return_value=True):
                for version,expected in [('1.25.11',False),('1.25.12',True),('1.26.0',True),('invalid',False)]:
                    with self.subTest(version=version):
                        (root/'version').write_text(version)
                        self.assertIs(campaigns.ready(settings),expected)
                        self.assertIs(campaigns.overview(env)['ready'],expected)
                (root/'version').unlink()
                self.assertFalse(campaigns.ready(settings))


class CampaignTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env=types.SimpleNamespace(DATA_DIR=self.root)
        self.settings={'bot_token':'123456:synthetic-secret','modules':{'nodera-bot':True},'accounts':[
            {'telegram_id':11,'role':'owner','name':'Владелец'}, {'telegram_id':22,'role':'user','name':'Пользователь','mihomo_profile_id':'profile'},
            {'telegram_id':33,'role':'user'}, {'telegram_id':44,'role':'user'}, {'telegram_id':55,'role':'user'}]}
        self.profiles={str(i):{'snapshot':{'telegram_id':i,'seen_at':1,'name':str(i)}} for i in [11,22,33,55,66]}
        self.profiles['33']['blocked']=True;self.profiles['55']['notices_disabled']=True
        self.now=1800000000.;self.calls=[];self.sequence=100;self.responses=[]
        self.enterContext(patch.object(control,'read',side_effect=lambda _:self.settings))
        self.enterContext(patch.object(campaigns,'ready',return_value=True))
        self.enterContext(patch.object(contacts,'profiles',side_effect=lambda *_:copy.deepcopy(self.profiles)))
        self.enterContext(patch.object(contacts,'observed',return_value=[]))
        self.enterContext(patch.object(contacts,'profile',side_effect=lambda _,settings,actor:copy.deepcopy(self.profiles.get(str(actor),{}))))
        self.enterContext(patch.object(contacts,'save_profile',side_effect=lambda _,settings,actor,value:self.profiles.__setitem__(actor,copy.deepcopy(value))))
        self.enterContext(patch.object(campaigns.time,'time',side_effect=lambda:self.now))
        self.sender=self.enterContext(patch.object(delivery,'telegram',side_effect=self.send))

    def send(self, token, method, payload):
        self.calls.append((token,method,payload));self.sequence+=1
        if self.responses:return self.responses.pop(0)
        return {'state':'sent','message_id':self.sequence,'poll_id':str(self.sequence) if method=='sendPoll' else None}

    def draft(self, kind='message', audience=None, questions=None):
        return campaigns.Draft(id=uuid.uuid4().hex,kind=kind,title='Важное сообщение',text='Секретный текст объявления',
            audience=audience or {'mode':'selected','ids':[22]},questions=questions if questions is not None else [] if kind=='message' else [question()])

    def launch(self, draft=None):
        saved=campaigns.save(self.env,draft or self.draft())
        preview=campaigns.preview(self.env,saved['id'],campaigns.Revision(revision=saved['revision']))
        result=campaigns.launch(self.env,saved['id'],campaigns.Launch(revision=saved['revision'],confirmation=preview['confirmation']))
        return result,preview

    def drain(self, count=20):
        for _ in range(count):
            self.now+=2;delivery.deliver(self.env)

    def rows(self, identity):
        with campaigns.database(self.env) as db:return [dict(row) for row in db.execute('SELECT * FROM deliveries WHERE campaign=? ORDER BY step',(identity,))]

    def event(self, **values):
        return campaigns.receive(self.env,self.settings,'22',campaigns.Event(**values))

    def test_validates_poll_survey_lengths_and_explicit_selection(self):
        for change in [{'text':' '},{'kind':'poll','questions':[question('text')]},{'kind':'survey','questions':[]},
                       {'audience':{'mode':'selected','ids':[]}},{'questions':[question()]},
                       {'title':'😀'*120,'text':'😀'*1800}]:
            with self.subTest(change=change),self.assertRaises(ValidationError):campaigns.Draft.model_validate({**self.draft().model_dump(),**change})
        for change in [{'options':['Да','Да']},{'options':['a']},{'options':['😀'*51,'Нет']},{'text':'😀'*151}]:
            with self.assertRaises(ValidationError):campaigns.Question.model_validate({**question(),**change})
        with self.assertRaises(ValidationError):campaigns.Audience(mode='selected',ids=[True])

    def test_preview_filters_contact_proof_blocks_optouts_and_subscription_members(self):
        saved=campaigns.save(self.env,self.draft(audience={'mode':'all'}))
        preview=campaigns.preview(self.env,saved['id'],campaigns.Revision(revision=1))
        self.assertEqual({r['telegram_id'] for r in preview['recipients']},{11,22})
        self.assertEqual({r['excluded_reason'] for r in preview['excluded']},{'blocked','muted','not_started','guest'})
        saved=campaigns.save(self.env,self.draft(audience={'mode':'subscribers'}))
        self.assertEqual([r['telegram_id'] for r in campaigns.preview(self.env,saved['id'],campaigns.Revision(revision=1))['recipients']],[22])
        self.sender.assert_not_called()

    def test_save_launch_and_repeated_launch_are_idempotent_and_content_is_encrypted(self):
        draft=self.draft();saved=campaigns.save(self.env,draft)
        self.assertEqual(campaigns.save(self.env,draft)['revision'],saved['revision'])
        preview=campaigns.preview(self.env,draft.id,campaigns.Revision(revision=1))
        payload=campaigns.Launch(revision=1,confirmation=preview['confirmation'])
        campaigns.launch(self.env,draft.id,payload);campaigns.launch(self.env,draft.id,payload)
        self.assertEqual(len(self.rows(draft.id)),1)
        self.drain();self.assertEqual(len(self.calls),1)
        self.assertEqual(campaigns.detail(self.env,draft.id)['state'],'completed')
        raw=(campaigns.folder(self.env)/'campaigns.sqlite3').read_bytes()
        self.assertNotIn(draft.text.encode(),raw);self.assertNotIn(draft.title.encode(),raw)

    def test_preview_revision_audience_and_expiry_are_checked_again_at_send(self):
        saved=campaigns.save(self.env,self.draft());p=campaigns.preview(self.env,saved['id'],campaigns.Revision(revision=1))
        self.profiles['22']['notices_disabled']=True
        with self.assertRaises(HTTPException):campaigns.launch(self.env,saved['id'],campaigns.Launch(revision=1,confirmation=p['confirmation']))
        self.profiles['22']['notices_disabled']=False;self.now+=601
        with self.assertRaises(HTTPException):campaigns.launch(self.env,saved['id'],campaigns.Launch(revision=1,confirmation=p['confirmation']))
        p=campaigns.preview(self.env,saved['id'],campaigns.Revision(revision=1))
        edited=campaigns.Draft.model_validate({**{k:saved[k] for k in campaigns.Draft.model_fields},'text':'Изменённый текст'})
        campaigns.save(self.env,edited)
        with self.assertRaises(HTTPException):campaigns.launch(self.env,saved['id'],campaigns.Launch(revision=1,confirmation=p['confirmation']))
        self.sender.assert_not_called()

    def test_unknown_and_abandoned_inflight_are_not_retried_but_429_is(self):
        row,_=self.launch();self.responses=[{'state':'unknown'}];self.drain(3)
        self.assertEqual(self.rows(row['id'])[0]['state'],'unknown');self.assertEqual(len(self.calls),1)
        row,_=self.launch()
        with campaigns.database(self.env) as db:db.execute("UPDATE deliveries SET state='sending' WHERE campaign=?",(row['id'],))
        self.drain(2);self.assertEqual(self.rows(row['id'])[0]['state'],'unknown');self.assertEqual(len(self.calls),1)
        row,_=self.launch();self.responses=[{'state':'pending','retry_after':30}]
        self.now+=2;delivery.deliver(self.env);count=len(self.calls)
        self.now+=10;delivery.deliver(self.env);self.assertEqual(len(self.calls),count)
        self.now+=30;delivery.deliver(self.env);self.assertEqual(self.rows(row['id'])[0]['state'],'sent')

    def test_frozen_audience_live_block_and_bot_identity_changes(self):
        row,_=self.launch();self.profiles['22']['blocked']=True;self.drain()
        self.assertEqual(self.rows(row['id'])[0]['state'],'skipped');self.sender.assert_not_called()
        self.profiles['22']['blocked']=False;row,_=self.launch()
        self.settings['bot_token']='999999:another-bot';self.drain()
        self.assertEqual(self.rows(row['id'])[0]['state'],'cancelled');self.sender.assert_not_called()

    def test_same_bot_token_rotation_keeps_the_campaign_and_receivers(self):
        row,_=self.launch();self.settings['bot_token']='123456:rotated-secret';self.drain()
        self.assertEqual(self.calls[0][0],self.settings['bot_token'])
        self.assertEqual(campaigns.detail(self.env,row['id'])['delivery_counts']['sent'],1)

    def test_poll_answer_is_bound_to_recipient_revoting_and_retraction_replace_counts(self):
        row,_=self.launch(self.draft('poll'));self.drain()
        sent=next(x for x in self.rows(row['id']) if x['step']==0)
        event=campaigns.Event(kind='poll',poll_id=sent['poll_id'],option_ids=[0],update_id=100)
        campaigns.receive(self.env,self.settings,'11',event)
        self.assertEqual(campaigns.detail(self.env,row['id'])['respondents'],0)
        self.event(**event.model_dump());self.event(**event.model_dump())
        self.assertEqual(campaigns.detail(self.env,row['id'])['results'][0]['counts'],[1,0])
        self.event(kind='poll',poll_id=sent['poll_id'],option_ids=[1],update_id=101)
        self.assertEqual(campaigns.detail(self.env,row['id'])['results'][0]['counts'],[0,1])
        self.event(kind='poll',poll_id=sent['poll_id'],option_ids=[],update_id=102)
        self.assertEqual(campaigns.detail(self.env,row['id'])['respondents'],0)
        with self.assertRaises(HTTPException):self.event(kind='poll',poll_id=sent['poll_id'],option_ids=[8],update_id=103)

    def test_survey_advances_once_and_text_edits_are_private_and_bound_to_own_answer(self):
        row,_=self.launch(self.draft('survey',questions=[question(),question('text')]))
        self.drain();self.assertEqual(len(self.rows(row['id'])),2)
        poll=next(x for x in self.rows(row['id']) if x['step']==0)
        payload={'kind':'poll','poll_id':poll['poll_id'],'option_ids':[0],'update_id':300}
        self.event(**payload);self.event(**payload);self.drain()
        self.assertEqual(len(self.rows(row['id'])),3)
        text=next(x for x in self.rows(row['id']) if x['step']==1)
        self.assertFalse(self.event(kind='reply',reply_to=text['message_id']+1,text='Не этот вопрос',update_id=301)['handled'])
        self.event(kind='reply',reply_to=text['message_id'],message_id=777,text='Личный ответ анкеты',update_id=302)
        self.event(kind='reply',reply_to=text['message_id'],message_id=778,text='Второе сообщение',update_id=303)
        self.event(kind='reply',reply_to=text['message_id'],message_id=777,text='Исправленный личный ответ',update_id=304,edited=True)
        result=campaigns.detail(self.env,row['id'])
        self.assertEqual(result['completed_responses'],1)
        self.assertEqual(result['answers'][1]['answer'],'Исправленный личный ответ')
        self.assertNotIn('Личный ответ'.encode(),(campaigns.folder(self.env)/'campaigns.sqlite3').read_bytes())

    def test_answer_racing_send_ack_is_applied_after_poll_identity_is_known(self):
        row,_=self.launch(self.draft('survey',questions=[question(),question('text')]))
        def race(token,method,payload):
            if method=='sendPoll':
                self.event(kind='poll',poll_id='race-poll',option_ids=[1],update_id=400)
                return {'state':'sent','message_id':900,'poll_id':'race-poll'}
            return self.send(token,method,payload)
        self.sender.side_effect=race;self.drain()
        result=campaigns.detail(self.env,row['id'])
        self.assertEqual(result['results'][0]['counts'],[0,1]);self.assertEqual(len(self.rows(row['id'])),3)

    def test_close_cancels_unsent_stops_native_polls_and_rejects_late_votes(self):
        row,_=self.launch(self.draft('poll'));self.drain()
        poll=next(x for x in self.rows(row['id']) if x['step']==0)
        campaigns.close(self.env,row['id']);self.drain()
        self.assertTrue(any(call[1]=='stopPoll' for call in self.calls))
        self.event(kind='poll',poll_id=poll['poll_id'],option_ids=[0],update_id=500)
        self.assertEqual(campaigns.detail(self.env,row['id'])['respondents'],0)
        campaigns.remove(self.env,row['id'])
        with self.assertRaises(HTTPException):campaigns.detail(self.env,row['id'])

    def test_unsubscribe_is_ordered_and_prevents_future_steps(self):
        row,_=self.launch()
        self.event(kind='preference',enabled=False,update_id=600)
        self.event(kind='preference',enabled=True,update_id=599)
        self.assertTrue(self.profiles['22']['notices_disabled']);self.drain();self.sender.assert_not_called()
        self.assertEqual(self.rows(row['id'])[0]['state'],'cancelled')

    def test_lost_or_tampered_key_never_creates_a_replacement_or_sends(self):
        row,_=self.launch();key=control.directory(self.env)/'.privacy-key';original=key.read_bytes();key.unlink()
        with self.assertRaises(HTTPException):campaigns.detail(self.env,row['id'])
        with self.assertRaises(HTTPException):campaigns.save(self.env,self.draft())
        self.assertFalse(key.exists());key.write_bytes(b'x'*32)
        with self.assertRaises(ValueError):campaigns.detail(self.env,row['id'])
        key.write_bytes(original);self.assertEqual(campaigns.detail(self.env,row['id'])['title'],row['title'])

    def test_parallel_workers_cannot_claim_the_same_delivery(self):
        row,_=self.launch();threads=[threading.Thread(target=delivery.deliver,args=(self.env,)) for _ in range(8)]
        for thread in threads:thread.start()
        for thread in threads:thread.join()
        self.assertEqual(len(self.calls),1);self.assertEqual(self.rows(row['id'])[0]['state'],'sent')

    def test_opt_out_during_poll_send_closes_the_in_flight_poll(self):
        row,_=self.launch(self.draft('poll'));self.drain(1)
        original=self.send
        def send_and_opt_out(token,method,payload):
            result=original(token,method,payload)
            if method=='sendPoll':self.event(kind='preference',update_id=999,enabled=False)
            return result
        self.sender.side_effect=send_and_opt_out
        self.drain(1)
        self.assertEqual(self.rows(row['id'])[1]['close_state'],'pending')
        self.drain(1)
        self.assertEqual(self.calls[-1][1],'stopPoll')

    def test_draft_without_configured_bot_is_adopted_on_configuration(self):
        self.settings['bot_token']=''
        saved=campaigns.save(self.env,self.draft())
        self.settings['bot_token']='123456:new-secret'
        self.assertEqual(campaigns.overview(self.env)['items'][0]['id'],saved['id'])
        preview=campaigns.preview(self.env,saved['id'],campaigns.Revision(revision=saved['revision']))
        self.assertEqual([item['telegram_id'] for item in preview['recipients']],[22])

    def test_owner_endpoints_reject_bot_bearer_and_anonymous_access(self):
        self.enterContext(patch.object(api,'DATA_DIR',self.root))
        client=TestClient(api.app)
        for headers in [{},{'Authorization':'Bearer synthetic-owner-token','X-MCP-Actor':'11'}]:
            self.assertEqual(client.get('/api/assistant/campaigns',headers=headers).status_code,401)
            self.assertEqual(client.post('/api/assistant/campaigns',json=self.draft().model_dump(),headers=headers).status_code,401)
            path='/api/assistant/campaigns/'+'a'*32+'/schedule'
            self.assertEqual(client.post(path,json={'revision':1,'confirmation':'a'*32,
                'schedule':{'mode':'daily','first_at':int(self.now+60),'timezone':'UTC'}},headers=headers).status_code,401)
            self.assertEqual(client.request('DELETE',path,json={'revision':1},headers=headers).status_code,401)
        api.app.dependency_overrides[api.require_token]=lambda:None
        self.addCleanup(api.app.dependency_overrides.clear)
        self.assertEqual(client.get('/api/assistant/campaigns').status_code,200)

    def reusable(self, **changes):
        draft=self.draft(**changes).model_copy(update={'reusable':True})
        saved=campaigns.save(self.env,draft)
        preview=campaigns.preview(self.env,saved['id'],campaigns.Revision(revision=saved['revision']))
        return saved, campaigns.Launch(revision=saved['revision'],confirmation=preview['confirmation'])

    def schedule(self, saved, launch, **changes):
        return schedules.configure(self.env,saved['id'],schedules.Configure(**launch.model_dump(),
            schedule={'mode':'daily','first_at':int(self.now+60),'timezone':'UTC',**changes}))

    def test_reusable_launches_are_independent_and_lost_response_retry_does_not_duplicate(self):
        saved,launch=self.reusable(kind='poll',questions=[question()])
        first=campaigns.launch(self.env,saved['id'],launch)
        again=campaigns.launch(self.env,saved['id'],launch)
        self.assertEqual(first['id'],again['id'])
        self.assertNotEqual(first['id'],saved['id'])
        self.assertEqual(first['source_id'],saved['id'])
        self.assertFalse(first['reusable'])
        self.assertEqual(campaigns.detail(self.env,saved['id'])['state'],'draft')
        preview=campaigns.preview(self.env,saved['id'],campaigns.Revision(revision=1))
        second=campaigns.launch(self.env,saved['id'],campaigns.Launch(revision=1,confirmation=preview['confirmation']))
        self.assertNotEqual(first['id'],second['id'])
        self.assertEqual(campaigns.detail(self.env,saved['id'])['run_count'],2)
        self.drain(10)
        polls=[row for row in self.rows(first['id']) if row['step']==0]
        self.event(kind='poll',update_id=918,poll_id=polls[0]['poll_id'],option_ids=[0])
        self.assertEqual(campaigns.detail(self.env,first['id'])['respondents'],1)
        self.assertEqual(campaigns.detail(self.env,second['id'])['respondents'],0)

    def test_once_schedule_is_durable_idempotent_and_does_not_send_early(self):
        saved,launch=self.reusable()
        first=self.schedule(saved,launch,mode='once')
        second=self.schedule(saved,launch,mode='once')
        self.assertEqual(first['schedule'],second['schedule'])
        with self.assertRaises(HTTPException):campaigns.launch(self.env,saved['id'],launch)
        self.assertEqual(self.calls,[])
        delivery.deliver(self.env)
        self.assertEqual(campaigns.detail(self.env,saved['id'])['run_count'],0)
        self.now+=61
        self.drain(2)
        source=campaigns.detail(self.env,saved['id'])
        self.assertFalse(source['schedule']['enabled'])
        self.assertIsNone(source['schedule']['next_at'])
        self.assertEqual(source['run_count'],1)
        self.assertEqual(len(self.calls),1)
        self.drain(2)
        self.assertEqual(len(self.calls),1)

    def test_removing_run_history_cannot_turn_a_lost_response_retry_into_another_send(self):
        saved,launch=self.reusable()
        run=campaigns.launch(self.env,saved['id'],launch)
        self.drain(2)
        campaigns.remove(self.env,run['id'])
        with self.assertRaises(HTTPException):campaigns.launch(self.env,saved['id'],launch)
        self.drain(2)
        self.assertEqual(len(self.calls),1)
        preview=campaigns.preview(self.env,saved['id'],campaigns.Revision(revision=1))
        new=campaigns.launch(self.env,saved['id'],campaigns.Launch(revision=1,confirmation=preview['confirmation']))
        self.assertNotEqual(run['id'],new['id'])
        self.drain(2)
        self.assertEqual(len(self.calls),2)

    def test_daily_schedule_skips_missed_slots_and_refreshes_the_audience(self):
        saved,launch=self.reusable(audience={'mode':'subscribers'})
        self.schedule(saved,launch)
        self.now+=3*86400+60
        self.drain(1)
        source=campaigns.detail(self.env,saved['id'])
        self.assertEqual(source['run_count'],1)
        self.assertGreater(source['schedule']['next_at'],self.now)
        self.profiles['22']['notices_disabled']=True
        self.settings['accounts'].append({'telegram_id':66,'mihomo_profile_id':'new-profile'})
        self.now=source['schedule']['next_at']
        self.drain(2)
        self.assertEqual(campaigns.detail(self.env,saved['id'])['run_count'],2)
        self.assertEqual([call[2]['chat_id'] for call in self.calls],[22,66])

    def test_schedule_pause_survives_reload_and_protects_active_definition(self):
        saved,launch=self.reusable()
        scheduled=self.schedule(saved,launch)
        with self.assertRaises(HTTPException):
            campaigns.save(self.env,campaigns.Draft.model_validate({**{key:saved[key] for key in campaigns.Draft.model_fields},'text':'Изменено'}))
        schedules.pause(self.env,saved['id'],campaigns.Revision(revision=1))
        self.now+=86400
        self.drain(2)
        self.assertEqual(campaigns.detail(self.env,saved['id'])['run_count'],0)
        self.assertFalse(campaigns.detail(self.env,saved['id'])['schedule']['enabled'])
        # A retried configure with its old confirmation cannot re-enable a paused schedule.
        repeated=self.schedule(saved,launch,first_at=scheduled['schedule']['first_at'])
        self.assertFalse(repeated['schedule']['enabled'])

    def test_schedule_scope_readiness_expiration_and_history_limit(self):
        saved,launch=self.reusable()
        self.schedule(saved,launch,until_at=int(self.now+120))
        self.now+=61
        with patch.object(campaigns,'ready',return_value=False):self.drain(1)
        self.assertEqual(campaigns.detail(self.env,saved['id'])['run_count'],0)
        self.settings['bot_token']='654321:other'
        self.drain(1)
        self.assertEqual(campaigns.overview(self.env)['items'],[])
        self.settings['bot_token']='123456:synthetic-secret'
        self.now+=120
        self.drain(1)
        self.assertEqual(campaigns.detail(self.env,saved['id'])['run_count'],0)
        self.assertFalse(campaigns.detail(self.env,saved['id'])['schedule']['enabled'])
        preview=campaigns.preview(self.env,saved['id'],campaigns.Revision(revision=1))
        launch=campaigns.Launch(revision=1,confirmation=preview['confirmation'])
        self.schedule(saved,launch)
        self.now+=61
        with patch.object(campaigns,'MAX_RUNS',0):self.drain(1)
        result=campaigns.detail(self.env,saved['id'])
        self.assertFalse(result['schedule']['enabled'])
        self.assertIn('лимит',result['schedule']['last_error'])

    def test_scheduling_requires_fresh_preview_reusable_definition_and_future_time(self):
        ordinary,preview=self.launch()
        with self.assertRaises(HTTPException):self.schedule(ordinary,campaigns.Launch(revision=1,confirmation=preview['confirmation']))
        saved,launch=self.reusable()
        with self.assertRaises(HTTPException):self.schedule(saved,launch,first_at=int(self.now-1))
        with self.assertRaises(HTTPException):self.schedule(saved,launch.model_copy(update={'confirmation':'f'*32}))
        self.profiles['22']['notices_disabled']=True
        with self.assertRaises(HTTPException):self.schedule(saved,launch)
        self.profiles['22']['notices_disabled']=False
        self.now+=601
        with self.assertRaises(HTTPException):self.schedule(saved,launch)


    def test_repeated_sends_stay_under_one_campaign_and_latest_results_are_consistent(self):
        saved,launch=self.reusable()
        first=campaigns.launch(self.env,saved['id'],launch)
        preview=campaigns.preview(self.env,saved['id'],campaigns.Revision(revision=1))
        second=campaigns.launch(self.env,saved['id'],campaigns.Launch(revision=1,confirmation=preview['confirmation']))
        rows=campaigns.overview(self.env)['items']
        self.assertEqual([row['id'] for row in rows],[saved['id']])
        self.assertEqual(rows[0]['latest_run']['id'],second['id'])
        detail=campaigns.detail(self.env,saved['id'])
        self.assertEqual(detail['history_total'],2)
        self.assertEqual([row['id'] for row in detail['history']],[second['id'],first['id']])
        self.drain(5)
        detail=campaigns.detail(self.env,saved['id'])
        self.assertEqual(detail['latest_run']['delivery_counts'],{'sent':1})
        self.assertEqual(detail['history'][0]['delivery_counts'],detail['latest_run']['delivery_counts'])

    def test_one_time_campaign_can_repeat_without_creating_another_top_level_entry(self):
        original,first_preview=self.launch()
        retry=campaigns.launch(self.env,original['id'],campaigns.Launch(revision=1,confirmation=first_preview['confirmation']))
        self.assertEqual(retry['id'],original['id'])
        self.drain(2)
        preview=campaigns.preview(self.env,original['id'],campaigns.Revision(revision=1))
        payload=campaigns.Launch(revision=1,confirmation=preview['confirmation'])
        second=campaigns.launch(self.env,original['id'],payload)
        self.assertEqual(second['source_id'],original['id'])
        self.assertEqual(campaigns.launch(self.env,original['id'],payload)['id'],second['id'])
        self.assertEqual(len(campaigns.overview(self.env)['items']),1)
        detail=campaigns.detail(self.env,original['id'])
        self.assertEqual(detail['history_total'],2)
        self.assertEqual({row['id'] for row in detail['history']},{original['id'],second['id']})
        with self.assertRaises(HTTPException):campaigns.preview(self.env,second['id'],campaigns.Revision(revision=1))

    def test_old_one_time_send_receipt_is_not_mistaken_for_a_new_repeat_after_upgrade(self):
        original,preview=self.launch()
        with campaigns.database(self.env) as db:
            db.execute('UPDATE campaigns SET preview_expires=? WHERE id=?',(self.now+600,original['id']))
        payload=campaigns.Launch(revision=1,confirmation=preview['confirmation'])
        self.assertEqual(campaigns.launch(self.env,original['id'],payload)['id'],original['id'])
        self.assertEqual(campaigns.detail(self.env,original['id'])['history_total'],1)
        with self.assertRaises(HTTPException):self.schedule(original,payload)

    def test_history_is_paged_and_does_not_consume_campaign_slots(self):
        saved,launch=self.reusable()
        with patch.object(campaigns,'MAX_CAMPAIGNS',1):
            for index in range(23):
                self.now+=1
                preview=campaigns.preview(self.env,saved['id'],campaigns.Revision(revision=1))
                campaigns.launch(self.env,saved['id'],campaigns.Launch(revision=1,confirmation=preview['confirmation']))
            with self.assertRaises(HTTPException):campaigns.save(self.env,self.draft())
        first=campaigns.detail(self.env,saved['id'])
        last=campaigns.detail(self.env,saved['id'],history_offset=20)
        self.assertEqual(first['history_total'],23)
        self.assertEqual(len(first['history']),20)
        self.assertEqual(len(last['history']),3)
        self.assertFalse({row['id'] for row in first['history']} & {row['id'] for row in last['history']})
        self.assertEqual(len(campaigns.overview(self.env)['items']),1)

    def test_completed_one_time_campaign_can_be_scheduled_in_place(self):
        original,_=self.launch()
        self.drain(2)
        preview=campaigns.preview(self.env,original['id'],campaigns.Revision(revision=1))
        self.schedule(original,campaigns.Launch(revision=1,confirmation=preview['confirmation']),mode='once')
        self.now+=61;self.drain(2)
        self.assertEqual(len(campaigns.overview(self.env)['items']),1)
        self.assertEqual(campaigns.detail(self.env,original['id'])['history_total'],2)

    def test_deleting_a_campaign_requires_finishing_runs_and_removes_its_whole_history(self):
        saved,launch=self.reusable()
        run=campaigns.launch(self.env,saved['id'],launch)
        with self.assertRaises(HTTPException):campaigns.remove(self.env,saved['id'])
        with self.assertRaises(HTTPException):campaigns.close(self.env,saved['id'])
        self.assertEqual(len(campaigns.overview(self.env)['items']),1)
        campaigns.close(self.env,run['id'])
        campaigns.remove(self.env,saved['id'])
        self.assertEqual(campaigns.overview(self.env)['items'],[])
        with self.assertRaises(HTTPException):campaigns.detail(self.env,run['id'])
        self.assertEqual(self.calls,[])


class CampaignCalendarTests(unittest.TestCase):
    def stamp(self, value): return int(datetime.fromisoformat(value).timestamp())

    def test_daily_and_weekly_preserve_local_time_through_dst_without_double_fall_send(self):
        config={'mode':'daily','first_at':self.stamp('2027-03-27T09:00:00+01:00'),'timezone':'Europe/Berlin'}
        expected=self.stamp('2027-03-28T09:00:00+02:00')
        self.assertEqual(schedules.next_after(config,config['first_at']),expected)
        config['mode']='weekly'
        self.assertEqual(schedules.next_after(config,config['first_at']),self.stamp('2027-04-03T09:00:00+02:00'))
        config={'mode':'daily','first_at':self.stamp('2027-03-27T02:30:00+01:00'),'timezone':'Europe/Berlin'}
        spring=schedules.next_after(config,config['first_at'])
        self.assertEqual(spring,self.stamp('2027-03-28T03:30:00+02:00'))
        self.assertEqual(schedules.next_after(config,spring),self.stamp('2027-03-29T02:30:00+02:00'))
        config={'mode':'daily','first_at':self.stamp('2027-10-30T02:30:00+02:00'),'timezone':'Europe/Berlin'}
        self.assertEqual(schedules.next_after(config,self.stamp('2027-10-31T02:45:00+02:00')),self.stamp('2027-11-01T02:30:00+01:00'))

    def test_custom_weekdays_intervals_and_end_date(self):
        config={'mode':'custom','first_at':self.stamp('2026-12-01T10:00:00+03:00'),'timezone':'Europe/Moscow',
                'interval_weeks':2,'weekdays':[0,2]}
        first=schedules.next_after(config,config['first_at']-1)
        self.assertEqual(first,self.stamp('2026-12-02T10:00:00+03:00'))
        self.assertEqual(schedules.next_after(config,first),self.stamp('2026-12-14T10:00:00+03:00'))
        config['until_at']=first
        self.assertIsNone(schedules.next_after(config,first))

    def test_schedule_validation_rejects_bad_zone_days_intervals_and_dates(self):
        base={'mode':'custom','first_at':1800000000,'timezone':'Europe/Moscow','weekdays':[0,4]}
        for change in [{'timezone':'Invalid/Zone'},{'weekdays':[]},{'weekdays':[True]},{'weekdays':[7]},
                       {'interval_weeks':0},{'interval_weeks':53},{'until_at':1799999999},{'first_at':True}]:
            with self.subTest(change=change),self.assertRaises(ValidationError):schedules.Schedule.model_validate({**base,**change})


class BotCampaignTests(unittest.IsolatedAsyncioTestCase):
    async def test_poll_updates_and_text_answers_are_intercepted_before_ai(self):
        settings={'bot_token':'123456:synthetic','control_token':'gateway'}
        response=types.SimpleNamespace(status_code=200,json=lambda:{'handled':True,'text':''})
        client=AsyncMock();client.post.return_value=response
        with patch.object(bot,'identify',AsyncMock(return_value=False)),patch.object(bot.httpx,'AsyncClient') as factory,patch.object(bot,'agent_request',AsyncMock()) as ai:
            factory.return_value.__aenter__.return_value=client
            self.assertTrue(await bot.campaign_update(settings,{'update_id':1,'poll_answer':{'user':{'id':22},'poll_id':'poll','option_ids':[0]}}))
            message={'chat':{'id':22,'type':'private'},'from':{'id':22},'text':'Ответ анкеты','message_id':10,
                     'reply_to_message':{'message_id':8,'from':{'id':123456}}}
            self.assertTrue(await bot.campaign_update(settings,{'update_id':2,'message':message}))
            self.assertTrue(await bot.campaign_update(settings,{'update_id':3,'edited_message':message}))
            self.assertTrue(client.post.call_args.kwargs['json']['edited']);ai.assert_not_awaited()
            self.assertEqual(client.post.call_args.kwargs['headers']['X-MCP-Actor'],'22')

    async def test_normal_messages_and_other_bots_replies_keep_the_normal_path(self):
        settings={'bot_token':'123456:synthetic','control_token':'gateway'}
        with patch.object(bot,'identify',AsyncMock()) as identify:
            self.assertFalse(await bot.campaign_update(settings,{'update_id':1,'message':{'chat':{'id':22,'type':'private'},'from':{'id':22},'text':'Обычный вопрос'}}))
            identify.assert_not_awaited()


if __name__=='__main__':unittest.main()
