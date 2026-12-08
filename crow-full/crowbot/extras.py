"""Standalone equipment, challenges, schedule import and durable input drafts."""
import copy
import json
from datetime import datetime
from .errors import GameError


class ExtrasMixin:
    def save_draft(self, uid, data):
        with self.connect() as c:
            if data is None:
                c.execute('DELETE FROM drafts WHERE owner=?', (uid,))
            else:
                c.execute('INSERT INTO drafts VALUES(?,?) ON CONFLICT(owner) DO UPDATE SET data=excluded.data', (uid, json.dumps(data)))

    def load_draft(self, uid):
        with self.connect() as c:
            r = c.execute('SELECT data FROM drafts WHERE owner=?', (uid,)).fetchone()
            return json.loads(r[0]) if r else None

    def _do_journal(self, c, u, now):
        return [dict(r) for r in c.execute('SELECT source,at,xp,coins,tickets FROM rewards WHERE owner=? ORDER BY id DESC LIMIT 25', (u['id'],))]

    def _do_task_rename(self, c, u, now, task_id, title):
        t = self._task(c, u['id'], task_id)
        title = ' '.join(title.split())
        if not 1 <= len(title) <= 240:
            raise GameError('Название: от 1 до 240 символов.')
        t['title'] = title
        self._save_task(c, t)
        return 'Название изменено. Право на награду не изменилось.'

    def _do_focus_cancel(self, c, u, now):
        a = self._activity(c, u['id'], 'focus')
        if not a or a['claimed']:
            return 'Активной фокус-сессии нет.'
        a['claimed'] = True
        a['cancelled'] = True
        self._save_activity(c, a)
        return 'Фокус остановлен без награды и прогресса целей.'

    def _do_unequip(self, c, u, now, slot):
        if slot not in u['equipment']:
            raise GameError('Слоты: main, accessory.')
        u['equipment'][slot] = None
        return 'Снаряжение снято.'

    def _do_upgrade(self, c, u, now, item):
        cfg = self.cfg['upgrades']
        if u['level'] < cfg['level']:
            raise GameError(f'Улучшения открываются на уровне {cfg["level"]}.')
        info = self.cfg['items'].get(item)
        if not info or info['slot'] == 'consumable' or not u['inventory'].get(item):
            raise GameError('Можно улучшать только постоянное снаряжение из инвентаря.')
        level = u['upgrades'].get(item, 0)
        if level >= cfg['max']:
            raise GameError('Достигнут максимальный уровень улучшения.')
        materials, coins = cfg['material_base'] * (level + 1), cfg['coin_base'] * (level + 1)
        if u['materials'] < materials or u['coins'] < coins:
            raise GameError(f'Нужно {materials} материалов и {coins} жетонов.')
        u['materials'] -= materials
        u['coins'] -= coins
        u['upgrades'][item] = level + 1
        self._event(c, u['id'], 'upgrade', now, data={'item': item, 'coins': coins, 'materials': materials})
        return f'{info["name"]}: улучшение +{level + 1}. Бонус теперь {info["bonus"] + level + 1} п. п.'

    def _do_challenges(self, c, u, now):
        cfg = self.cfg['challenges']
        if u['level'] < cfg['level']:
            raise GameError(f'Цепочка испытаний откроется на уровне {cfg["level"]}.')
        chain = u.get('challenge')
        if chain is None:
            cursor = c.execute('SELECT COALESCE(MAX(id),0) FROM events WHERE owner=?', (u['id'],)).fetchone()[0]
            chain = u['challenge'] = {'stage': 0, 'cursor': cursor}
        if chain['stage'] >= len(cfg['stages']):
            return 'Цепочка завершена! Звание: Мастер планирования.'
        stage = cfg['stages'][chain['stage']]
        count = c.execute('SELECT COALESCE(SUM(amount),0) FROM events WHERE owner=? AND kind=? AND id>?',
                          (u['id'], stage['kind'], chain['cursor'])).fetchone()[0]
        return f'Испытание {chain["stage"] + 1}/{len(cfg["stages"])}: {stage["name"]}. Прогресс {min(count,stage["count"]):g}/{stage["count"]}. Подтвердить: /challenge_claim'

    def _do_challenge_claim(self, c, u, now):
        self._do_challenges(c, u, now)
        chain, stages = u['challenge'], self.cfg['challenges']['stages']
        if chain['stage'] >= len(stages):
            return 'Звание уже получено.'
        stage = stages[chain['stage']]
        count = c.execute('SELECT COALESCE(SUM(amount),0) FROM events WHERE owner=? AND kind=? AND id>?',
                          (u['id'], stage['kind'], chain['cursor'])).fetchone()[0]
        if count + 1e-9 < stage['count']:
            raise GameError('Условия этапа ещё не выполнены.')
        chain['stage'] += 1
        chain['cursor'] = c.execute('SELECT COALESCE(MAX(id),0) FROM events WHERE owner=?', (u['id'],)).fetchone()[0]
        if chain['stage'] == len(stages) and 'Мастер планирования' not in u['achievements']:
            u['achievements'].append('Мастер планирования')
        return self._do_challenges(c, u, now)

    def _achievements(self, c, u, now):
        self._base_achievements(c, u, now)
        events = [(r['kind'], r['at'], json.loads(r['data'])) for r in c.execute('SELECT kind,at,data FROM events WHERE owner=?', (u['id'],))]
        count = lambda k: sum(1 for kind, _, _ in events if kind == k)
        days = {datetime.fromtimestamp(at, self.tz).date() for k, at, _ in events if k == 'feed'}
        flags = {
            'Неделя заботы': len(days) >= 7, 'Сосредоточенная ворона': count('focus') >= 5,
            'Десять завершений': count('task') >= 10, 'Путешественник': count('adventure') >= 5,
            'Командный игрок': count('coop') >= 1, 'Мастерская открыта': count('upgrade') >= 1,
            'Эпическая находка': any(k == 'gacha' and d.get('rarity') == 'epic' for k, _, d in events),
            'Первая игра': count('match') >= 1,
            'Победитель КНБ': any(k == 'match' and d.get('kind') == 'rps' and d.get('win') for k, _, d in events),
        }
        for name, ok in flags.items():
            if ok and name not in u['achievements']:
                u['achievements'].append(name)

    def _schedule_meta(self, c):
        c.execute('CREATE TABLE IF NOT EXISTS schedule_meta(schedule INTEGER PRIMARY KEY, owner INTEGER NOT NULL, external_id TEXT, source TEXT NOT NULL, updated REAL NOT NULL, timezone TEXT NOT NULL, UNIQUE(owner,external_id))')

    def _schedule_fields(self, weekday, starts, ends, title):
        try:
            start = datetime.strptime(starts, '%H:%M').time()
            end = datetime.strptime(ends, '%H:%M').time()
        except (ValueError, TypeError):
            raise GameError('Время занятия: ЧЧ:ММ.') from None
        title = title.strip()
        if type(weekday) is not int or weekday not in range(1, 8) or start >= end or not 1 <= len(title) <= 120:
            raise GameError('День: 1–7 (Пн–Вс), начало раньше конца, название до 120 символов.')
        return weekday, start.strftime('%H:%M'), end.strftime('%H:%M'), title

    def _cancel_schedule_notices(self, c, uid, schedule_id):
        for row in c.execute("SELECT token,data FROM notifications WHERE owner=? AND status='pending'", (uid,)).fetchall():
            if json.loads(row['data']).get('schedule_id') == schedule_id:
                c.execute("UPDATE notifications SET status='cancelled' WHERE token=?", (row['token'],))

    def _schedule_add(self, c, u, now, weekday, starts, ends, title):
        self._schedule_meta(c)
        values = self._schedule_fields(weekday, starts, ends, title)
        existing = c.execute('SELECT id FROM schedules WHERE owner=? AND weekday=? AND starts=? AND ends=? AND title=?', (u['id'], *values)).fetchone()
        if existing:
            return f'Занятие уже есть: #{existing[0]}. Дубликат не создан.'
        if c.execute('SELECT COUNT(*) FROM schedules WHERE owner=?', (u['id'],)).fetchone()[0] >= 50:
            raise GameError('В пилоте доступно до 50 повторяющихся занятий.')
        cur = c.execute('INSERT INTO schedules(owner,weekday,starts,ends,title) VALUES(?,?,?,?,?)', (u['id'], *values))
        c.execute('INSERT INTO schedule_meta VALUES(?,?,NULL,?,?,?)', (cur.lastrowid, u['id'], 'manual', now, self.cfg['timezone']))
        return f'Занятие #{cur.lastrowid} сохранено (еженедельно, Москва). Уведомления: /notify'

    def _do_schedule_edit(self, c, u, now, schedule_id, weekday, starts, ends, title):
        self._schedule_meta(c)
        if not c.execute('SELECT 1 FROM schedules WHERE id=? AND owner=?', (schedule_id, u['id'])).fetchone():
            raise GameError('Занятие не найдено.')
        values = self._schedule_fields(weekday, starts, ends, title)
        try:
            c.execute('UPDATE schedules SET weekday=?,starts=?,ends=?,title=? WHERE id=? AND owner=?', (*values, schedule_id, u['id']))
        except Exception as exc:
            if 'UNIQUE' in str(exc):
                raise GameError('Такое занятие уже есть.') from None
            raise
        self._cancel_schedule_notices(c, u['id'], schedule_id)
        c.execute('UPDATE schedule_meta SET updated=? WHERE schedule=?', (now, schedule_id))
        return 'Занятие перенесено; старые ожидающие уведомления отменены.'

    def _do_schedule_import(self, c, u, now, document):
        if not isinstance(document, dict) or document.get('version') != 1 or document.get('timezone') != self.cfg['timezone']:
            raise GameError('Нужен JSON версии 1 с timezone Europe/Moscow. Пример — examples/schedule.json.')
        rows = document.get('classes')
        if not isinstance(rows, list) or not 1 <= len(rows) <= 50:
            raise GameError('В импорте должно быть от 1 до 50 занятий.')
        seen, validated = set(), []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not 1 <= len(row['id']) <= 80 or row['id'] in seen:
                raise GameError('У каждого занятия нужен уникальный текстовый id.')
            seen.add(row['id'])
            try:
                values = self._schedule_fields(row['weekday'], row['starts'], row['ends'], row['title'])
            except (KeyError, AttributeError):
                raise GameError('В занятии нужны weekday, starts, ends, title.') from None
            validated.append((row['id'], values))
        self._schedule_meta(c)
        for external, values in validated:
            old = c.execute('SELECT s.id FROM schedules s JOIN schedule_meta m ON m.schedule=s.id WHERE m.owner=? AND m.external_id=?', (u['id'], external)).fetchone()
            if old:
                self._do_schedule_edit(c, u, now, old[0], *values)
                continue
            identical = c.execute('SELECT id FROM schedules WHERE owner=? AND weekday=? AND starts=? AND ends=? AND title=?', (u['id'], *values)).fetchone()
            if identical:
                sid = identical[0]
            else:
                if c.execute('SELECT COUNT(*) FROM schedules WHERE owner=?', (u['id'],)).fetchone()[0] >= 50:
                    raise GameError('Не более 50 занятий на пользователя.')
                sid = c.execute('INSERT INTO schedules(owner,weekday,starts,ends,title) VALUES(?,?,?,?,?)', (u['id'], *values)).lastrowid
            c.execute('INSERT INTO schedule_meta VALUES(?,?,?,?,?,?) ON CONFLICT(schedule) DO UPDATE SET external_id=excluded.external_id,source=excluded.source,updated=excluded.updated',
                      (sid, u['id'], external, 'json_import', now, self.cfg['timezone']))
        return f'Импортировано/обновлено {len(validated)} занятий. Повторный импорт сохраняет идентификаторы.'

    def _do_schedule_later(self, c, u, now, schedule_id):
        row = c.execute('SELECT title FROM schedules WHERE id=? AND owner=?', (schedule_id, u['id'])).fetchone()
        if not row:
            raise GameError('Занятие не найдено.')
        day = self.periods(now)[0]
        token = f'later:{schedule_id}:{day}'
        data = dict(schedule_id=schedule_id, title=row[0], kind='end', at=now + 3600, source='snooze', timezone=self.cfg['timezone'])
        c.execute('INSERT OR IGNORE INTO notifications VALUES(?,?,?,?)', (token, u['id'], json.dumps(data), 'pending'))
        return 'Напомню через час. Повторное нажатие не создаёт ещё одно напоминание.'

    def _check_coop_busy(self, c, uid, now):
        for r in c.execute("SELECT data FROM matches WHERE kind='coop'"):
            m = json.loads(r[0])
            if m['status'] == 'running' and str(uid) in m['members'] and now < m['ends']:
                raise GameError('Ворона уже участвует в кооперативном походе.')

    def _check_adventure_busy(self, c, uid, now):
        a = self._activity(c, uid, 'adventure')
        if a and not a['claimed'] and now < a['ends']:
            raise GameError('Одна из ворон уже в одиночном приключении.')
