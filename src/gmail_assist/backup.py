"""Nightly copies of what only this computer has: the store (mail, to-dos, the
journal, bank and OFW history) and the journal's files.

Each is one YYYY-MM-DD.tar.gz on another drive, readable only by you. The
store is copied with SQLite's own backup, so serve can keep running, and the
copy is checked before it counts. The last KEEP_DAILY are kept, and the first
of each of the last KEEP_MONTHLY months.

Not in it: ~/.config/gmail_assist and .env (passwords and keys). After a
restore on a new machine you sign in again. It isn't encrypted.

To restore:
    systemctl --user stop gmail-assist
    mv ~/.local/share/gmail_assist ~/.local/share/gmail_assist.old
    mkdir -m 700 ~/.local/share/gmail_assist
    tar -xzpf <backup>.tar.gz -C ~/.local/share/gmail_assist
    systemctl --user start gmail-assist
"""
import json
import logging
import os
import re
import sqlite3
import tarfile
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from gmail_assist.store import Store

log = logging.getLogger(__name__)

KEEP_DAILY, KEEP_MONTHLY = 14, 12
LATE = timedelta(days=2)
SETTING = 'backup'
_NAME = re.compile(r'\d{4}-\d\d-\d\d\.tar\.gz')


class BackupError(Exception):
    pass


def _copy(source: Path, to: Path) -> None:
    old, new = sqlite3.connect(f'file:{source}?mode=ro', uri=True), sqlite3.connect(to)
    try:
        old.backup(new)
        new.execute('pragma journal_mode=delete')
        if (said := new.execute('pragma integrity_check').fetchone()[0]) != 'ok':
            raise BackupError(f'the copy of the store is damaged: {said[:200]}')
    finally:
        old.close()
        new.close()


def to_drop(names: list[str]) -> list[str]:
    """The backups not worth keeping. Never the newest ones, whatever their age."""
    names = sorted(n for n in names if _NAME.fullmatch(n))
    months: dict[str, str] = {}
    for n in names:
        months.setdefault(n[:7], n)
    keep = set(names[-KEEP_DAILY:]) | {months[m] for m in sorted(months)[-KEEP_MONTHLY:]}
    return [n for n in names if n not in keep]


def run(store: Store, dest: Path, same_drive: bool = False) -> Path:
    data = store.path.parent
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(dest, 0o700)
    # Also catches the other drive not being mounted.
    if not same_drive and dest.stat().st_dev == data.stat().st_dev:
        raise BackupError(f'{dest} is on the same drive as the data, so it would be lost with it')
    out = dest / f'{date.today().isoformat()}.tar.gz'
    with tempfile.TemporaryDirectory(prefix='.making-', dir=dest) as tmp:
        copy, made = Path(tmp) / 'store.db', Path(tmp) / out.name
        _copy(store.path, copy)
        os.chmod(copy, 0o600)
        with os.fdopen(os.open(made, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as f:
            with tarfile.open(fileobj=f, mode='w:gz', compresslevel=6) as tar:
                tar.add(copy, 'store.db')
                for p in sorted(data.iterdir()):
                    if not p.name.startswith(store.path.name):
                        tar.add(p, p.name)
            f.flush()
            os.fsync(f.fileno())
        with tarfile.open(made) as tar:      # reads it all back, checksums too
            if 'store.db' not in tar.getnames():
                raise BackupError('the backup came out empty')
        os.replace(made, out)
    for name in to_drop([p.name for p in dest.iterdir()]):
        (dest / name).unlink()
    return out


def record(store: Store, account: str, dest: Path, same_drive: bool = False) -> Path:
    """run(), noting how it went for the dashboard."""
    state = _state(store, account)
    try:
        out = run(store, dest, same_drive)
    except Exception as err:
        store.set_setting(account, SETTING, json.dumps(state | {'error': str(err) or type(err).__name__}))
        raise
    store.set_setting(account, SETTING, json.dumps({
        'at': datetime.now(timezone.utc).isoformat(), 'path': str(out), 'size': out.stat().st_size, 'error': None}))
    return out


def _state(store: Store, account: str) -> dict[str, Any]:
    return json.loads(store.get_setting(account, SETTING) or '{}')


def status(store: Store, account: str) -> dict[str, Any]:
    s = {'at': None, 'path': None, 'size': None, 'error': None} | _state(store, account)
    late = bool(s['at']) and datetime.now(timezone.utc) - datetime.fromisoformat(s['at']) > LATE
    return s | {'late': late}
