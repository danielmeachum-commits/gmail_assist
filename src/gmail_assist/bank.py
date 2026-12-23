"""Your bank accounts' transactions, read through SimpleFIN (simplefin.org).

SimpleFIN is read-only: it gives balances and transactions, and nothing here
(or there) can move money. You connect your banks on SimpleFIN Bridge, which
gives a one-time setup token; `gmail-assist login bank` trades it for an access
URL. That URL is the key to the data, so it's kept in
~/.config/gmail_assist/bank.json (0600) and never logged or shown.

What it returns is kept in the local store, and stays if SimpleFIN goes away.
It isn't sent anywhere: not to a model, and the chat doesn't see it. The
journal offers each day's transactions as purchases to log (see journal.py).

SimpleFIN updates about once a day and asks for at most 24 requests a day, or
it turns the access off: serve syncs every SYNC_EVERY, and no more than
MAX_REQUESTS are made in 24 hours whoever asks. Each sync goes back OVERLAP
past the last good one, since transactions can turn up late.

Pending transactions can come back under another id once they post, so they're
shown but can't be logged, and are dropped when the bank stops listing them.
"""
import base64
import binascii
import json
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx

from gmail_assist.gmail.auth import _config_dir
from gmail_assist.store import BankTransaction, Store

log = logging.getLogger(__name__)

TIMEOUT = 60.0            # it can be slow: it asks the banks
MAX_REDIRECTS = 3
SYNC_EVERY = timedelta(hours=6)
CHECK_EVERY_S = 600
OVERLAP = timedelta(days=7)
WINDOW = timedelta(days=44)      # they recommend at most 45 days per request
FIRST_WINDOWS = 8                # how far back the first sync looks, while there's anything
MAX_REQUESTS = 20
TRANSFER_DAYS = 4                # between the two sides of a transfer
MATCH_DAYS = 5                   # between a purchase you wrote down and the bank's record of it

_lock = threading.Lock()


class BankError(ValueError):
    """Something to show in the dashboard."""


# -- the connection --------------------------------------------------------------

def _path():
    return _config_dir() / 'bank.json'


def _load() -> dict[str, Any]:
    try:
        return json.loads(_path().read_text())
    except (OSError, ValueError):
        return {}


def _save(config: dict[str, Any]) -> None:
    _config_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = _path().with_suffix('.tmp')
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'w') as f:
        json.dump(config, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, _path())


def connected() -> bool:
    config = _load()
    return bool(config.get('access_url')) and not config.get('blocked')


def _https(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme == 'https' and bool(parts.hostname)
    except ValueError:
        return False


def connect(setup_token: str) -> None:
    """Trade a setup token for the access URL, and keep that. The token works once."""
    try:
        claim = base64.b64decode(''.join(setup_token.split()), validate=True).decode('ascii')
    except (binascii.Error, ValueError):
        claim = ''
    if not _https(claim):
        raise BankError('that is not a SimpleFIN setup token: copy the whole token from SimpleFIN Bridge')
    try:
        res = httpx.post(claim, timeout=TIMEOUT, follow_redirects=False)
    except httpx.HTTPError as err:
        raise BankError(f'could not reach SimpleFIN ({type(err).__name__})') from None
    if res.status_code == 403:
        raise BankError('SimpleFIN refused that token: it was used already, or is wrong. If you did not use it yourself, '
                        'someone else may have: disable it on SimpleFIN Bridge, then make a new one')
    access = res.text.strip()
    if not res.is_success or not _https(access) or not urlsplit(access).username:
        raise BankError(f'SimpleFIN did not give access (HTTP {res.status_code})')
    _save({'access_url': access})
    log.info('connected to SimpleFIN')


# -- reading ------------------------------------------------------------------------

def _get(store: Store, account: str, start: datetime, end: datetime) -> dict[str, Any]:
    config = _load()
    if config.get('blocked'):
        raise BankError(config['blocked'])
    if not config.get('access_url'):
        raise BankError('no bank is connected: run `gmail-assist login bank` on the server')
    if not store.count_bank_request(account, MAX_REQUESTS):
        raise BankError('that is enough syncs for today: SimpleFIN limits how often it can be asked')
    parts = urlsplit(config['access_url'])
    host = parts.hostname + (f':{parts.port}' if parts.port else '')
    # The sign-in goes in a header, so it's in no URL that could be logged.
    auth = (unquote(parts.username or ''), unquote(parts.password or ''))
    url = httpx.URL(urlunsplit(('https', host, parts.path.rstrip('/') + '/accounts', '', '')),
                    params={'version': '2', 'pending': '1', 'start-date': str(int(start.timestamp())),
                            'end-date': str(int(end.timestamp()))})
    try:
        with httpx.Client(timeout=TIMEOUT, follow_redirects=False) as http:
            for _ in range(MAX_REDIRECTS + 1):
                res = http.get(url, auth=auth)
                if not res.next_request:
                    break
                url = res.next_request.url
                if url.scheme != 'https' or url.host != parts.hostname:
                    raise BankError('SimpleFIN sent the request on to another site, which is not supported here')
    except httpx.HTTPError as err:
        raise BankError(f'could not reach SimpleFIN ({type(err).__name__})') from None
    if res.status_code == 403:
        config['blocked'] = ('SimpleFIN no longer accepts this connection. Make a new setup token on SimpleFIN Bridge, '
                             'then run `gmail-assist login bank`')
        _save(config)
        raise BankError(config['blocked'])
    if res.status_code == 402:
        raise BankError('SimpleFIN says a payment is due: check your subscription on SimpleFIN Bridge')
    if not res.is_success:
        raise BankError(f'SimpleFIN did not answer properly (HTTP {res.status_code}); it will be tried again')
    try:
        data = res.json()
    except ValueError:
        data = None
    if not isinstance(data, dict) or not isinstance(data.get('accounts'), list):
        raise BankError('SimpleFIN sent something unexpected')
    return data


def _text(value: Any, limit: int = 300) -> str:
    text = ''.join(c if c.isprintable() else ' ' for c in value) if isinstance(value, str) else ''
    return ' '.join(text.split())[:limit]


def cents(value: Any) -> int | None:
    try:
        n = Decimal(str(value)) * 100
        return int(n.to_integral_value()) if n.is_finite() else None
    except InvalidOperation:
        return None


def _time(value: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(value), timezone.utc) if int(value) > 0 else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _day(at: datetime) -> str:
    """The local date, except for a bare date (midnight UTC), which is already one."""
    return (at if (at.hour, at.minute, at.second) == (0, 0, 0) else at.astimezone()).date().isoformat()


def parse(data: dict[str, Any], today: date) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], int]:
    """(accounts, transactions, what SimpleFIN wants you told, items that couldn't be read)."""
    told = [_text(e.get('msg')) for e in data.get('errlist') or [] if isinstance(e, dict)]
    told += [_text(e) for e in data.get('errors') or []]
    names = {c.get('conn_id'): _text(c.get('name')) for c in data.get('connections') or [] if isinstance(c, dict)}
    accounts, found, skipped = [], [], 0
    for a in data['accounts']:
        if not isinstance(a, dict) or not isinstance(a.get('id'), str) or not a['id']:
            skipped += 1
            continue
        key = f"{a.get('conn_id') or ''}|{a['id']}"
        org = a.get('org') if isinstance(a.get('org'), dict) else {}     # version 1's way to say which bank
        accounts.append({'id': key, 'name': _text(a.get('name')) or 'Account',
                         'bank': names.get(a.get('conn_id')) or _text(a.get('conn_name')) or _text(org.get('name')),
                         'currency': _text(a.get('currency')) or 'USD', 'balance': cents(a.get('balance')),
                         'balance_at': _time(a.get('balance-date'))})
        for t in a.get('transactions') or []:
            amount = cents(t.get('amount')) if isinstance(t, dict) else None
            if amount is None or not isinstance(t.get('id'), str) or not t['id']:
                skipped += 1
                continue
            posted, at = _time(t.get('posted')), _time(t.get('transacted_at'))
            description = _text(t.get('description'))
            found.append({'id': f"{key}|{t['id']}", 'bank_account': key, 'cents': amount,
                          'day': _day(at or posted) if at or posted else today.isoformat(),
                          'pending': t.get('pending') is True or posted is None,
                          'title': _text(t.get('payee')) or description or '(no description)',
                          'description': description, 'raw': t})
    return accounts, found, list(dict.fromkeys(m for m in told if m)), skipped


def sync(store: Store, account: str) -> None:
    """Read what's new. If it fails, what's stored stays, with the error beside it."""
    with _lock:
        state = store.bank_state(account)
        now = datetime.now(timezone.utc)
        last = state.synced_at.replace(tzinfo=timezone.utc) if state and state.synced_at else None
        try:
            told: list[str] = []
            skipped, count, end = 0, 0, now + timedelta(days=1)
            since = last - OVERLAP if last else None
            for n in range(FIRST_WINDOWS):
                start = max(end - WINDOW, since) if since else end - WINDOW
                accounts, found, messages, bad = parse(_get(store, account, start, end), date.today())
                # A pending one is looked for only in the newest stretch, where they are.
                store.save_bank(account, accounts, found, drop_pending=n == 0 and not messages)
                told += messages
                skipped, count = skipped + bad, count + len(found)
                if start == since or (not since and n and not found):
                    break
                end = start
        except BankError as err:
            store.bank_synced(account, error=str(err))
            raise
        if skipped:
            told.append(f'{skipped} item(s) from the bank could not be read')
        store.bank_synced(account, messages=list(dict.fromkeys(told)))
    log.info('bank: read %d transactions, %d message(s) from SimpleFIN', count, len(told))


def keep_synced(store: Store, account: str) -> None:
    """Runs forever: sync when the last try is SYNC_EVERY ago."""
    while True:
        try:
            state = store.bank_state(account)
            tried = state.tried_at.replace(tzinfo=timezone.utc) if state and state.tried_at else None
            if connected() and (tried is None or datetime.now(timezone.utc) - tried >= SYNC_EVERY):
                sync(store, account)
        except BankError as err:
            log.warning('bank sync failed: %s', err)
        except Exception:
            log.exception('bank sync failed')
        time.sleep(CHECK_EVERY_S)


# -- for the dashboard ----------------------------------------------------------------

def _days_apart(a: str, b: str) -> int:
    return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)


def _pair(left: list[tuple[str, int, str]], right: list[tuple[str, int, str]], days: int, sign: int = 1) -> dict[str, str]:
    """Match (id, cents, day) rows one to one: the same amount (or its opposite,
    sign -1), at most `days` apart, nearest first."""
    by_cents: dict[int, list[tuple[str, int, str]]] = {}
    for r in right:
        by_cents.setdefault(r[1], []).append(r)
    near = sorted((_days_apart(l[2], r[2]), l[0], r[0]) for l in left for r in by_cents.get(sign * l[1], [])
                  if _days_apart(l[2], r[2]) <= days)
    out: dict[str, str] = {}
    for _, a, b in near:
        if a not in out and b not in out.values():
            out[a] = b
    return out


def on_day(store: Store, account: str, day: str) -> list[dict[str, Any]]:
    """A day's transactions. `logged` ones are in the journal: linked to an
    entry, or the same amount as a purchase written down around then."""
    span = MATCH_DAYS + TRANSFER_DAYS
    first, last = (date.fromisoformat(day) + timedelta(days=n) for n in (-span, span))
    near = store.bank_transactions(account, first.isoformat(), last.isoformat())
    if not any(t.day == day for t in near):
        return []
    linked, loose = set(), []
    for e in store.journal(account, None, None, 'purchase'):
        if e.data.get('tx'):
            linked.add(e.data['tx']['id'])
        elif first.isoformat() <= e.day <= last.isoformat():
            loose.append((str(e.id), -e.data['cents'], e.day))
    rows = lambda ts: [(t.id, t.cents, t.day) for t in ts]   # noqa: E731
    transfers: set[str] = set()
    out_, in_ = [t for t in near if t.cents < 0], [t for t in near if t.cents > 0]
    kept = {t.id: t for t in near}
    for a, b in _pair(rows(out_), rows(in_), TRANSFER_DAYS, sign=-1).items():
        if kept[a].bank_account != kept[b].bank_account:
            transfers |= {a, b}
    written = _pair(rows(t for t in out_ if t.id not in linked and t.id not in transfers), loose, MATCH_DAYS)
    names = {a.id: a for a in store.bank_accounts(account)}
    return [{'id': t.id, 'title': t.title, 'description': t.description, 'cents': t.cents, 'pending': t.pending,
             'account': names[t.bank_account].name if t.bank_account in names else '', 'transfer': t.id in transfers,
             'currency': names[t.bank_account].currency if t.bank_account in names else 'USD',
             'logged': t.id in linked or t.id in written} for t in near if t.day == day]


def snapshot(store: Store, t: BankTransaction) -> dict[str, Any]:
    """What a journal entry keeps of the transaction it's about."""
    names = {a.id: a.name for a in store.bank_accounts(t.account)}
    return {'id': t.id, 'day': t.day, 'description': t.description or t.title, 'account': names.get(t.bank_account, '')}


def status(store: Store, account: str) -> dict[str, Any]:
    state = store.bank_state(account)
    iso = lambda d: d.replace(tzinfo=timezone.utc).isoformat() if d else None   # noqa: E731
    return {'connected': connected(), 'synced_at': iso(state.synced_at) if state else None,
            'error': _load().get('blocked') or (state.error if state else None),
            'messages': state.messages if state else [],
            'accounts': [{'name': a.name, 'bank': a.bank, 'currency': a.currency, 'balance': a.balance,
                          'balance_at': iso(a.balance_at)} for a in store.bank_accounts(account)]}
