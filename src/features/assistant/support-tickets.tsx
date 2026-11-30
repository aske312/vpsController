"use client";

import { useEffect, useRef, useState } from "react";
import type { createApiClient } from "../../shared/lib/api-request";
import { NotificationNotice } from "../../shared/notifications/notification-center";
import { ChatIcon } from "./chat-icon";
import "./support-tickets.css";

const states = { new: "Новая", in_progress: "В работе", resolved: "Решена" };
type Status = keyof typeof states;
type Ticket = { id: string; actor: string; name: string; username: string; text: string; status: Status; revision: number; created: number; updated: number };
type Inbox = { items: Ticket[]; total: number; counts: Record<Status, number>; bot_ready?: boolean };
const date = (value: number) => new Date(value * 1000).toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" });

export function SupportTickets({ request, active, blocked, onUpdate }: { request: ReturnType<typeof createApiClient>; active: boolean; blocked: boolean; onUpdate: () => Promise<void> }) {
  const [inbox, setInbox] = useState<Inbox>();
  const [status, setStatus] = useState<Status | "">("new");
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const writing = useRef(false);
  useEffect(() => {
    if (!active) return;
    let current = true;
    let inFlight = false;
    const load = async () => {
      if (inFlight) return;
      inFlight = true;
      setLoading(true);
      try {
        const query = new URLSearchParams({ status, search, offset: String(offset) });
        const value = await request<Inbox>(`/assistant/support?${query}`, { cache: "no-store" });
        if (current) {
          if (offset > 0 && offset >= value.total) { setOffset(Math.max(0, Math.floor((value.total - 1) / 50) * 50)); setInbox(undefined); }
          else setInbox(value);
        }
      } catch (cause) { if (current) setError(cause instanceof Error ? cause.message : "Заявки недоступны"); }
      finally { inFlight = false; if (current) setLoading(false); }
    };
    const timer = setTimeout(() => void load(), 200);
    const polling = setInterval(() => void load(), 15000);
    return () => { current = false; clearTimeout(timer); clearInterval(polling); };
  }, [request, active, status, search, offset, refresh]);
  const ticket = inbox?.items.find(item => item.id === selected);
  async function changeStatus(next: Status) {
    if (!ticket || writing.current || blocked) return;
    writing.current = true; setBusy(true); setError("");
    try {
      await request(`/assistant/support/${ticket.id}`, { method: "PATCH", body: JSON.stringify({ status: next, revision: ticket.revision }) });
      setRefresh(value => value + 1);
    } catch (cause) { setError(cause instanceof Error ? cause.message : "Не удалось изменить статус"); setRefresh(value => value + 1); }
    finally { writing.current = false; setBusy(false); }
  }
  function filter(next: Status | "") { setStatus(next); setOffset(0); setSelected(""); setInbox(undefined); }
  return <section className="supportWorkspace" hidden={!active} aria-label="Заявки в техподдержку">
    <header className="noderaSettings noderaBlockHead supportToolbar"><div><h2>Входящие из Telegram</h2><p>Через «Техподдержка» или /support в боте</p></div>
      <button type="button" className="ghostButton" disabled={loading || busy} onClick={() => { setError(""); setRefresh(value => value + 1); }}><ChatIcon name="refresh"/>Обновить</button></header>
    {inbox?.bot_ready === false && <div className="campaignSetup"><span>Для приёма заявок включите NoderaBot и обновите Nodera: нужен бот версии 1.25.10 или новее.</span><button type="button" className="ghostButton" disabled={blocked || busy} onClick={() => void onUpdate()}>Обновить Nodera</button></div>}
    {error && <NotificationNotice id="nodera:support-error" title="Техподдержка" message={error}/>}
    <div className="supportColumns" aria-busy={loading}>
      <div className="noderaSettings supportInbox">
        <div className="supportFilters" aria-label="Статус заявок">
          {(["", "new", "in_progress", "resolved"] as const).map(key => <button type="button" key={key} aria-pressed={status === key} disabled={busy} onClick={() => filter(key)}>
            {key ? states[key] : "Все"}<span>{inbox ? key ? inbox.counts[key] : Object.values(inbox.counts).reduce((a, b) => a + b, 0) : "—"}</span></button>)}
        </div>
        <label className="supportSearch">Поиск заявок<input type="search" maxLength={120} value={search} placeholder="Имя, Telegram ID, номер или текст проблемы" onChange={event => { setSearch(event.target.value); setOffset(0); setSelected(""); setInbox(undefined); }}/></label>
        <div className="supportList">
          {!inbox && !error && <p role="status">Загружаем заявки…</p>}
          {inbox?.total === 0 && <div className="supportEmpty"><ChatIcon name="chat"/><strong>{search ? "Ничего не найдено" : "Заявок пока нет"}</strong><p>{search ? "Попробуйте другое имя или номер." : "Новые обращения пользователей появятся здесь."}</p></div>}
          {inbox?.items.map(item => <button type="button" className="supportItem" key={item.id} aria-pressed={selected === item.id} onClick={() => setSelected(item.id)}>
            <span className="supportItemHeading"><strong>{item.name}</strong><small>{date(item.created)}</small></span>
            <span className="supportExcerpt">{item.text}</span><span className="supportItemMeta"><small>№{item.id.slice(0, 8)}</small><span className={`supportStatus is-${item.status}`}>{states[item.status]}</span></span>
          </button>)}
          {Boolean(inbox?.total) && <div className="campaignActions"><button type="button" className="ghostButton" disabled={!offset || loading} onClick={() => { setOffset(Math.max(0, offset - 50)); setSelected(""); setInbox(undefined); }}>Назад</button>
            <span>{offset + 1}–{Math.min(offset + 50, inbox!.total)} из {inbox!.total}</span><button type="button" className="ghostButton" disabled={offset + 50 >= inbox!.total || loading} onClick={() => { setOffset(offset + 50); setSelected(""); setInbox(undefined); }}>Далее</button></div>}
        </div>
    </div>
    {ticket ? <article className="noderaSettings supportDetail"><div className="supportItemHeading"><h3>Заявка №{ticket.id.slice(0, 8)}</h3><span className={`supportStatus is-${ticket.status}`}>{states[ticket.status]}</span></div>
      <div className="supportContact"><strong>{ticket.name}</strong><span>{ticket.username ? `@${ticket.username} · ` : ""}Telegram ID: {ticket.actor}</span><small>Создана {date(ticket.created)} · Обновлена {date(ticket.updated)}</small></div>
      <p className="supportText">{ticket.text}</p>
      <div className="supportStatusActions"><span>Статус обработки</span><div className="campaignActions">{(Object.keys(states) as Status[]).map(key => <button type="button" className={key === "in_progress" && ticket.status === "new" ? "primaryButton" : "ghostButton"} key={key} disabled={blocked || busy || ticket.status === key} onClick={() => void changeStatus(key)}>{key === "new" ? "Вернуть в новые" : key === "in_progress" ? "Взять в работу" : "Отметить решённой"}</button>)}</div><small>Пользователь увидит статус в разделе «Техподдержка» бота.</small></div>
    </article> : <div className="noderaSettings supportDetail supportEmpty"><ChatIcon name="chat"/><strong>Выберите заявку</strong><p>Здесь будут текст обращения, контакт пользователя и статус обработки.</p></div>}
  </div>
</section>;
}
