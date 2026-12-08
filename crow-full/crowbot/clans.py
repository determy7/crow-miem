"""Moderated clans, explicit six-person consent, weekly seasons and review drafts."""
import json
from datetime import datetime
from .errors import GameError


class ClanMixin:
    def _clan(self, c, clan_id):
        r = c.execute('SELECT data FROM clan_records WHERE id=?', (clan_id,)).fetchone()
        if not r:
            raise GameError('Клан не найден.')
        return dict(json.loads(r[0]), id=clan_id)

    def _save_clan(self, c, clan):
        c.execute('UPDATE clan_records SET data=? WHERE id=?', (json.dumps(clan, ensure_ascii=False), clan['id']))

    def _membership(self, c, uid):
        r = c.execute('SELECT clan FROM clan_members WHERE owner=?', (uid,)).fetchone()
        return r[0] if r else None

    def _own_clan(self, c, uid, leader=False):
        cid = self._membership(c, uid)
        if cid is None:
            raise GameError('Вы пока не в клане. /clan_create Название | Описание или /clan_join НОМЕР')
        clan = self._clan(c, cid)
        if leader and clan['leader'] != uid:
            raise GameError('Это действие доступно лидеру клана.')
        return clan

    def _switch_ready(self, c, uid, now):
        r = c.execute('SELECT blocked_until FROM clan_switch WHERE owner=?', (uid,)).fetchone()
        if r and now < r[0]:
            raise GameError('После смены клана участие в битвах закрыто на 48 часов.')

    def _do_clan_create(self, c, u, now, name, description=''):
        if self._membership(c, u['id']) is not None:
            raise GameError('Сначала выйдите из текущего клана.')
        name, description = ' '.join(name.split()), description.strip()
        if not 2 <= len(name) <= 40 or len(description) > 400:
            raise GameError('Название: 2–40 символов; описание до 400.')
        count = c.execute('SELECT COUNT(*) FROM clan_records').fetchone()[0]
        if count >= 10000:
            raise GameError('Лимит кланов пилота достигнут.')
        data = dict(name=name, description=description, leader=u['id'], approved=False, active=True,
                    team=[], titles=[], created=now)
        cid = c.execute('INSERT INTO clan_records(data) VALUES(?)', (json.dumps(data, ensure_ascii=False),)).lastrowid
        c.execute('INSERT INTO clan_members VALUES(?,?,?)', (u['id'], cid, now))
        self._event(c, u['id'], 'clan_join', now, data={'clan': cid})
        return f'Создан клан #{cid}: {name}. Название ждёт проверки модератором. После одобрения можно приглашать участников.'

    def _do_clan_join(self, c, u, now, clan_id):
        if self._membership(c, u['id']) is not None:
            raise GameError('Можно состоять только в одном клане. Сначала /clan_leave.')
        clan = self._clan(c, clan_id)
        if not clan['approved'] or not clan['active']:
            raise GameError('Клан ещё не одобрен или закрыт.')
        if c.execute('SELECT COUNT(*) FROM clan_members WHERE clan=?', (clan_id,)).fetchone()[0] >= self.cfg['clans']['max_members']:
            raise GameError('Клан заполнен.')
        c.execute('INSERT INTO clan_members VALUES(?,?,?)', (u['id'], clan_id, now))
        self._event(c, u['id'], 'clan_join', now, data={'clan': clan_id})
        return 'Вы вступили в клан ' + clan['name']

    def _leave_clan(self, c, uid, now):
        cid = self._membership(c, uid)
        if cid is None:
            return
        clan = self._clan(c, cid)
        members = [r[0] for r in c.execute('SELECT owner FROM clan_members WHERE clan=?', (cid,))]
        if clan['leader'] == uid and len(members) > 1:
            raise GameError('Сначала передайте лидерство: /clan_transfer ID_УЧАСТНИКА')
        c.execute('DELETE FROM clan_members WHERE owner=?', (uid,))
        c.execute('INSERT INTO clan_switch VALUES(?,?) ON CONFLICT(owner) DO UPDATE SET blocked_until=excluded.blocked_until',
                  (uid, now + self.cfg['clans']['switch_hours'] * 3600))
        clan['team'] = [x for x in clan['team'] if x != uid]
        if len(members) == 1:
            clan['active'] = False
        self._save_clan(c, clan)

    def _do_clan_leave(self, c, u, now):
        self._leave_clan(c, u['id'], now)
        return 'Вы вышли из клана. В новом клане битвы будут доступны через 48 часов.'

    def _do_clan_transfer(self, c, u, now, target):
        clan = self._own_clan(c, u['id'], leader=True)
        if target == u['id'] or self._membership(c, target) != clan['id']:
            raise GameError('Выберите другого участника своего клана.')
        clan['leader'] = target
        self._save_clan(c, clan)
        return 'Лидерство передано.'

    def _do_clan_status(self, c, u, now):
        self._close_clan_seasons(c, now)
        clan = self._own_clan(c, u['id'])
        members = [dict(uid=r[0], name=self._user_name(c, r[0])) for r in c.execute('SELECT owner FROM clan_members WHERE clan=? ORDER BY joined', (clan['id'],))]
        return dict(clan, members=members)

    def _do_clan_list(self, c, u, now):
        result = []
        for r in c.execute('SELECT id,data FROM clan_records'):
            clan = json.loads(r['data'])
            if clan['approved'] and clan['active']:
                result.append({'id': r['id'], 'name': clan['name'], 'description': clan['description'],
                               'members': c.execute('SELECT COUNT(*) FROM clan_members WHERE clan=?', (r['id'],)).fetchone()[0]})
        return result

    def _do_clan_team(self, c, u, now, members):
        clan = self._own_clan(c, u['id'], leader=True)
        if len(members) != 3 or len(set(members)) != 3:
            raise GameError('Нужно ровно три разных участника.')
        for uid in members:
            if self._membership(c, uid) != clan['id']:
                raise GameError('Все три участника должны состоять в вашем клане.')
            self._user(c, uid)
        clan['team'] = list(members)
        self._save_clan(c, clan)
        return 'Состав сохранён. Каждый участник отдельно подтвердит конкретную битву.'

    def _team_ready(self, c, clan_id, members, now):
        clan = self._clan(c, clan_id)
        if not clan['approved'] or not clan['active'] or len(members) != 3 or len(set(members)) != 3:
            raise GameError('Нужен одобренный клан и состав из трёх разных ворон.')
        players = []
        for uid in members:
            if self._membership(c, uid) != clan_id:
                raise GameError('Состав изменился. Создайте новый вызов.')
            self._switch_ready(c, uid, now)
            player = self._user(c, uid)
            self._active(player, now)
            players.append(player)
        return players

    def _clan_limits(self, c, a, b, now):
        day = self.periods(now)[0]
        count = {a: 0, b: 0}
        for r in c.execute("SELECT data FROM matches WHERE kind='clan'"):
            battle = json.loads(r[0])
            if battle['status'] != 'done' or battle['finished'] < day:
                continue
            pair = {battle['a_clan'], battle['b_clan']}
            if pair == {a, b}:
                raise GameError('Эти кланы уже провели зачётную битву сегодня.')
            for cid in count:
                count[cid] += cid in pair
        if max(count.values()) >= self.cfg['clans']['daily_matches']:
            raise GameError('Один из кланов уже провёл три зачётные битвы за сутки.')

    def _do_clan_battle(self, c, u, now, chat, target_clan):
        self._group(c, chat)
        clan = self._own_clan(c, u['id'], leader=True)
        other = self._clan(c, target_clan)
        if clan['id'] == other['id'] or not other['approved'] or not other['active']:
            raise GameError('Выберите другой одобренный клан.')
        self._team_ready(c, clan['id'], clan['team'], now)
        self._clan_limits(c, clan['id'], target_clan, now)
        m = dict(a_clan=clan['id'], b_clan=target_clan, a_team=list(clan['team']), b_team=[],
                 status='invited', accepted=[], created=now, expires=now + self.cfg['clans']['invite_minutes'] * 60,
                 version=self.cfg['version'])
        mid = c.execute('INSERT INTO matches(chat,kind,data) VALUES(?,?,?)', (chat, 'clan', json.dumps(m))).lastrowid
        return {'id': mid, 'text': f'Клановый вызов #{mid}: {clan["name"]} → {other["name"]}. Лидер приглашённого клана: /clan_accept {mid}'}

    def _do_clan_accept(self, c, u, now, chat, match_id):
        self._group(c, chat)
        m = self._match(c, match_id, chat)
        if m['kind'] != 'clan' or m['status'] != 'invited' or now >= m['expires']:
            raise GameError('Приглашение закрыто или истекло.')
        clan = self._own_clan(c, u['id'], leader=True)
        if clan['id'] != m['b_clan']:
            raise GameError('Принять вызов может лидер приглашённого клана.')
        a = self._team_ready(c, m['a_clan'], m['a_team'], now)
        b = self._team_ready(c, clan['id'], clan['team'], now)
        if abs(sum(p['level'] for p in a) - sum(p['level'] for p in b)) / 3 > self.cfg['clans']['level_gap']:
            raise GameError('Для битвы нужны близкие средние уровни составов (разница не более двух).')
        m['b_team'] = list(clan['team'])
        m['status'] = 'consent'
        m['expires'] = now + self.cfg['clans']['invite_minutes'] * 60
        self._save_match(c, m)
        return f'Битва #{match_id}: каждый из шести участников должен нажать «Участвую». До этого боя и очков нет.'

    def _do_clan_consent(self, c, u, now, chat, match_id):
        self._group(c, chat)
        m = self._match(c, match_id, chat)
        if m['kind'] != 'clan' or u['id'] not in m['a_team'] + m['b_team']:
            raise GameError('Вы не участник выбранного состава.')
        if m['status'] == 'done':
            return self._clan_result_text(c, m)
        if m['status'] != 'consent' or now >= m['expires']:
            raise GameError('Сбор подтверждений закрыт или истёк.')
        if u['id'] not in m['accepted']:
            m['accepted'].append(u['id'])
        if len(m['accepted']) < 6:
            self._save_match(c, m)
            return f'Участие подтверждено: {len(m["accepted"])}/6.'
        a = self._team_ready(c, m['a_clan'], m['a_team'], now)
        b = self._team_ready(c, m['b_clan'], m['b_team'], now)
        if abs(sum(p['level'] for p in a) - sum(p['level'] for p in b)) / 3 > self.cfg['clans']['level_gap']:
            raise GameError('Средние уровни составов изменились. Нужен новый вызов.')
        self._clan_limits(c, m['a_clan'], m['b_clan'], now)
        power = lambda p: 2 * p['stats']['endurance'] + p['stats']['knowledge'] + p['stats']['agility']
        results = []
        for left, right in zip(a, b):
            chance = power(left) / (power(left) + power(right))
            winner = left['id'] if self.rng.random() < chance else right['id']
            results.append(dict(a=left['id'], b=right['id'], winner=winner, chance=chance,
                                stats_a=left['stats'], stats_b=right['stats']))
        wins_a = sum(r['winner'] in m['a_team'] for r in results)
        m.update(status='done', finished=now, season=self.periods(now)[1], results=results,
                 winner=m['a_clan'] if wins_a >= 2 else m['b_clan'], points=self.cfg['clans']['match_points'],
                 names={str(cid): self._clan(c, cid)['name'] for cid in (m['a_clan'], m['b_clan'])})
        self._save_match(c, m)
        for uid in m['a_team'] + m['b_team']:
            self._event(c, uid, 'clan_battle', now, data={'win': (uid in m['a_team']) == (m['winner'] == m['a_clan'])})
        return self._clan_result_text(c, m)

    def _clan_result_text(self, c, m):
        a_wins = sum(r['winner'] in m['a_team'] for r in m['results'])
        name = m.get('names', {}).get(str(m['winner']), self._clan(c, m['winner'])['name'])
        return f'Битва #{m["id"]}: {a_wins}:{3-a_wins}. Победил клан «{name}»: +{m["points"]} очка сезона. Итог фиксирован; повторно очки не начисляются.'

    def _do_clan_cancel(self, c, u, now, chat, match_id):
        m = self._match(c, match_id, chat)
        if m['kind'] != 'clan':
            raise GameError('Это не клановый вызов.')
        leaders = [self._clan(c, cid)['leader'] for cid in (m['a_clan'], m['b_clan'])]
        if u['id'] not in m['a_team'] + m['b_team'] + leaders:
            raise GameError('Отменить может участник или лидер приглашённого клана.')
        if m['status'] == 'done':
            raise GameError('Завершённую битву отменить нельзя.')
        m['status'] = 'cancelled'
        self._save_match(c, m)
        return 'Вызов отменён без очков.'

    def _clan_ranking(self, c, period):
        battles = []
        for r in c.execute("SELECT data FROM matches WHERE kind='clan'"):
            b = json.loads(r[0])
            if b['status'] == 'done' and b['season'] == period:
                battles.append(b)
        stats = {}
        for b in battles:
            for side in ('a', 'b'):
                cid = b[side + '_clan']
                clan = self._clan(c, cid)
                s = stats.setdefault(cid, dict(id=cid, name=clan['name'] if clan['approved'] else f'Клан #{cid} (скрыт)', points=0, wins=0, matches=0, duels=0, head=0))
                s['matches'] += 1
                s['wins'] += b['winner'] == cid
                s['points'] += b['points'] if b['winner'] == cid else 0
                s['duels'] += sum(r['winner'] in b[side + '_team'] for r in b['results'])
        for b in battles:
            if stats[b['a_clan']]['points'] == stats[b['b_clan']]['points']:
                stats[b['winner']]['head'] += 1
        score = lambda s: (s['points'], s['head'], s['duels'])
        ordered = sorted(stats.values(), key=score, reverse=True)
        last, place = None, 0
        for i, s in enumerate(ordered, 1):
            if score(s) != last:
                last, place = score(s), i
            s['place'] = place
        return ordered

    def _close_clan_seasons(self, c, now):
        current = self.periods(now)[1]
        periods = set()
        for r in c.execute("SELECT data FROM matches WHERE kind='clan'"):
            b = json.loads(r[0])
            if b['status'] == 'done' and b['season'] < current:
                periods.add(b['season'])
        for period in periods:
            if c.execute('SELECT 1 FROM clan_seasons WHERE period=?', (period,)).fetchone():
                continue
            ranking = self._clan_ranking(c, period)
            winners = [s for s in ranking if s['place'] == 1]
            title = 'Победитель сезона ' + datetime.fromtimestamp(period, self.tz).strftime('%d.%m.%Y')
            for winner in winners:
                clan = self._clan(c, winner['id'])
                if title not in clan['titles']:
                    clan['titles'].append(title)
                    self._save_clan(c, clan)
            draft = 'Итоги кланового сезона ' + datetime.fromtimestamp(period, self.tz).strftime('%d.%m.%Y') + '\n'
            draft += '\n'.join(f'{r["place"]}. {r["name"]}: {r["points"]} очков, {r["duels"]} выигранных дуэлей.' for r in ranking)
            data = dict(ranking=ranking, winners=[w['id'] for w in winners], title=title, draft=draft, approved=False)
            c.execute('INSERT INTO clan_seasons VALUES(?,?)', (period, json.dumps(data, ensure_ascii=False)))

    def _do_clan_top(self, c, u, now):
        self._close_clan_seasons(c, now)
        return self._clan_ranking(c, self.periods(now)[1])

    def _do_season_archive(self, c, u, now):
        self._close_clan_seasons(c, now)
        return [dict(json.loads(r['data']), period=r['period']) for r in c.execute('SELECT * FROM clan_seasons ORDER BY period DESC LIMIT 12')]

    def moderate_clan(self, actor, clan_id, approve):
        self.require_admin(actor)
        with self.connect() as c:
            clan = self._clan(c, clan_id)
            clan['approved'] = bool(approve)
            self._save_clan(c, clan)
            self._audit(c, actor, 'moderate_clan', {'clan': clan_id, 'approve': approve})
            return 'Клан одобрен.' if approve else 'Клан скрыт; новые битвы запрещены.'

    def season_draft(self, actor, period=None):
        self.require_admin(actor)
        with self.connect() as c:
            self._close_clan_seasons(c, self.clock())
            r = c.execute('SELECT * FROM clan_seasons ORDER BY period DESC LIMIT 1').fetchone() if period is None else c.execute('SELECT * FROM clan_seasons WHERE period=?', (period,)).fetchone()
            if not r:
                raise GameError('Завершённых сезонов ещё нет.')
            data = json.loads(r['data'])
            return {'period': r['period'], 'text': data['draft']}

    def reserve_publication(self, actor, period):
        self.require_admin(actor)
        with self.connect() as c:
            r = c.execute('SELECT data FROM clan_seasons WHERE period=?', (period,)).fetchone()
            if not r:
                raise GameError('Сезон не найден.')
            if c.execute('SELECT 1 FROM publications WHERE period=?', (period,)).fetchone():
                raise GameError('Публикация уже отправлена или её отправка требует ручной проверки. Повтор заблокирован.')
            c.execute('INSERT INTO publications VALUES(?,?,?,?)', (period, 'reserved', actor, self.clock()))
            self._audit(c, actor, 'season_publish', {'period': period})
            return json.loads(r[0])['draft']

    def publication_sent(self, period):
        with self.connect() as c:
            c.execute("UPDATE publications SET state='sent' WHERE period=?", (period,))
