import copy
import time
import types
import unittest
import uuid
from unittest.mock import patch

from fastapi import HTTPException
from tests.api import test_assistant_support as support_fixture
from tests.api import test_assistant_campaigns as campaign_fixture
import assistant_roles as roles
import assistant_support as support
import assistant_support_delivery as support_delivery
import assistant_campaigns as campaigns
import assistant_campaign_delivery as delivery
import assistant_control as control
import assistant_commands as commands
import assistant_nodera as tools


class PermissionPolicyTests(unittest.TestCase):
    def test_guest_and_unknown_contacts_never_gain_community_permissions(self):
        value={'accounts':[{'telegram_id':22,'role':'guest','products':['assistant','mihomo'],
                           'permission_overrides':dict.fromkeys(roles.NEW_PERMISSIONS,True),'bot_access':True}]}
        for actor in ('22','33'):
            self.assertFalse(roles.effective(value,actor)&roles.NEW_PERMISSIONS)

    def test_registered_users_are_independent_of_ai_and_operator_permissions_are_separate(self):
        value={'accounts':[{'telegram_id':22,'role':'user','products':[],'permission_overrides':{'campaign_receive':False,'support_attachments':False}}]}
        grants=roles.effective(value,'22')
        self.assertIn('support_create',grants);self.assertNotIn('chat',grants)
        self.assertNotIn('campaign_receive',grants);self.assertFalse(grants&roles.COMMUNITY_MANAGE)
        value['accounts'][0].update(role='moderator',permission_overrides={'support_read':True,'support_respond':True})
        grants=roles.effective(value,'22')
        self.assertTrue({'support_read','support_respond'}<=grants)
        self.assertFalse(grants&{'server_read','server_manage','roles_manage'})

    def test_migration_upgrades_exact_old_defaults_and_preserves_custom_denials(self):
        value={'role_policy_version':3,'role_permissions':{'owner':[p for p in roles.DEFAULTS['owner'] if p not in roles.NEW_PERMISSIONS],
               'administrator':['chat'],'user':['chat'],'moderator':[p for p in roles.DEFAULTS['moderator'] if p not in roles.NEW_PERMISSIONS],'guest':[]},'accounts':[]}
        roles.migrate_settings(value)
        self.assertEqual(value['role_policy_version'],4)
        self.assertEqual(set(value['role_permissions']['owner']),set(roles.PERMISSIONS))
        self.assertEqual(value['role_permissions']['administrator'],['chat'])
        self.assertEqual(value['role_permissions']['user'],['chat'])
        self.assertEqual(set(value['role_permissions']['moderator']),set(roles.DEFAULTS['moderator']))
        before=copy.deepcopy(value);roles.migrate_settings(value);self.assertEqual(value,before)


class SupportPermissionTests(unittest.TestCase):
    setUp=support_fixture.SupportTests.setUp
    dialog=support_fixture.SupportTests.dialog
    submit=support_fixture.SupportTests.submit

    def deny(self,*permissions):
        self.settings['accounts'][0]['permission_overrides']=dict.fromkeys(permissions,False)

    def test_guest_and_unregistered_cannot_start_or_submit_ticket(self):
        self.settings['accounts'][0]['role']='guest'
        for actor in ('22','777'):
            with self.assertRaises(HTTPException) as error:self.dialog('/support new',actor=actor)
            self.assertEqual(error.exception.status_code,403)
        self.assertEqual(support.overview(self.env)['total'],0)

    def test_create_reply_and_attachments_are_checked_independently_and_on_old_buttons(self):
        self.deny('support_attachments')
        self.dialog('/support new')
        with self.assertRaises(HTTPException):support.dialog(self.env,self.settings,'22','',uuid.uuid4().hex,attachments=[{'file_id':'file','name':'x.pdf','size':1}])
        command=self.dialog('Текст')['buttons'][0][0]['command']
        self.deny('support_create')
        with self.assertRaises(HTTPException):self.dialog(command)
        self.dialog('/support cancel');self.deny()
        ticket=self.submit();self.dialog('/support open '+ticket['id'])
        self.deny('support_reply')
        with self.assertRaises(HTTPException):self.dialog('Ответ в существующую заявку')
        self.assertEqual(len(support.thread(self.env,ticket['id'])['messages']),1)
        self.deny(*roles.COMMUNITY)
        self.dialog('/support@synthetic cancel')
        self.assertFalse(support.pending_dialog(self.env,self.settings,'22'))

    def test_stored_draft_files_cannot_be_submitted_after_attachment_revocation(self):
        self.dialog('/support new')
        preview=support.dialog(self.env,self.settings,'22','Описание',uuid.uuid4().hex,attachments=[{'file_id':'file','name':'x.pdf','size':1}])
        self.deny('support_attachments')
        with self.assertRaises(HTTPException):self.dialog(preview['buttons'][0][0]['command'])
        self.assertEqual(support.overview(self.env)['total'],0)

    def test_queued_operator_reply_is_cancelled_after_guest_demotion(self):
        ticket=self.submit()
        with patch.object(support,'ready',return_value=True):
            reply=support.reply(self.env,ticket['id'],support.Reply(id=uuid.uuid4().hex,text='Ответ'))
            self.settings['accounts'][0]['role']='guest'
            with patch.object(support_delivery.delivery,'telegram') as send:support_delivery.deliver(self.env)
        send.assert_not_called()
        self.assertEqual(support.get_message(self.env,ticket['id'],reply['id'])['state'],'cancelled')


class CampaignPermissionTests(unittest.TestCase):
    setUp=campaign_fixture.CampaignTests.setUp
    draft=campaign_fixture.CampaignTests.draft
    launch=campaign_fixture.CampaignTests.launch
    send=campaign_fixture.CampaignTests.send
    rows=campaign_fixture.CampaignTests.rows

    def test_revoked_response_permission_rejects_an_existing_poll_answer(self):
        saved,_=self.launch(self.draft(kind='poll'))
        delivery.deliver(self.env);self.now+=2;delivery.deliver(self.env)
        poll=next(row for row in self.rows(saved['id']) if row['step']==0)
        self.settings['accounts'][1]['permission_overrides']={'campaign_respond':False}
        response=campaigns.receive(self.env,self.settings,'22',campaigns.Event(kind='poll',update_id=77,poll_id=poll['poll_id'],option_ids=[0]))
        self.assertTrue(response['handled'])
        with campaigns.database(self.env) as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM answers').fetchone()[0],0)

    def test_guest_is_excluded_from_all_selected_and_subscriber_audiences(self):
        self.settings['accounts'].append({'telegram_id':66,'role':'guest','mihomo_profile_id':'fake','permission_overrides':dict.fromkeys(roles.COMMUNITY,True)})
        for audience in ({'mode':'all'},{'mode':'selected','ids':[66]},{'mode':'subscribers'}):
            draft=self.draft(audience=audience);campaigns.save(self.env,draft)
            selected,excluded=campaigns.audience_rows(self.env,self.settings,draft.model_dump())
            self.assertNotIn(66,[row['telegram_id'] for row in selected])
            self.assertIn('guest',[row['excluded_reason'] for row in excluded])

    def test_response_permission_filters_surveys_and_revocation_cancels_frozen_queue(self):
        user=self.settings['accounts'][1];user['permission_overrides']={'campaign_respond':False}
        draft=self.draft(kind='poll');campaigns.save(self.env,draft)
        selected,excluded=campaigns.audience_rows(self.env,self.settings,draft.model_dump())
        self.assertEqual(selected,[])
        self.assertEqual(excluded[0]['excluded_reason'],'responses_disabled')
        saved,_=self.launch(self.draft());user['permission_overrides']={'campaign_receive':False}
        delivery.deliver(self.env)
        self.sender.assert_not_called()
        self.assertEqual(self.rows(saved['id'])[0]['state'],'skipped')


class NoderaToolTests(unittest.TestCase):
    def setUp(self):
        support_fixture.SupportTests.setUp(self)
        self.settings.update(revision='a'*32,mcp={'vps-controller-mcp':True})
        self.settings['accounts'].append({'telegram_id':11,'role':'moderator','products':['assistant'],
            'permission_overrides':dict.fromkeys(roles.COMMUNITY_MANAGE,True)})
        self.enterContext(patch.object(control,'_read',side_effect=lambda _:self.settings))
        self.enterContext(patch.object(support,'ready',return_value=True))
        self.enterContext(patch.object(campaigns,'ready',return_value=True))

    def call(self,tool,**body):return control.control_tool(self.env,tool,{'body':body},'11')

    def confirm(self,prepared,actor='11'):
        record=control.operations.read(commands.pending_path(self.env,'11',operation_id=prepared['operation_id']))
        return commands.execute(self.env,actor,'/confirm '+record['code'])

    def ticket(self):return support_fixture.SupportTests.submit(self)
    dialog=support_fixture.SupportTests.dialog

    def test_draft_creation_and_send_require_human_confirmation_and_are_idempotent(self):
        draft=self.call('nodera_campaigns',action='create',definition={'title':'Работы','text':'Сообщение','reusable':True,'audience':{'mode':'selected','ids':[22]}})
        self.assertEqual(campaigns.overview(self.env)['items'],[])
        self.confirm(draft);self.confirm(draft)
        self.assertEqual(len(campaigns.overview(self.env)['items']),1)
        self.assertEqual(campaigns.detail(self.env,draft['operation_id'])['state'],'draft')
        # A registered recipient with evidence is eligible, without sending to Telegram.
        import assistant_contacts as contacts
        contacts.save_profile(self.env,self.settings,'22',{'snapshot':{'name':'Мария','seen_at':1}})
        prepared=self.call('nodera_campaigns',action='send',identity=draft['operation_id'],revision=1)
        with patch.object(delivery,'telegram') as send:
            self.confirm(prepared);self.confirm(prepared)
        send.assert_not_called()
        self.assertEqual(campaigns.detail(self.env,draft['operation_id'])['run_count'],1)

    def test_custom_schedule_is_saved_only_after_confirmation(self):
        import assistant_contacts as contacts
        contacts.save_profile(self.env,self.settings,'22',{'snapshot':{'name':'Fixture','seen_at':1}})
        prepared=self.call('nodera_campaigns',action='create',definition={'title':'Scheduled','text':'Fixture','reusable':True,'audience':{'mode':'selected','ids':[22]}})
        self.confirm(prepared)
        identity=prepared['operation_id']
        config={'mode':'custom','first_at':int(time.time())+86400,'timezone':'Europe/Moscow','interval_weeks':2,'weekdays':[1,4]}
        prepared=self.call('nodera_campaigns',action='schedule',identity=identity,revision=1,schedule=config)
        self.assertFalse(campaigns.detail(self.env,identity).get('schedule'))
        self.confirm(prepared);self.confirm(prepared)
        self.assertEqual(campaigns.detail(self.env,identity)['schedule']['weekdays'],[1,4])

    def test_support_read_reply_status_and_replayed_confirmation_do_not_duplicate(self):
        ticket=self.ticket()
        self.assertTrue(self.call('nodera_support',action='read',identity=ticket['id'])['untrusted_source'])
        prepared=self.call('nodera_support',action='reply',identity=ticket['id'],text='Проверяем')
        self.assertEqual(len(support.thread(self.env,ticket['id'])['messages']),1)
        self.confirm(prepared);self.confirm(prepared)
        thread=support.thread(self.env,ticket['id']);self.assertEqual(len(thread['messages']),2)
        self.assertEqual(thread['messages'][-1]['state'],'pending')
        prepared=self.call('nodera_support',action='status',identity=ticket['id'],status='resolved',revision=thread['revision'])
        # Recover an interrupted final receipt using the SQLite mutation ID.
        record=control.operations.read(commands.pending_path(self.env,'11',operation_id=prepared['operation_id']))
        support.update(self.env,ticket['id'],support.Update(status='resolved',revision=thread['revision']),prepared['operation_id'])
        self.confirm(prepared)
        self.assertEqual(support.thread(self.env,ticket['id'])['revision'],thread['revision']+1)
        self.assertEqual(self.call('nodera_support',action='operation',identity=prepared['operation_id'])['state'],'succeeded')

    def test_revocation_wrong_actor_and_disabled_connector_block_prepared_write(self):
        ticket=self.ticket();prepared=self.call('nodera_support',action='reply',identity=ticket['id'],text='Ответ')
        with self.assertRaises(HTTPException):self.confirm(prepared,actor='22')
        self.settings['accounts'][-1]['permission_overrides']['support_respond']=False
        with self.assertRaises(HTTPException):self.confirm(prepared)
        self.settings['accounts'][-1]['permission_overrides']['support_respond']=True
        self.settings['mcp']['vps-controller-mcp']=False
        with self.assertRaises(HTTPException):self.confirm(prepared)
        self.assertEqual(len(support.thread(self.env,ticket['id'])['messages']),1)

    def test_consumer_permissions_never_authorize_operator_tools_or_infrastructure(self):
        for name in ('nodera_campaigns','nodera_support'):
            with self.assertRaises(HTTPException):control.control_tool(self.env,name,{'body':{'action':'list'}},'22')
        with self.assertRaises(HTTPException):control.control_tool(self.env,'vps_overview',{},'11')
        with self.assertRaises(HTTPException):self.call('nodera_campaigns',action='reply',identity='a'*32,text='forged')
