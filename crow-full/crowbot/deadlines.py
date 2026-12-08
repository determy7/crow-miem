"""Deterministic Russian deadlines. No external API or language model."""
import calendar
import re
from datetime import datetime, timedelta

UNITS = r'(день|дня|дней|неделю|недели|недель|месяц|месяца|месяцев)'
NUMBER = r'(?:\d+|один|одну|два|две|три|четыре|пять|шесть|семь|восемь|девять|десять)'
RELATIVE = rf'через\s+(?:({NUMBER})\s+)?{UNITS}'
SUFFIX = rf'(?:сегодня|завтра|послезавтра|{RELATIVE}|\d{{4}}-\d{{2}}-\d{{2}}|\d{{1,2}}\.\d{{1,2}}(?:\.\d{{4}})?)'
WORDS = {'один': 1, 'одну': 1, 'два': 2, 'две': 2, 'три': 3, 'четыре': 4, 'пять': 5,
         'шесть': 6, 'семь': 7, 'восемь': 8, 'девять': 9, 'десять': 10}


def split_task_text(text):
    text = text.strip()
    if '|' in text:
        return text.partition('|')
    match = re.fullmatch(rf'(.+?)\s+({SUFFIX})', text, flags=re.IGNORECASE)
    return (match.group(1).strip(), '|', match.group(2).strip()) if match else (text, '', '-')


def parse_deadline(value, now, tz):
    text = ' '.join((value or '').lower().replace('ё', 'е').split())
    if text in ('', '-', 'без срока', 'без дедлайна'):
        return None, False
    today = datetime.fromtimestamp(now, tz).date()
    offsets = {'сегодня': 0, 'завтра': 1, 'послезавтра': 2}
    if text in offsets:
        target = today + timedelta(days=offsets[text])
    else:
        match = re.fullmatch(RELATIVE, text)
        if match:
            number = match.group(1) or '1'
            count = WORDS[number] if number in WORDS else int(number)
            unit = match.group(2)
            if unit.startswith('месяц'):
                if count > 1200:
                    raise ValueError('Слишком далёкий срок.')
                year, month_zero = divmod(today.year * 12 + today.month - 1 + count, 12)
                month = month_zero + 1
                target = today.replace(year=year, month=month, day=min(today.day, calendar.monthrange(year, month)[1]))
            else:
                days = count * (7 if unit.startswith('недел') else 1)
                if days > 36600:
                    raise ValueError('Слишком далёкий срок.')
                target = today + timedelta(days=days)
        else:
            date_text = re.sub(r'\s+\d{1,2}:\d{2}$', '', text)
            if re.fullmatch(r'\d{1,2}\.\d{1,2}', date_text):
                date_text += '.' + str(today.year)
            target = None
            for fmt in ('%Y-%m-%d', '%d.%m.%Y'):
                try:
                    target = datetime.strptime(date_text, fmt).date()
                    break
                except ValueError:
                    continue
            if target is None:
                raise ValueError('Не удалось распознать срок.')
    return datetime(target.year, target.month, target.day, 23, 59, 59, tzinfo=tz).timestamp(), False
