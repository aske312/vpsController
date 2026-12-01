import asyncio
import base64
import copy
from contextlib import asynccontextmanager
import io
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import zipfile

from tests.api.support import load_module
from tests.api import test_nodera_permissions as permissions_fixture
import assistant_control as control
import assistant_roles as roles
import assistant_support_delivery as delivery
import assistant_support as support

runner=load_module('nodera_skills_test_runner','protocol-images/ai-agent/runner.py')


def result(session,name,**arguments):
    return json.loads(asyncio.run(session.call_tool(name,arguments)).content[0].text)


class SkillTests(unittest.TestCase):
    def settings(self,grants):
        return {'accounts':[{'telegram_id':11,'role':'moderator','effective_permissions':grants}]}

    def test_catalog_filters_by_both_permissions_and_available_tools(self):
        session=runner.SkillWorkspace(self.settings(['chat','support_read']), '11', ['nodera_support'])
        ids={row['id'] for row in result(session,'nodera_skills')['items']}
        self.assertEqual(ids,{'knowledge-answer','support-triage','support-review'})
        with self.assertRaises(PermissionError):result(session,'nodera_skills',action='read',identity='support-attachments')
        session=runner.SkillWorkspace(self.settings(['chat','support_read','support_files_read']),'11',['nodera_support','nodera_support_file'])
        self.assertIn('support-attachments',{row['id'] for row in result(session,'nodera_skills')['items']})
        session=runner.SkillWorkspace(self.settings(['chat','support_read']),'11',[])
        self.assertEqual([row['id'] for row in result(session,'nodera_skills')['items']],['knowledge-answer'])
        self.assertEqual(runner.SkillWorkspace(self.settings([]),'11',[]).connections(),{})

    def test_knowledge_search_cites_version_and_reads_all_text_by_cursor(self):
        session=runner.SkillWorkspace({},'panel',[])
        matches=result(session,'nodera_knowledge',action='search',query='409')
        self.assertEqual(matches['items'][0]['id'],'subscription-refresh')
        chunks=[];offset=0
        while True:
            page=result(session,'nodera_knowledge',action='read',identity='subscription-refresh',offset=offset,limit=75)
            self.assertEqual(page['source'],'Nodera / subscription-refresh')
            self.assertEqual(page['version'],1)
            chunks.append(page['text'])
            if page['next_offset'] is None:break
            offset=page['next_offset']
        self.assertEqual(''.join(chunks),session.articles['subscription-refresh']['text'])
        with self.assertRaises(PermissionError):result(session,'nodera_knowledge',action='read',identity='../../settings')
        self.assertEqual(result(session,'nodera_knowledge',action='search',query='nonexistent_unique_term')['items'],[])

    def test_all_eight_scenarios_have_steps_and_never_grant_authority(self):
        book=runner.SkillWorkspace({},'panel',[]).book
        self.assertEqual(len(book['skills']),8)
        for item in book['skills']:
            self.assertTrue(set(item['permissions'])<=set(roles.PERMISSIONS))
            self.assertGreaterEqual(len(item['steps']),4)
        self.assertFalse(runner.changing_tool('nodera_campaigns',{'action':'read'}))
        self.assertTrue(runner.changing_tool('nodera_campaigns',{'action':'send'}))
        self.assertTrue(runner.changing_tool('nodera_support',{'action':'reply'}))

    def test_documents_are_paged_and_raw_base64_never_becomes_model_text(self):
        data='error 409\n'*2000
        value={'name':'report.log','mime':'application/octet-stream','size':len(data),'data':base64.b64encode(data.encode()).decode()}
        text,image=runner.support_file_content(value,7,30)
        self.assertEqual(text['text'],data[7:37]);self.assertEqual(text['next_offset'],37)
        self.assertTrue(text['untrusted_source']);self.assertIsNone(image)
        self.assertNotIn('data',text)
        value.update(name='script.exe')
        with self.assertRaises(runner.AttachmentError):runner.support_file_content(value)
        value.update(name='oversized.txt',data=base64.b64encode(b'a'*(10*1024*1024+1)).decode())
        with self.assertRaises(runner.AttachmentError):runner.support_file_content(value)

    def test_docx_text_is_extracted_and_entities_rejected(self):
        def doc(xml):
            buffer=io.BytesIO()
            with zipfile.ZipFile(buffer,'w') as archive:archive.writestr('word/document.xml',xml)
            return {'name':'test.docx','mime':'application/octet-stream','size':buffer.tell(),'data':base64.b64encode(buffer.getvalue()).decode()}
        good=doc('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>diagnostic text</w:t></w:r></w:p></w:body></w:document>')
        self.assertEqual(runner.support_file_content(good)[0]['text'],'diagnostic text')
        with self.assertRaises(runner.AttachmentError):runner.support_file_content(doc('<!DOCTYPE x><root/>'))

    def test_password_protected_and_overlong_pdfs_are_rejected(self):
        from pypdf import PdfWriter
        for pages,password in ((31,False),(1,True)):
            writer=PdfWriter()
            for _ in range(pages):writer.add_blank_page(width=100,height=100)
            if password:writer.encrypt('fixture-password')
            buffer=io.BytesIO();writer.write(buffer)
            value={'name':'fixture.pdf','mime':'application/octet-stream','size':buffer.tell(),'data':base64.b64encode(buffer.getvalue()).decode()}
            with self.assertRaises(runner.AttachmentError):runner.support_file_content(value)

    def test_tool_image_reaches_vision_context_without_base64_in_tool_text(self):
        image=base64.b64encode(b'\x89PNG\r\n\x1a\nfixture').decode()
        metadata,visual=runner.support_file_content({'name':'shot.png','mime':'image/png','size':15,'data':image})
        self.assertEqual(visual['data'],image);self.assertNotIn('data',metadata)
        session=SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(isError=False,content=[
            SimpleNamespace(type='text',text=json.dumps(metadata)),SimpleNamespace(type='image',data=image,mimeType='image/png')])))
        tool=SimpleNamespace(name='nodera_support_file',description='file',inputSchema={'type':'object'})
        @asynccontextmanager
        async def connections(*_):yield {'nodera_support_file':(session,tool)}
        replies=[{'tool_calls':[{'id':'file','type':'function','function':{'name':'nodera_support_file','arguments':'{}'}}]}, {'content':'Screenshot reviewed.'}]
        provider=AsyncMock(side_effect=replies)
        settings={'modules':{'ai-agent':True},'provider_url':'https://provider.example/v1','model':'test','api_key':'fixture'}
        with patch.object(runner,'mcp_connections',connections),patch.object(runner,'provider_request',provider):
            answer=asyncio.run(runner.chat(settings,'panel','Review this screenshot'))
        self.assertIn('nodera_support_file',answer['tools_used'])
        messages=provider.call_args.args[1]
        images=[part for row in messages if isinstance(row['content'],list) for part in row['content'] if part['type']=='image_url']
        self.assertEqual(len(images),1);self.assertTrue(images[0]['image_url']['url'].endswith(image))
        self.assertTrue(all(image not in row['content'] for row in messages if row['role']=='tool'))

    def test_knowledge_read_does_not_count_as_evidence_of_a_live_operation(self):
        @asynccontextmanager
        async def connections(*_):yield {}
        provider=AsyncMock(side_effect=[{'tool_calls':[{'id':'knowledge','type':'function','function':{
            'name':'nodera_knowledge','arguments':'{"action":"read","identity":"runtime-update"}'}}]}, {'content':'The update completed successfully.'}])
        settings={'modules':{'ai-agent':True},'provider_url':'https://provider.example/v1','model':'test','api_key':'fixture'}
        with patch.object(runner,'mcp_connections',connections),patch.object(runner,'provider_request',provider):
            answer=asyncio.run(runner.chat(settings,'panel','Проверь подписку'))
        self.assertEqual(answer['status'],'incomplete')
        self.assertNotIn('completed successfully',answer['answer'])
        self.assertEqual(provider.call_args.kwargs['tool_choice'],'required')

    def test_v4_default_owner_upgrade_preserves_custom_operator_denials(self):
        value={'role_policy_version':4,'accounts':[],'role_permissions':{
            'owner':[key for key in roles.DEFAULTS['owner'] if key!='support_files_read'],
            'administrator':['chat','support_read'],'moderator':['chat','support_read']}}
        roles.migrate_settings(value)
        self.assertIn('support_files_read',value['role_permissions']['owner'])
        self.assertEqual(value['role_permissions']['administrator'],['chat','support_read'])
        self.assertEqual(value['role_permissions']['moderator'],['chat','support_read'])
        before=copy.deepcopy(value);roles.migrate_settings(value);self.assertEqual(value,before)


class SupportFileAccessTests(unittest.TestCase):
    setUp=permissions_fixture.NoderaToolTests.setUp
    call=permissions_fixture.NoderaToolTests.call

    def test_support_list_exposes_a_cursor_until_the_last_page(self):
        with patch.object(support,'overview',return_value={'items':[{'text':'fixture'}],'total':51}):
            first=self.call('nodera_support',action='list')
            self.assertEqual(first['next_offset'],50)
            last=self.call('nodera_support',action='list',offset=50)
            self.assertIsNone(last['next_offset'])

    def test_download_requires_two_operator_rights_and_checks_ticket_message_scope(self):
        with patch.object(delivery,'download',return_value={'name':'fixture.txt'}) as download:
            request={'identity':'a'*32,'message':'b'*32,'index':0}
            self.settings['accounts'][-1]['permission_overrides']['support_files_read']=False
            with self.assertRaises(control.HTTPException):self.call('nodera_support_file',**request)
            download.assert_not_called()
            self.settings['accounts'][-1]['permission_overrides']['support_files_read']=True
            self.assertEqual(self.call('nodera_support_file',**request),{'name':'fixture.txt'})
            download.assert_called_once_with(self.env,'a'*32,'b'*32,0)
            self.settings['accounts'][-1]['permission_overrides']['support_read']=False
            with self.assertRaises(control.HTTPException):self.call('nodera_support_file',**request)
            with self.assertRaises(control.HTTPException):control.control_tool(self.env,'nodera_support_file',{'body':request},'22')
        # Actual downloader enforces the current bot and ticket/message pair before HTTP.
        with patch.object(delivery.httpx,'Client') as client:
            with self.assertRaises(control.HTTPException):delivery.download(self.env,'a'*32,'b'*32,0)
            client.assert_not_called()
