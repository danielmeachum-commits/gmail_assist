"""The entries you write in OurFamilyWizard's journal (check-ins and moments),
copied into the dashboard's journal. Read-only: nothing is written to OFW.

Your co-parent's shared entries must never be asked for: OFW stamps an entry
"First Previewed" when it's merely in a list you load, and they can see that.
So the one request made (GET JOURNALS) always has `userIds` set to you, which
OFW's own site uses as its filter by author. If anything by someone else ever
comes back, nothing is saved and no more is asked until the server restarts.
Never call it without userIds, and never ask for a single entry.

An imported entry keeps what OFW has in data['ofw_entry'], which isn't
editable here; its text, tags and links are yours. If you change the entry in
OFW the copy follows. One you delete here stays deleted (SKIPPED).
"""
import json
import logging
import threading
from typing import Any

from gmail_assist import ofw
from gmail_assist.store import Store

log = logging.getLogger(__name__)

JOURNALS = '/pub/v1/journals'
PAGE, MAX_PAGES = 50, 100
KINDS = {'CHECKIN': 'checkin', 'JOURNAL': 'note'}     # OFW calls the second a moment
SKIPPED = 'ofw_journal_skipped'

_lock = threading.Lock()
_stopped: str | None = None


def _point(place: dict[str, Any]) -> list[float] | None:
    """[latitude, longitude]"""
    try:
        lat, lon = float(place['latitude']), float(place['longitude'])
    except (KeyError, TypeError, ValueError):
        return None
    return [lat, lon] if -85 <= lat <= 85 and -180 <= lon <= 180 and (lat, lon) != (0, 0) else None


def _parse(row: Any, me: int) -> dict[str, Any] | None:
    """{'day', 'at', 'kind', 'entry'}, or None if it isn't understood."""
    kind = KINDS.get(row.get('type')) if isinstance(row, dict) else None
    at, made = (ofw._wall(row.get(k)) for k in ('date', 'createdDateTime')) if kind else (None, None)
    if not at or type(row.get('id')) is not int:
        return None
    day = at.date().isoformat()
    # A moment has only a date: use when it was written, if that was the same day.
    clock = at if (at.hour, at.minute) != (0, 0) else made if made and made.date() == at.date() else None
    place = row.get('location') if isinstance(row.get('location'), dict) else {}
    name, address = (str(place.get(k) or '').strip() for k in ('label', 'formattedAddress'))
    files = [str(f.get('fileName') or f.get('label') or 'file') for f in row.get('attachments') or [] if isinstance(f, dict)]
    return {'day': day, 'at': f'{clock:%H:%M}' if clock else None, 'kind': kind, 'entry': {
        'id': row['id'], 'text': str(row.get('note') or '').replace('\r\n', '\n').strip(), 'shared': row.get('shared') is True,
        'written': made.isoformat(timespec='minutes') if made else None,
        'place': name or address or None, 'address': address if name and address != name else None,
        'point': _point(place), 'files': files}}


def _fetch(me: int) -> list[dict[str, Any]]:
    global _stopped
    out = []
    for page in range(MAX_PAGES):
        data = ofw._request('GET', JOURNALS, params={'start': page * PAGE + 1, 'max': PAGE, 'userIds': me})
        rows = data.get('data') if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ofw.OfwError('OurFamilyWizard sent something unexpected; its website may have changed')
        if any(not isinstance(r, dict) or (r.get('author') or {}).get('userId') != me for r in rows):
            _stopped = 'Reading the OFW journal is stopped: it returned entries that are not yours'
            log.error('ofw: the journal list had entries by someone else; it is not asked for again')
            raise ofw.OfwError(_stopped)
        out += [p for r in rows if (p := _parse(r, me))]
        if len(rows) < PAGE or (data.get('metadata') or {}).get('last') is True:
            break
    return out


def _skipped(store: Store, account: str) -> set[int]:
    return set(json.loads(store.get_setting(account, SKIPPED) or '[]'))


def skip(store: Store, account: str, entry_id: int, on: bool = True) -> None:
    """Don't import this one (again), because you deleted it here; or do, after Undo."""
    with _lock:
        ids = _skipped(store, account)
        store.set_setting(account, SKIPPED, json.dumps(sorted(ids | {entry_id} if on else ids - {entry_id})))


def sync(store: Store, account: str) -> list[int]:
    """Import what's new or changed; returns the new entries' ids here."""
    if _stopped:
        raise ofw.OfwError(_stopped)
    me = store.get_setting(account, 'ofw_me')
    if not me:
        raise ofw.OfwError('say which parent you are in Settings, so only your own OFW journal entries are read')
    found = _fetch(int(me))
    new = []
    with _lock:
        skipped = _skipped(store, account)
        have = {e.data['ofw_entry']['id']: e for e in store.journal(account, None, None) if e.data.get('ofw_entry')}
        for f in found:
            entry, old = f['entry'], have.get(f['entry']['id'])
            if old:
                if old.data['ofw_entry'] != entry:
                    store.patch_journal(account, old.id, {'ofw_entry': entry})
            elif entry['id'] not in skipped:
                data = {'tags': [], 'ofw_entry': entry} | ({'mood': None} if f['kind'] == 'checkin' else {})
                new.append(store.add_journal(account, day=f['day'], at=f['at'], kind=f['kind'], ref=None, text='', data=data).id)
    if new:
        log.info('ofw: %d new journal entries', len(new))
    return new
