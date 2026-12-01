"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { createApiClient } from "../../shared/lib/api-request";
import { useNotifier, usePageError } from "../../shared/notifications/notification-center";
import { SettingsDialog } from "./nodera-settings";
import { ChatIcon } from "./chat-icon";
import "./telegram-campaigns.css";

type Question = { kind: "choice" | "text"; text: string; options: string[]; multiple: boolean };
type Audience = { mode: "all" | "subscribers" | "selected"; ids: number[] };
type Draft = { id: string; revision: number; kind: "message" | "poll" | "survey"; title: string; text: string; audience: Audience; questions: Question[]; reusable?: boolean };
type Schedule = { mode: "once" | "daily" | "weekly" | "custom"; first_at: number; timezone: string; interval_weeks?: number; weekdays?: number[]; until_at?: number | null };
type Timing = { mode: "now" | Schedule["mode"]; firstAt: string; intervalWeeks: number; weekdays: number[]; untilAt: string };
const defaultTiming: Timing = { mode: "now", firstAt: "", intervalWeeks: 1, weekdays: [0, 1, 2, 3, 4], untilAt: "" };
type Recipient = { telegram_id: number; name: string; role: string; subscriber: boolean; eligible: boolean; excluded_reason: string };
type Counts = Partial<Record<"pending" | "sending" | "sent" | "failed" | "unknown" | "cancelled" | "skipped", number>>;
type Campaign = Draft & { state: "draft" | "active" | "completed" | "closed"; created_at: number; updated_at: number;
  schedule?: Schedule & { enabled: boolean; next_at: number | null; last_at: number | null; last_error: string }; source_id?: string; run_count?: number;
  recipient_count: number; delivery_counts: Counts; step_counts: Counts; pending_steps: number; unconfirmed_closes: number;
  respondents: number; completed_responses: number; answer_total: number; answers_offset?: number;
  results: { answered: number; counts: number[] }[];
  answers?: { telegram_id: number; step: number; answer: string | number[]; at: number }[];
  deliveries?: { recipient: number; step: number; state: string; close_state: string }[] };
type Overview = { ready: boolean; minimum_bot_version: string; recipients: Recipient[]; items: Campaign[] };
type Preview = { campaign: Campaign; confirmation: string; expires_at: number; recipients: Recipient[]; excluded: Recipient[]; schedule?: Schedule };
type Props = { request: ReturnType<typeof createApiClient>; active: boolean; blocked: boolean;
  onDirtyChange: (dirty: boolean) => void; onUpdate: () => Promise<void> };

const kindNames = { message: "Уведомление", poll: "Голосование", survey: "Анкета" };
const stateNames = { draft: "Черновик", active: "Запущена", completed: "Отправка завершена", closed: "Завершена владельцем" };
const deliveryNames: Record<string, string> = { pending: "В очереди", sending: "Отправляется", sent: "Отправлено", failed: "Ошибка отправки",
  unknown: "Результат неизвестен", cancelled: "Отменено", skipped: "Получатель недоступен" };
const excludedNames: Record<string, string> = { blocked: "Заблокирован", muted: "Отключил рассылки", not_started: "Не запускал бота" };
const newQuestion = (): Question => ({ kind: "choice", text: "", options: ["", ""], multiple: false });
const editable = (value: Draft): Draft => ({ id: value.id, revision: value.revision, kind: value.kind, title: value.title, text: value.text,
  audience: value.audience, questions: value.questions, reusable: value.reusable ?? false });
const date = (value: number) => new Date(value * 1000).toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short" });
const scheduleDate = (value: number, timezone: string) => new Date(value * 1000).toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short", timeZone: timezone });
const scheduleNames = { once: "Один раз", daily: "Ежедневно", weekly: "Еженедельно", custom: "Своё расписание" };
const weekdayNames = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
const campaignState = (item: Campaign) => item.schedule?.enabled ? "По расписанию" : item.state === "draft" && item.reusable ? "Заготовка" : stateNames[item.state];
const presets = {
  maintenance: { label: "Плановые работы", title: "Плановые работы", text: "Запланированы технические работы.\n\nКогда: [укажите дату и время]\nОжидаемая длительность: [укажите длительность]\n\nВо время работ возможны кратковременные перерывы подключения." },
  update: { label: "Обновление сервиса", title: "Обновление сервиса", text: "Мы обновили сервис.\n\nЧто изменилось: [перечислите изменения]\nЧто нужно сделать: [укажите действия пользователя или напишите, что ничего не требуется]" },
  quality: { label: "Опрос качества", title: "Как работает подключение?", text: "Помогите оценить качество сервиса — выберите подходящий вариант." },
};

export function TelegramCampaigns({ request, active, blocked, onDirtyChange, onUpdate }: Props) {
  const notify = useNotifier("nodera-campaigns", "Рассылки Telegram");
  const [overview, setOverview] = useState<Overview>();
  const [selection, setSelection] = useState<string>();
  const [detail, setDetail] = useState<Campaign>();
  const [editor, setEditor] = useState<Draft>();
  const [delivery, setDelivery] = useState<Campaign>();
  const [timing, setTiming] = useState<Timing>(defaultTiming);
  const [baseline, setBaseline] = useState("");
  const [preview, setPreview] = useState<Preview>();
  const [confirm, setConfirm] = useState<"close" | "delete">();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [search, setSearch] = useState("");
  const [historySearch, setHistorySearch] = useState("");
  const [historyFilter, setHistoryFilter] = useState<"all" | "templates" | "scheduled" | "runs">("all");
  const [offset, setOffset] = useState(0);
  const writing = useRef(false);
  const dirty = Boolean(editor && JSON.stringify(editor) !== baseline || delivery);
  useEffect(() => { onDirtyChange(dirty); return () => onDirtyChange(false); }, [dirty, onDirtyChange]);
  usePageError("nodera-campaigns", "Рассылки Telegram", active ? error : "");
  const load = useCallback(async () => {
    const result = await request<Overview>("/assistant/campaigns", { cache: "no-store" });
    setOverview(result);
  }, [request]);
  useEffect(() => {
    if (!active) return;
    let current = true;
    void request<Overview>("/assistant/campaigns", { cache: "no-store" }).then(value => { if (current) { setOverview(value); setError(""); } },
      cause => { if (current) setError(cause instanceof Error ? cause.message : "Рассылки недоступны"); });
    return () => { current = false; };
  }, [active, request]);
  useEffect(() => {
    if (!active || !selection || editor) return;
    let current = true;
    const refresh = () => { void request<Campaign>(`/assistant/campaigns/${selection}?offset=${offset}`, { cache: "no-store" }).then(
      value => { if (current) { setDetail(value); setError(""); setOverview(old => old && ({ ...old, items: old.items.map(item => item.id === value.id ? value : item) })); } },
      cause => { if (current) setError(cause instanceof Error ? cause.message : "Результаты недоступны"); }); };
    refresh(); const timer = setInterval(refresh, 5000);
    return () => { current = false; clearInterval(timer); };
  }, [active, selection, offset, editor, request]);

  async function perform(action: () => Promise<void>) {
    if (writing.current || blocked) return;
    writing.current = true; setBusy(true); setError("");
    try { await action(); }
    catch (cause) { setError(cause instanceof Error ? cause.message : "Действие не выполнено"); }
    finally { writing.current = false; setBusy(false); }
  }
  function begin(value?: Campaign, copy = false) {
    const draft: Draft = value ? editable(value) : { id: crypto.randomUUID().replaceAll("-", ""), revision: 0,
      kind: "message", title: "", text: "", audience: { mode: "all", ids: [] }, questions: [], reusable: true };
    if (copy) { draft.id = crypto.randomUUID().replaceAll("-", ""); draft.revision = 0; draft.reusable = true; }
    setEditor(draft); setBaseline(copy ? "" : JSON.stringify(draft)); setTiming(defaultTiming); setPreview(undefined); setDelivery(undefined); setError(""); setOffset(0); setSearch("");
  }
  function applyPreset(key: keyof typeof presets) {
    const preset = presets[key];
    begin();
    setEditor(old => old && ({ ...old, title: preset.title, text: preset.text, kind: key === "quality" ? "poll" : "message",
      questions: key === "quality" ? [{ kind: "choice", text: "Как работает ваше подключение?", options: ["Всё работает хорошо", "Бывают перебои", "Нужна помощь"], multiple: false }] : [] }));
  }
  async function saveDraft(reusable = false) {
    if (!editor) return;
    const saved = await request<Campaign>("/assistant/campaigns", { method: "POST", body: JSON.stringify(reusable ? { ...editor, reusable: true } : editor) });
    const next = editable(saved); setEditor(next); setBaseline(JSON.stringify(next)); setDetail(saved); setSelection(saved.id);
    await load(); return saved;
  }
  function selectedSchedule(): Schedule {
      if (timing.mode === "now") throw new Error("Выберите расписание");
      const first_at = new Date(timing.firstAt).getTime() / 1000;
      if (!Number.isFinite(first_at) || first_at <= Date.now() / 1000) throw new Error("Выберите дату и время в будущем");
      const until_at = timing.untilAt ? new Date(timing.untilAt).getTime() / 1000 : null;
      if (until_at !== null && (!Number.isFinite(until_at) || until_at <= first_at)) throw new Error("Дата окончания должна быть позже начала");
      if (timing.mode === "custom" && !timing.weekdays.length) throw new Error("Выберите дни недели");
      return { mode: timing.mode, first_at, timezone: Intl.DateTimeFormat().resolvedOptions().timeZone, until_at,
        ...(timing.mode === "custom" ? { interval_weeks: timing.intervalWeeks, weekdays: timing.weekdays } : {}) };
  }
  async function openPreview(saved: Campaign, schedule?: Schedule) {
    const result = await request<Preview>(`/assistant/campaigns/${saved.id}/preview`, { method: "POST", body: JSON.stringify({ revision: saved.revision }) });
    setDetail(saved); setSelection(saved.id); setPreview({ ...result, schedule }); setDelivery(undefined); setError("");
  }
  async function savedDefinition(value: Campaign, reusable = false) {
    const latest = await request<Campaign>(`/assistant/campaigns/${value.id}`, { cache: "no-store" });
    if (latest.state === "draft" && (!reusable || latest.reusable)) return latest;
    const definition = { ...editable(latest), reusable: latest.state === "draft" || reusable };
    if (latest.state !== "draft") { definition.id = crypto.randomUUID().replaceAll("-", ""); definition.revision = 0; }
    const saved = await request<Campaign>("/assistant/campaigns", { method: "POST", body: JSON.stringify(definition) });
    await load(); return saved;
  }
  async function sendSaved(value: Campaign) {
    await openPreview(await savedDefinition(value));
  }
  async function planSaved(value: Campaign) {
    const saved = await savedDefinition(value, true);
    setTiming({ ...defaultTiming, mode: "once" }); setDelivery(saved);
  }
  async function reviewEditor(plan = false) {
    const saved = editor?.revision && JSON.stringify(editor) === baseline && (!plan || editor.reusable)
      ? await request<Campaign>(`/assistant/campaigns/${editor.id}`) : await saveDraft(plan);
    if (!saved) return;
    if (plan) { setTiming({ ...defaultTiming, mode: "once" }); setDelivery(saved); }
    else await openPreview(saved);
  }
  async function send() {
    if (!preview) return;
    const saved = await request<Campaign>(`/assistant/campaigns/${preview.campaign.id}/${preview.schedule ? "schedule" : "send"}`, { method: "POST",
      body: JSON.stringify({ revision: preview.campaign.revision, confirmation: preview.confirmation, ...(preview.schedule ? { schedule: preview.schedule } : {}) }) });
    setPreview(undefined); setEditor(undefined); setBaseline(""); setDetail(saved); setSelection(saved.id);
    notify.success(preview.schedule ? "Расписание сохранено" : "Рассылка поставлена в очередь"); await load();
  }
  function questionPatch(index: number, patch: Partial<Question>) {
    setEditor(old => old && ({ ...old, questions: old.questions.map((question, i) => i === index ? { ...question, ...patch } : question) }));
  }
  function changeKind(kind: Draft["kind"]) {
    setEditor(old => old && ({ ...old, kind, questions: kind === "message" ? [] : kind === "poll" ? [{ ...(old.questions[0] ?? newQuestion()), kind: "choice", options: old.questions[0]?.kind === "choice" ? old.questions[0].options : ["", ""] }] : old.questions.length ? old.questions : [newQuestion()] }));
  }
  const locked = busy || blocked;
  const names = new Map(overview?.recipients.map(item => [item.telegram_id, item.name]));
  const selectedIds = new Set(editor?.audience.ids ?? []);
  const visibleRecipients = (overview?.recipients ?? []).filter(item => `${item.name} ${item.telegram_id}`.toLowerCase().includes(search.toLowerCase()));
  const chosenCount = overview?.recipients.filter(item => item.eligible && (editor?.audience.mode === "all" || editor?.audience.mode === "subscribers" && item.subscriber || selectedIds.has(item.telegram_id))).length ?? 0;
  const recipientCount = (value: Draft) => overview?.recipients.filter(item => item.eligible && (value.audience.mode === "all" || value.audience.mode === "subscribers" && item.subscriber || value.audience.mode === "selected" && value.audience.ids.includes(item.telegram_id))).length ?? 0;
  const unavailable = !overview?.ready ? "Отправка недоступна: включите NoderaBot и обновите Nodera." : "Нет доступных получателей. Пользователь должен запустить бота и разрешить рассылки.";
  const history = overview?.items.filter(item => item.title.toLowerCase().includes(historySearch.toLowerCase()) &&
    (historyFilter === "all" || (historyFilter === "templates" ? item.state === "draft" : historyFilter === "scheduled" ? item.schedule?.enabled : item.state !== "draft")));

  const timingFields = <div className="campaignTiming">
            <label>Когда отправлять<select aria-label={"Когда отправлять"} disabled={locked} value={timing.mode} onChange={event => { setTiming({ ...timing, mode: event.target.value as Timing["mode"] }); }}>{Object.entries(scheduleNames).map(([key, label]) => <option value={key} key={key}>{label}</option>)}</select></label>
            {timing.mode !== "now" && <>
              <label>Первая отправка<input aria-label={"Первая отправка"} type="datetime-local" required disabled={locked} value={timing.firstAt} onChange={event => setTiming({ ...timing, firstAt: event.target.value })}/><small>{Intl.DateTimeFormat().resolvedOptions().timeZone}</small></label>
              <label>Окончание, необязательно<input aria-label={"Окончание, необязательно"} type="datetime-local" disabled={locked} value={timing.untilAt} onChange={event => setTiming({ ...timing, untilAt: event.target.value })}/></label>
              {timing.mode === "custom" && <><label>Повторять каждые, недель<input aria-label={"Повторять каждые, недель"} type="number" min={1} max={52} required disabled={locked} value={timing.intervalWeeks} onChange={event => setTiming({ ...timing, intervalWeeks: Number(event.target.value) })}/></label>
              <div className="campaignWeekdays" role="group" aria-label="Дни отправки">{weekdayNames.map((day, index) => <button type="button" key={day} disabled={locked} aria-pressed={timing.weekdays.includes(index)} onClick={() => setTiming({ ...timing, weekdays: timing.weekdays.includes(index) ? timing.weekdays.filter(value => value !== index) : [...timing.weekdays, index] })}>{day}</button>)}</div></>}
              <small className="campaignScheduleHint">{timing.mode === "custom" ? "В выбранные дни, в указанное время. Первая дата задаёт начало расписания." : "Время повторений отсчитывается от первой отправки."} Аудитория проверяется при каждом запуске. Панель можно закрыть.</small>
            </>}
          </div>;

  return <section className="campaignWorkspace" hidden={!active} aria-label="Рассылки владельца">
    <header className="noderaSettings noderaBlockHead campaignToolbar"><div><h2>Сообщения пользователям</h2><span className="campaignAudienceCount">{overview ? `${overview.recipients.filter(item => item.eligible).length} доступных получателей · Telegram` : "Telegram"}</span></div>
      <button type="button" className="primaryButton" disabled={locked || Boolean(editor)} onClick={() => begin()}><ChatIcon name="plus"/>Создать рассылку</button></header>
    {!overview && !error && <p role="status">Загружаем рассылки…</p>}
    {overview && !overview.ready && <div className="campaignSetup"><strong>Подготовьте Telegram-бота</strong><p>Для отправки и сбора ответов включите NoderaBot и обновите Nodera. Черновики можно создавать сейчас.</p>
      <button type="button" className="ghostButton" disabled={locked} onClick={() => void onUpdate()}>Обновить Nodera</button></div>}
    {!editor && !detail && <div className="campaignPresets" aria-label="Готовые заготовки"><small>Начать с заготовки</small>{Object.entries(presets).map(([key, preset]) => <button type="button" className="ghostButton" disabled={locked} key={key} onClick={() => applyPreset(key as keyof typeof presets)}>{preset.label}</button>)}</div>}
    <div className={`campaignColumns ${!editor && !detail ? "isBrowsing" : ""}`}>
      <aside className="noderaSettings campaignHistory" aria-label="История рассылок">
        <h3>Рассылки <span>{overview?.items.length ?? 0}</span></h3>
        <input type="search" aria-label="Поиск рассылок" placeholder="Найти рассылку" value={historySearch} onChange={event => setHistorySearch(event.target.value)}/>
        <div className="campaignHistoryFilters" aria-label="Статус рассылок">{([['all','Все'],['templates','Заготовки'],['scheduled','По расписанию'],['runs','Запуски']] as const).map(([key,label]) => <button key={key} type="button" aria-pressed={historyFilter === key} onClick={() => setHistoryFilter(key)}>{label}</button>)}</div>
        {overview?.items.length === 0 && <p>Пока нет рассылок. Создайте уведомление или задайте пользователям вопрос.</p>}
        {Boolean(overview?.items.length) && history?.length === 0 && <p>По этим условиям рассылок нет.</p>}
        {history?.map(item => <div className="campaignHistoryEntry" key={item.id}><button type="button" className="campaignHistoryItem" aria-pressed={selection === item.id}
          disabled={locked || Boolean(editor)} onClick={() => { setSelection(item.id); setDetail(undefined); setOffset(0); }}>
          <strong>{item.title}</strong><span>{kindNames[item.kind]} · {campaignState(item)}</span>
          <small>{item.schedule?.enabled && item.schedule.next_at ? `Следующая: ${date(item.schedule.next_at)}` : date(item.created_at)}{item.state !== "draft" && (item.kind === "message" ? ` · ${item.delivery_counts.sent ?? 0}/${item.recipient_count} отправлено` : ` · ${item.respondents}/${item.recipient_count} ответили`)}</small></button>
          {item.state === "draft" && <div className="campaignRowActions"><button type="button" className="primaryButton" aria-label={`Отправить сейчас: ${item.title}`} disabled={locked || Boolean(editor) || !overview?.ready || !recipientCount(item)} onClick={() => void perform(() => sendSaved(item))}>Отправить сейчас</button>
            {!item.schedule?.enabled && <button type="button" className="ghostButton" aria-label={`Запланировать: ${item.title}`} disabled={locked || Boolean(editor) || !overview?.ready || !recipientCount(item)} onClick={() => void perform(() => planSaved(item))}>Запланировать</button>}
            <small>{recipientCount(item)} получателей</small></div>}
          {item.state === "draft" && (!overview?.ready || !recipientCount(item)) && <small className="campaignUnavailable">{unavailable}</small>}
          </div>)}
      </aside>
      <div className="campaignMain" hidden={!editor && !detail}>
        {editor ? <form className="campaignEditor" onInvalidCapture={event => { (event.target as HTMLElement).closest("details")?.setAttribute("open", ""); }} onSubmit={event => { event.preventDefault(); void perform(async () => { const saved = await saveDraft(); if (saved) { setEditor(undefined); setBaseline(""); notify.success("Сохранено. Рассылка ещё не отправлена."); } }); }}>
          <div className="campaignSectionHeading"><h3>{editor.reusable ? "Заготовка рассылки" : editor.revision ? "Черновик" : "Новая рассылка"}</h3><span>{dirty ? "Есть изменения" : editor.revision ? "Сохранена" : "Не отправлена"}</span></div>
          {!editor.revision && <div className="campaignPresets" aria-label="Готовые заготовки"><small>Начать с заготовки</small>{Object.entries(presets).map(([key, preset]) => <button type="button" className="ghostButton" disabled={locked} key={key} onClick={() => applyPreset(key as keyof typeof presets)}>{preset.label}</button>)}</div>}
          <fieldset disabled={locked}>
            <div className="campaignStep"><span>1</span><strong>Сообщение</strong><small>Выберите формат и заполните текст</small></div>
            <div className="campaignFormRow"><label>Формат<select value={editor.kind} onChange={event => changeKind(event.target.value as Draft["kind"])}>{Object.entries(kindNames).map(([key, name]) => <option key={key} value={key}>{name}</option>)}</select></label>
            <label>Название<input required maxLength={120} value={editor.title} placeholder="Например, плановые работы" onChange={event => setEditor({ ...editor, title: event.target.value })}/></label></div>
            <p className="campaignFormatHint">{editor.kind === "message" ? "Уведомление — одно сообщение без ответа." : editor.kind === "poll" ? "Голосование — один вопрос с вариантами ответа." : "Анкета — несколько вопросов, включая свободный ответ."}</p>
            <label>{editor.kind === "message" ? "Текст уведомления" : "Вступление"}<textarea aria-label={editor.kind === "message" ? "Текст уведомления" : "Вступление"} rows={3} required={editor.kind === "message"} maxLength={3000} value={editor.text}
              placeholder={editor.kind === "message" ? "Что пользователям нужно знать?" : "Расскажите, зачем нужен опрос и сколько времени он займёт."} onChange={event => setEditor({ ...editor, text: event.target.value })}/></label>
            {editor.kind !== "message" && <><div className="campaignSectionHeading"><h4>Вопросы</h4><span>Ответы видны владельцу панели</span></div>
              {editor.questions.map((question, index) => <details className="campaignQuestion" key={index} open={index === editor.questions.length - 1}>
                <summary>Вопрос {index + 1}<span>{question.text || (question.kind === "text" ? "Свободный текст" : "Выбор вариантов")}</span></summary><div className="campaignQuestionFields">
                <div className="campaignSectionHeading"><strong>Вопрос {index + 1}</strong>{editor.kind === "survey" && editor.questions.length > 1 && <button type="button" className="ghostButton" onClick={() => setEditor({ ...editor, questions: editor.questions.filter((_, i) => i !== index) })}>Удалить вопрос</button>}</div>
                {editor.kind === "survey" && <label>Тип ответа<select value={question.kind} onChange={event => questionPatch(index, { kind: event.target.value as Question["kind"], options: event.target.value === "text" ? [] : ["", ""], multiple: false })}><option value="choice">Выбор вариантов</option><option value="text">Свободный текст</option></select></label>}
                <label>Текст вопроса<textarea required rows={2} maxLength={300} value={question.text} onChange={event => questionPatch(index, { text: event.target.value })}/></label>
                {question.kind === "choice" && <><label>Варианты ответа, каждый с новой строки<textarea required rows={4} value={question.options.join("\n")} placeholder={"Да\nНет"} onChange={event => questionPatch(index, { options: event.target.value.split("\n") })}/><small>От 2 до 10 вариантов, до 100 символов каждый.</small></label>
                  <label className="campaignCheck"><input type="checkbox" checked={question.multiple} onChange={event => questionPatch(index, { multiple: event.target.checked })}/>Можно выбрать несколько вариантов</label></>}
              </div></details>)}
              {editor.kind === "survey" && <button type="button" className="ghostButton" disabled={editor.questions.length >= 10} onClick={() => setEditor({ ...editor, questions: [...editor.questions, newQuestion()] })}><ChatIcon name="plus"/>Добавить вопрос</button>}
              <p className="campaignFormatHint">Вопросы анкеты приходят по одному. Ответы сохраняются отдельно от переписки с AI.</p></>}
            <div className="campaignStep"><span>2</span><strong>Получатели</strong><small>{chosenCount} получат рассылку</small></div>
            <label>Аудитория<select value={editor.audience.mode} onChange={event => setEditor({ ...editor, audience: { mode: event.target.value as Audience["mode"], ids: [] } })}>
              <option value="all">Все пользователи бота</option><option value="subscribers">С привязанной подпиской</option><option value="selected">Выбранные пользователи</option></select></label>
            <details className="campaignHelp"><summary>Кто получит рассылку</summary><p>Только пользователи, которые запускали этого бота и не отключили рассылки. Заблокированные исключаются.</p></details>
            {editor.audience.mode === "selected" && <div className="campaignRecipients"><label>Поиск получателя<input value={search} onChange={event => setSearch(event.target.value)} placeholder="Имя или Telegram ID"/></label>
              <div className="campaignRecipientList">{visibleRecipients.slice(0,100).map(item => <label key={item.telegram_id}><input type="checkbox" disabled={!item.eligible} checked={selectedIds.has(item.telegram_id)}
                onChange={event => setEditor({ ...editor, audience: { mode: "selected", ids: event.target.checked ? [...editor.audience.ids, item.telegram_id] : editor.audience.ids.filter(id => id !== item.telegram_id) } })}/>
                <span>{item.name}<small>{item.telegram_id}{!item.eligible && ` · ${excludedNames[item.excluded_reason]}`}</small></span></label>)}</div>{visibleRecipients.length>100 && <small>Показаны первые 100 пользователей. Уточните поиск, чтобы найти остальных.</small>}</div>}
          </fieldset>
          <label className="campaignCheck"><input type="checkbox" disabled={locked} checked={editor.reusable ?? false} onChange={event => setEditor({ ...editor, reusable: event.target.checked })}/>Сохранить как заготовку для повторных отправок</label>
          <footer className="campaignEditorFooter"><div className="campaignSendSummary"><strong>{chosenCount} получателей</strong><span>Проверка сообщения и получателей перед отправкой</span></div><div className="campaignActions">
            <button type="button" className="primaryButton" disabled={locked || !overview?.ready || !chosenCount} onClick={event => { if (event?.currentTarget.closest('form')?.reportValidity() === false) return; void perform(() => reviewEditor()); }}>Отправить сейчас</button>
            <button type="button" className="ghostButton" disabled={locked || !overview?.ready || !chosenCount} onClick={event => { if (event?.currentTarget.closest('form')?.reportValidity() === false) return; void perform(() => reviewEditor(true)); }}>Запланировать</button>
            <button type="submit" className="ghostButton" disabled={locked}>{editor.reusable ? "Сохранить заготовку" : "Сохранить черновик"}</button>
            <button type="button" className="ghostButton" disabled={busy} onClick={() => { setEditor(undefined); setBaseline(""); }}>{dirty ? "Отменить изменения" : "Закрыть редактор"}</button></div>
            {(!overview?.ready || !chosenCount) && <p className="campaignUnavailable">{unavailable}</p>}
          </footer>
        </form> : detail ? <article className="campaignDetail">
          <div className="campaignSectionHeading"><div><span className="campaignKind">{kindNames[detail.kind]}</span><h3>{detail.title}</h3><p>{campaignState(detail)}</p></div>
            <div className="campaignActions">
              <button type="button" className="primaryButton" disabled={locked || !overview?.ready || !recipientCount(detail)} onClick={() => void perform(() => sendSaved(detail))}>{detail.state === "draft" ? "Отправить сейчас" : "Отправить снова"}</button>
              {!detail.schedule?.enabled && <button type="button" className="ghostButton" disabled={locked || !overview?.ready || !recipientCount(detail)} onClick={() => void perform(() => planSaved(detail))}>Запланировать</button>}
              {detail.state === "draft" && !detail.schedule?.enabled && <button type="button" className="ghostButton" disabled={locked} onClick={() => begin(detail)}>Редактировать</button>}
              {detail.schedule?.enabled && <button type="button" className="ghostButton" disabled={locked} onClick={() => void perform(async () => { setDetail(await request<Campaign>(`/assistant/campaigns/${detail.id}/schedule`, { method: "DELETE", body: JSON.stringify({ revision: detail.revision }) })); await load(); notify.success("Расписание приостановлено"); })}>Приостановить расписание</button>}
              <button type="button" className="ghostButton" disabled={locked} onClick={() => { setDetail(undefined); setSelection(undefined); }}>К списку</button>
              {detail.state === "active" && <button type="button" className="ghostButton" disabled={locked} onClick={() => setConfirm("close")}>Завершить</button>}
              {detail.state !== "active" && <button type="button" className="ghostButton" disabled={locked} onClick={() => setConfirm("delete")}>Удалить</button>}</div></div>
          {(!overview?.ready || !recipientCount(detail)) && <p className="campaignUnavailable">{unavailable}</p>}
          {detail.state === "draft" && !detail.run_count && !detail.schedule?.enabled && <p className="campaignSavedState">Сохранено, ещё не отправлено. Нажмите «Отправить сейчас» или «Запланировать».</p>}
          {detail.state === "draft" ? <p>{detail.reusable ? `Заготовка · запусков: ${detail.run_count ?? 0}` : "Черновик"} · Аудитория: {detail.audience.mode === "all" ? "Все пользователи" : detail.audience.mode === "subscribers" ? "Подписчики" : `Выбранные · ${detail.audience.ids.length}`}</p> : <div className="campaignMetrics"><div><strong>{detail.recipient_count}</strong><span>Получателей</span></div><div><strong>{detail.delivery_counts.sent ?? 0}</strong><span>Отправлено</span></div>
            <div><strong>{detail.pending_steps}</strong><span>Сообщений в очереди</span></div><div><strong>{detail.respondents}</strong><span>Ответили</span></div><div><strong>{detail.completed_responses}</strong><span>Завершили опрос</span></div></div>}
          {detail.schedule && <div className="campaignScheduleCard"><strong>{scheduleNames[detail.schedule.mode]}{!detail.schedule.enabled && " · Не активно"}</strong>
            <p>{detail.schedule.mode === "custom" && `${detail.schedule.weekdays?.map(day => weekdayNames[day]).join(", ")} · каждые ${detail.schedule.interval_weeks} нед. · `}{detail.schedule.next_at ? `Следующая отправка: ${scheduleDate(detail.schedule.next_at, detail.schedule.timezone)}` : "Следующая отправка не назначена"} · {detail.schedule.timezone}</p>
            {detail.schedule.until_at && <small>До {scheduleDate(detail.schedule.until_at, detail.schedule.timezone)}</small>}{detail.schedule.last_error && <p role="status">{detail.schedule.last_error}</p>}</div>}
          {detail.source_id && <button type="button" className="ghostButton" disabled={locked} onClick={() => { setSelection(detail.source_id); setDetail(undefined); setOffset(0); }}>Открыть исходную заготовку</button>}
          <p className="campaignMessage">{detail.text}</p>
          {((detail.delivery_counts.failed ?? 0) + (detail.step_counts.failed ?? 0) > 0 || (detail.delivery_counts.unknown ?? 0) + (detail.step_counts.unknown ?? 0) > 0) && <div className="campaignDeliveryNotice"><strong>Есть сообщения без подтверждённой отправки</strong>
            <p>Ошибок: {(detail.delivery_counts.failed ?? 0) + (detail.step_counts.failed ?? 0)}. Результат неизвестен: {(detail.delivery_counts.unknown ?? 0) + (detail.step_counts.unknown ?? 0)}. Неопределённые отправки не повторяются автоматически, чтобы не создавать дубликаты.</p></div>}
          {detail.unconfirmed_closes > 0 && <p role="status">Закрытие {detail.unconfirmed_closes} голосований ожидается или не подтверждено Telegram.</p>}
          {detail.questions.map((question, index) => <section className="campaignResult" key={index}><h4>{index + 1}. {question.text}</h4>{detail.state !== "draft" && <p>Ответов: {detail.results[index]?.answered ?? 0}{question.multiple ? " · Можно выбрать несколько вариантов" : ""}</p>}
            {question.options.map((option, optionIndex) => <div className="campaignVote" key={optionIndex}><span>{option}</span>{detail.state !== "draft" && <><strong>{detail.results[index]?.counts[optionIndex] ?? 0}</strong><progress max={Math.max(1, detail.results[index]?.answered ?? 0)} value={detail.results[index]?.counts[optionIndex] ?? 0} aria-label={option}/></>}</div>)}</section>)}
          {Boolean(detail.answer_total) && <details className="campaignAnswerDetails"><summary>Ответы пользователей · {detail.answer_total}</summary><div className="campaignAnswers"><p>Ответы видны только владельцу панели.</p>
            {detail.answers?.map(answer => <div className="campaignAnswer" key={`${answer.telegram_id}:${answer.step}`}><strong>{names.get(answer.telegram_id) || answer.telegram_id}</strong><small>{date(answer.at)} · Вопрос {answer.step + 1}</small>
              <p>{Array.isArray(answer.answer) ? answer.answer.map(option => detail.questions[answer.step]?.options[option]).join(", ") : answer.answer}</p></div>)}
            <div className="campaignActions"><button type="button" className="ghostButton" disabled={locked || offset === 0} onClick={() => setOffset(Math.max(0, offset - 50))}>Назад</button>
              <span>{offset + 1}–{Math.min(offset + 50, detail.answer_total)} из {detail.answer_total}</span><button type="button" className="ghostButton" disabled={locked || offset + 50 >= detail.answer_total} onClick={() => setOffset(offset + 50)}>Далее</button></div></div></details>}
          {detail.deliveries && detail.deliveries.length > 0 && <details><summary>Неотправленные сообщения и исключённые получатели</summary><div className="campaignFailures">{detail.deliveries.map(item => <p key={`${item.recipient}:${item.step}`}>{names.get(item.recipient) || item.recipient} · {item.step < 0 ? "Вступление" : `Вопрос ${item.step + 1}`} · {deliveryNames[item.state] || item.state}</p>)}</div></details>}
        </article> : <div className="campaignEmpty"><ChatIcon name="telegram"/><h3>Расскажите о важном или спросите мнение</h3><p>Выберите рассылку слева или создайте новую. Перед отправкой вы увидите текст и точное число получателей.</p></div>}
      </div>
    </div>
    {delivery && <SettingsDialog title="Запланировать рассылку" wide blocked={locked || !overview?.ready || !recipientCount(delivery)} dismissible={!busy} close={() => { setDelivery(undefined); setError(""); }} submitLabel="Далее: проверить расписание"
      submit={() => void perform(async () => { const schedule = selectedSchedule(); await openPreview(await savedDefinition(delivery, true), schedule); })}>
      <h3>{delivery.title}</h3><p>{recipientCount(delivery)} получателей · {kindNames[delivery.kind]}</p>
      {timingFields}
    </SettingsDialog>}
    {preview && <SettingsDialog title={preview.schedule ? "Подтвердить расписание" : "Отправить рассылку"} wide blocked={locked} dismissible={!busy} close={() => { if (preview.schedule) setDelivery(preview.campaign); setPreview(undefined); setError(""); }} submit={() => void perform(send)} submitLabel={preview.schedule ? "Подтвердить расписание" : `Отправить сейчас · ${preview.recipients.length}`}>
      <div className="campaignPreview"><span className="campaignKind">{kindNames[preview.campaign.kind]}</span><h3>{preview.campaign.title}</h3><p className="campaignMessage">{preview.campaign.text}</p>
        {preview.campaign.questions.map((question, index) => <div className="campaignQuestion" key={index}><strong>{index + 1}. {question.text}</strong>{question.kind === "text" ? <p>Пользователь ответит текстом.</p> : <ul>{question.options.map((option, i) => <li key={i}>{option}</li>)}</ul>}{question.multiple && <small>Можно выбрать несколько вариантов.</small>}</div>)}
        {preview.campaign.kind !== "message" && <p>Ответы видит владелец панели. Вопросы анкеты придут по одному.</p>}
        <strong>Получателей: {preview.recipients.length}</strong><p>{preview.recipients.slice(0, 20).map(item => item.name).join(", ")}{preview.recipients.length > 20 ? ` и ещё ${preview.recipients.length - 20}` : ""}</p>
        {preview.excluded.length > 0 && <p>Исключено недоступных получателей: {preview.excluded.length}.</p>}
        {preview.schedule ? <div className="campaignScheduleCard"><strong>{scheduleNames[preview.schedule.mode]}</strong><p>Начало: {scheduleDate(preview.schedule.first_at, preview.schedule.timezone)} · {preview.schedule.timezone}</p>
          {preview.schedule.mode === "custom" && <p>{preview.schedule.weekdays?.map(day => weekdayNames[day]).join(", ")} · каждые {preview.schedule.interval_weeks} нед.</p>}{preview.schedule.until_at && <p>До {scheduleDate(preview.schedule.until_at, preview.schedule.timezone)}</p>}<p>Сохранение разрешит автоматические отправки по этому расписанию. Получатели определяются заново при каждом запуске по выбранной аудитории. После простоя будет выполнен один пропущенный запуск.</p></div> : <p>Нажатие кнопки запустит отправку реальным пользователям Telegram.{preview.campaign.reusable && " Заготовка останется доступна для следующих отправок."}</p>}</div>
    </SettingsDialog>}
    {confirm && detail && <SettingsDialog title={confirm === "close" ? "Завершить рассылку?" : detail.reusable ? "Удалить заготовку?" : "Удалить рассылку и ответы?"} blocked={locked} dismissible={!busy} close={() => setConfirm(undefined)} submitLabel={confirm === "close" ? "Завершить" : "Удалить"}
      submit={() => void perform(async () => { const action = confirm; await request(`/assistant/campaigns/${detail.id}${action === "close" ? "/close" : ""}`, { method: action === "close" ? "POST" : "DELETE" }); setConfirm(undefined); if (action === "delete") { setDetail(undefined); setSelection(undefined); } else setDetail(await request<Campaign>(`/assistant/campaigns/${detail.id}`)); await load(); })}>
      <p>{confirm === "close" ? "Новые сообщения больше не будут отправляться. Отправленные голосования будут закрыты, сбор ответов прекратится. Сообщение, уже находящееся в отправке, может прийти." : detail.reusable ? "Заготовка и её расписание будут удалены. Уже запущенные отправки останутся в истории и продолжат выполняться. Для остановки откройте нужный запуск." : "Черновик, история отправки и собранные ответы будут удалены из панели. Сообщения в Telegram останутся."}</p>
    </SettingsDialog>}
  </section>;
}
