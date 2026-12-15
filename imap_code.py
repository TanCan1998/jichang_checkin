"""Read iKuuu login verification codes from a mailbox over IMAP.

The site may answer a password login with ``phase=email_code`` and mail an
8-digit code.  This module keeps the IMAP plumbing small: connect, remember
the newest UID before the login request, then poll for messages that arrive
afterwards and extract the code.
"""

import email
import imaplib
import os
import re
import time
from email.header import decode_header
from html import unescape

DEFAULT_HOSTS = {
    'gmail.com': 'imap.gmail.com',
    'googlemail.com': 'imap.gmail.com',
    'qq.com': 'imap.qq.com',
    'foxmail.com': 'imap.qq.com',
    '163.com': 'imap.163.com',
    '126.com': 'imap.126.com',
    'outlook.com': 'outlook.office365.com',
    'hotmail.com': 'outlook.office365.com',
    'live.com': 'outlook.office365.com',
}
CODE_RE = re.compile(r'(?<!\d)(\d{8})(?!\d)')
CODE_HINTS = ('验证码', 'verification', 'login code', 'email code', 'ikuuu')
DEFAULT_TIMEOUT = 120
DEFAULT_INTERVAL = 3


def enabled():
    return bool(_secret_lines('IMAP_PASSWORD'))


def _secret_lines(name):
    lines = os.environ.get(name, '').splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    return [line.strip() for line in lines]


def settings(account_email, order=1):
    users = _secret_lines('IMAP_USER')
    passwords = _secret_lines('IMAP_PASSWORD')
    if not passwords:
        return None
    index = order - 1
    user = users[index] if index < len(users) else account_email
    password = passwords[index] if index < len(passwords) else passwords[0]
    if not user or not password:
        return None
    domain = user.rsplit('@', 1)[-1].lower()
    host = os.environ.get('IMAP_HOST', '').strip() or DEFAULT_HOSTS.get(domain)
    if not host:
        raise RuntimeError('无法从邮箱域名推断 IMAP 服务器，请设置 Secrets.IMAP_HOST')
    if host.endswith('gmail.com'):
        password = password.replace(' ', '')
    port = int(os.environ.get('IMAP_PORT', '').strip() or 993)
    return user, password, host, port


def _decode_header(value):
    parts = decode_header(value or '')
    decoded = []
    for part, charset in parts:
        if isinstance(part, bytes):
            decoded.append(part.decode(charset or 'utf-8', errors='replace'))
        else:
            decoded.append(part)
    return ''.join(decoded)


def message_text(message):
    """Return a plain-text rendering of an email message."""
    chunks = []
    for part in message.walk():
        content_type = part.get_content_type()
        if content_type not in ('text/plain', 'text/html'):
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        charset = part.get_content_charset() or 'utf-8'
        text = payload.decode(charset, errors='replace')
        if content_type == 'text/html':
            text = unescape(re.sub(r'<[^>]+>', ' ', text))
        chunks.append(text)
    return '\n'.join(chunks)


def extract_code(text):
    """Find an 8-digit login code, preferring numbers near a code hint."""
    text = ' '.join((text or '').split())
    for match in CODE_RE.finditer(text):
        context = text[max(0, match.start() - 80):match.end() + 80].lower()
        if any(hint in context for hint in CODE_HINTS):
            return match.group(1)
    match = CODE_RE.search(text)
    return match.group(1) if match else None


class Mailbox:
    def __init__(self, client, after_uid, site_hint=''):
        self.client = client
        self.after_uid = after_uid
        self.site_hint = (site_hint or '').split('.')[0].lower()

    def close(self):
        try:
            self.client.logout()
        except Exception:
            pass

    def wait_for_code(self, timeout=None, interval=None):
        timeout = timeout or int(os.environ.get('IMAP_CODE_TIMEOUT', '') or DEFAULT_TIMEOUT)
        interval = interval or int(os.environ.get('IMAP_CODE_INTERVAL', '') or DEFAULT_INTERVAL)
        deadline = time.time() + timeout
        started = time.time()
        while time.time() < deadline:
            code = self._new_code()
            if code:
                return code
            if time.time() - started > 30:
                code = self._new_code(allow_any=True)
                if code:
                    return code
            time.sleep(interval)
        return None

    def _new_code(self, allow_any=False):
        status, data = self.client.uid('search', None, f'UID {self.after_uid + 1}:*')
        if status != 'OK':
            return None
        uids = []
        for item in data or []:
            for token in (item or b'').split():
                if token.isdigit():
                    uids.append(int(token))
        for uid in sorted(set(uids), reverse=True):
            if uid <= self.after_uid:
                continue
            status, payload = self.client.uid('fetch', str(uid), '(RFC822)')
            if status != 'OK':
                continue
            for item in payload or []:
                if not isinstance(item, tuple) or len(item) < 2:
                    continue
                message = email.message_from_bytes(item[1])
                subject = _decode_header(message.get('Subject'))
                sender = _decode_header(message.get('From'))
                body = message_text(message)
                haystack = f'{subject}\n{sender}\n{body}'.lower()
                if self.site_hint and self.site_hint not in haystack and not allow_any:
                    continue
                code = extract_code(f'{subject}\n{body}')
                if code:
                    return code
        return None


def _latest_uid(client):
    status, data = client.uid('search', None, 'ALL')
    if status != 'OK':
        raise RuntimeError('无法读取 IMAP 邮件列表')
    uids = []
    for item in data or []:
        for token in (item or b'').split():
            if token.isdigit():
                uids.append(int(token))
    return max(uids) if uids else 0


def prepare(account_email, site_hint='', order=1):
    """Connect and record the newest UID before the login request is sent."""
    values = settings(account_email, order)
    if values is None:
        return None
    user, password, host, port = values
    client = imaplib.IMAP4_SSL(host, port, timeout=30)
    try:
        client.login(user, password)
        if host.endswith(('163.com', '126.com')):
            try:
                client.xatom('ID', '("name" "Minis" "version" "1.0")')
            except Exception:
                pass
        client.select('INBOX', readonly=True)
        return Mailbox(client, _latest_uid(client), site_hint)
    except BaseException:
        try:
            client.logout()
        except Exception:
            pass
        raise
