"""Your to-do list: the dashboard's To-dos panel and the mailbox chat both
change it through here.

A to-do has a title, notes, a due date (local wall-clock time, like summary
items: "2026-10-22" or "2026-10-22T19:00"), a priority, tags, the emails it
is about, and one level of subtasks. Checking one off also checks off its
emails (as the summary's ✓ does); reopening it un-checks only those.

Every change returns an undo token. The state before the change is kept in
memory under it (the newest MAX_UNDO), so Undo works until the server
restarts. The chat changes the list directly, so its changes come back to
the page as a list, each with Undo.
"""
import secrets
import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from gmail_assist.agent.summary import iso_local
from gmail_assist.store import Store, Todo

OPS = ('add', 'update', 'complete', 'reopen', 'delete')
PRIORITIES = ('high', 'medium', 'low')
MAX_TITLE = 300
MAX_NOTES = 4000
MAX_TAGS = 12
MAX_TAG = 30
MAX_EMAILS = 20
MAX_OPEN = 1000
MAX_UNDO = 300
# Done to-dos stay listed (and visible to the chat) this long.
DONE_DAYS = 14


@dataclass
class Change:
    token: str
    text: str            # "Added “Call the plumber”", for the page
    todo_id: int | None  # None once deleted

    def row(self) -> dict[str, Any]:
        return {'token': self.token, 'text': self.text, 'todo_id': self.todo_id}


def _iso(dt: datetime | None) -> str | None:
    return dt.replace(tzinfo=timezone.utc).isoformat() if dt else None


def row(t: Todo) -> dict[str, Any]:
    return {'id': t.id, 'parent_id': t.parent_id, 'title': t.title, 'notes': t.notes, 'status': t.status,
            'priority': t.priority, 'due': t.due, 'tags': t.tags or [], 'message_ids': t.message_ids or [],
            'source': t.source, 'created_at': _iso(t.created_at), 'updated_at': _iso(t.updated_at),
            'done_at': _iso(t.done_at)}


class Todos:
    def __init__(self, store: Store, account: str):
        self.store, self.account = store, account
        self._undo: OrderedDict[str, tuple[list[int], list[dict], str]] = OrderedDict()
        self._lock = threading.Lock()

    # -- reads ----------------------------------------------------------------

    def current(self) -> list[Todo]:
        """Open to-dos and those done in the last DONE_DAYS."""
        return self.store.todos(self.account, datetime.now(timezone.utc) - timedelta(days=DONE_DAYS))

    def emails(self, todos: list[Todo]) -> dict[str, dict[str, Any]]:
        """The linked emails, for showing: id -> sender, subject, received, unread."""
        out = {}
        for i in {i for t in todos for i in t.message_ids or []}:
            if m := self.store.get_message(self.account, i):
                out[i] = {'id': m.id, 'sender_email': m.sender_email, 'subject': m.subject, 'unread': m.unread,
                          'received': datetime.fromtimestamp(m.internal_date / 1000, timezone.utc).isoformat()
                          if m.internal_date else None}
        return out

    def find_open(self, message_ids: list[str]) -> Todo | None:
        """An open to-do about exactly these emails, if there is one."""
        want = set(message_ids)
        return next((t for t in self.store.todos(self.account)
                     if want and set(t.message_ids or []) == want), None)

    # -- changes ----------------------------------------------------------------

    def apply(self, op: str, fields: dict[str, Any], todo_id: int | None = None, source: str = 'you') -> Change:
        """One change: add (fields), update (todo_id, fields), complete,
        reopen or delete (todo_id). Raises ValueError with a message for
        the page (or the chat) when it can't be done."""
        if op not in OPS:
            raise ValueError(f'op must be one of {", ".join(OPS)}')
        if op == 'add':
            return self._add(fields, source)
        todo = self.store.get_todo(self.account, int(todo_id or 0)) if str(todo_id or '').isdigit() else None
        if todo is None:
            raise ValueError(f'no to-do #{todo_id}')
        if op == 'delete':
            ids = [todo.id] + [t.id for t in self.store.subtasks(self.account, todo.id)]
            before = self.store.todo_snapshot(self.account, ids)
            self.store.delete_todos(self.account, ids)
            self._status_effects(todo, None)
            return self._remember([], before, f'Deleted “{todo.title}”', None)
        if op in ('complete', 'reopen'):
            fields = {'status': 'done' if op == 'complete' else 'open'}
        changes = self._clean(fields, partial=True, current=todo)
        if 'status' in changes:
            changes['done_at'] = datetime.now(timezone.utc) if changes['status'] == 'done' else None
        if not changes:
            return self._remember([], [], f'“{todo.title}” is unchanged', todo.id)
        before = self.store.todo_snapshot(self.account, [todo.id])
        after = self.store.update_todo(self.account, todo.id, **changes)
        self._status_effects(todo, after)
        verb = {'complete': 'Checked off', 'reopen': 'Reopened'}.get(op, 'Updated')
        return self._remember([], before, f'{verb} “{after.title}”', todo.id)

    def undo(self, token: str) -> dict[str, Any]:
        with self._lock:
            entry = self._undo.pop(token, None)
        if entry is None:
            raise ValueError('that change can no longer be undone')
        created, before, text = entry
        now = {r['id']: r for r in self.store.todo_snapshot(self.account, [r['id'] for r in before] + created)}
        self.store.delete_todos(self.account, created)
        self.store.put_todos(self.account, before)
        # Emails follow the status back.
        for r in before:
            current = now.get(r['id'])
            if r['message_ids'] and (current is None or current['status'] != r['status']):
                self._emails_done(r['message_ids'], r['status'] == 'done')
        for i in created:
            if (c := now.get(i)) and c['status'] == 'done' and c['message_ids']:
                self._emails_done(c['message_ids'], False)
        return {'ok': True, 'undone': text}

    def _add(self, fields: dict[str, Any], source: str) -> Change:
        values = self._clean(fields, partial=False)
        if sum(1 for t in self.store.todos(self.account) if t.parent_id is None) >= MAX_OPEN:
            raise ValueError(f'at most {MAX_OPEN} open to-dos')
        todo = self.store.add_todo(self.account, source=source, **values)
        under = ''
        if todo.parent_id:
            parent = self.store.get_todo(self.account, todo.parent_id)
            under = f' under “{parent.title}”' if parent else ''
        return self._remember([todo.id], [], f'Added “{todo.title}”{under}', todo.id)

    def _remember(self, created: list[int], before: list[dict], text: str, todo_id: int | None) -> Change:
        token = secrets.token_urlsafe(9)
        with self._lock:
            self._undo[token] = (created, before, text)
            while len(self._undo) > MAX_UNDO:
                self._undo.popitem(last=False)
        return Change(token, text, todo_id)

    def _status_effects(self, before: Todo, after: Todo | None) -> None:
        """Checking a to-do off checks off its emails; reopening or deleting
        it un-checks the ones it checked off."""
        was = before.status == 'done'
        now = after is not None and after.status == 'done'
        ids = (after.message_ids if after else before.message_ids) or []
        if ids and was != now:
            self._emails_done(ids, now)

    def _emails_done(self, ids: list[str], done: bool) -> None:
        if done:
            self.store.set_done(self.account, ids, True, by='todo')
        else:
            self.store.set_done(self.account, ids, False, only_by='todo')

    def _clean(self, fields: dict[str, Any], partial: bool, current: Todo | None = None) -> dict[str, Any]:
        """Validated column values from `fields`. With `partial`, only the
        fields given; '' (or null for due and priority) clears one."""
        if not isinstance(fields, dict):
            raise ValueError('fields must be an object')
        out: dict[str, Any] = {}
        if 'title' in fields or not partial:
            title = ' '.join(str(fields.get('title') or '').split())
            if not title:
                raise ValueError('a to-do needs a title')
            out['title'] = title[:MAX_TITLE]
        if 'notes' in fields:
            out['notes'] = str(fields['notes'] or '').strip()[:MAX_NOTES] or None
        if 'due' in fields:
            due = fields['due']
            out['due'] = iso_local(str(due)) if due else None
            if due and not out['due']:
                raise ValueError(f'due must look like 2026-10-22 or 2026-10-22T19:00, not {due!r}')
        if 'priority' in fields:
            p = fields['priority'] or None
            if p is not None and p not in PRIORITIES:
                raise ValueError(f'priority must be one of {", ".join(PRIORITIES)}, or empty')
            out['priority'] = p
        if 'tags' in fields:
            tags = fields['tags'] or []
            if isinstance(tags, str):
                tags = tags.split(',')
            if not isinstance(tags, list):
                raise ValueError('tags must be a list')
            clean = [' '.join(str(t).lower().lstrip('#').split())[:MAX_TAG] for t in tags]
            out['tags'] = list(dict.fromkeys(t for t in clean if t))[:MAX_TAGS]
        if 'message_ids' in fields:
            ids = fields['message_ids'] or []
            if not isinstance(ids, list):
                raise ValueError('message_ids must be a list')
            # Only emails synced here (a model may make one up).
            out['message_ids'] = [i for i in dict.fromkeys(str(i) for i in ids)
                                  if self.store.get_message(self.account, i)][:MAX_EMAILS]
        if 'status' in fields:
            if fields['status'] not in ('open', 'done'):
                raise ValueError('status must be open or done')
            if not current or current.status != fields['status']:
                out['status'] = fields['status']
        if 'parent_id' in fields and not partial:
            pid = fields['parent_id']
            if pid:
                parent = self.store.get_todo(self.account, int(pid)) if str(pid).isdigit() else None
                if parent is None:
                    raise ValueError(f'no to-do #{pid} to add a subtask to')
                if parent.parent_id:
                    raise ValueError('subtasks can\'t have subtasks of their own')
                out['parent_id'] = parent.id
        if not partial:
            out.setdefault('tags', [])
            out.setdefault('message_ids', [])
        elif current is not None:
            # Drop what wouldn't change.
            out = {k: v for k, v in out.items() if getattr(current, k) != v or k == 'status'}
        return out
