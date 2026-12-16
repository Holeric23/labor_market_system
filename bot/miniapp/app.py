"""Mini App: owner-only administration, with no public vacancy catalogue."""
import json
import secrets
import logging
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import RedirectResponse, Response, JSONResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.concurrency import run_in_threadpool
from starlette.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from bot.miniapp import sessions, parser_auth
from bot.miniapp.telegram_auth import TelegramAdminAuth
from database.repository import Repository
from database import collection, diagnostics, vacancy_duplicates
from database.diagnostics import log_error
from database.client import ClientRepository, DOCUMENT_LABELS

HERE = Path(__file__).parent
COOKIE = 'market_admin_session'
logger = logging.getLogger(__name__)


def create_app(settings):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts))
    app.mount('/static', StaticFiles(directory=HERE/'static'), name='static')
    templates = Jinja2Templates(env=Environment(loader=FileSystemLoader(HERE/'templates'), autoescape=select_autoescape(['html'])))
    repository = Repository()
    client_repository = ClientRepository()
    verifier = TelegramAdminAuth(settings.bot_token, settings.owner_ids) if settings.bot_token and settings.owner_ids else None

    def render(request, name, **context):
        return templates.TemplateResponse(request=request, name=name, context={'session':getattr(request.state,'session',None), **context})

    def denied(request, status_code):
        return templates.TemplateResponse(request=request, name='access_denied.html', context={}, status_code=status_code)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        if exc.status_code in (401,403):
            return denied(request,exc.status_code)
        return await http_exception_handler(request,exc)

    @app.middleware('http')
    async def security(request, call_next):
        path, method = request.url.path, request.method
        request.state.session = None
        if (path, method) != ('/live','GET'):
            request.state.session = await run_in_threadpool(sessions.get, request.cookies.get(COOKIE))
        public = ((path == '/miniapp' and method in ('GET','POST')) or
                  (path in ('/','/health','/live') and method == 'GET') or
                  (path.startswith('/static/') and method in ('GET','HEAD')))
        if public:
            response = await call_next(request)
        else:
            try:
                owner(request)
            except HTTPException as exc:
                response = denied(request,exc.status_code)
            else:
                response = await call_next(request)
        response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self' https://telegram.org; style-src 'self'; img-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors https://web.telegram.org"
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.middleware('http')
    async def login_diagnostics(request, call_next):
        # Match known paths only; never log query strings, forms or cookies.
        paths = {'/parser/telegram', *(f'/parser/telegram/{action}' for action in
                 ('start','qr','resend','code','password','cancel','check','privacy','remove'))}
        is_login = request.url.path in paths
        if is_login:
            logger.info('Parser login panel request: path=%s',request.url.path)
        try:
            response = await call_next(request)
        except Exception as exc:
            log_error(logger,'Admin request failed',exc)
            raise
        if is_login:
            logger.info('Parser login panel response: path=%s status=%s',request.url.path,response.status_code)
        if response.status_code >= 400:
            route = request.scope.get('route')
            logger.warning('Admin request rejected: route=%s status=%s',getattr(route,'path','unmatched'),response.status_code)
        return response

    def owner(request):
        session = request.state.session
        if not session or not session['telegram_id']:
            raise HTTPException(401, 'Откройте панель через Telegram.')
        if session['telegram_id'] not in settings.owner_ids or not session['active'] or session['role'] != 'owner':
            raise HTTPException(403, 'Доступ ограничен.')
        return session

    async def form(request, max_bytes=16384):
        if request.headers.get('content-type','').split(';')[0] != 'application/x-www-form-urlencoded':
            raise HTTPException(415, 'Некорректная форма.')
        body = bytearray()
        async for part in request.stream():
            body.extend(part)
            if len(body) > max_bytes:
                raise HTTPException(413, 'Слишком большая форма.')
        try:
            values = parse_qs(body.decode('utf-8'), keep_blank_values=True, max_num_fields=25, strict_parsing=True)
            if any(len(value) != 1 for value in values.values()):
                raise ValueError()
            return {key:value[0] for key,value in values.items()}
        except (UnicodeError, ValueError):
            raise HTTPException(400, 'Некорректная форма.') from None

    def csrf(request, data):
        session = request.state.session
        origin = request.headers.get('origin')
        supplied = data.get('csrf','')
        if (not session or not secrets.compare_digest(supplied.encode(),session['csrf'].encode()) or
                (origin and origin != 'null' and origin.rstrip('/') != str(request.base_url).rstrip('/'))):
            raise HTTPException(403, 'Проверка безопасности не пройдена.')

    @app.get('/live')
    async def liveness():
        return {'status':'ok'}

    @app.get('/health')
    def health():
        from database.connection import connect
        with connect() as con:
            con.execute('SELECT 1').fetchone()
        return {'status':'ok'}

    @app.get('/miniapp')
    async def miniapp(request: Request):
        token, nonce = await run_in_threadpool(sessions.create_anonymous)
        request.state.session = {'csrf':nonce}
        response = render(request, 'miniapp.html')
        response.set_cookie(COOKIE,token,httponly=True,secure=True,samesite='none',max_age=600,path='/')
        return response

    @app.post('/miniapp')
    async def miniapp_login(request: Request):
        data = await form(request)
        csrf(request,data)
        if request.url.scheme != 'https' or not verifier:
            raise HTTPException(403, 'Для входа требуется настроенный Telegram и HTTPS.')
        try:
            identity, proof, expires = verifier.validate(data.get('init_data',''))
            token = await run_in_threadpool(sessions.login, request.cookies.get(COOKIE), identity, proof, expires)
        except (ValueError, PermissionError):
            raise HTTPException(403, 'Вход через Telegram не подтверждён.') from None
        response = RedirectResponse('/clients',status_code=303)
        response.set_cookie(COOKIE,token,httponly=True,secure=True,samesite='none',max_age=3600,path='/')
        return response

    @app.get('/')
    def home(request: Request):
        return RedirectResponse('/clients' if request.state.session and request.state.session['telegram_id'] else '/miniapp',status_code=303)

    @app.post('/logout')
    async def logout(request: Request):
        owner(request)
        data = await form(request)
        csrf(request,data)
        await run_in_threadpool(sessions.logout,request.cookies.get(COOKIE))
        response = RedirectResponse('/miniapp',status_code=303)
        response.delete_cookie(COOKIE,path='/',secure=True,httponly=True,samesite='none')
        return response

    @app.get('/clients')
    def clients(request: Request):
        session = owner(request)
        return render(request,'clients.html',clients=repository.list_clients(session['telegram_id']))

    @app.get('/clients/{user}')
    def client(request: Request, user: int):
        session = owner(request)
        try:
            item = repository.client(session['telegram_id'],user)
        except ValueError as exc:
            raise HTTPException(400,str(exc)) from None
        if not item:
            raise HTTPException(404,'Клиент не найден.')
        item['active'] = bool(item['access_until'] and item['access_until'] > datetime.now(timezone.utc))
        item['last_access_event'] = next((event for event in item['history'] if event['event_type'] in ('activated','revoked','reverted')),None)
        return render(request,'client.html',client=item)

    @app.post('/clients/{user}/{action}')
    async def client_action(request: Request, user: int, action: str):
        session = owner(request)
        data = await form(request)
        csrf(request,data)
        try:
            actor = session['telegram_id']
            if action == 'activate':
                await run_in_threadpool(repository.activate,actor,user,data.get('grant_id',''))
            elif action == 'cancel':
                await run_in_threadpool(repository.cancel,actor,user,data.get('grant_id',''))
            elif action == 'revoke':
                await run_in_threadpool(repository.revoke,actor,user,int(data.get('revision','')))
            elif action == 'revert':
                await run_in_threadpool(repository.revert,actor,user,data.get('grant_id',''),int(data.get('revision','')))
            else:
                raise HTTPException(404,'Действие не найдено.')
        except (ValueError, PermissionError, OverflowError) as exc:
            raise HTTPException(400,str(exc)) from None
        return RedirectResponse(f'/clients/{user}',status_code=303)

    def parser_login_allowed(request):
        if not settings.miniapp_url:
            return False
        configured = urlsplit(settings.miniapp_url)
        return configured.scheme == 'https' and str(request.base_url).rstrip('/') == f'{configured.scheme}://{configured.netloc}'

    @app.get('/parser/telegram')
    async def telegram_login_page(request: Request):
        session = owner(request)
        result = await run_in_threadpool(parser_auth.request,'status',session['telegram_id'])
        notice = request.query_params.get('notice','')[:300]
        login_allowed = parser_login_allowed(request)
        return render(request,'parser_telegram.html',result=result,notice=notice,login_allowed=login_allowed)

    @app.post('/parser/telegram/{action}')
    async def telegram_login_action(request: Request, action: str):
        session = owner(request)
        if request.url.scheme != 'https':
            raise HTTPException(403,'Для входа в Telegram требуется HTTPS.')
        if action not in ('start','qr','resend','code','password','cancel','check','privacy','remove'):
            raise HTTPException(404,'Действие не найдено.')
        if action != 'cancel' and not parser_login_allowed(request):
            raise HTTPException(403,'Вход доступен только через настроенный собственный HTTPS-адрес.')
        data = await form(request,max_bytes=4096)
        csrf(request,data)
        value = {'phone':data.get('value',''),'private':data.get('private') == '1'} if action == 'start' else data.get('value','')
        if action == 'qr':
            value = data.get('private') == '1'
        if action == 'privacy' and not value:
            value = 'shared'
        result = await run_in_threadpool(parser_auth.request,action,session['telegram_id'],value)
        # The service returns only fixed, non-secret error messages.
        notice = result.get('error','') if not result.get('ok') else ''
        location = '/parser/telegram' + ('?' + urlencode({'notice':notice}) if notice else '')
        return RedirectResponse(location,status_code=303)

    @app.get('/parser/telegram/qr-state')
    async def telegram_qr_state(request: Request):
        session = owner(request)
        if not parser_login_allowed(request):
            raise HTTPException(403)
        result = await run_in_threadpool(parser_auth.request,'status',session['telegram_id'])
        return JSONResponse({'stage':result.get('stage') if result.get('ok') else 'unavailable'})

    @app.get('/parser/telegram/qr-image')
    async def telegram_qr_image(request: Request):
        session = owner(request)
        if not parser_login_allowed(request):
            raise HTTPException(403)
        result = await run_in_threadpool(parser_auth.request,'status',session['telegram_id'])
        if not result.get('ok') or result.get('stage') != 'qr':
            raise HTTPException(409)
        import io
        import qrcode
        from qrcode.image.svg import SvgPathImage
        url = result.get('qr_url','')
        if not url.startswith('tg://login?token=') or len(url)>512:
            raise HTTPException(502)
        output = io.BytesIO()
        qrcode.make(url,image_factory=SvgPathImage,box_size=8,border=4).save(output)
        return Response(output.getvalue(),media_type='image/svg+xml')

    def progress_context(request):
        session = owner(request)
        jobs,_ = collection.list_jobs(session['telegram_id'])
        channels = collection.channel_progress(session['telegram_id'])
        latest = {channel['job_id'] for channel in channels}
        history = {}
        for job in jobs:
            if job['id'] not in latest and job['status'] in ('succeeded','failed','cancelled'):
                history.setdefault(job['source_id'],[]).append(job)
        status,detail = collection.worker_indicator(session['telegram_id'])
        return dict(history=history,worker_status=status,worker_detail=detail,channels=channels)

    @app.get('/sources/progress')
    def sources_progress(request: Request):
        return render(request,'channel_progress.html',**progress_context(request))

    @app.get('/sources')
    def sources(request: Request):
        session = owner(request)
        return render(request,'sources.html',sources=[s for s in repository.list_sources(session['telegram_id']) if s['kind']=='telegram'],
                      archived_sources=[s for s in repository.list_sources(session['telegram_id'],archived=True) if s['kind']=='telegram'],
                      **progress_context(request),retention=collection.retention_settings(session['telegram_id']),
                      schedule=collection.schedule_settings(session['telegram_id']))

    @app.get('/duplicates')
    def duplicates(request: Request, q: str='', page: int=1):
        session = owner(request)
        if not 1 <= page <= 10000 or len(q)>1000:
            raise HTTPException(400,'Некорректный запрос.')
        query = q.strip()
        groups,more = vacancy_duplicates.groups(session['telegram_id'],query,page)
        links = {
            'previous': '/duplicates?'+urlencode({'q':query,'page':page-1}) if page>1 else None,
            'next': '/duplicates?'+urlencode({'q':query,'page':page+1}) if more and page<10000 else None,
        }
        return render(request,'duplicates.html',groups=groups,query=query,links=links)

    @app.get('/duplicates/{group_id}')
    def duplicate_group(request: Request, group_id: int):
        session = owner(request)
        try:
            detail = vacancy_duplicates.group_detail(session['telegram_id'],group_id)
        except ValueError as exc:
            raise HTTPException(400,str(exc)) from None
        if not detail:
            raise HTTPException(404,'Группа не найдена.')
        group,members = detail
        return render(request,'duplicate_group.html',group=group,members=members)

    @app.post('/duplicates/{group_id}')
    async def duplicate_group_action(request: Request, group_id: int):
        session = owner(request)
        data = await form(request)
        csrf(request,data)
        try:
            group = await run_in_threadpool(vacancy_duplicates.correct_group,session['telegram_id'],group_id,
                                            data.get('action',''),int(data.get('target','')))
        except (ValueError,PermissionError,OverflowError) as exc:
            raise HTTPException(400,str(exc)) from None
        return RedirectResponse(f'/duplicates/{group}',status_code=303)

    @app.get('/diagnostics')
    def diagnostic_journal(request: Request, component: str = '', level: str = '', download: bool = False):
        owner(request)
        if ((component and component not in diagnostics.COMPONENTS) or
                (level and level not in diagnostics.LEVELS)):
            raise HTTPException(400,'Неизвестный фильтр журнала.')
        events = diagnostics.recent(component,level)
        if download:
            body = ''.join(json.dumps(event,ensure_ascii=False)+'\n' for event in events)
            return Response(body,media_type='application/x-ndjson',headers={
                'Content-Disposition':'attachment; filename="diagnostics.jsonl"',
            })
        return render(request,'diagnostics.html',events=events,component=component,level=level,
                      components=diagnostics.COMPONENTS,levels=diagnostics.LEVELS,limit=diagnostics.DISPLAY_LIMIT,
                      download='/diagnostics?'+urlencode({'component':component,'level':level,'download':1}))

    def source_fields(data):
        keys = ('batch_size','max_items','overlap_days','overlap_limit','timeout_ms','delay_seconds')
        parameters = {key:int(data[key]) for key in keys if data.get(key,'').strip()}
        return (data.get('kind',''),data.get('name',''),data.get('address',''),
                int(data.get('interval_seconds','')),data.get('enabled') == '1',
                data.get('schedule_enabled') == '1',parameters)

    @app.post('/sources')
    async def source_save(request: Request):
        session = owner(request)
        data = await form(request)
        csrf(request,data)
        try:
            await run_in_threadpool(repository.create_source,session['telegram_id'],*source_fields(data))
        except (ValueError, PermissionError, OverflowError) as exc:
            raise HTTPException(400,str(exc)) from None
        return RedirectResponse('/sources',status_code=303)

    @app.post('/sources/{source_id}/edit')
    async def source_edit(request: Request, source_id: int):
        session = owner(request)
        data = await form(request)
        csrf(request,data)
        try:
            await run_in_threadpool(repository.edit_source,session['telegram_id'],source_id,
                                    int(data.get('revision','')),*source_fields(data))
        except (ValueError, PermissionError, OverflowError) as exc:
            raise HTTPException(400,str(exc)) from None
        return RedirectResponse('/sources',status_code=303)

    @app.post('/sources/{source_id}/collect')
    async def source_collect(request: Request, source_id: int):
        session = owner(request)
        data = await form(request)
        csrf(request,data)
        try:
            await run_in_threadpool(collection.enqueue,session['telegram_id'],source_id)
        except (ValueError, PermissionError, OverflowError) as exc:
            raise HTTPException(400,str(exc)) from None
        return RedirectResponse('/sources',status_code=303)

    @app.post('/collection/schedule')
    async def collection_schedule(request: Request):
        session = owner(request)
        data = await form(request)
        csrf(request,data)
        try:
            await run_in_threadpool(collection.save_schedule,session['telegram_id'],
                                    data.get('enabled') == '1',int(data.get('minutes','')))
        except ValueError as exc:
            raise HTTPException(400,str(exc)) from None
        return RedirectResponse('/sources',status_code=303)

    @app.post('/collection/all')
    async def collection_all(request: Request):
        session = owner(request)
        data = await form(request)
        csrf(request,data)
        try:
            await run_in_threadpool(collection.enqueue_all,session['telegram_id'])
        except (ValueError, PermissionError, OverflowError) as exc:
            raise HTTPException(400,str(exc)) from None
        return RedirectResponse('/sources',status_code=303)

    @app.post('/collection/{job_id}/cancel')
    async def collection_cancel(request: Request, job_id: str):
        session = owner(request)
        data = await form(request)
        csrf(request,data)
        try:
            await run_in_threadpool(collection.cancel,session['telegram_id'],job_id)
        except (ValueError, PermissionError, OverflowError) as exc:
            raise HTTPException(400,str(exc)) from None
        return RedirectResponse('/sources',status_code=303)

    @app.post('/retention')
    async def retention_save(request: Request):
        session = owner(request)
        data = await form(request)
        csrf(request,data)
        try:
            await run_in_threadpool(collection.save_retention,session['telegram_id'],
                                    True,int(data.get('days','')),int(data.get('revision','')))
        except (ValueError, PermissionError, OverflowError) as exc:
            raise HTTPException(400,str(exc)) from None
        return RedirectResponse('/sources',status_code=303)

    @app.post('/sources/{source_id}/{action}')
    async def source_state(request: Request, source_id: int, action: str):
        session = owner(request)
        data = await form(request)
        csrf(request,data)
        if action not in ('delete','restore'):
            raise HTTPException(404,'Действие не найдено.')
        try:
            operation = repository.archive_source if action == 'delete' else repository.restore_source
            await run_in_threadpool(operation,session['telegram_id'],source_id,int(data.get('revision','')))
        except (ValueError, PermissionError, OverflowError) as exc:
            raise HTTPException(400,str(exc)) from None
        return RedirectResponse('/sources',status_code=303)

    @app.get('/settings')
    def settings_page(request: Request):
        owner(request)
        return render(request,'settings.html',settings=repository.public_settings())

    @app.post('/settings')
    async def settings_save(request: Request):
        session = owner(request)
        data = await form(request)
        csrf(request,data)
        try:
            await run_in_threadpool(repository.save_settings,session['telegram_id'],data.get('manager_url',''),int(data.get('default_access_days','')),int(data.get('revision','')))
        except (ValueError, PermissionError, OverflowError) as exc:
            raise HTTPException(400,str(exc)) from None
        return RedirectResponse('/settings',status_code=303)

    @app.post('/settings/bot')
    async def bot_availability_save(request: Request):
        session = owner(request)
        data = await form(request)
        csrf(request,data)
        try:
            action = data.get('action')
            if action not in ('enable','disable'):
                raise ValueError('Неизвестное действие.')
            await run_in_threadpool(repository.set_bot_available,session['telegram_id'],action == 'enable',int(data.get('revision','')))
        except (ValueError, PermissionError, OverflowError) as exc:
            raise HTTPException(400,str(exc)) from None
        return RedirectResponse('/settings',status_code=303)

    @app.get('/product')
    def product_page(request: Request):
        session = owner(request)
        return render(request,'product.html',settings=client_repository.settings(),
                      documents=client_repository.documents(session['telegram_id']),labels=DOCUMENT_LABELS)

    @app.get('/team')
    def team_page(request: Request):
        session = owner(request)
        return render(request,'team.html',managers=repository.managers(session['telegram_id']))

    @app.post('/team')
    async def team_save(request: Request):
        session = owner(request)
        data = await form(request)
        csrf(request,data)
        try:
            if data.get('action') not in ('enable','disable'):
                raise ValueError('Неизвестное действие.')
            await run_in_threadpool(repository.set_manager,session['telegram_id'],int(data.get('telegram_id','')),data['action'] == 'enable')
        except (ValueError,PermissionError,OverflowError) as exc:
            raise HTTPException(400,str(exc)) from None
        return RedirectResponse('/team',status_code=303)

    @app.post('/product')
    async def product_save(request: Request):
        session = owner(request)
        data = await form(request)
        csrf(request,data)
        try:
            await run_in_threadpool(client_repository.save_product_settings,session['telegram_id'],
                int(data.get('selection_limit','')),data.get('pricing_text',''))
        except (ValueError, PermissionError, OverflowError) as exc:
            raise HTTPException(400,str(exc)) from None
        return RedirectResponse('/product',status_code=303)

    @app.post('/product/documents')
    async def publish_document(request: Request):
        session = owner(request)
        data = await form(request, max_bytes=2000000)
        csrf(request,data)
        try:
            await run_in_threadpool(client_repository.publish_document,session['telegram_id'],
                data.get('kind',''),data.get('version',''),data.get('url',''),data.get('body',''))
        except (ValueError, PermissionError) as exc:
            raise HTTPException(400,str(exc)) from None
        return RedirectResponse('/product',status_code=303)

    return app
