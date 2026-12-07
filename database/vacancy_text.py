import re


_TELEPOST_FILE = re.compile(
    r'(?:!?\[(?P<label>[^\[\]\r\n]*)\]\()?https?://app\.telepost\.me/api/bot-cdn/uploads/file/'
    r'[A-Za-z0-9_%=.+~-]+(?(label)\)?)', re.IGNORECASE)


def vacancy_text(text):
    def caption(match):
        return (match['label'] or '').strip(' \t\u200b\u200c\u200d\u2060\ufeff\u00a0')
    return _TELEPOST_FILE.sub(caption,text).strip()


def visible_title(text):
    text = vacancy_text(text)
    for line in text.splitlines():
        # Telethon serializes rich text, including invisible media captions,
        # as Markdown. Extract the visible title before shortening it.
        line = re.sub(r'!?\[([^\]\n]*)\]\(https?://(?:[^()\s]|\([^()\s]*\))*\)', r'\1', line)
        line = re.sub(r'\*{2,}', '', line)
        line = re.sub(r'(__|~~|`)(.+?)\1', r'\2', line)
        line = line.strip(' \t\r\u200b\u200c\u200d\u2060\ufeff\u00a0')
        if line:
            return line
    return ''


def vacancy_title(text, limit=110):
    line = visible_title(text) or 'Вакансия'
    return line if len(line)<=limit else line[:limit-1].rstrip()+'…'
