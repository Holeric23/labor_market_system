"""Store a parser batch and its inference results in one PostgreSQL transaction."""
import hashlib
import json
import math
import time
import uuid
from datetime import timezone
from psycopg.types.json import Jsonb
from database.connection import connect
from database.vacancy_duplicates import register_publication
from database.vacancy_text import visible_title


def stage_batch(con, source, run_id, batch, job_id=None):
    """Save raw posts without changing the active search results or source cursor."""
    with con.transaction():
        if job_id is not None:
            job = con.execute('SELECT cancel_requested FROM collection_jobs WHERE id=%s',(job_id,)).fetchone()
            if job and job['cancel_requested']:
                raise ValueError('Сбор отменён')
        current = con.execute('SELECT enabled,deleted_at,revision FROM sources WHERE id=%s FOR UPDATE', (source['id'],)).fetchone()
        if not current or not current['enabled'] or current['deleted_at'] is not None or current['revision'] != source['revision']:
            raise ValueError('Настройки источника изменились во время запуска')
        # A URL can occur twice in a batch. Preserve the last observation.
        posts = {post.url:post for post in batch.publications}
        values = []
        for publication in posts.values():
            if not visible_title(publication.text or ''):
                continue
            published_at = publication.published_at
            if published_at and (published_at.tzinfo is None or published_at.utcoffset() is None):
                published_at = None
            forwarded_at = getattr(publication,'forwarded_at',None)
            if forwarded_at is not None and forwarded_at.utcoffset() is None:
                forwarded_at = None
            values.append((publication.url,publication.text,published_at,getattr(publication,'telegram_key',None),
                           getattr(publication,'forwarded_from',None),forwarded_at))
        added = 0
        if values:
            columns = list(map(list,zip(*values)))
            added = con.execute('''INSERT INTO collection_staged_publications
              (run_id,url,text,published_at,telegram_key,forwarded_from,forwarded_at)
              SELECT %s,u,t,d,k,o,od FROM unnest(%s::text[],%s::text[],%s::timestamptz[],%s::text[],%s::text[],%s::timestamptz[])
              AS page(u,t,d,k,o,od) ON CONFLICT(run_id,url) DO NOTHING''', (run_id,*columns)).rowcount
            if added < len(values):
                con.execute('''UPDATE collection_staged_publications p
                  SET text=t,published_at=d,telegram_key=k,forwarded_from=o,forwarded_at=od
                  FROM unnest(%s::text[],%s::text[],%s::timestamptz[],%s::text[],%s::text[],%s::timestamptz[])
                  AS page(u,t,d,k,o,od)
                  WHERE p.run_id=%s AND p.url=u
                    AND (p.text,p.published_at,p.telegram_key,p.forwarded_from,p.forwarded_at) IS DISTINCT FROM (t,d,k,o,od)''',
                    (*columns,run_id))
        if job_id is not None:
            con.execute("""UPDATE collection_jobs SET phase='download',downloaded=downloaded+%s,
              progress_at=clock_timestamp() WHERE id=%s""", (added,job_id))
    return added


def staged_batch(run_id, cursor):
    from types import SimpleNamespace
    with connect() as con:
        rows = con.execute('''SELECT url,text,published_at,telegram_key,forwarded_from,forwarded_at
            FROM collection_staged_publications WHERE run_id=%s ORDER BY url''', (run_id,)).fetchall()
    return SimpleNamespace(publications=[SimpleNamespace(**row) for row in rows],cursor=cursor)


def discard_staged(run_id):
    with connect() as con:
        con.execute('DELETE FROM collection_staged_publications WHERE run_id=%s', (run_id,))


def _number(value):
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _class(con, namespace, key, name, version):
    row = con.execute('''INSERT INTO classes(namespace,class_key,name,definition_version)
      VALUES (%s,%s,%s,%s) ON CONFLICT(namespace,class_key) DO NOTHING RETURNING *''',
                      (namespace,str(key),str(name),str(version))).fetchone()
    if not row:
        row = con.execute('SELECT * FROM classes WHERE namespace=%s AND class_key=%s', (namespace,str(key))).fetchone()
        if row['name'] != str(name) or row['definition_version'] != str(version):
            raise ValueError('Конфликт определения класса')
    return row['id']


def _insert_result(con, result_set, content_id, result, inference):
    if result['label'] not in (None, 'vacancy', 'resume'):
        raise ValueError('Модель вернула неизвестный тип публикации')
    evidence = {key:value for key,value in result.items() if key != 'text'}
    # A round trip rejects unsupported values and NaN instead of inventing data.
    evidence = json.loads(json.dumps(evidence,ensure_ascii=False,allow_nan=False))
    con.execute('''INSERT INTO document_results(result_set_id,content_id,post_type,salary_from,salary_to,
      currency,salary_period,tax_mode,work_format,schedule,employment_type,evidence)
      VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
      (result_set,content_id,result['label'],_number(result.get('salary_from')),_number(result.get('salary_to')),
       result.get('currency'),result.get('salary_period'),result.get('tax_mode'),result.get('work_format'),result.get('schedule'),
       result.get('employment_type'),Jsonb(evidence)))
    skill_entries = inference.pipeline.extractor.skills
    for role in ('required','preferred','possessed','task','learning','negated','not_required','mentioned'):
        for key in result.get(role+'_skills',[]):
            entry = skill_entries[key]
            class_id = _class(con,'skill:'+result['skill_lexicon_sha256'],key,entry['name'],result['skill_lexicon_version'])
            con.execute('INSERT INTO document_classes(result_set_id,content_id,class_id,role) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING', (result_set,content_id,class_id,role))
    _insert_occupations(con,result_set,content_id,result,inference)


def _insert_occupations(con, result_set, content_id, result, inference):
    entries = inference.pipeline.occupations.entries
    for key in result.get('occupation_ids',[]):
        entry = entries[key]
        class_id = _class(con,'occupation:'+result['occupation_lexicon_sha256'],key,entry['name'],result['occupation_lexicon_version'])
        con.execute("INSERT INTO document_classes(result_set_id,content_id,class_id,role) VALUES (%s,%s,%s,'none') ON CONFLICT DO NOTHING", (result_set,content_id,class_id))


def _refresh_occupations(con, old, result_set, inference):
    rows = con.execute('''SELECT r.content_id,r.post_type,c.text FROM document_results r
        JOIN contents c ON c.id=r.content_id WHERE r.result_set_id=%s''', (old,))
    for row in rows:
        evidence = inference.occupations_only(row['text'],row['post_type'])
        con.execute('UPDATE document_results SET evidence=evidence || %s WHERE result_set_id=%s AND content_id=%s',
                    (Jsonb(evidence),result_set,row['content_id']))
        _insert_occupations(con,result_set,row['content_id'],evidence,inference)


def _reclassify(con, old, result_set, inference):
    rows = con.execute('''SELECT r.content_id,c.text FROM document_results r
        JOIN contents c ON c.id=r.content_id WHERE r.result_set_id=%s''', (old,))
    for row in rows:
        _insert_result(con,result_set,row['content_id'],inference.analyze(row['text']),inference)


def _complete_job(con, source, run_id, job_id, created):
    if job_id is None:
        return
    job = con.execute("SELECT status,cancel_requested FROM collection_jobs WHERE id=%s FOR UPDATE", (job_id,)).fetchone()
    if not job or job['status'] != 'running' or job['cancel_requested']:
        raise ValueError('Сбор отменён')
    con.execute("UPDATE parser_runs SET state='succeeded',finished_at=now(),inserted_count=%s WHERE id=%s", (created,run_id))
    con.execute("UPDATE sources SET last_success_at=now(),next_run_at=now()+(interval_seconds * interval '1 second') WHERE id=%s AND revision=%s", (source['id'],source['revision']))
    con.execute("UPDATE collection_jobs SET status='succeeded',finished_at=now(),error=NULL WHERE id=%s", (job_id,))


def report_processing(job_id, processed):
    with connect() as progress:
        job = progress.execute("""UPDATE collection_jobs SET phase='processing',processed=%s,
          progress_at=clock_timestamp() WHERE id=%s RETURNING cancel_requested""", (processed,job_id)).fetchone()
        if job and job['cancel_requested']:
            raise ValueError('Сбор отменён')


def store_batch(source, run_id, batch, inference, job_id=None):
    """Retain old ready sets and commit source cursor only with its data."""
    if job_id is not None:
        report_processing(job_id,0)
    last_progress = time.monotonic()
    with connect() as con:
        con.execute('SELECT pg_advisory_xact_lock(%s)', (174925603,))
        current = con.execute('SELECT * FROM sources WHERE id=%s FOR UPDATE', (source['id'],)).fetchone()
        if not current or not current['enabled'] or current['deleted_at'] is not None or current['revision'] != source['revision']:
            raise ValueError('Настройки источника изменились во время запуска')
        active = con.execute('''SELECT r.* FROM active_result_set a JOIN result_sets r ON r.id=a.result_set_id WHERE a.singleton=true FOR UPDATE OF a''').fetchone()
        changed_model = bool(active and active['model_version'] != inference.version)
        if not batch.publications and not (changed_model and hasattr(inference,'base_manifest')):
            con.execute('UPDATE sources SET cursor=%s WHERE id=%s', (Jsonb(batch.cursor['source']),source['id']))
            _complete_job(con,source,run_id,job_id,0)
            return 0
        reclassify = False
        if changed_model:
            previous = con.execute('SELECT manifest FROM model_versions WHERE id=%s', (active['model_version'],)).fetchone()['manifest']
            previous_base = previous.get('base',previous)
            base = getattr(inference,'base_manifest',None)
            if base is None or previous_base != base:
                permits = getattr(inference,'permits_reclassification',None)
                if permits is None or not permits(previous_base):
                    raise ValueError('Смена модели требует отдельной полной обработки')
                reclassify = True
        existing_model = con.execute('SELECT manifest FROM model_versions WHERE id=%s', (inference.version,)).fetchone()
        if existing_model and existing_model['manifest'] != inference.manifest:
            raise ValueError('Для этого ID модели найден другой комплект артефактов')
        if not existing_model:
            con.execute('INSERT INTO model_versions(id,manifest) VALUES (%s,%s)', (inference.version,Jsonb(inference.manifest)))
        result_set = uuid.uuid4()
        con.execute("INSERT INTO result_sets(id,model_version,state,provenance) VALUES (%s,%s,'building',%s)", (result_set,inference.version,Jsonb({'parser_run':str(run_id)})))
        if active:
            old = active['id']
            if reclassify:
                _reclassify(con,old,result_set,inference)
            else:
                con.execute('''INSERT INTO document_results SELECT %s,content_id,post_type,salary_from,salary_to,currency,salary_period,tax_mode,work_format,schedule,employment_type,evidence FROM document_results WHERE result_set_id=%s''', (result_set,old))
                con.execute('''INSERT INTO document_classes SELECT %s,content_id,class_id,role,score
                    FROM document_classes WHERE result_set_id=%s AND (NOT %s OR role<>'none')''',
                    (result_set,old,changed_model))
                if changed_model:
                    _refresh_occupations(con,old,result_set,inference)
            con.execute('''INSERT INTO result_publications SELECT %s,publication_id,content_id,published_at FROM result_publications WHERE result_set_id=%s''', (result_set,old))
        created = 0
        for processed, publication in enumerate(batch.publications):
            if job_id is not None and time.monotonic()-last_progress >= 10:
                report_processing(job_id,processed)
                last_progress = time.monotonic()
            text = publication.text
            digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
            row = con.execute('INSERT INTO contents(text_sha256,text) VALUES (%s,%s) ON CONFLICT(text_sha256) DO NOTHING RETURNING id', (digest,text)).fetchone()
            if row:
                created += 1
            else:
                row = con.execute('SELECT id,text FROM contents WHERE text_sha256=%s', (digest,)).fetchone()
                if row['text'] != text:
                    raise ValueError('Конфликт хеша исходного текста')
            content_id = row['id']
            if not con.execute('SELECT 1 FROM document_results WHERE result_set_id=%s AND content_id=%s', (result_set,content_id)).fetchone():
                _insert_result(con,result_set,content_id,inference.analyze(text),inference)
            published_at = publication.published_at
            if published_at and published_at.tzinfo is None:
                published_at = None
            elif published_at:
                published_at = published_at.astimezone(timezone.utc)
            prior = con.execute('SELECT * FROM publications WHERE source_id=%s AND external_key=%s FOR UPDATE', (source['id'],publication.url)).fetchone()
            if prior:
                publication_id = prior['id']
                changed = prior['current_content_id'] != content_id or prior['published_at'] != published_at
                con.execute('UPDATE publications SET current_content_id=%s,published_at=%s,last_observed_at=now() WHERE id=%s', (content_id,published_at,publication_id))
                revision = con.execute('SELECT COALESCE(MAX(revision),0)+1 AS next FROM publication_revisions WHERE publication_id=%s', (publication_id,)).fetchone()['next']
            else:
                publication_id = con.execute('''INSERT INTO publications(source_id,external_key,url,current_content_id,published_at)
                  VALUES (%s,%s,%s,%s,%s) RETURNING id''', (source['id'],publication.url,publication.url,content_id,published_at)).fetchone()['id']
                revision, changed = 1, True
            if changed:
                con.execute('INSERT INTO publication_revisions(publication_id,revision,content_id,parser_run_id) VALUES (%s,%s,%s,%s)', (publication_id,revision,content_id,run_id))
            register_publication(con,publication_id=publication_id,content_id=content_id,url=publication.url,
                                 text=text,text_sha256=digest,published_at=published_at,
                                 telegram_key=getattr(publication,'telegram_key',None),
                                 forwarded_from=getattr(publication,'forwarded_from',None),
                                 forwarded_at=getattr(publication,'forwarded_at',None))
            con.execute('''INSERT INTO result_publications(result_set_id,publication_id,content_id,published_at) VALUES (%s,%s,%s,%s)
              ON CONFLICT(result_set_id,publication_id) DO UPDATE SET content_id=excluded.content_id,published_at=excluded.published_at''',
                        (result_set,publication_id,content_id,published_at))
        con.execute("UPDATE result_sets SET state='ready',ready_at=now() WHERE id=%s", (result_set,))
        con.execute('''INSERT INTO active_result_set(singleton,result_set_id) VALUES (true,%s)
          ON CONFLICT(singleton) DO UPDATE SET result_set_id=excluded.result_set_id''', (result_set,))
        con.execute('INSERT INTO result_set_switches(previous_id,result_set_id,actor) VALUES (%s,%s,%s)', (active['id'] if active else None,result_set,'parser:'+str(run_id)))
        con.execute('UPDATE sources SET cursor=%s WHERE id=%s', (Jsonb(batch.cursor['source']),source['id']))
        _complete_job(con,source,run_id,job_id,created)
        return created
