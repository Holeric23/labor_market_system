"""Execute collection jobs in the parser container, without sending bot messages."""
import argparse
import asyncio
import logging
import os
from pathlib import Path
import sys
import threading
import time
import uuid
from psycopg.types.json import Jsonb
from database.connection import connect
from database.migrate import migrate
from database import collection
from database.diagnostics import configure, log_error

logger = logging.getLogger(__name__)
from parsers.adapters import batches
from parsers.telegram_auth import SESSION_LOSS_ERRORS
from parsers.storage import store_batch, stage_batch, staged_batch, discard_staged


async def run_source(source, mode, inference, job_id=None):
    run_id = uuid.uuid4()
    with connect() as con:
        current = con.execute('SELECT enabled,deleted_at,revision FROM sources WHERE id=%s FOR UPDATE', (source['id'],)).fetchone()
        if not current or not current['enabled'] or current['deleted_at'] is not None or current['revision'] != source['revision']:
            logging.warning('Источник изменён или удалён до начала сбора')
            return False
        freshness = con.execute("""SELECT retention_days,
          now()-(retention_days * interval '1 day') AS cutoff FROM app_settings WHERE singleton=true""").fetchone()
        source = dict(source)
        source['freshness_cutoff'] = freshness['cutoff'].isoformat()
        configuration = {key:source[key] for key in ('kind','name','address','parameters','revision')}
        configuration.update(mode=mode,freshness_days=freshness['retention_days'],freshness_cutoff=source['freshness_cutoff'])
        con.execute("INSERT INTO parser_runs(id,source_id,state,configuration) VALUES (%s,%s,'running',%s)", (run_id,source['id'],Jsonb(configuration)))
        if job_id is not None:
            con.execute("UPDATE collection_jobs SET parser_run_id=%s WHERE id=%s AND status='running'", (run_id,job_id))
    total = 0
    cursor = {'source':dict(source['cursor'])}
    try:
        if collection.is_cancelled(job_id):
            raise ValueError('Сбор отменён')
        started = time.monotonic()
        stage_seconds = 0.0
        posts = 0
        with connect() as staging:
            staging.autocommit = True
            confirm_session = job_id is not None and source['kind']=='telegram'
            async for batch in batches(source,mode):
                if confirm_session:
                    collection.heartbeat('connected')
                    confirm_session = False
                page_ready = time.monotonic()
                posts += stage_batch(staging,source,run_id,batch,job_id)
                stage_seconds += time.monotonic() - page_ready
                cursor = batch.cursor
        logger.info('Download complete: source=%s posts=%s elapsed_seconds=%.2f staging_seconds=%.2f',
                    source['id'],posts,time.monotonic()-started,stage_seconds)
        if collection.is_cancelled(job_id):
            raise ValueError('Сбор отменён')
        total = store_batch(source,run_id,staged_batch(run_id,cursor),inference,job_id)
        if job_id is None:
            with connect() as con:
                con.execute("UPDATE parser_runs SET state='succeeded',finished_at=now(),inserted_count=%s WHERE id=%s", (total,run_id))
                con.execute("UPDATE sources SET last_success_at=now(),next_run_at=now()+(interval_seconds * interval '1 second') WHERE id=%s AND revision=%s", (source['id'],source['revision']))
        try:
            collection.cleanup()
        except Exception as exc:
            log_error(logger,'Automatic retention failed',exc)
            try:
                collection.retention_failed(type(exc).__name__)
            except Exception as exc:
                log_error(logger,'Could not record retention failure',exc)
        return True
    except Exception as exc:
        safe_errors = {'Не настроены TELEGRAM_API_ID и TELEGRAM_API_HASH',
                       'Не создана отдельная Telegram-сессия парсера',
                       'Telegram-сессия парсера не авторизована',
                       'Run history collection once before regular Telegram collection',
                       'Настройки источника изменились во время запуска', 'Сбор отменён',
                       'Telegram повторил страницу истории канала'}
        explanations = {
            'AuthKeyUnregisteredError':'Сессия Telegram больше не действует. Подключите аккаунт заново.',
            'SessionRevokedError':'Сессия Telegram отозвана. Подключите аккаунт заново.',
            'SessionPasswordNeededError':'Для аккаунта требуется дополнительный пароль. Повторите вход в панели.',
            'ChannelPrivateError':'Нет доступа к этому Telegram-каналу с подключённого аккаунта.',
            'UsernameNotOccupiedError':'Telegram-канал не найден. Проверьте адрес источника.',
            'FloodWaitError':'Telegram временно ограничил запросы. Попробуйте позже.',
            'TimeoutError':'Telegram не ответил вовремя. Проверьте соединение.',
            'SessionBusyError':'Аккаунт Telegram сейчас занят другим действием. Попробуйте позже.',
        }
        error = str(exc) if isinstance(exc,ValueError) and str(exc) in safe_errors else explanations.get(type(exc).__name__,type(exc).__name__)
        if job_id is not None and source['kind']=='telegram' and (
                type(exc).__name__ in SESSION_LOSS_ERRORS or error in
                ('Не создана отдельная Telegram-сессия парсера','Telegram-сессия парсера не авторизована')):
            collection.heartbeat('disconnected')
        log_error(logger,'Parser collection failed',exc,source_id=source['id'],job_id=str(job_id or ''))
        logging.error('Parser failed: %s',error)
        with connect() as con:
            con.execute("UPDATE parser_runs SET state='failed',finished_at=now(),inserted_count=%s,error=%s WHERE id=%s", (total,error,run_id))
            con.execute("UPDATE sources SET next_run_at=now()+(interval_seconds * interval '1 second') WHERE id=%s AND revision=%s", (source['id'],source['revision']))
        return False
    finally:
        try:
            discard_staged(run_id)
        except Exception as exc:
            log_error(logger,'Could not remove staged collection data',exc)


def _job_error(job_id):
    with connect() as con:
        row = con.execute('''SELECT r.error FROM collection_jobs j LEFT JOIN parser_runs r ON r.id=j.parser_run_id
          WHERE j.id=%s''', (job_id,)).fetchone()
        return row['error'] if row and row['error'] else 'Источник изменён или сбор не выполнен'


def _pulse(stop, path):
    while not stop.is_set():
        try:
            collection.heartbeat()
            if path is not None:
                path.write_text(str(time.monotonic()),encoding='ascii')
        except Exception as exc:
            log_error(logger,'Could not update worker status',exc)
        stop.wait(15)


def worker():
    with connect() as lock:
        acquired = lock.execute('SELECT pg_try_advisory_lock(%s) AS locked', (174925602,)).fetchone()['locked']
        lock.commit()
        if not acquired:
            logging.error('Another parser executor is already running')
            return 1
        stop = threading.Event()
        pulse_path = os.environ.get('PARSER_PULSE_FILE')
        pulse = threading.Thread(target=_pulse,args=(stop,Path(pulse_path) if pulse_path else None),daemon=True)
        login_server = None
        try:
            from parsers.telegram_auth_service import start_login_server
            login_server = start_login_server()
            collection.recover_interrupted()
            collection.heartbeat('checking')
            collection.set_worker_error(None)
            pulse.start()
            next_probe = 0
            previous_session = None
            needs_recovery = False
            while True:
                # A lost lock connection must stop this executor instead of
                # continuing without the single-executor guarantee.
                lock.execute('SELECT 1')
                lock.commit()
                try:
                    if needs_recovery:
                        collection.recover_interrupted()
                    collection.enqueue_due()
                    job = collection.claim_job()
                    if needs_recovery:
                        collection.set_worker_error(None)
                        needs_recovery = False
                    if not job:
                        workflow = login_server.workflow
                        try:
                            session_identity = workflow.session_file.stat().st_ino
                        except FileNotFoundError:
                            session_identity = None
                        if session_identity != previous_session or time.monotonic() >= next_probe:
                            state = asyncio.run(workflow.probe_session())
                            collection.heartbeat(state)
                            previous_session = session_identity
                            next_probe = time.monotonic() + (5 if state=='checking' else 60)
                        time.sleep(5)
                        continue
                    if job.get('skipped'):
                        continue
                    next_probe = 0
                    try:
                        from parsers.inference import Inference
                        inference = Inference()
                        try:
                            ok = asyncio.run(run_source(job['source'],job['mode'],inference,job['id']))
                        finally:
                            del inference
                        collection.finish_job(job['id'],ok,None if ok else _job_error(job['id']))
                    except Exception as exc:
                        log_error(logger,'Collection job failed',exc,source_id=job['source']['id'],job_id=str(job['id']))
                        collection.finish_job(job['id'],False,type(exc).__name__)
                except Exception as exc:
                    needs_recovery = True
                    log_error(logger,'Collection worker failed; retrying',exc)
                    try:
                        collection.set_worker_error(type(exc).__name__)
                    except Exception as report_error:
                        log_error(logger,'Could not report worker error',report_error)
                    time.sleep(5)
        finally:
            stop.set()
            if login_server:
                login_server.close()
            lock.execute('SELECT pg_advisory_unlock(%s)', (174925602,))
            lock.commit()


def main(argv=None):
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    configure('parser')
    # Keep third-party transport details out of the application diagnostics.
    logging.getLogger('telethon').setLevel(logging.WARNING)
    logging.info('Parser process starting')
    parser = argparse.ArgumentParser(description='Run supported parsers')
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--due',action='store_true')
    group.add_argument('--source',type=int)
    group.add_argument('--worker',action='store_true')
    parser.add_argument('--mode',choices=('new','history'),default='new')
    args = parser.parse_args(argv)
    if (args.due or args.worker) and args.mode != 'new':
        parser.error('History collection requires an explicit source')
    migrate()
    if args.worker:
        return worker()
    with connect() as lock:
        acquired = lock.execute('SELECT pg_try_advisory_lock(%s) AS locked', (174925602,)).fetchone()['locked']
        lock.commit()
        if not acquired:
            logging.error('Another parser executor is already running')
            return 1
        try:
            collection.recover_interrupted()
            with connect() as con:
                if args.due:
                    sources = collection.due_sources(con)
                else:
                    sources = con.execute('SELECT * FROM sources WHERE enabled AND deleted_at IS NULL AND id=%s', (args.source,)).fetchall()
                    if not sources:
                        raise ValueError('Источник не найден или выключен')
            if not sources:
                return 0
            from parsers.inference import Inference
            inference = Inference()
            results = [asyncio.run(run_source(source,args.mode,inference)) for source in sources]
            return 0 if all(results) else 1
        finally:
            lock.execute('SELECT pg_advisory_unlock(%s)', (174925602,))
            lock.commit()


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        log_error(logger,'Parser process stopped',exc)
        sys.exit(1)
