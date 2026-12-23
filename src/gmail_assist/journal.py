"""Your journal: what really happened in a day, beside what was scheduled.

The dashboard's Journal panel writes it. An entry belongs to a day and is one of:
  - 'checkin':  how you're doing (mood 1-5), with or without words;
  - 'note':     anything you want to write;
  - 'purchase': an amount, where, a category; maybe the receipt email it's from;
  - 'event':    what came of something on the calendar, or something that
                happened and wasn't on it (no `planned`).

An event entry never touches the calendar, so it works for events that can't
be changed there (a locked OurFamilyWizard one). It keeps its own copy of what
was scheduled (`planned`), so it still makes sense if the calendar changes
later. Calendars are matched by that copy (event_ref), not by event id: two
copies of one event share an entry.

Any entry can have tags, to follow one thing over time (the page's timeline).
Tags are a way to file an entry, not part of what it says: changing only them
isn't an edit, and an event can be tagged without saying how it went.

To-dos you checked off are listed beside the entries, on the day they were
done. They stay to-dos (todos.py), with their own notes and tags: nothing of
them is copied here.

It's private: only this computer's store has it. It isn't sent to Google,
OurFamilyWizard or a model, and the chat doesn't see it. Editing an entry
keeps the earlier wording in its history, with when it was changed. Deleting
one really deletes it; Undo works until the server restarts.

Times are local wall-clock, like the calendar's: "2026-10-22T19:00".
"""
import re
import secrets
import threading
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from gmail_assist.store import JournalEntry, Message, Store

KINDS = ('checkin', 'note', 'purchase', 'event')
# 'denied': the other parent refused it. 'missed': it didn't happen, for any other reason.
OUTCOMES = ('happened', 'changed', 'missed', 'denied')
SOURCES = ('google', 'ofw', 'custody')
MAX_TEXT = 10_000
MAX_TITLE = 300
MAX_TAGS, MAX_TAG = 12, 30
MAX_CENTS = 100_000_000
MAX_UNDO = 100
RECEIPTS = 'From an organization/receipts'

_STAMP = re.compile(r'\d{4}-\d\d-\d\d(T\d\d:\d\d)?')
_MONEY = r'\$\s?(\d{1,3}(?:,\d{3})+\.\d\d|\d+\.\d\d)'
# The amount paid, in a receipt: the words first, else the only amount there is.
_PAID = re.compile(r'(?:(?<!sub)(?<!sub-)total|amount paid|amount charged|you paid|payment of|payment amount|\bpaid)'
                   r'[^$\d]{0,40}' + _MONEY, re.I)
_ANY = re.compile(_MONEY)


def _iso(dt: datetime | None) -> str | None:
    return dt.replace(tzinfo=timezone.utc).isoformat() if dt else None


def row(e: JournalEntry) -> dict[str, Any]:
    return {'id': e.id, 'day': e.day, 'at': e.at, 'kind': e.kind, 'ref': e.ref, 'text': e.text, 'tags': [], **e.data,
            'history': e.history, 'created_at': _iso(e.created_at), 'updated_at': _iso(e.updated_at)}


def event_ref(planned: dict[str, Any]) -> str:
    """What ties an entry to a calendar event (the page builds the same)."""
    return '|'.join((planned['source'], planned['start'], planned['end'], planned['title']))


def checked_day(value: Any) -> str:
    try:
        if len(value) != 10:
            raise ValueError
        return date.fromisoformat(value).isoformat()
    except (TypeError, ValueError):
        raise ValueError('day must be a date like 2026-10-22') from None


def _when(value: Any, what: str) -> str | None:
    if value in (None, ''):
        return None
    try:
        if not _STAMP.fullmatch(value):
            raise ValueError
        datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(f'{what} must look like 2026-10-22T19:00') from None
    return value


def _line(value: Any, what: str, limit: int) -> str:
    if value is not None and not isinstance(value, str):
        raise ValueError(f'{what} must be text')
    text = ' '.join((value or '').split())
    if len(text) > limit:
        raise ValueError(f'keep the {what} under {limit} characters')
    return text


def _cents(value: Any) -> int:
    """'$1,234.50' as 123450."""
    text = str(value if value is not None else '').strip().lstrip('$').replace(',', '').strip()
    if not re.fullmatch(r'\d+(\.\d{1,2})?|\.\d{1,2}', text):
        raise ValueError('the amount must be a number like 12.50')
    whole, _, part = text.partition('.')
    cents = int(whole or 0) * 100 + int(part.ljust(2, '0') or 0)
    if not 0 < cents <= MAX_CENTS:
        raise ValueError('that amount is out of range')
    return cents


def _tags(value: Any) -> list[str]:
    if not isinstance(value or [], list):
        raise ValueError('tags must be a list')
    clean = [' '.join(str(t).lower().lstrip('#').split())[:MAX_TAG] for t in value or []]
    return list(dict.fromkeys(t for t in clean if t))[:MAX_TAGS]


def _planned(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or value.get('source') not in SOURCES:
        raise ValueError('unknown calendar event')
    start, end = _when(value.get('start'), 'start'), _when(value.get('end'), 'end')
    # The title is kept exactly: it's part of what the calendar is matched by.
    title = value.get('title')
    if not start or not end or not isinstance(title, str) or not title or len(title) > 1000:
        raise ValueError('unknown calendar event')
    return {'source': value['source'], 'title': title, 'start': start, 'end': end,
            'location': _line(value.get('location'), 'location', 1000) or None}


def clean(kind: str, body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """An entry's (text, data) from the page's fields, checked."""
    tags = _tags(body.get('tags'))
    text, data = _fields(kind, body, tags)
    return text, data | {'tags': tags}


def _fields(kind: str, body: dict[str, Any], tags: list[str]) -> tuple[str, dict[str, Any]]:
    text = body.get('text') or ''
    if not isinstance(text, str):
        raise ValueError('text must be text')
    text = text.strip()
    if len(text) > MAX_TEXT:
        raise ValueError(f'keep it under {MAX_TEXT} characters')
    if kind == 'note':
        if not text:
            raise ValueError('write something')
        return text, {}
    if kind == 'checkin':
        mood = body.get('mood')
        if mood is not None and (isinstance(mood, bool) or mood not in (1, 2, 3, 4, 5)):
            raise ValueError('mood must be 1 to 5')
        if mood is None and not tags and not text:
            raise ValueError('pick a mood, or write something')
        return text, {'mood': mood}
    if kind == 'purchase':
        where = _line(body.get('title'), 'place', MAX_TITLE)
        if not where:
            raise ValueError('say where or what it was')
        return text, {'title': where, 'cents': _cents(body.get('amount')),
                      'category': _line(body.get('category'), 'category', MAX_TAG).lower() or None,
                      'message_id': _line(body.get('message_id'), 'email', 64) or None}
    planned = _planned(body.get('planned'))
    start, end = _when(body.get('start'), 'start'), _when(body.get('end'), 'end')
    if start and end and (len(start) != len(end) or end < start):
        raise ValueError('it must end after it starts')
    if planned is None:
        title = _line(body.get('title'), 'title', MAX_TITLE)
        if not title:
            raise ValueError('say what happened')
        return text, {'title': title, 'planned': None, 'outcome': None, 'start': start, 'end': end}
    outcome = body.get('outcome') or None
    if outcome is not None and outcome not in OUTCOMES:
        raise ValueError(f'outcome must be one of {", ".join(OUTCOMES)}')
    if outcome is None and not text and not tags:
        raise ValueError('say what happened, write a comment or add a tag')
    if outcome != 'changed':
        start = end = None     # it kept its times, or has none
    elif not start and not text:
        raise ValueError('say what changed')
    return text, {'title': planned['title'], 'planned': planned, 'outcome': outcome, 'start': start, 'end': end}


def paid(text: str) -> str | None:
    """The amount a receipt says was paid, if that's clear: '85.00'."""
    said = _PAID.findall(text)
    amounts = said[-1:] or list(dict.fromkeys(_ANY.findall(text)))
    return amounts[0].replace(',', '') if len(amounts) == 1 else None


def _sender_name(m: Message) -> str:
    name = re.sub(r'\s*<[^>]*>\s*$', '', m.sender or '').strip().strip('"')
    return name or m.sender_email or 'email'


class Journal:
    def __init__(self, store: Store, account: str):
        self.store, self.account = store, account
        self._undo: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._lock = threading.Lock()

    # -- reads ------------------------------------------------------------------

    def day(self, day: Any) -> dict[str, Any]:
        """A day's entries, and what else is known about it: to-dos checked
        off and receipts that aren't logged as purchases yet."""
        day = checked_day(day)
        first = datetime.combine(date.fromisoformat(day), datetime.min.time())
        since = first.astimezone(timezone.utc)
        until = (first + timedelta(days=1)).astimezone(timezone.utc)
        entries = self.store.journal(self.account, day, day)
        done = [t for t in self._done(since) if t['day'] == day]
        return {'day': day, 'entries': [row(e) for e in entries], 'done': done,
                'receipts': self._receipts(since, until), 'tags': self._all_tags()}

    def _done(self, since: datetime = datetime(1970, 1, 1, tzinfo=timezone.utc)) -> list[dict[str, Any]]:
        """To-dos done since then, shaped like entries of kind 'todo'."""
        out = []
        for t in self.store.todos(self.account, since):
            if t.status == 'done' and t.done_at:
                at = t.done_at.replace(tzinfo=timezone.utc).astimezone()
                out.append({'todo_id': t.id, 'kind': 'todo', 'day': at.date().isoformat(), 'at': f'{at:%H:%M}',
                            'title': t.title, 'text': t.notes or '', 'tags': t.tags or [], 'history': []})
        return out

    def _all_tags(self) -> list[str]:
        """Tags to offer: the journal's, most used first, then others on to-dos."""
        todos = self.store.todos(self.account, datetime(1970, 1, 1, tzinfo=timezone.utc))
        return list(dict.fromkeys([*self.store.journal_tags(self.account), *(g for t in todos for g in t.tags or [])]))

    def _receipts(self, since: datetime, until: datetime) -> list[dict[str, Any]]:
        found = self.store.search(self.account, None, 500, int(since.timestamp() * 1000), int(until.timestamp() * 1000))
        labels = self.store.latest_labels(self.account, [m.id for m, _ in found])
        logged = self.store.journal_receipts(self.account)
        return [{'message_id': m.id, 'title': _sender_name(m), 'subject': m.subject,
                 'at': datetime.fromtimestamp(m.internal_date / 1000).strftime('%H:%M'),
                 'amount': paid(m.body_text() or m.snippet or '')}
                for m, _ in found if labels.get(m.id) == RECEIPTS and m.id not in logged]

    def outcomes(self, first: str, last: str) -> list[dict[str, Any]]:
        """Entries about calendar events on the days [first, last), for the calendar to show."""
        until = (date.fromisoformat(last) - timedelta(days=1)).isoformat()
        return [row(e) for e in self.store.journal(self.account, first, until, kind='event') if e.ref]

    def find(self, first: str = '', last: str = '') -> dict[str, Any]:
        """Every entry and done to-do between two days (either may be open), newest day first."""
        first, last = checked_day(first) if first else None, checked_day(last) if last else None
        entries = [row(e) for e in self.store.journal(self.account, first, last)]
        entries += [t for t in self._done() if (not first or t['day'] >= first) and (not last or t['day'] <= last)]
        return {'entries': sorted(entries, key=lambda e: e['day'], reverse=True)}

    # -- changes ----------------------------------------------------------------

    def save(self, body: dict[str, Any]) -> dict[str, Any]:
        """A new entry, or with an `id` a change to one. A second entry about
        the same event on the same day changes the first."""
        at = body.get('at') or None
        if at is not None and not (isinstance(at, str) and re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', at)):
            raise ValueError('the time must look like 19:00')
        if body.get('id') is not None:
            old = self.store.get_journal(self.account, body['id'])
            if old is None:
                raise ValueError('no such journal entry')
            if old.kind == 'event':     # what was scheduled is not editable
                body = body | {'planned': old.data.get('planned')}
            text, data = clean(old.kind, body)
            return row(self.store.update_journal(self.account, old.id, {'at': at, 'text': text, 'data': data}))
        kind = body.get('kind')
        if kind not in KINDS:
            raise ValueError(f'kind must be one of {", ".join(KINDS)}')
        text, data = clean(kind, body)
        ref = event_ref(data['planned']) if data.get('planned') else None
        return row(self.store.add_journal(self.account, day=checked_day(body.get('day')), at=at, kind=kind, ref=ref,
                                          text=text, data=data))

    def tag(self, body: dict[str, Any]) -> dict[str, Any]:
        """Set only an entry's tags."""
        return row(self.store.tag_journal(self.account, body.get('id'), _tags(body.get('tags'))))

    def delete(self, body: dict[str, Any]) -> dict[str, Any]:
        values = self.store.delete_journal(self.account, body.get('id'))
        if values is None:
            raise ValueError('no such journal entry')
        token = secrets.token_urlsafe(9)
        with self._lock:
            self._undo[token] = values
            while len(self._undo) > MAX_UNDO:
                self._undo.popitem(last=False)
        return {'token': token}

    def undo(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            values = self._undo.pop(str(body.get('token') or ''), None)
        if values is None:
            raise ValueError('that can no longer be undone')
        return row(self.store.restore_journal(self.account, values))
