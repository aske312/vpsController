"""Reusable definitions and durable, calendar-based Telegram campaign schedules."""
import json
import time
import uuid
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from pydantic import BaseModel, Field, StrictInt, model_validator

import assistant_campaigns as campaigns
import assistant_control as control


class Schedule(BaseModel):
    model_config = {'extra': 'forbid'}
    mode: Literal['once', 'daily', 'weekly', 'custom'] = 'once'
    first_at: int = Field(strict=True, gt=0, le=4102444800)
    timezone: str = Field(min_length=1, max_length=128)
    interval_weeks: int = Field(default=1, strict=True, ge=1, le=52)
    weekdays: list[StrictInt] = Field(default_factory=list, max_length=7)
    until_at: int | None = Field(default=None, strict=True, gt=0, le=4102444800)

    @model_validator(mode='after')
    def valid(self):
        try: ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError): raise ValueError('Выберите часовой пояс из списка IANA')
        if self.mode == 'custom':
            if not self.weekdays or any(day < 0 or day > 6 for day in self.weekdays):
                raise ValueError('Выберите дни недели')
            self.weekdays = sorted(set(self.weekdays))
        elif self.weekdays or self.interval_weeks != 1:
            raise ValueError('Дни недели и интервал относятся к своему расписанию')
        if self.until_at is not None and self.until_at <= self.first_at:
            raise ValueError('Дата окончания должна быть позже начала')
        return self


class Configure(campaigns.Launch):
    schedule: Schedule


def next_after(config, now):
    """Keep the chosen wall time across DST; skip missed repeat slots after downtime."""
    if config['mode'] == 'once':
        return config['first_at'] if config['first_at'] > now else None
    zone = ZoneInfo(config['timezone'])
    first = datetime.fromtimestamp(config['first_at'], zone)
    if config['first_at'] > now and (config['mode'] != 'custom' or first.weekday() in config['weekdays']):
        return config['first_at']
    today = datetime.fromtimestamp(now, zone).date()
    if config['mode'] == 'custom':
        anchor = first.date() - timedelta(days=first.weekday())
        day = max(first.date(), today)
        for _ in range(7 * 53):
            candidate = first + timedelta(days=(day - first.date()).days)
            if (((day - anchor).days // 7) % config['interval_weeks'] == 0
                    and day.weekday() in config['weekdays'] and candidate.timestamp() > now): break
            day += timedelta(days=1)
        else: return None
    else:
        days = 1 if config['mode'] == 'daily' else 7
        periods = max(0, (today - first.date()).days // days)
        candidate = first + timedelta(days=periods * days)
        # A missing spring-forward wall time moves forward by the DST gap.
        if candidate.timestamp() <= now: candidate += timedelta(days=days)
    result = candidate.timestamp()
    return None if config.get('until_at') is not None and result > config['until_at'] else result


def start_run(api, db, row, recipients, token, now):
    existing = db.execute('SELECT run FROM campaign_runs WHERE source=? AND token=?', (row['id'], token)).fetchone()
    if existing: return existing['run']
    if db.execute('SELECT COUNT(*) FROM campaign_runs r JOIN campaigns c ON c.id=r.source WHERE c.bot=?', (row['bot'],)).fetchone()[0] >= campaigns.MAX_RUNS:
        raise HTTPException(409, 'Очистите старые отправки: достигнут лимит истории')
    identity = uuid.uuid4().hex
    config = {**campaigns.definition(api, row), 'id': identity, 'reusable': False}
    db.execute('''INSERT INTO campaigns(id,bot,definition,kind,state,revision,created,updated,audience)
                  VALUES(?,?,?,?,?,?,?,?,?)''',
               (identity, row['bot'], campaigns.seal(api, identity, 'definition', config), row['kind'],
                'active', 1, now, now, json.dumps([item['telegram_id'] for item in recipients])))
    db.execute('INSERT INTO campaign_runs VALUES(?,?,?)', (row['id'], token, identity))
    db.executemany("INSERT INTO deliveries(campaign,recipient,step,state,due) VALUES(?,?,-1,'pending',?)",
                   [(identity, item['telegram_id'], now) for item in recipients])
    return identity


def configure(api, identity, payload):
    settings = control.read(api)
    campaigns.require_ready(settings)
    config = payload.schedule.model_dump()
    now = time.time()
    with campaigns.database(api) as db:
        row = campaigns.get_row(db, identity, settings)
        existing = db.execute('SELECT * FROM campaign_schedules WHERE source=?', (identity,)).fetchone()
        if existing and existing['confirmation'] == payload.confirmation:
            if json.loads(existing['config']) != config: raise HTTPException(409, 'Откройте предварительный просмотр снова')
            return campaigns.public(api, db, row, details=True)
        if db.execute('SELECT 1 FROM campaign_runs WHERE run=?', (identity,)).fetchone():
            raise HTTPException(409, 'Настройте расписание исходной рассылки')
        if row['state'] != 'draft' and not db.execute('SELECT 1 FROM campaign_repeat_previews WHERE campaign=? AND confirmation=?', (identity, payload.confirmation)).fetchone():
            raise HTTPException(409, 'Откройте новый предварительный просмотр для расписания')
        selected, _ = campaigns.audience_rows(api, settings, campaigns.definition(api, row))
        if (row['revision'] != payload.revision or row['confirmation'] != payload.confirmation
                or not row['preview_expires'] or row['preview_expires'] < now
                or campaigns.digest(selected) != row['preview_digest'] or not selected):
            raise HTTPException(409, 'Черновик или аудитория изменились; откройте предварительный просмотр снова')
        if config['first_at'] <= now: raise HTTPException(409, 'Выберите время в будущем')
        if db.execute('SELECT 1 FROM campaign_runs WHERE source=? AND token=?', (identity, payload.confirmation)).fetchone():
            raise HTTPException(409, 'Этот просмотр уже использован для отправки; откройте новый')
        first_due = next_after(config, config['first_at'] - 1)
        if first_due is None: raise HTTPException(409, 'В выбранный период нет дней отправки')
        db.execute('''INSERT INTO campaign_schedules(source,config,confirmation,enabled,next_at) VALUES(?,?,?,1,?)
                      ON CONFLICT(source) DO UPDATE SET config=excluded.config,confirmation=excluded.confirmation,
                      enabled=1,next_at=excluded.next_at,last_error='' ''',
                   (identity, json.dumps(config), payload.confirmation, first_due))
        return campaigns.public(api, db, row, details=True)


def pause(api, identity, payload):
    settings = control.read(api)
    with campaigns.database(api) as db:
        row = campaigns.get_row(db, identity, settings)
        if row['revision'] != payload.revision: raise HTTPException(409, 'Заготовка изменилась; обновите страницу')
        db.execute('UPDATE campaign_schedules SET enabled=0,next_at=NULL WHERE source=?', (identity,))
        return campaigns.public(api, db, row, details=True)


def enqueue_due(api, db, settings, now):
    due = db.execute('''SELECT s.* FROM campaign_schedules s JOIN campaigns c ON c.id=s.source
                       WHERE s.enabled=1 AND s.next_at<=? AND c.bot=? ORDER BY s.next_at LIMIT 5''',
                     (now, campaigns.scope(settings))).fetchall()
    for schedule in due:
        row = campaigns.get_row(db, schedule['source'], settings)
        config = json.loads(schedule['config'])
        selected, _ = campaigns.audience_rows(api, settings, campaigns.definition(api, row))
        next_at = next_after(config, now)
        error = ''
        if config.get('until_at') is not None and now > config['until_at']:
            error = 'Расписание завершено'
            next_at = None
        elif not selected:
            error = 'Запуск пропущен: нет доступных получателей'
        else:
            try:
                start_run(api, db, row, selected, f"schedule:{schedule['confirmation']}:{schedule['next_at']}", now)
            except HTTPException as cause:
                if cause.status_code != 409: raise
                error = str(cause.detail)
                next_at = None
        db.execute('UPDATE campaign_schedules SET enabled=?,next_at=?,last_at=?,last_error=? WHERE source=?',
                   (int(next_at is not None), next_at, now, error, row['id']))
