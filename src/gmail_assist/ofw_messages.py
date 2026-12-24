"""A read-only copy of your OurFamilyWizard messages, so journal entries can
point at the exact one.

OFW stamps a message with the time you first opened it, your co-parent can see
that time, and it can't be undone. Asking for one message's text is what opens
it; listing a folder doesn't. So the text is only ever asked for when that
can't be the first time (_may_open): you sent it, or OFW's own list says
`read: true`. Of any other message only the subject, sender and time are kept,
not the preview the list has. If a fetch ever looks like it did open one, no
more are made until the server restarts.

Nothing here sends, replies, files, marks or deletes: the only requests are
the two GETs below and the folder list. The copy keeps a message even if it
later goes from OFW. It's private like the journal: the chat, the summaries
and Claude don't see it.
"""
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from gmail_assist import ofw
from gmail_assist.store import OfwMessage, Store

log = logging.getLogger(__name__)

FOLDERS, MESSAGES = '/pub/v1/messageFolders', '/pub/v3/messages'
KEPT = {'INBOX': 'inbox', 'SENT_MESSAGES': 'sent'}
PAGE, MAX_PAGES = 50, 200
PAUSE_S = 1.0                  # between requests, to go easy on their site
BODIES = 40                    # texts per round
SYNC_EVERY, CHECK_EVERY_S = timedelta(hours=3), 600
AGAIN = timedelta(days=30)     # how long to keep looking for when a sent one was viewed
STATE = 'ofw_messages'

_lock = threading.Lock()
_stopped: str | None = None


def _may_open(m: OfwMessage) -> bool:
    return m.folder == 'sent' or (m.folder == 'inbox' and m.read is True)


def _time(value: Any) -> str | None:
    at = ofw._wall(value)
    return at.isoformat(timespec='seconds') if at else None


def _name(value: Any) -> str:
    return str(value.get('name') or '').strip() if isinstance(value, dict) else ''


def _recipients(row: dict[str, Any]) -> list[dict[str, Any]]:
    return [{'name': _name(r.get('user')), 'viewed': _time(r.get('viewed'))}
            for r in row.get('recipients') or [] if isinstance(r, dict)]


def _listed(row: Any, folder: str) -> dict[str, Any] | None:
    if not isinstance(row, dict) or type(row.get('id')) is not int or row.get('draft') is True or not _time(row.get('date')):
        return None
    return {'id': row['id'], 'folder': folder, 'subject': str(row.get('subject') or '').strip() or '(no subject)',
            'sender': _name(row.get('author')), 'recipients': _recipients(row), 'sent': _time(row['date']),
            # Only a clear yes counts: anything else is treated as not opened.
            'read': row.get('read') is True, 'files': row['files'] if type(row.get('files')) is int else 0}


def _open(store: Store, account: str, m: OfwMessage) -> None:
    global _stopped
    if _stopped:
        raise ofw.OfwError(_stopped)
    if not _may_open(m):
        raise ofw.OfwError('that message is not opened yet: read it in OurFamilyWizard first')
    before = datetime.now() - timedelta(seconds=2)
    d = ofw._request('GET', f'{MESSAGES}/{m.id}')
    if not isinstance(d, dict) or d.get('id') != m.id or not isinstance(d.get('body'), str):
        raise ofw.OfwError('OurFamilyWizard sent something unexpected; its website may have changed')
    recipients = _recipients(d)
    store.save_ofw_message_text(account, m.id, d['body'].replace('\r\n', '\n').strip(), recipients)
    if m.folder == 'inbox' and any(r['viewed'] and datetime.fromisoformat(r['viewed']) >= before for r in recipients):
        _stopped = ('Reading message texts is stopped: OurFamilyWizard may have counted one as opened just now '
                    f'(“{m.subject}”)')
        log.error('ofw: message %d looks first viewed by our own request; no more texts are read', m.id)
        raise ofw.OfwError(_stopped)


def _read_list(store: Store, account: str) -> int:
    folders = ofw._request('GET', FOLDERS, params={'includeFolderCounts': 'true'})
    rows = folders.get('systemFolders') if isinstance(folders, dict) else None
    ids = {KEPT[f['folderType']]: f['id'] for f in rows or [] if isinstance(f, dict) and f.get('folderType') in KEPT}
    if len(ids) != len(KEPT):
        raise ofw.OfwError('OurFamilyWizard sent something unexpected; its website may have changed')
    new = 0
    for folder, folder_id in ids.items():
        complete = store.get_setting(account, f'{STATE}_{folder}') == 'complete'
        for page in range(1, MAX_PAGES + 1):
            time.sleep(PAUSE_S)
            data = ofw._request('GET', MESSAGES, params={'folders': folder_id, 'page': page, 'size': PAGE,
                                                         'sort': 'date', 'sortDirection': 'desc'})
            if not isinstance(data, dict) or not isinstance(data.get('data'), list):
                raise ofw.OfwError('OurFamilyWizard sent something unexpected; its website may have changed')
            found = [m for r in data['data'] if (m := _listed(r, folder))]
            added = store.save_ofw_messages(account, found)
            new += added
            last = len(data['data']) < PAGE or (data.get('metadata') or {}).get('last') is True
            if last:
                store.set_setting(account, f'{STATE}_{folder}', 'complete')
            # Once all of it has been read, stop where it's all known, and nothing there was still unopened.
            if last or (complete and not added and all(m['read'] for m in found)):
                break
    return new


def _read_texts(store: Store, account: str, limit: int) -> int:
    since = (datetime.now() - AGAIN).isoformat(timespec='seconds')
    todo = [m for m in store.ofw_messages_to_open(account, since) if _may_open(m)][:limit]
    for m in todo:
        time.sleep(PAUSE_S)
        _open(store, account, m)
    return len(todo)


def _state(store: Store, account: str) -> dict[str, Any]:
    try:
        return json.loads(store.get_setting(account, STATE) or '{}')
    except ValueError:
        return {}


def sync(store: Store, account: str, listing: bool = True, texts: int = BODIES) -> None:
    """Read what's new, and up to `texts` of those still missing."""
    with _lock:
        state, now = _state(store, account), datetime.now(timezone.utc).isoformat()
        state['tried_at'] = now
        try:
            new = _read_list(store, account) if listing else 0
            if listing:
                state['synced_at'] = now
            count = _read_texts(store, account, texts)
            state['error'] = None
        except ofw.OfwError as err:
            state['error'] = str(err)
            raise
        finally:
            store.set_setting(account, STATE, json.dumps(state))
    if new or count:
        log.info('ofw: %d new message(s), %d text(s) read', new, count)


def keep_synced(store: Store, account: str, also: Callable[[], None]) -> None:
    """Runs forever: the list every SYNC_EVERY, and `also` then; missing texts in between."""
    also_at = None
    while True:
        try:
            if ofw.connected() and (also_at is None or datetime.now() - also_at >= SYNC_EVERY):
                also_at = datetime.now()
                also()
        except ofw.OfwError as err:
            log.warning('ofw journal: %s', err)
        except Exception:
            log.exception('ofw journal failed')
        try:
            if ofw.connected() and not _stopped:
                tried = _state(store, account).get('synced_at')
                due = tried is None or datetime.now(timezone.utc) - datetime.fromisoformat(tried) >= SYNC_EVERY
                missing = any(m.body is None and _may_open(m) for m in store.ofw_messages_to_open(account, '9999'))
                if due or missing:
                    sync(store, account, listing=due)
        except ofw.OfwError as err:
            log.warning('ofw messages: %s', err)
        except Exception:
            log.exception('ofw messages failed')
        time.sleep(CHECK_EVERY_S)


# -- for the dashboard ------------------------------------------------------------------

def row(m: OfwMessage) -> dict[str, Any]:
    return {'id': str(m.id), 'folder': m.folder, 'subject': m.subject, 'sender': m.sender, 'sent': m.sent,
            'recipients': m.recipients, 'opened': _may_open(m), 'files': m.files}


def search(store: Store, account: str, words: str, day: str) -> dict[str, Any]:
    """Messages with all the words, or with none given, those nearest the day."""
    found = store.find_ofw_messages(account, words.lower().split(), day)
    return {'messages': [row(m) | {'snippet': ' '.join((m.body or '').split())[:140]} for m in found]} | status(store, account)


def read(store: Store, account: str, message_id: Any) -> dict[str, Any]:
    """One message from the copy: never asks OFW."""
    m = store.ofw_message(account, message_id)
    if m is None:
        raise ValueError('no such message')
    return row(m) | {'body': m.body}


def status(store: Store, account: str) -> dict[str, Any]:
    state = _state(store, account)
    total, texts = store.count_ofw_messages(account)
    return {'synced_at': state.get('synced_at'), 'error': _stopped or state.get('error'), 'total': total, 'texts': texts}
