"""Real panel, PostgreSQL and HTTP login service; Telegram alone is simulated."""
import urllib.request

from fastapi.testclient import TestClient
from telethon.tl import types, functions

from bot.config import Settings
from bot.miniapp.app import create_app
from database.parser_auth import shared_proof
from database.repository import Repository
from parsers.telegram_auth import TelegramLogin
from parsers.telegram_auth_service import LoginServer
from test_product import _csrf, _init_data
from test_telegram_auth import FakeTelegram


def test_panel_to_parser_http_login_resend_2fa_and_private_account(monkeypatch,tmp_path,caplog):
    import os
    import logging
    caplog.set_level(logging.INFO)
    class Client(FakeTelegram):
        require_password=True
        async def send_code_request(self,phone):
            return types.auth.SentCode(types.auth.SentCodeTypeApp(5),'first',types.auth.CodeTypeSms(),0)
        async def __call__(self,request):
            assert isinstance(request,functions.auth.ResendCodeRequest)
            assert request.phone_code_hash=='first'
            return types.auth.SentCode(types.auth.SentCodeTypeSms(5),'second')
        async def sign_in(self,**kwargs):
            if kwargs.get('code'): assert kwargs['phone_code_hash']=='second'
            return await super().sign_in(**kwargs)
    login=TelegramLogin(tmp_path/'telegram.session','123','fixture',Client)
    server=LoginServer(login,shared_proof(os.environ['DATABASE_URL']),('127.0.0.1',0))
    server.start()
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    class LocalParser:
        def open(self,request,timeout):
            assert request.full_url=='http://parser:8091/internal/parser-login'
            forwarded=urllib.request.Request(
                f'http://127.0.0.1:{server.http.server_port}/internal/parser-login',
                data=request.data,headers=dict(request.header_items()),method='POST')
            return opener.open(forwarded,timeout=timeout)
    monkeypatch.setattr(urllib.request,'build_opener',lambda *args:LocalParser())
    settings=Settings('offline-fixture-token',frozenset({42,43}),'https://testserver/miniapp',('testserver',))
    Repository().bootstrap_owners({42,43})
    try:
        with TestClient(create_app(settings),base_url='https://testserver') as client:
            page=client.get('/miniapp')
            assert client.post('/miniapp',data={'csrf':_csrf(page),'init_data':_init_data(settings.bot_token,42)},follow_redirects=False).status_code==303
            csrf=_csrf(client.get('/parser/telegram'))
            def post(action,value='',**extra):
                return client.post('/parser/telegram/'+action,data={'csrf':csrf,'value':value,**extra})
            page=post('start','+79991234567',private='1')
            assert page.status_code==200 and 'служебный чат Telegram' in page.text
            assert 'запросить повторно' in page.text and '+79991234567' not in page.text
            assert client.post('/parser/telegram/resend',data={'csrf':'wrong'}).status_code==403
            page=post('resend')
            assert 'отправке SMS' in page.text and 'служебный чат Telegram' not in page.text
            assert 'запросить повторно' not in page.text
            assert 'Код неверный' in post('code','00000').text
            assert 'Двухэтапная защита' in post('code','12345').text
            assert 'Пароль неверный' in post('password','wrong').text
            page=post('password','fixture-password')
            assert 'Аккаунт подключён' in page.text and 'только владелец сессии' in page.text
            assert 'fixture-password' not in page.text
            assert '@test_account' in post('check').text
            with TestClient(create_app(settings),base_url='https://testserver') as other:
                page=other.get('/miniapp')
                other.post('/miniapp',data={'csrf':_csrf(page),'init_data':_init_data(settings.bot_token,43)})
                assert 'только владельцу сессии' in other.get('/parser/telegram').text
            assert 'все владельцы панели' in post('privacy','shared').text
            assert 'Аккаунт не подключён' in post('remove').text
            assert not (tmp_path/'telegram.session').exists()
    finally:
        server.close()
    for event in ('Parser login service ready','Parser login panel request',
                  'Parser login received: action=start','Parser login connected to Telegram',
                  'Parser login sending code request','delivery=app','delivery=sms',
                  'Parser login code failed: PhoneCodeInvalidError',
                  'Parser login password failed: PasswordHashInvalidError',
                  'Parser login completed: action=password stage=session_present'):
        assert event in caplog.text
    for secret in ('+79991234567','fixture-password','offline-fixture-token',
                   shared_proof(os.environ['DATABASE_URL'])):
        assert secret not in caplog.text
