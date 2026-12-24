"""Map backgrounds for the journal's check-ins, from OpenStreetMap.

The page draws its pins itself and gets the squares behind them from here, so
OpenStreetMap sees which areas are looked at (squares of a few streets, at the
closest), asked by this computer; never a pin, an address, a time or whose it
is. Squares are kept in ~/.cache/gmail_assist/tiles and asked for again only
after KEEP, as their tile policy wants. Nothing is fetched until you open a map.
"""
import logging
import os
import threading
import time
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

URL = 'https://tile.openstreetmap.org/{z}/{x}/{y}.png'
HEADERS = {'User-Agent': 'personal-dashboard/1.0'}
KEEP_S = 30 * 86400
MAX_ZOOM = 16
MAX_BYTES = 500_000
_two = threading.Semaphore(2)      # at a time, at most


def _dir() -> Path:
    return Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache') / 'gmail_assist' / 'tiles'


def get(z: str, x: str, y: str) -> bytes:
    """One square's PNG. Raises ValueError if there's no such square, or none to be had."""
    if not all(v.isdecimal() and len(v) <= 6 for v in (z, x, y)):
        raise ValueError('no such map square')
    zoom, col, line = int(z), int(x), int(y)
    if zoom > MAX_ZOOM or col >= 2 ** zoom or line >= 2 ** zoom:
        raise ValueError('no such map square')
    path = _dir() / f'{zoom}-{col}-{line}.png'
    old = path.read_bytes() if path.exists() else None
    if old and time.time() - path.stat().st_mtime < KEEP_S:
        return old
    try:
        with _two:
            res = httpx.get(URL.format(z=zoom, x=col, y=line), headers=HEADERS, timeout=15)
        data = res.content
        if res.status_code != 200 or not data.startswith(b'\x89PNG') or len(data) > MAX_BYTES:
            raise ValueError(f'HTTP {res.status_code}')
    except (httpx.HTTPError, ValueError) as err:
        log.warning('map square not loaded: %s', type(err).__name__ if isinstance(err, httpx.HTTPError) else err)
        if old:
            return old
        raise ValueError('the map could not be loaded') from None
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(f'.{threading.get_ident()}.tmp')
    tmp.write_bytes(data)
    os.replace(tmp, path)
    return data
