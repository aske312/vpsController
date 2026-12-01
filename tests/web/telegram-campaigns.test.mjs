import assert from 'node:assert/strict';
import test from 'node:test';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import ts from 'typescript';
import { createNotificationStore } from '../../src/shared/notifications/store.ts';

const nodes = tree => Array.isArray(tree) ? tree.flatMap(nodes) : tree?.props ? [tree, ...nodes(tree.props.children)] : [];
const text = tree => Array.isArray(tree) ? tree.map(text).join('') : tree?.props ? text(tree.props.children) : String(tree ?? '');
const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
function mount({ ready = true, rejectSend = false, eligible = true } = {}) {
  let cursor = 0, saved, sequence = 0;
  const runs = [], store = createNotificationStore();
  const notifier = { success(){}, error(){}, operation(id,title,state,message,recheck,startedAt){store.upsert({id:`operation:nodera-campaigns:${id}`,source:'nodera-campaigns',title,state,message,kind:'operation',startedAt,action:state==='unknown'?{label:'Проверить результат',run:recheck}:undefined});} };
  const slots = [], effects = [], writes = [], dirty = [], notifications = [];
  const same = (a,b) => a && b && a.length === b.length && a.every((v,i) => Object.is(v,b[i]));
  const hooks = {
    useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = initial; return [slots[i], value => { slots[i] = typeof value === 'function' ? value(slots[i]) : value; }]; },
    useRef(initial) { const i = cursor++; return slots[i] ??= { current: initial }; },
    useCallback(fn,deps) { const i = cursor++; if (!same(slots[i]?.deps,deps)) slots[i] = { deps,fn }; return slots[i].fn; },
    useEffect(fn,deps) { const i = cursor++; if (!same(slots[i]?.deps,deps)) { slots[i]?.cleanup?.(); slots[i] = {deps}; effects.push(() => { slots[i].cleanup = fn(); }); } },
  };
  const Dialog = () => null, actual = createRequire(import.meta.url), exported = {};
  const source = readFileSync(new URL('../../src/features/assistant/telegram-campaigns.tsx',import.meta.url),'utf8');
  const compiled = ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX,target:ts.ScriptTarget.ES2022}}).outputText;
  new Function('require','exports',compiled)(name => name === 'react' ? hooks : name.endsWith('.css') ? {} : name === './nodera-settings' ? {SettingsDialog:Dialog} : name === './chat-icon' ? {ChatIcon:()=>null} : name.endsWith('/notification-center') ? {useNotifier:()=>notifier,usePageError(source,title,message){notifications.push(message);},NotificationNotice:()=>null} : actual(name),exported);
  const recipients = [{telegram_id:22,name:'Мария',eligible,subscriber:true}];
  const request = async (path,options) => {
    const root=()=>saved&&({...saved,run_count:runs.length,latest_run:runs.at(-1),history_total:runs.length,history:[...runs].reverse()});
    if (!options?.method) return path === '/assistant/campaigns' ? {ready,recipients,items:saved?[root()]:[]} : runs.find(run=>path.split('?')[0].endsWith(run.id))??root();
    const body = options.body && JSON.parse(options.body); writes.push({path,body});
    if (path === '/assistant/campaigns') return saved = {...body,revision:1,state:'draft',delivery_counts:{},step_counts:{},pending_steps:0,unconfirmed_closes:0,respondents:0,completed_responses:0,answer_total:0,results:[],recipient_count:0};
    if (path.endsWith('/preview')) return {campaign:saved,confirmation:'a'.repeat(32),recipients,excluded:[]};
    if (path.endsWith('/send')) { if (rejectSend) throw new Error('Соединение потеряно'); const run={...saved,id:String(++sequence).padStart(32,'0'),source_id:saved.id,state:'active',pending_steps:1,recipient_count:1,delivery_counts:{pending:1},created_at:1800000000+sequence};runs.push(run);return run; }
    if (path.endsWith('/schedule')) return saved={...saved,schedule:{...body.schedule,enabled:options.method!=='DELETE',next_at:body.schedule?.first_at,last_error:''}};
    throw new Error(path);
  };
  const props = {request,active:true,blocked:false,onDirtyChange:value=>dirty.push(value),onUpdate:async()=>{}};
  return {writes,dirty,notifications,store,Dialog,props,complete(counts={sent:1}){Object.assign(runs.at(-1),{state:'completed',pending_steps:0,delivery_counts:counts});},render(){cursor=0; const tree=exported.TelegramCampaigns(props); effects.splice(0).forEach(fn=>fn()); return tree;},close(){slots.forEach(slot=>slot?.cleanup?.());}};
}
function button(tree,label) { return nodes(tree).find(node=>node.type==='button' && !node.props['aria-label'] && text(node)===label); }
function field(tree,label) { return nodes(nodes(tree).find(node=>node.type==='label' && text(node).startsWith(label))).find(node=>['input','textarea','select'].includes(node.type)); }
async function edit(view) {
  view.render(); await flush(); button(view.render(),'Создать рассылку').props.onClick();
  field(view.render(),'Название').props.onChange({target:{value:'Плановые работы'}});
  field(view.render(),'Текст уведомления').props.onChange({target:{value:'Начало в 02:00'}});
}

test('editing a multi-question survey stays local and tracks unsaved changes',async()=>{
  const view=mount(); try {
    await edit(view);
    field(view.render(),'Формат').props.onChange({target:{value:'survey'}});
    button(view.render(),'Добавить вопрос').props.onClick();
    const kinds=nodes(view.render()).filter(node=>node.type==='select' && node.props.value==='choice');
    assert.equal(kinds.length,2); kinds[1].props.onChange({target:{value:'text'}});
    const questions=nodes(view.render()).filter(node=>node.type==='details' && node.props.className==='campaignQuestion');
    assert.deepEqual(questions.map(node=>node.props.open),[false,true]);
    assert.equal(nodes(view.render()).filter(node=>node.type==='select' && node.props.value==='text').length,1);
    assert.equal(view.writes.length,0); assert.equal(view.dirty.at(-1),true);
    let revealed=false;
    nodes(view.render()).find(node=>node.type==='form').props.onInvalidCapture({target:{closest:selector=>{assert.equal(selector,'details');return {setAttribute:key=>{assert.equal(key,'open');revealed=true;}};}}});
    assert.equal(revealed,true);
    view.props.active=false; assert.equal(view.render().props.hidden,true);
    view.props.active=true; assert.equal(field(view.render(),'Название').props.value,'Плановые работы');
  } finally {view.close();}
});

test('preview saves without sending, and ambiguous launch retries reuse the confirmation',async()=>{
  const view=mount({rejectSend:true}); try {
    await edit(view); button(view.render(),'Отправить сейчас').props.onClick(); await flush();
    assert.deepEqual(view.writes.map(item=>item.path.split('/').at(-1)),['campaigns','preview']);
    let dialog=nodes(view.render()).find(node=>node.type===view.Dialog);
    assert.equal(dialog.props.submitLabel,'Отправить сейчас · 1');
    dialog.props.submit(); dialog.props.submit(); await flush();
    assert.equal(view.writes.filter(item=>item.path.endsWith('/send')).length,1);
    dialog=nodes(view.render()).find(node=>node.type===view.Dialog); assert.ok(dialog);
    dialog.props.submit(); await flush();
    const sends=view.writes.filter(item=>item.path.endsWith('/send'));
    assert.equal(sends.length,2); assert.deepEqual(sends[0],sends[1]);
    assert.ok(view.notifications.includes('Соединение потеряно'));
  } finally {view.close();}
});

test('an outdated bot allows reusable drafts but keeps launch preview disabled',async()=>{
  const view=mount({ready:false}); try {await edit(view); assert.equal(button(view.render(),'Отправить сейчас').props.disabled,true); assert.equal(button(view.render(),'Сохранить заготовку').props.disabled,false); assert.equal(view.writes.length,0); assert.ok(text(view.render()).includes('Отправка недоступна'));} finally {view.close();}
});

test('presets populate a reusable draft without writing or sending anything',async()=>{
  const view=mount(); try {
    view.render();await flush();button(view.render(),'Опрос качества').props.onClick();
    assert.equal(field(view.render(),'Формат').props.value,'poll');
    assert.equal(field(view.render(),'Название').props.value,'Как работает подключение?');
    assert.equal(nodes(view.render()).find(node=>node.type==='input'&&node.props.type==='checkbox'&&node.props.checked).props.checked,true);
    assert.equal(view.writes.length,0);
  }finally{view.close();}
});

test('custom weekdays and interval are only scheduled after explicit preview confirmation',async()=>{
  const view=mount(); try {
    await edit(view);
    button(view.render(),'Запланировать').props.onClick();await flush();
    assert.deepEqual(view.writes.map(item=>item.path.split('/').at(-1)),['campaigns']);
    field(view.render(),'Когда отправлять').props.onChange({target:{value:'custom'}});
    field(view.render(),'Первая отправка').props.onChange({target:{value:'2090-01-02T10:00'}});
    field(view.render(),'Окончание, необязательно').props.onChange({target:{value:'2090-03-02T10:00'}});
    field(view.render(),'Повторять каждые, недель').props.onChange({target:{value:'2'}});
    button(view.render(),'Вт').props.onClick();button(view.render(),'Чт').props.onClick();
    nodes(view.render()).find(node=>node.type===view.Dialog).props.submit();await flush();
    assert.deepEqual(view.writes.map(item=>item.path.split('/').at(-1)),['campaigns','preview']);
    const dialog=nodes(view.render()).find(node=>node.type===view.Dialog);
    assert.equal(dialog.props.submitLabel,'Подтвердить расписание');
    dialog.props.submit();await flush();
    const scheduled=view.writes.at(-1);
    assert.ok(scheduled.path.endsWith('/schedule'));
    assert.equal(scheduled.body.schedule.mode,'custom');
    assert.equal(scheduled.body.schedule.interval_weeks,2);
    assert.deepEqual(scheduled.body.schedule.weekdays,[0,2,4]);
    assert.ok(scheduled.body.schedule.until_at>scheduled.body.schedule.first_at);
    assert.equal(view.writes.some(item=>item.path.endsWith('/send')),false);
  }finally{view.close();}
});

test('saving returns to the saved card and sending is available without reopening the editor',async()=>{
  const view=mount();try {
    await edit(view);
    nodes(view.render()).find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await flush();
    assert.equal(view.writes[0].body.reusable,true);
    assert.equal(nodes(view.render()).some(node=>node.type==='form'),false);
    assert.ok(text(view.render()).includes('Сохранено, ещё не отправлено'));
    assert.equal(view.writes.length,1);
    button(view.render(),'Отправить сейчас').props.onClick();await flush();
    assert.equal(view.writes.filter(item=>item.path==='/assistant/campaigns').length,1);
    assert.ok(nodes(view.render()).find(node=>node.type===view.Dialog));
  }finally{view.close();}
});

test('a saved template can send straight from its list row and still requires confirmation',async()=>{
  const view=mount();try {
    await edit(view);nodes(view.render()).find(node=>node.type==='form').props.onSubmit({preventDefault(){}});await flush();
    button(view.render(),'К списку').props.onClick();
    const send=nodes(view.render()).find(node=>node.props['aria-label']==='Отправить сейчас: Плановые работы');
    assert.ok(send);send.props.onClick();await flush();
    assert.deepEqual(view.writes.map(item=>item.path.split('/').at(-1)),['campaigns','preview']);
    assert.equal(nodes(view.render()).some(node=>node.type==='form'),false);
    const dialog=nodes(view.render()).find(node=>node.type===view.Dialog);
    assert.equal(dialog.props.title,'Отправить рассылку');
    assert.equal(dialog.props.submitLabel,'Отправить сейчас · 1');
  }finally{view.close();}
});

test('schedule confirmation can return to its settings without losing selected time and weekdays',async()=>{
  const view=mount();try {
    await edit(view);button(view.render(),'Запланировать').props.onClick();await flush();
    field(view.render(),'Когда отправлять').props.onChange({target:{value:'custom'}});
    field(view.render(),'Первая отправка').props.onChange({target:{value:'2090-01-02T10:00'}});
    button(view.render(),'Вт').props.onClick();
    nodes(view.render()).find(node=>node.type===view.Dialog).props.submit();await flush();
    nodes(view.render()).find(node=>node.type===view.Dialog).props.close();
    assert.equal(nodes(view.render()).find(node=>node.type===view.Dialog).props.title,'Запланировать рассылку');
    assert.equal(field(view.render(),'Первая отправка').props.value,'2090-01-02T10:00');
    assert.equal(button(view.render(),'Вт').props['aria-pressed'],false);
    assert.equal(view.writes.some(item=>item.path.endsWith('/schedule')),false);
  }finally{view.close();}
});

test('zero eligible recipients explain the disabled sending action while saving stays available',async()=>{
  const view=mount({eligible:false});try {
    await edit(view);
    assert.equal(button(view.render(),'Отправить сейчас').props.disabled,true);
    assert.equal(button(view.render(),'Запланировать').props.disabled,true);
    assert.equal(button(view.render(),'Сохранить заготовку').props.disabled,false);
    assert.ok(text(view.render()).includes('Нет доступных получателей'));
    assert.equal(view.writes.length,0);
  }finally{view.close();}
});

test('repeat sends keep one list item, expose their history and update one notification',async()=>{
  const view=mount();try {
    await edit(view);button(view.render(),'Отправить сейчас').props.onClick();await flush();
    nodes(view.render()).find(node=>node.type===view.Dialog).props.submit();await flush();view.render();
    assert.equal(nodes(view.render()).filter(node=>node.props.className==='campaignHistoryItem').length,1);
    const identity=view.store.getVisibleSnapshot()[0].id;
    assert.equal(view.store.getVisibleSnapshot()[0].state,'running');
    view.complete();view.props.active=false;view.render();view.props.active=true;view.render();await flush();view.render();
    assert.equal(view.store.getVisibleSnapshot()[0].state,'success');
    button(view.render(),'Отправить сейчас').props.onClick();await flush();
    nodes(view.render()).find(node=>node.type===view.Dialog).props.submit();await flush();view.render();
    assert.equal(view.writes.filter(write=>write.path==='/assistant/campaigns').length,1);
    assert.equal(nodes(view.render()).filter(node=>node.props.className==='campaignHistoryItem').length,1);
    assert.equal(nodes(view.render()).filter(node=>node.props.className==='campaignRunRow').length,2);
    assert.equal(view.store.getVisibleSnapshot().length,1);
    assert.equal(view.store.getVisibleSnapshot()[0].id,identity);
    assert.equal(view.store.getVisibleSnapshot()[0].state,'running');
    view.complete({unknown:1});view.props.active=false;view.render();view.props.active=true;view.render();await flush();view.render();
    assert.equal(view.store.getVisibleSnapshot()[0].state,'unknown');
    assert.match(view.store.getVisibleSnapshot()[0].message,/Не подтверждено: 1/);
    assert.equal(view.store.getVisibleSnapshot().length,1);
  }finally{view.close();}
});
