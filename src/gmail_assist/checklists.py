"""Checklists: things you do again and again, like getting ready in the morning.

A template is a name and its steps. Starting one makes a checklist with its own
copy of them, so ticking or changing it leaves the template alone (and changing
the template leaves lists already started alone). A checklist can also start
empty, and be saved as a template.

They're kept apart from the to-do list, so a morning's "brush teeth" isn't among
what's due, but a to-do can be put on a checklist. It's still one to-do: ticking
it in either place checks it off (see todos.py), and here it goes by its title there.

An item can have others under it, one level deep: they're the ones after it marked
`sub`. It's ticked when all of those are, and ticking it ticks them all. A to-do
can go under an item, but not have any under it (to-dos have their own subtasks).
In a template, a step that starts with spaces is under the one above.

An item can be skipped: left undone on purpose, and shown so. A to-do skipped here
stays open on the to-do list.

A template or checklist can have a time to be done by, without a date: it's the
one coming up when the checklist is started (see _due).

A template can also start by itself at a time, every day. That's looked at whenever
the lists are asked for (the page does so all the while it's open), so on a day you
don't open the page nothing is started. What's still open from an earlier day is
finished then, and it isn't started if you started one yourself that day.

A checklist is finished once everything is ticked or skipped, or when you say so;
it stays listed for DONE_DAYS.
"""
import re
import secrets
import threading
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Any

from gmail_assist.store import Checklist, ChecklistTemplate, Store, Todo
from gmail_assist.todos import Todos

MAX_NAME, MAX_TEXT, MAX_ITEMS, MAX_LISTS = 100, 300, 200, 500
MAX_UNDO = 100
DONE_DAYS = 14

Items, Steps = list[dict[str, Any]], list[str]


def _iso(dt: datetime | None) -> str | None:
    return dt.replace(tzinfo=timezone.utc).isoformat() if dt else None


def _local(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc).astimezone()


def _line(value: Any, most: int, what: str) -> str:
    text = ' '.join(str(value or '').split())[:most]
    if not text:
        raise ValueError(f'{what} needs a name')
    return text


def _time(value: Any) -> str | None:
    if not value:
        return None
    if not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', str(value)):
        raise ValueError('that is not a time')
    return str(value)


def _due(time: str | None, now: datetime | None = None) -> datetime | None:
    """When that time is, for a checklist started at `now` (local time): today, or tomorrow if it was
    over 12 hours ago (half past midnight, at 10 PM). One just gone by is today's: you're late."""
    if not time:
        return None
    now = now or datetime.now()
    due = now.replace(hour=int(time[:2]), minute=int(time[3:]), second=0, microsecond=0)
    if now - due > timedelta(hours=12):
        due += timedelta(days=1)
    return due.astimezone(timezone.utc)


def _steps(lines: list) -> list[str]:
    """Tidied steps, without the blank ones; one indented further than the rest is under the one above."""
    lines = [x for x in (str(x).expandtabs(4) for x in lines) if x.strip()]
    margin = min((len(x) - len(x.lstrip()) for x in lines), default=0)
    return [('  ' if n and x[margin].isspace() else '') + ' '.join(x.split())[:MAX_TEXT] for n, x in enumerate(lines)]


def _under(items: Items, n: int) -> range:
    """Where the ones under item n are."""
    end = n + 1
    while not items[n].get('sub') and end < len(items) and items[end].get('sub'):
        end += 1
    return range(n + 1, end)


class Checklists:
    def __init__(self, store: Store, account: str, todos: Todos):
        self.store, self.account, self.todos = store, account, todos
        self._undo: OrderedDict[str, tuple[type, dict[str, Any]]] = OrderedDict()
        self._lock = threading.Lock()

    # -- reads ----------------------------------------------------------------

    def list(self) -> dict[str, Any]:
        """Your templates, and the checklists that are open or finished lately, newest first."""
        self._start_due()
        since = datetime.now(timezone.utc) - timedelta(days=DONE_DAYS)
        rows = [self._row(c) for c in self.store.rows(Checklist, self.account)]
        return {'templates': [{'id': t.id, 'name': t.name, 'steps': t.steps, 'due_time': t.due_time,
                               'start_time': t.start_time}
                              for t in sorted(self.store.rows(ChecklistTemplate, self.account), key=lambda t: t.name.lower())],
                'checklists': [r for r in reversed(rows)
                               if not r['finished'] or datetime.fromisoformat(r['finished_at'] or r['updated_at']) >= since]}

    def _row(self, c: Checklist) -> dict[str, Any]:
        items = self._items(c)
        return {'id': c.id, 'template_id': c.template_id, 'name': c.name, 'items': items,
                'finished': c.finished_at is not None or bool(items) and all(i['done'] or i['skipped'] for i in items),
                'due_at': _iso(c.due_at),
                'created_at': _iso(c.created_at), 'updated_at': _iso(c.updated_at), 'finished_at': _iso(c.finished_at)}

    def _items(self, c: Checklist) -> Items:
        items = []
        for it in c.items:
            t = self._todo(it)
            done = t.status == 'done' if t else it['done']
            items.append({'id': it['id'], 'text': t.title if t else it['text'], 'todo_id': t.id if t else None,
                          'done': done, 'skipped': bool(it.get('skipped')) and not done, 'due': t.due if t else None,
                          'sub': bool(it.get('sub'))})
        for n, it in enumerate(items):
            under = _under(items, n)
            it['subs'] = len(under)
            if under:
                # Ticked if the rest were skipped; skipped only if they all were.
                it['skipped'] = all(items[k]['skipped'] for k in under)
                it['done'] = not it['skipped'] and all(items[k]['done'] or items[k]['skipped'] for k in under)
        return items

    def _todo(self, item: dict) -> Todo | None:
        """The to-do an item stands for; None for a plain one, or once the to-do is deleted."""
        return self.store.get_todo(self.account, item['todo_id']) if item.get('todo_id') else None

    # -- templates --------------------------------------------------------------

    def save_template(self, body: dict) -> dict[str, Any]:
        """Add one (name, steps, due_time, start_time), or change the one with `id`."""
        name = _line(body.get('name'), MAX_NAME, 'a template')
        steps, due_time, start_time = body.get('steps'), _time(body.get('due_time')), _time(body.get('start_time'))
        if not isinstance(steps, list):
            raise ValueError('steps must be a list')
        steps = _steps(steps)
        if not steps:
            raise ValueError('a template needs at least one step')
        if len(steps) > MAX_ITEMS:
            raise ValueError(f'at most {MAX_ITEMS} steps')
        # A start time that has already gone by today is for tomorrow on.
        now = datetime.now()
        started_on = now.date().isoformat() if start_time and start_time <= f'{now:%H:%M}' else None
        if body.get('id') is not None:
            with self.store.changing(ChecklistTemplate, self.account, body['id']) as t:
                t.name, t.steps, t.due_time, t.updated_at = name, steps, due_time, datetime.now(timezone.utc)
                if t.start_time != start_time:
                    t.start_time, t.started_on = start_time, started_on
        else:
            if len(self.store.rows(ChecklistTemplate, self.account)) >= MAX_LISTS:
                raise ValueError(f'at most {MAX_LISTS} templates')
            self.store.add_row(ChecklistTemplate(account=self.account, name=name, steps=steps, due_time=due_time,
                                                 start_time=start_time, started_on=started_on))
        return self.list()

    def _start_due(self) -> None:
        """Start the templates whose time has come today."""
        now = datetime.now()
        today = now.date().isoformat()
        for t in self.store.rows(ChecklistTemplate, self.account):
            if not t.start_time or t.started_on == today or f'{now:%H:%M}' < t.start_time:
                continue
            try:
                with self.store.changing(ChecklistTemplate, self.account, t.id) as row:
                    if row.started_on == today:      # another page got here first
                        continue
                    row.started_on = today
            except ValueError:       # deleted meanwhile
                continue
            mine = [c for c in self.store.rows(Checklist, self.account) if c.template_id == t.id]
            if any(_local(c.created_at).date() == now.date() for c in mine):
                continue
            for c in mine:
                if not self._row(c)['finished']:
                    with self.store.changing(Checklist, self.account, c.id) as old:
                        old.finished_at = datetime.now(timezone.utc)
            at = now.replace(hour=int(t.start_time[:2]), minute=int(t.start_time[3:]), second=0, microsecond=0)
            self.store.add_row(Checklist(account=self.account, template_id=t.id, name=t.name, due_at=_due(t.due_time, at),
                                         created_at=at.astimezone(timezone.utc), items=self._copy(t.steps)))

    # -- checklists ---------------------------------------------------------------

    def start(self, body: dict) -> dict[str, Any]:
        """A new checklist: from a template (template_id), or an empty one (name)."""
        name, steps, template_id, due_time = body.get('name'), [], None, None
        if body.get('template_id') is not None:
            t = next((t for t in self.store.rows(ChecklistTemplate, self.account) if t.id == body['template_id']), None)
            if t is None:
                raise ValueError('that template is gone')
            name, steps, template_id, due_time = name or t.name, t.steps, t.id, t.due_time
        c = Checklist(account=self.account, template_id=template_id, due_at=_due(due_time), name=_line(name, MAX_NAME, 'a checklist'),
                      items=self._copy(steps))
        self.store.add_row(c)
        return self.list() | {'id': c.id}

    def _copy(self, steps: Steps) -> Items:
        return [self._item(s.strip(), sub=s.startswith(' ')) for s in steps]

    @staticmethod
    def _item(text: str, todo_id: int | None = None, sub: bool = False) -> dict[str, Any]:
        return {'id': secrets.token_urlsafe(6), 'text': text, 'done': False, 'todo_id': todo_id, 'sub': sub, 'skipped': False}

    def change(self, body: dict) -> dict[str, Any]:
        """One change to checklist `id`: rename (name), add (text, or todo_id;
        under: an item), tick (item, done), skip (item, skipped), set_due (time, or none), edit (item, text), indent (item: under the one
        above), outdent (item), remove (item), finish or reopen."""
        op, extra = body.get('op'), {}
        if op == 'tick':
            extra = self._tick(body)
        elif op in ('rename', 'set_due', 'add', 'edit', 'skip', 'indent', 'outdent', 'remove', 'finish', 'reopen'):
            with self.store.changing(Checklist, self.account, body.get('id')) as c:
                getattr(self, f'_{op}')(c, body)
                c.updated_at = datetime.now(timezone.utc)
        else:
            raise ValueError('unknown change')
        return self.list() | extra

    @staticmethod
    def _rename(c: Checklist, body: dict) -> None:
        c.name = _line(body.get('name'), MAX_NAME, 'a checklist')

    @staticmethod
    def _set_due(c: Checklist, body: dict) -> None:
        c.due_at = _due(_time(body.get('time')))

    def _add(self, c: Checklist, body: dict) -> None:
        if len(c.items) >= MAX_ITEMS:
            raise ValueError(f'at most {MAX_ITEMS} items')
        if body.get('todo_id') is not None:
            t = self.store.get_todo(self.account, body['todo_id']) if isinstance(body['todo_id'], int) else None
            if t is None:
                raise ValueError('that to-do is gone')
            if any(i.get('todo_id') == t.id for i in c.items):
                raise ValueError('that to-do is on this list already')
            new = self._item(t.title, t.id)
        else:
            new = self._item(_line(body.get('text'), MAX_TEXT, 'an item'))
        items, at = list(c.items), len(c.items)
        if body.get('under') is not None:
            n = items.index(self._find(c, {'item': body['under']}))
            self._head(items, n)
            new['sub'], at = True, _under(items, n).stop
        c.items = [*items[:at], new, *items[at:]]
        c.finished_at = None

    def _head(self, items: Items, n: int) -> None:
        """Make sure item n can have others under it."""
        if items[n].get('sub'):
            raise ValueError('that one is under another already')
        if self._todo(items[n]):
            raise ValueError('a to-do has its own subtasks, on your to-do list')
        items[n] = items[n] | {'todo_id': None}     # one whose to-do was deleted is a plain item now

    def _settled(self, c: Checklist) -> Items:
        """The items, each keeping the tick it shows: one that had others under it shows
        theirs, and is on its own once they're moved or removed."""
        return [i | {'done': shown['done'], 'skipped': shown['skipped']} for i, shown in zip(c.items, self._items(c))]

    @staticmethod
    def _find(c: Checklist, body: dict) -> dict[str, Any]:
        item = next((i for i in c.items if i['id'] == body.get('item')), None)
        if item is None:
            raise ValueError('that item is gone')
        return item

    def _edit(self, c: Checklist, body: dict) -> None:
        item = self._find(c, body)
        if self._todo(item):
            raise ValueError('change that one on your to-do list')
        text = _line(body.get('text'), MAX_TEXT, 'an item')
        c.items = [i | {'text': text, 'todo_id': None} if i is item else i for i in c.items]

    def _remove(self, c: Checklist, body: dict) -> None:
        """Off this list; a to-do stays on the to-do list, and any under it stay here on their own."""
        n = c.items.index(self._find(c, body))
        items = self._settled(c)
        for k in _under(items, n):
            items[k]['sub'] = False
        c.items = items[:n] + items[n + 1:]

    def _indent(self, c: Checklist, body: dict) -> None:
        """Under the item above it, last; any that were under it go there too."""
        n = c.items.index(self._find(c, body))
        items = self._settled(c)
        if items[n].get('sub'):
            return
        head = next((k for k in reversed(range(n)) if not items[k].get('sub')), None)
        if head is None:
            raise ValueError("there's nothing above it to go under")
        self._head(items, head)
        items[n]['sub'] = True
        c.items = items

    def _outdent(self, c: Checklist, body: dict) -> None:
        """On its own again, after the ones it was with."""
        n = c.items.index(self._find(c, body))
        items = self._settled(c)
        if not items[n].get('sub'):
            return
        end = n + 1
        while end < len(items) and items[end].get('sub'):
            end += 1
        c.items = [*items[:n], *items[n + 1:end], items[n] | {'sub': False}, *items[end:]]

    def _skip(self, c: Checklist, body: dict) -> None:
        """The item, and the ones under it that aren't done; or take that back."""
        skipped = bool(body.get('skipped'))
        n = c.items.index(self._find(c, body))
        shown = self._items(c)
        which = {n, *(k for k in _under(shown, n) if not shown[k]['done'])}
        c.items = [i | {'skipped': skipped, 'done': False} if k in which else i for k, i in enumerate(c.items)]
        if not skipped:
            c.finished_at = None

    @staticmethod
    def _finish(c: Checklist, body: dict) -> None:
        c.finished_at = datetime.now(timezone.utc)

    @staticmethod
    def _reopen(c: Checklist, body: dict) -> None:
        c.finished_at = None

    def _tick(self, body: dict) -> dict[str, Any]:
        done, extra = bool(body.get('done')), {}
        c = next((c for c in self.store.rows(Checklist, self.account) if c.id == body.get('id')), None)
        if c is None:
            raise ValueError('that checklist is gone')
        # The to-dos first, outside the block below: it writes to the store too.
        for item in self._ticked(c, body, done):
            if (t := self._todo(item)) and (t.status == 'done') != done:
                change = self.todos.apply('complete' if done else 'reopen', {}, t.id)
                extra.setdefault('todo_changes', []).append(change.row())
        with self.store.changing(Checklist, self.account, c.id) as c:
            ids = {i['id'] for i in self._ticked(c, body, done)}
            c.items = [i | {'done': done, 'skipped': False} if i['id'] in ids else i for i in c.items]
            c.updated_at = datetime.now(timezone.utc)
            if not done:
                c.finished_at = None
        return extra

    def _ticked(self, c: Checklist, body: dict, done: bool) -> Items:
        """The item to tick or untick, and the ones under it: ticking leaves
        the skipped ones skipped, unless they all are."""
        n = c.items.index(self._find(c, body))
        under = [c.items[k] for k in _under(c.items, n)]
        return [c.items[n], *([i for i in under if not (done and i.get('skipped'))] or under)]

    # -- deleting ------------------------------------------------------------------

    def delete(self, body: dict) -> dict[str, Any]:
        """A checklist, or a template (what: 'template'). Its to-dos stay."""
        model = ChecklistTemplate if body.get('what') == 'template' else Checklist
        gone = self.store.delete_row(model, self.account, body.get('id'))
        token = secrets.token_urlsafe(9)
        with self._lock:
            self._undo[token] = (model, gone)
            while len(self._undo) > MAX_UNDO:
                self._undo.popitem(last=False)
        return self.list() | {'token': token}

    def undo(self, body: dict) -> dict[str, Any]:
        with self._lock:
            entry = self._undo.pop(str(body.get('token') or ''), None)
        if entry is None:
            raise ValueError('that can no longer be undone')
        self.store.restore_row(*entry)
        return self.list()
