"""Search the synced mail, from the dashboard.

Searches the full-text index in the store (messages_fts). The dashboard
builds it on a background thread when it starts, and each search tops it
up first, so new mail is findable as soon as it's synced. Only what's
synced here is searched: bulk mail by its headers and preview, since its
body isn't fetched.

The query syntax is a small part of Gmail's:

    words                every word, anywhere (the last one also as a prefix)
    "a phrase"           those words together
    from:x  to:x  subject:x   only in that field
    -word                without it
    a OR b               either
    after:2026-10-01  before:2026/11/01   received in that range
"""
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime

from gmail_assist.store import Message, Store

log = logging.getLogger(__name__)

FIELDS = {'from': 'sender', 'to': 'recipients', 'subject': 'subject'}
TERM = re.compile(r'(-?)(?:(\w+):)?("[^"]*"?|\S+)')


@dataclass
class Query:
    match: str | None          # an FTS5 query; None means any message
    after: int | None = None   # ms since epoch
    before: int | None = None

    @property
    def empty(self) -> bool:
        return self.match is None and self.after is None and self.before is None


def _date(value: str) -> int | None:
    try:
        return int(datetime.strptime(value.replace('/', '-'), '%Y-%m-%d').astimezone().timestamp() * 1000)
    except ValueError:
        return None


def _phrase(text: str, prefix: bool = False) -> str | None:
    """`text` as one FTS5 string, quoted so its punctuation can't be read as
    syntax (the tokenizer then splits it as it does the index)."""
    if not re.search(r'\w', text):
        return None
    return '"' + text.replace('"', '""') + '"' + ('*' if prefix else '')


def parse(text: str) -> Query:
    query = Query(None)
    groups: list[list[str]] = []      # AND of ORs
    negative: list[str] = []
    join = False
    terms = TERM.findall(text.strip())
    for i, (minus, field, value) in enumerate(terms):
        if value == 'OR' and not minus and not field:
            join = bool(groups)
            continue
        if field in ('after', 'before') and not minus and (ms := _date(value)) is not None:
            setattr(query, field, ms)
            continue
        quoted = value.startswith('"')
        bare = value.strip('"')
        column = FIELDS.get(field.lower()) if field else None
        if field and not column:          # not a field we know: search for it as typed
            bare = f'{field}:{bare}'
        last = i == len(terms) - 1
        term = _phrase(bare, prefix=last and not quoted and not minus and len(bare) >= 2)
        if term is None:
            continue
        if column:
            term = f'{column} : {term}'
        if minus:
            negative.append(term)
        elif join:
            groups[-1].append(term)
        else:
            groups.append([term])
        join = False
    if groups:
        query.match = ' AND '.join(g[0] if len(g) == 1 else '(' + ' OR '.join(g) + ')' for g in groups)
        if negative:
            query.match += ' NOT (' + ' OR '.join(negative) + ')'
    return query


class Index:
    """Keeps the store's search index up to date; one refresh at a time."""

    def __init__(self, store: Store):
        self.store = store
        self._lock = threading.Lock()

    def refresh(self) -> int:
        with self._lock:
            return self.store.index_for_search()

    def start(self) -> None:
        def build():
            try:
                if n := self.refresh():
                    log.info('search index: added %d messages', n)
            except Exception:
                log.exception('building the search index failed')
        threading.Thread(target=build, name='search-index', daemon=True).start()

    def search(self, account: str, query: Query, limit: int = 50,
               newest: bool = False) -> list[tuple[Message, str | None]]:
        self.refresh()
        return self.store.search(account, query.match, limit, query.after, query.before, newest)
