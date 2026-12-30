"""Map explicit single-card facts to the existing Bug JSON schema."""
from html import unescape
from html.parser import HTMLParser
import json
import re

from . import card_client
from .inputs import load

_FACTS = {
    'expected_behavior': ('预期', '预期结果', '预期行为', '期望', '期望结果', '期望行为',
                          'expected', 'expected result', 'expected behavior', 'expectedbehavior',
                          'expected_behavior'),
    'actual_behavior': ('实际', '实际结果', '实际行为', 'actual', 'actual result', 'actual behavior',
                        'actualbehavior', 'actual_behavior'),
    'repro_steps': ('步骤', '复现步骤', '重现步骤', '操作步骤', 'repro steps', 'reproduction steps'),
}
_FIELDS = {alias: key for key, aliases in _FACTS.items() for alias in aliases}
_SECTIONS = re.compile(r'^(?:#{1,6}\s+|[-*]\s+)?\s*([^:：]+?)(?:\s*[:：]\s*(.*))?$')
_PRIVATE = re.compile(r'(?i)\b(?:https?://|bearer\s+)\S+|'
                      r'\b(?:cookie|authorization|token|password|api[_-]?key|secret)\b["\']?\s*[:=][^\r\n]*')
_PRIVATE_KEY = re.compile(r'(?i)(?:^|[^a-z0-9])(?:authorization|cookies?|tokens?|password|passwd|'
                          r'api[_ -]?key|secrets?|credentials?)(?:$|[^a-z0-9])')
_CAMEL_BOUNDARY = re.compile(r'(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])')
_REDACTED = '[已隐藏]'
_BLOCKS = {'br', 'p', 'div', 'li', 'tr', 'ul', 'ol', 'section', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}
_HIDDEN = {'script', 'style', 'template', 'noscript'}
_TYPED_FIELDS = {'expected_behavior': 'expectedBehavior', 'actual_behavior': 'actualBehavior'}
BEHAVIORS = {'expected_behavior': '预期结果', 'actual_behavior': '实际结果'}
_MARKUP = re.compile(r'^\s*(?:<(?:div|p|span|section|ol|ul|br|h[1-6])(?:\s|/?>))', re.I)


class CardText(HTMLParser):
    """Extract visible card text while discarding hidden HTML content."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = []

    def handle_starttag(self, tag, attrs):
        """Track hidden elements and insert line breaks at block boundaries."""
        if tag in _HIDDEN:
            self.hidden.append(tag)
        elif not self.hidden and tag in _BLOCKS:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        """Close a hidden element or delimit a visible block."""
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()
        elif not self.hidden and tag in _BLOCKS:
            self.parts.append('\n')

    def handle_data(self, data):
        """Collect text only outside hidden elements."""
        if not self.hidden:
            self.parts.append(data)


def _text(value, *, rich=False):
    """Extract and redact visible text from an optionally nested HTML field."""
    if not isinstance(value, str):
        return None
    parser = CardText()
    parser.feed(value)
    parser.close()
    text = ''.join(parser.parts)
    # Some card bodies wrap entity-escaped rich text in another HTML layer.
    if rich:
        for _ in range(2):
            markup = text if _MARKUP.match(text) else unescape(text)
            if not _MARKUP.match(markup):
                break
            nested = CardText()
            nested.feed(markup)
            nested.close()
            text = ''.join(nested.parts)
    text = _PRIVATE.sub(_REDACTED, text)
    return '\n'.join(line.strip() for line in text.splitlines() if line.strip())


def _sections(body):
    """Extract only explicitly labeled facts from the card body."""
    sections, key = [], None
    for line in body.splitlines():
        match = _SECTIONS.fullmatch(line)
        field = _FIELDS.get(match[1].strip('* ').lower()) if match else None
        if field:
            key = field
            lines = [match[2].strip('* ')] if match[2] else []
            sections.append((field, lines))
        elif line.startswith('#') or (match and match[2] is not None and not line.startswith(('-', '*'))):
            key = None
        elif key:
            lines.append(line)
    return [(field, '\n'.join(lines)) for field, lines in sections if lines]


def _clean(value):
    """Redact credential-bearing keys and clean values throughout JSON fields."""
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, list):
        return [_clean(item) for item in value]
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items()
                if not isinstance(key, str)
                or (not _PRIVATE_KEY.search(_CAMEL_BOUNDARY.sub('_', key))
                    and _PRIVATE.sub(_REDACTED, key) == key)}
    return value


def _present(value):
    """Check that a fact has usable content, retaining typed scalar values."""
    if isinstance(value, str):
        return value.strip() not in ('', _REDACTED)
    if isinstance(value, (list, dict)):
        return not value or any(_present(item) for item in (value.values() if isinstance(value, dict) else value))
    return True


def _put(fields, key, value):
    """Add a fact or reject contradictory sources without exposing their values."""
    if not _present(value):
        return
    if key == 'repro_steps' and isinstance(value, str):
        value = value.splitlines()
    if key in fields and json.dumps(fields[key], sort_keys=True) != json.dumps(value, sort_keys=True):
        raise ValueError(f'卡片或补充材料中的 {key} 不一致；请核对后改用 --bug JSON')
    fields[key] = value


def missing_behavior(data):
    """List behavior fields that the card or user did not provide."""
    return [key for key in BEHAVIORS if key not in data or not _present(data[key])]


def load_seed(url, supplement=None, *, blind=False, context=None):
    """Load the selected card without guessing missing facts.

    Args:
        url: Link to the requested Bug.
        supplement: Optional user-supplied JSON file of additional facts.
        blind: Limit remote input to the title and status.
        context: Optional output mapping of card identity and fact provenance.
    """
    space, seq = card_client.parse(url)
    card = card_client.load_single(space, seq)
    raw_status = card.get('status')
    if not isinstance(raw_status, str) or not raw_status.strip():
        raise ValueError('卡片缺少可用状态，无法判断是否应停止分析')
    status = raw_status.strip().lower()
    bug_id = f'{space}-{seq}'
    if status in card_client.REVIEW_STATUSES:
        return None, dict(bug_id=bug_id, card_status=status, localization='review_status',
                          message='请先复核卡片状态；未执行缺陷裂变')

    title = _text(card.get('title'))
    if not title or title == '[已隐藏]':
        raise ValueError('卡片缺少可用标题，请补充现象后改用 --bug JSON')
    body = '' if blind else (_text(card.get('detail'), rich=True) or '')
    fields, sources = {}, {}

    def put(key, value, origin):
        """Record a fact with its first source."""
        old = key in fields
        _put(fields, key, value)
        if not old and key in fields:
            sources[key] = origin

    for key, value in _sections(body):
        put(key, value, '卡片正文明确标注')
    properties = None if blind else card.get('properties')
    for item in properties if isinstance(properties, list) else ():
        if not isinstance(item, dict) or not isinstance(item.get('propertyName'), str):
            continue
        key = _FIELDS.get(' '.join(item['propertyName'].lower().split()))
        if key and item.get('displayValue') is not None:
            put(key, _clean(item['displayValue']), '卡片字段')
    if not blind:
        for key, camel in _TYPED_FIELDS.items():
            for source in (key, camel):
                if card.get(source) is not None:
                    put(key, _clean(card[source]), '卡片字段')

    if supplement is not None:
        extra = load(supplement)
        allowed = {'expected_behavior', 'actual_behavior', 'repro_steps', 'input_data'}
        if not blind:
            allowed.add('confirmed_anchors')
        if not set(extra) <= allowed:
            if blind:
                raise ValueError('盲测补充只能提供现象、预期、输入及复现步骤，不能提供答案或锚点')
            raise ValueError('--seed-supplement 只接受预期、实际、复现步骤、触发输入及已确认锚点')
        for key, value in extra.items():
            put(key, _clean(value), '用户补充')
    if context is not None and not blind:
        context.update(space=space, sequence=seq, sources=sources)
    return dict(fields, bug_id=bug_id, title=title, description=body), {}
