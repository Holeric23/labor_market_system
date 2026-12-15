from dataclasses import dataclass
import re


_TELEPOST_FILE = re.compile(
    r'(?:!?\[(?P<label>[^\[\]\r\n]*)\]\()?https?://app\.telepost\.me/api/bot-cdn/uploads/file/'
    r'[A-Za-z0-9_%=.+~-]+(?(label)\)?)', re.IGNORECASE)
_TEXT_EDGE = ' \t\r\u200b\u200c\u200d\u2060\ufeff\u00a0'
_MARK = r'(?:\*{2,}+|_{2,}+|~{2,}+)++'
_FORMATTING = re.compile(rf'(?<![\w*~]){_MARK}(?![*_~])|(?<![*_~]){_MARK}(?![\w*~])')
_TRAILING_MARK = re.compile(rf'(?<![*_~]){_MARK}\Z')
_LEADING_MARK = re.compile(_MARK)
_FENCE = re.compile(r'(?m)^[ \t]*\x60{3,}(?:[\w+.#-]+)?[ \t]*$')
_HASHTAG = re.compile(r'(?<![^\W_])(?<!#)#\w+')
_TITLE_EXCLUDED = frozenset({'hashtag'})
_INLINE = re.compile(
    r'!?\[(?P<label>[^\[\]\r\n]*)\]\((?P<url>https?://(?:[^()\s]|\([^()\s]*\))+)\)'
    r'|(?P<address>https?://[^\s<>\[\]\x60]+|(?<![\w.+-])[\w.+-]+@[\w.-]+\.[a-z]{2,}|@[a-z][a-z0-9_]+)'
    r'|\x60(?P<code>[^\x60\r\n]+)\x60', re.IGNORECASE)


@dataclass(frozen=True)
class TextEntity:
    kind: str
    value: str
    start: int
    end: int


def hashtag_tokens(text):
    protected = iter(match.span() for match in _INLINE.finditer(text))
    span = next(protected,None)
    for match in _HASHTAG.finditer(text):
        while span is not None and span[1] <= match.start():
            span = next(protected,None)
        if span is None or match.end() <= span[0]:
            start = match.start()
            label = match[0]
            if text[max(0,start-2):start] == '__':
                label = re.sub(r'_{2,}$','',label)
            if len(label) > 1 and not re.match(r'-\w',text[match.end():match.end()+2]):
                yield TextEntity('hashtag',label,start,start+len(label))


def without_entities(text, entities, excluded):
    parts = []
    end = 0
    for token in entities:
        if token.kind in excluded:
            parts.extend((text[end:token.start],' '))
            end = token.end
    parts.append(text[end:])
    return ''.join(parts)


def _readable_text(text, *, keep_link_targets):
    def caption(match):
        return (match['label'] or '').strip(_TEXT_EDGE)

    text = _FENCE.sub('',_TELEPOST_FILE.sub(caption,text))
    parts = []
    end = 0
    for match in _INLINE.finditer(text):
        gap = text[end:match.start()]
        parts.append(_FORMATTING.sub('',gap))
        if match['url']:
            url = match['url']
            label = _FORMATTING.sub('',match['label']).strip(_TEXT_EDGE)
            mention_url = 'https://t.me/'+label[1:].casefold() if label.startswith('@') else None
            if not keep_link_targets:
                parts.append(label)
            elif not label or label == url:
                parts.append(url)
            elif url.rstrip('/').casefold() == mention_url:
                parts.append(label)
            else:
                parts.append(f'{label} ({url})')
        elif match['address']:
            address = match['address']
            opening = _TRAILING_MARK.search(gap)
            if opening and address.endswith(opening[0]):
                address = address[:-len(opening[0])]
            leading = _LEADING_MARK.match(address)
            if leading and text.startswith(leading[0],match.end()):
                address = address[len(leading[0]):]
            parts.append(address)
        else:
            parts.append(match['code'])
        end = match.end()
    parts.append(_FORMATTING.sub('',text[end:]))
    return ''.join(parts)


def vacancy_text(text):
    readable = _readable_text(text,keep_link_targets=True)
    lines = [line.rstrip(_TEXT_EDGE) for line in readable.splitlines()]
    return re.sub(r'\n{3,}','\n\n','\n'.join(lines)).strip(_TEXT_EDGE+'\n')


def visible_title(text):
    for line in _readable_text(text,keep_link_targets=False).splitlines():
        line = without_entities(line,hashtag_tokens(line),_TITLE_EXCLUDED)
        line = re.sub(r'[ \t]{2,}',' ',line).strip(_TEXT_EDGE+' ·|–—-')
        if any(char.isalnum() for char in line):
            return line
    return ''


def vacancy_title(text, limit=110):
    line = visible_title(text) or 'Вакансия'
    return line if len(line)<=limit else line[:limit-1].rstrip()+'…'
