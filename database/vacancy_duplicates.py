"""Persistent repost groups and owner corrections."""

import hashlib
import json
import re
import unicodedata
from collections import Counter

from database.connection import connect
from database.repository import _owner, _positive_id
from database.vacancy_text import hashtag_tokens, vacancy_text, vacancy_title, without_entities


_LIST_ITEM = re.compile(r'^(?:[•▪◦‣●]+[\ufe0f]?\s*|[-–—]\s+|\d+[.)]\s+)')
_CLAUSE_END = re.compile(r'[.!?;]+(?=\s|$)')
_NUMBER_GROUP = re.compile(r'(?<!\w)\d{1,3}(?:[ \t\u00a0\u202f]\d{3})+(?!\w)')
_PROMO = re.compile(r'^(?:еще вакансии на сайте|разместить свое резюме|другие вакансии на сайте)\s*\(https?://\S+\)[.!]?$')
_PROTECTED = re.compile(r'https?://\S+|\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+', re.I)
_FIELD = re.compile(r'^[а-яa-z][\w /()\-]{0,40}:\s+\S')
_TITLE_WORDS = re.compile(r'(?<![\w-])(?:ищем|ищет|приглашаем|требуется|нужен|нужна|вакансия|в компанию|в команду)(?![\w-])')
_TITLE_ENDINGS = re.compile(r'\b(специалист|менеджер|разработчик|дизайнер|редактор|маркетолог)а\b')
_TITLE_GUARD = re.compile(r'\d|[@₽$€\ue000]|\b(?:не|без|от|до|или|офис|удаленно|гибрид)\b')


def _normalized(text):
    text = unicodedata.normalize('NFC',text).replace('–','-').replace('—','-')
    return ' '.join(_NUMBER_GROUP.sub(lambda match:''.join(match[0].split()),text).split())


def _body_units(lines):
    sections = []
    title = ''
    units = []
    paragraph = []

    def finish_paragraph():
        if paragraph:
            units.extend(piece.strip() for piece in _CLAUSE_END.split(' '.join(paragraph)) if piece.strip())
            paragraph.clear()

    for line in lines:
        bullet = _LIST_ITEM.match(line)
        field = _FIELD.match(line)
        if not line or bullet or field or line.endswith(':'):
            finish_paragraph()
        if line.endswith(':'):
            sections.append((title,sorted(Counter(units).items())))
            title,units = line,[]
        elif line:
            paragraph.append(line[bullet.end():] if bullet else line)
            if field:
                finish_paragraph()
    finish_paragraph()
    sections.append((title,sorted(Counter(units).items())))
    return sorted(sections)


def publication_fingerprint(text):
    """Compare unordered clauses within their sections, retaining conditions and contacts."""
    readable = vacancy_text(text)
    readable = without_entities(readable,hashtag_tokens(readable),{'hashtag'})

    def hide(match):
        return '\ue000'+hashlib.sha256(match[0].encode()).hexdigest()+'\ue001'

    lines = [line.strip() for line in readable.splitlines()]
    while lines and (not lines[-1] or _PROMO.fullmatch(_LIST_ITEM.sub('',lines[-1].lower().replace('ё','е')))):
        lines.pop()
    lines = [_normalized(_PROTECTED.sub(hide,line)).lower().replace('ё','е') for line in lines]
    lines = [line if any(char.isalnum() for char in line) else '' for line in lines]
    while lines and not lines[0]:
        lines.pop(0)
    if not lines:
        return hashlib.sha256(('repost-v2\0'+text).encode()).hexdigest()
    heading = lines[0]
    # Copy editors freely rearrange recruitment wording in the headline.
    # Keep headlines that contain conditions in their original order.
    if sum(bool(line) for line in lines) >= 3 and not _TITLE_GUARD.search(heading):
        heading = _TITLE_WORDS.sub('',heading)
        heading = _TITLE_ENDINGS.sub(r'\1',heading)
        heading = ' '.join(sorted(re.findall(r'\w+[+#]*',heading)))
    signature = json.dumps([heading,_body_units(lines[1:])],ensure_ascii=False)
    return hashlib.sha256(('repost-v2\0'+signature).encode()).hexdigest()


def register_publication(con, *, publication_id,content_id,url,text,text_sha256,published_at,
                         first_seen_at=None,telegram_key=None,forwarded_from=None,forwarded_at=None):
    existing = con.execute('''UPDATE vacancy_publication_members
        SET publication_id=%s,content_id=%s,published_at=LEAST(published_at,%s),
            first_seen_at=LEAST(first_seen_at,%s),telegram_key=COALESCE(telegram_key,%s),
            forwarded_from=COALESCE(forwarded_from,%s),forwarded_at=LEAST(forwarded_at,%s)
        WHERE url=%s AND text_sha256=%s RETURNING id''',
        (publication_id,content_id,published_at,first_seen_at,telegram_key,forwarded_from,forwarded_at,url,text_sha256)).fetchone()
    if existing:
        return
    fingerprint = publication_fingerprint(text)
    matches = con.execute('''SELECT group_id,bool_or(text_sha256=%s) AS exact,
        bool_or(COALESCE(telegram_key=%s OR forwarded_from=%s OR telegram_key=%s OR forwarded_from=%s,false)) AS linked
        FROM vacancy_publication_members WHERE fingerprint=%s GROUP BY group_id''',
        (text_sha256,forwarded_from,forwarded_from,telegram_key,telegram_key,fingerprint)).fetchall()
    linked = [row for row in matches if row['linked']]
    candidates = linked or matches
    if len(candidates) == 1:
        chosen = candidates[0]
        group_id = chosen['group_id']
        reason = 'forward' if forwarded_from or linked else 'exact' if chosen['exact'] else 'normalized'
    else:
        group_id = con.execute('INSERT INTO vacancy_groups DEFAULT VALUES RETURNING id').fetchone()['id']
        reason = 'ambiguous' if candidates else 'forward' if forwarded_from else 'first'
    con.execute('''INSERT INTO vacancy_publication_members
        (group_id,publication_id,content_id,url,text_sha256,fingerprint,published_at,first_seen_at,telegram_key,forwarded_from,forwarded_at,reason)
        VALUES (%s,%s,%s,%s,%s,%s,%s,COALESCE(%s,now()),%s,%s,%s,%s)''',
        (group_id,publication_id,content_id,url,text_sha256,fingerprint,published_at,first_seen_at,
         telegram_key,forwarded_from,forwarded_at,reason))


def backfill(con):
    rows = con.execute('''WITH versions AS (
        SELECT p.id AS publication_id,p.current_content_id AS content_id,p.last_observed_at AS seen
        FROM publications p
        UNION ALL SELECT publication_id,content_id,observed_at FROM publication_revisions
    )
    SELECT p.id AS publication_id,c.id AS content_id,p.url,c.text,c.text_sha256,p.published_at,min(v.seen) AS first_seen_at
    FROM versions v JOIN publications p ON p.id=v.publication_id JOIN contents c ON c.id=v.content_id
    GROUP BY p.id,c.id ORDER BY p.published_at NULLS LAST,first_seen_at,p.id,c.id''')
    for row in rows:
        register_publication(con,**row)
    con.execute('''INSERT INTO vacancy_selection_members(selection_id,member_id)
        SELECT si.selection_id,m.id FROM selection_items si JOIN LATERAL (
            SELECT id FROM vacancy_publication_members WHERE content_id=si.content_id
             AND (si.source_url IS NULL OR url=si.source_url) ORDER BY id LIMIT 1
        ) m ON true ON CONFLICT DO NOTHING''')


def groups(actor, query, page):
    with connect() as con:
        _owner(con,actor)
        rows = con.execute('''SELECT g.group_id,g.vacancy_date,COALESCE(g.original_url,
            min(m.url) FILTER (WHERE m.telegram_key=g.required_original AND m.forwarded_from IS NULL)) AS original_url,
            count(m.id) AS members,bool_or(m.reason='ambiguous') AS needs_review
            FROM vacancy_group_origins g JOIN vacancy_publication_members m ON m.group_id=g.group_id
            WHERE %s='' OR g.group_id::text=%s OR EXISTS (
              SELECT 1 FROM vacancy_publication_members x WHERE x.group_id=g.group_id
              AND strpos(lower(x.url),lower(%s))>0)
            GROUP BY g.group_id,g.vacancy_date,g.original_url,g.required_original
            ORDER BY needs_review DESC,g.vacancy_date DESC,g.group_id DESC LIMIT 31 OFFSET %s''',
            (query,query,query,30*(page-1))).fetchall()
    return rows[:30],len(rows)>30


def group_detail(actor, group_id):
    _positive_id(group_id)
    with connect() as con:
        _owner(con,actor)
        group = con.execute('SELECT * FROM vacancy_group_origins WHERE group_id=%s',(group_id,)).fetchone()
        if not group:
            return None
        members = con.execute('''SELECT m.*,s.name AS source_name,c.text,
            (m.forwarded_from IS NULL AND (m.url=g.original_url OR m.telegram_key=g.required_original)) IS TRUE AS original,
            (rp.publication_id IS NOT NULL AND
              (p.unavailable_at IS NULL OR p.last_observed_at > p.unavailable_at)) AS available
            FROM vacancy_publication_members m JOIN vacancy_group_origins g ON g.group_id=m.group_id
            LEFT JOIN publications p ON p.id=m.publication_id LEFT JOIN sources s ON s.id=p.source_id
            LEFT JOIN contents c ON c.id=m.content_id
            LEFT JOIN active_result_set a ON a.singleton
            LEFT JOIN result_publications rp ON rp.publication_id=m.publication_id AND rp.content_id=m.content_id
                AND rp.result_set_id=a.result_set_id
            WHERE m.group_id=%s ORDER BY original DESC,m.published_at NULLS LAST,m.first_seen_at,m.id''',
            (group_id,)).fetchall()
    for member in members:
        member['title'] = vacancy_title(member['text']) if member['text'] else None
    group['original_available'] = any(member['original'] and member['available'] for member in members)
    group['original_found'] = any(member['original'] for member in members)
    return group,members


def correct_group(actor, group_id, action, target):
    _positive_id(group_id)
    _positive_id(target)
    with connect() as con:
        _owner(con,actor)
        con.execute('SELECT pg_advisory_xact_lock(%s)', (174925603,))
        if action == 'merge':
            if group_id == target:
                raise ValueError('Укажите другую группу.')
            groups_present = con.execute('SELECT group_id FROM vacancy_group_origins WHERE group_id=ANY(%s)',
                                         ([group_id,target],)).fetchall()
            if len(groups_present) != 2:
                raise ValueError('Одна из групп уже изменилась или отсутствует.')
            con.execute('''UPDATE vacancy_publication_members SET group_id=%s,reason='manual_merge'
                WHERE group_id=%s''', (target,group_id))
            new_group,member_id = target,None
        elif action == 'split':
            members = con.execute('SELECT id FROM vacancy_publication_members WHERE group_id=%s',
                                  (group_id,)).fetchall()
            if len(members) < 2 or not any(row['id'] == target for row in members):
                raise ValueError('Публикация уже отделена или группа изменилась.')
            new_group = con.execute('INSERT INTO vacancy_groups DEFAULT VALUES RETURNING id').fetchone()['id']
            member_id = target
            con.execute("UPDATE vacancy_publication_members SET group_id=%s,reason='manual_split' WHERE id=%s",
                        (new_group,member_id))
        else:
            raise ValueError('Неизвестное действие.')
        con.execute('''INSERT INTO vacancy_group_actions(actor_id,action,old_group_id,new_group_id,member_id)
            VALUES (%s,%s,%s,%s,%s)''', (actor,action,group_id,new_group,member_id))
    return new_group
