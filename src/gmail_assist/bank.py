"""Your bank accounts' transactions, read through SimpleFIN (simplefin.org).

SimpleFIN is read-only: it gives balances and transactions, and nothing here
(or there) can move money. You connect your banks on SimpleFIN Bridge, which
gives a one-time setup token; `gmail-assist login bank` trades it for an access
URL. That URL is the key to the data, so it's kept in
~/.config/gmail_assist/bank.json (0600) and never logged or shown.

What it returns is kept in the local store, and stays if SimpleFIN goes away.
It isn't sent anywhere, and the chat doesn't see it: only the local model is
asked, to sort payees into categories (agent/category.py). The journal offers
each day's transactions as purchases to log (see journal.py).

SimpleFIN updates about once a day and asks for at most 24 requests a day, or
it turns the access off: serve syncs every SYNC_EVERY, and no more than
MAX_REQUESTS are made in 24 hours whoever asks. Each sync goes back OVERLAP
past the last good one, since transactions can turn up late.

Pending transactions can come back under another id once they post, so they are
dropped when the bank stops listing them, and a journal entry about one is
moved to the posted one (relink).
"""
import base64
import binascii
import json
import logging
import os
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx

from gmail_assist.gmail.auth import _config_dir
from gmail_assist.store import BankTransaction, JournalEntry, Store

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

POST_DAYS = 10                   # for a pending transaction to post

_lock, _sorting = threading.Lock(), threading.Lock()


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
                # With a problem reported, an account that shows nothing may just not have answered.
                read = {t['bank_account'] for t in found} if messages else {a['id'] for a in accounts}
                store.save_bank(account, accounts, found, drop_pending=read if n == 0 else ())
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
        relink(store, account)
    log.info('bank: read %d transactions, %d message(s) from SimpleFIN', count, len(told))


def keep_synced(store: Store, account: str) -> None:
    """Runs forever: sync when the last try is SYNC_EVERY ago."""
    while True:
        try:
            state = store.bank_state(account)
            tried = state.tried_at.replace(tzinfo=timezone.utc) if state and state.tried_at else None
            if connected() and (tried is None or datetime.now(timezone.utc) - tried >= SYNC_EVERY):
                sync(store, account)
            categorize(store, account)
        except BankError as err:
            log.warning('bank sync failed: %s', err)
        except Exception:
            log.exception('bank sync failed')
        time.sleep(CHECK_EVERY_S)


# -- for the dashboard ----------------------------------------------------------------

def _days_apart(a: str, b: str) -> int:
    return abs((date.fromisoformat(a) - date.fromisoformat(b)).days)


def add_days(day: str, days: int) -> str:
    return (date.fromisoformat(day) + timedelta(days=days)).isoformat()


def pair(left: list[tuple[str, int, str]], right: list[tuple[str, int, str]], days: int, sign: int = 1) -> dict[str, str]:
    """Match (id, cents, day) rows one to one: the same amount (or its opposite,
    sign -1), at most `days` apart, nearest first."""
    by_cents: dict[int, list[tuple[str, int, str]]] = {}
    for r in right:
        by_cents.setdefault(r[1], []).append(r)
    near = sorted((_days_apart(l[2], r[2]), l[0], r[0]) for l in left for r in by_cents.get(sign * l[1], [])
                  if _days_apart(l[2], r[2]) <= days)
    out: dict[str, str] = {}
    used: set[str] = set()
    for _, a, b in near:
        if a not in out and b not in used:
            out[a] = b
            used.add(b)
    return out


def _loose(e: JournalEntry) -> tuple[str, int, str]:
    return str(e.id), -e.data['cents'], e.day


def matched(store: Store, account: str, first: str, last: str) -> tuple[list[dict[str, Any]], list[JournalEntry]]:
    """The transactions on the days first to last, and the purchases you wrote
    down then that aren't any of them (cash, say). `logged` ones are in the
    journal: linked to an entry, or the same amount as a purchase around then."""
    span = MATCH_DAYS + TRANSFER_DAYS
    lo, hi = add_days(first, -span), add_days(last, span)
    near = store.bank_transactions(account, lo, hi)
    kept = {t.id: t for t in near}
    linked: dict[str, JournalEntry] = {}
    loose: dict[str, JournalEntry] = {}
    for e in store.journal(account, None, None, 'purchase'):
        tx = e.data.get('tx')
        if tx and tx['id'] in kept:
            linked[tx['id']] = e
        elif lo <= e.day <= hi and not (tx and not lo <= tx['day'] <= hi):
            loose[str(e.id)] = e
    rows = lambda ts: [(t.id, t.cents, t.day) for t in ts]   # noqa: E731
    out, transfers = [t for t in near if t.cents < 0], set()
    for a, b in pair(rows(out), rows(t for t in near if t.cents > 0), TRANSFER_DAYS, sign=-1).items():
        if kept[a].bank_account != kept[b].bank_account:
            transfers |= {a, b}
    written = pair(rows(t for t in out if t.id not in linked and t.id not in transfers),
                    [_loose(e) for e in loose.values()], MATCH_DAYS)
    entries = linked | {t: loose[e] for t, e in written.items()}
    accounts = {a.id: a for a in store.bank_accounts(account)}
    categories = store.bank_categories(account)
    found = []
    for t in near:
        if not first <= t.day <= last:
            continue
        a, e, known = accounts.get(t.bank_account), entries.get(t.id), categories.get(payee_key(t.title))
        found.append({'id': t.id, 'day': t.day, 'title': t.title, 'description': t.description, 'cents': t.cents,
                      'pending': t.pending, 'account': a.name if a else '', 'currency': a.currency if a else 'USD',
                      'transfer': t.id in transfers, 'logged': e is not None,
                      # Only the amount and date say it's this entry: you can link them.
                      'maybe': e.id if e and t.id not in linked else None,
                      'category': (e.data.get('category') if e else None) or (known.category if known else None)})
    used = set(written.values())
    return found, [e for k, e in loose.items() if k not in used and first <= e.day <= last]


def open_purchases(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The ones that can be logged as a purchase."""
    return [t for t in rows if t['cents'] < 0 and t['currency'] == 'USD' and not t['logged'] and not t['transfer']]


def spending(store: Store, account: str, first: str, last: str) -> list[dict[str, Any]]:
    """Money out on those days: not what moved between your accounts, and with
    purchases only you wrote down."""
    rows, only_written = matched(store, account, first, last)
    keep = ('day', 'title', 'category', 'pending')
    return ([{k: t[k] for k in keep} | {'cents': -t['cents']} for t in rows
             if t['cents'] < 0 and t['currency'] == 'USD' and not t['transfer']]
            + [{'day': e.day, 'title': e.data['title'], 'category': e.data.get('category'), 'pending': False,
                'cents': e.data['cents']} for e in only_written])


def snapshot(store: Store, t: BankTransaction) -> dict[str, Any]:
    """What a journal entry keeps of the transaction it's about."""
    names = {a.id: a.name for a in store.bank_accounts(t.account)}
    return {'id': t.id, 'day': t.day, 'description': t.description or t.title, 'account': names.get(t.bank_account, ''),
            'title': t.title, 'cents': t.cents, 'pending': t.pending}


def relink(store: Store, account: str) -> None:
    """Keep journal entries on their transactions once those post, which can
    change the id and (a tip, say) the amount. The entry's own amount stays."""
    entries = [e for e in store.journal(account, None, None, 'purchase') if e.data.get('tx')]
    taken = {e.data['tx']['id'] for e in entries}
    for e in entries:
        old = e.data['tx']
        t = store.bank_transaction(account, old['id'])
        if t is None:
            around = [t for t in store.bank_transactions(account, add_days(old['day'], -2), add_days(old['day'], POST_DAYS))
                      if t.id not in taken and t.cents < 0 and t.bank_account == old['id'].rsplit('|', 1)[0]]
            cents = old.get('cents') or -e.data['cents']
            same_payee = lambda t: payee_key(t.title) == payee_key(old.get('title') or '')   # noqa: E731
            found = sorted((t for t in around if t.cents == cents),
                           key=lambda t: (not same_payee(t), _days_apart(t.day, old['day'])))
            if not found:       # another amount: only if there's no doubt which
                found = [t for t in around if same_payee(t) and 0.5 <= t.cents / cents <= 1.5]
                found = found if len(found) == 1 else []
            if not found:
                continue
            t = found[0]
            taken.add(t.id)
        if (new := snapshot(store, t)) != old:
            store.patch_journal(account, e.id, {'tx': new})


# -- categories -------------------------------------------------------------------------

def payee_key(title: str) -> str:
    """'SHEETZ #0123' and 'Sheetz 0456' are one payee."""
    return ' '.join(re.sub(r'[#*]?\d+', ' ', title.lower()).split()) or title.lower()


def category(store: Store, account: str, title: str) -> str | None:
    known = store.bank_categories(account).get(payee_key(title))
    return known.category if known else None


def ask_category(store: Store, account: str, title: str, description: str = '') -> str | None:
    """The payee's category, from the local model if it isn't known yet."""
    if known := category(store, account, title):
        return known
    from gmail_assist.agent import category as model
    if not model.available():
        return None
    store.set_bank_category(account, payee_key(title), model.suggest(title, description), yours=False)
    return category(store, account, title)


def categorize(store: Store, account: str) -> None:
    """Have the local model sort every payee it hasn't yet, one at a time."""
    if not _sorting.acquire(blocking=False):
        return
    try:
        known, todo = store.bank_categories(account), {}
        for t in store.bank_transactions(account, '0000', '9999'):
            if t.cents < 0 and payee_key(t.title) not in known:
                todo.setdefault(payee_key(t.title), t)
        for t in todo.values():
            if ask_category(store, account, t.title, t.description) is None:
                return
        if todo:
            log.info('bank: categorized %d payees', len(todo))
    except Exception as err:       # the model is off, say: tried again later
        log.warning('bank: could not categorize: %s', type(err).__name__)
    finally:
        _sorting.release()


def status(store: Store, account: str) -> dict[str, Any]:
    state = store.bank_state(account)
    iso = lambda d: d.replace(tzinfo=timezone.utc).isoformat() if d else None   # noqa: E731
    return {'connected': connected(), 'synced_at': iso(state.synced_at) if state else None,
            'error': _load().get('blocked') or (state.error if state else None),
            'messages': state.messages if state else [],
            'accounts': [{'name': a.name, 'bank': a.bank, 'currency': a.currency, 'balance': a.balance,
                          'balance_at': iso(a.balance_at)} for a in store.bank_accounts(account)]}
