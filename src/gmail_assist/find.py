"""Finding things in your journal and bank transactions, by the same kind of
search as mail: every word, "a phrase", -not, this OR that, after: and before:.
Only for you on the page: nothing found here goes to a model.

Words match anywhere in what an entry or transaction says, its tags (#kids),
category, account and date (december 2026-12-21). A number matches an amount
exactly (12.50, or 12 for $12.00 to $12.99) or a number in the text."""
import re
from datetime import date, datetime
from typing import Any, Callable

from gmail_assist import bank, search
from gmail_assist.store import Store

LIMIT = 200
_NUMBER = re.compile(r'\$?(\d[\d,]*)(\.\d{1,2})?')
_DAY = re.compile(r'\d{4}[-/]\d\d?[-/]\d\d?')


def _test(value: str) -> Callable[[str, int | None], bool]:
    """Whether a word is in (the text, lower case; the amount in cents)."""
    word = ' '.join(value.lower().split())
    number = _NUMBER.fullmatch(word)
    if not number:
        return lambda text, cents: word in text
    whole, part = int(number[1].replace(',', '')) * 100, number[2]
    low = whole + (int(part[1:].ljust(2, '0')) if part else 0)
    high = low if part else low + 99
    alone = re.compile(rf'(?<![\d.,-]){re.escape(word.lstrip("$"))}(?![\d-]|[.,]\d)')
    return lambda text, cents: (cents is not None and low <= abs(cents) <= high) or bool(alone.search(text))


def parse(q: str) -> tuple[Callable[[str, str, int | None], bool], bool] | None:
    """A test of (day, text, cents); None if it asks for something only mail
    has (from:, subject:) or for nothing."""
    after = before = None
    groups: list[list[Callable]] = []
    never: list[Callable] = []
    join = False
    for minus, field, value in search.TERM.findall(q.strip()):
        if value == 'OR' and not minus and not field:
            join = bool(groups)
            continue
        if field in ('after', 'before') and not minus and _DAY.fullmatch(value):
            try:
                day = datetime.strptime(value.replace('/', '-'), '%Y-%m-%d').date().isoformat()
            except ValueError:
                continue
            after, before = (day, before) if field == 'after' else (after, day)
            continue
        bare = value.strip('"')
        if field and search.FIELDS.get(field.lower()):
            return None
        if field:
            bare = f'{field}:{bare}'
        if not re.search(r'\w', bare):
            continue
        test = _test(bare)
        if minus:
            never.append(test)
        elif join:
            groups[-1].append(test)
        else:
            groups.append([test])
        join = False
    if not groups and not after and not before:
        return None

    def matches(day: str, text: str, cents: int | None) -> bool:
        return ((not after or day >= after) and (not before or day < before)
                and all(any(t(text, cents) for t in g) for g in groups) and not any(t(text, cents) for t in never))
    return matches


def _text(day: str, *parts: Any) -> str:
    said = f'{date.fromisoformat(day):%A %B} {int(day[8:])}, {day[:4]}\n{day}'
    return '\n'.join(str(p) for p in (*parts, said) if p).lower()


def _entry_text(e: dict[str, Any]) -> str:
    o, tx = e.get('ofw_entry') or {}, e.get('tx') or {}
    return _text(e['day'], e.get('title'), e['text'], *(f'#{t}' for t in e['tags']), e.get('category'),
                 {'missed': "didn't happen"}.get(e.get('outcome'), e.get('outcome')), (e.get('planned') or {}).get('location'),
                 o.get('text'), o.get('place'), o.get('address'), tx.get('description'), tx.get('account'),
                 *(m.get('subject') for m in [*(e.get('emails') or []), *(e.get('ofw') or [])]),
                 *(f.get('name') for f in e.get('files') or []))


def find(store: Store, account: str, entries: list[dict[str, Any]], q: str) -> dict[str, Any]:
    """Of the journal's `entries` and all transactions, those that match, newest first."""
    matches = parse(q)
    if matches is None:
        return {'journal': [], 'journal_total': 0, 'bank': [], 'bank_total': 0, 'spent': 0}
    said = [e for e in entries if matches(e['day'], _entry_text(e), e.get('cents'))]
    rows, _ = bank.matched(store, account, '2000-01-01', '2100-01-01')
    money = [t for t in rows if matches(t['day'], _text(t['day'], t['title'], t['description'], t['account'], t['category'],
                                                        t['pending'] and 'pending'), t['cents'])]
    said.sort(key=lambda e: (e['day'], e.get('at') or ''), reverse=True)
    money.sort(key=lambda t: t['day'], reverse=True)
    return {'journal': said[:LIMIT], 'journal_total': len(said), 'bank': money[:LIMIT], 'bank_total': len(money),
            'spent': -sum(t['cents'] for t in money if t['cents'] < 0 and not t['transfer'] and t['currency'] == 'USD')}
