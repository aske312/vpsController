"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { createApiClient } from "../../shared/lib/api-request";
import { LiveObservation } from "./live-observation";
import { useNotifier, usePageError } from "../../shared/notifications/notification-center";

type Policy = { enabled: boolean; errors_only: boolean; retention_days: number; max_events: number; revision: number };
type Evidence = {
  settings: Policy;
  summary: { requests: number; errors: number; affected_profiles: number; first_error_at: number | null; last_error_at: number | null };
  subscriptions: { attempts: number; succeeded: number; failed: number };
  events: { id: number; at: number; request_id: string; service: string; route: string; method: string; status: number; duration_ms: number; reason: string; profile_id: string | null }[];
};
type Connections = { available: boolean; observed_active_channels?: number; known_established_connections?: number; established_connections: number | null; channels_without_connection_count?: number };
const at = (value: number | null) => value === null ? "—" : new Date(value * 1000).toLocaleString("ru-RU");
function downloadLog(text: string, name: string) {
  const url = URL.createObjectURL(new Blob([text], { type: "text/plain;charset=utf-8" }));
  const link = document.createElement("a"); link.href = url; link.download = name; link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
function LogSwitch({ label, checked, disabled, onChange }: { label: string; checked: boolean; disabled: boolean; onChange: (value: boolean) => void }) {
  return <label className="opsField toggle"><span>{label}</span><span className="serviceToggle compact"><input type="checkbox" role="switch" aria-label={label} checked={checked} disabled={disabled} onChange={event => onChange(event.target.checked)}/><span/><em>{checked ? "ON" : "OFF"}</em></span></label>;
}

export function ObservabilityPanel({ request, busy, services = [] }: { request: ReturnType<typeof createApiClient>; busy: boolean; services?: { id: string; name: string }[] }) {
  const [data, setData] = useState<Evidence>();
  const [draft, setDraft] = useState<Policy>();
  const [savedPolicy, setSavedPolicy] = useState<Policy>();
  const [connections, setConnections] = useState<Connections>();
  const [loadError, setLoadError] = useState("");
  const notify = useNotifier("observability", "Диагностика служб");
  usePageError("observability-settings", "Настройки диагностики", loadError);
  const [working, setWorking] = useState(false);
  const [minutes, setMinutes] = useState(60);
  const [service, setService] = useState("");
  const [identity, setIdentity] = useState("");
  const [errors, setErrors] = useState(false);
  const [limit, setLimit] = useState(50);
  const [eventsShown, setEventsShown] = useState(false);
  const eventConsole = useRef<HTMLDetailsElement>(null);
  const [journalService, setJournalService] = useState("application");
  const [priority, setPriority] = useState("warning");
  const [journal, setJournal] = useState<string[]>();
  const generation = useRef(0);
  const load = useCallback(async () => {
    const current = ++generation.current;
    setWorking(true);
    try {
      const query = new URLSearchParams({ minutes: String(minutes), errors: String(errors), limit: String(limit) });
      if (service) query.set("service", service);
      if (identity.trim()) query.set("request_id", identity.trim());
      const result = await request<Evidence>(`/observability/events?${query}`);
      if (current !== generation.current) return;
      setData(result);
      setEventsShown(true);
      if (eventConsole.current) eventConsole.current.open = true;
      setDraft(previous => previous ?? result.settings);
      setSavedPolicy(previous => !previous || result.settings.revision >= previous.revision ? result.settings : previous);
    } catch (cause) {
      if (current === generation.current) notify.error(cause instanceof Error ? cause.message : "Журнал недоступен");
    } finally { if (current === generation.current) setWorking(false); }
  }, [request, minutes, service, identity, errors, limit, notify]);
  // Apply filters explicitly, so typing an ID does not send partial searches.
  useEffect(() => {
    let current = true;
    void request<Policy>("/observability/settings").then(value => { if (current) { setDraft(previous => previous ?? value); setSavedPolicy(previous => !previous || value.revision >= previous.revision ? value : previous); setLoadError(""); } })
      .catch(cause => { if (current) setLoadError(cause instanceof Error ? cause.message : "Настройки недоступны"); });
    const counter = generation;
    return () => { current = false; counter.current++; };
  }, [request]);
  const save = async () => {
    if (!draft) return;
    setWorking(true);
    try {
      const policy = await request<Policy>("/observability/settings", { method: "PUT", body: JSON.stringify(draft) });
      setDraft(policy);
      setSavedPolicy(policy);
      setLoadError("");
      notify.success("Настройки диагностики сохранены.");
      setData(previous => previous ? { ...previous, settings: policy } : previous);
    } catch (cause) { notify.error(cause instanceof Error ? cause.message : "Не удалось сохранить настройки"); }
    finally { setWorking(false); }
  };
  const observeConnections = async () => {
    setWorking(true);
    try { setConnections(await request<Connections>("/observability/connections")); }
    catch (cause) { notify.error(cause instanceof Error ? cause.message : "Соединения недоступны"); }
    finally { setWorking(false); }
  };
  const blocked = busy || working;
  const readJournal = async () => {
    setWorking(true);
    setJournal(undefined);
    try {
      const query = new URLSearchParams({ service: journalService, priority, minutes: String(minutes), limit: "120" });
      const result = await request<{ lines: string[] }>(`/observability/journal?${query}`);
      setJournal(result.lines);
    } catch (cause) { notify.error(cause instanceof Error ? cause.message : "Системный журнал недоступен"); }
    finally { setWorking(false); }
  };
  const eventLines = data?.events.map(event => `${at(event.at)}  ${event.service}  ${event.method} ${event.route}  ${event.status}  ${event.duration_ms}ms  ${event.reason || "—"}  request=${event.request_id || "—"}  profile=${event.profile_id || "—"}`) ?? [];
  return <details className="servicesLog servicesObservability">
    <summary className="operationsTitle"><p className="eyebrow">OBSERVABILITY</p><h3>Диагностика</h3></summary>
    <div className="operationsBody">
      <details className="observabilityJournal" open>
      <summary><strong>Запросы и ошибки</strong><small>Поиск событий и статистика</small></summary>
      <div className="observabilityDetailBody">
      <div className="servicesLogControls observabilityFilters">
        <label className="opsField"><span>Период</span><select value={minutes} disabled={blocked} onChange={event => { setMinutes(Number(event.target.value)); setJournal(undefined); }}><option value={60}>Час</option><option value={1440}>Сутки</option><option value={10080}>Неделя</option></select></label>
        <label className="opsField"><span>Слой</span><select value={service} disabled={blocked} onChange={event => setService(event.target.value)}><option value="">Все</option><option value="panel">Панель</option><option value="mihomo">Mihomo</option></select></label>
        <label className="opsField"><span>ID запроса</span><input value={identity} maxLength={32} placeholder="X-Request-ID" disabled={blocked} onChange={event => setIdentity(event.target.value)} /></label>
        <LogSwitch label="Только ошибки в списке" checked={errors} disabled={blocked} onChange={setErrors}/>
        <label className="opsField"><span>Строк</span><select aria-label="Количество событий" value={limit} disabled={blocked} onChange={event => setLimit(Number(event.target.value))}>{[10, 50, 100].map(value => <option key={value} value={value}>{value}</option>)}</select></label>
      </div>
      <div className="servicesLogActions"><button type="button" className="servicePrimary ghost" disabled={blocked} onClick={() => void load()}>Показать</button></div>
      {data && <>
        <dl className="observabilityStats"><div><dt>Запросы</dt><dd>{data.summary.requests}</dd></div><div><dt>Ошибки</dt><dd>{data.summary.errors}</dd></div><div><dt>Затронутые профили</dt><dd>{data.summary.affected_profiles}</dd></div><div><dt>Выдано конфигураций</dt><dd>{data.subscriptions.succeeded}</dd></div></dl>
        <p>Выдача конфигураций: успешно {data.subscriptions.succeeded}, ошибок {data.subscriptions.failed}. Первая ошибка: {at(data.summary.first_error_at)}; последняя: {at(data.summary.last_error_at)}.</p>
        {eventsShown && <details ref={eventConsole} className="observabilityConsole" open><summary>Последние события · {data.events.length}</summary><div className="observabilityTerminalHead"><small>Результат последнего показа</small><button type="button" className="servicePrimary ghost" disabled={!data.events.length} onClick={() => downloadLog(eventLines.join("\n"), "request-events.log")}>Скачать .log</button></div>
        <div className="observabilityTerminal" role="region" aria-label="Последние события" tabIndex={0}>{data.events.length ? data.events.map((event, index) => <div className={event.status >= 400 ? "isError" : ""} key={event.id}>{eventLines[index]}</div>) : <span className="observabilityEmpty">Событий в выбранном окне нет.</span>}</div></details>}
      </>}

      </div>
      </details>
      <details className="observabilityJournal">
      <summary><strong>Каналы Mihomo</strong><small>Активность и счётчики соединений</small></summary>
      <div className="observabilityDetailBody">
      <div className="servicesLogActions"><button type="button" className="servicePrimary ghost" disabled={blocked} onClick={() => void observeConnections()}>Проверить соединения</button></div>
      {connections && <p>{connections.available ? `Активных каналов: ${connections.observed_active_channels}. Установленных соединений: ${connections.established_connections ?? "полный счётчик недоступен"}; подтверждено доступными счётчиками: ${connections.known_established_connections}. Каналов без счётчика: ${connections.channels_without_connection_count}.` : "Наблюдения транспорта Mihomo недоступны."}</p>}
      </div>
      </details>
      <details className="observabilityJournal"><summary><strong>Журналы сервисов и системы</strong><small>Источник, уровень и период</small></summary>
        <div className="servicesLogControls">
          <label className="opsField"><span>Источник</span><select value={journalService} disabled={blocked} onChange={event => { setJournalService(event.target.value); setJournal(undefined); }}>
            <option value="application">Приложение</option><option value="system">Система</option><option value="dns">DNS · systemd-resolved</option><option value="gateway">Gateway · Caddy</option>
            {services.filter(item => !["application", "system", "dns", "gateway"].includes(item.id)).map(item => <option value={item.id} key={item.id}>{item.name}</option>)}
          </select></label>
          <label className="opsField"><span>Уровень и выше</span><select value={priority} disabled={blocked} onChange={event => { setPriority(event.target.value); setJournal(undefined); }}><option value="err">Ошибки</option><option value="warning">Предупреждения</option><option value="info">Информация</option><option value="debug">Отладка</option></select></label>
          <label className="opsField"><span>Период</span><select value={minutes} disabled={blocked} onChange={event => { setMinutes(Number(event.target.value)); setJournal(undefined); }}><option value={60}>Час</option><option value={1440}>Сутки</option><option value={10080}>Неделя</option></select></label>
        </div>
        <div className="servicesLogActions"><button type="button" className="servicePrimary ghost" disabled={blocked} onClick={() => void readJournal()}>Показать журнал</button></div>
        {journal && <><div className="observabilityTerminalHead"><small>Показано строк: {journal.length} · максимум 120</small><button type="button" className="servicePrimary ghost" disabled={!journal.length} onClick={() => downloadLog(journal.join("\n"), "service-journal.log")}>Скачать показанные строки</button></div><pre className="observabilityTerminal" tabIndex={0} aria-label="Журнал службы">{journal.length ? journal.join("\n") : "Записей по выбранным фильтрам нет."}</pre></>}
      </details>
      <LiveObservation request={request} services={services}/>
      {draft && <details className="observabilityJournal">
      <summary><strong>Сбор и хранение событий</strong><small>Запись, срок хранения и лимиты</small></summary>
      <form className="observabilityPolicy" onSubmit={event => { event.preventDefault(); void save(); }}>
        <div className="servicesLogControls observabilityPolicyFields">
          <LogSwitch label="Собирать события" checked={draft.enabled} disabled={blocked} onChange={enabled => setDraft({ ...draft, enabled })}/>
          <LogSwitch label="Сохранять только ошибки" checked={draft.errors_only} disabled={blocked} onChange={errors_only => setDraft({ ...draft, errors_only })}/>
          <label className="opsField"><span>Хранить дней</span><input type="number" min={1} max={90} required value={draft.retention_days} disabled={blocked} onChange={event => setDraft({ ...draft, retention_days: Number(event.target.value) })} /></label>
          <label className="opsField"><span>Лимит событий</span><input type="number" min={100} max={100000} required value={draft.max_events} disabled={blocked} onChange={event => setDraft({ ...draft, max_events: Number(event.target.value) })} /></label>
        </div>
        <p>Сокращение срока или лимита удаляет старые события. При сохранении только ошибок успешные выдачи в статистике не учитываются.</p>
        <div className="servicesLogActions"><button className="servicePrimary" disabled={blocked}>Сохранить сбор событий</button><button type="button" className="servicePrimary ghost" disabled={blocked || !savedPolicy} onClick={() => setDraft(savedPolicy)}>Отменить правки</button></div>
      </form></details>}
    </div>
  </details>;
}
