"""Internal parser login endpoint; only the bot container knows the shared proof."""
import asyncio
import hmac
import json
import logging
import os
import threading
from concurrent.futures import TimeoutError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from parsers.telegram_auth import TelegramLogin, LoginError


from database.diagnostics import log_error, log_event
from database.parser_auth import shared_proof

logger = logging.getLogger(__name__)


class LoginServer:
    def __init__(self, workflow, proof, address=('0.0.0.0',8091)):
        self.workflow, self.proof = workflow, proof
        self.loop = asyncio.new_event_loop()
        self.loop_thread = threading.Thread(target=self.loop.run_forever,daemon=True,name='telegram-login-loop')
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass  # Request bodies and credentials must never enter logs.

            def reply(self, status, result):
                body = json.dumps(result,ensure_ascii=False).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type','application/json; charset=utf-8')
                self.send_header('Cache-Control','no-store')
                self.send_header('Content-Length',str(len(body)))
                self.end_headers()
                try: self.wfile.write(body)
                except (BrokenPipeError,ConnectionResetError) as exc:
                    logger.warning('Login response connection lost: %s',type(exc).__name__)

            def do_GET(self):
                if self.path != '/health' or self.client_address[0] != '127.0.0.1':
                    return self.reply(404,{'ok':False})
                ready = threading.Event()
                outer.loop.call_soon_threadsafe(ready.set)
                ok = ready.wait(1)
                self.reply(200 if ok else 503,{'ok':ok})

            def do_POST(self):
                if self.path != '/internal/parser-login':
                    return self.reply(404,{'ok':False})
                supplied = self.headers.get('X-Parser-Auth','')
                if len(supplied) != 64 or not supplied.isascii() or not hmac.compare_digest(supplied,outer.proof):
                    logger.warning('Parser login rejected: invalid service proof')
                    return self.reply(403,{'ok':False})
                try:
                    size = int(self.headers.get('Content-Length','0'))
                    if not 1 <= size <= 4096: raise ValueError()
                    value = json.loads(self.rfile.read(size).decode('utf-8'))
                    if not isinstance(value,dict) or set(value)-{'action','actor','value'}: raise ValueError()
                    action,actor = value.get('action'),value.get('actor')
                    if action not in ('status','start','qr','resend','code','password','cancel','check','privacy','remove'): raise ValueError()
                    if type(actor) is not int or not 0 < actor < 2**63: raise ValueError()
                    method = getattr(outer.workflow,action)
                    payload = value.get('value','')
                    if action == 'start' and isinstance(payload,dict):
                        if set(payload) != {'phone','private'} or type(payload['private']) is not bool: raise ValueError()
                        coroutine = method(actor,payload['phone'],payload['private'])
                    elif action == 'qr':
                        if type(payload) is not bool: raise ValueError()
                        coroutine = method(actor,payload)
                    elif action in ('start','code','password','privacy'):
                        coroutine = method(actor,payload)
                    else:
                        coroutine = method(actor)
                except (ValueError,UnicodeError,TypeError,json.JSONDecodeError):
                    logger.warning('Parser login rejected: invalid request')
                    return self.reply(400,{'ok':False,'error':'Некорректный запрос.'})
                logger.info('Parser login received: action=%s',action)
                future = asyncio.run_coroutine_threadsafe(coroutine,outer.loop)
                try:
                    result = future.result(timeout=45)
                    logger.info('Parser login completed: action=%s stage=%s',action,result.get('stage'))
                    return self.reply(200,{'ok':True,**result})
                except LoginError as exc:
                    # LoginError contains only application-authored, non-secret messages.
                    logger.warning('Parser login rejected: action=%s reason=%s',action,str(exc))
                    return self.reply(200,{'ok':False,'error':str(exc)})
                except TimeoutError:
                    log_event(logger,'Parser login timed out',level=logging.WARNING,action=action,timeout_seconds=45)
                    future.cancel()
                    return self.reply(200,{'ok':False,'error':'Telegram не ответил вовремя. Обновите состояние входа.'})
                except Exception as exc:
                    log_error(logger,'Parser login action failed',exc,action=action)
                    return self.reply(200,{'ok':False,'error':'Не удалось выполнить вход. Попробуйте позже.'})

        self.http = ThreadingHTTPServer(address,Handler)
        self.http.daemon_threads = True
        self.server_thread = threading.Thread(target=self.http.serve_forever,daemon=True,name='telegram-login-api')

    def start(self):
        self.loop_thread.start()
        self.server_thread.start()
        logger.info('Parser login service ready: port=%s',self.http.server_port)

    def close(self):
        self.http.shutdown()
        self.http.server_close()
        try: asyncio.run_coroutine_threadsafe(self.workflow.shutdown(),self.loop).result(timeout=10)
        except Exception as exc: logger.warning('Login shutdown failed: %s',type(exc).__name__)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.loop_thread.join(timeout=10)
        self.loop.close()


def start_login_server():
    root = Path(os.environ.get('APP_HOME',Path(__file__).resolve().parents[1]))
    folder = root/'state'/'collection'
    # These are temporary files from interrupted login attempts, never active sessions.
    if folder.is_dir():
        import re
        for path in folder.iterdir():
            if re.fullmatch(r'\.login-[0-9a-f]{32}\.session(?:-journal|-wal|-shm)?',path.name):
                try: path.unlink()
                except OSError as exc: logger.warning('Temporary session cleanup failed: %s',type(exc).__name__)
    workflow = TelegramLogin(folder/'telegram.session',os.environ.get('TELEGRAM_API_ID',''),os.environ.get('TELEGRAM_API_HASH',''))
    server = LoginServer(workflow,shared_proof(os.environ.get('DATABASE_URL','')))
    server.start()
    return server
