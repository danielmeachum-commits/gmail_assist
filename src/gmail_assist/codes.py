"""Login codes and sign-in links in the mail of the last few minutes, for the
dashboard's banner: copy one without opening the email.

Rules only, no model, so a code shows as soon as its email is synced (before
triage). Mail in Spam or Trash is left out, and so is mail from yourself. A
code needs an email that talks about one, and is picked by how it's written
(on a line of its own, right after "your code is"). A link needs an email about
signing in, and is one that says it does that; the page shows where it goes.
Codes and links are never logged.
"""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

from gmail_assist.gmail import parse
from gmail_assist.store import Message, Store

# Older ones have probably expired.
FRESH = timedelta(minutes=20)
MAX_TEXT = 20_000

_KIND = (r'(?:verification|security|log[- ]?in|sign[- ]?in|sign[- ]?on|authentication|authorization|access|'
         r'one[- ]time|temporary|confirmation|2fa|two[- ]factor|two[- ]step|single[- ]use|identity)')
# What an email calls a code: "security code", "one-time HBO Max code", "OTP".
CODE_WORDS = re.compile(
    rf'\b(?:{_KIND}(?:\s+[\w+&.-]+){{0,2}}?\s+(?:pass)?(?:code|pin|password)|passcode|otp)\b', re.I)
# A subject may be vaguer: "123456 is your Instagram code".
CODE_SUBJECT = re.compile(
    rf'{CODE_WORDS.pattern}|\b\d{{4,8}}\b.{{0,20}}\bis your\b|\byour\b(?:\s+[\w+&.-]+){{0,3}}\s+code is\b', re.I)
# One that doesn't say "code", but may come with one: "Verify your email address".
AUTH_SUBJECT = re.compile(
    r'\b(?:verify|confirm|activate) your\b|\bverification\b|\b(?:multi|two)[- ]?(?:factor|step)\b|\bauthentication\b|'
    r'\bpassword (?:reset|recovery|assistance)\b|\breset (?:your )?password\b|\baccess attempt\b|'
    r'\b(?:sign|log)[- ]?(?:in|on)\b|\b(?:sign|logg?)ing (?:you )?in\b', re.I)
# Codes that aren't for signing in.
OTHER_CODE = re.compile(r'\b(?:promo|coupon|discount|reservation|booking|tracking|gift|referral|zip|qr|cheat|dress|'
                        r'order|receipt|payment|meeting|zoom)\b|^(?:re|fwd?):', re.I)
LINK_SUBJECT = re.compile(
    r'\b(?:sign|log)[- ]?(?:in|on)\s+link\b|^(?:finish |complete )?(?:sign|log)(?:g?ing)?[- ]?in to\b|\bmagic link\b|\baccess link\b|'
    r'\bsign[- ]in\b(?=.*\d)|\btemporary access\b|\bverification (?:e-?mail|link)\b|\bfinish (?:sign|logg)ing in\b|'
    r'\b(?:verify|confirm|activate) (?:your )?(?:e-?mail|account)\b|'
    r'\breset (?:your )?password\b|\bpassword reset\b', re.I)
# Mail about a sign-in that already happened.
ALERT = re.compile(
    r'\b(?:new|recent|unusual|suspicious|unrecogni[sz]ed)\b(?:\s+[\w-]+){0,2}\s+(?:sign|log)[- ]?(?:in|on)\b|'
    r'\bsecurity alert\b|\b(?:sign|log)[- ]?(?:in|on)\b.{0,20}\b(?:detected|noticed|attempt|from new)\b|\bwas (?:changed|reset)\b', re.I)

LINK_TEXT = re.compile(
    r'\b(?:(?:sign|log)[- ]?(?:in|on)|verify|confirm|activate|reset|change password|get (?:the |your )?code|continue|open|magic link|access)\b', re.I)
LINK_PATH = re.compile(
    r'sign[-_]?in|log[-_]?in|magic|passwordless|verif|confirm|activat|reset|token|auth|otp|one[-_]?time|session', re.I)
NOT_LINK = re.compile(
    r'unsubscribe|preferences|privacy|terms|\bhelp\b|support|contact|\bfaq|download|app store|google play|view (?:this|in|as)|'
    r'browser|itunes\.apple|apps\.apple|play\.google|facebook\.|instagram\.|twitter\.|/x\.com|youtube\.|linkedin\.com/company', re.I)
URL = re.compile(r'https://[^\s<>"\'\]]+')

DIGITS = r'\d{3}[ -]\d{3}|\d{4,8}'
# Letters and digits, in capitals: R4F7KQ, G-123456. Needs a digit.
MIXED = r'(?:[A-Z]{1,3}-)?(?=[A-Z0-9]*\d)[A-Z0-9]{5,8}'
CANDIDATE = re.compile(rf'(?<![\w#$@/.:=&?+-])({DIGITS}|{MIXED})(?![\w@/%-]|[.,:]\d)')
_BEFORE = re.compile(r'(?:\bcode(?: instead| below)?|passcode|password|\bpin|\botp|\bis|\buse|\benter|address)\b[^\w\n]{0,6}\s*$', re.I)


@dataclass
class Found:
    kind: str       # 'code' or 'link'
    value: str      # what to copy
    site: str       # for a link: where it goes


class _Links(HTMLParser):
    """Each https link in an HTML part, with its text."""

    def __init__(self):
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self._close()
            self._href = (dict(attrs).get('href') or '').strip()
        elif tag == 'img' and self._href:
            self._text.append(dict(attrs).get('alt') or '')

    def handle_endtag(self, tag):
        if tag == 'a':
            self._close()

    def handle_data(self, data):
        if self._href:
            self._text.append(data)

    def _close(self):
        if self._href and self._href.lower().startswith('https://'):
            self.links.append((self._href, ' '.join(' '.join(self._text).split())))
        self._href, self._text = None, []


def wants_body(subject: str | None) -> bool:
    """Whether bulk mail with this subject may hold a code or link (sync
    fetches only the headers of other bulk mail)."""
    s = subject or ''
    return bool((CODE_SUBJECT.search(s) or LINK_SUBJECT.search(s)) and not ALERT.search(s) and not OTHER_CODE.search(s))


def find_code(subject: str, text: str) -> str | None:
    in_subject = bool(CODE_SUBJECT.search(subject)) and not OTHER_CODE.search(subject)
    if not in_subject and (not AUTH_SUBJECT.search(subject) or ALERT.search(subject) or OTHER_CODE.search(subject)):
        return None
    if in_subject and (m := re.search(rf'(?<![\w-])({DIGITS})(?![\w-])', subject)):
        if not re.fullmatch(r'(?:19|20)\d\d', m[1]):
            return _plain(m[1])
    words = [m.end() for m in re.finditer(r'\b(?:code|passcode|otp|password)\b', text, re.I)]
    if not in_subject and not words:
        return None
    best, best_score = None, 0
    for m in CANDIDATE.finditer(text):
        value, start = m[1], m.start()
        line_start = text.rfind('\n', 0, start) + 1
        line_end = text.find('\n', m.end())
        line = text[line_start:line_end if line_end >= 0 else None].strip(' \t*:-.>|\u200c\u00a0')
        before = text[max(0, start - 40):start]
        near = min((start - w for w in words if w <= start), default=9999)
        score = 0
        score += 4 if line == value else 0
        score += 4 if _BEFORE.search(before) else 0
        score += 3 if near < 60 else 2 if near < 250 else 0
        score += 1 if re.fullmatch(r'\d{6}|\d{3}[ -]\d{3}', value) else 0
        # Years, zip codes, phone numbers, and the like.
        if re.fullmatch(r'(?:19|20)\d\d', value):
            score -= 4
        if re.search(r'\b[A-Z]{2}\.?,?\s+$', before) or re.search(r'(?:box|suite|ste|ending in|#|no\.?|order|\(\d{3}\)|\d[- ])\s*$', before, re.I):
            score -= 6
        if score > best_score:
            best, best_score = value, score
    return _plain(best) if best and best_score >= (4 if in_subject else 6) else None


def _plain(code: str) -> str:
    """As it's typed: "123 456" and "123-456" are 123456."""
    return re.sub(r'(?<=\d)[ -](?=\d)', '', code)


def find_link(subject: str, links: list[tuple[str, str]]) -> str | None:
    if ALERT.search(subject) or OTHER_CODE.search(subject) or not LINK_SUBJECT.search(subject):
        return None
    best, best_score = None, 0
    for url, label in links:
        try:
            u = urlparse(url)
            host = u.hostname
        except ValueError:
            continue
        # A link that signs you in carries something: a bare address doesn't.
        if not host or len(u.path) + len(u.query) + len(u.fragment) < 12 or NOT_LINK.search(label) or NOT_LINK.search(f'{host}{u.path}'):
            continue
        score = (3 if LINK_TEXT.search(label) else 0) + (2 if LINK_PATH.search(url) else 0) + (1 if len(url) > 70 else 0)
        if score > best_score:
            best, best_score = url, score
    return best if best_score >= 3 else None


def _links(message: dict, text: str) -> list[tuple[str, str]]:
    parser = _Links()
    parser.feed(parse.body_html(message))
    parser.close()
    if parser.links:
        return parser.links
    # Text only: a link goes with the words before it.
    return [(m[0].rstrip('.,;)'), ' '.join(text[max(0, m.start() - 90):m.start()].split())) for m in URL.finditer(text)]


def find(m: Message) -> Found | None:
    """The code or link in one email, if that's what it's for."""
    text = (m.body_text() or m.snippet or '')[:MAX_TEXT]
    # Invisible characters that pad previews.
    text = re.sub('[\u200b-\u200f\u2007\u034f\u00ad\ufeff]', '', text).replace('\u00a0', ' ').replace('\r', '')
    subject = m.subject or ''
    if code := find_code(subject, text):
        return Found('code', code, '')
    if m.has_body and m.payload and (link := find_link(subject, _links(m.payload, text))):
        return Found('link', link, urlparse(link).hostname or '')
    return None


def recent(store: Store, account: str, now: datetime | None = None) -> list[dict[str, Any]]:
    """The codes and links that came in the last FRESH, newest first. A newer
    one of the same kind from a sender replaces its earlier ones."""
    now = now or datetime.now(timezone.utc)
    out, seen = [], set()
    for m in store.mail_since(account, now - FRESH):
        if m.sender_email == account.lower() or (found := find(m)) is None or (m.sender_email, found.kind) in seen:
            continue
        seen.add((m.sender_email, found.kind))
        at = datetime.fromtimestamp(m.internal_date / 1000, timezone.utc)
        out.append({'message_id': m.id, 'kind': found.kind, 'value': found.value, 'site': found.site,
                    'sender': m.sender, 'sender_email': m.sender_email, 'subject': m.subject,
                    'received': at.isoformat(), 'expires': (at + FRESH).isoformat()})
    return out
