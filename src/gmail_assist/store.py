"""Local SQLite store (via SQLAlchemy) for synced Gmail data, queued for batch processing.

Lives at ~/.local/share/gmail_assist/store.db (override with GMAIL_ASSIST_DB).

Tables:
  - sync_state:    per-account sync cursor (Gmail historyId) so the next sync
                   can be incremental via users.history.list.
  - messages:      one row per synced message plus a processing status, used as
                   a work queue: sync inserts rows as 'pending', a LangGraph batch
                   job claims them with claim_batch() and marks each done or failed.
  - decisions:     append-only log of what was decided about each message (by a
                   rule or the LLM) and whether/when it was applied to Gmail.
  - subscriptions: one row per mailing list (List-Id, else sender address) with
                   its List-Unsubscribe targets and a status used to flag lists
                   for unsubscribing.
  - label_definitions: what each label means, as the models are told. Seeded
                   from agent/labels.py; edited from the dashboard, and added
                   to when a proposed sub-label is approved.
  - label_proposals: sub-labels a model suggested for mail that only fit a
                   parent label, with the decisions that support each one.
  - settings:      small key/value switches set from the dashboard.
  - summaries:     the summaries of mail that needs you, shown in the
                   dashboard.
  - calendar_events: events added to Google Calendar from a summary item, so
                   it isn't added twice and can be undone.
  - trashed:       emails of lists you unsubscribed from that were moved to
                   Gmail's Trash, so undo can put them back (see unsubscribe.py).
  - notes:         your notes on an email, and questions you asked a model
                   about it with the answers (see agent/ask.py).
  - todos:         your to-do list: added by hand, from an email or a summary
                   item, or by the mailbox chat (see todos.py). One level of
                   subtasks (parent_id).
  - checklists, checklist_templates: lists to tick off, and the templates
                   they're started from (see checklists.py).
  - quick_links:   the sites you go to often (see links.py).
  - ofw_calendar:  the last synced copy of your OurFamilyWizard calendar, one
                   row per account (see ofw.py).
  - journal_entries: your journal: check-ins, notes, purchases, and what
                   really came of calendar events (see journal.py).
  - journal_files: files added to journal entries; their contents are in
                   journal_files/ beside the store.
  - bank_state, bank_accounts, bank_transactions: what SimpleFIN says about
                   your bank accounts (see bank.py).
  - dismissed_suggestions: summary items you said no to as calendar
                   suggestions, so the calendar stops offering them.
  - messages_fts:  a full-text index of messages (subject, sender, recipients,
                   body) for search; see Store.index_for_search.
"""
import os
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import (
    JSON, BigInteger, CheckConstraint, DateTime, Engine, Index, String, Text,
    and_, case, cast, create_engine, delete, event, func, literal_column, or_, select, text, tuple_,
    update,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from gmail_assist.gmail import parse

Status = Literal['pending', 'processing', 'done', 'failed']
Kind = Literal['bulk', 'personal']
# 'label':  add `label` (creating it if new_label) -- the main categorization
# 'expire': login code / sign-in link; trash once read or a day old
# 'trash', 'archive': act now
# 'review': not confident enough to act; `label` holds the best suggestion
#           and the applier leaves it for you (see review_queue())
# 'none':   looked at, deliberately left alone
Action = Literal['label', 'expire', 'trash', 'archive', 'review', 'none']
SubscriptionStatus = Literal['active', 'flagged', 'keep', 'unsubscribed']
ProposalStatus = Literal['pending', 'approved', 'rejected']
# Whether a message needs you: 'act' (something to do or a deadline), 'read'
# (worth reading, nothing to do) or 'skip'.
Attention = Literal['act', 'read', 'skip']
TodoStatus = Literal['open', 'done']
# 'note': something you wrote. 'ask': a question to a model, with its answer.
NoteKind = Literal['note', 'ask']

# Characters of a body kept in the search index.
MAX_INDEXED = 50_000
# Links are indexed as just their domain: tracking paths only add noise.
LINK = re.compile(r'https?://([^/\s<>"]+)[^\s<>"]*')

# Defaults for the settings table.
SETTINGS = {
    # The OurFamilyWizard user id of the parent you are; '' until you say.
    'ofw_me': '',
    # 'manual': proposed sub-labels wait for you in the dashboard.
    # 'auto': one is approved as soon as it has enough supporting mail.
    'label_creation': 'manual',
    # 'on': mail that arrives from a list after you unsubscribed goes to Trash.
    'trash_after_unsubscribe': 'on',
    # 'on': decisions are applied to Gmail as labels after each sync (apply.py).
    'apply_labels': 'on',
    # How the last sync of OFW's messages went (JSON, see ofw_messages.py), and
    # 'complete' once a folder's whole list has been read.
    'ofw_messages': '', 'ofw_messages_inbox': '', 'ofw_messages_sent': '',
    # Words that always mean a tag, a line each: "kids: Alex, Sam, the girls".
    'tag_words': '',
    # OFW journal entries you deleted here (JSON ids), not to import again.
    'ofw_journal_skipped': '',
    # How the last backup went (JSON, see backup.py).
    'backup': '',
    # 'on': mail rated 'act' is starred in Gmail (apply.star_act_mail).
    'star_act': 'on',
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _triageable():
    """Not in Trash or Spam. (label_ids is a JSON array stored as text:
    match the quoted name.)"""
    labels = cast(Message.label_ids, Text)
    return ~labels.like('%"TRASH"%') & ~labels.like('%"SPAM"%')


class Base(DeclarativeBase):
    type_annotation_map = {
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSON,
        list[str]: JSON,
    }


class SyncState(Base):
    __tablename__ = 'sync_state'

    account: Mapped[str] = mapped_column(String, primary_key=True)
    history_id: Mapped[str | None]
    last_sync_at: Mapped[datetime | None]
    # When serve first triaged automatically. Mail synced before this is the
    # backlog, left for `gmail-assist process`; fixed once set, so restarts
    # and downtime don't open gaps.
    triage_since: Mapped[datetime | None]


class Message(Base):
    __tablename__ = 'messages'
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'processing', 'done', 'failed')", name='status_valid'
        ),
        Index('messages_status', 'status', 'internal_date'),
        Index('messages_thread', 'account', 'thread_id'),
        Index('messages_subscription', 'account', 'subscription_key', 'internal_date'),
        Index('messages_sender', 'account', 'sender_email'),
        Index('messages_date', 'account', 'internal_date'),
    )

    account: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)
    thread_id: Mapped[str]
    history_id: Mapped[str | None]
    internal_date: Mapped[int | None] = mapped_column(BigInteger)  # ms since epoch, as Gmail returns it
    sender: Mapped[str | None] = mapped_column(Text)
    sender_email: Mapped[str | None]
    recipients: Mapped[str | None] = mapped_column(Text)
    subject: Mapped[str | None] = mapped_column(Text)
    snippet: Mapped[str | None] = mapped_column(Text)
    label_ids: Mapped[list[str]] = mapped_column(default=list)
    unread: Mapped[bool] = mapped_column(default=False)
    # Gmail has no read timestamp, so this is when sync *saw* UNREAD removed:
    # seconds after the fact with push, up to the backstop interval without.
    # Only meaningful when first_seen_unread -- mail that was already read
    # when first synced never gets one.
    read_at: Mapped[datetime | None]
    first_seen_unread: Mapped[bool] = mapped_column(default=False, server_default='0')
    # 'bulk' = has List-Unsubscribe; only headers are fetched for these.
    kind: Mapped[str] = mapped_column(String(16))
    subscription_key: Mapped[str | None]
    has_body: Mapped[bool] = mapped_column(default=False)
    payload: Mapped[dict[str, Any] | None]  # raw Gmail message resource
    synced_at: Mapped[datetime]

    status: Mapped[str] = mapped_column(String(16), default='pending', server_default='pending')
    attempts: Mapped[int] = mapped_column(default=0, server_default='0')
    claimed_at: Mapped[datetime | None]
    processed_at: Mapped[datetime | None]
    result: Mapped[dict[str, Any] | None]  # output of processing
    error: Mapped[str | None] = mapped_column(Text)
    attention: Mapped[str | None] = mapped_column(String(8))   # see Attention
    attention_by: Mapped[str | None]          # 'rule:<name>', a model, or 'user'
    # You checked it off in the dashboard (or added it to Calendar): handled.
    done_at: Mapped[datetime | None]
    done_by: Mapped[str | None]               # 'user' or 'calendar'
    # What starring 'act' mail did here (apply.star_act_mail): 'added' a star,
    # or found one you'd 'had' already (never removed). None: not starred.
    star: Mapped[str | None] = mapped_column(String(8))

    def body_text(self) -> str | None:
        return parse.body_text(self.payload) if self.has_body and self.payload else None


class Decision(Base):
    __tablename__ = 'decisions'
    __table_args__ = (
        CheckConstraint(
            "action IN ('label', 'expire', 'trash', 'archive', 'review', 'none')", name='action_valid'
        ),
        Index('decisions_message', 'account', 'message_id'),
        Index('decisions_unapplied', 'applied_at'),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account: Mapped[str]
    message_id: Mapped[str]
    action: Mapped[str] = mapped_column(String(16))
    label: Mapped[str | None]                 # e.g. 'Finance/Receipts'
    new_label: Mapped[bool] = mapped_column(default=False)
    reason: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[str]                   # 'rule:<name>' or 'llm'
    model: Mapped[str | None]
    confidence: Mapped[float | None]
    created_at: Mapped[datetime] = mapped_column(default=_now)
    applied_at: Mapped[datetime | None]
    apply_error: Mapped[str | None] = mapped_column(Text)
    # The proposed sub-label this message would go under (see LabelProposal).
    proposal_id: Mapped[int | None]


class LabelDefinition(Base):
    __tablename__ = 'label_definitions'

    account: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(primary_key=True)
    description: Mapped[str] = mapped_column(Text)
    # 'builtin' (from labels.py: updated when that changes), 'user' (edited
    # by you: left alone from then on), 'proposal' (an approved sub-label) or
    # 'deleted' (renamed or deleted; kept so labels.py can't bring it back).
    source: Mapped[str] = mapped_column(String(16))
    updated_at: Mapped[datetime] = mapped_column(default=_now)


class LabelProposal(Base):
    __tablename__ = 'label_proposals'
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'approved', 'rejected')", name='status_valid'),
        Index('label_proposals_name', 'account', 'name', unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account: Mapped[str]
    name: Mapped[str]                          # 'Parent/child'
    description: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default='pending')
    proposed_by: Mapped[str | None]            # model
    created_at: Mapped[datetime] = mapped_column(default=_now)
    decided_at: Mapped[datetime | None]
    decided_by: Mapped[str | None]             # 'user' or 'auto'


class Summary(Base):
    __tablename__ = 'summaries'
    __table_args__ = (Index('summaries_account', 'account', 'created_at'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account: Mapped[str]
    kind: Mapped[str] = mapped_column(String(16))   # 'manual' (older ones: 'morning', 'evening')
    period_start: Mapped[datetime]
    period_end: Mapped[datetime]
    content: Mapped[dict[str, Any]]           # see agent/summary.py
    model: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(default=_now)


class CalendarEvent(Base):
    __tablename__ = 'calendar_events'

    account: Mapped[str] = mapped_column(primary_key=True)
    # The summary item: its message ids and start, "id1,id2@2026-10-22T19:00".
    key: Mapped[str] = mapped_column(primary_key=True)
    event_id: Mapped[str]
    html_link: Mapped[str | None] = mapped_column(Text)
    title: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=_now)


class Trashed(Base):
    __tablename__ = 'trashed'
    __table_args__ = (Index('trashed_list', 'account', 'list_key'),)

    account: Mapped[str] = mapped_column(primary_key=True)
    message_id: Mapped[str] = mapped_column(primary_key=True)
    list_key: Mapped[str]
    had_inbox: Mapped[bool]                   # put it back there on undo
    trashed_at: Mapped[datetime] = mapped_column(default=_now)


class Note(Base):
    __tablename__ = 'notes'
    __table_args__ = (Index('notes_thread', 'account', 'thread_id', 'created_at'),
                      Index('notes_account', 'account', 'created_at'))

    id: Mapped[int] = mapped_column(primary_key=True)
    account: Mapped[str]
    message_id: Mapped[str]                   # the email it was written from
    thread_id: Mapped[str]                    # shown with every email in the thread
    kind: Mapped[str] = mapped_column(String(8))   # see NoteKind
    text: Mapped[str] = mapped_column(Text)   # the note, or the question
    answer: Mapped[str | None] = mapped_column(Text)
    model: Mapped[str | None]
    # Asks only: 'running' until the model answers, then 'done' or 'failed'.
    status: Mapped[str | None] = mapped_column(String(8))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(default=_now)
    answered_at: Mapped[datetime | None]


class Setting(Base):
    __tablename__ = 'settings'

    account: Mapped[str] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class Subscription(Base):
    __tablename__ = 'subscriptions'
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'flagged', 'keep', 'unsubscribed')", name='status_valid'
        ),
    )

    account: Mapped[str] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(primary_key=True)  # List-Id, else sender address
    sender: Mapped[str | None] = mapped_column(Text)
    sender_email: Mapped[str | None]
    unsubscribe_urls: Mapped[list[str]] = mapped_column(default=list)
    unsubscribe_mailtos: Mapped[list[str]] = mapped_column(default=list)
    one_click: Mapped[bool] = mapped_column(default=False)
    first_seen: Mapped[datetime]
    last_seen: Mapped[datetime]
    status: Mapped[str] = mapped_column(String(16), default='active', server_default='active')
    status_reason: Mapped[str | None] = mapped_column(Text)
    status_by: Mapped[str | None]             # 'user', 'llm', 'rule:<name>'
    status_at: Mapped[datetime | None]


class Todo(Base):
    __tablename__ = 'todos'
    __table_args__ = (Index('todos_account', 'account', 'status'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account: Mapped[str]
    parent_id: Mapped[int | None]             # a subtask of that to-do
    title: Mapped[str] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(8), default='open')    # see TodoStatus
    priority: Mapped[str | None] = mapped_column(String(8))           # 'high', 'medium', 'low'
    # Local wall-clock time like summary items: "2026-10-22" or "2026-10-22T19:00".
    due: Mapped[str | None] = mapped_column(String(16))
    tags: Mapped[list[str]] = mapped_column(default=list)
    message_ids: Mapped[list[str]] = mapped_column(default=list)   # the emails it's about
    source: Mapped[str] = mapped_column(String(16), default='you')    # 'you', 'email', 'summary', 'chat'
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now)
    done_at: Mapped[datetime | None]


TODO_FIELDS = ('parent_id', 'title', 'notes', 'status', 'priority', 'due', 'tags', 'message_ids',
               'source', 'created_at', 'updated_at', 'done_at')


class ChecklistTemplate(Base):
    __tablename__ = 'checklist_templates'

    id: Mapped[int] = mapped_column(primary_key=True)
    account: Mapped[str] = mapped_column(index=True)
    name: Mapped[str] = mapped_column(Text)
    steps: Mapped[list[str]] = mapped_column(default=list)     # one starting with spaces is under the one above
    due_time: Mapped[str | None]              # 'HH:MM', local: when to be done by, whatever the day
    start_time: Mapped[str | None]            # 'HH:MM', local: started by itself then, every day
    started_on: Mapped[str | None]            # the last day that was done, or passed over
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now)


class Checklist(Base):
    __tablename__ = 'checklists'

    id: Mapped[int] = mapped_column(primary_key=True)
    account: Mapped[str] = mapped_column(index=True)
    template_id: Mapped[int | None]           # what it was started from; it keeps its own copy of the steps
    name: Mapped[str] = mapped_column(Text)
    # [{'id', 'text', 'done', 'todo_id', 'sub', 'skipped'}]; with a todo_id it's that to-do's own state that counts.
    # sub: it's under the nearest one above that isn't.
    items: Mapped[list[Any]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now)
    finished_at: Mapped[datetime | None]      # you said so; one with everything ticked or skipped is finished too
    due_at: Mapped[datetime | None]           # to be done by


class QuickLink(Base):
    __tablename__ = 'quick_links'

    id: Mapped[int] = mapped_column(primary_key=True)
    account: Mapped[str] = mapped_column(index=True)
    name: Mapped[str] = mapped_column(Text)
    url: Mapped[str] = mapped_column(Text)
    username: Mapped[str | None] = mapped_column(Text)     # to copy; passwords are never kept
    position: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(default=_now)


class DismissedSuggestion(Base):
    __tablename__ = 'dismissed_suggestions'

    account: Mapped[str] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(primary_key=True)    # gcal.item_key of the summary item
    created_at: Mapped[datetime] = mapped_column(default=_now)


class OfwCalendar(Base):
    __tablename__ = 'ofw_calendar'

    account: Mapped[str] = mapped_column(primary_key=True)
    # The days covered, and ofw.parse_calendar's result; null until a sync works.
    first: Mapped[str | None] = mapped_column(String(10))
    last: Mapped[str | None] = mapped_column(String(10))
    data: Mapped[dict[str, Any] | None]
    synced_at: Mapped[datetime | None]
    tried_at: Mapped[datetime]
    error: Mapped[str | None] = mapped_column(Text)    # why the latest try failed, if it did


class OfwMessage(Base):
    __tablename__ = 'ofw_messages'
    __table_args__ = (Index('ofw_messages_sent', 'account', 'sent'),)

    account: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)     # OFW's
    folder: Mapped[str]                                   # inbox | sent
    subject: Mapped[str] = mapped_column(Text)
    sender: Mapped[str]
    recipients: Mapped[list[Any]] = mapped_column(JSON)   # [{name, viewed}], viewed: when they first did
    sent: Mapped[str] = mapped_column(String(19))         # local time, "2026-10-22T19:00:05"
    read: Mapped[bool]                                    # you have opened it in OFW
    files: Mapped[int]                                    # how many are attached, in OFW
    body: Mapped[str | None] = mapped_column(Text)        # null until it can be read safely
    first_seen: Mapped[datetime] = mapped_column(default=_now)


class JournalEntry(Base):
    __tablename__ = 'journal_entries'
    __table_args__ = (Index('journal_day', 'account', 'day'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    account: Mapped[str]
    day: Mapped[str] = mapped_column(String(10))          # local date, "2026-10-22"
    at: Mapped[str | None] = mapped_column(String(5))     # local time, "19:00"
    kind: Mapped[str] = mapped_column(String(16))         # see journal.KINDS
    ref: Mapped[str | None] = mapped_column(Text)         # the calendar event: journal.event_ref
    text: Mapped[str] = mapped_column(Text, default='')
    data: Mapped[dict[str, Any]] = mapped_column(default=dict)    # the kind's own fields, see journal.clean
    # Earlier versions, oldest first: {'until': when replaced, 'at', 'text', 'data'}.
    history: Mapped[list[Any]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(default=_now)
    updated_at: Mapped[datetime] = mapped_column(default=_now)


class JournalFile(Base):
    __tablename__ = 'journal_files'

    id: Mapped[str] = mapped_column(String(24), primary_key=True)    # also its name on disk
    account: Mapped[str]
    name: Mapped[str] = mapped_column(Text)               # as you had it
    type: Mapped[str]
    size: Mapped[int]
    sha256: Mapped[str] = mapped_column(String(64))       # of what was uploaded, to show it's unchanged
    created_at: Mapped[datetime] = mapped_column(default=_now)


class BankState(Base):
    __tablename__ = 'bank_state'

    account: Mapped[str] = mapped_column(primary_key=True)
    synced_at: Mapped[datetime | None]                    # the last sync that worked
    tried_at: Mapped[datetime | None]
    error: Mapped[str | None] = mapped_column(Text)       # why the latest try failed, if it did
    messages: Mapped[list[str]] = mapped_column(default=list)     # what SimpleFIN wants you told
    requests: Mapped[list[Any]] = mapped_column(JSON, default=list)    # when the last day's were made


class BankAccount(Base):
    __tablename__ = 'bank_accounts'

    account: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)     # connection|account
    name: Mapped[str]
    bank: Mapped[str]
    currency: Mapped[str]
    balance: Mapped[int | None] = mapped_column(BigInteger)       # cents
    balance_at: Mapped[datetime | None]


class BankTransaction(Base):
    __tablename__ = 'bank_transactions'
    __table_args__ = (Index('bank_transactions_day', 'account', 'day'),)

    account: Mapped[str] = mapped_column(primary_key=True)
    id: Mapped[str] = mapped_column(primary_key=True)     # connection|account|transaction
    bank_account: Mapped[str]
    day: Mapped[str] = mapped_column(String(10))
    cents: Mapped[int] = mapped_column(BigInteger)        # below zero: money out
    pending: Mapped[bool]
    title: Mapped[str] = mapped_column(Text)
    description: Mapped[str] = mapped_column(Text)
    raw: Mapped[dict[str, Any]]                           # as SimpleFIN sent it
    first_seen: Mapped[datetime] = mapped_column(default=_now)


class BankCategory(Base):
    __tablename__ = 'bank_categories'

    account: Mapped[str] = mapped_column(primary_key=True)
    payee: Mapped[str] = mapped_column(primary_key=True)  # see bank.payee_key
    category: Mapped[str]
    yours: Mapped[bool]                                   # chosen by you, not the model


JOURNAL_FIELDS = ('id', 'day', 'at', 'kind', 'ref', 'text', 'data', 'history', 'created_at', 'updated_at')


def _data_dir() -> Path:
    base = os.environ.get('XDG_DATA_HOME') or Path.home() / '.local' / 'share'
    return Path(base) / 'gmail_assist'


def default_db_path() -> Path:
    return Path(os.environ.get('GMAIL_ASSIST_DB') or _data_dir() / 'store.db')


def make_engine(path: Path) -> Engine:
    engine = create_engine(f'sqlite:///{path}')

    # pysqlite's own transaction handling defers BEGIN and ignores the lock
    # mode; take it over (SQLAlchemy's documented recipe). Writes use
    # IMMEDIATE so two workers can't claim the same pending rows; reads (the
    # read_only execution option, see Store.ReadSession) use a plain BEGIN,
    # which in WAL mode never waits on a writer.
    @event.listens_for(engine, 'connect')
    def _on_connect(dbapi_conn, _record):
        dbapi_conn.isolation_level = None
        dbapi_conn.execute('PRAGMA journal_mode=WAL')
        # Generous: a WAL checkpoint on slow storage can hold the write lock
        # for several seconds, and waiting beats failing.
        dbapi_conn.execute('PRAGMA busy_timeout=30000')

    @event.listens_for(engine, 'begin')
    def _on_begin(conn):
        read_only = conn.get_execution_options().get('read_only', False)
        conn.exec_driver_sql('BEGIN' if read_only else 'BEGIN IMMEDIATE')

    return engine


def _message_row(account: str, m: dict, now: datetime) -> dict[str, Any]:
    unsub = parse.unsubscribe(m)
    label_ids = m.get('labelIds', [])
    return {
        'account': account,
        'id': m['id'],
        'thread_id': m['threadId'],
        'history_id': m.get('historyId'),
        'internal_date': int(m['internalDate']) if 'internalDate' in m else None,
        'sender': parse.header(m, 'From'),
        'sender_email': parse.sender_email(m),
        'recipients': parse.header(m, 'To'),
        'subject': parse.header(m, 'Subject'),
        'snippet': m.get('snippet'),
        'label_ids': label_ids,
        'unread': 'UNREAD' in label_ids,
        'first_seen_unread': 'UNREAD' in label_ids,
        'kind': 'bulk' if unsub else 'personal',
        'subscription_key': (parse.list_id(m) or parse.sender_email(m)) if unsub else None,
        # format='metadata' responses have no body parts at all.
        'has_body': 'parts' in m.get('payload', {}) or 'data' in m.get('payload', {}).get('body', {}),
        'payload': m,
        'synced_at': now,
    }


def _read_at(new_unread, now: datetime):
    """SQL for messages.read_at given the incoming unread value (a bool, or
    a column like excluded.unread in an upsert). In an UPDATE, Message.unread
    and Message.read_at still mean the old row."""
    if isinstance(new_unread, bool):
        if new_unread:
            return None                                       # (marked) unread: clear it
        return case((Message.unread, now), else_=Message.read_at)  # just read: stamp it
    return case(
        (Message.unread & ~new_unread, now),
        (new_unread, None),
        else_=Message.read_at,
    )


def _migrate(engine: Engine) -> None:
    """Bring tables created by older versions up to date. create_all() only
    creates missing tables: new columns are added with ALTER TABLE, and since
    SQLite can't alter a CHECK constraint, a changed one means rebuilding the
    table and copying its rows across."""
    with engine.begin() as conn:
        if 'triage_since' not in {r[1] for r in conn.exec_driver_sql('PRAGMA table_info(sync_state)')}:
            conn.exec_driver_sql('ALTER TABLE sync_state ADD COLUMN triage_since DATETIME')

        columns = {row[1] for row in conn.exec_driver_sql('PRAGMA table_info(messages)')}
        if 'read_at' not in columns:
            conn.exec_driver_sql('ALTER TABLE messages ADD COLUMN read_at DATETIME')
        if 'first_seen_unread' not in columns:
            conn.exec_driver_sql(
                'ALTER TABLE messages ADD COLUMN first_seen_unread BOOLEAN NOT NULL DEFAULT 0'
            )
            # Still unread now means it was unread when first seen; for read
            # mail there's no way to know, so it stays 0 (no read time).
            conn.exec_driver_sql('UPDATE messages SET first_seen_unread = unread')

        sql = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'decisions'"
        ).scalar()
        if "'review'" not in sql:
            # Added the 'review' action.
            conn.exec_driver_sql('ALTER TABLE decisions RENAME TO decisions_old')
            for index in Decision.__table__.indexes:
                conn.exec_driver_sql(f'DROP INDEX IF EXISTS {index.name}')
            Decision.__table__.create(conn)
            old = ', '.join(r[1] for r in conn.exec_driver_sql('PRAGMA table_info(decisions_old)'))
            conn.exec_driver_sql(f'INSERT INTO decisions ({old}) SELECT {old} FROM decisions_old')
            conn.exec_driver_sql('DROP TABLE decisions_old')

        if 'proposal_id' not in {r[1] for r in conn.exec_driver_sql('PRAGMA table_info(decisions)')}:
            conn.exec_driver_sql('ALTER TABLE decisions ADD COLUMN proposal_id INTEGER')
        columns = {r[1] for r in conn.exec_driver_sql('PRAGMA table_info(messages)')}
        if 'attention' not in columns:
            conn.exec_driver_sql('ALTER TABLE messages ADD COLUMN attention VARCHAR(8)')
            conn.exec_driver_sql('ALTER TABLE messages ADD COLUMN attention_by VARCHAR')
        if 'done_at' not in columns:
            conn.exec_driver_sql('ALTER TABLE messages ADD COLUMN done_at DATETIME')
            conn.exec_driver_sql('ALTER TABLE messages ADD COLUMN done_by VARCHAR')
        if 'star' not in columns:
            conn.exec_driver_sql('ALTER TABLE messages ADD COLUMN star VARCHAR(8)')
        for table, column in (('checklist_templates', 'due_time VARCHAR'), ('checklist_templates', 'start_time VARCHAR'),
                              ('checklist_templates', 'started_on VARCHAR'), ('checklists', 'due_at DATETIME')):
            if column.split()[0] not in {r[1] for r in conn.exec_driver_sql(f'PRAGMA table_info({table})')}:
                conn.exec_driver_sql(f'ALTER TABLE {table} ADD COLUMN {column}')
        # create_all() doesn't add indexes to tables that already exist.
        conn.exec_driver_sql(
            'CREATE INDEX IF NOT EXISTS messages_sender ON messages (account, sender_email)'
        )
        conn.exec_driver_sql(
            'CREATE INDEX IF NOT EXISTS messages_date ON messages (account, internal_date)'
        )
        # Full-text search. Its rowid is the message's rowid; `id` is kept too,
        # since a VACUUM can renumber rowids (index_for_search then redoes them).
        conn.exec_driver_sql(
            'CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5('
            "id UNINDEXED, subject, sender, recipients, body, tokenize='porter unicode61 remove_diacritics 2')"
        )


class Store:
    def __init__(self, path: Path | str | None = None):
        path = Path(path) if path else default_db_path()
        self.path = path
        # Message bodies are private, so keep the directory user-only.
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Create the file 0600 before SQLite opens it: the -wal/-shm files
        # (which hold message data too) copy the database file's permissions.
        # Only when it doesn't exist yet: SQLite's locks are POSIX locks, and
        # closing *any* descriptor for the file drops every lock this process
        # holds on it -- with other Stores open in the process (serve has
        # several), another process could then think it's alone and delete
        # the WAL out from under them.
        if not path.exists():
            try:
                os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
            except FileExistsError:
                pass
        os.chmod(path, 0o600)
        self.engine = make_engine(path)
        Base.metadata.create_all(self.engine)
        _migrate(self.engine)
        # Session for writes (takes the write lock); ReadSession for lookups.
        self.Session = sessionmaker(self.engine, expire_on_commit=False)
        self.ReadSession = sessionmaker(self.engine.execution_options(read_only=True),
                                        expire_on_commit=False)

    def close(self) -> None:
        self.engine.dispose()

    def __enter__(self) -> 'Store':
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- sync state ---------------------------------------------------------

    def get_history_id(self, account: str) -> str | None:
        with self.ReadSession() as s:
            state = s.get(SyncState, account)
            return state.history_id if state else None

    def set_history_id(self, account: str, history_id: str) -> None:
        stmt = insert(SyncState).values(account=account, history_id=history_id, last_sync_at=_now())
        stmt = stmt.on_conflict_do_update(
            index_elements=[SyncState.account],
            set_={'history_id': stmt.excluded.history_id, 'last_sync_at': stmt.excluded.last_sync_at},
        )
        with self.Session.begin() as s:
            s.execute(stmt)

    def account(self) -> str | None:
        """The account this store syncs (the first, if there were several)."""
        with self.ReadSession() as s:
            return s.scalar(select(SyncState.account).order_by(SyncState.account).limit(1))

    def triage_since(self, account: str) -> datetime:
        """The account's triage cutoff, set to now the first time it's asked for."""
        stmt = insert(SyncState).values(account=account, triage_since=_now())
        stmt = stmt.on_conflict_do_update(
            index_elements=[SyncState.account],
            set_={'triage_since': func.coalesce(SyncState.triage_since, stmt.excluded.triage_since)},
        )
        with self.Session.begin() as s:
            s.execute(stmt)
            # SQLite returns it without a zone; it's stored as UTC.
            return s.get(SyncState, account).triage_since.replace(tzinfo=timezone.utc)

    # -- writing synced messages --------------------------------------------

    def upsert_messages(self, account: str, messages: Iterable[dict]) -> int:
        """Store Gmail message resources (from users.messages.get).

        New messages are queued as 'pending'. A message that was already
        stored has its data refreshed but keeps its processing status, so
        re-syncing doesn't reprocess everything. Bulk mail also updates its
        subscription row. Returns rows written.
        """
        now = _now()
        messages = list(messages)
        rows = [_message_row(account, m, now) for m in messages]
        if not rows:
            return 0
        stmt = insert(Message)
        stmt = stmt.on_conflict_do_update(
            index_elements=[Message.account, Message.id],
            set_={
                **{
                    col: getattr(stmt.excluded, col)
                    for col in ('history_id', 'label_ids', 'unread', 'payload', 'has_body', 'synced_at')
                },
                # first_seen_unread is deliberately left as first inserted.
                'read_at': _read_at(stmt.excluded.unread, now),
            },
        )
        with self.Session.begin() as s:
            s.execute(stmt, rows)
            for m, row in zip(messages, rows):
                if row['subscription_key']:
                    self._touch_subscription(s, account, row, parse.unsubscribe(m))
        return len(rows)

    @staticmethod
    def _touch_subscription(s, account: str, row: dict, unsub: parse.Unsubscribe) -> None:
        seen = (
            datetime.fromtimestamp(row['internal_date'] / 1000, timezone.utc)
            if row['internal_date'] else row['synced_at']
        )
        stmt = insert(Subscription).values(
            account=account,
            key=row['subscription_key'],
            sender=row['sender'],
            sender_email=row['sender_email'],
            unsubscribe_urls=unsub.urls,
            unsubscribe_mailtos=unsub.mailtos,
            one_click=unsub.one_click,
            first_seen=seen,
            last_seen=seen,
        )
        newer = stmt.excluded.last_seen > Subscription.last_seen
        stmt = stmt.on_conflict_do_update(
            index_elements=[Subscription.account, Subscription.key],
            set_={
                # Only the newest message's headers describe the list now.
                **{
                    col: case((newer, getattr(stmt.excluded, col)), else_=getattr(Subscription, col))
                    for col in ('sender', 'sender_email', 'unsubscribe_urls',
                                'unsubscribe_mailtos', 'one_click', 'last_seen')
                },
                'first_seen': func.min(Subscription.first_seen, stmt.excluded.first_seen),
            },
        )
        s.execute(stmt)

    def set_labels(self, account: str, labels: dict[str, list[str]]) -> int:
        """Update label_ids for already-stored messages ({message_id: labelIds}),
        e.g. from history labelsAdded/labelsRemoved. Unknown ids are ignored."""
        now = _now()
        with self.Session.begin() as s:
            n = 0
            for id, label_ids in labels.items():
                unread = 'UNREAD' in label_ids
                n += s.execute(
                    update(Message)
                    .where(Message.account == account, Message.id == id)
                    .values(label_ids=label_ids, unread=unread, read_at=_read_at(unread, now))
                ).rowcount
        return n

    def delete_messages(self, account: str, ids: Iterable[str]) -> None:
        """Drop messages deleted upstream (history 'messagesDeleted')."""
        with self.Session.begin() as s:
            s.execute(delete(Message).where(Message.account == account, Message.id.in_(list(ids))))

    def known_ids(self, account: str, ids: Iterable[str]) -> set[str]:
        ids = list(ids)
        with self.ReadSession() as s:
            return set(s.scalars(
                select(Message.id).where(Message.account == account, Message.id.in_(ids))
            ))

    # -- batch processing queue ---------------------------------------------

    def claim_batch(self, limit: int = 50, account: str | None = None,
                    kind: Kind | None = None, synced_since: datetime | None = None,
                    newest_first: bool = False) -> list[Message]:
        """Atomically move up to `limit` pending messages to 'processing',
        oldest first unless `newest_first`. `synced_since` limits it to
        messages synced at or after that time. Mail in Trash or Spam waits:
        it's triaged if it ever comes back out."""
        pending = select(Message.account, Message.id).where(Message.status == 'pending', _triageable())
        if account:
            pending = pending.where(Message.account == account)
        if kind:
            pending = pending.where(Message.kind == kind)
        if synced_since is not None:
            pending = pending.where(Message.synced_at >= synced_since)
        order = Message.internal_date.desc() if newest_first else Message.internal_date
        pending = pending.order_by(order).limit(limit)

        with self.Session.begin() as s:
            claimed = s.scalars(
                update(Message)
                .where(tuple_(Message.account, Message.id).in_(pending))
                .values(status='processing', claimed_at=_now(), attempts=Message.attempts + 1)
                .returning(Message),
                execution_options={'synchronize_session': False},
            ).all()
        # RETURNING order is unspecified.
        return sorted(claimed, key=lambda m: m.internal_date or 0, reverse=newest_first)

    def mark_done(self, account: str, id: str, result: dict[str, Any] | None = None) -> None:
        with self.Session.begin() as s:
            s.execute(
                update(Message)
                .where(Message.account == account, Message.id == id)
                .values(status='done', processed_at=_now(), result=result, error=None)
            )

    def mark_failed(self, account: str, id: str, error: str) -> None:
        with self.Session.begin() as s:
            s.execute(
                update(Message)
                .where(Message.account == account, Message.id == id)
                .values(status='failed', processed_at=_now(), error=error)
            )

    def requeue(self, *, failed: bool = True, stale_after_s: int | None = 3600,
                max_attempts: int = 3) -> int:
        """Put work back to 'pending': failed rows, and rows stuck in
        'processing' longer than stale_after_s (e.g. a crashed run).
        Rows that already hit max_attempts are left alone."""
        conds = []
        if failed:
            conds.append(Message.status == 'failed')
        if stale_after_s is not None:
            cutoff = _now() - timedelta(seconds=stale_after_s)
            conds.append((Message.status == 'processing') & (Message.claimed_at < cutoff))
        if not conds:
            return 0
        with self.Session.begin() as s:
            res = s.execute(
                update(Message)
                .where(or_(*conds), Message.attempts < max_attempts)
                .values(status='pending', claimed_at=None)
            )
        return res.rowcount

    def pending_count(self, account: str, synced_since: datetime | None = None) -> int:
        q = select(func.count()).where(Message.account == account, Message.status == 'pending', _triageable())
        if synced_since is not None:
            q = q.where(Message.synced_at >= synced_since)
        with self.ReadSession() as s:
            return s.scalar(q)

    def counts(self) -> dict[str, int]:
        with self.ReadSession() as s:
            rows = s.execute(select(Message.status, func.count()).group_by(Message.status))
            return {status: n for status, n in rows}

    def get_message(self, account: str, id: str) -> Message | None:
        with self.ReadSession() as s:
            return s.get(Message, (account, id))

    # -- decisions ----------------------------------------------------------

    def record_decision(self, account: str, message_id: str, action: Action, *,
                        decided_by: str, label: str | None = None, new_label: bool = False,
                        reason: str | None = None, model: str | None = None,
                        confidence: float | None = None, proposal: str | None = None,
                        proposal_description: str | None = None,
                        proposed_by: str | None = None) -> Decision:
        """Append a decision. Nothing touches Gmail here; the applier reads
        unapplied decisions later (and a dry run just never applies them).

        `proposal` names a sub-label this message supports (it's labelled
        with the parent meanwhile); the proposal is created if it's new."""
        if action == 'label' and not label:
            raise ValueError("action='label' needs a label")
        decision = Decision(
            account=account, message_id=message_id, action=action, label=label,
            new_label=new_label, reason=reason, decided_by=decided_by, model=model,
            confidence=confidence,
        )
        with self.Session.begin() as s:
            if proposal:
                s.execute(insert(LabelProposal).values(
                    account=account, name=proposal, description=proposal_description or '',
                    status='pending', proposed_by=proposed_by or model, created_at=_now(),
                ).on_conflict_do_nothing())
                decision.proposal_id = s.scalar(select(LabelProposal.id).where(
                    LabelProposal.account == account, LabelProposal.name == proposal))
            s.add(decision)
        return decision

    @staticmethod
    def _topic(q):
        """Only decisions that say what a message is about: not the rule-added
        Me tag."""
        from gmail_assist.agent.labels import ME_LABEL

        return q.where(~((Decision.action == 'label') & (Decision.label == ME_LABEL)))

    def _latest_topic(self, account: str):
        """Subquery: the id of each message's latest topic decision. Later
        decisions (your corrections, an approved sub-label) replace earlier ones."""
        return self._topic(
            select(func.max(Decision.id).label('id')).where(Decision.account == account)
        ).group_by(Decision.message_id).subquery()

    def sender_history(self, account: str, sender_email: str, limit: int = 20) -> list[Decision]:
        """The latest topic decision for each of this sender's recent
        messages, newest first. Labels copied from a thread or from sender
        history itself are left out, so history only counts independent
        judgements (a model's, yours, or an approved sub-label)."""
        latest = self._latest_topic(account)
        q = (
            select(Decision)
            .join(latest, latest.c.id == Decision.id)
            .join(Message, (Message.account == Decision.account) & (Message.id == Decision.message_id))
            .where(Message.sender_email == sender_email,
                   Decision.decided_by.not_in(['thread', 'sender']))
            .order_by(Decision.id.desc())
            .limit(limit)
        )
        with self.ReadSession() as s:
            return list(s.scalars(q))

    def sender_histories(self, account: str) -> dict[str, dict[str, Any]]:
        """sender_history() for every sender at once, as {sender_email:
        {'kind', 'history': [Decision, ...] newest first, 'shortcuts': n}},
        where shortcuts counts messages labelled from that history."""
        latest = self._latest_topic(account)
        q = (
            select(Decision, Message.sender_email, Message.kind)
            .join(latest, latest.c.id == Decision.id)
            .join(Message, (Message.account == Decision.account) & (Message.id == Decision.message_id))
            .where(Message.sender_email.isnot(None))
            .order_by(Decision.id.desc())
        )
        senders: dict[str, dict[str, Any]] = {}
        with self.ReadSession() as s:
            for d, sender, kind in s.execute(q):
                entry = senders.setdefault(sender, {'kind': kind, 'history': [], 'shortcuts': 0})
                if d.decided_by == 'sender':
                    entry['shortcuts'] += 1
                elif d.decided_by != 'thread':
                    entry['history'].append(d)
        return senders

    def recent_on_label(self, account: str, label: str, limit: int = 15,
                        exclude_id: str | None = None) -> list[Message]:
        """Messages whose current topic label is `label`, newest first."""
        latest = self._latest_topic(account)
        q = (
            select(Message)
            .join(Decision, (Message.account == Decision.account) & (Message.id == Decision.message_id))
            .join(latest, latest.c.id == Decision.id)
            .where(Decision.action == 'label', Decision.label == label)
            .order_by(Message.internal_date.desc())
            .limit(limit)
        )
        if exclude_id:
            q = q.where(Message.id != exclude_id)
        with self.ReadSession() as s:
            return list(s.scalars(q))

    def recent_decisions(self, account: str, limit: int = 100, action: Action | None = None,
                         decided_by: str | None = None) -> list[tuple[Decision, Message]]:
        """Each message's current topic decision, newest message first."""
        latest = self._latest_topic(account)
        q = (
            select(Decision, Message)
            .join(latest, latest.c.id == Decision.id)
            .join(Message, (Message.account == Decision.account) & (Message.id == Decision.message_id))
            .order_by(Message.internal_date.desc())
            .limit(limit)
        )
        if action:
            q = q.where(Decision.action == action)
        if decided_by:
            q = q.where(Decision.decided_by == decided_by)
        with self.ReadSession() as s:
            return [(d, m) for d, m in s.execute(q)]

    def decision_log(self, account: str, since: datetime) -> list[tuple[datetime, str, str | None, str, str | None]]:
        """Topic decisions made since `since`: (created_at UTC, decided_by,
        model, action, reason), oldest first."""
        q = self._topic(
            select(Decision.created_at, Decision.decided_by, Decision.model, Decision.action, Decision.reason)
            .where(Decision.account == account, Decision.created_at >= since)
        ).order_by(Decision.created_at)
        with self.ReadSession() as s:
            return [(c.replace(tzinfo=timezone.utc), *rest) for c, *rest in s.execute(q)]

    def attention_counts(self, account: str, received_since: datetime) -> dict[str, int]:
        q = (select(Message.attention, func.count())
             .where(Message.account == account, Message.attention.isnot(None),
                    Message.internal_date >= int(received_since.timestamp() * 1000))
             .group_by(Message.attention))
        with self.ReadSession() as s:
            return {k: n for k, n in s.execute(q)}

    def decision_counts(self, account: str, since: datetime) -> dict[str, int]:
        """Topic decisions made since `since`, by who made them: 'local' or
        'claude' for a model, else decided_by ('rule:...', 'thread', 'sender',
        'user', 'proposal'), plus 'review' for those left to you."""
        who = case(
            (Decision.action == 'review', 'review'),
            (Decision.decided_by != 'llm', Decision.decided_by),
            (Decision.model.like('local:%'), 'local'),
            else_='claude',
        )
        q = self._topic(
            select(who, func.count()).where(Decision.account == account, Decision.created_at >= since)
        ).group_by(who)
        with self.ReadSession() as s:
            return {k: n for k, n in s.execute(q)}

    # -- label definitions and proposals --------------------------------------

    def seed_definitions(self, account: str, definitions: dict[str, str]) -> None:
        """Add labels.py's definitions, and update ones still as labels.py
        wrote them; a definition you edited in the dashboard is kept."""
        stmt = insert(LabelDefinition).values([
            {'account': account, 'name': name, 'description': desc, 'source': 'builtin',
             'updated_at': _now()}
            for name, desc in definitions.items()
        ])
        stmt = stmt.on_conflict_do_update(
            index_elements=[LabelDefinition.account, LabelDefinition.name],
            set_={'description': stmt.excluded.description, 'updated_at': stmt.excluded.updated_at},
            where=(LabelDefinition.source == 'builtin')
                  & (LabelDefinition.description != stmt.excluded.description),
        )
        with self.Session.begin() as s:
            s.execute(stmt)

    def definitions(self, account: str) -> list[LabelDefinition]:
        """Labels in use (not renamed or deleted)."""
        with self.ReadSession() as s:
            return list(s.scalars(
                select(LabelDefinition)
                .where(LabelDefinition.account == account, LabelDefinition.source != 'deleted')
                .order_by(LabelDefinition.name)
            ))

    @staticmethod
    def _retire(s, account: str, name: str) -> None:
        s.execute(update(LabelDefinition)
                  .where(LabelDefinition.account == account, LabelDefinition.name == name)
                  .values(source='deleted', updated_at=_now()))

    def set_definition(self, account: str, name: str, description: str,
                       source: str = 'user') -> None:
        stmt = insert(LabelDefinition).values(
            account=account, name=name, description=description, source=source, updated_at=_now())
        stmt = stmt.on_conflict_do_update(
            index_elements=[LabelDefinition.account, LabelDefinition.name],
            set_={'description': stmt.excluded.description, 'source': stmt.excluded.source,
                  'updated_at': stmt.excluded.updated_at},
        )
        with self.Session.begin() as s:
            s.execute(stmt)

    def proposals(self, account: str, status: ProposalStatus | None = None) -> list[dict[str, Any]]:
        """Proposals with their support: messages that would move there (whose
        current label is still the proposal's parent) and distinct senders."""
        latest = self._latest_topic(account)
        support = (
            select(Decision.proposal_id,
                   func.count(Decision.id).label('messages'),
                   func.count(func.distinct(Message.sender_email)).label('senders'))
            .join(latest, latest.c.id == Decision.id)
            .join(Message, (Message.account == Decision.account) & (Message.id == Decision.message_id))
            .where(Decision.proposal_id.isnot(None))
            .group_by(Decision.proposal_id)
            .subquery()
        )
        q = (
            select(LabelProposal, support.c.messages, support.c.senders)
            .outerjoin(support, support.c.proposal_id == LabelProposal.id)
            .where(LabelProposal.account == account)
            .order_by(LabelProposal.created_at.desc())
        )
        if status:
            q = q.where(LabelProposal.status == status)
        with self.ReadSession() as s:
            return [{'proposal': p, 'messages': n or 0, 'senders': k or 0} for p, n, k in s.execute(q)]

    def proposal_messages(self, account: str, proposal_id: int) -> list[Message]:
        """The messages currently supporting a proposal, newest first."""
        latest = self._latest_topic(account)
        q = (
            select(Message)
            .join(Decision, (Message.account == Decision.account) & (Message.id == Decision.message_id))
            .join(latest, latest.c.id == Decision.id)
            .where(Decision.proposal_id == proposal_id)
            .order_by(Message.internal_date.desc())
        )
        with self.ReadSession() as s:
            return list(s.scalars(q))

    def decide_proposal(self, account: str, proposal_id: int, status: ProposalStatus, *,
                        by: str, name: str | None = None, description: str | None = None) -> int:
        """Approve or reject a proposal, optionally renaming it or rewording
        its definition first. Approving adds the definition and relabels the
        messages that supported it (the applier creates the Gmail label).
        Returns how many messages were relabelled."""
        support = self.proposal_messages(account, proposal_id)
        with self.Session.begin() as s:
            p = s.get(LabelProposal, proposal_id)
            if p is None or p.account != account:
                raise KeyError(f'no proposal {proposal_id}')
            if name and name != p.name:
                if name.rsplit('/', 1)[0] != p.name.rsplit('/', 1)[0]:
                    raise ValueError(f'{name!r} must stay under {p.name.rsplit("/", 1)[0]!r}')
                p.name = name
            if description:
                p.description = description
            p.status, p.decided_at, p.decided_by = status, _now(), by
            if status != 'approved':
                return 0
            s.merge(LabelDefinition(account=account, name=p.name, description=p.description,
                                    source='proposal', updated_at=_now()))
            for msg in support:
                s.add(Decision(
                    account=account, message_id=msg.id, action='label', label=p.name,
                    new_label=True, decided_by='proposal', model=p.proposed_by,
                    reason=f'sub-label approved ({by})', proposal_id=p.id,
                ))
        return len(support)

    def create_label(self, account: str, name: str, description: str) -> None:
        """A label you defined in the dashboard. A sub-label's parent must exist."""
        name, description = name.strip(), description.strip()
        defined = {d.name for d in self.definitions(account)}
        if not name or not description:
            raise ValueError('a label needs a name and a definition')
        if name in defined:
            raise ValueError(f'{name!r} already exists')
        if '/' in name and name.rsplit('/', 1)[0] not in defined:
            raise ValueError(f'parent {name.rsplit("/", 1)[0]!r} does not exist')
        self.set_definition(account, name, description, source='user')

    def label_counts(self, account: str, received_since: datetime | None = None) -> dict[str, int]:
        """Messages currently on each label (received since then, if given)."""
        latest = self._latest_topic(account)
        q = (select(Decision.label, func.count())
             .join(latest, latest.c.id == Decision.id)
             .where(Decision.action == 'label')
             .group_by(Decision.label))
        if received_since:
            q = (q.join(Message, (Message.account == Decision.account) & (Message.id == Decision.message_id))
                 .where(Message.internal_date >= int(received_since.timestamp() * 1000)))
        with self.ReadSession() as s:
            return {label: n for label, n in s.execute(q)}

    def rename_label(self, account: str, old: str, new: str) -> int:
        """Rename a label and its sub-labels, moving their messages along.
        Renaming onto an existing label merges into it (its definition is
        kept). Returns how many messages moved."""
        new = new.strip()
        definitions = {d.name: d for d in self.definitions(account)}
        if old not in definitions:
            raise ValueError(f'unknown label {old!r}')
        if not new or new == old:
            raise ValueError('give a different name')
        if new.startswith(old + '/'):
            raise ValueError("a label can't move under itself")
        if '/' in new and new.rsplit('/', 1)[0] not in definitions:
            raise ValueError(f'parent {new.rsplit("/", 1)[0]!r} does not exist')
        renames = {name: new + name[len(old):] for name in definitions
                   if name == old or name.startswith(old + '/')}
        latest = self._latest_topic(account)
        moved = 0
        with self.Session.begin() as s:
            current = s.execute(
                select(Decision.message_id, Decision.label)
                .join(latest, latest.c.id == Decision.id)
                .where(Decision.action == 'label', Decision.label.in_(list(renames)))
            ).all()
            for message_id, label in current:
                s.add(Decision(account=account, message_id=message_id, action='label',
                               label=renames[label], decided_by='user',
                               reason=f'label {label!r} renamed', confidence=1.0))
                moved += 1
            for name, target in renames.items():
                d = definitions[name]
                if target not in definitions:
                    # merge: the target may be a retired label coming back.
                    s.merge(LabelDefinition(account=account, name=target, description=d.description,
                                            source='user', updated_at=_now()))
                self._retire(s, account, name)
        return moved

    def delete_label(self, account: str, name: str) -> None:
        """Remove a label nothing is on and nothing sits under."""
        defined = {d.name for d in self.definitions(account)}
        if name not in defined:
            raise ValueError(f'unknown label {name!r}')
        if any(other.startswith(name + '/') for other in defined):
            raise ValueError('it has sub-labels: rename or delete those first')
        if n := self.label_counts(account).get(name):
            raise ValueError(f'{n} emails are on it: merge it into another label instead')
        with self.Session.begin() as s:
            self._retire(s, account, name)

    # -- attention and summaries ----------------------------------------------

    def set_attention(self, account: str, message_id: str, level: Attention, by: str) -> None:
        with self.Session.begin() as s:
            s.execute(update(Message)
                      .where(Message.account == account, Message.id == message_id)
                      .values(attention=level, attention_by=by))

    def star_plan(self, account: str) -> tuple[list[tuple[str, bool]], list[str]]:
        """(messages to star, each with whether Gmail has it starred already;
        messages whose star to take back). 'act' mail is starred once: a star
        you remove in Gmail stays off. A star this added is taken back only
        when you rate the message something else; yours are never touched."""
        with self.ReadSession() as s:
            to_star = s.execute(select(Message.id, Message.label_ids).where(
                Message.account == account, Message.attention == 'act',
                Message.star.is_(None), _triageable())).all()
            to_unstar = s.scalars(select(Message.id).where(
                Message.account == account, Message.star == 'added',
                Message.attention != 'act', Message.attention_by == 'user')).all()
        return [(id, 'STARRED' in labels) for id, labels in to_star], list(to_unstar)

    def set_star(self, account: str, ids: list[str], star: str | None) -> None:
        """Record what was done to these messages' stars, and mirror it in
        label_ids so it's right before the next sync."""
        with self.Session.begin() as s:
            for m in s.scalars(select(Message).where(Message.account == account, Message.id.in_(ids))):
                m.star = star
                labels = [l for l in m.label_ids if l != 'STARRED']
                m.label_ids = labels + ['STARRED'] if star else labels

    def attention_messages(self, account: str, levels: list[str], since: datetime,
                           until: datetime | None = None, unread_only: bool = False,
                           open_only: bool = False) -> list[tuple[Message, Decision | None]]:
        """Messages received in [since, until) at these attention levels,
        newest first, each with its current topic decision. `open_only`
        leaves out what you've checked off."""
        latest = self._latest_topic(account)
        current = (select(Decision).join(latest, latest.c.id == Decision.id)).subquery()
        q = (
            select(Message, current.c.id)
            .outerjoin(current, (current.c.account == Message.account)
                       & (current.c.message_id == Message.id))
            .where(Message.account == account, Message.attention.in_(levels),
                   Message.internal_date >= int(since.timestamp() * 1000))
            .order_by(Message.internal_date.desc())
        )
        if until:
            q = q.where(Message.internal_date < int(until.timestamp() * 1000))
        if unread_only:
            q = q.where(Message.unread)
        if open_only:
            q = q.where(Message.done_at.is_(None))
        with self.ReadSession() as s:
            rows = s.execute(q).all()
            decisions = {d.id: d for d in s.scalars(
                select(Decision).where(Decision.id.in_([i for _, i in rows if i])))}
            return [(m, decisions.get(i)) for m, i in rows]

    def received(self, account: str, ids: Iterable[str]) -> dict[str, int]:
        """Message id -> internal_date (ms since epoch), for those that have one."""
        with self.ReadSession() as s:
            return {i: d for i, d in s.execute(
                select(Message.id, Message.internal_date)
                .where(Message.account == account, Message.id.in_(list(ids)),
                       Message.internal_date.isnot(None)))}

    def set_done(self, account: str, ids: Iterable[str], done: bool, by: str = 'user',
                 only_by: str | None = None) -> dict[str, str | None]:
        """Check messages off (or back on). With `only_by`, un-check only
        those checked off that way (e.g. by a calendar add being undone).
        Returns each message's done_at afterwards."""
        ids = list(ids)
        q = update(Message).where(Message.account == account, Message.id.in_(ids))
        if done:
            q = q.where(Message.done_at.is_(None)).values(done_at=_now(), done_by=by)
        else:
            if only_by:
                q = q.where(Message.done_by == only_by)
            q = q.values(done_at=None, done_by=None)
        with self.Session.begin() as s:
            s.execute(q)
            return {i: d.isoformat() if d else None for i, d in s.execute(
                select(Message.id, Message.done_at).where(Message.account == account, Message.id.in_(ids)))}

    def done_ids(self, account: str, ids: Iterable[str]) -> set[str]:
        with self.ReadSession() as s:
            return set(s.scalars(select(Message.id).where(
                Message.account == account, Message.id.in_(list(ids)), Message.done_at.isnot(None))))

    def add_summary(self, account: str, kind: str, period_start: datetime, period_end: datetime,
                    content: dict[str, Any], model: str | None) -> Summary:
        # SQLite keeps no zone: store UTC like every other timestamp here.
        summary = Summary(account=account, kind=kind, period_start=period_start.astimezone(timezone.utc),
                          period_end=period_end.astimezone(timezone.utc), content=content, model=model)
        with self.Session.begin() as s:
            s.add(summary)
        return summary

    def summaries(self, account: str, limit: int = 30) -> list[Summary]:
        with self.ReadSession() as s:
            return list(s.scalars(select(Summary).where(Summary.account == account)
                                  .order_by(Summary.created_at.desc()).limit(limit)))

    def last_summary(self, account: str, kind: str) -> Summary | None:
        with self.ReadSession() as s:
            return s.scalar(select(Summary).where(Summary.account == account, Summary.kind == kind)
                            .order_by(Summary.period_end.desc()).limit(1))

    def calendar_events(self, account: str) -> dict[str, CalendarEvent]:
        with self.ReadSession() as s:
            return {e.key: e for e in s.scalars(select(CalendarEvent).where(CalendarEvent.account == account))}

    def add_calendar_event(self, account: str, key: str, event_id: str, html_link: str | None,
                           title: str | None) -> None:
        with self.Session.begin() as s:
            s.merge(CalendarEvent(account=account, key=key, event_id=event_id, html_link=html_link,
                                  title=title, created_at=_now()))

    def remove_calendar_event(self, account: str, key: str) -> CalendarEvent | None:
        with self.Session.begin() as s:
            event = s.get(CalendarEvent, (account, key))
            if event:
                s.delete(event)
            return event

    # -- search -------------------------------------------------------------

    def index_for_search(self, batch: int = 200) -> int:
        """Add messages that aren't in the search index yet: new since the
        last call, or renumbered by a VACUUM. Returns how many were added.
        Bulk mail has no body here, so its snippet stands in."""
        rowid = literal_column('messages.rowid')
        missing = text('NOT EXISTS (SELECT 1 FROM messages_fts f '
                       'WHERE f.rowid = messages.rowid AND f.id = messages.id)')
        added = 0
        while True:
            with self.ReadSession() as s:
                rows = s.execute(select(rowid, Message).where(missing).limit(batch)).all()
            if not rows:
                return added
            docs = []
            for n, m in rows:
                try:
                    body = m.body_text()
                except Exception:      # a malformed payload: still findable by its headers
                    body = None
                docs.append({'rowid': n, 'id': m.id, 'subject': m.subject or '', 'sender': m.sender or '',
                             'recipients': m.recipients or '',
                             'body': LINK.sub(r'\1', body or m.snippet or '')[:MAX_INDEXED]})
            with self.Session.begin() as s:
                s.execute(text('DELETE FROM messages_fts WHERE rowid = :rowid'), docs)
                s.execute(text('INSERT INTO messages_fts (rowid, id, subject, sender, recipients, body) '
                               'VALUES (:rowid, :id, :subject, :sender, :recipients, :body)'), docs)
            added += len(docs)

    def search(self, account: str, match: str | None, limit: int = 50, after: int | None = None,
               before: int | None = None, newest: bool = False) -> list[tuple[Message, str]]:
        """Messages matching an FTS5 query, best match first (or newest
        first), each with a snippet of its body around the match, the
        matched words between \\x02 and \\x03. With no query, the newest
        messages in the date range (`after`/`before`: ms since epoch)."""
        params: dict[str, Any] = {'account': account, 'limit': limit, 'after': after, 'before': before}
        dates = ('(:after IS NULL OR m.internal_date >= :after) '
                 'AND (:before IS NULL OR m.internal_date < :before)')
        if match:
            # Weights per column (id, subject, sender, recipients, body).
            order = 'm.internal_date DESC' if newest else 'bm25(messages_fts, 0, 8, 4, 2, 1)'
            sql = ("SELECT m.id, snippet(messages_fts, 4, char(2), char(3), '…', 24) FROM messages_fts f "
                   'JOIN messages m ON m.rowid = f.rowid AND m.id = f.id '
                   f'WHERE messages_fts MATCH :match AND m.account = :account AND {dates} '
                   f'ORDER BY {order} LIMIT :limit')
            params['match'] = match
        else:
            sql = ('SELECT m.id, NULL FROM messages m '
                   f'WHERE m.account = :account AND {dates} ORDER BY m.internal_date DESC LIMIT :limit')
        with self.ReadSession() as s:
            hits = s.execute(text(sql), params).all()
            found = {m.id: m for m in s.scalars(
                select(Message).where(Message.account == account, Message.id.in_([h[0] for h in hits])))}
        return [(found[id], snip) for id, snip in hits if id in found]

    def latest_labels(self, account: str, message_ids: Iterable[str]) -> dict[str, str]:
        """Each message's current topic label (or action, when it isn't a
        label), for those that have a decision."""
        latest = self._latest_topic(account)
        q = (select(Decision.message_id, func.coalesce(Decision.label, Decision.action))
             .join(latest, latest.c.id == Decision.id)
             .where(Decision.message_id.in_(list(message_ids))))
        with self.ReadSession() as s:
            return dict(s.execute(q).all())

    # -- notes --------------------------------------------------------------

    def thread_messages(self, account: str, thread_id: str) -> list[Message]:
        """The messages of a thread that are synced here, oldest first."""
        with self.ReadSession() as s:
            return list(s.scalars(select(Message).where(Message.account == account,
                                                        Message.thread_id == thread_id)
                                  .order_by(Message.internal_date)))

    def add_note(self, account: str, message: Message, kind: NoteKind, text: str,
                 model: str | None = None) -> Note:
        note = Note(account=account, message_id=message.id, thread_id=message.thread_id, kind=kind,
                    text=text, model=model, status='running' if kind == 'ask' else None)
        with self.Session.begin() as s:
            s.add(note)
        return note

    def answer_note(self, note_id: int, answer: str | None = None, error: str | None = None) -> None:
        with self.Session.begin() as s:
            s.execute(update(Note).where(Note.id == note_id).values(
                answer=answer, error=error, status='failed' if error else 'done', answered_at=_now()))

    def fail_running_notes(self, account: str) -> int:
        """Asks still 'running' from before a restart will never be answered."""
        with self.Session.begin() as s:
            return s.execute(update(Note).where(Note.account == account, Note.status == 'running')
                             .values(status='failed', error='interrupted by a restart')).rowcount

    def thread_notes(self, account: str, thread_id: str) -> list[Note]:
        with self.ReadSession() as s:
            return list(s.scalars(select(Note).where(Note.account == account, Note.thread_id == thread_id)
                                  .order_by(Note.created_at)))

    def recent_notes(self, account: str, limit: int = 100) -> list[tuple[Note, Message | None]]:
        """Newest first, with the email each was written from."""
        q = (select(Note, Message)
             .outerjoin(Message, (Message.account == Note.account) & (Message.id == Note.message_id))
             .where(Note.account == account).order_by(Note.created_at.desc()).limit(limit))
        with self.ReadSession() as s:
            return [tuple(row) for row in s.execute(q)]

    def delete_note(self, account: str, note_id: int) -> bool:
        with self.Session.begin() as s:
            return bool(s.execute(delete(Note).where(Note.account == account, Note.id == note_id)).rowcount)

    # -- settings ------------------------------------------------------------

    def get_setting(self, account: str, key: str) -> str:
        with self.ReadSession() as s:
            row = s.get(Setting, (account, key))
            return row.value if row else SETTINGS[key]

    def set_setting(self, account: str, key: str, value: str) -> None:
        if key not in SETTINGS:
            raise KeyError(f'unknown setting {key!r}')
        with self.Session.begin() as s:
            s.merge(Setting(account=account, key=key, value=value))

    def thread_label(self, account: str, thread_id: str, exclude_id: str | None = None) -> Decision | None:
        """The topic label already decided for another message in this
        thread (the earliest, since thread labels are fixed), or None. Only
        'label' decisions count: one sent to review gets classified afresh,
        and the rule-added Me tag isn't a topic."""
        # Each message's current decision (a correction replaces the original),
        # then the earliest message's: the thread keeps the label it started with.
        latest = self._latest_topic(account)
        q = (
            select(Decision)
            .join(latest, latest.c.id == Decision.id)
            .join(Message, (Message.account == Decision.account) & (Message.id == Decision.message_id))
            .where(Decision.account == account, Message.thread_id == thread_id, Decision.action == 'label')
            .order_by(Decision.created_at)
            .limit(1)
        )
        if exclude_id:
            q = q.where(Decision.message_id != exclude_id)
        with self.ReadSession() as s:
            return s.scalar(q)

    def decisions_for(self, account: str, message_id: str) -> list[Decision]:
        with self.ReadSession() as s:
            return list(s.scalars(
                select(Decision)
                .where(Decision.account == account, Decision.message_id == message_id)
                .order_by(Decision.created_at)
            ))

    def unapplied_decisions(self, account: str | None = None) -> list[Decision]:
        q = select(Decision).where(Decision.applied_at.is_(None), Decision.apply_error.is_(None))
        if account:
            q = q.where(Decision.account == account)
        with self.ReadSession() as s:
            return list(s.scalars(q.order_by(Decision.created_at)))

    def review_queue(self, account: str) -> list[tuple[Decision, Message]]:
        """Messages flagged for your review, oldest first, with the best
        suggestion in each decision's label/confidence/reason."""
        q = (
            select(Decision, Message)
            .join(Message, (Message.account == Decision.account) & (Message.id == Decision.message_id))
            .where(Decision.account == account, Decision.action == 'review',
                   Decision.applied_at.is_(None), Decision.apply_error.is_(None))
            .order_by(Decision.created_at)
        )
        with self.ReadSession() as s:
            return [(d, m) for d, m in s.execute(q)]

    def mark_decision_applied(self, decision_id: int, error: str | None = None) -> None:
        with self.Session.begin() as s:
            s.execute(
                update(Decision)
                .where(Decision.id == decision_id)
                .values(applied_at=None if error else _now(), apply_error=error)
            )

    # -- subscriptions ------------------------------------------------------

    def subscription_stats(self, account: str, days: int = 90,
                           key: str | None = None) -> list[dict[str, Any]]:
        """Per-list volume and engagement over the last `days`, busiest first.
        Pass `key` for a single list.

        'Read' means the UNREAD label is gone, which is the only signal Gmail
        gives -- opening it, or marking it read, both count. `promotions`,
        `updates` and `starred` count messages carrying that Gmail label;
        `timed_reads` counts reads with a meaningful read_at.
        """
        since_ms = int((_now() - timedelta(days=days)).timestamp() * 1000)

        def count_where(cond):
            return func.coalesce(func.sum(case((cond, 1), else_=0)), 0)

        def has_label(label: str):
            # label_ids is a JSON array stored as text: match the quoted name.
            return cast(Message.label_ids, Text).like(f'%"{label}"%')

        q = (
            select(
                Subscription,
                func.count(Message.id).label('received'),
                count_where(~Message.unread).label('read'),
                count_where(has_label('CATEGORY_PROMOTIONS')).label('promotions'),
                count_where(has_label('CATEGORY_UPDATES')).label('updates'),
                count_where(has_label('STARRED')).label('starred'),
                count_where(Message.read_at.isnot(None) & Message.first_seen_unread).label('timed_reads'),
                func.max(Message.internal_date).label('latest_ms'),
                # Hours from arrival to (observed) read, for mail with a read time.
                # julianday() counts days from 4713 BC; 2440587.5 is the Unix epoch.
                func.avg(
                    ((func.julianday(Message.read_at) - 2440587.5) * 86400
                     - Message.internal_date / 1000) / 3600
                ).label('avg_hours_to_read'),
            )
            .outerjoin(Message, (Message.account == Subscription.account)
                       & (Message.subscription_key == Subscription.key)
                       & (Message.internal_date >= since_ms))
            .where(Subscription.account == account, *([Subscription.key == key] if key else []))
            .group_by(Subscription.account, Subscription.key)
            .order_by(func.count(Message.id).desc())
        )
        with self.ReadSession() as s:
            return [
                {
                    'subscription': sub,
                    'received': row.received,
                    'read': row.read,
                    'read_rate': row.read / row.received if row.received else None,
                    'per_week': row.received / (days / 7),
                    'promotions': row.promotions,
                    'updates': row.updates,
                    'starred': row.starred,
                    'timed_reads': row.timed_reads,
                    'latest_ms': row.latest_ms,
                    'avg_hours_to_read': row.avg_hours_to_read,
                }
                for row in s.execute(q)
                for sub in [row.Subscription]
            ]

    def set_subscription_status(self, account: str, key: str, status: SubscriptionStatus, *,
                                by: str, reason: str | None = None,
                                only_from: SubscriptionStatus | None = None) -> bool:
        """Set a list's status. With `only_from`, change it only if it's
        currently that status (e.g. so automation never overrides a 'keep'
        you set by hand). Returns whether it changed."""
        q = update(Subscription).where(Subscription.account == account, Subscription.key == key)
        if only_from:
            q = q.where(Subscription.status == only_from)
        with self.Session.begin() as s:
            res = s.execute(
                q.values(status=status, status_reason=reason, status_by=by, status_at=_now())
            )
            if not res.rowcount and not only_from:
                raise KeyError(f'no subscription {key!r} for {account}')
        return bool(res.rowcount)

    def latest_by_list(self, account: str) -> dict[str, Message]:
        """Each list's newest message, by subscription key."""
        newest = (select(Message.subscription_key, func.max(Message.internal_date).label('d'))
                  .where(Message.account == account, Message.subscription_key.isnot(None))
                  .group_by(Message.subscription_key).subquery())
        q = select(Message).join(newest, (Message.subscription_key == newest.c.subscription_key)
                                 & (Message.internal_date == newest.c.d)).where(Message.account == account)
        with self.ReadSession() as s:
            return {m.subscription_key: m for m in s.scalars(q)}

    def list_message_ids(self, account: str, key: str) -> list[tuple[str, bool]]:
        """A list's emails that cleanup may touch: (id, in the inbox), leaving
        out starred ones and those already in the trash."""
        with self.ReadSession() as s:
            msgs = s.scalars(select(Message).where(Message.account == account,
                                                   Message.subscription_key == key))
            return [(m.id, 'INBOX' in m.label_ids) for m in msgs
                    if 'STARRED' not in m.label_ids and 'TRASH' not in m.label_ids]

    def mail_since_left(self, account: str) -> dict[str, dict[str, Any]]:
        """For each list you unsubscribed from: when, and the emails it sent
        after that as (id, internal_date ms, in the inbox, starred, already
        trashed by us), newest first. Lists that sent nothing since are left out."""
        with self.ReadSession() as s:
            subs = {sub.key: sub for sub in s.scalars(select(Subscription).where(
                Subscription.account == account, Subscription.status == 'unsubscribed',
                Subscription.status_at.isnot(None)))}
            if not subs:
                return {}
            trashed = set(s.scalars(select(Trashed.message_id).where(Trashed.account == account)))
            out: dict[str, dict[str, Any]] = {}
            msgs = s.scalars(select(Message).where(Message.account == account,
                                                   Message.subscription_key.in_(list(subs)))
                             .order_by(Message.internal_date.desc()))
            for m in msgs:
                sub = subs[m.subscription_key]
                left_ms = int(sub.status_at.replace(tzinfo=timezone.utc).timestamp() * 1000)
                if (m.internal_date or 0) <= left_ms:
                    continue
                entry = out.setdefault(sub.key, {'left_at': sub.status_at.replace(tzinfo=timezone.utc),
                                                 'messages': []})
                entry['messages'].append((m.id, m.internal_date, 'INBOX' in m.label_ids,
                                          'STARRED' in m.label_ids, m.id in trashed or 'TRASH' in m.label_ids))
            return out

    def add_trashed(self, account: str, key: str, messages: list[tuple[str, bool]]) -> None:
        if not messages:
            return
        stmt = insert(Trashed).values([
            {'account': account, 'message_id': mid, 'list_key': key, 'had_inbox': inbox, 'trashed_at': _now()}
            for mid, inbox in messages])
        with self.Session.begin() as s:
            s.execute(stmt.on_conflict_do_nothing())

    def take_trashed(self, account: str, key: str) -> list[tuple[str, bool]]:
        """Forget a list's trashed emails; returns (id, had_inbox) to restore."""
        with self.Session.begin() as s:
            rows = list(s.scalars(select(Trashed).where(Trashed.account == account, Trashed.list_key == key)))
            s.execute(delete(Trashed).where(Trashed.account == account, Trashed.list_key == key))
            return [(r.message_id, r.had_inbox) for r in rows]

    def trashed_counts(self, account: str) -> dict[str, int]:
        with self.ReadSession() as s:
            return {k: n for k, n in s.execute(
                select(Trashed.list_key, func.count()).where(Trashed.account == account)
                .group_by(Trashed.list_key))}

    def subscriptions(self, account: str, status: SubscriptionStatus | None = None) -> list[Subscription]:
        q = select(Subscription).where(Subscription.account == account)
        if status:
            q = q.where(Subscription.status == status)
        with self.ReadSession() as s:
            return list(s.scalars(q.order_by(Subscription.key)))

    def mail_since(self, account: str, since: datetime) -> list[Message]:
        """Mail received since then, newest first, without what's in Trash or Spam."""
        with self.ReadSession() as s:
            return list(s.scalars(select(Message).where(
                Message.account == account, Message.internal_date >= int(since.timestamp() * 1000), _triageable())
                .order_by(Message.internal_date.desc())))

    # -- to-dos ---------------------------------------------------------------

    def todos(self, account: str, done_since: datetime | None = None) -> list[Todo]:
        """Open to-dos, plus those done since `done_since` (if given), oldest first."""
        q = select(Todo).where(Todo.account == account)
        cond = Todo.status == 'open'
        if done_since:
            cond = cond | (Todo.done_at >= done_since)
        with self.ReadSession() as s:
            return list(s.scalars(q.where(cond).order_by(Todo.id)))

    def get_todo(self, account: str, todo_id: int) -> Todo | None:
        with self.ReadSession() as s:
            todo = s.get(Todo, todo_id)
            return todo if todo and todo.account == account else None

    def subtasks(self, account: str, todo_id: int) -> list[Todo]:
        with self.ReadSession() as s:
            return list(s.scalars(select(Todo).where(Todo.account == account, Todo.parent_id == todo_id)
                                  .order_by(Todo.id)))

    def add_todo(self, account: str, **fields) -> Todo:
        todo = Todo(account=account, **fields)
        with self.Session.begin() as s:
            s.add(todo)
        return todo

    def update_todo(self, account: str, todo_id: int, **fields) -> Todo:
        with self.Session.begin() as s:
            todo = s.get(Todo, todo_id)
            if todo is None or todo.account != account:
                raise ValueError('no such to-do')
            for k, v in fields.items():
                setattr(todo, k, v)
            todo.updated_at = _now()
        return todo

    def delete_todos(self, account: str, ids: Iterable[int]) -> None:
        with self.Session.begin() as s:
            s.execute(delete(Todo).where(Todo.account == account, Todo.id.in_(list(ids))))

    def todo_snapshot(self, account: str, ids: Iterable[int]) -> list[dict[str, Any]]:
        """The rows as they are now, for put_todos() to restore (undo)."""
        with self.ReadSession() as s:
            return [{'id': t.id, **{f: getattr(t, f) for f in TODO_FIELDS}} for t in s.scalars(
                select(Todo).where(Todo.account == account, Todo.id.in_(list(ids))))]

    def put_todos(self, account: str, rows: list[dict[str, Any]]) -> None:
        """Write rows back exactly as a snapshot had them (recreating deleted ones)."""
        with self.Session.begin() as s:
            for row in rows:
                s.merge(Todo(account=account, **row))

    def open_todo_ids(self, account: str) -> dict[str, int]:
        """Message id -> the open to-do it's linked to."""
        out: dict[str, int] = {}
        for t in self.todos(account):
            for i in t.message_ids or []:
                out.setdefault(i, t.id)
        return out

    # -- checklists and quick links ---------------------------------------------

    def rows(self, model: type[Base], account: str) -> list[Any]:
        """All of the account's checklists, templates or quick links, oldest first."""
        with self.ReadSession() as s:
            return list(s.scalars(select(model).where(model.account == account).order_by(model.id)))

    def add_row(self, row: Base) -> None:
        with self.Session.begin() as s:
            s.add(row)

    @contextmanager
    def changing(self, model: type[Base], account: str, row_id: Any) -> Iterator[Any]:
        """One of them, to change in the block: saved after it, with nobody
        else's change in between. Raises ValueError if it's gone."""
        with self.Session.begin() as s:
            row = s.get(model, row_id) if isinstance(row_id, int) else None
            if row is None or row.account != account:
                raise ValueError('that is gone')
            yield row

    def delete_row(self, model: type[Base], account: str, row_id: Any) -> dict[str, Any]:
        """Delete one; returns its values, for restore_row()."""
        with self.Session.begin() as s:
            row = s.get(model, row_id) if isinstance(row_id, int) else None
            if row is None or row.account != account:
                raise ValueError('that is already gone')
            values = {c.name: getattr(row, c.name) for c in model.__table__.columns}
            s.delete(row)
        return values

    def restore_row(self, model: type[Base], values: dict[str, Any]) -> None:
        with self.Session.begin() as s:
            s.merge(model(**values))

    def ofw_calendar(self, account: str) -> OfwCalendar | None:
        with self.ReadSession() as s:
            return s.get(OfwCalendar, account)

    def save_ofw_calendar(self, account: str, first: str, last: str, data: dict[str, Any]) -> None:
        now = _now()
        with self.Session.begin() as s:
            s.merge(OfwCalendar(account=account, first=first, last=last, data=data, synced_at=now,
                                tried_at=now, error=None))

    def ofw_sync_failed(self, account: str, error: str) -> None:
        """Note a failed sync beside the last good copy."""
        with self.Session.begin() as s:
            row = s.get(OfwCalendar, account) or OfwCalendar(account=account)
            row.tried_at, row.error = _now(), error
            s.add(row)

    def save_ofw_messages(self, account: str, rows: list[dict[str, Any]]) -> int:
        """Messages from OFW's list; returns how many are new. What was read of
        one before stays, and one that was opened stays opened."""
        new = 0
        with self.Session.begin() as s:
            for r in rows:
                m = s.get(OfwMessage, (account, r['id']))
                if m is None:
                    s.add(OfwMessage(account=account, **r))
                    new += 1
                elif r['read'] and not m.read:
                    m.read = True
        return new

    def save_ofw_message_text(self, account: str, message_id: int, body: str, recipients: list[dict[str, Any]]) -> None:
        with self.Session.begin() as s:
            m = s.get(OfwMessage, (account, message_id))
            m.body, m.recipients = m.body if m.body is not None else body, recipients or m.recipients

    def ofw_messages_to_open(self, account: str, viewed_since: str) -> list[OfwMessage]:
        """Without a text, then the sent ones since then nobody had viewed; newest first."""
        with self.ReadSession() as s:
            found = s.scalars(select(OfwMessage).where(OfwMessage.account == account, or_(
                OfwMessage.body.is_(None), and_(OfwMessage.folder == 'sent', OfwMessage.sent >= viewed_since)))
                .order_by(OfwMessage.body.is_not(None), OfwMessage.sent.desc())).all()
        return [m for m in found if m.body is None or not all(r['viewed'] for r in m.recipients)]

    def ofw_message(self, account: str, message_id: Any) -> OfwMessage | None:
        if not str(message_id).isdecimal():
            return None
        with self.ReadSession() as s:
            return s.get(OfwMessage, (account, int(message_id)))

    def find_ofw_messages(self, account: str, words: list[str], day: str, limit: int = 40) -> list[OfwMessage]:
        q = select(OfwMessage).where(OfwMessage.account == account)
        for w in words:
            q = q.where(func.lower(OfwMessage.subject + ' ' + OfwMessage.sender + ' ' + OfwMessage.sent + ' '
                                   + func.coalesce(OfwMessage.body, '')).contains(w, autoescape=True))
        if words:
            q = q.order_by(OfwMessage.sent.desc())
        else:
            q = q.order_by(func.abs(func.julianday(func.substr(OfwMessage.sent, 1, 10)) - func.julianday(day)),
                           OfwMessage.sent.desc())
        with self.ReadSession() as s:
            return list(s.scalars(q.limit(limit)))

    def count_ofw_messages(self, account: str) -> tuple[int, int]:
        with self.ReadSession() as s:
            return tuple(s.execute(select(func.count(), func.count(OfwMessage.body)).where(OfwMessage.account == account)).one())

    # -- journal --------------------------------------------------------------

    def journal(self, account: str, first: str | None, last: str | None, kind: str | None = None) -> list[JournalEntry]:
        """Entries on the days first to last (inclusive; None is open), in order."""
        q = select(JournalEntry).where(JournalEntry.account == account)
        if first:
            q = q.where(JournalEntry.day >= first)
        if last:
            q = q.where(JournalEntry.day <= last)
        if kind:
            q = q.where(JournalEntry.kind == kind)
        with self.ReadSession() as s:
            return list(s.scalars(q.order_by(JournalEntry.day, JournalEntry.at, JournalEntry.id)))

    def get_journal(self, account: str, entry_id: Any) -> JournalEntry | None:
        if not isinstance(entry_id, int) or isinstance(entry_id, bool):
            return None
        with self.ReadSession() as s:
            e = s.get(JournalEntry, entry_id)
            return e if e and e.account == account else None

    @staticmethod
    def _change_journal(e: JournalEntry, values: dict[str, Any]) -> None:
        old = {k: getattr(e, k) for k in ('at', 'text', 'data')}
        untagged = lambda v: v | {'data': {**v['data'], 'tags': None}}   # noqa: E731
        if untagged(old) == untagged(values):
            e.data = values['data']    # only the tags, if anything: not an edit
            return
        now = _now()
        e.history = [*e.history, {'until': now.isoformat(), **old}]
        for k, v in values.items():
            setattr(e, k, v)
        e.updated_at = now

    def add_journal(self, account: str, **fields) -> JournalEntry:
        """Add an entry; one about an event that day's journal has already changes that one."""
        with self.Session.begin() as s:
            e = s.scalars(select(JournalEntry).where(
                JournalEntry.account == account, JournalEntry.day == fields['day'],
                JournalEntry.ref == fields['ref'])).first() if fields.get('ref') else None
            if e:
                self._change_journal(e, {k: fields[k] for k in ('at', 'text', 'data')})
            else:
                now = _now()
                e = JournalEntry(account=account, history=[], created_at=now, updated_at=now, **fields)
                s.add(e)
        return e

    def update_journal(self, account: str, entry_id: int, values: dict[str, Any]) -> JournalEntry:
        with self.Session.begin() as s:
            e = s.get(JournalEntry, entry_id)
            if e is None or e.account != account:
                raise ValueError('no such journal entry')
            self._change_journal(e, values)
        return e

    def patch_journal(self, account: str, entry_id: int, values: dict[str, Any], untagged: bool = False) -> None:
        """Change parts of an entry's data that you didn't write, so not an
        edit. With `untagged`, only if it still has no tags."""
        with self.Session.begin() as s:
            e = s.get(JournalEntry, entry_id)
            if e and e.account == account and not (untagged and e.data.get('tags')):
                e.data = {**e.data, **values}

    def tag_journal(self, account: str, entry_id: Any, tags: list[str]) -> JournalEntry:
        if self.get_journal(account, entry_id) is None:
            raise ValueError('no such journal entry')
        with self.Session.begin() as s:
            e = s.get(JournalEntry, entry_id)
            if e is None:
                raise ValueError('no such journal entry')
            e.data = {**e.data, 'tags': tags}
        return e

    def delete_journal(self, account: str, entry_id: Any) -> dict[str, Any] | None:
        """Delete an entry; returns its values, for restore_journal (undo)."""
        if self.get_journal(account, entry_id) is None:
            return None
        with self.Session.begin() as s:
            e = s.get(JournalEntry, entry_id)
            if e is None:
                return None
            values = {k: getattr(e, k) for k in JOURNAL_FIELDS}
            s.delete(e)
        return values

    def restore_journal(self, account: str, values: dict[str, Any]) -> JournalEntry:
        """Put a deleted entry back as it was (its old id may have been reused)."""
        with self.Session.begin() as s:
            if values.get('ref') and s.scalars(select(JournalEntry.id).where(
                    JournalEntry.account == account, JournalEntry.day == values['day'],
                    JournalEntry.ref == values['ref'])).first():
                raise ValueError('there is a newer entry about that event')
            e = JournalEntry(account=account, **{k: v for k, v in values.items() if k != 'id'})
            s.add(e)
        return e

    def add_journal_file(self, account: str, **fields) -> None:
        with self.Session.begin() as s:
            s.add(JournalFile(account=account, **fields))

    def journal_file(self, account: str, file_id: str) -> JournalFile | None:
        with self.ReadSession() as s:
            f = s.get(JournalFile, file_id)
            return f if f and f.account == account else None

    def journal_files(self, account: str) -> list[JournalFile]:
        with self.ReadSession() as s:
            return list(s.scalars(select(JournalFile).where(JournalFile.account == account)))

    def delete_journal_file(self, account: str, file_id: str) -> None:
        with self.Session.begin() as s:
            s.execute(delete(JournalFile).where(JournalFile.account == account, JournalFile.id == file_id))

    def journal_tags(self, account: str, limit: int = 100) -> list[str]:
        """The tags used, most used first."""
        counts: dict[str, int] = {}
        for e in self.journal(account, None, None):
            for t in e.data.get('tags') or []:
                counts[t] = counts.get(t, 0) + 1
        return sorted(counts, key=lambda t: -counts[t])[:limit]

    def journal_receipts(self, account: str) -> set[str]:
        """The receipt emails logged as purchases."""
        return {e.data['message_id'] for e in self.journal(account, None, None, 'purchase') if e.data.get('message_id')}

    # -- bank ------------------------------------------------------------------

    def bank_state(self, account: str) -> BankState | None:
        with self.ReadSession() as s:
            return s.get(BankState, account)

    def count_bank_request(self, account: str, limit: int) -> bool:
        """Count one request to SimpleFIN; False if there were `limit` in the last day."""
        now = _now()
        with self.Session.begin() as s:
            state = s.get(BankState, account) or BankState(account=account, messages=[], requests=[])
            recent = [r for r in state.requests if r > now.timestamp() - 86400]
            state.tried_at = now
            state.requests = [*recent, now.timestamp()] if len(recent) < limit else recent
            s.add(state)
        return len(recent) < limit

    def bank_synced(self, account: str, error: str | None = None, messages: list[str] | None = None) -> None:
        with self.Session.begin() as s:
            state = s.get(BankState, account) or BankState(account=account, messages=[], requests=[])
            state.tried_at, state.error = _now(), error
            if error is None:
                state.synced_at, state.messages = state.tried_at, messages or []
            s.add(state)

    def save_bank(self, account: str, accounts: list[dict[str, Any]], transactions: list[dict[str, Any]],
                  drop_pending: Iterable[str]) -> None:
        """`drop_pending`: accounts whose pending transactions are all in `transactions`."""
        with self.Session.begin() as s:
            for a in accounts:
                s.merge(BankAccount(account=account, **a))
            if drop_pending := list(drop_pending):
                s.execute(delete(BankTransaction).where(
                    BankTransaction.account == account, BankTransaction.pending,
                    BankTransaction.bank_account.in_(drop_pending)))
            for t in transactions:
                s.merge(BankTransaction(account=account, **t))

    def bank_accounts(self, account: str) -> list[BankAccount]:
        with self.ReadSession() as s:
            return list(s.scalars(select(BankAccount).where(BankAccount.account == account)
                                  .order_by(BankAccount.bank, BankAccount.name)))

    def bank_transactions(self, account: str, first: str, last: str) -> list[BankTransaction]:
        with self.ReadSession() as s:
            return list(s.scalars(select(BankTransaction).where(
                BankTransaction.account == account, BankTransaction.day >= first, BankTransaction.day <= last)
                .order_by(BankTransaction.day, BankTransaction.id)))

    def bank_categories(self, account: str) -> dict[str, BankCategory]:
        with self.ReadSession() as s:
            return {c.payee: c for c in s.scalars(select(BankCategory).where(BankCategory.account == account))}

    def set_bank_category(self, account: str, payee: str, category: str, yours: bool) -> None:
        """Yours replaces the model's, and not the other way around."""
        with self.Session.begin() as s:
            c = s.get(BankCategory, (account, payee))
            if c is None:
                s.add(BankCategory(account=account, payee=payee, category=category, yours=yours))
            elif yours or not c.yours:
                c.category, c.yours = category, yours

    def bank_transaction(self, account: str, tx_id: str) -> BankTransaction | None:
        with self.ReadSession() as s:
            return s.get(BankTransaction, (account, tx_id))

    def dismiss_suggestion(self, account: str, key: str, dismissed: bool = True) -> None:
        with self.Session.begin() as s:
            if dismissed:
                s.merge(DismissedSuggestion(account=account, key=key, created_at=_now()))
            else:
                s.execute(delete(DismissedSuggestion).where(DismissedSuggestion.account == account,
                                                            DismissedSuggestion.key == key))

    def dismissed_suggestions(self, account: str) -> set[str]:
        with self.ReadSession() as s:
            return set(s.scalars(select(DismissedSuggestion.key)
                                 .where(DismissedSuggestion.account == account)))
