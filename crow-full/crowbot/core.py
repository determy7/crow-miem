from __future__ import annotations

import copy
import json
import random
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from .errors import GameError
from .deadlines import parse_deadline as parse_friendly_deadline
from .extras import ExtrasMixin
from .clans import ClanMixin
from .admin import AdminMixin

ROOT = Path(__file__).resolve().parent.parent
STATS = {'knowledge': 'Знания', 'endurance': 'Выносливость', 'agility': 'Ловкость'}


class Game(ExtrasMixin, ClanMixin, AdminMixin):
    """One SQLite transaction per action. No Telegram, Redis or RAG dependency."""

    def __init__(self, path='data/game.sqlite3', balance=None, clock=time.time, rng=None, admin_ids=()):
        self.admin_user_ids = frozenset(admin_ids)
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        if Path(self.path).is_file() and Path(self.path).stat().st_size:
            with sqlite3.connect(self.path) as previous:
                version = previous.execute('PRAGMA user_version').fetchone()[0]
                if version > 2:
                    raise ValueError('База создана более новой версией бота; обновление остановлено.')
                is_game = previous.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='users'").fetchone()
                backup = Path(self.path + '.before-full.bak')
                if version < 2 and is_game and not backup.exists():
                    with sqlite3.connect(backup) as destination:
                        previous.backup(destination)
        self.cfg = copy.deepcopy(balance) if balance else json.loads(
            (ROOT / 'balance.json').read_text(encoding='utf-8-sig')
        )
        self.clock, self.rng = clock, rng or random.SystemRandom()
        self.tz = ZoneInfo(self.cfg['timezone'])
        if sum(self.cfg['gacha'][r] for r in ('common', 'rare', 'epic')) != 100:
            raise ValueError('Вероятности гачи должны давать 100%')
        with self.connect() as c:
            c.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS activities(id INTEGER PRIMARY KEY, owner INTEGER NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS rewards(id INTEGER PRIMARY KEY, owner INTEGER NOT NULL, source TEXT NOT NULL,
                    token TEXT NOT NULL, at REAL NOT NULL, xp INTEGER NOT NULL, coins INTEGER NOT NULL,
                    tickets INTEGER NOT NULL, version TEXT NOT NULL, UNIQUE(owner,token));
                CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, owner INTEGER NOT NULL, kind TEXT NOT NULL,
                    at REAL NOT NULL, amount REAL NOT NULL DEFAULT 1, data TEXT NOT NULL DEFAULT '{}');
                CREATE INDEX IF NOT EXISTS event_lookup ON events(owner,kind,at);
                CREATE TABLE IF NOT EXISTS receipts(owner INTEGER NOT NULL, token TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY(owner,token));
                CREATE TABLE IF NOT EXISTS groups(id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS group_installs(chat INTEGER PRIMARY KEY, adder INTEGER NOT NULL, added_at REAL NOT NULL, code_owner INTEGER);
                CREATE TABLE IF NOT EXISTS group_participants(chat INTEGER NOT NULL, owner INTEGER NOT NULL, at REAL NOT NULL, PRIMARY KEY(chat,owner));
                CREATE TABLE IF NOT EXISTS schedules(id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER NOT NULL, weekday INTEGER NOT NULL,
                    starts TEXT NOT NULL, ends TEXT NOT NULL, title TEXT NOT NULL, UNIQUE(owner,weekday,starts,ends,title));
                CREATE TABLE IF NOT EXISTS notifications(token TEXT PRIMARY KEY, owner INTEGER NOT NULL, data TEXT NOT NULL, status TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS matches(id INTEGER PRIMARY KEY, chat INTEGER NOT NULL, kind TEXT NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS ratings(id INTEGER PRIMARY KEY, match INTEGER NOT NULL UNIQUE, chat INTEGER NOT NULL,
                    kind TEXT NOT NULL, a INTEGER NOT NULL, b INTEGER NOT NULL, winner INTEGER, at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS accounts(id INTEGER PRIMARY KEY, created_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS admin_audit(id INTEGER PRIMARY KEY, actor INTEGER NOT NULL, action TEXT NOT NULL, at REAL NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS drafts(owner INTEGER PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS clan_records(id INTEGER PRIMARY KEY AUTOINCREMENT, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS clan_members(owner INTEGER PRIMARY KEY, clan INTEGER NOT NULL, joined REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS clan_switch(owner INTEGER PRIMARY KEY, blocked_until REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS clan_seasons(period REAL PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS publications(period REAL PRIMARY KEY, state TEXT NOT NULL, actor INTEGER NOT NULL, at REAL NOT NULL);
                PRAGMA user_version=2;
            ''')
            c.execute('BEGIN IMMEDIATE')
            columns = {r[1] for r in c.execute('PRAGMA table_info(rewards)')}
            if 'tickets' not in columns:
                c.execute('ALTER TABLE rewards ADD COLUMN tickets INTEGER NOT NULL DEFAULT 0')
            c.execute("INSERT OR IGNORE INTO accounts SELECT id,COALESCE(json_extract(data,'$.created_at'),0) FROM users")
            for table, definition in (
                ('tasks', 'owner INTEGER NOT NULL, data TEXT NOT NULL'),
                ('schedules', 'owner INTEGER NOT NULL, weekday INTEGER NOT NULL, starts TEXT NOT NULL, ends TEXT NOT NULL, title TEXT NOT NULL, UNIQUE(owner,weekday,starts,ends,title)')
            ):
                schema = c.execute('SELECT sql FROM sqlite_master WHERE name=?', (table,)).fetchone()[0]
                if 'AUTOINCREMENT' not in schema:
                    c.execute(f'ALTER TABLE {table} RENAME TO migration_old_{table}')
                    c.execute(f'CREATE TABLE {table}(id INTEGER PRIMARY KEY AUTOINCREMENT, {definition})')
                    c.execute(f'INSERT INTO {table} SELECT * FROM migration_old_{table}')
                    c.execute(f'DROP TABLE migration_old_{table}')

    @contextmanager
    def connect(self):
        c = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute('BEGIN IMMEDIATE')
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            c.close()

    def periods(self, now):
        d = datetime.fromtimestamp(now, self.tz)
        start = d.replace(hour=0, minute=0, second=0, microsecond=0)
        week = start - timedelta(days=start.weekday())
        return start.timestamp(), week.timestamp()

    def _user(self, c, uid):
        r = c.execute('SELECT data FROM users WHERE id=?', (uid,)).fetchone()
        if not r:
            raise GameError('Сначала создайте ворону: /start')
        u = json.loads(r[0])
        defaults = dict(tickets=0, materials=0, pity=0, starter_ticket=False, points=0, inventory={},
                        equipment={'main': None, 'accessory': None}, achievements=[], last_adventure=None,
                        last_coop=None, inviter=None, referral_return=False, daily_replacements={},
                        referral_source='personal', notifications=False, upgrades={}, challenge=None)
        for key, value in defaults.items():
            u.setdefault(key, copy.deepcopy(value))
        if u['level'] >= self.cfg['levels']['adventure'] and not u['starter_ticket']:
            u['tickets'] += 1
            u['starter_ticket'] = True
        return u

    def _save(self, c, u):
        c.execute('INSERT INTO users VALUES(?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                  (u['id'], json.dumps(u, ensure_ascii=False)))

    def _event(self, c, uid, kind, now, amount=1, data=None):
        c.execute('INSERT INTO events(owner,kind,at,amount,data) VALUES(?,?,?,?,?)',
                  (uid, kind, now, amount, json.dumps(data or {})))

    def _count(self, c, uid, kind, start, end):
        return c.execute('SELECT COALESCE(SUM(amount),0) FROM events WHERE owner=? AND kind=? AND at>=? AND at<?',
                         (uid, kind, start, end)).fetchone()[0]

    def _reward(self, c, u, source, token, now, xp=0, coins=0, tickets=0):
        cur = c.execute('INSERT OR IGNORE INTO rewards(owner,source,token,at,xp,coins,tickets,version) VALUES(?,?,?,?,?,?,?,?)',
                        (u['id'], source, token, now, xp, coins, tickets, self.cfg['version']))
        if not cur.rowcount:
            return False
        u['xp'] += xp
        u['coins'] += coins
        u['tickets'] += tickets
        while u['xp'] >= self.level_cost(u['level']):
            u['xp'] -= self.level_cost(u['level'])
            u['level'] += 1
            u['points'] += 1
        if u['level'] >= self.cfg['levels']['adventure'] and not u['starter_ticket']:
            u['starter_ticket'] = True
            u['tickets'] += 1
        return True

    def level_cost(self, level):
        return self.cfg['levels']['base_xp'] + self.cfg['levels']['increment'] * (level - 1)

    def state(self, u, now):
        effective = u['paused_at'] if u['paused_at'] is not None else now
        hunger = u['fed_at'] + self.cfg['care']['fed_hours'] * 3600
        if effective < hunger:
            return 'сыта'
        return 'спит' if effective >= hunger + self.cfg['care']['sleep_hungry_days'] * 86400 else 'голодна'

    def _active(self, u, now, level=1):
        if u['paused_at'] is not None:
            raise GameError('Сначала завершите каникулы.')
        if self.state(u, now) == 'спит':
            raise GameError('Ворона спит. Покормите её бесплатно.')
        if u['level'] < level:
            raise GameError(f'Откроется на уровне {level}.')

    def act(self, uid, action, request_id=None, **args):
        """Request IDs protect replay of Telegram updates, including gacha and purchases."""
        now = self.clock()
        with self.connect() as c:
            if request_id:
                r = c.execute('SELECT data FROM receipts WHERE owner=? AND token=?', (uid, request_id)).fetchone()
                if r:
                    return json.loads(r[0])
            user_numbers = args.pop('user_numbers', False)

            if user_numbers:
                if 'task_id' in args:
                    args['task_id'] = self._task_id_from_number(
                        c, uid, args['task_id']
                    )

                if 'task_ids' in args:
                    args['task_ids'] = [
                        self._task_id_from_number(c, uid, number)
                        for number in args['task_ids']
                    ]
            if action == 'create':
                result = self._create(c, uid, now, **args)
            else:
                u = self._user(c, uid)
                method = getattr(self, '_do_' + action, None)
                if method is None:
                    raise GameError('Неизвестное действие.')
                result = method(c, u, now, **args)
                if args.get('chat'):
                    self._touch_group(c, args['chat'], uid, now, u)
                self._save(c, u)
            if request_id:
                c.execute('INSERT INTO receipts VALUES(?,?,?)', (uid, request_id, json.dumps(result, ensure_ascii=False)))
            return result

    def _create(self, c, uid, now, name, inviter=None, group_invite=None):
        if c.execute('SELECT 1 FROM users WHERE id=?', (uid,)).fetchone():
            return 'У вас уже есть ворона. Откройте /pet.'
        name = ' '.join(name.split())
        if not 1 <= len(name) <= 32:
            raise GameError('Имя должно содержать от 1 до 32 символов.')
        u = dict(id=uid, name=name, created_at=now, fed_at=now, paused_at=None, level=1, xp=0,
                 coins=0, tickets=0, materials=0, pity=0, points=0, starter_ticket=False,
                 stats={k: 3 for k in STATS}, inventory={}, equipment={'main': None, 'accessory': None},
                 achievements=[], last_adventure=None, last_coop=None, inviter=None, referral_return=False,
                 daily_replacements={}, referral_source='personal', notifications=False, upgrades={}, challenge=None)
        self._event(c, uid, 'visit', now)
        was_known = bool(c.execute('SELECT 1 FROM accounts WHERE id=?', (uid,)).fetchone())
        if was_known:
            inviter = group_invite = None
        c.execute('INSERT OR IGNORE INTO accounts VALUES(?,?)', (uid, now))
        if group_invite:
            group = c.execute('SELECT i.code_owner FROM group_installs i JOIN groups g ON g.id=i.chat WHERE i.chat=? AND g.enabled=1', (group_invite,)).fetchone()
            inviter = group[0] if group and group[0] else None
            u['referral_source'] = 'group'
        if inviter and inviter != uid:
            try:
                ref = self._user(c, inviter)
            except GameError:
                ref = None
            if ref:
                week = self.periods(now)[1]
                rcfg = self.cfg['referrals']
                if self._count(c, inviter, 'referral', week, now + 1) < rcfg['weekly_limit']:
                    u['inviter'] = inviter
                    self._event(c, inviter, 'referral', now)
                    if u['referral_source'] == 'personal':
                        self._reward(c, ref, 'referral', f'new:{uid}', now, xp=rcfg['initial_inviter_xp'])
                        self._reward(c, u, 'referral', 'invited', now, xp=rcfg['initial_newcomer_xp'])
                    self._save(c, ref)
        self._save(c, u)
        # The first feeding also counts as the day's first care.
        self._do_feed(c, u, now, initial=True)
        self._save(c, u)
        return f'Ворона {name} поселилась у вас! Она сыта на 6 часов. Откройте /pet.'

    def _do_profile(self, c, u, now):
        self._event(c, u['id'], 'visit', now)
        self._achievements(c, u, now)
        return dict(**u, state=self.state(u, now), next_level=self.level_cost(u['level']),
                    hungry_at=u['fed_at'] + self.cfg['care']['fed_hours'] * 3600)

    def _do_feed(self, c, u, now, initial=False):
        if u['paused_at'] is not None:
            raise GameError('Каникулы включены. Сначала вернитесь.')
        if not initial and self.state(u, now) == 'сыта':
            raise GameError('Ворона ещё сыта. Повторное кормление пока не требуется.')
        u['fed_at'] = now
        self._event(c, u['id'], 'feed', now)
        day = self.periods(now)[0]
        self._reward(c, u, 'care', f'care:{day}', now, self.cfg['care']['xp'], self.cfg['care']['coins'])
        return 'Ворона сыта на 6 часов и одобрительно каркнула.'

    def _do_vacation(self, c, u, now):
        if u['paused_at'] is None:
            u['paused_at'] = now
            return 'Каникулы включены. Время до голода и сна приостановлено.'
        u['fed_at'] += now - u['paused_at']
        u['paused_at'] = None
        return 'Каникулы завершены. Отсчёт продолжается.'

    def _do_train(self, c, u, now, stat):
        if stat not in STATS or u['points'] < 1:
            raise GameError('Нет свободного очка или неверная характеристика.')
        u['stats'][stat] += 1
        u['points'] -= 1
        return f'{STATS[stat]}: {u["stats"][stat]}'

    def _task(self, c, uid, task_id):
        r = c.execute('SELECT data FROM tasks WHERE id=? AND owner=?', (task_id, uid)).fetchone()
        if not r:
            raise GameError('Задача не найдена.')
        return json.loads(r[0])

    def _save_task(self, c, t):
        c.execute('UPDATE tasks SET data=? WHERE id=?', (json.dumps(t, ensure_ascii=False), t['id']))

    def _expired(self, c, t, now):
        # Date-only deadlines are exclusive next midnight, precise ones inclusive.
        overdue = t['overdue'] or (t['deadline'] is not None and
            (now >= t['deadline'] if t['date_only'] else now > t['deadline']))
        if t['parent']:
            overdue = overdue or self._expired(c, self._task(c, t['owner'], t['parent']), now)
        if overdue and not t['overdue']:
            t['overdue'] = True
            self._save_task(c, t)
        return overdue

    def parse_deadline(self, value):
        try:
            return parse_friendly_deadline(value, self.clock(), self.tz)
        except (ValueError, OverflowError):
            raise GameError('Срок: сегодня, завтра, через 2 дня / 2 недели / месяц, 25.12.2026 или «-». Время — 23:59 МСК.') from None

    def _do_task_add(self, c, u, now, title, deadline='-'):
        numbers = self._task_numbers(c, u['id'])
        next_number = max(numbers.values(), default=0) + 1
        title = title.strip()
        if not 1 <= len(title) <= 240:
            raise GameError('Название: от 1 до 240 символов.')
        due, date_only = self.parse_deadline(deadline)
        t = dict(owner=u['id'], title=title, created=now, deadline=due, date_only=date_only,
                 overdue=False, done=False, spent=False, parent=None, root=None, children=[],
                 xp=self.cfg['tasks']['xp'], coins=self.cfg['tasks']['coins'], weight=1)
        cur = c.execute('INSERT INTO tasks(owner,data) VALUES(?,?)', (u['id'], '{}'))
        t['id'] = t['root'] = cur.lastrowid
        t['number'] = next_number
        self._save_task(c, t)
        return f'Задача #{t["number"]} добавлена: {title}' + ('\nДедлайн: ' + datetime.fromtimestamp(due, self.tz).strftime('%d.%m.%Y, 23:59 МСК') if due is not None else '\nБез срока.')

    def _do_tasks(self, c, u, now, archive=False):
        numbers = self._task_numbers(c, u['id'])

        tasks = [
            json.loads(row[0])
            for row in c.execute(
                'SELECT data FROM tasks WHERE owner=? ORDER BY id',
                (u['id'],),
            )
        ]

        for task in tasks:
            self._expired(c, task, now)
            task['parent_number'] = numbers.get(task['parent'])
            task['children_numbers'] = [
                numbers[child_id]
                for child_id in task['children']
            ]

        return [
            task for task in tasks
            if task['done'] == archive
        ]

    def _do_task_deadline(self, c, u, now, task_id, deadline):
        t = self._task(c, u['id'], task_id)
        self._expired(c, t, now)
        t['deadline'], t['date_only'] = self.parse_deadline(deadline)
        self._save_task(c, t)
        return 'Срок изменён. Уже возникшая просрочка сохраняется.'

    def _do_task_restore(self, c, u, now, task_id):
        t = self._task(c, u['id'], task_id)
        t['done'] = False
        self._save_task(c, t)
        return 'Задача восстановлена. Повторной награды за неё нет.'

    def _do_task_split(self, c, u, now, task_id, titles):
        numbers = self._task_numbers(c, u['id'])
        next_number = max(numbers.values(), default=0) + 1
        t = self._task(c, u['id'], task_id)
        if t['done'] or t['spent'] or t['children']:
            raise GameError('Можно делить только незавершённый этап с неиспользованной наградой.')
        if not 2 <= len(titles) <= 10 or any(not x.strip() or len(x.strip()) > 240 for x in titles):
            raise GameError('Укажите от 2 до 10 непустых этапов, каждый до 240 символов.')
        self._expired(c, t, now)
        n = len(titles)
        for i, title in enumerate(titles):
            child = dict(t, title=title.strip(), parent=t['id'], children=[], weight=t['weight'] / n,
                         xp=t['xp'] // n + (i < t['xp'] % n), coins=t['coins'] // n + (i < t['coins'] % n))
            cur = c.execute('INSERT INTO tasks(owner,data) VALUES(?,?)', (u['id'], '{}'))
            child['number'] = next_number + i
            self._save_task(c, child)
            t['children'].append(child['id'])
        t['xp'] = t['coins'] = 0
        self._save_task(c, t)
        return 'Этапы созданы: ' + ', '.join(
            str(self._task(c, u['id'], child_id)['number'])
            for child_id in t['children']
        )

    def _finish_task(self, c, u, now, task_id):
        t = self._task(c, u['id'], task_id)
        overdue = self._expired(c, t, now)
        if t['children']:
            results = [self._finish_task(c, u, now, i) for i in t['children']]
            t['done'] = True
            self._save_task(c, t)
            return {'id': task_id, 'xp': sum(x['xp'] for x in results), 'coins': sum(x['coins'] for x in results)}
        xp = coins = 0
        if not t['spent']:
            if not overdue:
                start = self.periods(now)[0]
                used = c.execute('SELECT COALESCE(SUM(xp),0),COALESCE(SUM(coins),0) FROM rewards WHERE owner=? AND source=? AND at>=?',
                                 (u['id'], 'task', start)).fetchone()
                cfg = self.cfg['tasks']
                xp, coins = min(t['xp'], max(0, cfg['daily_xp'] - used[0])), min(t['coins'], max(0, cfg['daily_coins'] - used[1]))
                self._reward(c, u, 'task', f'task:{task_id}', now, xp, coins)
                self._event(c, u['id'], 'task', now, t['weight'])
                self._referral_return(c, u, now)
            self._event(c, u['id'], 'task_complete', now, t['weight'], {'overdue': overdue, 'root': t['root']})
            t['spent'] = True
        t['done'] = True
        self._save_task(c, t)
        self._achievements(c, u, now)
        return {'id': task_id, 'xp': xp, 'coins': coins}

    def _do_task_done(self, c, u, now, task_ids):
        if not 1 <= len(task_ids) <= 100:
            raise GameError('Отметьте от 1 до 100 задач за раз.')
        results = [self._finish_task(c, u, now, i) for i in dict.fromkeys(task_ids)]
        return f'Готово. Получено {sum(x["xp"] for x in results)} XP и {sum(x["coins"] for x in results)} жетонов.'

    def _referral_return(self, c, u, now):
        if not u['inviter'] or u['referral_return'] or self.periods(now)[0] == self.periods(u['created_at'])[0]:
            return
        ref = self._user(c, u['inviter'])
        group = u.get('referral_source') == 'group'
        self._reward(c, ref, 'referral', f'return:{u["id"]}', now, xp=self.cfg['referrals']['group_owner_xp' if group else 'return_inviter_xp'])
        self._reward(c, u, 'referral', 'return', now, xp=self.cfg['referrals']['group_newcomer_xp' if group else 'return_newcomer_xp'])
        u['referral_return'] = True
        self._save(c, ref)

    def _activity(self, c, uid, kind):
        r = c.execute('SELECT id,data FROM activities WHERE owner=? AND kind=? ORDER BY id DESC LIMIT 1', (uid, kind)).fetchone()
        return dict(json.loads(r['data']), id=r['id']) if r else None

    def _save_activity(self, c, a):
        c.execute('UPDATE activities SET data=? WHERE id=?', (json.dumps(a), a['id']))

    def _do_focus_start(self, c, u, now, task_id):
        t = self._task(c, u['id'], task_id)
        if t['done']:
            raise GameError('Выберите незавершённую задачу.')
        a = self._activity(c, u['id'], 'focus')
        if a and not a['claimed']:
            raise GameError('Уже есть сессия. Проверьте /focus_result.')
        data = dict(task_id=task_id, started=now, ends=now + self.cfg['focus_minutes'] * 60, claimed=False)
        c.execute('INSERT INTO activities(owner,kind,data) VALUES(?,?,?)', (u['id'], 'focus', json.dumps(data)))
        return 'Фокус запущен на 40 минут. Он не завершает задачу автоматически.'

    def _do_focus_result(self, c, u, now):
        a = self._activity(c, u['id'], 'focus')
        if a and a.get('cancelled'):
            return 'Фокус-сессия была отменена. Новый запуск: /focus НОМЕР_ЗАДАЧИ'
        if not a:
            raise GameError('Нет фокус-сессии. /focus НОМЕР_ЗАДАЧИ')
        if now < a['ends']:
            return f'Осталось {int((a["ends"] - now + 59) // 60)} мин.'
        if not a['claimed']:
            self._event(c, u['id'], 'focus', now)
            a['claimed'] = True
            self._save_activity(c, a)
        number = self._task_numbers(c, u['id'])[a['task_id']]

        return (
            f'Фокус завершён. Задача #{number}: '
            'решите сами, выполнена ли она. XP за ожидание нет.'
        )

    def _bonus(self, u, stat):
        return sum(self.cfg['items'][i]['bonus'] + u.get('upgrades', {}).get(i, 0) for i in u['equipment'].values() if i and self.cfg['items'][i]['stat'] in (stat, 'any'))

    def _do_adventure_preview(self, c, u, now, location='math', memo=False):
        self._active(u, now, self.cfg['levels']['adventure'])
        loc = self.cfg['locations'].get(location)
        if not loc:
            raise GameError('Неизвестная локация.')
        cfg = self.cfg['adventure']
        if memo and u['inventory'].get('memo', 0) < 1:
            raise GameError('Нет одноразовой памятки.')
        chance = cfg['base'] + cfg['stat'] * u['stats'][loc['stat']] + self._bonus(u, loc['stat'])
        chance += (cfg['fed'] if self.state(u, now) == 'сыта' else 0) + (self.cfg['items']['memo']['bonus'] if memo else 0) - loc['penalty']
        return dict(location=location, name=loc['name'], chance=max(cfg['min'], min(cfg['max'], chance)),
                    minutes=cfg['minutes'], memo=memo, equipment=copy.deepcopy(u['equipment']), state=self.state(u, now), version=self.cfg['version'])

    def _do_adventure_start(self, c, u, now, location='math', memo=False, expected_chance=None):
        self._check_coop_busy(c, u['id'], now)
        preview = self._do_adventure_preview(c, u, now, location, memo)
        if expected_chance is not None and preview['chance'] != expected_chance:
            raise GameError('Условия и шанс изменились. Откройте /adventures и подтвердите актуальные условия.')
        cfg = self.cfg['adventure']
        a = self._activity(c, u['id'], 'adventure')
        if a and not a['claimed']:
            raise GameError('Сначала получите результат предыдущего похода: /result')
        if u['last_adventure'] is not None and now < u['last_adventure'] + cfg['cooldown_hours'] * 3600:
            raise GameError('Между стартами приключений должно пройти 12 часов.')
        win = self.rng.random() * 100 < preview['chance']
        a = dict(preview, started=now, ends=now + cfg['minutes'] * 60, claimed=False, win=win,
                 xp=cfg['win_xp'] if win else cfg['lose_xp'], coins=cfg['win_coins'] if win else cfg['lose_coins'])
        c.execute('INSERT INTO activities(owner,kind,data) VALUES(?,?,?)', (u['id'], 'adventure', json.dumps(a)))
        if memo:
            u['inventory']['memo'] -= 1
        u['last_adventure'] = now
        return f'Приключение началось. Шанс {preview["chance"]}%. Результат через {cfg["minutes"]} мин.: /result'

    def _do_adventure_result(self, c, u, now):
        a = self._activity(c, u['id'], 'adventure')
        if not a:
            raise GameError('Вы ещё не начинали приключение.')
        if now < a['ends']:
            return f'Поход продолжается. Осталось {int((a["ends"] - now + 59) // 60)} мин.'
        if not a['claimed']:
            self._reward(c, u, 'adventure', f'adventure:{a["id"]}', now, a['xp'], a['coins'])
            self._event(c, u['id'], 'adventure', now)
            a['claimed'] = True
            self._save_activity(c, a)
            self._achievements(c, u, now)
        return f'{"Успех!" if a["win"] else "В этот раз не получилось."} Награда за этот поход: {a["xp"]} XP и {a["coins"]} жетонов (выдаётся один раз).'

    def _grant_item(self, u, item):
        cfg = self.cfg['items'][item]
        if cfg['slot'] != 'consumable' and u['inventory'].get(item, 0):
            materials = {'common': 1, 'rare': 3, 'epic': 10}[cfg['rarity']]
            u['materials'] += materials
            return f'Дубликат → {materials} материалов'
        u['inventory'][item] = u['inventory'].get(item, 0) + 1
        return cfg['name']

    def _do_buy(self, c, u, now, item):
        if u['level'] < self.cfg['levels']['shop']:
            raise GameError('Магазин открывается на уровне 2.')
        cfg = self.cfg['items'].get(item)
        if not cfg:
            raise GameError('Неизвестный предмет.')
        if cfg['slot'] != 'consumable' and u['inventory'].get(item, 0):
            raise GameError('Этот постоянный предмет уже есть.')
        if u['coins'] < cfg['price']:
            raise GameError('Недостаточно жетонов.')
        u['coins'] -= cfg['price']
        result = self._grant_item(u, item)
        self._event(c, u['id'], 'purchase', now, data={'item': item, 'coins': cfg['price']})
        self._achievements(c, u, now)
        return 'Куплено: ' + result

    def _do_equip(self, c, u, now, item):
        cfg = self.cfg['items'].get(item)
        if not cfg or not u['inventory'].get(item) or cfg['slot'] == 'consumable':
            raise GameError('Нет такого снаряжения. Памятка выбирается перед походом.')
        u['equipment'][cfg['slot']] = item
        return 'Экипировано: ' + cfg['name']

    def _do_gacha(self, c, u, now):
        if u['level'] < self.cfg['levels']['adventure'] or u['tickets'] < 1:
            raise GameError('Посылки доступны с уровня 3 при наличии билета.')
        cfg = self.cfg['gacha']
        roll = self.rng.random() * 100
        rarity = 'epic' if u['pity'] >= cfg['pity'] - 1 or roll >= cfg['common'] + cfg['rare'] else ('rare' if roll >= cfg['common'] else 'common')
        candidates = [k for k, v in self.cfg['items'].items() if v['rarity'] == rarity]
        item = self.rng.choice(candidates)
        u['tickets'] -= 1
        u['pity'] = 0 if rarity == 'epic' else u['pity'] + 1
        result = self._grant_item(u, item)
        self._event(c, u['id'], 'gacha', now, data={'item': item, 'rarity': rarity, 'version': self.cfg['version']})
        self._achievements(c, u, now)
        return f'{self.cfg["items"][item]["name"]} ({rarity}). {result}'

    def _do_craft(self, c, u, now, item):
        cfg = self.cfg['items'].get(item)
        if not cfg or cfg['rarity'] not in ('rare', 'epic'):
            raise GameError('Выберите редкий или эпический предмет из каталога.')
        if u['level'] < self.cfg['levels']['adventure']:
            raise GameError('Обмен открывается на уровне 3.')
        cost = self.cfg['gacha'][cfg['rarity'] + '_cost']
        if u['materials'] < cost or u['inventory'].get(item, 0):
            raise GameError('Не хватает материалов или предмет уже есть.')
        u['materials'] -= cost
        result = self._grant_item(u, item)
        self._achievements(c, u, now)
        return 'Получено: ' + result

    def _base_achievements(self, c, u, now):
        uid = u['id']
        days = {datetime.fromtimestamp(r[0], self.tz).date() for r in c.execute('SELECT at FROM events WHERE owner=? AND kind=?', (uid, 'task'))}
        conditions = {
            'Первый шаг': bool(days), 'В рабочем ритме': len(days) >= 5,
            'Исследователь': bool(self._count(c, uid, 'adventure', 0, now + 1)),
            'Собрание знаний': len([v for v in u['inventory'].values() if v]) >= 3,
            'Первая покупка': bool(self._count(c, uid, 'purchase', 0, now + 1)),
            'Опытный студент': u['level'] >= 10}
        for name, ok in conditions.items():
            if ok and name not in u['achievements']:
                u['achievements'].append(name)

    def _goals(self, c, u, now, weekly=False):
        day, week = self.periods(now)
        start = week if weekly else day
        count = lambda kind: self._count(c, u['id'], kind, start, now + 0.000001)
        if weekly:
            visits = {datetime.fromtimestamp(r[0], self.tz).date() for r in c.execute('SELECT at FROM events WHERE owner=? AND at>=?', (u['id'], start))}
            return {'Пять задач': count('task') >= 5 - 1e-9, 'Три активных дня': len(visits) >= 3,
                    'Два приключения': count('adventure') >= 2}
        third = 'adventure' if u['level'] >= self.cfg['levels']['adventure'] else 'focus'
        ids = ['feed', 'task', third]
        replacement = u['daily_replacements'].get(str(day))
        if replacement is not None:
            ids[replacement] = 'focus' if third == 'adventure' else 'adventure'
            if u['level'] < self.cfg['levels']['adventure']:
                # Available alternative; no locked adventure required at low levels.
                ids[replacement] = 'visit'
        labels = {'feed': 'Покормить ворону', 'task': 'Завершить задачу', 'adventure': 'Пройти приключение', 'focus': 'Завершить фокус', 'visit': 'Открыть питомца'}
        return {f'{i + 1}. {labels[k]}': bool(count(k)) for i, k in enumerate(ids)}

    def _do_goals(self, c, u, now):
        return {'daily': self._goals(c, u, now), 'weekly': self._goals(c, u, now, True)}

    def _do_goal_replace(self, c, u, now, index):
        key = str(self.periods(now)[0])
        if key in u['daily_replacements'] or index not in (0, 1, 2):
            raise GameError('Можно заменить одну из трёх целей один раз за сутки.')
        u['daily_replacements'] = {key: index}
        return 'Дневная цель заменена: /goals'

    def _do_goal_claim(self, c, u, now, weekly=False):
        goals = self._goals(c, u, now, weekly)
        if sum(goals.values()) < 2:
            raise GameError('Нужно выполнить две из трёх целей.')
        kind = 'weekly' if weekly else 'daily'
        cfg = self.cfg[kind]
        period = self.periods(now)[1 if weekly else 0]
        if not self._reward(c, u, kind, f'{kind}:{period}', now, cfg['xp'], cfg['coins'], cfg.get('tickets', 0)):
            return 'Награда за этот период уже получена.'
        return f'Получено {cfg["xp"]} XP, {cfg["coins"]} жетонов' + (' и билет.' if weekly else '.')

    def enable_group(self, chat, enabled=True):
        """Caller must verify live Telegram administrator status."""
        with self.connect() as c:
            c.execute('INSERT INTO groups VALUES(?,?) ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled', (chat, int(enabled)))

    def record_group_install(self, chat, adder, added_at):
        """Only trusted Telegram my_chat_member event, never a client-supplied claim."""
        with self.connect() as c:
            c.execute('INSERT OR IGNORE INTO group_installs(chat,adder,added_at) VALUES(?,?,?)', (chat, adder, added_at))

    def group_code(self, chat, owner):
        """Caller must verify admin; first owner is permanent, including re-adds."""
        with self.connect() as c:
            self._group(c, chat)
            self._user(c, owner)
            # An unknown installer remains unknown (0), with no installation bonus.
            c.execute('INSERT OR IGNORE INTO group_installs(chat,adder,added_at) VALUES(?,0,?)', (chat, self.clock()))
            c.execute('UPDATE group_installs SET code_owner=? WHERE chat=? AND code_owner IS NULL', (owner, chat))
            return f'g_{abs(chat)}'

    def _touch_group(self, c, chat, uid, now, current):
        row = c.execute('SELECT i.* FROM group_installs i JOIN groups g ON g.id=i.chat WHERE i.chat=? AND g.enabled=1', (chat,)).fetchone()
        if not row:
            return
        cfg = self.cfg['referrals']
        if now > row['added_at'] + cfg['group_window_hours'] * 3600:
            return
        c.execute('INSERT OR IGNORE INTO group_participants VALUES(?,?,?)', (chat, uid, now))
        count = c.execute('SELECT COUNT(*) FROM group_participants WHERE chat=?', (chat,)).fetchone()[0]
        if count < cfg['group_participants'] or not row['adder']:
            return
        try:
            adder = current if uid == row['adder'] else self._user(c, row['adder'])
        except GameError:
            return
        week = self.periods(now)[1]
        if self._count(c, adder['id'], 'group_referral', week, now + 0.000001) >= cfg['groups_per_week']:
            return
        if self._reward(c, adder, 'group_referral', f'group:{chat}', now, xp=cfg['group_added_xp']):
            self._event(c, adder['id'], 'group_referral', now)
        if adder['id'] != uid:
            self._save(c, adder)

    def _group(self, c, chat):
        row = c.execute('SELECT enabled FROM groups WHERE id=?', (chat,)).fetchone()
        if not row or not row[0]:
            raise GameError('Администратор должен включить игры командой /games_on.')

    def _match(self, c, mid, chat):
        r = c.execute('SELECT * FROM matches WHERE id=? AND chat=?', (mid, chat)).fetchone()
        if not r:
            raise GameError('Игра не найдена в этой группе.')
        return dict(json.loads(r['data']), id=mid, chat=chat, kind=r['kind'])

    def _save_match(self, c, m):
        c.execute('UPDATE matches SET data=? WHERE id=?', (json.dumps(m), m['id']))

    def _do_challenge(self, c, u, now, chat, target, kind):
        self._group(c, chat)
        if kind not in ('rps', 'duel') or target == u['id']:
            raise GameError('Ответьте на сообщение другого игрока: /rps или /duel.')
        other = self._user(c, target)
        self._active(u, now)
        self._active(other, now)
        if kind == 'duel' and abs(u['level'] - other['level']) > self.cfg['social']['max_level_gap']:
            raise GameError('Для рейтинговой дуэли выберите соперника с разницей не более двух уровней.')
        m = dict(a=u['id'], b=target, status='invited', choices={}, winner=None, created=now,
                 expires=now + self.cfg['social']['timeout_seconds'], version=self.cfg['version'])
        cur = c.execute('INSERT INTO matches(chat,kind,data) VALUES(?,?,?)', (chat, kind, json.dumps(m)))
        return {'id': cur.lastrowid, 'target': target, 'kind': kind}

    def _check_match(self, m, uid, now):
        if uid not in (m['a'], m['b']):
            raise GameError('Вы не участник этой игры.')
        if m['status'] in ('invited', 'playing') and now >= m['expires']:
            raise GameError('Время вышло. Игра отменена без наград и рейтинга.')

    def _do_match_accept(self, c, u, now, chat, match_id):
        self._group(c, chat)
        m = self._match(c, match_id, chat)
        self._check_match(m, u['id'], now)
        if u['id'] != m['b']:
            raise GameError('Принять вызов может только приглашённый игрок.')
        if m['status'] != 'invited':
            return 'Вызов уже принят.'
        other = self._user(c, m['a'])
        self._active(u, now)
        self._active(other, now)
        if m['kind'] == 'duel':
            if abs(u['level'] - other['level']) > self.cfg['social']['max_level_gap']:
                raise GameError('Разница уровней уже слишком большая.')
            power = lambda p: 2 * p['stats']['endurance'] + p['stats']['knowledge'] + p['stats']['agility']
            m['chance_a'] = power(other) / (power(other) + power(u))
            m['stats'] = [copy.deepcopy(other['stats']), copy.deepcopy(u['stats'])]
            m['winner'] = m['a'] if self.rng.random() < m['chance_a'] else m['b']
            m['status'] = 'done'
            self._record_match(c, m, now, u)
            result = f'Дуэль #{m["id"]} завершена. Победитель: {self._user_name(c, m["winner"])}.'
        else:
            m['status'] = 'playing'
            m['expires'] = now + self.cfg['social']['timeout_seconds']
            result = f'Игра #{m["id"]} принята. У каждого два минуты на скрытый выбор.'
        self._save_match(c, m)
        return result

    def _user_name(self, c, uid):
        r = c.execute('SELECT data FROM users WHERE id=?', (uid,)).fetchone()
        return json.loads(r[0])['name'] if r else f'Участник {uid}'

    def _do_match_decline(self, c, u, now, chat, match_id):
        m = self._match(c, match_id, chat)
        self._check_match(m, u['id'], now)
        if m['status'] not in ('invited', 'playing'):
            return 'Игра уже закончилась.'
        m['status'] = 'cancelled'
        self._save_match(c, m)
        return 'Игра отменена без наград.'

    def _do_rps_choose(self, c, u, now, chat, match_id, choice):
        self._group(c, chat)
        m = self._match(c, match_id, chat)
        self._check_match(m, u['id'], now)
        if m['kind'] != 'rps' or m['status'] != 'playing' or choice not in ('rock', 'paper', 'scissors'):
            raise GameError('Игра не ожидает этот ход.')
        if str(u['id']) in m['choices']:
            raise GameError('Выбор уже сохранён. Изменить его нельзя.')
        m['choices'][str(u['id'])] = choice
        result = 'Выбор сохранён. Ждём второго игрока.'
        if len(m['choices']) == 2:
            a, b = m['choices'][str(m['a'])], m['choices'][str(m['b'])]
            winner = None if a == b else (m['a'] if (a, b) in (('rock', 'scissors'), ('scissors', 'paper'), ('paper', 'rock')) else m['b'])
            m.update(winner=winner, status='done')
            self._record_match(c, m, now, u)
            labels = {'rock': 'камень', 'paper': 'бумага', 'scissors': 'ножницы'}
            result = f'Игра #{match_id}: {labels[a]} — {labels[b]}. ' + ('Ничья.' if winner is None else f'Победила ворона {self._user_name(c, winner)}.')
        self._save_match(c, m)
        return result

    def _record_match(self, c, m, now, current):
        day = self.periods(now)[0]
        for player_id in (m['a'], m['b']):
            self._event(c, player_id, 'match', now, data={'kind': m['kind'], 'win': player_id == m['winner'], 'draw': m['winner'] is None})
        pair = c.execute('SELECT COUNT(*) FROM ratings WHERE chat=? AND kind=? AND at>=? AND ((a=? AND b=?) OR (a=? AND b=?))',
                         (m['chat'], m['kind'], day, m['a'], m['b'], m['b'], m['a'])).fetchone()[0]
        if pair < self.cfg['social']['rating_pair_daily']:
            c.execute('INSERT OR IGNORE INTO ratings(match,chat,kind,a,b,winner,at) VALUES(?,?,?,?,?,?,?)',
                      (m['id'], m['chat'], m['kind'], m['a'], m['b'], m['winner'], now))
        if m['kind'] != 'duel':
            return
        # Pair reward is global across groups, once per Moscow day.
        pair_token = ':'.join(map(str, sorted((m['a'], m['b']))))
        already = c.execute('SELECT 1 FROM rewards WHERE source=? AND token=? LIMIT 1', ('duel', f'duel:{day}:{pair_token}')).fetchone()
        if already:
            return
        for uid in (m['a'], m['b']):
            player = current if current['id'] == uid else self._user(c, uid)
            if self._count(c, uid, 'duel_reward', day, now + 0.000001) >= self.cfg['social']['duel_reward_daily']:
                continue
            coins = self.cfg['social']['duel_win_coins' if uid == m['winner'] else 'duel_lose_coins']
            self._reward(c, player, 'duel', f'duel:{day}:{pair_token}', now, coins=coins)
            self._event(c, uid, 'duel_reward', now)
            if uid != current['id']:
                self._save(c, player)

    def _do_ranking(self, c, u, now, chat, kind='rps', weekly=False):
        self._group(c, chat)
        if kind not in ('rps', 'duel'):
            raise GameError('Рейтинг: rps или duel.')
        start = self.periods(now)[1] if weekly else 0
        rows = c.execute('SELECT * FROM ratings WHERE chat=? AND kind=? AND at>=?', (chat, kind, start))
        stats = {}
        for r in rows:
            for uid, other in ((r['a'], r['b']), (r['b'], r['a'])):
                s = stats.setdefault(uid, dict(uid=uid, name=self._user_name(c, uid), wins=0, losses=0, draws=0, games=0))
                s['games'] += 1
                s['draws' if r['winner'] is None else 'wins' if r['winner'] == uid else 'losses'] += 1
        score = lambda s: (s['wins'], s['wins'] / s['games'] if s['games'] >= 5 else 0)
        ordered = sorted(stats.values(), key=score, reverse=True)
        place, last = 0, None
        for i, s in enumerate(ordered, 1):
            if score(s) != last:
                place, last = i, score(s)
            s['place'] = place
        return ordered

    def _do_coop_create(self, c, u, now, chat, role='knowledge'):
        self._group(c, chat)
        self._active(u, now, self.cfg['levels']['coop'])
        if role not in STATS:
            raise GameError('Роли: knowledge, endurance, agility.')
        m = dict(leader=u['id'], members={str(u['id']): role}, status='lobby', created=now,
                 expires=now + 600, version=self.cfg['version'])
        cur = c.execute('INSERT INTO matches(chat,kind,data) VALUES(?,?,?)', (chat, 'coop', json.dumps(m)))
        return f'Сбор #{cur.lastrowid}: от 2 до 5 ворон уровня 5+. Присоединиться: /join {cur.lastrowid} knowledge (или endurance/agility). Сбор открыт 10 минут.'

    def _do_coop_join(self, c, u, now, chat, match_id, role):
        self._group(c, chat)
        self._active(u, now, self.cfg['levels']['coop'])
        m = self._match(c, match_id, chat)
        if m['kind'] != 'coop' or m['status'] != 'lobby' or now >= m['expires']:
            raise GameError('Сбор уже закрыт.')
        if role not in STATS or (str(u['id']) not in m['members'] and len(m['members']) >= 5):
            raise GameError('Неверная роль или группа заполнена.')
        m['members'][str(u['id'])] = role
        self._save_match(c, m)
        return f'Участие и роль «{STATS[role]}» подтверждены.'

    def _do_coop_leave(self, c, u, now, chat, match_id):
        m = self._match(c, match_id, chat)
        if m['kind'] != 'coop' or m['status'] != 'lobby':
            raise GameError('После запуска состав зафиксирован.')
        m['members'].pop(str(u['id']), None)
        if u['id'] == m['leader']:
            m['status'] = 'cancelled'
        self._save_match(c, m)
        return 'Вы вышли из сбора.'

    def _do_coop_start(self, c, u, now, chat, match_id):
        self._group(c, chat)
        m = self._match(c, match_id, chat)
        if m['kind'] != 'coop' or m['status'] != 'lobby' or m['leader'] != u['id'] or now >= m['expires']:
            raise GameError('Запустить открытый сбор может только организатор.')
        if not 2 <= len(m['members']) <= 5:
            raise GameError('Нужно от 2 до 5 подтверждённых участников.')
        players, snapshots = [], []
        for uid, role in m['members'].items():
            p = u if int(uid) == u['id'] else self._user(c, int(uid))
            self._active(p, now, self.cfg['levels']['coop'])
            self._check_adventure_busy(c, p['id'], now)
            if p['last_coop'] is not None and now < p['last_coop'] + self.cfg['adventure']['cooldown_hours'] * 3600:
                raise GameError('Кто-то из участников ещё не восстановился: между кооперативами 12 часов.')
            players.append(p)
            snapshots.append(dict(uid=p['id'], role=role, stat=p['stats'][role], bonus=self._bonus(p, role), fed=self.state(p, now) == 'сыта'))
        cfg = self.cfg['social']
        chance = max(20, min(90, 50 + 2 * sum(s['stat'] for s in snapshots) / len(players)
                            + min(10, sum(s['bonus'] for s in snapshots) / len(players))
                            + 10 * sum(s['fed'] for s in snapshots) / len(players) - 5))
        win = self.rng.random() * 100 < chance
        m.update(status='running', snapshots=snapshots, chance=chance, win=win, ends=now + cfg['coop_minutes'] * 60,
                 xp=cfg['coop_win_xp'] if win else cfg['coop_lose_xp'], coins=cfg['coop_win_coins'] if win else cfg['coop_lose_coins'])
        for p in players:
            p['last_coop'] = now
            if p['id'] != u['id']:
                self._save(c, p)
        self._save_match(c, m)
        return f'Кооператив #{match_id} начался. Шанс {chance:.0f}%, длительность {cfg["coop_minutes"]} мин. Результат: /coop_result {match_id}'

    def _do_coop_result(self, c, u, now, chat, match_id):
        self._group(c, chat)
        m = self._match(c, match_id, chat)
        if m['kind'] != 'coop' or str(u['id']) not in m['members'] or m['status'] not in ('running', 'done'):
            raise GameError('Вы не участник запущенного кооператива.')
        if now < m['ends']:
            return f'Кооператив продолжается. Осталось {int((m["ends"] - now + 59) // 60)} мин.'
        if m['status'] != 'done':
            for uid in m['members']:
                p = u if int(uid) == u['id'] else self._user(c, int(uid))
                self._reward(c, p, 'coop', f'coop:{match_id}', now, m['xp'], m['coins'])
                self._event(c, p['id'], 'coop', now)
                if p['id'] != u['id']:
                    self._save(c, p)
            m['status'] = 'done'
            self._save_match(c, m)
        return f'Кооператив #{match_id}: {"успех" if m["win"] else "неудача"}. Каждому {m["xp"]} XP и {m["coins"]} жетонов, однократно.'

    def _do_schedule_add(self, c, u, now, weekday, starts, ends, title):
        return self._schedule_add(c, u, now, weekday, starts, ends, title)

    def _do_schedules(self, c, u, now):
        return [dict(r) for r in c.execute('SELECT * FROM schedules WHERE owner=? ORDER BY weekday,starts', (u['id'],))]

    def _do_schedule_remove(self, c, u, now, schedule_id):
        c.execute('DELETE FROM schedules WHERE id=? AND owner=?', (schedule_id, u['id']))
        # Old undelivered notices for the removed class must never be sent.
        for r in c.execute("SELECT token,data FROM notifications WHERE owner=? AND status='pending'", (u['id'],)).fetchall():
            if json.loads(r['data']).get('schedule_id') == schedule_id:
                c.execute("UPDATE notifications SET status='cancelled' WHERE token=?", (r['token'],))
        self._schedule_meta(c)
        c.execute('DELETE FROM schedule_meta WHERE schedule=? AND owner=?', (schedule_id, u['id']))
        return 'Занятие удалено.'

    def _do_notify(self, c, u, now):
        u['notifications'] = not u.get('notifications', False)
        return 'Уведомления расписания ' + ('включены.' if u['notifications'] else 'выключены.')

    def due_notifications(self):
        """Durable outbox; skip notices over 10 minutes old after downtime."""
        now = self.clock()
        date = datetime.fromtimestamp(now, self.tz)
        day = date.date().isoformat()
        due = []
        with self.connect() as c:
            for r in c.execute('SELECT * FROM schedules WHERE weekday=?', (date.isoweekday(),)).fetchall():
                u = self._user(c, r['owner'])
                if not u.get('notifications') or u['paused_at'] is not None:
                    continue
                for kind, field in (('start', 'starts'), ('end', 'ends')):
                    at = datetime.fromisoformat(f'{day}T{r[field]}').replace(tzinfo=self.tz).timestamp()
                    if not 0 <= now - at <= 600:
                        continue
                    token = f'class:{r["id"]}:{day}:{kind}'
                    payload = dict(schedule_id=r['id'], title=r['title'], kind=kind, at=at, source='manual', timezone=self.cfg['timezone'])
                    c.execute('INSERT OR IGNORE INTO notifications VALUES(?,?,?,?)', (token, u['id'], json.dumps(payload), 'pending'))
            for r in c.execute("SELECT * FROM notifications WHERE status='pending'").fetchall():
                payload = json.loads(r['data'])
                u = self._user(c, r['owner'])
                if not u.get('notifications') or u['paused_at'] is not None or now - payload['at'] > 600:
                    c.execute("UPDATE notifications SET status='cancelled' WHERE token=?", (r['token'],))
                    continue
                if now >= payload['at']:
                    due.append(dict(payload, token=r['token'], owner=r['owner']))
        return due

    def acknowledge_notification(self, token):
        with self.connect() as c:
            c.execute("UPDATE notifications SET status='sent' WHERE token=?", (token,))

    def _task_numbers(self, c, uid):
        rows = c.execute(
            'SELECT id,data FROM tasks WHERE owner=? ORDER BY id',
            (uid,),
        ).fetchall()

        tasks = [
            (row['id'], json.loads(row['data']))
            for row in rows
        ]
        last = max(
            (task.get('number', 0) for _, task in tasks),
            default=0,
        )

        numbers = {}

        for task_id, task in tasks:
            if 'number' not in task:
                last += 1
                task['number'] = last

                c.execute(
                    'UPDATE tasks SET data=? WHERE id=? AND owner=?',
                    (
                        json.dumps(task, ensure_ascii=False),
                        task_id,
                        uid,
                    ),
                )

            numbers[task_id] = task['number']

        return numbers

    def _task_id_from_number(self, c, uid, number):
        for task_id, own_number in self._task_numbers(c, uid).items():
            if own_number == number:
                return task_id

        raise GameError(f'Ваша задача #{number} не найдена.')