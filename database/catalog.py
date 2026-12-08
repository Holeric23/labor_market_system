"""Search vocabulary imported from the specialties and skills research workbook."""
import json
import re
import unicodedata
from pathlib import Path


CATALOG = json.loads(Path(__file__).with_name('vacancy_catalog.json').read_text(encoding='utf-8'))
SPECIALTIES = CATALOG['specialties']
SKILLS = CATALOG['skills']
ROLE_SPECIALTY = {role:key for key,item in SPECIALTIES.items() for role in item['roles']}


def phrase(value):
    value = unicodedata.normalize('NFKC',value).casefold().replace('ё','е')
    return ' '.join(re.findall(r'[\w+#]+',value.replace('_',' ')))


def lookup(kind, query='', specialty=None, limit=10):
    entries = SPECIALTIES if kind == 'occupation' else SKILLS
    counts = CATALOG['skill_counts'].get(specialty,{}) if kind == 'skill' else {}
    text = phrase(query)
    ranked = []
    for key,item in entries.items():
        if not text:
            if query or key not in counts:
                continue
            score = 0
        else:
            title = phrase(item['name'])
            names = {title,*(phrase(alias) for alias in item['queries'])}
            if text == title:
                score = 0
            elif text in names:
                score = 1
            elif any(alias.replace(' ','') == text.replace(' ','') for alias in names):
                score = 2
            elif any(alias.startswith(text) or ' '+text in alias for alias in names):
                score = 3
            else:
                continue
        ranked.append((score,-counts.get(key,item.get('count',0)),item['name'],key))
    ranked.sort()
    if ranked and ranked[0][0] < 3:
        ranked = [row for row in ranked if row[0] < 3]
    return [(key,name) for _,_,name,key in ranked[:limit]]


def materialize(con, kind, choices):
    if not choices:
        return []
    namespace = f'{kind}:catalog'
    keys, names = map(list,zip(*choices))
    con.execute('''INSERT INTO classes(namespace,class_key,name,definition_version)
        SELECT %s,k,n,'workbook' FROM unnest(%s::text[],%s::text[]) AS v(k,n)
        ON CONFLICT(namespace,class_key) DO NOTHING''', (namespace,keys,names))
    ids = {row['class_key']:row['id'] for row in con.execute('''SELECT id,class_key FROM classes
        WHERE namespace=%s AND class_key=ANY(%s)''', (namespace,keys)).fetchall()}
    return [{'id':ids[key],'name':name,'namespace':namespace} for key,name in choices]
