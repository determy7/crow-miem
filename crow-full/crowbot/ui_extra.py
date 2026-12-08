"""Extended Telegram screens. Network access stays in the Telegram adapter."""
import io
import json
from datetime import datetime
from aiogram.types import BufferedInputFile
from .admin import ADMIN_HELP
from .deadlines import split_task_text
from .errors import GameError


def format_clan(clan):
    return (f'Клан #{clan["id"]}: {clan["name"]}\n{clan["description"]}\n'
            f'Название: {"одобрено" if clan["approved"] else "на проверке"}\nЛидер: {clan["leader"]}\nУчастники:\n' +
            '\n'.join(f'{x["name"]} • ID {x["uid"]}' for x in clan['members']) +
            '\nСостав на битву: ' + (', '.join(map(str, clan['team'])) or 'не выбран') +
            '\nТитулы: ' + (', '.join(clan['titles']) or 'пока нет'))


async def show_tasks(m, uid, game, send, kb, archive=False, page=0):
    tasks = game.act(uid, 'tasks', archive=archive)
    pages = max(1, (len(tasks) + 7) // 8)
    page = max(0, min(page, pages - 1))
    await send(m, ('Архив' if archive else 'Ваши задачи') + f' • {page+1}/{pages}', kb([
        [('Добавить', 'newtask'), ('Активные' if archive else 'Архив', 'tasks' if archive else 'archive')]]))
    for t in tasks[page*8:page*8+8]:
        due = '\nБез срока.'
        if t['deadline'] is not None:
            timestamp = t['deadline'] - 1 if t['date_only'] else t['deadline']
            due = '\nСрок: ' + datetime.fromtimestamp(timestamp, game.tz).strftime('%d.%m.%Y %H:%M МСК')
        text = f'#{t["number"]} {t["title"]}' + due
        if t['overdue']:
            text += '\nПросрочена: завершить можно, награды нет.'
        if t['parent']:
            text += f'\nЭтап задачи #{t["parent_number"]}'
        if t['children']:
            text += '\nЭтапы: ' + ', '.join(
                map(str, t['children_numbers'])
            )
        await send(m, text, kb([[('Восстановить' if archive else 'Выполнено', f'{"undo" if archive else "do"}:{t["id"]}')]]))
    if not tasks:
        await send(m, 'Пока пусто. Добавьте первую задачу кнопкой выше.')
    if pages > 1:
        await send(m, 'Страницы', kb([[('Назад', f'task_page:{int(archive)}:{max(0,page-1)}'), ('Далее', f'task_page:{int(archive)}:{min(pages-1,page+1)}')]]))


async def handle_message(m, uid, command, arg, key, *, game, bot, call, send, kb, local_tasks):
    private = m.chat.type == 'private'
    if private and command in ('/start', '/cancel'):
        game.save_draft(uid, None)
        return False
    if private:
        draft = game.load_draft(uid)
        if draft and not command.startswith('/'):
            if draft['kind'] == 'task':
                if not local_tasks:
                    raise GameError('Локальные задачи отключены.')
                title, sep, due = split_task_text(m.text)
                result = call(uid, 'task_add', key, title=title, deadline=due.strip() if sep else '-')
            elif draft['kind'] == 'test_amount':
                game.require_admin(uid)
                if not m.text.strip().isdigit():
                    raise GameError('Отправьте целое положительное число или /cancel.')
                result = game.admin_action(uid, draft['action'], key, value=int(m.text.strip()))
            else:
                raise GameError('Неизвестный ввод. /cancel')
            game.save_draft(uid, None)
            await send(m, result)
            return True
    if not private:
        if command in ('/clan_battle', '/clan_accept', '/clan_cancel'):
            if command == '/clan_battle':
                result = call(uid, 'clan_battle', key, chat=m.chat.id, target_clan=int(arg))
                await send(m, result['text'])
            else:
                mid = int(arg)
                action = 'clan_accept' if command == '/clan_accept' else 'clan_cancel'
                result = call(uid, action, key, chat=m.chat.id, match_id=mid)
                markup = kb([[('Участвую', f'clan_consent:{mid}'), ('Отказаться', f'clan_cancel:{mid}')]]) if command == '/clan_accept' else None
                await send(m, result, markup)
            return True
        if command == '/clan_top':
            with game.connect() as c:
                game._group(c, m.chat.id)
            rows = call(uid, 'clan_top')
            await send(m, 'Кланы • текущая неделя\n' + ('\n'.join(f'{s["place"]}. {s["name"]}: {s["points"]} очков' for s in rows) or 'Битв пока нет.'))
            return True
        return False
    if command == '/test' or command.startswith('/test_'):
        game.require_admin(uid)
        op = command.removeprefix('/test_')
        if command == '/test':
            await send(m, ADMIN_HELP, kb([[('Голод', 'test_run:hungry'), ('Сон', 'test_run:sleep'), ('Сытость', 'test_run:fed')],
                [('Опыт', 'test_amount:xp'), ('Жетоны', 'test_amount:coins')], [('Билеты', 'test_amount:tickets'), ('Материалы', 'test_amount:materials')],
                [('Завершить поход', 'test_finish:adventure'), ('Завершить фокус', 'test_finish:focus')],
                [('Гарантия гачи', 'test_run:pity'), ('Сброс интервалов', 'test_run:cooldowns')]]))
        elif op in ('delete', 'reset'):
            await send(m, 'Подтвердите удаление своей вороны.' + (' Полный сброс удалит также ваши задачи, ресурсы и расписание.' if op == 'reset' else ' Задачи и журнал сохранятся.'),
                       kb([[('Подтвердить', f'test_confirm:{op}'), ('Отмена', 'pet')]]))
        elif op in ('delete_confirm', 'reset_confirm'):
            await send(m, game.admin_action(uid, op.removesuffix('_confirm'), key))
        elif op in ('xp', 'coins', 'tickets', 'materials', 'points', 'level'):
            if not arg.strip():
                game.save_draft(uid, {'kind': 'test_amount', 'action': op})
                label = {'xp': 'опыта', 'coins': 'жетонов', 'tickets': 'билетов', 'materials': 'материалов', 'points': 'свободных очков', 'level': 'уровней'}[op]
                await send(m, f'Сколько {label}? Отправьте число. /cancel — отмена.')
            else:
                await send(m, game.admin_action(uid, op, key, value=int(arg)))
        elif op == 'item':
            parts = arg.split()
            if not parts:
                await send(m, 'Пример: /test_item memo 3\nID: ' + ', '.join(game.cfg['items']))
            else:
                if len(parts) > 2:
                    raise GameError('Пример: /test_item memo 3')
                await send(m, game.admin_action(uid, op, key, item=parts[0], value=int(parts[1]) if len(parts) == 2 else 1))
        elif op in ('finish', 'ready'):
            if not arg.strip():
                await send(m, 'Укажите тип: /test_finish adventure (или focus / coop); /test_ready day (или week).')
            else:
                await send(m, game.admin_action(uid, op, key, item=arg.strip()))
        elif op == 'retention':
            await send(m, json.dumps(game.retention_report(uid), ensure_ascii=False, indent=2))
        elif op == 'export':
            content = game.export_events(uid)
            if len(content) > 45 * 1024 * 1024:
                raise GameError('Экспорт превышает 45 МБ; используйте локальную копию базы.')
            await m.answer_document(BufferedInputFile(content, filename='crow_events.csv'))
        elif op in ('users', 'stats'):
            result = game.admin_action(uid, op, key)
            text = '\n'.join(f'{r["id"]} — {r["name"]}' for r in result) if op == 'users' else json.dumps(result, ensure_ascii=False, indent=2)
            await send(m, text or 'Пока нет пользователей.')
        else:
            await send(m, game.admin_action(uid, op, key))
        return True
    if command in ('/clan_pending', '/clan_approve', '/clan_hide', '/season_draft'):
        game.require_admin(uid)
        if command == '/clan_pending':
            rows = game.admin_action(uid, 'clan_pending', key)
            await send(m, '\n'.join(f'#{r["id"]} {r["name"]}: {r["description"]}' for r in rows) or 'Названий на проверке нет.')
        elif command in ('/clan_approve', '/clan_hide'):
            await send(m, game.moderate_clan(uid, int(arg), command == '/clan_approve'))
        else:
            draft = game.season_draft(uid)
            await send(m, draft['text'] + '\n\nПроверьте текст. Кнопка отправит его в канал из CHANNEL_ID; имена участников в публикацию не входят.',
                       kb([[('Опубликовать', f'season_publish:{int(draft["period"])}')]]))
        return True
    if command == '/clan_create':
        name, _, description = arg.partition('|')
        await send(m, call(uid, 'clan_create', key, name=name, description=description))
    elif command == '/clan':
        await send(m, format_clan(call(uid, 'clan_status')))
    elif command == '/clans':
        rows = call(uid, 'clan_list')
        await send(m, 'Кланы\n' + ('\n'.join(f'#{r["id"]} {r["name"]} ({r["members"]}/{game.cfg["clans"]["max_members"]}): {r["description"]}' for r in rows) or 'Одобренных кланов пока нет.') + '\nСоздать: /clan_create Название | Описание; вступить: /clan_join НОМЕР')
    elif command == '/clan_join':
        await send(m, call(uid, 'clan_join', key, clan_id=int(arg)))
    elif command == '/clan_leave':
        await send(m, 'Подтвердите выход из клана. После смены клана битвы закрыты на 48 часов.', kb([[('Выйти', 'clan_leave_confirm'), ('Отмена', 'pet')]]))
    elif command == '/clan_transfer':
        await send(m, call(uid, 'clan_transfer', key, target=int(arg)))
    elif command == '/clan_team':
        await send(m, call(uid, 'clan_team', key, members=[int(x) for x in arg.split()]))
    elif command == '/clan_top':
        rows = call(uid, 'clan_top')
        await send(m, '\n'.join(f'{r["place"]}. {r["name"]}: {r["points"]} очков, {r["duels"]} дуэлей' for r in rows) or 'Битв пока нет.')
    elif command == '/season_archive':
        rows = call(uid, 'season_archive')
        await send(m, '\n\n'.join(r['draft'] for r in rows) or 'Завершённых сезонов ещё нет.')
    elif command in ('/challenges', '/challenge_claim'):
        result = call(uid, 'challenges' if command == '/challenges' else 'challenge_claim', key)
        await send(m, result, kb([[('Проверить этап', 'challenge_claim')]]))
    elif command == '/upgrade':
        await send(m, call(uid, 'upgrade', key, item=arg.strip()))
    elif command == '/unequip':
        await send(m, call(uid, 'unequip', key, slot=arg.strip()))
    elif command == '/journal':
        rows = call(uid, 'journal')
        await send(m, '\n'.join(datetime.fromtimestamp(r['at'], game.tz).strftime('%d.%m %H:%M') + f' • {r["source"]}: {r["xp"]} XP, {r["coins"]} жетонов, {r["tickets"]} билетов' for r in rows) or 'Журнал пуст.')
    elif command == '/rename_task':
        tid, _, title = arg.partition(' ')
        await send(m, call(uid, 'task_rename', key, task_id=int(tid), title=title))
    elif command == '/focus_cancel':
        await send(m, call(uid, 'focus_cancel', key))
    elif command == '/class_edit':
        parts = [x.strip() for x in arg.split('|')]
        if len(parts) != 5:
            raise GameError('/class_edit ID | день 1–7 | начало ЧЧ:ММ | конец ЧЧ:ММ | название')
        await send(m, call(uid, 'schedule_edit', key, schedule_id=int(parts[0]), weekday=int(parts[1]), starts=parts[2], ends=parts[3], title=parts[4]))
    elif command == '/import_schedule':
        await send(m, 'Пришлите JSON-файл расписания до 1 МБ. Структура — examples/schedule.json в архиве. Часовой пояс — Europe/Moscow.')
    else:
        return False
    return True


async def handle_callback(q, uid, data, key, *, game, bot, call, send, kb, local_tasks):
    m, op = q.message, data[0]
    if op in ('clan_consent', 'clan_cancel'):
        if m.chat.type == 'private':
            raise GameError('Подтверждение клановой битвы выполняется в её группе.')
        await send(m, call(uid, op, key, chat=m.chat.id, match_id=int(data[1])))
        return True
    if m.chat.type != 'private':
        return False
    if op.startswith('test_'):
        game.require_admin(uid)
        if op == 'test_amount':
            if data[1] not in ('xp', 'coins', 'tickets', 'materials', 'points', 'level'):
                raise GameError('Неизвестный ресурс.')
            game.save_draft(uid, {'kind': 'test_amount', 'action': data[1]})
            await send(m, 'Отправьте количество числом. /cancel — отмена.')
        else:
            action = data[1] if op in ('test_run', 'test_confirm') else 'finish'
            if op == 'test_confirm' and action not in ('delete', 'reset'):
                raise GameError('Неизвестное подтверждение.')
            await send(m, game.admin_action(uid, action, key, item=data[1] if op == 'test_finish' else None))
        return True
    if op == 'season_publish':
        game.require_admin(uid)
        import os
        target = os.getenv('CHANNEL_ID', '').strip()
        if not target:
            raise GameError('Канал пока не настроен: заполните CHANNEL_ID и дайте боту право публиковать. Черновик уже доступен.')
        text = game.reserve_publication(uid, float(data[1]))
        try:
            await bot.send_message(int(target) if target.lstrip('-').isdigit() else target, text)
        except Exception:
            raise GameError('Отправка не подтверждена. Проверьте канал вручную; повтор заблокирован, чтобы избежать дубля.') from None
        game.publication_sent(float(data[1]))
        await send(m, 'Итоги отправлены в настроенный канал.')
        return True
    if op == 'newtask':
        if not local_tasks:
            raise GameError('Локальные задачи отключены.')
        call(uid, 'profile')
        game.save_draft(uid, {'kind': 'task'})
        await send(m, 'Напишите задачу: «Сдать отчёт через 2 дня» или «Проект | 25.12.2026». Можно без срока. Дедлайн — 23:59 МСК. /cancel — отмена.')
    elif op == 'task_page':
        if not local_tasks:
            raise GameError('Локальные задачи отключены.')
        await show_tasks(m, uid, game, send, kb, archive=data[1] == '1', page=int(data[2]))
    elif op in ('do', 'undo'):
        args = {'task_ids': [int(data[1])]} if op == 'do' else {'task_id': int(data[1])}
        await send(m, call(uid, 'task_done' if op == 'do' else 'task_restore', key, **args))
    elif op in ('upgrade', 'craft', 'unequip'):
        await send(m, call(uid, op, key, **{('slot' if op == 'unequip' else 'item'): data[1]}))
    elif op == 'challenge_claim':
        await send(m, call(uid, 'challenge_claim', key))
    elif op == 'clan_leave_confirm':
        await send(m, call(uid, 'clan_leave', key))
    elif op == 'class_add':
        if not local_tasks:
            raise GameError('Локальные задачи отключены.')
        with game.connect() as c:
            row = c.execute('SELECT title FROM schedules WHERE id=? AND owner=?', (int(data[1]), uid)).fetchone()
        if not row:
            raise GameError('Занятие не найдено.')
        game.save_draft(uid, {'kind': 'task'})
        await send(m, f'Что задали по занятию «{row[0]}»? Напишите название и срок, например: «Решить задачи через неделю».')
    elif op == 'class_later':
        await send(m, call(uid, 'schedule_later', key, schedule_id=int(data[1])))
    elif op == 'class_nothing':
        await send(m, 'Хорошо, ничего не добавляем.')
    elif op == 'extra':
        await send(m, 'Дополнительно', kb([[('Журнал', 'extra_journal'), ('Кланы', 'extra_clans')], [('Испытания с уровня 10', 'extra_challenges')], [('Расписание', 'extra_schedule')]]))
    elif op in ('extra_journal', 'extra_clans', 'extra_challenges'):
        command = {'extra_journal':'/journal', 'extra_clans':'/clans', 'extra_challenges':'/challenges'}[op]
        await handle_message(m, uid, command, '', key, game=game, bot=bot, call=call, send=send, kb=kb, local_tasks=local_tasks)
    elif op == 'extra_schedule':
        await send(m, 'Повторяющееся занятие: /class 1 | 09:30 | 10:50 | Матанализ\nСписок: /classes\nПеренос: /class_edit ID | день | начало | конец | название\nИмпорт: /import_schedule\nУведомления: /notify (по умолчанию выключены)')
    else:
        return False
    return True
