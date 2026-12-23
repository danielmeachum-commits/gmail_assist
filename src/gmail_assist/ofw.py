"""Your OurFamilyWizard (OFW) calendar: the parenting schedule and events,
read into the local store, and events added, changed or removed from the
dashboard.

OFW has no public API, and its own export leaves the parenting schedule out.
This uses the requests OFW's website makes, so it can break when they change
it: anything that doesn't look as expected raises OfwError, and a sync that
fails keeps the last good copy.

It is deliberately narrow. The only requests made are signing in, reading the
calendar, and reading/creating/changing/deleting one event (see the paths
below). Never add /pub/v1/users/useraccountstatus: it updates the "last seen"
time your co-parent can see. Messages, expenses and journals aren't touched.

OFW is a record that can end up in court, and a shared event is on your
co-parent's calendar at once, so writes:
  - must say whether the event is private or shared, and shared ones need
    `confirmed` (the dashboard's review step);
  - are never retried by themselves if OFW didn't clearly answer
    (Unconfirmed): the event may be there already;
  - refuse to change an event that was edited in OFW since you opened it.
Repeating events and ones from connected calendars are read-only here.

Sign in with `gmail-assist login ofw`. The password is kept in
~/.config/gmail_assist/ofw.json (0600) with the last session token, which is
reused until OFW refuses it, so there are few sign-ins. OFW counts failed
sign-ins against the account: once one is refused, no more are tried until
you run login again.

Times are wall-clock times in the OFW account's zone, which is taken to be
this machine's, like everywhere else in the dashboard.
"""
import hashlib
import json
import logging
import os
import re
import threading
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

from gmail_assist.gmail.auth import _config_dir
from gmail_assist.store import Store

log = logging.getLogger(__name__)

BASE_URL = 'https://ofw.ourfamilywizard.com'
LOGIN_FORM, LOGIN = '/ofw/login.form', '/ofw/login'
CALENDAR = '/pub/v1/calendar/detailed'
EVENTS = '/pub/v3/events'
# The headers OFW's site sends; the version is theirs, not ours.
HEADERS = {'ofw-client': 'WebApplication', 'ofw-version': '1.0.0', 'Accept': 'application/json',
           'User-Agent': 'calendar-sync/1.0'}
TIMEOUT = 30.0
MAX_REDIRECTS = 5
WRONG = 'OurFamilyWizard did not accept the username or password. Run `gmail-assist login ofw`'
SYNC_BACK = timedelta(days=60)
SYNC_AHEAD = timedelta(days=365)
# Writing a summary syncs too, but not again this soon after the last try.
AUTO_INTERVAL = timedelta(minutes=15)
MAX_TITLE, MAX_LOCATION, MAX_NOTES = 200, 200, 4000

# One request at a time, whichever thread asks. Reentrant: a write syncs after.
_lock = threading.RLock()


class OfwError(ValueError):
    """Something to show in the dashboard."""


class NotConnected(OfwError):
    """No usable sign-in; needs `gmail-assist login ofw`."""


class Unconfirmed(OfwError):
    """A write whose outcome isn't known."""


# -- the sign-in ----------------------------------------------------------------

def _path():
    return _config_dir() / 'ofw.json'


def _load() -> dict[str, Any]:
    try:
        return json.loads(_path().read_text())
    except (OSError, ValueError):
        return {}


def _save(config: dict[str, Any]) -> None:
    _config_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = _path().with_suffix('.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump(config, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, _path())


def connected() -> bool:
    config = _load()
    return bool(config.get('password')) and not config.get('blocked')


def blocked() -> str | None:
    """Why signing in is stopped until you run login again, if it is."""
    return _load().get('blocked')


def _client(**kwargs) -> httpx.Client:
    # No redirects by themselves: the token and password only ever go to
    # BASE_URL (_sign_in follows the ones it can trust).
    return httpx.Client(base_url=BASE_URL, headers=HEADERS, timeout=TIMEOUT, follow_redirects=False, **kwargs)


class _Refused(OfwError):
    """OFW answered a sign-in, and it wasn't a yes: don't send it again."""


def _sign_in(username: str, password: str) -> str:
    """A session token. Raises _Refused if OFW turned the sign-in down, or
    plain OfwError if it couldn't be reached."""
    try:
        with _client() as http:
            http.get(LOGIN_FORM)     # sets the session cookie the form needs
            res = http.post(LOGIN, data={'submit': 'Sign In', '_eventId': 'submit',
                                         'username': username, 'password': password})
            # OFW may answer the form with a redirect to the real answer, which
            # its site follows. Do too, as a plain GET (so the password isn't
            # sent again) and only on the same host.
            for _ in range(MAX_REDIRECTS):
                if res.status_code not in (301, 302, 303) or not res.next_request:
                    break
                url = res.next_request.url
                log.info('ofw: sign-in redirected to %s%s', url.host, url.path)
                if (url.scheme, url.host, url.port) != (http.base_url.scheme, http.base_url.host, http.base_url.port):
                    raise _Refused(f'OurFamilyWizard sent the sign-in on to another site ({url.host}), which is not '
                                   'supported here')
                res = http.get(url)
    except httpx.HTTPError as err:
        raise OfwError(f'could not reach OurFamilyWizard ({type(err).__name__})') from None
    if res.status_code == 429 or res.status_code >= 500:
        raise OfwError(f'OurFamilyWizard is not taking sign-ins right now (HTTP {res.status_code})')
    if res.is_success and 'json' in res.headers.get('content-type', ''):
        try:
            answer = res.json()
        except ValueError:
            answer = None
        answer = answer if isinstance(answer, dict) else {}
        token = answer.get('auth')
        if isinstance(token, str) and token:
            log.info('signed in to OurFamilyWizard')
            return token
        log.warning('ofw: sign-in answer had no token, only: %s', ', '.join(sorted(answer)) or 'nothing')
        # What its site takes as a wrong username or password.
        if str(answer.get('redirectUrl') or answer.get('url') or '').split('?')[0].endswith('/login'):
            raise _Refused(WRONG)
        raise _Refused('OurFamilyWizard wants another step to sign in (a code, or a locked account). '
                       'Sign in on its website, then run `gmail-assist login ofw`')
    if res.status_code == 401 and res.request.method == 'POST':
        raise _Refused(WRONG)
    # A page instead of an answer: usually its login page again, but don't
    # claim the password is wrong when OFW didn't say so.
    raise _Refused(f'OurFamilyWizard did not sign you in (HTTP {res.status_code} from {res.url.path}). That can be a '
                   'wrong username or password, or a change on its side. Check that you can sign in on its website, '
                   'then run `gmail-assist login ofw`')


def connect(username: str, password: str) -> None:
    """Sign in and, if that works, keep the sign-in."""
    with _lock:
        token = _sign_in(username, password)
        _save({'username': username, 'password': password, 'token': token})


def _token(renew: str | None = None) -> str:
    """The saved token, or a new one if there's none or it's `renew`, the
    one OFW just refused."""
    config = _load()
    if not config.get('password'):
        raise NotConnected('OurFamilyWizard is not connected: run `gmail-assist login ofw` on the server')
    if config.get('blocked'):
        raise NotConnected(config['blocked'])
    if (token := config.get('token')) and token != renew:
        return token
    try:
        config['token'] = _sign_in(config['username'], config['password'])
    except _Refused as err:
        config.pop('token', None)
        config['blocked'] = str(err)
        _save(config)
        raise NotConnected(str(err)) from None
    _save(config)
    return config['token']


def _request(method: str, path: str, **kwargs) -> Any:
    """One API call; returns its JSON (None if it has none). A 401 is
    answered before anything is done, so that alone is tried again, once."""
    write = method != 'GET'
    unsure = ('OurFamilyWizard did not confirm that. It may have gone through: sync and check the calendar '
              'before trying again')
    with _lock:
        token = _token()
        with _client() as http:
            for attempt in (1, 2):
                try:
                    res = http.request(method, path, headers={'Authorization': f'Bearer {token}'}, **kwargs)
                except httpx.ConnectError:
                    raise OfwError('could not reach OurFamilyWizard') from None
                except httpx.HTTPError as err:
                    if write:
                        raise Unconfirmed(unsure) from None
                    raise OfwError(f'OurFamilyWizard did not answer ({type(err).__name__})') from None
                if res.status_code != 401 or attempt == 2:
                    break
                token = _token(renew=token)
    log.info('ofw: %s %s -> %d', method, path, res.status_code)
    if res.status_code == 401:
        raise OfwError('OurFamilyWizard refused a fresh sign-in; try again later')
    if res.status_code == 404:
        raise OfwError('that is not in OurFamilyWizard any more; sync to update')
    if res.status_code == 429:
        raise OfwError('OurFamilyWizard says there were too many requests; try again later')
    if res.status_code >= 500 and write:
        raise Unconfirmed(unsure)
    if not res.is_success:
        raise OfwError(f'OurFamilyWizard refused that (HTTP {res.status_code}{_said(res)})')
    if not res.content:
        return None
    try:
        return res.json()
    except ValueError:
        if write:
            raise Unconfirmed(unsure) from None
        raise OfwError('OurFamilyWizard sent something unexpected; its website may have changed') from None


def _said(res: httpx.Response) -> str:
    try:
        message = res.json().get('message')
    except (ValueError, AttributeError):
        return ''
    return f': {message[:200]}' if isinstance(message, str) and message else ''


# -- reading the calendar ---------------------------------------------------------

def _wall(value: Any) -> datetime | None:
    """{'dateTime': '2026-06-10T17:00:00'} as a naive local time."""
    text = value.get('dateTime') if isinstance(value, dict) else None
    try:
        t = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return t.astimezone().replace(tzinfo=None) if t.tzinfo else t


def _parent(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict) or not isinstance(value.get('userId'), int):
        return None
    return {'id': value['userId'], 'name': str(value.get('name') or '').strip() or f'Parent {value["userId"]}'}


def _stamp(t: datetime) -> str:
    return t.isoformat(timespec='minutes')


def _text(value: Any) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def parse_calendar(data: Any) -> dict[str, Any]:
    """OFW's calendar as {'events', 'custody', 'skipped'}. Times are the
    dashboard's: "2026-10-22T19:00", or "2026-10-22" all day with `end` the
    last day.

    Custody comes as handoffs ('TRANSITION'), each with a time, who had the
    kids and who has them next; a period runs to the next handoff. The first
    and last are not handoffs but the edges of what was asked for, with no
    parent before or after. Handoffs that contradict each other leave a gap
    (counted in skipped) rather than a guess."""
    rows = data.get('calendarItems') if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise OfwError('OurFamilyWizard sent something unexpected; its website may have changed')
    events, handoffs, skipped, seen = [], [], 0, set()
    for row in rows:
        kind = row.get('type') if isinstance(row, dict) else None
        if kind in ('SCHEDULE', 'JOURNAL'):    # JOURNAL: a day has journal entries
            continue
        start = _wall(row.get('startDate')) if isinstance(row, dict) else None
        if kind == 'TRANSITION' and start:
            handoffs.append((start, _parent(row.get('transitionStartParent')), _parent(row.get('transitionEndParent'))))
            continue
        end = _wall(row.get('endDate')) if isinstance(row, dict) else None
        if kind not in ('EVENT', 'CONNECTED_EVENT') or not start or not end or not isinstance(row.get('id'), int):
            skipped += 1
            continue
        if row.get('allDay') is True:
            a, b = start.date().isoformat(), end.date().isoformat()   # the times are filler
        else:
            a, b = _stamp(start), _stamp(end)
        if b < a:
            skipped += 1
            continue
        key = (kind, row['id'], a, row.get('connectedCalendarSubscriptionId'))
        if key in seen:
            continue
        seen.add(key)
        repeating = row.get('repeating') is True
        events.append({'id': row['id'], 'title': _text(row.get('title')) or '(no title)', 'start': a, 'end': b,
                       'location': _text(row.get('location')), 'repeating': repeating,
                       'connected': kind == 'CONNECTED_EVENT',
                       'editable': kind == 'EVENT' and not repeating})
    handoffs.sort(key=lambda h: h[0])
    custody = []
    for i, (at, before, after) in enumerate(handoffs):
        if after is None:
            continue
        following = handoffs[i + 1] if i + 1 < len(handoffs) else None
        if following is None or (following[1] and following[1]['id'] != after['id']):
            skipped += 1
            continue
        if following[0] <= at:
            continue
        custody.append({'parent': after['id'], 'name': after['name'], 'start': _stamp(at), 'end': _stamp(following[0]),
                        # Really starts before, or ends after, what was synced.
                        'open_start': before is None, 'open_end': following[2] is None})
    events.sort(key=lambda e: e['start'])
    return {'events': events, 'custody': custody, 'skipped': skipped}


def sync(store: Store, account: str) -> None:
    """Replace the stored copy with OFW's calendar now. If that fails the old
    copy stays, with the error beside it."""
    first, last = date.today() - SYNC_BACK, date.today() + SYNC_AHEAD
    with _lock:
        try:
            data = parse_calendar(_request('GET', CALENDAR, params={'startDate': first.isoformat(),
                                                                    'endDate': last.isoformat()}))
        except OfwError as err:
            store.ofw_sync_failed(account, str(err))
            raise
        store.save_ofw_calendar(account, first.isoformat(), last.isoformat(), data)
    if data['skipped']:
        log.warning('ofw: %d calendar item(s) could not be read', data['skipped'])
    log.info('ofw: synced %d events, %d custody periods', len(data['events']), len(data['custody']))


def auto_sync(store: Store, account: str) -> None:
    """The sync that comes with writing a summary: skipped if not connected
    or just tried, and never raises."""
    if not connected():
        return
    last = store.ofw_calendar(account)
    if last and datetime.now(timezone.utc) - last.tried_at.replace(tzinfo=timezone.utc) < AUTO_INTERVAL:
        return
    try:
        sync(store, account)
    except OfwError as err:
        log.warning('ofw sync failed: %s', err)
    except Exception:
        log.exception('ofw sync failed')


# -- one event ----------------------------------------------------------------------

def _detail(event_id: Any) -> dict[str, Any]:
    if not isinstance(event_id, int) or isinstance(event_id, bool) or event_id <= 0:
        raise OfwError('unknown event')
    d = _request('GET', f'{EVENTS}/{event_id}')
    if (not isinstance(d, dict) or not isinstance(d.get('publicFlag'), bool) or not isinstance(d.get('allDay'), bool)
            or not _wall(d.get('startDate')) or not _wall(d.get('endDate'))):
        raise OfwError('OurFamilyWizard sent something unexpected; its website may have changed')
    return d


def _view(event_id: int, d: dict[str, Any]) -> dict[str, Any]:
    """An event's detail for the dashboard. `rev` changes when it does."""
    start, end = _wall(d['startDate']), _wall(d['endDate'])
    show = (lambda t: t.date().isoformat()) if d['allDay'] else _stamp
    view = {'id': event_id, 'title': d.get('title') or '', 'start': show(start), 'end': show(end),
            'location': d.get('location') or '', 'notes': d.get('notes') or '', 'shared': d['publicFlag'],
            'children': [str(c.get('name') or '') for c in d.get('children') or [] if isinstance(c, dict)]}
    return view | {'rev': hashlib.sha256(json.dumps(view, sort_keys=True).encode()).hexdigest()[:16]}


def get_event(event_id: Any) -> dict[str, Any]:
    return _view(event_id, _detail(event_id))


def _payload(fields: dict[str, Any]) -> dict[str, Any]:
    """OFW's form for an event, from the dashboard's {title, start, end,
    location, notes, shared}, checked."""
    texts = {k: fields.get(k) or '' for k in ('title', 'location', 'notes')}
    if not all(isinstance(v, str) for v in texts.values()):
        raise OfwError('title, location and notes must be text')
    texts = {k: v.strip() for k, v in texts.items()}
    if not texts['title']:
        raise OfwError('give it a title')
    for key, limit in (('title', MAX_TITLE), ('location', MAX_LOCATION), ('notes', MAX_NOTES)):
        if len(texts[key]) > limit:
            raise OfwError(f'keep the {key} under {limit} characters')
    if not isinstance(fields.get('shared'), bool):
        raise OfwError('choose who can see it: only you, or your co-parent too')
    start, end = fields.get('start'), fields.get('end')
    pattern = r'\d{4}-\d\d-\d\d(T\d\d:\d\d)?'
    try:
        if not re.fullmatch(pattern, start) or not re.fullmatch(pattern, end) or len(start) != len(end):
            raise ValueError
        a, b = datetime.fromisoformat(start), datetime.fromisoformat(end)
    except (TypeError, ValueError):
        raise OfwError('give it a start and an end') from None
    all_day = len(start) == 10
    if b < a or (b == a and not all_day):
        raise OfwError('it must end after it starts')
    return {'title': texts['title'], 'startDate': start[:10], 'endDate': end[:10],
            # OFW's form always sends times; it ignores these for all-day events.
            'startTime': '01:00' if all_day else start[11:], 'endTime': '02:00' if all_day else end[11:],
            'allDay': all_day, 'publicFlag': fields['shared'],
            'location': texts['location'], 'notes': texts['notes']}


def _need_confirmed(shared: bool, confirmed: Any) -> None:
    if shared and confirmed is not True:
        raise OfwError('your co-parent can see this event: review and confirm the change first')


def _after_write(store: Store, account: str) -> str | None:
    """Sync so the dashboard shows the write; returns a warning if that failed."""
    try:
        sync(store, account)
        return None
    except OfwError as err:
        return f'Saved in OurFamilyWizard, but the calendar here could not be refreshed: {err}'


def create_event(store: Store, account: str, fields: dict[str, Any], confirmed: Any) -> dict[str, Any]:
    payload = _payload(fields)
    _need_confirmed(payload['publicFlag'], confirmed)
    payload = {k: v for k, v in payload.items() if v != ''}
    with _lock:
        made = _request('POST', EVENTS, json=payload)
        if not isinstance(made, dict) or not isinstance(made.get('eventRecurrenceId'), int):
            raise Unconfirmed('OurFamilyWizard answered unexpectedly. The event may be there: sync and check before '
                              'trying again')
        log.info('ofw: created a %s event', 'shared' if payload['publicFlag'] else 'private')
        return {'id': made['eventRecurrenceId'], 'warning': _after_write(store, account)}


def _editable(store: Store, account: str, event_id: Any, rev: Any) -> dict[str, Any]:
    """The event's detail, if it may be changed here and is still as you saw it."""
    snapshot = store.ofw_calendar(account)
    known = [e for e in (snapshot.data['events'] if snapshot and snapshot.data else [])
             if e['id'] == event_id and not e['connected']]
    if not known:
        raise OfwError('unknown event; sync and try again')
    if not all(e['editable'] for e in known):
        raise OfwError('repeating events can only be changed in OurFamilyWizard itself')
    d = _detail(event_id)
    if _view(event_id, d)['rev'] != rev:
        raise OfwError('that event was changed in OurFamilyWizard since you opened it; open it again')
    return d


def update_event(store: Store, account: str, event_id: Any, rev: Any, fields: dict[str, Any],
                 confirmed: Any) -> dict[str, Any]:
    payload = _payload(fields)
    with _lock:
        d = _editable(store, account, event_id, rev)
        # Hiding a shared event is a change they can see, too.
        _need_confirmed(d['publicFlag'] or payload['publicFlag'], confirmed)
        # A PUT replaces the whole event: carry over what isn't edited here.
        for key in ('location', 'notes'):
            if not payload[key] and not d.get(key):
                del payload[key]
        if d.get('reminderMinutes') is not None:
            payload['reminderMinutes'] = str(d['reminderMinutes'])
        if children := [c['userId'] for c in d.get('children') or [] if isinstance(c, dict) and 'userId' in c]:
            payload['children'] = children
        for key in ('eventParent', 'dropOffParent', 'pickUpParent'):
            if isinstance(d.get(key), dict) and d[key].get('userId'):
                payload[f'{key}Id'] = str(d[key]['userId'])
        _request('PUT', f'{EVENTS}/{event_id}', json=payload)
        # The answer to a PUT says little: read it back and compare.
        try:
            now = get_event(event_id)
        except OfwError:
            raise Unconfirmed('OurFamilyWizard took the change, but it could not be read back to check it. Sync '
                              'and look before trying again') from None
        wrong = [k for k in ('title', 'start', 'end', 'location', 'notes')
                 if now[k].strip() != (fields.get(k) or '').strip()]
        if now['shared'] != payload['publicFlag']:
            wrong.append('who can see it')
        log.info('ofw: changed an event')
        warning = _after_write(store, account)
        if wrong:
            warning = f'OurFamilyWizard kept something different for: {", ".join(wrong)}. Check the event'
        return {'id': event_id, 'warning': warning}


def delete_event(store: Store, account: str, event_id: Any, rev: Any, confirmed: Any) -> dict[str, Any]:
    with _lock:
        d = _editable(store, account, event_id, rev)
        _need_confirmed(d['publicFlag'], confirmed)
        _request('DELETE', f'{EVENTS}/{event_id}', params={'includeFuture': 'false'})
        log.info('ofw: deleted an event')
        return {'ok': True, 'warning': _after_write(store, account)}


# -- the stored copy, for the dashboard and the chat ------------------------------------

def parents(data: dict[str, Any]) -> list[dict[str, Any]]:
    """The parents named in the schedule, to pick yourself from."""
    return [{'id': i, 'name': n} for i, n in sorted({c['parent']: c['name'] for c in data['custody']}.items())]


def between(data: dict[str, Any], first: str, last: str) -> dict[str, Any]:
    """What of a stored copy touches the days [first, last)."""
    def touches(x):
        return x['start'][:10] < last and x['end'][:10] >= first and not (
            x['end'].endswith('T00:00') and x['end'][:10] == first and x['start'] < x['end'])
    return {k: [x for x in data[k] if touches(x)] for k in ('events', 'custody')}


def as_text(data: dict[str, Any], me: str) -> str:
    """Events and custody as lines for a model."""
    def when(x):
        a, b = datetime.fromisoformat(x['start']), datetime.fromisoformat(x['end'])
        if len(x['start']) == 10:
            return f'{a:%a %b %d %Y}' + (f' to {b:%a %b %d}' if b > a else '') + ', all day'
        return f'{a:%a %b %d %Y %H:%M} to {b:%a %b %d %H:%M}'
    lines = [f'- {when(c)}: kids with {"them (this person)" if str(c["parent"]) == me else c["name"]}'
             for c in data['custody']]
    lines += [f'- {when(e)}: {e["title"]}' + (f' @ {e["location"]}' if e['location'] else '') for e in data['events']]
    return '\n'.join(lines) or '(nothing)'
