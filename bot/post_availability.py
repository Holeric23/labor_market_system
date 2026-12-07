"""Verify public Telegram posts without borrowing the parser's account."""
import asyncio
import re
from html.parser import HTMLParser

import aiohttp
from database.vacancy_text import visible_title


class PostPreview(HTMLParser):
    def __init__(self, post):
        super().__init__()
        self.post = post.lower()
        self.found = False
        self.in_error = False
        self.missing = False
        self.error_text = []
        self.text_depth = 0
        self.caption = []
        self.has_media = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = (attrs.get('class') or '').split()
        if 'tgme_widget_message' in classes and (attrs.get('data-post') or '').lower()==self.post:
            self.found = True
        if any(name in classes for name in ('tgme_widget_message_photo_wrap','tgme_widget_message_video_player',
                                            'tgme_widget_message_document_wrap')):
            self.has_media = True
        if 'tgme_widget_message_error' in classes:
            self.in_error = True
        if tag=='div' and (self.text_depth or 'tgme_widget_message_text' in classes):
            self.text_depth += 1

    def handle_endtag(self, tag):
        if tag=='div':
            if self.in_error:
                self.missing = ''.join(self.error_text).strip()=='Post not found'
            self.in_error = False
            if self.text_depth:
                self.text_depth -= 1

    def handle_data(self, data):
        if self.in_error:
            self.error_text.append(data)
        if self.text_depth:
            self.caption.append(data)


async def _check(session, url):
    match = re.fullmatch(r'https://t\.me/([a-zA-Z0-9_]+/[1-9][0-9]*)',url)
    if not match:
        return 'unknown'
    try:
        async with session.get(url,params={'embed':'1','mode':'tme'},allow_redirects=False) as response:
            if response.status!=200:
                return 'unknown'
            preview = PostPreview(match[1])
            preview.feed(await response.text())
            preview.close()
            if preview.found and visible_title(''.join(preview.caption)):
                return 'available'
            if preview.missing or (preview.found and (preview.caption or preview.has_media)):
                return 'missing'
    except (aiohttp.ClientError,TimeoutError,UnicodeError):
        pass
    return 'unknown'


def check_posts(urls):
    async def check_batch():
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12),
                                         connector=aiohttp.TCPConnector(limit=5)) as session:
            return dict(zip(urls,await asyncio.gather(*(_check(session,url) for url in urls))))
    return asyncio.run(check_batch())
