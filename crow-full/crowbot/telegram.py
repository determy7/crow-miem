"""Telegram adapter. All economy checks live in core.Game, not in buttons."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import logging
import io
import json
import os
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.types import BotCommand, CallbackQuery, ChatMemberUpdated, InlineKeyboardButton, InlineKeyboardMarkup, Message
from dotenv import load_dotenv

from .core import Game, GameError, ROOT, STATS
from .deadlines import split_task_text
from .ui_extra import handle_message, handle_callback, show_tasks

log = logging.getLogger(__name__)


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=action) for label, action in row] for row in rows])


def menu(local_tasks=True, level=1):
    rows = [[('🐦 Ворона', 'pet'), ('🌾 Покормить', 'feed')]]
    if local_tasks:
        rows += [[('✅ Задачи', 'tasks'), ('➕ Добавить', 'newtask')], [('⏱ Фокус', 'focus_help'), ('🎯 Цели', 'goals')]]
    if level >= 2:
        rows += [[('🛒 Магазин', 'shop'), ('🎒 Инвентарь', 'inventory')]]
    if level >= 3:
        rows += [[('🗺 Приключения', 'adventures'), ('🎁 Посылка', 'gacha_info')]]
    rows += [[('📚 Характеристики', 'stats'), ('🏅 Достижения', 'achievements')],
             [('🏖 Каникулы', 'vacation'), ('Ещё', 'extra')]]
    return keyboard(rows)


async def main():
    load_dotenv(ROOT / '.env', encoding='utf-8-sig')
    token = os.getenv('BOT_TOKEN', '').strip()
    if not token:
        raise SystemExit('Заполните BOT_TOKEN в .env. Инструкция — README.md.')
    db = Path(os.getenv('DB_PATH', 'data/game.sqlite3'))
    if not db.is_absolute():
        db = ROOT / db
    try:
        admin_text = os.getenv('ADMIN_USER_IDS', os.getenv('ADMIN_USER_ID', ''))
        admin_ids = {int(x.strip()) for x in admin_text.split(',') if x.strip()}
    except ValueError:
        raise SystemExit('ADMIN_USER_IDS: нужны числовые Telegram ID через запятую.') from None
    game = Game(db, admin_ids=admin_ids)
    local_tasks = os.getenv('ENABLE_LOCAL_TASKS', '1') == '1'
    try:
        allowed = {int(x.strip()) for x in os.getenv('ALLOWED_USER_IDS', '').split(',') if x.strip()}
    except ValueError:
        raise SystemExit('ALLOWED_USER_IDS: нужны числовые Telegram ID через запятую.') from None
    bot = Bot(token)
    router = Router()
    dp = Dispatcher()
    dp.include_router(router)
    naming = {}  # The first-run name draft; task input drafts persist in SQLite.
    task_actions = {'tasks', 'archive', 'task_add', 'task_done', 'task_restore', 'task_deadline', 'task_split', 'focus_start', 'focus_result', 'focus_cancel', 'task_rename'}

    def permitted(uid):
        return not allowed or uid in allowed or uid in admin_ids

    def call(uid, action, key=None, **kwargs):
        if action in task_actions and not local_tasks:
            raise GameError('Локальные задачи отключены в настройках тестового бота.')
        return game.act(
            uid,
            action,
            request_id=key,
            user_numbers=bool(key and key.startswith('m:')),
            **kwargs,
        )

    async def send(message, text, reply_markup=None):
        # Lists and user names are sent as plain text, never parsed as HTML/Markdown.
        text = str(text)
        for offset in range(0, len(text), 3800):
            await message.answer(text[offset:offset + 3800], reply_markup=reply_markup if offset + 3800 >= len(text) else None)

    async def screen(message, uid, action):
        p = call(uid, 'profile')
        if action in ('tasks', 'archive'):
            if not local_tasks:
                raise GameError('Локальные задачи отключены.')
            await show_tasks(message, uid, game, send, keyboard, archive=action == 'archive')
            return
        if action == 'pet':
            gear = ', '.join(game.cfg['items'][i]['name'] for i in p['equipment'].values() if i) or 'нет'
            duration = max(0, int((p['hungry_at'] - (p['paused_at'] if p['paused_at'] is not None else game.clock())) / 60))
            text = (f'🐦 Ворона {p["name"]} • уровень {p["level"]}\n'
                    f'Опыт: {p["xp"]}/{p["next_level"]} • Жетоны: {p["coins"]}\n'
                    f'Состояние: {p["state"]}' + (f' • До голода: {duration // 60} ч {duration % 60} мин' if p['state'] == 'сыта' else '') +
                    ('\n🏖 Каникулы включены' if p['paused_at'] is not None else '') +
                    '\n' + ' • '.join(f'{label}: {p["stats"][k]}' for k, label in STATS.items()) +
                    f'\nСнаряжение: {gear}\nСвободных очков: {p["points"]}')
            await send(message, text, menu(local_tasks, p["level"]))
        elif action in ('tasks', 'archive'):
            tasks = call(uid, 'tasks', archive=action == 'archive')
            text = ('Архив' if action == 'archive' else 'Ваши задачи') + '\n'
            text += '\n'.join(f'#{t["id"]} {t["title"]}' + (' [просрочена]' if t['overdue'] else '') + (f' [этап #{t["parent"]}]' if t['parent'] else '') for t in tasks) or 'Пока пусто.'
            await send(message, text + '\n\nДобавить: /task Название | 2026-12-01\nВыполнить: /done 1 2\nБез срока: /task Название\nВсе команды: /help',
                       keyboard([[('Архив', 'archive'), ('Ворона', 'pet')]]))
        elif action == 'inventory':
            lines = [f'{game.cfg["items"][i]["name"]} × {count} ({i})' for i, count in p['inventory'].items() if count]
            rows = [[('Надеть: ' + game.cfg['items'][i]['name'], f'equip:{i}')] for i, count in p['inventory'].items() if count and game.cfg['items'][i]['slot'] != 'consumable']
            if p['level'] >= game.cfg['upgrades']['level']:
                rows += [[('Улучшить: ' + game.cfg['items'][i]['name'], f'upgrade:{i}')] for i, count in p['inventory'].items() if count and game.cfg['items'][i]['slot'] != 'consumable']
            rows += [[('Снять основной', 'unequip:main'), ('Снять аксессуар', 'unequip:accessory')]]
            lines += [f'Улучшение {game.cfg["items"][i]["name"]}: +{n} п. п.' for i, n in p['upgrades'].items()]
            lines += ['Улучшение с уровня 7: 5/10/15 материалов и 40/80/120 жетонов за +1/+2/+3.', 'Обмен материалов: /craft specialist или /craft guide']
            await send(message, f'Билеты: {p["tickets"]} • Материалы: {p["materials"]}\n' + ('\n'.join(lines) or 'Инвентарь пуст.'), keyboard(rows + [[('Ворона', 'pet')]]))
        elif action == 'shop':
            if p['level'] < game.cfg['levels']['shop']:
                await send(message, 'Магазин откроется на уровне 2.'); return
            rows, lines = [], ['Магазин • жетоны: ' + str(p['coins'])]
            for item, cfg in game.cfg['items'].items():
                lines.append(f'{cfg["name"]}: {cfg["price"]} жетонов; +{cfg["bonus"]} п. п., {STATS.get(cfg["stat"], "любая локация")}')
                rows.append([('Купить: ' + cfg['name'], f'buy:{item}')])
            await send(message, '\n'.join(lines), keyboard(rows))
        elif action == 'adventures':
            await send(message, 'Приключение питомца, не реальное учебное занятие. Выберите локацию. Сначала покажу условия.',
                       keyboard([[(loc['name'], f'preview:{i}:0')] for i, loc in game.cfg['locations'].items()]))
        elif action == 'gacha_info':
            cfg = game.cfg['gacha']
            remaining = max(1, cfg['pity'] - p['pity'])

            guarantee = (
                '✨ Следующая посылка — эпическая!'
                if remaining == 1
                else (
                    'До гарантированного эпического:\n'
                    f'не более {remaining} открытий.'
                )
            )

            await send(
                message,
                '🎁 Студенческая посылка\n\n'
                f'Билетов: {p["tickets"]}\n\n'
                + guarantee,
                keyboard([
                    [('Открыть · 1 билет', 'gacha_open')],
                    [
                        ('Что может выпасть', 'gacha_catalog'),
                        ('Обмен материалов', 'gacha_exchange'),
                    ],
                    [('Правила и шансы', 'gacha_rules')],
                ]),
            )

        elif action == 'gacha_catalog':
            rarities = {
                'common': 'Обычный',
                'rare': 'Редкий',
                'epic': 'Эпический',
            }
            slots = {
                'main': 'основной предмет',
                'accessory': 'аксессуар',
                'consumable': 'расходник',
            }
            directions = {
                'knowledge': 'в походах на знания',
                'endurance': 'в походах на выносливость',
                'agility': 'в походах на ловкость',
                'any': 'в любых походах',
            }

            lines = ['🎒 Что может выпасть']

            for item in game.cfg['items'].values():
                effect = (
                        f'+{item["bonus"]} п. п. к шансу успеха '
                        + directions[item['stat']]
                )

                if item['slot'] == 'consumable':
                    effect += ', на один поход'

                lines.append(
                    f'{item["name"]}\n'
                    f'{rarities[item["rarity"]]} · '
                    f'{slots[item["slot"]]}\n'
                    + effect
                )

            await send(
                message,
                '\n\n'.join(lines),
                keyboard([
                    [('Назад к посылке', 'gacha_info')],
                ]),
            )

        elif action == 'gacha_rules':
            cfg = game.cfg['gacha']

            await send(
                message,
                '📖 Правила посылок\n\n'
                'Шансы выпадения:\n'
                f'• Обычный — {cfg["common"]}%\n'
                f'• Редкий — {cfg["rare"]}%\n'
                f'• Эпический — {cfg["epic"]}%\n\n'
                'Предметы одной редкости равновероятны.\n\n'
                f'Если {cfg["pity"] - 1} открытий подряд '
                'прошли без эпического, следующее '
                'гарантированно эпическое. После его '
                'выпадения счётчик начинается заново.\n\n'
                'Повтор постоянного редкого предмета '
                'даёт 3 материала, эпического — 10. '
                'Расходники накапливаются.\n\n'
                'Билеты можно получить за недельные цели.',
                keyboard([
                    [('Назад к посылке', 'gacha_info')],
                ]),
            )

        elif action == 'gacha_exchange':
            cfg = game.cfg['gacha']
            rows = []

            for item_id, item in game.cfg['items'].items():
                if item['rarity'] not in ('rare', 'epic'):
                    continue

                if p['inventory'].get(item_id, 0):
                    continue

                cost = cfg[item['rarity'] + '_cost']

                rows.append([
                    (
                        f'{item["name"]} · {cost} материалов',
                        f'craft:{item_id}',
                    )
                ])

            text = (
                '🔧 Обмен материалов\n\n'
                f'У тебя материалов: {p["materials"]}\n\n'
            )

            text += (
                'Выбери предмет — получишь именно его.'
                if rows
                else (
                    'Все постоянные предметы уже собраны! '
                    'Материалы пригодятся для улучшений.'
                )
            )

            rows.append([
                ('Назад к посылке', 'gacha_info')
            ])

            await send(message, text, keyboard(rows))
        elif action == 'stats':
            await send(message, f'Свободных очков: {p["points"]}. За каждый уровень — одно очко.', keyboard([[(f'+1 {v}', f'train:{k}')] for k, v in STATS.items()]))
        elif action == 'goals':
            goals = call(uid, 'goals')
            text = 'Нужно выполнить две цели из трёх. Периоды — по Москве.\n'
            for kind, label in (('daily', 'Сегодня'), ('weekly', 'На неделе')):
                text += '\n' + label + '\n' + '\n'.join(('✅ ' if ok else '▫️ ') + k for k, ok in goals[kind].items()) + '\n'
            await send(message, text, keyboard([[('Дневная награда', 'claim:daily'), ('Недельная', 'claim:weekly')],
                                               [('Заменить 1', 'replace:0'), ('Заменить 2', 'replace:1'), ('Заменить 3', 'replace:2')]]))
        elif action == 'achievements':
            await send(message, '🏅 Достижения\n' + ('\n'.join(p['achievements']) or 'Первые достижения ещё впереди.'))
        elif action == 'focus_help':
            await send(message, 'Начать 40 минут фокуса по задаче: /focus НОМЕР\nПроверить: /focus_result\nСессия сохраняется после перезапуска; XP за таймер нет.')

    @router.message(F.text)
    async def message_handler(m: Message):
        if not m.from_user or m.from_user.is_bot or not permitted(m.from_user.id):
            return
        uid, text = m.from_user.id, m.text.strip()
        private = m.chat.type == 'private'
        command, _, arg = text.partition(' ')
        command = command.split('@')[0].lower()
        key = f'm:{m.chat.id}:{m.message_id}'
        try:
            if await handle_message(m, uid, command, arg, key, game=game, bot=bot, call=call, send=send, kb=keyboard, local_tasks=local_tasks):
                return
            if command in ('/games_on', '/games_off', '/group_invite'):
                if private:
                    await send(m, 'Эта команда для группы.'); return
                member = await bot.get_chat_member(m.chat.id, uid)
                if member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR):
                    raise GameError('Включать и выключать игры может администратор группы.')
                if command == '/group_invite':
                    code = game.group_code(m.chat.id, uid)
                    me = await bot.get_me()
                    await send(m, f'Приглашение от группы: https://t.me/{me.username}?start={code}\nВладелец кода закреплён за группой. Бонус после возвращения новичка в другой день и первой выполненной задачи.')
                    return
                game.enable_group(m.chat.id, command == '/games_on')
                await send(m, 'Игры включены. Ответьте на сообщение игрока командой /rps или /duel. Кооператив: /coop.' if command == '/games_on' else 'Игры выключены.')
                return
            if not private:
                if command in ('/rps', '/duel'):
                    if not m.reply_to_message or not m.reply_to_message.from_user or m.reply_to_message.from_user.is_bot:
                        raise GameError('Отправьте команду ответом на сообщение другого игрока.')
                    target = m.reply_to_message.from_user.id
                    if not permitted(target):
                        raise GameError('Этот игрок не входит в список участников теста.')
                    match = call(uid, 'challenge', key, chat=m.chat.id, target=target, kind='rps' if command == '/rps' else 'duel')
                    await send(m, f'Вызов #{match["id"]} игроку Telegram ID {target}. Принимает только приглашённый. Две минуты на ответ.',
                               keyboard([[('Принять', f'accept:{match["id"]}'), ('Отказаться', f'decline:{match["id"]}')]]))
                elif command in ('/top', '/top_week'):
                    kind = arg.strip() or 'rps'
                    stats = call(uid, 'ranking', chat=m.chat.id, kind=kind, weekly=command == '/top_week')
                    await send(m, 'Рейтинг группы • ' + kind + '\n' + ('\n'.join(f'{s["place"]}. {s["name"]}: {s["wins"]} побед, {s["losses"]} поражений, {s["draws"]} ничьих; {s["wins"] / s["games"]:.0%}' for s in stats) or 'Пока нет завершённых игр.'))
                elif command == '/coop':
                    await send(m, call(uid, 'coop_create', key, chat=m.chat.id, role=arg.strip() or 'knowledge'))
                elif command == '/join':
                    mid, role = arg.split()
                    await send(m, call(uid, 'coop_join', key, chat=m.chat.id, match_id=int(mid), role=role))
                elif command in ('/leave', '/coop_start', '/coop_result'):
                    action = {'/leave': 'coop_leave', '/coop_start': 'coop_start', '/coop_result': 'coop_result'}[command]
                    await send(m, call(uid, action, key, chat=m.chat.id, match_id=int(arg)))
                elif command in ('/help', '/start'):
                    await send(m, 'Личные задачи и инвентарь доступны в личном чате бота.\nГруппа: /games_on (администратор), /rps и /duel ответом на сообщение, /top rps, /top_week duel.\nКооператив с уровня 5: /coop, /join НОМЕР РОЛЬ, /leave НОМЕР, /coop_start НОМЕР, /coop_result НОМЕР.')
                # Never process personal commands, names or task text inside a group.
                return
            if command == '/start':
                try:
                    call(uid, 'profile')
                except GameError:
                    inviter = int(arg[2:]) if arg.startswith('r_') and arg[2:].isdigit() else None
                    group_invite = -int(arg[2:]) if arg.startswith('g_') and arg[2:].isdigit() else None
                    naming[uid] = {'inviter': inviter, 'group_invite': group_invite}
                    await send(m,
                        'Привет! 🐦 Здесь можно завести ворону и развивать её вместе со своими задачами.\n\n'
                        'Добавляй дела и дедлайны, получай опыт за выполнение в срок, повышай характеристики питомца. '
                        'По мере развития откроются магазин, приключения и посылки; с друзьями можно играть и объединяться в кланы.\n\n'
                        'Кормление бесплатное: ворона сыта 6 часов. После 14 суток голода она уснёт, сохранив прогресс. '
                        'Для перерыва есть каникулы.\n\n'
                        'Как назовём твою ворону? Отправь имя до 32 символов.')
                    return
                await screen(m, uid, 'pet')
            elif uid in naming and not text.startswith('/'):
                result = call(uid, 'create', key, name=text, **naming[uid])
                naming.pop(uid, None)
                await send(m, result)
                await screen(m, uid, 'pet')
            elif command == '/cancel':
                naming.pop(uid, None)
                await send(m, 'Ввод отменён. /start')
            elif command == '/help':
                await send(m, HELP if local_tasks else HELP.split('Задачи:')[0], menu(local_tasks))
            elif command in ('/pet', '/tasks', '/archive', '/shop', '/inventory', '/goals', '/adventures', '/gacha', '/stats', '/achievements'):
                await screen(m, uid, {'/gacha': 'gacha_info'}.get(command, command[1:]))
            elif command == '/task':
                title, sep, due = split_task_text(arg)
                await send(m, call(uid, 'task_add', key, title=title, deadline=due.strip() if sep else '-'))
            elif command == '/done':
                await send(m, call(uid, 'task_done', key, task_ids=[int(i) for i in arg.split()]))
            elif command in ('/restore', '/focus'):
                await send(m, call(uid, 'task_restore' if command == '/restore' else 'focus_start', key, task_id=int(arg)))
            elif command == '/deadline':
                tid, _, due = arg.partition(' ')
                await send(m, call(uid, 'task_deadline', key, task_id=int(tid), deadline=due.strip()))
            elif command == '/split':
                parts = [x.strip() for x in arg.split('|')]
                await send(m, call(uid, 'task_split', key, task_id=int(parts[0]), titles=parts[1:]))
            elif command in ('/feed', '/vacation', '/focus_result', '/result'):
                await send(m, call(uid, {'/result': 'adventure_result'}.get(command, command[1:]), key), menu(local_tasks))
            elif command == '/craft':
                await send(m, call(uid, 'craft', key, item=arg.strip()))
            elif command == '/invite':
                call(uid, 'profile')
                me = await bot.get_me()
                await send(m, f'Приглашение: https://t.me/{me.username}?start=r_{uid}\nБонусы действуют только для новых участников. До пяти награждаемых приглашений в неделю.')
            elif command == '/class':
                parts = [x.strip() for x in arg.split('|')]
                if len(parts) != 4:
                    raise GameError('Пример: /class 1 | 09:30 | 10:50 | Матанализ (1 = понедельник).')
                await send(m, call(uid, 'schedule_add', key, weekday=int(parts[0]), starts=parts[1], ends=parts[2], title=parts[3]))
            elif command == '/classes':
                rows = call(uid, 'schedules')
                await send(m, 'Занятия (Москва):\n' + ('\n'.join(f'#{r["id"]}: день {r["weekday"]}, {r["starts"]}–{r["ends"]}, {r["title"]}' for r in rows) or 'Пока нет.') + '\nУдалить: /class_remove НОМЕР; включить/выключить уведомления: /notify')
            elif command == '/class_remove':
                await send(m, call(uid, 'schedule_remove', key, schedule_id=int(arg)))
            elif command == '/notify':
                await send(m, call(uid, 'notify', key))
            elif command == '/id':
                await send(m, f'Ваш Telegram ID: {uid}')
            else:
                await send(m, 'Откройте /start или /help. Для добавления задачи: /task Название.')
        except GameError as exc:
            await send(m, str(exc))
        except (ValueError, TypeError):
            await send(m, 'Не удалось разобрать команду. Примеры: /help')
        except Exception as exc:
            log.error('Action failed: %s', type(exc).__name__)
            await send(m, 'Действие не завершено. Попробуйте ещё раз. Если ошибка повторяется, сообщите разработчику.')

    @router.callback_query(F.data)
    async def callback(q: CallbackQuery):
        if not permitted(q.from_user.id):
            await q.answer('Закрытый тест.', show_alert=True); return
        if not isinstance(q.message, Message):
            await q.answer('Откройте /start заново.', show_alert=True); return
        await q.answer()
        uid, m = q.from_user.id, q.message
        data = q.data.split(':')
        op, key = data[0], 'q:' + q.id
        try:
            if await handle_callback(q, uid, data, key, game=game, bot=bot, call=call, send=send, kb=keyboard, local_tasks=local_tasks):
                return
            group_ops = {'accept', 'decline', 'rps'}
            if m.chat.type != 'private':
                if op not in group_ops:
                    return
                mid = int(data[1])
                if op == 'rps':
                    result = call(uid, 'rps_choose', key, chat=m.chat.id, match_id=mid, choice=data[2])
                    await send(m, result)
                else:
                    action = 'match_accept' if op == 'accept' else 'match_decline'
                    result = call(uid, action, key, chat=m.chat.id, match_id=mid)
                    await send(m, result)
                    if op == 'accept' and result.startswith('Игра #'):
                        await send(m, f'Скрытый выбор в игре #{mid}. Кнопки доступны только её участникам.',
                                   keyboard([[('Камень', f'rps:{mid}:rock'), ('Ножницы', f'rps:{mid}:scissors'), ('Бумага', f'rps:{mid}:paper')]]))
                return
            if op in (
                    'pet', 'tasks', 'archive',
                    'inventory', 'shop', 'adventures',
                    'gacha_info', 'gacha_catalog',
                    'gacha_exchange', 'gacha_rules',
                    'goals', 'stats', 'achievements',
                    'focus_help',
            ):
                await screen(m, uid, op)
            elif op in ('feed', 'vacation', 'gacha_open'):
                await send(m, call(uid, 'gacha' if op == 'gacha_open' else op, key), menu(local_tasks))
            elif op in ('buy', 'equip', 'train'):
                await send(m, call(uid, op, key, **{('stat' if op == 'train' else 'item'): data[1]}))
            elif op == 'preview':
                p = call(uid, 'adventure_preview', location=data[1], memo=data[2] == '1')
                await send(m, f'{p["name"]}\nШанс: {p["chance"]}% • {p["minutes"]} мин.\nПамятка: {"да, спишется при старте" if p["memo"] else "нет"}\nНовый старт через 12 часов. Перед стартом можно изменить экипировку в инвентаре.',
                           keyboard([[('Начать', f'go:{data[1]}:{data[2]}:{p["chance"]}')],
                                     [('С памяткой' if data[2] == '0' else 'Без памятки', f'preview:{data[1]}:{1 - int(data[2])}')]]))
            elif op == 'go':
                await send(m, call(uid, 'adventure_start', key, location=data[1], memo=data[2] == '1', expected_chance=int(data[3])))
            elif op == 'claim':
                await send(m, call(uid, 'goal_claim', key, weekly=data[1] == 'weekly'))
            elif op == 'replace':
                await send(m, call(uid, 'goal_replace', key, index=int(data[1])))
        except GameError as exc:
            await send(m, str(exc))
        except (ValueError, IndexError):
            await send(m, 'Кнопка устарела. Откройте /pet.')
        except Exception as exc:
            log.error('Callback failed: %s', type(exc).__name__)
            await send(m, 'Действие не завершено. Попробуйте ещё раз.')

    @router.message(F.document)
    async def import_document(m: Message):
        if not m.from_user or m.chat.type != 'private' or not permitted(m.from_user.id):
            return
        if not (m.document.file_name or '').lower().endswith('.json') or (m.document.file_size or 0) > 1024 * 1024:
            await send(m, 'Для расписания нужен JSON-файл до 1 МБ. Пример — examples/schedule.json.')
            return
        try:
            buffer = io.BytesIO()
            await bot.download(m.document, destination=buffer)
            if buffer.tell() > 1024 * 1024:
                raise GameError('Файл превышает 1 МБ.')
            document = json.loads(buffer.getvalue().decode('utf-8-sig'))
            result = call(m.from_user.id, 'schedule_import', f'doc:{m.chat.id}:{m.message_id}', document=document)
            await send(m, result)
        except (ValueError, UnicodeError, GameError) as exc:
            await send(m, str(exc) if isinstance(exc, GameError) else 'Не удалось прочитать JSON расписания.')
        except TelegramAPIError:
            await send(m, 'Не удалось загрузить файл из Telegram. Попробуйте ещё раз.')

    @router.my_chat_member()
    async def membership(event: ChatMemberUpdated):
        if event.chat.type not in ('group', 'supergroup') or not permitted(event.from_user.id):
            return
        old, new = event.old_chat_member.status, event.new_chat_member.status
        if old in (ChatMemberStatus.LEFT, ChatMemberStatus.KICKED) and new in (ChatMemberStatus.MEMBER, ChatMemberStatus.ADMINISTRATOR):
            game.record_group_install(event.chat.id, event.from_user.id, event.date.timestamp())

    async def notification_loop():
        while True:
            try:
                with game.connect() as c:
                    game._close_clan_seasons(c, game.clock())
                for n in game.due_notifications():
                    if not permitted(n['owner']):
                        game.acknowledge_notification(n['token'])
                        continue
                    text = ('Началось занятие: ' + n['title']) if n['kind'] == 'start' else ('Закончилось занятие: ' + n['title'] + '\nЧто-нибудь задали? Добавьте через /task Название | срок.' if local_tasks else 'Закончилось занятие: ' + n['title'])
                    try:
                        markup = None
                        if n['kind'] == 'end':
                            markup = keyboard([[('Добавить задачу', f'class_add:{n["schedule_id"]}')]] if local_tasks else [])
                            markup.inline_keyboard.append([
                                InlineKeyboardButton(text='Ничего', callback_data='class_nothing'),
                                InlineKeyboardButton(text='Позже', callback_data=f'class_later:{n["schedule_id"]}')])
                        await bot.send_message(n['owner'], text, reply_markup=markup)
                    except TelegramForbiddenError:
                        game.acknowledge_notification(n['token'])
                        continue
                    except TelegramAPIError:
                        log.warning('Schedule notification delivery failed; will retry within its window')
                        continue
                    game.acknowledge_notification(n['token'])
            except Exception as exc:
                log.error('Notification loop: %s', type(exc).__name__)
            await asyncio.sleep(30)

    try:
        await bot.set_my_commands([BotCommand(command=k, description=v) for k, v in
                                   [('start', 'Создать ворону или открыть меню'), ('pet', 'Моя ворона'), ('tasks', 'Личные задачи'),
                                    ('result', 'Результат приключения'), ('goals', 'Дневные и недельные цели'), ('help', 'Команды и правила')]
                                  if local_tasks or k != 'tasks'])
        await bot.delete_webhook(drop_pending_updates=False)
        log.info('Crow pilot starting')
        # Serial updates keep this small SQLite pilot responsive and predictable.
        notifier = asyncio.create_task(notification_loop())
        try:
            await dp.start_polling(bot, allowed_updates=['message', 'callback_query', 'my_chat_member'], handle_as_tasks=False)
        finally:
            notifier.cancel()
            with suppress(asyncio.CancelledError):
                await notifier
    finally:
        await bot.session.close()


HELP = '''Дополнительно: /journal, /upgrade ID, /challenges, /focus_cancel\nКланы: /clans, /clan, /clan_create Название | Описание, /clan_join ID, /clan_leave\nСостав: /clan_team ID1 ID2 ID3; передача лидерства: /clan_transfer ID\nБитва в группе: /clan_battle ID_КЛАНА, /clan_accept ID, /clan_cancel ID\nСезоны: /clan_top, /season_archive\nРасписание: /class_edit ID | день | начало | конец | название, /import_schedule\nТестовая панель для админов: /test\nДедлайны: сегодня / завтра / через 2 дня / через месяц / 25.12.2026. Время — 23:59 МСК.\n\n🐦 Ворона: /pet, /feed, /vacation, /stats, /achievements
Игровой цикл: /shop, /inventory, /adventures, /result, /gacha, /craft ID
Цели: /goals (кнопки получения наград)
Личное приглашение: /invite\nРасписание: /class 1 | 09:30 | 10:50 | Матанализ\n/classes, /class_remove НОМЕР, /notify (по умолчанию выключены)
Ваш Telegram ID: /id
Группы: /games_on (администратор), /rps или /duel ответом на сообщение.
Рейтинг группы: /top rps, /top_week duel\nКод группы: /group_invite (администратор)
Кооператив: /coop, /join НОМЕР knowledge, /coop_start НОМЕР, /coop_result НОМЕР

Задачи:
/task Прочитать главу через 2 дня
/task Подготовить отчёт завтра
/task Задача без срока
/tasks — активные, /archive — выполненные
/done 1 2 3 — выполнить несколько задач
/restore 1 — восстановить без повторной награды
/deadline 1 2026-12-02 — изменить срок (или «-»)
/split 1 | Прочитать | Законспектировать — разделить бюджет между этапами
/focus 1 — 40 минут фокуса по задаче
/focus_result — проверить таймер; завершение задачи отдельно

Правила:
Сытость 6 часов, сон через 14 суток непрерывного голода; кормление бесплатное.
За задачу 20 XP и 10 жетонов, максимум 100 XP/50 жетонов за сутки.
Просроченное можно выполнить, но без награды. Повторы и перенос срока не возвращают награду.
День/неделя — по Москве. Фокус не выдаёт XP за ожидание.
Все игровые результаты и таймеры сохраняются после перезапуска.
'''
