"""Prepare graph features and keep the original spans of replaced values."""

import re

from database.vacancy_text import TextEntity, hashtag_tokens


_ENTITIES = re.compile(
    r'(?P<email>(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+)'
    r'|(?P<url>(?:https?://|www\.|(?<!\w)(?:t|telegram)\.me/)\S+)'
    r'|(?P<phone>(?<!\w)(?:(?:\+7|8)[ \t-]*\(?\d{3}\)?[ \t-]*\d{3}[ \t-]*\d{2}[ \t-]*\d{2}'
    r'|\+[1-9](?:[ \t()-]*\d){7,14})(?!\w))'
    r'|(?P<technology>(?<!\w)\.net\b|(?<!\w)[cс](?:\+\+|#)(?!\w)'
    r'|(?<!\w)(?:[а-яa-z_][а-яa-z0-9_]*(?:[./+\-][а-яa-z0-9_]+)+'
    r'|[а-яa-z_][а-яa-z0-9_]*\d[а-яa-z0-9_]*|\d+[а-яa-z][а-яa-z0-9_]*)(?!\w))'
    r'|(?P<number>(?<!\w)[+-]?(?:\d{1,3}(?:[ \t\u00a0\u202f]\d{3})+|\d+)'
    r'(?:[.,]\d+)?(?!\w))',
    re.IGNORECASE,
)
_WORDS = re.compile(r'[а-яa-z0-9_]+(?:[./+\-][а-яa-z0-9_]+)*|[$€₽%]', re.IGNORECASE)
_REPLACE = str.maketrans({'ё':'е','–':'-','—':'-'})


def graph_text(text, sentence_split, stop_words):
    normalized = text.lower().translate(_REPLACE)
    offsets = None
    if len(normalized) != len(text):
        offsets = [i for i,char in enumerate(text) for _ in char.lower()]
    prefix = 'protectedentitytoken'
    while prefix in normalized:
        prefix += 'x'
    replacements = {}
    entities = []

    def replace(match):
        kind = match.lastgroup
        token = match[0]
        value = token.rstrip('.,!?;:)]}') if kind == 'url' else token
        if kind == 'technology':
            replacement = value
        else:
            replacement = f'<{kind}>'
            start = match.start()
            last = start+len(value)-1
            if offsets is not None:
                start,last = offsets[start],offsets[last]
            entities.append(TextEntity(kind,text[start:last+1],start,last+1))
        key = f'{prefix}{len(replacements)}z'
        replacements[key] = replacement
        return f' {key} {token[len(value):]}'

    prepared = _ENTITIES.sub(replace,normalized)
    sentences = []
    for sentence in sentence_split(prepared):
        words = [replacements.get(word,word) for word in _WORDS.findall(sentence)]
        words = [word for word in words if word not in stop_words]
        if words:
            sentences.append(words)
    entities.extend(hashtag_tokens(text))
    return sentences,sorted(entities,key=lambda entity:entity.start)
