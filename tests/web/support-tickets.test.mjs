import assert from 'node:assert/strict';
import test from 'node:test';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import ts from 'typescript';

const nodes = tree => Array.isArray(tree) ? tree.flatMap(nodes) : tree?.props ? [tree, ...nodes(tree.props.children)] : [];
const text = tree => Array.isArray(tree) ? tree.map(text).join('') : tree?.props ? text(tree.props.children) : String(tree ?? '');
const settle = () => new Promise(resolve => setTimeout(resolve, 230));
function mount() {
  let cursor = 0;
  const slots = [], effects = [], writes = [];
  const notifications = [], notifier = {operation(...args) { notifications.push(args); }};
  const same = (a,b) => a && b && a.length === b.length && a.every((v,i) => Object.is(v,b[i]));
  const hooks = {
    useState(initial) { const i=cursor++; if (!(i in slots)) slots[i]=initial; return [slots[i], value=>{slots[i]=typeof value==='function'?value(slots[i]):value;}]; },
    useRef(initial) { const i=cursor++; return slots[i] ??= {current:initial}; },
    useCallback(fn,deps) { const i=cursor++; if (!same(slots[i]?.deps,deps)) slots[i]={deps,fn}; return slots[i].fn; },
    useEffect(fn,deps) { const i=cursor++; if (!same(slots[i]?.deps,deps)) { slots[i]?.cleanup?.(); slots[i]={deps}; effects.push(()=>{slots[i].cleanup=fn();}); } },
  };
  const actual=createRequire(import.meta.url), exported={};
  const source=readFileSync(new URL('../../src/features/assistant/support-tickets.tsx',import.meta.url),'utf8');
  const compiled=ts.transpileModule(source,{compilerOptions:{module:ts.ModuleKind.CommonJS,jsx:ts.JsxEmit.ReactJSX,target:ts.ScriptTarget.ES2022}}).outputText;
  new Function('require','exports',compiled)(name=>name==='react'?hooks:name.endsWith('.css')?{}:name==='./chat-icon'?{ChatIcon:()=>null}:name==='./nodera-settings'?{SettingsDialog:()=>null}:name.endsWith('/notification-center')?{NotificationNotice:()=>null,useNotifier:()=>notifier}:actual(name),exported);
  const ticket={id:'a'.repeat(32),actor:'22',name:'Мария',username:'maria',text:'Не работает VPN',status:'new',revision:7,created:1,updated:1};
  const props={active:true,blocked:false,request:async(path, options)=>{
    if (path.endsWith('/reply')) { const payload=JSON.parse(options.body); writes.push({path,...payload}); if (props.failReply) throw new Error('Connection lost'); const message={...payload,direction:'operator',state:'pending',created:2,attachments:[]}; messages.push(message); ticket.status='in_progress'; ticket.revision++; return message; }
    if (options?.method) { writes.push({path,...JSON.parse(options.body)}); Object.assign(ticket,JSON.parse(options.body),{revision:8}); return ticket; }
    if (path.startsWith('/assistant/support/'+ticket.id)) return {...ticket,messages:[...messages],before:null,reply_ready:true,max_file_bytes:10485760};
    const q=new URL('http://local'+path).searchParams;
    const items=(!q.get('status')||q.get('status')===ticket.status)&&(!q.get('search')||ticket.text.includes(q.get('search')))?[{...ticket}]:[];
    return {items,total:items.length,counts:{new:ticket.status==='new'?1:0,in_progress:ticket.status==='in_progress'?1:0,resolved:0}};
  }};
  const messages=[{id:'b'.repeat(32),direction:'user',text:ticket.text,created:1,state:'received',attachments:[{name:'screen.png',mime:'image/png',size:1024}]}];
  return {props,writes,notifications,messages,render(){cursor=0; const tree=exported.SupportTickets(props);effects.splice(0).forEach(fn=>fn());return tree;},close(){slots.forEach(slot=>slot?.cleanup?.());}};
}
const button=(tree,label)=>nodes(tree).find(node=>node.type==='button'&&text(node).startsWith(label));

test('ticket transition uses the selected revision and moves it to the matching status inbox',async()=>{
  const view=mount();try {
    view.render();await settle();button(view.render(),'Мария').props.onClick();
    button(view.render(),'Взять в работу').props.onClick();await Promise.resolve();await Promise.resolve();
    assert.deepEqual(view.writes,[{path:'/assistant/support/'+'a'.repeat(32),status:'in_progress',revision:7}]);
    view.render();await settle();assert.ok(text(view.render()).includes('Заявок пока нет'));
    button(view.render(),'В работе').props.onClick();view.render();await settle();
    assert.ok(button(view.render(),'Мария'));
  }finally{view.close();}
});

test('conversation sends an idempotent reply, retains failed draft, and displays delivery in the same ticket',async()=>{
  const view=mount();try {
    view.render();await settle();button(view.render(),'Мария').props.onClick();view.render();await Promise.resolve();
    let tree=view.render();assert.ok(text(tree).includes('screen.png'));
    nodes(tree).find(n=>n.type==='textarea').props.onChange({target:{value:'Проверяем подключение'}});
    view.props.failReply=true;
    const submit=()=>nodes(view.render()).find(n=>n.type==='form').props.onSubmit({preventDefault(){}});
    submit();await Promise.resolve();await Promise.resolve();
    assert.equal(nodes(view.render()).find(n=>n.type==='textarea').props.value,'Проверяем подключение');
    view.props.failReply=false;submit();await Promise.resolve();await Promise.resolve();
    assert.equal(view.writes[0].id,view.writes[1].id);
    assert.equal(view.messages.filter(m=>m.direction==='operator').length,1);
    view.render();await Promise.resolve();tree=view.render();
    assert.equal(nodes(tree).find(n=>n.type==='textarea').props.value,'');
    assert.ok(text(tree).includes('В очереди'));
    assert.equal(view.notifications.at(-1)[0],'a'.repeat(32));
    view.props.blocked=true;
    assert.equal(button(view.render(),'Отправить ответ').props.disabled,true);
  }finally{view.close();}
});

test('search clears stale selection; hidden inbox and blocked editing cannot submit changes',async()=>{
  const view=mount();try {
    view.render();await settle();button(view.render(),'Мария').props.onClick();
    view.props.blocked=true;assert.equal(button(view.render(),'Взять в работу').props.disabled,true);
    button(view.render(),'Взять в работу').props.onClick();await Promise.resolve();assert.equal(view.writes.length,0);
    nodes(view.render()).find(node=>node.type==='input').props.onChange({target:{value:'другая проблема'}});
    view.render();await settle();assert.ok(text(view.render()).includes('Ничего не найдено'));
    assert.equal(button(view.render(),'Взять в работу'),undefined);
    view.props.active=false;assert.equal(view.render().props.hidden,true);
  }finally{view.close();}
});
