"""Read-only mail sources: .eml (RFC 822) and Outlook .msg.

A mail is one "page": its headers, body text and the names of its
attachments. Attachment contents are not opened or indexed. The HTML body
is returned sanitized for a sandboxed frame; remote content is never
fetched by this module.
"""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy
from email.utils import getaddresses, parsedate_to_datetime
from html.parser import HTMLParser
import html
import io
import re
import struct

MAIL_EXTENSIONS = {'.eml', '.msg'}
MAX_MAIL_BYTES = 64 * 1024 * 1024
MAX_BODY_CHARS = 2_000_000
MAX_INLINE_IMAGE_BYTES = 5 * 1024 * 1024
MAX_INLINE_TOTAL_BYTES = 20 * 1024 * 1024
MAX_ATTACHMENTS = 500
_INLINE_IMAGE_TYPES = {'image/png', 'image/jpeg', 'image/gif', 'image/bmp', 'image/webp'}


def is_mail(name):
    return isinstance(name, str) and any(name.lower().endswith(suffix) for suffix in MAIL_EXTENSIONS)


def read_mail_bytes(path):
    with open(path, 'rb') as stream: raw = stream.read(MAX_MAIL_BYTES + 1)
    if len(raw) > MAX_MAIL_BYTES: raise ValueError('This mail exceeds the 64 MB local reader limit.')
    return raw


# --- HTML handling -----------------------------------------------------------

_DROP_WITH_CONTENT = {'script', 'noscript', 'iframe', 'frame', 'frameset', 'object', 'embed', 'applet', 'template', 'svg', 'math', 'title'}
_DROP_TAG = {'html', 'head', 'body', 'meta', 'link', 'base', 'form', 'input', 'button', 'select', 'option', 'textarea', 'audio', 'video', 'source', 'track', 'canvas', 'dialog'}
_VOID = {'br', 'hr', 'img', 'col', 'wbr'}
_URL_ATTRIBUTES = {'href', 'src', 'background', 'poster', 'action', 'formaction', 'xlink:href', 'srcset', 'ping', 'data'}
_BLOCK = {'p', 'div', 'br', 'tr', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'table', 'blockquote', 'pre', 'hr', 'ul', 'ol'}


class _Sanitizer(HTMLParser):
    """Keep presentational markup; drop anything that runs code or loads remote content."""

    def __init__(self, inline_images):
        super().__init__(convert_charrefs=True)
        self.inline_images, self.parts, self.skip, self.in_style = inline_images, [], 0, False

    def _attributes(self, tag, attributes):
        kept = []
        for name, value in attributes:
            name = name.lower()
            if name.startswith('on') or value is None and name in _URL_ATTRIBUTES: continue
            value = '' if value is None else value
            if name in _URL_ATTRIBUTES:
                target = value.strip()
                if name == 'src' and tag == 'img' and target.lower().startswith('cid:'):
                    data = self.inline_images.get(target[4:].strip('<>').lower())
                    if not data: continue
                    value = data
                elif name == 'href' and tag == 'a' and re.match(r'(?i)(https?:|mailto:)', target): value = target
                else: continue
            kept.append(f' {name}="{html.escape(value, quote=True)}"')
        if tag == 'a': kept.append(' rel="noopener noreferrer"')
        return ''.join(kept)

    def handle_starttag(self, tag, attributes):
        if tag in _DROP_WITH_CONTENT: self.skip += 1; return
        if self.skip or tag in _DROP_TAG: return
        self.in_style = tag == 'style'
        self.parts.append(f'<{tag}{self._attributes(tag, attributes)}>')

    def handle_startendtag(self, tag, attributes):
        if self.skip or tag in _DROP_WITH_CONTENT or tag in _DROP_TAG: return
        self.parts.append(f'<{tag}{self._attributes(tag, attributes)}>')

    def handle_endtag(self, tag):
        if tag in _DROP_WITH_CONTENT: self.skip = max(0, self.skip - 1); return
        if self.skip or tag in _DROP_TAG or tag in _VOID: return
        if tag == 'style': self.in_style = False
        self.parts.append(f'</{tag}>')

    def handle_data(self, data):
        if self.skip: return
        # Style text is raw CSS: escaping would break selectors, so only keep it from closing its element.
        self.parts.append(data.replace('<', '\\3c ') if self.in_style else html.escape(data, quote=False))


def sanitize_html(markup, inline_images=None):
    parser = _Sanitizer(inline_images or {})
    try: parser.feed(markup); parser.close()
    except Exception: return ''
    # CSS can still name remote URLs; the viewer's frame policy blocks loading them.
    return ''.join(parser.parts)


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attributes):
        if tag in {'script', 'style', 'head', 'title'}: self.skip += 1
        elif tag in _BLOCK: self.parts.append('\n')

    def handle_endtag(self, tag):
        if tag in {'script', 'style', 'head', 'title'}: self.skip = max(0, self.skip - 1)
        elif tag in _BLOCK: self.parts.append('\n')

    def handle_data(self, data):
        if not self.skip: self.parts.append(data)


def html_to_text(markup):
    parser = _TextExtractor()
    try: parser.feed(markup); parser.close()
    except Exception: return ''
    text = ''.join(parser.parts).replace('\xa0', ' ')
    lines = [re.sub(r'[ \t]+', ' ', line).strip() for line in text.splitlines()]
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(lines)).strip()


def _data_uri(content_type, data): return f'data:{content_type};base64,' + base64.b64encode(data).decode('ascii')


def _inline_images(candidates):
    """Map Content-ID -> data URI for small embedded images, within a total budget."""
    images, total = {}, 0
    for content_id, content_type, data in candidates:
        if not content_id or content_type not in _INLINE_IMAGE_TYPES or len(data) > MAX_INLINE_IMAGE_BYTES: continue
        if total + len(data) > MAX_INLINE_TOTAL_BYTES: break
        total += len(data); images[content_id.strip('<>').lower()] = _data_uri(content_type, data)
    return images


def _clip(text): return (text or '')[:MAX_BODY_CHARS]


def _iso(moment):
    if moment is None: return ''
    if moment.tzinfo is None: moment = moment.replace(tzinfo=timezone.utc)
    return moment.isoformat(timespec='seconds')


def _result(subject, sender, to, cc, date, text, markup, attachments, images, notices, message_id=''):
    safe_html = sanitize_html(_clip(markup), images) if markup else ''
    body = _clip(text).replace('\r\n', '\n').strip() or (html_to_text(markup) if markup else '')
    return {'format': 'mail', 'editable': False, 'subject': (subject or '').strip(), 'from': (sender or '').strip(),
            'to': (to or '').strip(), 'cc': (cc or '').strip(), 'date': date, 'text': body, 'html': safe_html,
            'attachments': attachments[:MAX_ATTACHMENTS], 'notices': notices, 'message_id': (message_id or '').strip()[:998]}


# --- .eml --------------------------------------------------------------------

def _addresses(message, header):
    try: return ', '.join(f'{name} <{address}>' if name and address else address or name for name, address in getaddresses([str(value) for value in message.get_all(header, [])]))
    except Exception: return str(message.get(header, '') or '')


def _eml(raw):
    message = message_from_bytes(raw, policy=policy.default)
    text = markup = ''
    attachments, candidates, notices = [], [], []
    for part in message.walk():
        if part.is_multipart(): continue
        content_type, disposition = part.get_content_type(), part.get_content_disposition()
        filename = part.get_filename()
        if disposition != 'attachment' and not filename and content_type in {'text/plain', 'text/html'}:
            try: content = part.get_content()
            except Exception: content = (part.get_payload(decode=True) or b'').decode('utf-8', 'replace')
            if content_type == 'text/plain' and not text: text = content
            elif content_type == 'text/html' and not markup: markup = content
            continue
        data = part.get_payload(decode=True) or b''
        content_id = str(part.get('Content-ID', '') or '')
        if content_id: candidates.append((content_id, content_type, data))
        if filename or disposition == 'attachment':
            attachments.append({'name': str(filename or 'attachment'), 'size': len(data), 'content_type': content_type})
    try: date = _iso(parsedate_to_datetime(str(message['Date']))) if message['Date'] else ''
    except (TypeError, ValueError): date = ''
    return _result(str(message.get('Subject', '') or ''), _addresses(message, 'From'), _addresses(message, 'To'), _addresses(message, 'Cc'),
                   date, text, markup, attachments, _inline_images(candidates), notices, str(message.get('Message-ID', '') or ''))


# --- .msg --------------------------------------------------------------------

_FILETIME_EPOCH = datetime(1601, 1, 1, tzinfo=timezone.utc)


class _Storage:
    """One MAPI object (the message, a recipient or an attachment) inside the compound file."""

    def __init__(self, ole, prefix=()):
        self.ole, self.prefix = ole, list(prefix)
        self.fixed = self._fixed_properties()
        codepage = self.fixed.get(0x3FFD) or self.fixed.get(0x3FDE)
        self.codec = 'utf-8' if codepage == 65001 else f'cp{codepage}' if isinstance(codepage, int) and codepage else 'cp1252'

    def _read(self, name):
        path = self.prefix + [name]
        if not self.ole.exists(path): return None
        with self.ole.openstream(path) as stream: return stream.read(MAX_MAIL_BYTES)

    def _fixed_properties(self):
        """Numeric properties from the properties stream: 16-byte entries after a header."""
        raw = self._read('__properties_version1.0')
        if not raw: return {}
        header = 32 if not self.prefix else 8  # top-level message : recipient/attachment
        values = {}
        for offset in range(header, len(raw) - 15, 16):
            kind, identifier, _flags = struct.unpack_from('<HHI', raw, offset)
            if kind == 0x0003: values[identifier] = struct.unpack_from('<i', raw, offset + 8)[0]
            elif kind == 0x0040: values[identifier] = struct.unpack_from('<Q', raw, offset + 8)[0]
        return values

    def text(self, identifier):
        raw = self._read(f'__substg1.0_{identifier:04X}001F')
        if raw is not None: return raw.decode('utf-16-le', 'replace').rstrip('\x00')
        raw = self._read(f'__substg1.0_{identifier:04X}001E')
        if raw is None: return ''
        try: return raw.decode(self.codec, 'replace').rstrip('\x00')
        except LookupError: return raw.decode('cp1252', 'replace').rstrip('\x00')

    def binary(self, identifier): return self._read(f'__substg1.0_{identifier:04X}0102')

    def time(self, identifier):
        value = self.fixed.get(identifier)
        if not value: return None
        try: return _FILETIME_EPOCH + timedelta(microseconds=value // 10)
        except OverflowError: return None

    def children(self, marker):
        names = sorted({entry[len(self.prefix)] for entry in self.ole.listdir(streams=False, storages=True)
                        if len(entry) > len(self.prefix) and entry[:len(self.prefix)] == self.prefix and entry[len(self.prefix)].startswith(marker)})
        return [_Storage(self.ole, self.prefix + [name]) for name in names]


def _decode_html(raw, storage):
    if raw is None: return ''
    match = re.search(br'(?i)<meta[^>]+charset\s*=\s*["\']?\s*([\w-]+)', raw[:4096])
    for codec in ([match.group(1).decode('ascii', 'ignore')] if match else []) + [storage.codec, 'utf-8']:
        try: return raw.decode(codec)
        except (LookupError, UnicodeDecodeError): continue
    return raw.decode('utf-8', 'replace')


def _msg_from_ole(ole):
    message = _Storage(ole)
    notices, attachments, candidates = [], [], []
    for item in message.children('__attach_version1.0_'):
        name = item.text(0x3707) or item.text(0x3704) or item.text(0x3001) or 'attachment'
        data = item.binary(0x3701)
        content_type = item.text(0x370E) or 'application/octet-stream'
        attachments.append({'name': name, 'size': len(data) if data is not None else 0, 'content_type': content_type})
        if data is None: notices.append(f'Attachment "{name}" is an embedded item and is not listed in detail.')
        elif item.text(0x3712): candidates.append((item.text(0x3712), content_type, data))
    recipients = {1: [], 2: []}
    for item in message.children('__recip_version1.0_'):
        name, address = item.text(0x3001), item.text(0x39FE) or item.text(0x3003)
        label = f'{name} <{address}>' if name and address and name != address else address or name
        if label: recipients.setdefault(item.fixed.get(0x0C15, 1), []).append(label)
    sender_name = message.text(0x0C1A) or message.text(0x0042)
    sender_address = message.text(0x5D01) or message.text(0x5D02) or message.text(0x0C1F) or message.text(0x0065)
    sender = f'{sender_name} <{sender_address}>' if sender_name and sender_address and '@' in sender_address else sender_name or sender_address
    moment = message.time(0x0039) or message.time(0x0E06)
    date = _iso(moment)
    if not date:
        found = re.search(r'(?im)^Date:\s*(.+)$', message.text(0x007D))
        try: date = _iso(parsedate_to_datetime(found.group(1).strip())) if found else ''
        except (TypeError, ValueError): date = ''
    text, markup = message.text(0x1000), _decode_html(message.binary(0x1013), message)
    if not text and not markup and message.binary(0x1009) is not None:
        notices.append('This message stores its body only as compressed rich text, which is not shown here. Open the original in Outlook to read it.')
    return _result(message.text(0x0037), sender, ', '.join(recipients.get(1, [])) or message.text(0x0E04),
                   ', '.join(recipients.get(2, [])) or message.text(0x0E03), date, text, markup, attachments, _inline_images(candidates), notices,
                   message.text(0x1035))


def _msg(raw):
    try: import olefile
    except ImportError: raise ValueError('Outlook .msg support is not installed in this build.') from None
    if not olefile.isOleFile(data=raw): raise ValueError('This file is not a valid Outlook message.')
    with olefile.OleFileIO(io.BytesIO(raw)) as ole: return _msg_from_ole(ole)


# --- public API --------------------------------------------------------------

def mail_document(raw, suffix):
    if len(raw) > MAX_MAIL_BYTES: raise ValueError('This mail is too large to open.')
    suffix = suffix.lower()
    if suffix == '.eml': return _eml(raw)
    if suffix == '.msg': return _msg(raw)
    raise ValueError('Unsupported mail format.')


def mail_markdown(document):
    """Plain Markdown rendition used for extraction, search context and AI reading."""
    lines = ['# ' + (document['subject'] or '(no subject)'), '']
    for label, key in (('From', 'from'), ('To', 'to'), ('Cc', 'cc'), ('Date', 'date')):
        if document.get(key): lines.append(f'- {label}: {document[key]}')
    if document['attachments']:
        lines += ['', '## Attachments', ''] + [f"- {item['name']} ({item['size']} bytes)" for item in document['attachments']]
    lines += ['', '## Body', '', document['text'] or '(no text body)']
    return '\n'.join(lines).strip() + '\n'


def mail_pages(raw, suffix):
    return [{'text': mail_markdown(mail_document(raw, suffix))}]
