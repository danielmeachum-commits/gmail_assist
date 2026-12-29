"""The dashboard: a personal assistant page over your mail.

One page: today at a glance, your Google Calendar (week or month) with
suggestions from email laid over it, your to-do list (see todos.py), the
summary of mail that needs you, and a chat that answers from your mail,
calendar and to-dos (agent/chat.py) and can change the to-dos. A login code
or sign-in link that just came in shows at the top to copy (codes.py), and
beside the to-dos are checklists with templates (checklists.py); quick links
(links.py) open the sites you go to often. A journal
records what really happened each day (journal.py), with bank transactions to
log (bank.py). Notes and
questions about single emails (agent/ask.py) are in a History popup, and
Google sign-in and a few switches in Settings.

It binds to 127.0.0.1 only. Reach it from your other devices through
Tailscale, tailnet only (never Funnel, which is public):

    tailscale serve --bg --https=443 http://127.0.0.1:8090

(so it's at https://<host>.<tailnet>.ts.net with no port; Gmail's push
endpoint then goes on a Funnel port of its own, e.g. --https=8443).

Requests must name this machine in their Host header (so a web page can't
reach it by rebinding a DNS name to 127.0.0.1), and changes must be JSON
with an X-Gmail-Assist header (which a cross-site form can't send).

It reads and writes only the local store, and never calls Gmail. The
outside calls are writing a summary (Claude; on opening, when there's new
mail, or on request), asking a model about an email or the whole mailbox
(agent/ask.py and agent/chat.py; they never change mail or calendar),
reading your primary Google Calendar for the calendar view, adding a
summary item or an event you type to it, deleting an event you pick there (see gcal.py), and your OurFamilyWizard calendar (see
ofw.py): it's synced when a summary is written or on request, shown from the
stored copy, and events are added, changed or deleted when you confirm it.

Signing in to Google also happens here (see auth.py, "signing in from the
dashboard"): /api/auth/start hands the browser a Google URL, and Google
sends it back to /oauth/callback with a code. The state value that ties the
two together is single-use, expires after SIGNIN_TTL_S, and can only be
created by a request that passed the header check.
"""
import hashlib
import json
import secrets
import shutil
import logging
import subprocess
import threading
import time
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from gmail_assist import (
    backup, bank, checklists, codes, find, gcal, journal, links, ofw, ofw_journal, ofw_messages, search, tiles, todos,
)
from gmail_assist.agent import ask, chat, nodes, summary
from gmail_assist.agent.labels import DEFINITIONS
from gmail_assist.agent.llm import Models
from gmail_assist.gmail import auth
from gmail_assist.gmail.auth import AuthRequired
from gmail_assist.store import Decision, Message, Note, Store, Summary

log = logging.getLogger(__name__)

PORT = 8090
MAX_BODY = 64 * 1024
# The longest stretch the calendar view asks for at once (a month view is 6 weeks).
MAX_CALENDAR_DAYS = 43
MAX_CALENDAR_EVENTS = 500
# Summaries looked through for calendar suggestions.
SUGGESTION_SUMMARIES = 30
CSRF_HEADER = 'X-Gmail-Assist'
GRANTS = ('read', 'modify', 'calendar')
SIGNIN_TTL_S = 600
# Events the chat proposed, kept for its "+ Calendar" buttons; the oldest go first.
MAX_PROPOSALS = 200
# After a summary fails, opening the page doesn't try again for this long.
SUMMARY_RETRY = timedelta(minutes=10)


class SignIns:
    """Sign-ins started but not finished, by OAuth state."""

    def __init__(self):
        self._pending: dict[str, tuple[str, Any, float]] = {}
        self._lock = threading.Lock()

    def start(self, access: str) -> str:
        url, state, flow = auth.start_web_signin(access)
        with self._lock:
            now = time.monotonic()
            self._pending = {k: v for k, v in self._pending.items() if v[2] > now}
            self._pending[state] = (access, flow, now + SIGNIN_TTL_S)
        return url

    def finish(self, query: str) -> str:
        """Complete the sign-in a callback's query belongs to; returns its grant."""
        params = {k: v[-1] for k, v in parse_qs(query).items()}
        with self._lock:
            pending = self._pending.pop(params.get('state', ''), None)
        if pending is None or pending[2] < time.monotonic():
            raise ValueError('that sign-in expired or was already used; start again')
        access, flow, _ = pending
        if 'error' in params:
            raise ValueError(f"Google said: {params['error']}")
        auth.finish_web_signin(access, flow, query)
        log.info('signed in to %s access from the dashboard', access)
        return access


def tailnet_name() -> str | None:
    """This machine's Tailscale name (e.g. host.tailnet.ts.net), if any."""
    try:
        out = subprocess.run(['tailscale', 'status', '--json'], capture_output=True,
                             text=True, timeout=5, check=True).stdout
        return json.loads(out)['Self']['DNSName'].rstrip('.') or None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return None


def _iso(dt: datetime | None) -> str | None:
    # SQLite hands datetimes back without a zone; they're stored as UTC.
    return dt.replace(tzinfo=timezone.utc).isoformat() if dt else None


def _received(msg: Message) -> str | None:
    if not msg.internal_date:
        return None
    return datetime.fromtimestamp(msg.internal_date / 1000, timezone.utc).isoformat()


def _decision_row(d: Decision, m: Message) -> dict[str, Any]:
    return {
        'message_id': m.id,
        'received': _received(m),
        'sender': m.sender,
        'sender_email': m.sender_email,
        'subject': m.subject,
        'kind': m.kind,
        'action': d.action,
        'label': d.label,
        'decided_by': d.decided_by,
        'model': d.model,
        'confidence': d.confidence,
        'reason': d.reason,
        'proposal_id': d.proposal_id,
        'decided_at': _iso(d.created_at),
        'attention': m.attention,
        'attention_by': m.attention_by,
        'unread': m.unread,
    }


def _search_row(m: Message, snippet: str | None, label: str | None) -> dict[str, Any]:
    # The snippet marks matched words with \x02 ... \x03 (see Store.search).
    return {'message_id': m.id, 'received': _received(m), 'sender': m.sender, 'sender_email': m.sender_email,
            'subject': m.subject, 'snippet': snippet or m.snippet, 'label': label, 'attention': m.attention,
            'unread': m.unread}


def _note_row(n: Note) -> dict[str, Any]:
    return {'id': n.id, 'message_id': n.message_id, 'kind': n.kind, 'text': n.text, 'answer': n.answer,
            'model': n.model, 'status': n.status, 'error': n.error,
            'created_at': _iso(n.created_at), 'answered_at': _iso(n.answered_at)}


def local_zone() -> str | None:
    """This machine's IANA zone (e.g. America/New_York): summaries' dates
    are in it, and calendar links say so."""
    try:
        return str(Path('/etc/localtime').resolve()).split('zoneinfo/', 1)[1]
    except (OSError, IndexError):
        return None


def _summary_row(s: Summary) -> dict[str, Any]:
    return {'id': s.id, 'kind': s.kind, 'period_start': _iso(s.period_start),
            'period_end': _iso(s.period_end), 'created_at': _iso(s.created_at),
            'model': s.model, 'tz': local_zone(), **s.content}


class Api:
    """The dashboard's JSON endpoints, over one store and account."""

    def __init__(self, store: Store, account: str):
        self.store = store
        self.account = account
        self.signins = SignIns()
        self.todos = todos.Todos(store, account)
        self.checklists = checklists.Checklists(store, account, self.todos)
        self.links = links.Links(store, account)
        self.journal = journal.Journal(store, account)
        # Set by start(): tells serve a star may need changing (see there).
        self.on_change = lambda: None
        self.models = Models()
        self.index = search.Index(store)
        # The summary being written on opening the page (see refresh_summary).
        self._summary_lock = threading.Lock()
        self._summary_failed: tuple[datetime, str] | None = None
        # Events the chat proposed, by token: adding one builds it from here,
        # not from the request (as summary items come from the stored summary).
        self._proposals: OrderedDict[str, dict] = OrderedDict()
        self._proposals_lock = threading.Lock()
        if n := store.fail_running_notes(account):
            log.info('marked %d unanswered question(s) failed: the server restarted', n)

    def auth_status(self) -> dict[str, Any]:
        return {'grants': {g: auth.status(g) for g in GRANTS},
                'web_client': auth.web_redirect_uri() is not None}

    def start_signin(self, body: dict) -> dict[str, Any]:
        if body.get('access') not in GRANTS:
            raise ValueError(f'access must be one of {", ".join(GRANTS)}')
        try:
            return {'url': self.signins.start(body['access'])}
        except FileNotFoundError as err:
            raise ValueError(str(err)) from None

    # -- reads --------------------------------------------------------------

    def summary(self) -> dict[str, Any]:
        return {
            'account': self.account,
            'tz': local_zone(),
            'label_creation': self.store.get_setting(self.account, 'label_creation'),
            'star_act': self.store.get_setting(self.account, 'star_act'),
        }

    def summaries(self) -> list[dict[str, Any]]:
        """Recent summaries; items already added to Calendar carry 'calendar'."""
        added = self.store.calendar_events(self.account)
        rows = [_summary_row(s) for s in self.store.summaries(self.account)]
        items = [item for row in rows for item in row['act'] + row['read']]
        # Looked up now rather than stored, so older summaries get them too.
        ids = {e['id'] for item in items for e in item['emails']}
        received = self.store.received(self.account, ids)
        done = self.store.done_ids(self.account, ids)
        on_list = self.store.open_todo_ids(self.account)
        for item in items:
            # On the to-do list already (any of its emails is on an open to-do).
            item['todo'] = next((on_list[i] for i in item['message_ids'] if i in on_list), None)
            for e in item['emails']:
                if e['id'] in received:
                    e['received'] = datetime.fromtimestamp(received[e['id']] / 1000, timezone.utc).isoformat()
            # An item is done when all its emails are (checked off here, or in another summary).
            item['done'] = all(e['id'] in done for e in item['emails'])
            if item.get('start') and (event := added.get(gcal.item_key(item))):
                item['calendar'] = {'key': event.key, 'link': event.html_link}
        return rows

    def add_to_calendar(self, body: dict) -> dict[str, Any]:
        """Add one summary item, found by summary id, section and position,
        or an event the chat proposed, by its token (the event is built from
        what's stored here, not from the request)."""
        if 'proposal' in body:
            with self._proposals_lock:
                item = self._proposals.get(str(body['proposal']))
            if item is None:
                raise ValueError('that suggestion has expired; ask again')
            return self._add_item(item)
        with self.store.ReadSession() as s:
            sm = s.get(Summary, body.get('summary_id'))
        if sm is None or sm.account != self.account or body.get('section') not in ('act', 'read'):
            raise ValueError('unknown summary item')
        try:
            item = sm.content[body['section']][int(body.get('index'))]
        except (IndexError, TypeError, ValueError):
            raise ValueError('unknown summary item') from None
        if not item.get('start'):
            raise ValueError('that item has no date')
        return self._add_item(item)

    def _add_item(self, item: dict) -> dict[str, Any]:
        key = gcal.item_key(item)
        if existing := self.store.calendar_events(self.account).get(key):
            return {'key': key, 'link': existing.html_link}
        event = self._calendar(lambda: gcal.add_event(item, local_zone()))
        self.store.add_calendar_event(self.account, key, event['id'], event.get('htmlLink'), item['title'])
        # On your calendar now: that counts as handled.
        if item['message_ids']:
            self.store.set_done(self.account, item['message_ids'], True, by='calendar')
        return {'key': key, 'link': event.get('htmlLink'), 'done': True}

    def create_event(self, body: dict) -> dict[str, Any]:
        """An event you typed, onto Google Calendar. Its key undoes it, as for
        summary items."""
        fields = gcal.checked(body)
        event = self._calendar(lambda: gcal.create_event(fields, local_zone()))
        if not event:
            raise ValueError('Google Calendar could not find your calendar')
        key = f"title:{fields['title']}@{event['id']}"
        self.store.add_calendar_event(self.account, key, event['id'], event.get('htmlLink'), fields['title'])
        return {'key': key, 'link': event.get('htmlLink')}

    def remove_from_calendar(self, body: dict) -> dict[str, Any]:
        event = self.store.calendar_events(self.account).get(body.get('key') or '')
        if event is None:
            raise ValueError('not in Calendar')
        self._calendar(lambda: gcal.delete_event(event.event_id))
        self.store.remove_calendar_event(self.account, event.key)
        # Un-check only what the calendar add checked off, not what you did.
        ids = gcal.key_message_ids(event.key)
        state = self.store.set_done(self.account, ids, False, only_by='calendar') if ids else {}
        return {'ok': True, 'done': bool(state) and all(state.values())}

    def delete_from_calendar(self, body: dict) -> dict[str, Any]:
        """Delete an event shown in the calendar view (one date of a repeating one)."""
        event_id = body.get('id')
        if not isinstance(event_id, str) or not event_id:
            raise ValueError('unknown event')
        # One added from here or an email: also forget it was, as undo does.
        for key, added in self.store.calendar_events(self.account).items():
            if added.event_id == event_id:
                return self.remove_from_calendar({'key': key})
        event = self._calendar(lambda: gcal.get_event(event_id))
        if event is None or event.get('status') == 'cancelled':
            raise ValueError('that event is already gone')
        if not gcal.deletable(event) or event.get('recurrence'):
            raise ValueError('delete that one in Google Calendar itself')
        self._calendar(lambda: gcal.delete_event(event_id))
        return {'ok': True}

    def set_done(self, body: dict) -> dict[str, Any]:
        ids = body.get('message_ids')
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
            raise ValueError('message_ids must be a list of ids')
        state = self.store.set_done(self.account, ids, bool(body.get('done')))
        if len(state) != len(set(ids)):
            raise ValueError('unknown message')
        return {'ok': True, 'done': all(state.values())}

    @staticmethod
    def _calendar(call):
        """Run a Calendar call, turning its failures into messages for the page."""
        from googleapiclient.errors import HttpError

        try:
            return call()
        except AuthRequired:
            raise ValueError('Calendar needs signing in: run `uv run gmail-assist login calendar` '
                             'in a terminal on the server') from None
        except HttpError as err:
            if err.resp.status in (404, 410):   # already gone (undo of a deleted event)
                return None
            raise ValueError(f'Google Calendar said: {err.reason}') from None

    def needs_you(self) -> list[dict[str, Any]]:
        """'act' mail from the last few days, newest first."""
        since = datetime.now(timezone.utc) - timedelta(days=summary.STILL_OPEN_DAYS)
        on_list = self.store.open_todo_ids(self.account)
        return [(_decision_row(d, m) if d else {
                    'message_id': m.id, 'received': _received(m), 'sender': m.sender,
                    'sender_email': m.sender_email, 'subject': m.subject, 'label': None,
                    'attention': m.attention, 'unread': m.unread})
                | {'done': m.done_at is not None, 'todo': on_list.get(m.id)}
                for m, d in self.store.attention_messages(self.account, ['act'], since)]

    # -- calendar view ----------------------------------------------------------

    def calendar_range(self, start: str, end: str) -> dict[str, Any]:
        """Your primary calendar's events over [start, end) (local dates),
        with what email suggests for it laid over: summary items with a date
        that aren't on the calendar, done or dismissed. To-dos due then come
        along too. If Calendar isn't connected, events is empty and error says so."""
        try:
            first, last = date.fromisoformat(start), date.fromisoformat(end)
        except ValueError:
            raise ValueError('start and end must be dates like 2026-10-22') from None
        if not first < last <= first + timedelta(days=MAX_CALENDAR_DAYS):
            raise ValueError(f'end must be after start, and at most {MAX_CALENDAR_DAYS} days on')
        events, error = [], None
        try:
            found = gcal.list_events(datetime.combine(first, datetime.min.time()).astimezone(),
                                     datetime.combine(last, datetime.min.time()).astimezone(),
                                     limit=MAX_CALENDAR_EVENTS)
            for e in found:
                if e.get('status') == 'cancelled':
                    continue
                a, b = gcal.local_times(e)
                events.append({'id': e.get('id'), 'title': e.get('summary') or '(no title)', 'start': a, 'end': b,
                               'location': e.get('location'), 'link': e.get('htmlLink'), 'notes': gcal.preview(e),
                               'repeating': bool(e.get('recurringEventId')), 'deletable': gcal.deletable(e),
                               'ours': bool((e.get('extendedProperties') or {}).get('private', {}).get('gmail_assist'))})
        except AuthRequired:
            error = 'signin'
        except Exception as err:
            log.warning('calendar view: %s: %s', type(err).__name__, err)
            error = f'Google Calendar said: {getattr(err, "reason", None) or type(err).__name__}'
        lo, hi = first.isoformat(), last.isoformat()
        overlaps = lambda a, b: a[:10] < hi and (b or a)[:10] >= lo   # noqa: E731
        due = [todos.row(t) for t in self.todos.current()
               if t.due and t.status == 'open' and overlaps(t.due, None)]
        return {'tz': local_zone(), 'events': events, 'error': error,
                'suggestions': [s for s in self._suggestions() if overlaps(s['start'], s['end'])],
                'todos': due, 'ofw': self._ofw_range(lo, hi, events),
                'spending': bank.spending(self.store, self.account, lo, (last - timedelta(days=1)).isoformat()),
                'journal': self.journal.outcomes(lo, hi)}

    # -- OurFamilyWizard ----------------------------------------------------------

    def ofw_status(self) -> dict[str, Any]:
        copy = self.store.ofw_calendar(self.account)
        me = self.store.get_setting(self.account, 'ofw_me')
        return {'connected': ofw.connected(), 'error': ofw.blocked() or (copy.error if copy else None),
                'synced_at': _iso(copy.synced_at) if copy else None, 'me': int(me) if me else None,
                'first': copy.first if copy else None, 'last': copy.last if copy else None,
                'skipped': copy.data['skipped'] if copy and copy.data else 0,
                'parents': ofw.parents(copy.data) if copy and copy.data else []}

    def _ofw_range(self, first: str, last: str, google: list[dict]) -> dict[str, Any]:
        """The stored copy over [first, last), without events that are on
        your Google Calendar too (it can be connected to OFW)."""
        copy = self.store.ofw_calendar(self.account)
        found = ofw.between(copy.data, first, last) if copy and copy.data else {'events': [], 'custody': []}
        mine = {(e['title'], e['start']) for e in google}
        found['events'] = [e for e in found['events'] if not (e['connected'] and (e['title'], e['start']) in mine)]
        return self.ofw_status() | found

    def ofw_sync(self) -> dict[str, Any]:
        ofw.sync(self.store, self.account)
        self.import_ofw_journal()
        return self.ofw_status()

    def bank_sync(self) -> dict[str, Any]:
        bank.sync(self.store, self.account)
        threading.Thread(target=bank.categorize, args=(self.store, self.account), daemon=True).start()
        return bank.status(self.store, self.account)

    def bank_category(self, body: dict) -> dict[str, Any]:
        """Your category for a payee: for all it was ever paid, and from now on."""
        title, category = body.get('title'), ' '.join(str(body.get('category') or '').lower().split())[:30]
        if not isinstance(title, str) or not title or not category:
            raise ValueError('a category needs a payee and a name')
        self.store.set_bank_category(self.account, bank.payee_key(title), category, yours=True)
        return {'category': category}

    def import_ofw_journal(self) -> None:
        """Copy in what you wrote in OFW's journal, and tag it. Raises OfwError."""
        def tag() -> None:
            try:
                for i in new:
                    self.journal.autotag({'id': i})
            except Exception as err:       # the local model is off, say
                log.warning('could not tag imported entries: %s', type(err).__name__)
        if new := ofw_journal.sync(self.store, self.account):
            threading.Thread(target=tag, daemon=True).start()

    def ofw_messages_sync(self) -> dict[str, Any]:
        ofw_messages.sync(self.store, self.account, texts=3)     # you're waiting: the rest come later
        return ofw_messages.status(self.store, self.account)

    def ofw_change(self, body: dict) -> dict[str, Any]:
        """create (fields), update (id, rev, fields) or delete (id, rev) an event."""
        op, fields = body.get('op'), body.get('fields')
        if op in ('create', 'update') and not isinstance(fields, dict):
            raise ValueError('fields are needed')
        if op == 'create':
            return ofw.create_event(self.store, self.account, fields, body.get('confirmed'))
        if op == 'update':
            return ofw.update_event(self.store, self.account, body.get('id'), body.get('rev'), fields,
                                    body.get('confirmed'))
        if op == 'delete':
            return ofw.delete_event(self.store, self.account, body.get('id'), body.get('rev'), body.get('confirmed'))
        raise ValueError('op must be create, update or delete')

    def ofw_me(self, body: dict) -> dict[str, Any]:
        """Which parent in the schedule you are."""
        if body.get('id') not in {p['id'] for p in self.ofw_status()['parents']}:
            raise ValueError('unknown parent')
        self.store.set_setting(self.account, 'ofw_me', str(body['id']))
        return {'ok': True}

    def _suggestions(self) -> list[dict[str, Any]]:
        """Dated summary items not on the calendar yet, newest summary's copy of each."""
        added = self.store.calendar_events(self.account)
        dismissed = self.store.dismissed_suggestions(self.account)
        seen, out = set(), []
        rows = self.store.summaries(self.account, limit=SUGGESTION_SUMMARIES)
        ids = {i for sm in rows for sec in ('act', 'read') for it in sm.content.get(sec, []) for i in it['message_ids']}
        done = self.store.done_ids(self.account, ids)
        for sm in rows:
            for section in ('act', 'read'):
                for index, item in enumerate(sm.content.get(section, [])):
                    if not item.get('start'):
                        continue
                    key = gcal.item_key(item)
                    if key in seen:
                        continue
                    seen.add(key)
                    if key in added or key in dismissed or all(i in done for i in item['message_ids']):
                        continue
                    out.append({'key': key, 'title': item['title'], 'start': item['start'], 'end': item.get('end'),
                                'note': item.get('note'), 'due': item.get('due'), 'section': section,
                                'ref': {'id': sm.id, 'section': section, 'index': index},
                                'message_ids': item['message_ids'], 'emails': item['emails']})
        return out

    def dismiss_suggestion(self, body: dict) -> dict[str, Any]:
        key = body.get('key')
        if not isinstance(key, str) or not key:
            raise ValueError('key is needed')
        self.store.dismiss_suggestion(self.account, key, dismissed=not body.get('undo'))
        return {'ok': True}

    # -- to-dos -------------------------------------------------------------------

    def todo_list(self) -> dict[str, Any]:
        items = self.todos.current()
        return {'todos': [todos.row(t) for t in items], 'emails': self.todos.emails(items),
                'priorities': list(todos.PRIORITIES)}

    def add_todo(self, body: dict) -> dict[str, Any]:
        """A to-do you typed, or one about an email (message_ids; its subject
        is the title if none is given)."""
        fields = {k: body[k] for k in ('title', 'notes', 'due', 'priority', 'tags', 'message_ids', 'parent_id')
                  if k in body}
        source = 'you'
        if fields.get('message_ids'):
            ids = fields['message_ids']
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                raise ValueError('message_ids must be a list of ids')
            if existing := self.todos.find_open(ids):
                return {'todo': todos.row(existing), 'existing': True}
            first = self._message(ids[0])
            fields.setdefault('title', f'Follow up: {first.subject or first.sender_email or "email"}')
            source = 'email'
        change = self.todos.apply('add', fields, source=source)
        return change.row() | {'todo': todos.row(self.store.get_todo(self.account, change.todo_id))}

    def add_summary_todos(self, body: dict) -> dict[str, Any]:
        """Summary items onto the to-do list: one (summary_id, section,
        index), or all of a section's open ones (no index). Items already
        on the list are skipped."""
        with self.store.ReadSession() as s:
            sm = s.get(Summary, body.get('summary_id'))
        section = body.get('section')
        if sm is None or sm.account != self.account or section not in ('act', 'read'):
            raise ValueError('unknown summary item')
        entries = sm.content[section]
        if body.get('index') is not None:
            try:
                entries = [entries[int(body['index'])]]
            except (IndexError, TypeError, ValueError):
                raise ValueError('unknown summary item') from None
        done = self.store.done_ids(self.account, {i for it in entries for i in it['message_ids']})
        on_list = self.store.open_todo_ids(self.account)
        added = []
        for item in entries:
            ids = item['message_ids']
            if any(i in on_list for i in ids) or (body.get('index') is None and all(i in done for i in ids)):
                continue
            change = self.todos.apply('add', {
                'title': item['title'], 'notes': ' · '.join(x for x in (item.get('note'), item.get('due')) if x),
                'due': item.get('start'), 'message_ids': ids}, source='summary')
            added.append(change.row())
            on_list.update({i: change.todo_id for i in ids})
        if added:
            threading.Thread(target=self._autotag_todos, args=([a['todo_id'] for a in added],), daemon=True).start()
        return {'added': added, 'todo_ids': {i: on_list[i] for it in entries for i in it['message_ids'] if i in on_list}}

    def _autotag_todos(self, ids: list[int]) -> None:
        try:
            for i in ids:
                self.autotag_todo(i)
        except Exception as err:       # the local model is off, say
            log.warning('could not tag to-dos: %s', type(err).__name__)

    def autotag_todo(self, todo_id: Any) -> dict[str, Any]:
        """Tag an untagged to-do like the journal does its entries: with one of
        your tags if the local model is sure, else it returns an idea."""
        t = self.store.get_todo(self.account, todo_id) if isinstance(todo_id, int) else None
        if t is None or t.tags or t.parent_id:
            return {'tags': t.tags if t else [], 'ideas': []}
        tags, ideas = self.journal.tags_for('\n'.join(x for x in (f'To-do: {t.title}', t.notes) if x))
        now = self.store.get_todo(self.account, todo_id)     # you may have changed it meanwhile
        if tags and now and not now.tags:
            self.store.update_todo(self.account, todo_id, tags=tags)
        return {'tags': tags, 'ideas': ideas}

    def change_todo(self, body: dict) -> dict[str, Any]:
        """update (fields), complete, reopen or delete one to-do."""
        change = self.todos.apply(body.get('op') or 'update', body.get('fields') or {}, body.get('id'))
        t = self.store.get_todo(self.account, change.todo_id) if change.todo_id else None
        return change.row() | {'todo': todos.row(t) if t else None}

    def save_journal(self, body: dict) -> dict[str, Any]:
        """Save a journal entry. One converted from an open to-do checks it off."""
        entry = self.journal.save(body)
        t = self.store.get_todo(self.account, body['todo_id']) if body.get('todo_id') and body.get('id') is None else None
        if t and t.status == 'open':
            entry['todo_token'] = self.todos.apply('complete', {}, t.id).token
        return entry

    def undo_todo(self, body: dict) -> dict[str, Any]:
        return self.todos.undo(str(body.get('token') or ''))

    def item(self, message_id: str) -> dict[str, Any]:
        """One email for the Ask panel: what it is, how it was triaged, and
        the notes and questions on its thread."""
        m = self._message(message_id)
        decisions = self.store.decisions_for(self.account, m.id)
        row = _decision_row(decisions[-1], m) if decisions else {
            'message_id': m.id, 'received': _received(m), 'sender': m.sender, 'sender_email': m.sender_email,
            'subject': m.subject, 'label': None, 'attention': m.attention, 'unread': m.unread}
        return {'email': row,
                'thread': len(self.store.thread_messages(self.account, m.thread_id)),
                'notes': [_note_row(n) for n in self.store.thread_notes(self.account, m.thread_id)],
                'models': ask.available(), 'default_model': ask.DEFAULT_MODEL}

    def notes(self, limit: int) -> dict[str, Any]:
        return {'notes': [_note_row(n) | {'subject': m.subject if m else None,
                                          'sender_email': m.sender_email if m else None}
                          for n, m in self.store.recent_notes(self.account, limit)],
                'models': [{'spec': spec, 'name': name} for spec, name in ask.MODELS]}

    def search(self, q: str, limit: int) -> dict[str, Any]:
        query = search.parse(q)
        if query.empty:
            raise ValueError('search for something')
        return {'results': self._search_rows(self.index.search(self.account, query, limit, newest=True))}

    def _search_rows(self, hits: list[tuple[Message, str | None]]) -> list[dict[str, Any]]:
        labels = self.store.latest_labels(self.account, [m.id for m, _ in hits])
        on_list = self.store.open_todo_ids(self.account)
        return [_search_row(m, snippet, labels.get(m.id)) | {'todo': on_list.get(m.id)} for m, snippet in hits]

    def _message(self, message_id: str) -> Message:
        m = self.store.get_message(self.account, message_id or '')
        if m is None:
            raise ValueError('unknown message')
        return m

    # -- writes -------------------------------------------------------------

    def add_note(self, body: dict) -> dict[str, Any]:
        text = (body.get('text') or '').strip()
        if not text:
            raise ValueError('write something')
        if len(text) > ask.MAX_QUESTION:
            raise ValueError(f'keep it under {ask.MAX_QUESTION} characters')
        m = self._message(body.get('message_id'))
        return _note_row(self.store.add_note(self.account, m, 'note', text))

    def ask(self, body: dict) -> dict[str, Any]:
        m = self._message(body.get('message_id'))
        return _note_row(ask.start(self.store, self.account, m, body.get('text') or '',
                                   body.get('model') or ask.DEFAULT_MODEL, self.models))

    def ask_mailbox(self, body: dict) -> dict[str, Any]:
        r = chat.answer(self.index, self.account, body.get('question') or '', body.get('history') or [],
                        body.get('model') or ask.DEFAULT_MODEL, self.models, self.todos)
        added = self.store.calendar_events(self.account)
        events = []
        for item in r.events:
            token = secrets.token_urlsafe(9)
            with self._proposals_lock:
                self._proposals[token] = item
                while len(self._proposals) > MAX_PROPOSALS:
                    self._proposals.popitem(last=False)
            event = added.get(gcal.item_key(item))
            events.append(item | {'proposal': token,
                                  'calendar': {'key': event.key, 'link': event.html_link} if event else None})
        return {'answer': r.answer, 'searches': r.searches, 'cited': r.cited, 'emails': self._search_rows(r.emails),
                'events': events, 'calendar_looked': r.calendar, 'tz': local_zone(),
                'todo_changes': r.todo_changes, 'todo_errors': r.todo_errors}

    def delete_note(self, body: dict) -> dict[str, Any]:
        if not self.store.delete_note(self.account, int(body.get('id') or 0)):
            raise ValueError('no such note')
        return {'ok': True}


    def attention(self, body: dict) -> dict[str, Any]:
        level = body.get('level')
        if level not in nodes.LEVELS:
            raise ValueError(f'level must be one of {", ".join(nodes.LEVELS)}')
        if self.store.get_message(self.account, body.get('message_id') or '') is None:
            raise ValueError('unknown message')
        self.store.set_attention(self.account, body['message_id'], level, 'user')
        self.on_change()   # a star it added may need taking back
        return {'ok': True}

    def write_summary(self) -> dict[str, Any]:
        """A summary now, covering the last day, new mail or not."""
        with self._summary_lock:
            self._write_summary()
        return _summary_row(self.store.summaries(self.account, limit=1)[0])

    def _write_summary(self) -> None:
        ofw.auto_sync(self.store, self.account)
        end = datetime.now(timezone.utc)
        summary.write_summary(self.store, self.account, 'manual', end - summary.PERIOD, end, self.models)

    def refresh_summary(self) -> dict[str, Any]:
        """Called as the page opens, then polled: writes a new summary in the
        background if there's mail it doesn't cover yet. Says 'running',
        'current', 'failed' (retried after SUMMARY_RETRY) or 'off' (no Claude)."""
        if not Models.configured('anthropic'):
            return {'status': 'off'}
        now = datetime.now(timezone.utc)
        if self._summary_failed and now - self._summary_failed[0] < SUMMARY_RETRY:
            return {'status': 'failed', 'error': self._summary_failed[1]}
        if not summary.stale(self.store, self.account, now):
            return {'status': 'current'}
        if not self._summary_lock.acquire(blocking=False):
            return {'status': 'running'}

        def write():
            try:
                self._write_summary()
                self._summary_failed = None
            except Exception as err:
                log.exception('summary failed')
                self._summary_failed = (datetime.now(timezone.utc), f'{type(err).__name__}: {err}')
            finally:
                self._summary_lock.release()
        threading.Thread(target=write, name='summary', daemon=True).start()
        return {'status': 'running'}

    def settings(self, body: dict) -> dict[str, Any]:
        allowed = {'label_creation': ('manual', 'auto'), 'star_act': ('on', 'off')}
        if 'tag_words' in body:
            words = str(body['tag_words'] or '').strip()[:4000]
            journal.tag_rules(words)     # raises if it can't be read
            self.store.set_setting(self.account, 'tag_words', words)
            return {'ok': True}
        changes = {k: v for k, v in body.items() if k in allowed}
        if not changes:
            raise ValueError(f'settings: {", ".join(allowed)}')
        for key, value in changes.items():
            if value not in allowed[key]:
                raise ValueError(f'{key} must be {" or ".join(allowed[key])}')
            self.store.set_setting(self.account, key, value)
        self.on_change()
        return {'ok': True}

def make_handler(api: Api, allowed_hosts: set[str]) -> type[BaseHTTPRequestHandler]:
    page = resources.files('gmail_assist').joinpath('dashboard.html').read_bytes()
    version = hashlib.sha256(page).hexdigest()[:12]     # so an open page can tell it's an old one

    class DashboardHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if not self._host_ok():
                return self._send(HTTPStatus.MISDIRECTED_REQUEST, {'error': 'unknown host'})
            url = urlparse(self.path)
            query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            if url.path == '/':
                return self._send(HTTPStatus.OK, page, 'text/html; charset=utf-8')
            if url.path == '/oauth/callback':
                return self._signin_callback(url.query)
            if url.path == '/api/journal/file':
                return self._send_file(query.get('id', ''))
            if url.path == '/api/map/tile':
                return self._send_tile(query)
            routes = {
                '/api/summary': api.summary,
                '/api/summaries': api.summaries,
                '/api/needs-you': api.needs_you,
                '/api/auth': lambda: api.auth_status() | {'page': version},
                '/api/tag-words': lambda: {'tag_words': api.store.get_setting(api.account, 'tag_words')},
                '/api/calendar/range': lambda: api.calendar_range(query.get('start', ''), query.get('end', '')),
                '/api/ofw': api.ofw_status,
                '/api/ofw/messages': lambda: ofw_messages.search(
                    api.store, api.account, query.get('q', ''), journal.checked_day(query.get('day', ''))),
                '/api/ofw/message': lambda: ofw_messages.read(api.store, api.account, query.get('id', '')),
                '/api/ofw/messages/status': lambda: ofw_messages.status(api.store, api.account),
                '/api/backup': lambda: backup.status(api.store, api.account),
                '/api/ofw/event': lambda: ofw.get_event(int(query.get('id', 0))),
                '/api/bank': lambda: bank.status(api.store, api.account),
                '/api/bank/purchases': lambda: {'transactions': api.journal.purchases(query.get('day', ''))},
                '/api/todos': api.todo_list,
                '/api/checklists': api.checklists.list,
                '/api/links': api.links.list,
                '/api/codes': lambda: {'codes': codes.recent(api.store, api.account)},
                '/api/journal': lambda: api.journal.day(query.get('day', '')),
                '/api/journal/all': lambda: api.journal.find(query.get('from', ''), query.get('to', '')),
                '/api/item': lambda: api.item(query.get('id', '')),
                '/api/notes': lambda: api.notes(min(int(query.get('limit', 200)), 1000)),
                '/api/search': lambda: api.search(query.get('q', ''), min(int(query.get('limit', 100)), 500)),
                '/api/find': lambda: find.find(api.store, api.account, api.journal.find()['entries'], query.get('q', '')),
                '/api/models': lambda: {'models': ask.available(), 'default_model': ask.DEFAULT_MODEL},
            }
            if url.path not in routes:
                return self._send(HTTPStatus.NOT_FOUND, {'error': 'not found'})
            self._run(routes[url.path])

        def do_POST(self):
            if not self._host_ok():
                return self._send(HTTPStatus.MISDIRECTED_REQUEST, {'error': 'unknown host'})
            if urlparse(self.path).path == '/api/journal/file':
                return self._upload()
            if (self.headers.get(CSRF_HEADER) != '1'
                    or not (self.headers.get('Content-Type') or '').startswith('application/json')):
                return self._send(HTTPStatus.FORBIDDEN, {'error': 'forbidden'})
            length = int(self.headers.get('Content-Length') or 0)
            if length > MAX_BODY:
                return self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {'error': 'too large'})
            try:
                body = json.loads(self.rfile.read(length) or b'{}')
            except ValueError:
                return self._send(HTTPStatus.BAD_REQUEST, {'error': 'bad JSON'})
            path = urlparse(self.path).path
            routes = {
                '/api/attention': lambda: api.attention(body),
                '/api/summaries': api.write_summary,
                '/api/summaries/refresh': api.refresh_summary,
                '/api/auth/start': lambda: api.start_signin(body),
                '/api/done': lambda: api.set_done(body),
                '/api/calendar': lambda: api.add_to_calendar(body),
                '/api/calendar/new': lambda: api.create_event(body),
                '/api/calendar/delete': lambda: api.delete_from_calendar(body),
                '/api/calendar/undo': lambda: api.remove_from_calendar(body),
                '/api/calendar/dismiss': lambda: api.dismiss_suggestion(body),
                '/api/ofw/sync': api.ofw_sync,
                '/api/ofw/messages/sync': api.ofw_messages_sync,
                '/api/bank/sync': api.bank_sync,
                '/api/ofw/change': lambda: api.ofw_change(body),
                '/api/ofw/me': lambda: api.ofw_me(body),
                '/api/todos': lambda: api.add_todo(body),
                '/api/todos/change': lambda: api.change_todo(body),
                '/api/todos/autotag': lambda: api.autotag_todo(body.get('id')),
                '/api/todos/undo': lambda: api.undo_todo(body),
                '/api/todos/from-summary': lambda: api.add_summary_todos(body),
                '/api/checklists/start': lambda: api.checklists.start(body),
                '/api/checklists/change': lambda: api.checklists.change(body),
                '/api/checklists/template': lambda: api.checklists.save_template(body),
                '/api/checklists/delete': lambda: api.checklists.delete(body),
                '/api/checklists/undo': lambda: api.checklists.undo(body),
                '/api/links': lambda: api.links.save(body),
                '/api/links/move': lambda: api.links.move(body),
                '/api/links/delete': lambda: api.links.delete(body),
                '/api/journal': lambda: api.save_journal(body),
                '/api/journal/tag': lambda: api.journal.tag(body),
                '/api/journal/link': lambda: api.journal.link(body),
                '/api/journal/autotag': lambda: api.journal.autotag(body),
                '/api/bank/category': lambda: api.bank_category(body),
                '/api/journal/delete': lambda: api.journal.delete(body),
                '/api/journal/undo': lambda: api.journal.undo(body),
                '/api/settings': lambda: api.settings(body),
                '/api/notes': lambda: api.add_note(body),
                '/api/notes/ask': lambda: api.ask(body),
                '/api/notes/delete': lambda: api.delete_note(body),
                '/api/search/ask': lambda: api.ask_mailbox(body),
            }
            if path not in routes:
                return self._send(HTTPStatus.NOT_FOUND, {'error': 'not found'})
            self._run(routes[path])

        def _upload(self) -> None:
            """A file for the journal: its bytes are the body, its name is in the query."""
            if self.headers.get(CSRF_HEADER) != '1':
                return self._send(HTTPStatus.FORBIDDEN, {'error': 'forbidden'})
            name = parse_qs(urlparse(self.path).query).get('name', [''])[-1]
            self._run(lambda: api.journal.upload(name, int(self.headers.get('Content-Length') or 0), self.rfile))

        def _send_tile(self, query: dict[str, str]) -> None:
            try:
                data = tiles.get(query.get('z', ''), query.get('x', ''), query.get('y', ''))
            except ValueError as err:
                return self._send(HTTPStatus.NOT_FOUND, {'error': str(err)})
            self.send_response(HTTPStatus.OK)
            self.send_header('Content-Type', 'image/png')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Cache-Control', 'private, max-age=604800')
            self.end_headers()
            self.wfile.write(data)

        def _send_file(self, file_id: str) -> None:
            found = api.journal.open_file(file_id)
            if found is None:
                return self._send(HTTPStatus.NOT_FOUND, {'error': 'that file is gone'})
            f, path = found
            inline = f.type in journal.INLINE
            self.send_response(HTTPStatus.OK)
            self.send_header('Content-Type', (f.type + ('; charset=utf-8' if f.type == 'text/plain' else ''))
                             if inline else 'application/octet-stream')
            self.send_header('Content-Length', str(f.size))
            self.send_header('Content-Disposition',
                             f"{'inline' if inline else 'attachment'}; filename*=UTF-8''{quote(f.name, safe='')}")
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            # The browsers' PDF viewers don't work in a sandbox.
            self.send_header('Content-Security-Policy', "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'"
                             + ('' if f.type == 'application/pdf' else '; sandbox'))
            self.send_header('Cache-Control', 'private, max-age=3600')
            self.end_headers()
            with path.open('rb') as src:
                shutil.copyfileobj(src, self.wfile)

        def _signin_callback(self, query: str) -> None:
            """Google sends the browser here after a sign-in; back to the page,
            which reports the result from the fragment."""
            try:
                result = f'ok:{api.signins.finish(query)}'
            except Exception as err:
                log.warning('dashboard sign-in failed: %s: %s', type(err).__name__, err)
                result = f'error:{err}'
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header('Location', f'/#signin={quote(result)}')
            self.send_header('Content-Length', '0')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()

        def _host_ok(self) -> bool:
            return (self.headers.get('Host') or '').lower() in allowed_hosts

        def _run(self, fn) -> None:
            try:
                result = fn()
            except (ValueError, KeyError) as err:
                # str() of a KeyError quotes its message; use the message itself.
                return self._send(HTTPStatus.BAD_REQUEST, {'error': str(err.args[0]) if err.args else str(err)})
            except Exception:
                log.exception('dashboard request failed: %s', self.path)
                return self._send(HTTPStatus.INTERNAL_SERVER_ERROR, {'error': 'server error'})
            self._send(HTTPStatus.OK, result)

        def _send(self, status: HTTPStatus, body, content_type: str = 'application/json') -> None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Content-Security-Policy',
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                             "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format, *args):
            log.debug(format, *args)

    return DashboardHandler


def start(account: str, db: Path | str | None = None, host: str = '127.0.0.1',
          port: int = PORT, on_change=None) -> ThreadingHTTPServer:
    """Serve the dashboard on a background thread; returns the server.
    `on_change` is called when you change an attention rating or a setting
    here, so serve can update Gmail (stars) now rather than at its next sync."""
    store = Store(db)
    store.seed_definitions(account, DEFINITIONS)
    names = {f'{host}:{port}', f'localhost:{port}', f'127.0.0.1:{port}'}
    if ts := tailnet_name():
        # tailscale serve passes the name on unchanged, with or without its port.
        names |= {ts.lower(), f'{ts.lower()}:443'}
    api = Api(store, account)
    api.on_change = on_change or (lambda: None)
    api.index.start()
    threading.Thread(target=bank.keep_synced, args=(store, account), name='bank', daemon=True).start()
    threading.Thread(target=ofw_messages.keep_synced, args=(store, account, api.import_ofw_journal), name='ofw-messages', daemon=True).start()
    server = ThreadingHTTPServer((host, port), make_handler(api, names))
    threading.Thread(target=server.serve_forever, name='dashboard', daemon=True).start()
    log.info('dashboard on http://%s:%d (tailnet: https://%s)', host, port, ts or '?')
    return server
