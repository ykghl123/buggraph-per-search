"""Read a single explicitly selected Issue card using a local authorized CLI.

The example URL shape is ``https://issues.example.com/issues/<space>-<seq>/show``.
Adjust ``CARD_HOST``, the path pattern and the CLI command if your issue
tracker uses a different convention.
"""
import json
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import urlsplit

CARD_HOST = 'issues.example.com'
REVIEW_STATUSES = frozenset(('not-a-bug', '暂未复现', '非缺陷', '无法复现'))


def parse(url):
    """Validate a single Issue Bug URL and return its space and sequence."""
    if not isinstance(url, str) or len(url) > 4096 or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise ValueError('需要 Issue 单卡链接')
    u = urlsplit(url)
    match = re.fullmatch(r'/issues/([A-Za-z0-9][A-Za-z0-9_-]{0,63})-([1-9][0-9]{0,9})/show/?', u.path)
    if u.scheme != 'https' or u.netloc != CARD_HOST or not match:
        raise ValueError('需要 Issue 单卡链接')
    return match.groups()


def _request(*args):
    """Run a bounded local issue-cli request without a shell or stdin."""
    exe = shutil.which('issue-cli') or str(Path.home() / '.issue-cli/bin/issue-cli')
    try:
        result = subprocess.run([exe, *args],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                shell=False, timeout=45, text=True, encoding='utf-8')
    except subprocess.TimeoutExpired:
        raise ValueError('读取 Issue 卡片超时') from None
    except (FileNotFoundError, PermissionError):
        raise ValueError('issue-cli 不可用，请检查安装与执行权限，或改用 --bug JSON') from None
    except UnicodeError:
        raise ValueError('Issue 卡片返回文本编码无效') from None
    if result.returncode:
        raise ValueError('Issue 读取失败，检查登录、多用户 ISSUE_USERNAME 和卡片访问权限')
    if len(result.stdout) > 256 * 1024:
        raise ValueError('Issue 卡片返回内容过大')
    try:
        payload = json.loads(result.stdout)
    except (ValueError, RecursionError):
        raise ValueError('Issue 未返回有效 JSON') from None
    if not isinstance(payload, dict):
        raise ValueError('Issue 未返回有效 JSON 对象')
    return payload


def fetch(space, *args):
    """Fetch one CLI card operation and validate its response envelope."""
    payload = _request('card', *args, '--space', space, '--brief')
    if payload.get('code') != 200:
        raise ValueError('Issue 未返回有效卡片')
    return payload


def development(space, seq):
    """Read only the selected card's review/merge associations.

    Args:
        space: Exact issue space prefix from the card URL.
        seq: Exact sequence number from that URL.
    """
    payload = _request('devinfo', 'card', '--space', space, '--sequences', seq)
    rows = payload.get('result')
    if type(payload.get('status')) is not int or payload['status'] != 0 or not isinstance(rows, list):
        raise ValueError('卡片代码关联不可用')
    if not rows:
        return {}
    if len(rows) != 1 or not isinstance(rows[0], dict) or str(rows[0].get('sequence')) != seq:
        raise ValueError('代码关联结果与指定卡片不一致')
    return rows[0]


def load_single(space, seq, reader=None):
    """Read exactly one Bug card and verify that its identity matches the URL."""
    payload = (reader or fetch)(space, 'get', '--sequence', seq)
    cards = payload.get('cards') if isinstance(payload, dict) else None
    if not isinstance(cards, list) or len(cards) != 1 or not isinstance(cards[0], dict):
        raise ValueError('Issue 必须返回且仅返回指定单卡')
    card = cards[0]
    if str(card.get('sequence')) != seq or card.get('spacePrefixCode') != space:
        raise ValueError('卡片与链接不一致')
    kind = card.get('type')
    name = kind.get('name') if isinstance(kind, dict) else None
    if not isinstance(name, str) or name.strip().lower() != 'bug':
        raise ValueError('非 Bug 卡片')
    return card
