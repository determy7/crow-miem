"""Owner-scoped testing tools. Authorization is enforced here and in the UI."""
import csv
import io
import json
from datetime import datetime
from .errors import GameError

ADMIN_HELP = '''🛠 Тестовая панель
/test_hungry — голодная ворона
/test_sleep — спящая ворона
/test_fed — полные 6 часов сытости
/test_xp 500 — опыт
/test_coins 1000 — жетоны
/test_tickets 10 — билеты
/test_materials 100 — материалы
/test_points 5 — свободные очки
/test_level 10 — установить уровень
/test_item notebook 1 — выдать предмет
/test_pity — следующее открытие гарантированно эпическое
/test_cooldowns — сбросить свои интервалы похода/кооператива и блок смены клана
/test_finish adventure — закончить ожидание похода (или focus / coop)
/test_ready day — подготовить дневные цели (или week)
/test_users — ID и игровые имена участников
/test_stats — общая статистика без секретов
/test_retention — D1/D7/D30, без админов и тестовых событий
/test_export — CSV событий с отметками тестовых действий
/test_delete — удалить свою ворону, сохранить задачи и журнал
/test_reset — полный сброс только своего игрового профиля

Выполненные игры других участников и реферальная история не удаляются.
Модерация: /clan_pending, /clan_approve ID, /clan_hide ID.
Публикации: /season_draft — сначала просмотр, затем отдельная кнопка отправки.
'''


class AdminMixin:
    def require_admin(self, uid):
        if uid not in self.admin_user_ids:
            raise GameError('Тестовые функции доступны только администраторам.')

    def _audit(self, c, actor, action, data=None):
        c.execute('INSERT INTO admin_audit(actor,action,at,data) VALUES(?,?,?,?)',
                  (actor, action, self.clock(), json.dumps(data or {}, ensure_ascii=False)))

    def admin_action(self, actor, action, request_id, value=0, item=None):
        self.require_admin(actor)
        now = self.clock()
        receipt = 'admin:' + str(request_id)
        with self.connect() as c:
            cached = c.execute('SELECT data FROM receipts WHERE owner=? AND token=?', (actor, receipt)).fetchone()
            if cached:
                return json.loads(cached[0])
            if action == 'users':
                result = [{'id': r['id'], 'name': json.loads(r['data'])['name']} for r in c.execute('SELECT * FROM users ORDER BY id')]
            elif action == 'stats':
                result = {name: c.execute(f'SELECT COUNT(*) FROM {name}').fetchone()[0]
                          for name in ('users', 'tasks', 'activities', 'matches', 'clan_records', 'rewards')}
                result['issued'] = dict(c.execute('SELECT COALESCE(SUM(xp),0) xp,COALESCE(SUM(coins),0) coins,COALESCE(SUM(tickets),0) tickets FROM rewards').fetchone())
                result['balance_version'] = self.cfg['version']
            elif action == 'clan_pending':
                result = [dict(json.loads(r['data']), id=r['id']) for r in c.execute('SELECT * FROM clan_records') if not json.loads(r['data'])['approved'] and json.loads(r['data'])['active']]
            else:
                u = self._user(c, actor)
                effective = u['paused_at'] if u['paused_at'] is not None else now
                if action in ('delete', 'reset'):
                    self._prepare_own_delete(c, actor, now)
                    c.execute('DELETE FROM users WHERE id=?', (actor,))
                    c.execute('DELETE FROM drafts WHERE owner=?', (actor,))
                    c.execute('DELETE FROM activities WHERE owner=?', (actor,))
                    c.execute("UPDATE notifications SET status='cancelled' WHERE owner=? AND status='pending'", (actor,))
                    if action == 'reset':
                        for table in ('tasks', 'rewards', 'events', 'schedules', 'notifications'):
                            c.execute(f'DELETE FROM {table} WHERE owner=?', (actor,))
                        self._schedule_meta(c)
                        c.execute('DELETE FROM schedule_meta WHERE owner=?', (actor,))
                    result = 'Своя ворона удалена. ' + ('Личные задачи и прогресс сброшены.' if action == 'reset' else 'Задачи и журнал сохранены.') + ' Создать заново: /start'
                else:
                    if action in ('hungry', 'sleep', 'fed'):
                        elapsed = 0 if action == 'fed' else self.cfg['care']['fed_hours'] * 3600
                        if action == 'sleep':
                            elapsed += self.cfg['care']['sleep_hungry_days'] * 86400
                        u['fed_at'] = effective - elapsed
                        result = 'Состояние: ' + self.state(u, now) + '. Каникулы переключаются отдельно.'
                    elif action in ('xp', 'coins', 'tickets', 'materials', 'points'):
                        if type(value) is not int or not 1 <= value <= 100000:
                            raise GameError('Количество: целое число от 1 до 100000.')
                        if action in ('xp', 'coins', 'tickets'):
                            self._reward(c, u, 'test', receipt, now, **{action: value})
                        else:
                            u[action] += value
                        result = f'Тестовая выдача {action}: +{value}.'
                    elif action == 'level':
                        if type(value) is not int or not 1 <= value <= 100:
                            raise GameError('Уровень: от 1 до 100.')
                        allocated = sum(u['stats'].values()) - 9
                        u['level'], u['xp'], u['points'] = value, 0, max(0, value - 1 - allocated)
                        if value >= self.cfg['levels']['adventure'] and not u['starter_ticket']:
                            u['starter_ticket'] = True
                            u['tickets'] += 1
                        result = f'Уровень установлен: {value}. Характеристики сохранены.'
                    elif action == 'item':
                        if item not in self.cfg['items'] or type(value) is not int or not 1 <= value <= 100:
                            raise GameError('Пример: /test_item memo 3. Не более 100 предметов за раз.')
                        for _ in range(value):
                            self._grant_item(u, item)
                        result = f'Выдано {value}: {self.cfg["items"][item]["name"]}. Постоянные дубликаты превращаются в материалы.'
                    elif action == 'pity':
                        u['pity'] = self.cfg['gacha']['pity'] - 1
                        result = 'Следующая посылка гарантирует эпическую категорию. Для открытия нужен билет.'
                    elif action == 'cooldowns':
                        u['last_adventure'] = u['last_coop'] = None
                        c.execute('DELETE FROM clan_switch WHERE owner=?', (actor,))
                        result = 'Свои интервалы похода, кооператива и смены клана сброшены. Незавершённые активности сохраняются.'
                    elif action == 'finish':
                        if item in ('focus', 'adventure'):
                            a = self._activity(c, actor, item)
                            if not a or a['claimed']:
                                raise GameError('Нет незавершённого таймера этого типа.')
                            a['ends'] = now
                            self._save_activity(c, a)
                        elif item == 'coop':
                            found = False
                            for row in c.execute("SELECT id,chat FROM matches WHERE kind='coop'").fetchall():
                                m = self._match(c, row['id'], row['chat'])
                                if m['status'] == 'running' and str(actor) in m['members']:
                                    m['ends'] = now
                                    self._save_match(c, m)
                                    found = True
                            if not found:
                                raise GameError('Вы не участвуете в запущенном кооперативе.')
                        else:
                            raise GameError('Тип таймера: adventure, focus, coop.')
                        result = 'Ожидание завершено. Получите результат обычной командой; сохранённый исход не менялся.'
                    elif action == 'ready':
                        if item not in ('day', 'week'):
                            raise GameError('Пример: /test_ready day или /test_ready week')
                        if item == 'day':
                            self._event(c, actor, 'feed', now, data={'test': True})
                            self._event(c, actor, 'task', now, data={'test': True})
                        else:
                            self._event(c, actor, 'task', now, amount=5, data={'test': True})
                            self._event(c, actor, 'adventure', now, amount=2, data={'test': True})
                        result = 'Тестовые условия целей выполнены. Награду получите в /goals; уже выданная награда не повторяется.'
                    else:
                        raise GameError('Неизвестная тестовая функция. /test')
                    self._save(c, u)
            self._audit(c, actor, action, {'value': value, 'item': item})
            c.execute('INSERT INTO receipts VALUES(?,?,?)', (actor, receipt, json.dumps(result, ensure_ascii=False)))
            return result

    def _prepare_own_delete(self, c, uid, now):
        # Do not destroy a running team activity or leave an orphaned leader.
        for row in c.execute('SELECT id,chat,kind FROM matches').fetchall():
            m = self._match(c, row['id'], row['chat'])
            if row['kind'] == 'coop':
                if str(uid) in m['members']:
                    if m['status'] == 'running':
                        raise GameError('Сначала завершите свой кооператив и получите результат.')
                    if m['status'] == 'lobby':
                        m['members'].pop(str(uid), None)
                        if m['leader'] == uid:
                            m['status'] = 'cancelled'
                        self._save_match(c, m)
            elif row['kind'] in ('rps', 'duel'):
                if uid in (m['a'], m['b']) and m['status'] in ('invited', 'playing'):
                    m['status'] = 'cancelled'
                    self._save_match(c, m)
            elif row['kind'] == 'clan' and uid in m['a_team'] + m['b_team'] and m['status'] != 'done':
                m['status'] = 'cancelled'
                self._save_match(c, m)
        if self._membership(c, uid) is not None:
            self._leave_clan(c, uid, now)

    def export_events(self, actor):
        self.require_admin(actor)
        out = io.StringIO(newline='')
        writer = csv.writer(out)
        writer.writerow(['kind', 'user_id', 'at_utc', 'source', 'xp_or_amount', 'coins', 'tickets', 'test_or_details'])
        with self.connect() as c:
            for row in c.execute('SELECT * FROM events ORDER BY id'):
                writer.writerow(['event', row['owner'], row['at'], row['kind'], row['amount'], '', '', row['data']])
            for row in c.execute('SELECT * FROM rewards ORDER BY id'):
                writer.writerow(['reward', row['owner'], row['at'], row['source'], row['xp'], row['coins'], row['tickets'], row['source'] == 'test'])
            for row in c.execute('SELECT * FROM admin_audit ORDER BY id'):
                writer.writerow(['admin', row['actor'], row['at'], row['action'], '', '', '', row['data']])
        # Text details are JSON objects; raw task titles are not exported.
        text = out.getvalue()
        return ('\ufeff' + text).encode('utf-8')

    def retention_report(self, actor):
        self.require_admin(actor)
        today = datetime.fromtimestamp(self.clock(), self.tz).date()
        with self.connect() as c:
            accounts = [(r['id'], datetime.fromtimestamp(r['created_at'], self.tz).date())
                        for r in c.execute('SELECT * FROM accounts') if r['id'] not in self.admin_user_ids and r['created_at'] > 0]
            any_days, useful_days = {}, {}
            for row in c.execute('SELECT owner,kind,at,data FROM events'):
                if row['owner'] in self.admin_user_ids or json.loads(row['data']).get('test'):
                    continue
                day = datetime.fromtimestamp(row['at'], self.tz).date()
                any_days.setdefault(row['owner'], set()).add(day)
                if row['kind'] in ('task', 'task_complete'):
                    useful_days.setdefault(row['owner'], set()).add(day)
            result = {}
            for interval in (1, 7, 30):
                eligible = [(uid, created) for uid, created in accounts if (today - created).days >= interval]
                any_count = sum(any((day-created).days == interval for day in any_days.get(uid, set())) for uid, created in eligible)
                useful = sum(any((day-created).days == interval for day in useful_days.get(uid, set())) for uid, created in eligible)
                result[f'D{interval}'] = {'eligible': len(eligible), 'returned': any_count, 'useful_returned': useful,
                                         'rate': round(any_count / len(eligible), 4) if eligible else None}
            result['note'] = 'Админы и тестовые события исключены. Полезное действие здесь — выполнение своей задачи; вопросов ИИ в автономном боте нет.'
            return result
