"""Quick links: the sites you go to often, on the dashboard to open in a tap.

One can carry the username or email you sign in there with, to copy. There's
no place for a password: that's a password manager's job (this store isn't
encrypted, and neither are its backups).
"""
import re
from typing import Any
from urllib.parse import urlsplit

from gmail_assist.store import QuickLink, Store

MAX_NAME, MAX_URL, MAX_USERNAME, MAX_LINKS = 60, 2000, 200, 200


def row(k: QuickLink) -> dict[str, Any]:
    return {'id': k.id, 'name': k.name, 'url': k.url, 'username': k.username}


def checked_url(value: Any) -> str:
    """A web address: "example.com/login" gets https://. Nothing else can be
    opened from the page (javascript: and the like)."""
    url = str(value or '').strip()
    if not url:
        raise ValueError('a link needs an address')
    if not re.match(r'[a-z][a-z0-9+.-]*://', url, re.I):
        if re.match(r'(?:javascript|data|vbscript|file|mailto|blob|about):', url, re.I):
            raise ValueError('that is not a web address')
        url = 'https://' + url
    try:
        u = urlsplit(url)
        host, _ = u.hostname, u.port
    except ValueError:
        raise ValueError('that is not a web address') from None
    if u.scheme.lower() not in ('http', 'https') or not host or re.search(r'\s', url) or len(url) > MAX_URL:
        raise ValueError('that is not a web address')
    if u.username is not None or u.password is not None:
        raise ValueError('leave the username and password out of the address')
    return url


class Links:
    def __init__(self, store: Store, account: str):
        self.store, self.account = store, account

    def all(self) -> list[QuickLink]:
        return sorted(self.store.rows(QuickLink, self.account), key=lambda k: (k.position, k.id))

    def list(self) -> dict[str, Any]:
        return {'links': [row(k) for k in self.all()]}

    def save(self, body: dict) -> dict[str, Any]:
        """Add one, or change the one with `id`."""
        url = checked_url(body.get('url'))
        name = ' '.join(str(body.get('name') or '').split())[:MAX_NAME]
        name = name or re.sub(r'^www\.', '', urlsplit(url).hostname or '')
        username = str(body.get('username') or '').strip()[:MAX_USERNAME] or None
        if body.get('id') is not None:
            with self.store.changing(QuickLink, self.account, body['id']) as k:
                k.name, k.url, k.username = name, url, username
        else:
            there = self.all()
            if len(there) >= MAX_LINKS:
                raise ValueError(f'at most {MAX_LINKS} links')
            self.store.add_row(QuickLink(account=self.account, name=name, url=url, username=username,
                                         position=there[-1].position + 1 if there else 0))
        return self.list()

    def move(self, body: dict) -> dict[str, Any]:
        """One place earlier (by: -1) or later (1)."""
        links = self.all()
        at = next((i for i, k in enumerate(links) if k.id == body.get('id')), None)
        if at is None or body.get('by') not in (-1, 1):
            raise ValueError('no such link')
        to = at + body['by']
        if 0 <= to < len(links):
            links[at], links[to] = links[to], links[at]
            for i, k in enumerate(links):
                if k.position != i:
                    with self.store.changing(QuickLink, self.account, k.id) as now:
                        now.position = i
        return self.list()

    def delete(self, body: dict) -> dict[str, Any]:
        """The page puts one back by saving `deleted` again."""
        gone = self.store.delete_row(QuickLink, self.account, body.get('id'))
        return self.list() | {'deleted': {k: gone[k] for k in ('name', 'url', 'username')}}
