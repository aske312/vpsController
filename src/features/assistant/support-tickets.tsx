"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { createApiClient } from "../../shared/lib/api-request";
import { NotificationNotice, useNotifier } from "../../shared/notifications/notification-center";
import { ChatIcon } from "./chat-icon";
import { SettingsDialog } from "./nodera-settings";
import "./support-tickets.css";

const states = { new: "Новая", in_progress: "В работе", resolved: "Решена" };
type Status = keyof typeof states;
type Ticket = { id: string; actor: string; name: string; username: string; text: string; status: Status; revision: number; created: number; updated: number; message_count?: number; attachment_count?: number };
type Attachment = { name: string; size: number; mime: string };
type Message = { id: string; direction: "user" | "operator"; text: string; created: number; state: "received" | "pending" | "sending" | "sent" | "failed" | "unknown" | "cancelled"; attachments: Attachment[] };
type Thread = Ticket & { messages: Message[]; before: number | null; reply_ready: boolean; max_file_bytes: number };
const deliveryStates = { received: "Получено", pending: "В очереди", sending: "Отправляется", sent: "Доставлено в Telegram", failed: "Не отправлено", unknown: "Результат не подтверждён", cancelled: "Отменено" };
type Inbox = { items: Ticket[]; total: number; counts: Record<Status, number>; bot_ready?: boolean };
const date = (value: number) => new Date(value * 1000).toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" });

export function SupportTickets({ request, active, blocked, onUpdate }: { request: ReturnType<typeof createApiClient>; active: boolean; blocked: boolean; onUpdate: () => Promise<void> }) {
  const notify = useNotifier("support-replies", "Ответ поддержки");
  const [inbox, setInbox] = useState<Inbox>();
  const [status, setStatus] = useState<Status | "">("new");
  const [search, setSearch] = useState("");
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState("");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [detail, setDetail] = useState<Thread>();
  const [before, setBefore] = useState(0);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [watch, setWatch] = useState<Record<string, string>>({});
  const [fileBusy, setFileBusy] = useState("");
  const [image, setImage] = useState<{ url: string; name: string }>();
  const pendingReplies = useRef(new Map<string, { id: string; text: string }>());
  const conversation = useRef<HTMLDivElement>(null);
  const writing = useRef(false);
  const latestMessage = detail?.messages.at(-1)?.id;
  useEffect(() => { if (!before && conversation.current) conversation.current.scrollTop = conversation.current.scrollHeight; }, [selected, before, latestMessage]);
  const publish = useCallback((ticket: string, message: Message) => {
    const state = message.state === "pending" || message.state === "sending" ? "running" : message.state === "sent" ? "success" : message.state === "unknown" ? "unknown" : message.state === "cancelled" ? "cancelled" : "error";
    const check = () => { void request<Message>(`/assistant/support/${ticket}/messages/${message.id}`, { cache: "no-store" }).then(value => {
      notify.operation(ticket, `Ответ по заявке №${ticket.slice(0, 8)}`, value.state === "sent" ? "success" : value.state === "unknown" ? "unknown" : value.state === "pending" || value.state === "sending" ? "running" : "error", deliveryStates[value.state], check, value.created * 1000);
    }).catch(cause => setError(cause instanceof Error ? cause.message : "Результат недоступен")); };
    notify.operation(ticket, `Ответ по заявке №${ticket.slice(0, 8)}`, state, deliveryStates[message.state], check, message.created * 1000);
  }, [request, notify]);
  useEffect(() => {
    const ids = [...new Set([...(active && selected ? [selected] : []), ...Object.keys(watch)])];
    if (!ids.length) return;
    let current = true, inFlight = false;
    const load = async () => {
      if (inFlight) return;
      inFlight = true;
      try {
        for (const id of ids) {
          const value = await request<Thread>(`/assistant/support/${id}`, { cache: "no-store" });
          if (!current) return;
          if (id === selected && active) {
            const page = before ? await request<Thread>(`/assistant/support/${id}?before=${before}`, { cache: "no-store" }) : value;
            if (current) setDetail(page);
          }
          if (watch[id]) {
            const message = value.messages.find(item => item.id === watch[id]) ?? await request<Message>(`/assistant/support/${id}/messages/${watch[id]}`, { cache: "no-store" });
            if (!current) return;
            publish(id, message);
            if (message.state !== "pending" && message.state !== "sending") setWatch(old => { const next = { ...old }; if (next[id] === message.id) delete next[id]; return next; });
          }
        }
      } catch (cause) { if (current) setError(cause instanceof Error ? cause.message : "Переписка недоступна"); }
      finally { inFlight = false; }
    };
    void load(); const timer = setInterval(() => void load(), 4000);
    return () => { current = false; clearInterval(timer); };
  }, [request, active, selected, before, refresh, watch, publish]);
  useEffect(() => () => { if (image) URL.revokeObjectURL(image.url); }, [image]);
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
  const ticket = detail?.id === selected ? detail : inbox?.items.find(item => item.id === selected);
  const text = drafts[selected] ?? "";
  async function sendReply() {
    if (!ticket || !text.trim() || !detail?.reply_ready || ticket.status === "resolved" || writing.current || blocked) return;
    const identity = ticket.id;
    const previous = pendingReplies.current.get(identity);
    const payload = previous?.text === text.trim() ? previous : { id: crypto.randomUUID().replaceAll("-", ""), text: text.trim() };
    pendingReplies.current.set(identity, payload);
    writing.current = true; setBusy(true); setError("");
    try {
      const message = await request<Message>(`/assistant/support/${identity}/reply`, { method: "POST", body: JSON.stringify(payload) });
      pendingReplies.current.delete(identity);
      setDrafts(old => { const next = { ...old }; if (next[identity]?.trim() === payload.text) delete next[identity]; return next; });
      setBefore(0); publish(identity, message);
      if (message.state === "pending" || message.state === "sending") setWatch(old => ({ ...old, [identity]: message.id }));
      setRefresh(value => value + 1);
    } catch (cause) { setError(cause instanceof Error ? cause.message : "Не удалось сохранить ответ. Повторите отправку, сохранив текст."); }
    finally { writing.current = false; setBusy(false); }
  }
  async function download(message: Message, index: number) {
    if (!ticket || fileBusy) return;
    setFileBusy(message.id + ":" + index); setError("");
    try {
      const file = await request<Attachment & { data: string }>(`/assistant/support/${ticket.id}/messages/${message.id}/attachments/${index}`, { method: "POST" });
      if (file.size > 10 * 1024 * 1024 || file.data.length > 14 * 1024 * 1024) throw new Error("Файл превышает лимит 10 МБ");
      const bytes = Uint8Array.from(atob(file.data), value => value.charCodeAt(0));
      const url = URL.createObjectURL(new Blob([bytes], { type: file.mime }));
      if (["image/png", "image/jpeg", "image/webp"].includes(file.mime)) setImage({ url, name: file.name });
      else { const link = document.createElement("a"); link.href = url; link.download = file.name; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000); }
    } catch (cause) { setError(cause instanceof Error ? cause.message : "Не удалось загрузить вложение"); }
    finally { setFileBusy(""); }
  }
  async function changeStatus(next: Status) {
    if (!ticket || writing.current || blocked) return;
    writing.current = true; setBusy(true); setError("");
    try {
      await request(`/assistant/support/${ticket.id}`, { method: "PATCH", body: JSON.stringify({ status: next, revision: ticket.revision }) });
      setRefresh(value => value + 1);
    } catch (cause) { setError(cause instanceof Error ? cause.message : "Не удалось изменить статус"); setRefresh(value => value + 1); }
    finally { writing.current = false; setBusy(false); }
  }
  function filter(next: Status | "") { setStatus(next); setOffset(0); setSelected(""); setDetail(undefined); setBefore(0); setInbox(undefined); }
  return <section className="supportWorkspace" hidden={!active} aria-label="Заявки в техподдержку">
    <header className="noderaSettings noderaBlockHead supportToolbar"><div><h2>Входящие из Telegram</h2><p>Через «Техподдержка» или /support в боте</p></div>
      <button type="button" className="ghostButton" disabled={loading || busy} onClick={() => { setError(""); setRefresh(value => value + 1); }}><ChatIcon name="refresh"/>Обновить</button></header>
    {inbox?.bot_ready === false && <div className="campaignSetup"><span>Для переписки и вложений включите NoderaBot и обновите Nodera: нужен бот версии 1.25.12 или новее.</span><button type="button" className="ghostButton" disabled={blocked || busy} onClick={() => void onUpdate()}>Обновить Nodera</button></div>}
    {error && <NotificationNotice id="nodera:support-error" title="Техподдержка" message={error}/>}
    <div className={`supportColumns ${ticket ? "hasSelection" : "isBrowsing"}`} aria-busy={loading}>
      <div className="noderaSettings supportInbox">
        <div className="supportFilters" aria-label="Статус заявок">
          {(["", "new", "in_progress", "resolved"] as const).map(key => <button type="button" key={key} aria-pressed={status === key} disabled={busy} onClick={() => filter(key)}>
            {key ? states[key] : "Все"}<span>{inbox ? key ? inbox.counts[key] : Object.values(inbox.counts).reduce((a, b) => a + b, 0) : "—"}</span></button>)}
        </div>
        <label className="supportSearch">Поиск заявок<input type="search" maxLength={120} value={search} placeholder="Имя, Telegram ID, номер или текст проблемы" onChange={event => { setSearch(event.target.value); setOffset(0); setSelected(""); setInbox(undefined); }}/></label>
        <div className="supportList">
          {!inbox && !error && <p role="status">Загружаем заявки…</p>}
          {inbox?.total === 0 && <div className="supportEmpty"><ChatIcon name="chat"/><strong>{search ? "Ничего не найдено" : "Заявок пока нет"}</strong><p>{search ? "Попробуйте другое имя или номер." : "Новые обращения пользователей появятся здесь."}</p></div>}
          {inbox?.items.map(item => <button type="button" className="supportItem" key={item.id} disabled={busy} aria-pressed={selected === item.id} onClick={() => { setSelected(item.id); setDetail(undefined); setBefore(0); }}>
            <span className="supportItemHeading"><strong>{item.name}</strong><small>{date(item.updated)}</small></span>
            <span className="supportExcerpt">{item.text}</span><span className="supportItemMeta"><small>№{item.id.slice(0, 8)}{item.message_count ? ` · ${item.message_count} сообщ.` : ""}{item.attachment_count ? ` · ${item.attachment_count} влож.` : ""}</small><span className={`supportStatus is-${item.status}`}>{states[item.status]}</span></span>
          </button>)}
          {Boolean(inbox && inbox.total > 50) && <div className="campaignActions"><button type="button" className="ghostButton" disabled={!offset || loading} onClick={() => { setOffset(Math.max(0, offset - 50)); setSelected(""); setInbox(undefined); }}>Назад</button>
            <span>{offset + 1}–{Math.min(offset + 50, inbox!.total)} из {inbox!.total}</span><button type="button" className="ghostButton" disabled={offset + 50 >= inbox!.total || loading} onClick={() => { setOffset(offset + 50); setSelected(""); setInbox(undefined); }}>Далее</button></div>}
        </div>
    </div>
    {ticket ? <article className="noderaSettings supportDetail"><div className="supportItemHeading"><h3>Заявка №{ticket.id.slice(0, 8)}</h3><div className="campaignActions"><span className={`supportStatus is-${ticket.status}`}>{states[ticket.status]}</span><button type="button" className="ghostButton" onClick={() => setSelected("")}>К списку</button></div></div>
      <div className="supportContact"><strong>{ticket.name}</strong><span>{ticket.username ? `@${ticket.username} · ` : ""}Telegram ID: {ticket.actor}</span><small>Создана {date(ticket.created)} · Обновлена {date(ticket.updated)}</small></div>
      {detail?.id === ticket.id ? <><div className="supportThreadHeading"><strong>Переписка</strong><small>Вложения до 10 МБ на файл</small></div>
      <div className="supportConversation" ref={conversation} role="log" aria-label="Переписка по заявке" aria-live="polite">
        {detail.messages.map(message => <article className={`supportMessage is-${message.direction}`} key={message.id}><header><strong>{message.direction === "operator" ? "Оператор" : ticket.name}</strong><small>{date(message.created)}</small></header>
          {message.text && <p>{message.text}</p>}
          {message.attachments.map((file, index) => <button type="button" className="supportAttachment ghostButton" key={index} disabled={Boolean(fileBusy)} onClick={() => void download(message, index)}>{fileBusy === message.id + ":" + index ? "Загрузка…" : ["image/png", "image/jpeg", "image/webp"].includes(file.mime) ? "Открыть" : "Скачать"} {file.name}<small>{(file.size / 1024 / 1024).toFixed(2)} МБ</small></button>)}
          {message.direction === "operator" && <small className={`supportDelivery is-${message.state}`}>{deliveryStates[message.state]}{message.state === "unknown" && ". Автоматический повтор отключён, чтобы не отправить ответ дважды."}</small>}
        </article>)}
      </div>
      {(detail.before || before > 0) && <div className="campaignActions">{detail.before && <button type="button" className="ghostButton" onClick={() => setBefore(detail.before ?? 0)}>Более ранние сообщения</button>}{before > 0 && <button type="button" className="ghostButton" onClick={() => setBefore(0)}>Последние сообщения</button>}</div>}
      <form className="supportComposer" onSubmit={event => { event.preventDefault(); void sendReply(); }}><label>Ответ заявителю<textarea aria-label="Ответ заявителю" rows={3} maxLength={3000} value={text} disabled={blocked || busy || !detail.reply_ready || ticket.status === "resolved"} onChange={event => setDrafts(old => ({ ...old, [selected]: event.target.value }))} placeholder="Сообщение придёт пользователю в Telegram"/></label>
        <div className="campaignActions"><button type="submit" className="primaryButton" disabled={blocked || busy || !detail.reply_ready || ticket.status === "resolved" || !text.trim()}>{busy ? "Сохранение…" : "Отправить ответ"}</button><small>{ticket.status === "resolved" ? "Возобновите заявку, чтобы ответить." : "Пользователь сможет ответить текстом или приложить файл."}</small></div>
      </form></> : <p role="status">Загружаем переписку…</p>}
      <div className="supportStatusActions"><span>Статус обработки</span><div className="campaignActions">{(Object.keys(states) as Status[]).map(key => <button type="button" className={key === "in_progress" && ticket.status === "new" ? "primaryButton" : "ghostButton"} key={key} disabled={blocked || busy || ticket.status === key} onClick={() => void changeStatus(key)}>{key === "new" ? "Вернуть в новые" : key === "in_progress" ? "Взять в работу" : "Отметить решённой"}</button>)}</div><small>Пользователь увидит статус в разделе «Техподдержка» бота.</small></div>
    </article> : null}
  </div>
  {image && <SettingsDialog title={image.name} wide close={() => setImage(undefined)}>{/* Telegram attachments are authenticated, temporary blob URLs. */}
    {/* eslint-disable-next-line @next/next/no-img-element */}
    <img className="supportScreenshot" src={image.url} alt={image.name}/></SettingsDialog>}
</section>;
}
