"""Talk to the parser login endpoint over the private Docker network."""
import json
import logging
import os
import urllib.error
import urllib.request

from database.parser_auth import shared_proof
from database.diagnostics import log_event

logger = logging.getLogger(__name__)


def request(action, actor, value=''):
    logger.info('Parser login request: action=%s',action)
    try:
        proof = shared_proof(os.environ.get('DATABASE_URL',''))
        body = json.dumps({'action':action,'actor':actor,'value':value},ensure_ascii=False).encode('utf-8')
        call = urllib.request.Request('http://parser:8091/internal/parser-login',data=body,
            headers={'Content-Type':'application/json','X-Parser-Auth':proof},method='POST')
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(call,timeout=50) as response:
            result = json.loads(response.read(8192).decode('utf-8'))
        if not isinstance(result,dict) or type(result.get('ok')) is not bool:
            raise ValueError()
        logger.info('Parser login response: action=%s ok=%s',action,result['ok'])
        return result
    except (ValueError,UnicodeError,OSError,urllib.error.URLError) as exc:
        # Exception messages and HTTP bodies can contain credentials. Log types only.
        log_event(logger,'Parser login transport failed',level=logging.WARNING,action=action,error=type(exc).__name__,
                  http_status=exc.code if isinstance(exc,urllib.error.HTTPError) else None,
                  cause=type(exc.reason).__name__ if isinstance(exc,urllib.error.URLError) else None)
        return {'ok':False,'error':'Не удаётся связаться с парсером. Проверьте контейнер парсера.'}
