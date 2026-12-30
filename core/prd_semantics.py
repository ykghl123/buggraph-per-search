from html import unescape
import re


def _visible_markdown(source, quote):
    """Match a citation against rendered Markdown text without crossing source lines."""
    def visible(text):
        text = unescape(text)
        text = re.sub(r'!\[([^\]]*)\]\([^)]*\)', r' \1 ', text)
        text = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', text)
        text = re.sub(r'<br\s*/?>', ' ', text, flags=re.I)
        text = re.sub(r'<[^>]*>', ' ', text)
        text = re.sub(r'(?<!\\)[*_~]{1,3}', '', text)
        text = text.replace('`', '').replace('|', ' ')
        return ' '.join(text.split())

    rendered = visible(quote)
    return bool(rendered) and rendered in visible(source)
