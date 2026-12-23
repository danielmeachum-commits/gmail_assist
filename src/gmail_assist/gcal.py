"""Add summary and chat items, and events you type, to Google Calendar, take them off again, and
read your events for the mailbox chat (agent/chat.py).

Uses the 'calendar' grant (calendar.events.owned): events on calendars you
own, nothing else (so not calendars only shared with you). Sign in once with `gmail-assist login calendar`. Every
call builds its own client, since googleapiclient clients aren't
thread-safe and the dashboard serves requests on several threads.
"""
import html
import re
from datetime import date, datetime, timedelta
from typing import Any

from googleapiclient.discovery import build

from gmail_assist.gmail.auth import get_credentials

CALENDAR = 'primary'
DEFAULT_LENGTH = timedelta(hours=1)
MAX_TITLE, MAX_LOCATION, MAX_NOTES = 200, 200, 4000
MAX_PREVIEW = 600


def item_key(item: dict) -> str:
    """Identifies a summary item across summaries (the dashboard uses the same).
    An event from the chat may come from no email; its title stands in."""
    return f"{','.join(item['message_ids']) or 'title:' + item['title']}@{item['start']}"


def key_message_ids(key: str) -> list[str]:
    """The email ids in an item_key."""
    ids = key.rsplit('@', 1)[0]
    return [] if ids.startswith('title:') else ids.split(',')


def gmail_url(message_id: str) -> str:
    return f'https://mail.google.com/mail/u/0/#all/{message_id}'


def event_body(item: dict, tz: str | None) -> dict:
    """A Calendar event for a summary item with a start (see summary.Item).
    All-day events end the day after their last day (Calendar's end is exclusive)."""
    start, end = item['start'], item.get('end')
    if len(start) == 10:
        last = date.fromisoformat(end or start)
        times = ({'date': start}, {'date': (last + timedelta(days=1)).isoformat()})
    else:
        until = end or (datetime.fromisoformat(start) + DEFAULT_LENGTH).isoformat(timespec='minutes')
        zone = {'timeZone': tz} if tz else {}
        times = ({'dateTime': f'{start}:00', **zone}, {'dateTime': f'{until}:00', **zone})
    links = '\n'.join(gmail_url(i) for i in item['message_ids'])
    return {
        'summary': item['title'],
        'description': f"{item.get('note') or ''}\n\n{links}".strip(),
        'start': times[0],
        'end': times[1],
        # Marks it as ours, should you ever want to find them all.
        'extendedProperties': {'private': {'gmail_assist': item_key(item)}},
    }


def _service():
    return build('calendar', 'v3', credentials=get_credentials('calendar', interactive=False),
                 cache_discovery=False)


def add_event(item: dict, tz: str | None) -> dict:
    """Create the event; returns Calendar's event resource (id, htmlLink, ...)."""
    return _service().events().insert(calendarId=CALENDAR, body=event_body(item, tz)).execute()


def checked(fields: dict[str, Any]) -> dict[str, str]:
    """An event typed in the dashboard, {title, start, end, location, notes},
    checked. Times are "2026-10-22T19:00", or "2026-10-22" all day with `end`
    the last day. (ofw.py uses this too.)"""
    texts = {k: fields.get(k) or '' for k in ('title', 'location', 'notes')}
    if not all(isinstance(v, str) for v in texts.values()):
        raise ValueError('title, location and notes must be text')
    texts = {k: v.strip() for k, v in texts.items()}
    if not texts['title']:
        raise ValueError('give it a title')
    for key, limit in (('title', MAX_TITLE), ('location', MAX_LOCATION), ('notes', MAX_NOTES)):
        if len(texts[key]) > limit:
            raise ValueError(f'keep the {key} under {limit} characters')
    start, end = fields.get('start'), fields.get('end')
    pattern = r'\d{4}-\d\d-\d\d(T\d\d:\d\d)?'
    try:
        if not re.fullmatch(pattern, start) or not re.fullmatch(pattern, end) or len(start) != len(end):
            raise ValueError
        a, b = datetime.fromisoformat(start), datetime.fromisoformat(end)
    except (TypeError, ValueError):
        raise ValueError('give it a start and an end') from None
    if b < a or (b == a and len(start) > 10):
        raise ValueError('it must end after it starts')
    return texts | {'start': start, 'end': end}


def create_event(fields: dict[str, Any], tz: str | None) -> dict:
    """Create an event you typed; returns Calendar's event resource."""
    e = checked(fields)
    body = event_body({'title': e['title'], 'start': e['start'], 'end': e['end'], 'note': e['notes'],
                       'message_ids': []}, tz)
    del body['extendedProperties']    # that mark is for events that came from email
    if e['location']:
        body['location'] = e['location']
    return _service().events().insert(calendarId=CALENDAR, body=body).execute()


def list_events(start: datetime, end: datetime, query: str | None = None, limit: int = 100) -> list[dict]:
    """Events overlapping [start, end) (zone-aware), soonest first, with
    recurring ones expanded; `query` matches their text as Calendar's search does."""
    events = _service().events()
    out, page = [], None
    while len(out) < limit:
        res = events.list(
            calendarId=CALENDAR, timeMin=start.isoformat(), timeMax=end.isoformat(), q=query or None,
            singleEvents=True, orderBy='startTime', maxResults=min(250, limit - len(out)), pageToken=page,
        ).execute()
        out += res.get('items', [])
        if not (page := res.get('nextPageToken')):
            break
    return out[:limit]


def local_times(event: dict) -> tuple[str, str]:
    """An event's start and end as this machine's wall-clock time, the way
    summary items have them: "2026-10-22T19:00", or "2026-10-22" all day
    (with the end then its last day, not Calendar's exclusive next day)."""
    start, end = event.get('start', {}), event.get('end', {})
    if 'date' in start:
        last = date.fromisoformat(end.get('date') or start['date']) - timedelta(days=1)
        return start['date'], max(last, date.fromisoformat(start['date'])).isoformat()
    a = datetime.fromisoformat(start['dateTime']).astimezone()
    b = datetime.fromisoformat(end.get('dateTime') or start['dateTime']).astimezone()
    return (a.replace(tzinfo=None).isoformat(timespec='minutes'),
            b.replace(tzinfo=None).isoformat(timespec='minutes'))


def preview(event: dict) -> str:
    """An event's description as short plain text (Calendar's can be HTML)."""
    text = re.sub(r'(?i)<br\s*/?>|</p>|</li>', '\n', event.get('description') or '')
    text = re.sub(r'\n\s*\n+', '\n\n', html.unescape(re.sub(r'<[^>]*>', '', text))).strip()
    return text if len(text) <= MAX_PREVIEW else text[:MAX_PREVIEW].rstrip() + '…'


def deletable(event: dict) -> bool:
    """Whether the dashboard may delete it: an ordinary event of your own
    with nobody else on it. The rest (invitations, birthdays) is left to
    Google Calendar, which can tell the other people."""
    return (bool((event.get('organizer') or {}).get('self')) and not event.get('attendees')
            and event.get('eventType', 'default') == 'default')


def get_event(event_id: str) -> dict:
    return _service().events().get(calendarId=CALENDAR, eventId=event_id).execute()


def delete_event(event_id: str) -> None:
    _service().events().delete(calendarId=CALENDAR, eventId=event_id).execute()
