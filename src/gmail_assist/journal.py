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

What you write in OurFamilyWizard's own journal is copied in as entries too
(ofw_journal.py); OFW's words stay as they are, and yours go beside them.

Any entry can have tags, to follow one thing over time (the page's timeline).
Tags are a way to file an entry, not part of what it says: changing only them
isn't an edit, and an event can be tagged without saying how it went.

To-dos you checked off are listed beside the entries, on the day they were
done. They stay to-dos (todos.py), with their own notes and tags: nothing of
them is copied here. One can be converted into an entry (a purchase, say),
which then stands in for it: the to-do itself is kept, checked off, and is
listed again if that entry is deleted.

Entries can have emails (a link, with a copy of the subject and sender),
OurFamilyWizard messages (the same; see ofw_messages.py) and files. A file is uploaded first and belongs to nothing until an entry that
names it is saved; it's kept beside the store, in journal_files/. One no entry
has any more (removed, its entry deleted, or never saved) is deleted when the
server next starts, so until then Undo can bring it back.

It's private: only this computer has it. It isn't sent to Google,
OurFamilyWizard or Claude, and the chat doesn't see it. The local model reads a
new entry without tags to suggest some (autotag), and sorts purchases into
categories. Editing an entry
keeps the earlier wording in its history, with when it was changed. Deleting
one really deletes it; Undo works until the server restarts.

Times are local wall-clock, like the calendar's: "2026-10-22T19:00".
"""
import hashlib
import logging
import mimetypes
import os
import re
import secrets
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO

from gmail_assist import bank, ofw_journal, ofw_messages
from gmail_assist.store import JournalEntry, JournalFile, Message, Store

log = logging.getLogger(__name__)

# The page offers these too, before you have tags of your own.
COMMON_TAGS = ('kids', 'work', 'friends', 'exercise', 'chores', 'rest', 'outside')
RECEIPT_DAYS = 3        # between a receipt and the bank's record of it
PICK_DAYS = 45
ASK_WAIT_S = 4
KINDS = ('checkin', 'note', 'purchase', 'event')
# 'denied': the other parent refused it. 'missed': it didn't happen, for any other reason.
OUTCOMES = ('happened', 'changed', 'missed', 'denied')
SOURCES = ('google', 'ofw', 'custody')
MAX_TEXT = 10_000
MAX_TITLE = 300
MAX_TAGS, MAX_TAG = 12, 30
MAX_CENTS = 100_000_000
MAX_UNDO = 100
MAX_FILE = 25 * 1024 * 1024
MAX_ATTACHED = 20      # files, and emails, on one entry
# Shown in the browser; anything else is only ever downloaded, since a page or
# an SVG opened from here could run as the dashboard.
INLINE = ('image/png', 'image/jpeg', 'image/gif', 'image/webp', 'application/pdf', 'text/plain')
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
    return {'id': e.id, 'day': e.day, 'at': e.at, 'kind': e.kind, 'ref': e.ref, 'text': e.text, 'tags': [],
            'emails': [], 'files': [], 'ofw': [], **e.data,
            'history': e.history, 'created_at': _iso(e.created_at), 'updated_at': _iso(e.updated_at)}


def tag_rules(text: str) -> dict[str, list[str]]:
    """The tag_words setting: 'kids: Alex, Sam' on each line. Raises ValueError."""
    rules: dict[str, list[str]] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        name, colon, words = line.partition(':')
        tag, found = _tags([name]), [' '.join(w.split()) for w in words.split(',') if w.strip()]
        if not colon or not tag or not found:
            raise ValueError('each line must look like "kids: Alex, Sam"')
        rules.setdefault(tag[0], []).extend(found)
    return rules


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


def clean(kind: str, body: dict[str, Any], attached: bool = False) -> tuple[str, dict[str, Any]]:
    """An entry's (text, data) from the page's fields, checked. With
    something `attached`, it needn't say anything."""
    tags = _tags(body.get('tags'))
    text, data = _fields(kind, body, bool(tags) or attached, attached)
    return text, data | {'tags': tags}


def _fields(kind: str, body: dict[str, Any], filed: bool, attached: bool) -> tuple[str, dict[str, Any]]:
    text = body.get('text') or ''
    if not isinstance(text, str):
        raise ValueError('text must be text')
    text = text.strip()
    if len(text) > MAX_TEXT:
        raise ValueError(f'keep it under {MAX_TEXT} characters')
    if kind == 'note':
        if not text and not attached:
            raise ValueError('write something')
        return text, {}
    if kind == 'checkin':
        mood = body.get('mood')
        if mood is not None and (isinstance(mood, bool) or mood not in (1, 2, 3, 4, 5)):
            raise ValueError('mood must be 1 to 5')
        if mood is None and not filed and not text:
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
    if outcome is None and not text and not filed:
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
        self._paid: dict[str, str | None] = {}      # what each receipt email says was paid
        self._pool = ThreadPoolExecutor(2, 'category')
        self.files = store.path.parent / 'journal_files'
        self._drop_unused_files()

    # -- reads ------------------------------------------------------------------

    def day(self, day: Any) -> dict[str, Any]:
        """A day's entries, and what else is known about it: to-dos checked
        off and receipts that aren't logged as purchases yet."""
        day = checked_day(day)
        first = datetime.combine(date.fromisoformat(day), datetime.min.time())
        since = first.astimezone(timezone.utc)
        entries = self.store.journal(self.account, day, day)
        receipts, transactions = self._money(day)
        done = [t for t in self._done(since) if t['day'] == day]
        return {'day': day, 'entries': [row(e) for e in entries], 'done': done,
                'receipts': receipts, 'bank': transactions, 'tags': self._all_tags()}

    def _done(self, since: datetime = datetime(1970, 1, 1, tzinfo=timezone.utc)) -> list[dict[str, Any]]:
        """To-dos done since then and not converted, shaped like entries of kind 'todo'."""
        out, converted = [], self._converted()
        for t in self.store.todos(self.account, since):
            if t.status == 'done' and t.done_at and (t.id, _iso(t.created_at)) not in converted:
                at = t.done_at.replace(tzinfo=timezone.utc).astimezone()
                out.append({'todo_id': t.id, 'kind': 'todo', 'day': at.date().isoformat(), 'at': f'{at:%H:%M}',
                            'title': t.title, 'text': t.notes or '', 'tags': t.tags or [], 'history': [],
                            'emails': [self._email(i) for i in t.message_ids or []
                                       if self.store.get_message(self.account, i)]})
        return out

    def _all_tags(self) -> list[str]:
        """Tags to offer: the journal's, most used first, then others on to-dos."""
        todos = self.store.todos(self.account, datetime(1970, 1, 1, tzinfo=timezone.utc))
        return list(dict.fromkeys([*self.store.journal_tags(self.account), *(g for t in todos for g in t.tags or [])]))

    def _receipts(self, first: str, last: str) -> list[dict[str, Any]]:
        """Receipt emails of the days first to last that aren't logged yet."""
        a, b = (datetime.combine(date.fromisoformat(d), datetime.min.time()) for d in (first, bank.add_days(last, 1)))
        found = self.store.search(self.account, None, 2000, int(a.timestamp() * 1000), int(b.timestamp() * 1000))
        labels = self.store.latest_labels(self.account, [m.id for m, _ in found])
        logged = self.store.journal_receipts(self.account)
        out = []
        for m, _ in found:
            if labels.get(m.id) == RECEIPTS and m.id not in logged:
                if m.id not in self._paid:
                    self._paid[m.id] = paid(m.body_text() or m.snippet or '')
                at = datetime.fromtimestamp(m.internal_date / 1000)
                out.append({'message_id': m.id, 'title': _sender_name(m), 'subject': m.subject, 'amount': self._paid[m.id],
                            'day': at.date().isoformat(), 'at': f'{at:%H:%M}'})
        return out

    def _money(self, day: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """The day's receipts and bank transactions, each with the other's if
        they match: the same amount, a few days apart at most. A receipt whose
        transaction is on this day too is only on that."""
        near, _ = bank.matched(self.store, self.account, bank.add_days(day, -RECEIPT_DAYS), bank.add_days(day, RECEIPT_DAYS))
        rows, open_ = [t for t in near if t['day'] == day], {t['id']: t for t in bank.open_purchases(near)}
        wide = 2 * RECEIPT_DAYS if open_ else 0
        receipts = {r['message_id']: r for r in self._receipts(bank.add_days(day, -wide), bank.add_days(day, wide))}
        priced = [(k, bank.cents(r['amount'].replace(',', '')), r['day']) for k, r in receipts.items() if r['amount']]
        for tx, message in bank.pair([(t['id'], -t['cents'], t['day']) for t in open_.values()], priced, RECEIPT_DAYS).items():
            t, r = open_[tx], receipts[message]
            t['receipt'] = {'message_id': message, 'title': r['title']}
            r['tx'] = {k: t[k] for k in ('id', 'day', 'title', 'account', 'pending')}
        return [r for r in receipts.values() if r['day'] == day and (r.get('tx') or {}).get('day') != day], rows

    def purchases(self, day: Any) -> list[dict[str, Any]]:
        """Bank transactions to pick from for a purchase: not logged yet, nearest to the day first."""
        day = checked_day(day)
        rows, _ = bank.matched(self.store, self.account, bank.add_days(day, -PICK_DAYS), bank.add_days(day, 7))
        apart = lambda t: abs((date.fromisoformat(t['day']) - date.fromisoformat(day)).days)   # noqa: E731
        return sorted(bank.open_purchases(rows), key=apart)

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
            text, data = self._entry(old.kind, body, old)
            return row(self.store.update_journal(self.account, old.id, {'at': at, 'text': text, 'data': data}))
        kind = body.get('kind')
        if kind not in KINDS:
            raise ValueError(f'kind must be one of {", ".join(KINDS)}')
        day, planned = checked_day(body.get('day')), _planned(body.get('planned')) if kind == 'event' else None
        ref = event_ref(planned) if planned else None
        if kind != 'event' or not planned:
            body = body | {'todo': self._convertible(body.get('todo_id'))}
        old = next((e for e in self.store.journal(self.account, day, day, kind='event') if e.ref == ref), None) if ref else None
        text, data = self._entry(kind, body, old)
        return row(self.store.add_journal(self.account, day=day, at=at, kind=kind, ref=ref,
                                          text=text, data=data))

    def _entry(self, kind: str, body: dict[str, Any], old: JournalEntry | None) -> tuple[str, dict[str, Any]]:
        """clean(), with the emails and files: lists of ids, or what `old` has if not given."""
        had = old.data if old else {}
        extra = {'ofw_entry': had['ofw_entry']} if had.get('ofw_entry') else {}
        for key, find in (('emails', self._email), ('files', self._file), ('ofw', self._ofw_message)):
            ids = body.get(key)
            if ids is None:
                found = had.get(key) or []
            else:
                if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                    raise ValueError(f'{key} must be a list of ids')
                if len(ids) > MAX_ATTACHED:
                    raise ValueError(f'at most {MAX_ATTACHED} {key}')
                # What it has already stays as it was, even if the email is gone from here.
                kept = {x['id']: x for x in had.get(key) or []}
                found = [kept.get(i) or find(i) for i in dict.fromkeys(ids)]
            if found:
                extra[key] = found
        text, data = clean(kind, body, bool(extra))
        if kind == 'purchase':
            self._link(body, had.get('tx'), data, extra, new=old is None)
        if todo := had.get('todo') if old else body.get('todo'):
            extra['todo'] = todo
        return text, data | extra

    def _link(self, body: dict[str, Any], old: dict[str, Any] | None, data: dict[str, Any], extra: dict[str, Any],
              new: bool) -> None:
        """A purchase's bank transaction, from `tx_id` (absent keeps the old
        one, '' is none), with its receipt; and its category."""
        tx_id, tx = body.get('tx_id'), old
        if tx_id == '':
            tx = None
        elif tx_id is not None and not (old and old['id'] == tx_id):
            t = self.store.bank_transaction(self.account, str(tx_id))
            if t is None or t.cents >= 0:
                raise ValueError('that transaction is not there any more')
            if any((e.data.get('tx') or {}).get('id') == t.id for e in self.store.journal(self.account, None, None, 'purchase')):
                raise ValueError('that transaction is in your journal already')
            tx = bank.snapshot(self.store, t)
            if body.get('message_id') is None:
                _, rows = self._money(t.day)
                data['message_id'] = next((r['receipt']['message_id'] for r in rows if r['id'] == t.id and r.get('receipt')), None)
        if tx:
            extra['tx'] = tx
        payee = (tx or {}).get('title') or data['title']
        known = self.store.bank_categories(self.account).get(bank.payee_key(payee))
        if new and not data['category']:
            data['category'] = known.category if known else self._ask_category(payee, (tx or {}).get('description', ''))
            extra['auto_category'] = bool(data['category'])
        elif data['category'] and (known is None or known.category != data['category']):
            self.store.set_bank_category(self.account, bank.payee_key(payee), data['category'], yours=True)

    def link(self, body: dict[str, Any]) -> dict[str, Any]:
        """Tie a purchase already written down to its bank transaction."""
        e, t = self.store.get_journal(self.account, body.get('id')), self.store.bank_transaction(self.account, str(body.get('tx_id')))
        if e is None or e.kind != 'purchase' or t is None or t.cents >= 0:
            raise ValueError('that purchase or transaction is not there any more')
        if any((o.data.get('tx') or {}).get('id') == t.id for o in self.store.journal(self.account, None, None, 'purchase')):
            raise ValueError('that transaction is in your journal already')
        values: dict[str, Any] = {'tx': bank.snapshot(self.store, t)}
        if not e.data.get('category') and (known := bank.category(self.store, self.account, t.title)):
            values |= {'category': known, 'auto_category': True}
        self.store.patch_journal(self.account, e.id, values)
        return row(self.store.get_journal(self.account, e.id) or e)

    def _ask_category(self, payee: str, description: str) -> str | None:
        """From the local model, if it answers soon: saving doesn't wait for it."""
        try:
            return self._pool.submit(bank.ask_category, self.store, self.account, payee, description).result(ASK_WAIT_S)
        except Exception as err:
            log.warning('no category for a purchase: %s', type(err).__name__)
            return None

    def autotag(self, body: dict[str, Any]) -> dict[str, Any]:
        """Tag an entry that has no tags: as the last one for the same place, or
        with one you use that the local model is sure of. Otherwise it keeps the
        model's best idea, maybe a new tag, for you to accept. A purchase with
        no words isn't asked about: its category says it."""
        e = self.store.get_journal(self.account, body.get('id'))
        if e is None:
            raise ValueError('no such journal entry')
        if e.data.get('tags'):
            return row(e)
        title, ideas, imported = e.data.get('title') or '', [], e.data.get('ofw_entry') or {}
        key = bank.payee_key(title) if title else None
        tags = next((o.data['tags'] for o in reversed(self.store.journal(self.account, None, None, e.kind))
                     if key and o.id != e.id and o.data.get('tags') and bank.payee_key(o.data.get('title') or '') == key), [])
        if not tags:
            says = [f'Kind: {e.kind}', title and f'What: {title}', e.data.get('category') and f"Category: {e.data['category']}",
                    e.data.get('outcome') and f"Outcome: {e.data['outcome']}", imported.get('text'), e.text]
            if e.text or imported.get('text') or title and e.kind != 'purchase':
                tags, ideas = self.tags_for('\n'.join(s for s in says if s))
        if tags or ideas:
            self.store.patch_journal(self.account, e.id, {'tags': tags, 'auto_tags': tags, 'tag_ideas': ideas}, untagged=True)
        return row(self.store.get_journal(self.account, e.id) or e)

    def tags_for(self, text: str) -> tuple[list[str], list[str]]:
        """The tags whose words are in it (tag_words); without any, from the
        local model, a tag you use that surely fits, or else ideas."""
        rules = tag_rules(self.store.get_setting(self.account, 'tag_words'))
        # "Alexs" and "Alex's" are Alex too.
        said = [t for t, words in rules.items()
                if any(re.search(rf"(?<!\w){re.escape(w)}(?:['’]?s)?(?!\w)", text, re.IGNORECASE) for w in words)]
        if said:
            return said[:MAX_TAGS], []
        from gmail_assist.agent import category as model
        if not model.available():
            return [], []
        return model.suggest_tags(text, list(dict.fromkeys([*self._all_tags(), *COMMON_TAGS])))

    def _convertible(self, todo_id: Any) -> dict[str, Any] | None:
        """What an entry keeps of the to-do it's converted from. `created` tells
        it from a later to-do, which can get a deleted one's id."""
        if todo_id is None:
            return None
        t = self.store.get_todo(self.account, todo_id) if isinstance(todo_id, int) else None
        if t is None:
            raise ValueError('that to-do is gone')
        todo = {'id': t.id, 'created': _iso(t.created_at), 'title': t.title}
        if (t.id, todo['created']) in self._converted():
            raise ValueError('that to-do is in your journal already')
        return todo

    def _converted(self) -> set[tuple[int, str]]:
        return {(e.data['todo']['id'], e.data['todo']['created'])
                for e in self.store.journal(self.account, None, None) if e.data.get('todo')}

    def _ofw_message(self, message_id: str) -> dict[str, Any]:
        m = self.store.ofw_message(self.account, message_id)
        if m is None:
            raise ValueError('that OurFamilyWizard message is not synced here')
        return {k: v for k, v in ofw_messages.row(m).items() if k in ('id', 'folder', 'subject', 'sender', 'sent')}

    def _email(self, message_id: str) -> dict[str, Any]:
        m = self.store.get_message(self.account, message_id)
        if m is None:
            raise ValueError('that email is not synced here')
        return {'id': m.id, 'subject': m.subject, 'sender': _sender_name(m), 'day': datetime.fromtimestamp(
            m.internal_date / 1000).date().isoformat() if m.internal_date else None}

    def _file(self, file_id: str) -> dict[str, Any]:
        f = self.store.journal_file(self.account, file_id)
        if f is None:
            raise ValueError('that file is gone; add it again')
        return {'id': f.id, 'name': f.name, 'type': f.type, 'size': f.size}

    # -- files --------------------------------------------------------------------

    def upload(self, name: str, length: int, body: BinaryIO) -> dict[str, Any]:
        """Keep `length` bytes of `body` as a file, for an entry to name."""
        name = ''.join(c for c in name.replace('\\', '/').rsplit('/', 1)[-1] if c.isprintable()).strip()
        if not name:
            raise ValueError('the file needs a name')
        if len(name) > 200:
            stem, dot, ext = name.rpartition('.')
            name = f'{stem[:180]}.{ext}' if dot and len(ext) <= 10 else name[:200]
        if length <= 0:
            raise ValueError('that file is empty')
        if length > MAX_FILE:
            raise ValueError(f'files can be up to {MAX_FILE // 1024 // 1024} MB')
        self.files.mkdir(mode=0o700, exist_ok=True)
        file_id, digest, left = secrets.token_hex(12), hashlib.sha256(), length
        path = self.files / file_id
        try:
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as out:
                while left:
                    chunk = body.read(min(left, 256 * 1024))
                    if not chunk:
                        raise ValueError('the upload was cut off')
                    out.write(chunk)
                    digest.update(chunk)
                    left -= len(chunk)
            self.store.add_journal_file(self.account, id=file_id, name=name, size=length, sha256=digest.hexdigest(),
                                        type=mimetypes.guess_type(name)[0] or 'application/octet-stream')
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return self._file(file_id)

    def open_file(self, file_id: str) -> tuple[JournalFile, Path] | None:
        f = self.store.journal_file(self.account, file_id)
        path = self.files / f.id if f else None
        return (f, path) if path and path.is_file() else None

    def _drop_unused_files(self) -> None:
        used = {f['id'] for e in self.store.journal(self.account, None, None) for f in e.data.get('files') or []}
        for f in self.store.journal_files(self.account):
            if f.id not in used:
                (self.files / f.id).unlink(missing_ok=True)
                self.store.delete_journal_file(self.account, f.id)
                log.info('deleted a journal file no entry has')

    def tag(self, body: dict[str, Any]) -> dict[str, Any]:
        """Set only an entry's tags."""
        return row(self.store.tag_journal(self.account, body.get('id'), _tags(body.get('tags'))))

    def delete(self, body: dict[str, Any]) -> dict[str, Any]:
        values = self.store.delete_journal(self.account, body.get('id'))
        if values is None:
            raise ValueError('no such journal entry')
        if imported := values['data'].get('ofw_entry'):
            ofw_journal.skip(self.store, self.account, imported['id'])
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
        if imported := values['data'].get('ofw_entry'):
            ofw_journal.skip(self.store, self.account, imported['id'], on=False)
        return row(self.store.restore_journal(self.account, values))
