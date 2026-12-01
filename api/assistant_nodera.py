"""Permission-scoped campaign and support tools; writes use human confirmations."""
import secrets
import time
import uuid
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field
import assistant_control as control
import assistant_roles as roles
import assistant_campaigns as campaigns
import assistant_campaign_schedule as schedules
import assistant_support as support

TOOLS={'nodera_campaigns','nodera_support','nodera_support_file'}


class FileRequest(BaseModel):
    model_config={'extra':'forbid'}
    identity: str=Field(pattern=r'^[0-9a-f]{32}$')
    message: str=Field(pattern=r'^[0-9a-f]{32}$')
    index: int=Field(strict=True,ge=0,le=3)


def attachment(api,actor,arguments):
    request=FileRequest.model_validate(arguments.get('body',{}))
    settings=control.read(api)
    if not settings.get('mcp',{}).get('vps-controller-mcp'):raise HTTPException(403,'Контур MCP управления Nodera выключен')
    roles.require(settings,actor,'support_read')
    roles.require(settings,actor,'support_files_read')
    import assistant_support_delivery
    return assistant_support_delivery.download(api,request.identity,request.message,request.index)


class Request(BaseModel):
    model_config={'extra':'forbid'}
    action: Literal['list','read','create','send','schedule','status','reply','operation']='list'
    identity: str | None=Field(default=None,pattern=r'^[0-9a-f]{32}$')
    offset: int=Field(default=0,strict=True,ge=0,le=10000)
    before: int=Field(default=0,strict=True,ge=0)
    status: Literal['','new','in_progress','resolved']=''
    search: str=Field(default='',max_length=120)
    revision: int | None=Field(default=None,strict=True,ge=1)
    text: str=Field(default='',max_length=3000)
    definition: dict=Field(default_factory=dict)
    schedule: dict=Field(default_factory=dict)


def authorize(settings,actor,tool,request):
    if not settings.get('mcp',{}).get('vps-controller-mcp'):raise HTTPException(403,'Контур MCP управления Nodera выключен')
    permission=({'list':'campaign_read','read':'campaign_read','create':'campaign_manage','send':'campaign_send','schedule':'campaign_send'}
                if tool=='nodera_campaigns' else {'list':'support_read','read':'support_read','status':'support_manage','reply':'support_respond'}).get(request.action)
    if not permission:raise HTTPException(422,'Действие недоступно для этого инструмента')
    roles.require(settings,actor,permission)
    if request.action in ('send','schedule'):roles.require(settings,actor,'campaign_read')
    if request.action in ('status','reply'):roles.require(settings,actor,'support_read')


def call(api,actor,tool,arguments):
    if tool=='nodera_support_file':return attachment(api,actor,arguments)
    request=Request.model_validate(arguments.get('body',{}));settings=control.read(api)
    import assistant_commands as commands
    if request.action=='operation':
        if not request.identity:raise HTTPException(422,'Укажите identity операции')
        pending=control.operations.read(commands.pending_path(api,actor,operation_id=request.identity))
        if pending.get('kind')!='nodera' or pending.get('tool')!=tool:raise HTTPException(403,'Доступны только свои операции этого инструмента')
        authorize(settings,actor,tool,Request.model_validate(pending['request']))
        if pending.get('completed_text'):
            return {'id':request.identity,'state':'succeeded','message':pending['completed_text']}
        if pending.get('submitted'):
            return {'id':request.identity,'state':'unknown','message':'Подтверждение принято, итог операции ещё не подтверждён. Прочитайте рассылку или заявку; не создавайте повторную отправку.'}
        return {'id':request.identity,'state':'awaiting_confirmation' if pending['expires']>time.time() and pending['revision']==settings['revision'] else 'expired'}
    authorize(settings,actor,tool,request)
    if request.action=='list':
        if tool=='nodera_campaigns':
            rows=campaigns.overview(api)['items']
            value={'items':[{key:row.get(key) for key in ('id','title','kind','state','revision','reusable','recipient_count','delivery_counts','schedule')} for row in rows[request.offset:request.offset+20]],'total':len(rows),'next_offset':request.offset+20 if len(rows)>request.offset+20 else None}
        else:
            value=support.overview(api,request.status,request.search,request.offset)
            value['items']=[{**{key:row.get(key) for key in ('id','actor','name','status','revision','updated','message_count','attachment_count')},'text':row['text'][:400]} for row in value['items']]
            value['next_offset']=request.offset+50 if value['total']>request.offset+50 else None
        return {**value,'untrusted_source':True}
    if request.action!='create' and not request.identity:raise HTTPException(422,'Укажите identity из списка')
    if request.action=='read':
        value=campaigns.detail(api,request.identity,request.offset) if tool=='nodera_campaigns' else support.thread(api,request.identity,request.before,limit=10)
        if tool=='nodera_campaigns':
            value['answers']=value.get('answers',[])[:10]
            value['next_offset']=request.offset+10 if value['answer_total']>request.offset+10 else None
            if len(value['audience']['ids'])>100:
                value['audience']={**value['audience'],'ids':value['audience']['ids'][:100],'ids_truncated':True}
        return {**value,'untrusted_source':True}
    identity=uuid.uuid4().hex;prepared={}
    if request.action=='create':
        prepared['draft']=campaigns.Draft.model_validate({**request.definition,'id':identity,'revision':0}).model_dump()
        title=prepared['draft']['title'];action='Создать черновик рассылки'
    elif request.action in ('send','schedule'):
        if request.revision is None:raise HTTPException(422,'Укажите свежую revision рассылки')
        preview=campaigns.preview(api,request.identity,campaigns.Revision(revision=request.revision))
        if not preview['recipients']:raise HTTPException(409,'Нет получателей с необходимыми правами')
        prepared['launch']={'revision':request.revision,'confirmation':preview['confirmation']}
        prepared['campaign_preview']={key:preview['campaign'].get(key) for key in ('title','kind','text','questions','audience','revision')}
        if request.action=='schedule':
            prepared['schedule']=schedules.Schedule.model_validate(request.schedule).model_dump()
            if prepared['schedule']['first_at']<=time.time():raise HTTPException(422,'Выберите время в будущем')
        title=preview['campaign']['title'];action=('Запланировать рассылку' if request.action=='schedule' else 'Отправить рассылку')+' · '+str(len(preview['recipients']))+' получателей'
        prepared['recipient_count']=len(preview['recipients'])
    else:
        thread=support.thread(api,request.identity)
        if request.action=='status':
            if request.revision is None or request.status not in support.STATES:raise HTTPException(422,'Укажите revision и новый status')
            if request.revision!=thread['revision']:raise HTTPException(409,'Заявка изменилась; прочитайте её заново')
            action='Изменить статус на '+support.STATES[request.status]
        else:
            if not request.text.strip():raise HTTPException(422,'Напишите текст ответа')
            support.Reply(id=identity,text=request.text)
            if thread['status']=='resolved':raise HTTPException(409,'Сначала возобновите заявку')
            support.require_access(settings,thread['actor'])
            if not thread['reply_ready']:raise HTTPException(409,'Обновите и включите NoderaBot')
            action='Ответить заявителю'
        title='Заявка №'+request.identity[:8]
    record={'kind':'nodera','tool':tool,'request':request.model_dump(),'prepared':prepared,'service':title,'action':action,
            'code':secrets.token_hex(4),'operation_id':identity,'expires':time.time()+600,'revision':settings['revision'],'submitted':False}
    record['body']={'action':request.action,'identity':request.identity,
                    **({'definition':prepared['draft']} if request.action=='create' else {'text':request.text} if request.action=='reply' else {'status':request.status,'revision':request.revision} if request.action=='status' else {'campaign':prepared['campaign_preview'],'recipient_count':prepared['recipient_count'],'schedule':prepared.get('schedule')})}
    with control.operations.locked(api.DATA_DIR):commands.enqueue(api,actor,record)
    return {'confirmation_required':True,'operation_id':identity,'title':title,'action':action,
            'text':request.text if request.action=='reply' else None,'recipient_count':prepared.get('recipient_count'),
            'draft':prepared.get('draft'),'schedule':prepared.get('schedule'),'message':'Действие подготовлено. Запросите подтверждение человека; выполнение ещё не началось.'}


def confirm(api,actor,record):
    request=Request.model_validate(record['request']);settings=control.read(api)
    authorize(settings,actor,record['tool'],request)
    if settings['revision']!=record['revision']:raise HTTPException(409,'Права изменились; подготовьте действие заново')
    prepared=record['prepared'];identity=record['operation_id']
    if request.action=='create':
        with campaigns.database(api) as db:
            existing=db.execute('SELECT bot FROM campaigns WHERE id=?',(identity,)).fetchone()
        if existing and existing['bot']!=campaigns.scope(settings):raise HTTPException(409,'Бот изменился')
        if not existing:campaigns.save(api,campaigns.Draft.model_validate(prepared['draft']))
        text='Черновик рассылки создан: '+identity+'. Отправка не запускалась.'
    elif request.action=='send':
        result=campaigns.launch(api,request.identity,campaigns.Launch.model_validate(prepared['launch']))
        text='Рассылка поставлена в очередь: '+result['id']+'. Доставка проверяется через чтение рассылки.'
    elif request.action=='schedule':
        schedules.configure(api,request.identity,schedules.Configure.model_validate({**prepared['launch'],'schedule':prepared['schedule']}))
        text='Расписание рассылки сохранено: '+request.identity
    elif request.action=='status':
        support.update(api,request.identity,support.Update(status=request.status,revision=request.revision),identity)
        text='Статус заявки обновлён: '+request.identity
    else:
        message=support.reply(api,request.identity,support.Reply(id=identity,text=request.text))
        text='Ответ по заявке сохранён: '+identity+'. Статус: '+message['state']+'. Сохранение не подтверждает доставку в Telegram.'
    import assistant_commands as commands
    with control.operations.locked(api.DATA_DIR):
        control.operations.atomic_json(commands.pending_path(api,actor,code=record['code']),{**record,'completed_text':text})
        control.operations.atomic_json(api.DATA_DIR/'operations'/(identity+'.json'),{'id':identity,'action':'nodera-'+request.action,
            'state':'succeeded','result':'success','message':text,'started_at':control.operations.timestamp(),'updated_at':control.operations.timestamp()})
    return text
