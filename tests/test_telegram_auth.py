"""Telegram parser login tests without contacting Telegram."""
import asyncio
import json
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

from parsers.telegram_auth import TelegramLogin, LoginError
from parsers.telegram_auth_service import LoginServer
from database.parser_auth import shared_proof


class SessionPasswordNeededError(Exception): pass
class PhoneCodeInvalidError(Exception): pass
class PasswordHashInvalidError(Exception): pass
class PhoneCodeExpiredError(Exception): pass
class SentCodeTypeApp: pass


class FakeTelegram:
    require_password = False
    code_expired = False
    def __init__(self, path):
        self.path = Path(path)
        if not self.path.exists(): self.path.write_text('staged session',encoding='utf-8')
        self.disconnected = False
    async def connect(self): pass
    async def is_user_authorized(self): return self.path.read_text(encoding='utf-8') == 'authorized session'
    async def get_me(self): return SimpleNamespace(first_name='Test',username='test_account')
    async def disconnect(self): self.disconnected=True
    async def send_code_request(self, phone):
        return SimpleNamespace(phone_code_hash='private-hash',type=SentCodeTypeApp(),next_type=None,timeout=None)
    async def sign_in(self, phone=None, code=None, phone_code_hash=None, password=None):
        if code:
            if self.code_expired: raise PhoneCodeExpiredError()
            if code != '12345': raise PhoneCodeInvalidError()
            if self.require_password: raise SessionPasswordNeededError()
        elif password != 'fixture-password':
            raise PasswordHashInvalidError()
        self.path.write_text('authorized session',encoding='utf-8')


def workflow(tmp_path, two_factor=False, timeout=600):
    class Client(FakeTelegram): require_password=two_factor
    return TelegramLogin(tmp_path/'telegram.session','123','fixture-hash',Client,timeout)


def test_login_code_2fa_and_existing_session(tmp_path):
    login=workflow(tmp_path,True)
    async def run():
        assert (await login.status(42))['stage']=='idle'
        with pytest.raises(LoginError): await login.start(42,'not-a-phone')
        assert (await login.start(42,'+79991234567'))['stage']=='code'
        with pytest.raises(LoginError): await login.status(43)
        with pytest.raises(LoginError): await login.code(42,'00000')
        assert (await login.code(42,'12345'))['stage']=='password'
        with pytest.raises(LoginError): await login.password(42,'wrong')
        assert (await login.password(42,'fixture-password'))['stage']=='session_present'
        assert (tmp_path/'telegram.session').read_text()=='authorized session'
        assert list(tmp_path.glob('.login-*')) == []
        with pytest.raises(LoginError): await login.start(42,'+79991234567')
        assert (tmp_path/'telegram.session').read_text()=='authorized session'
        await login.shutdown()
    asyncio.run(run())


def test_code_only_cancel_and_expiry(tmp_path):
    async def run():
        cancelled=workflow(tmp_path,timeout=0.05)
        await cancelled.start(42,'+79991234567')
        await asyncio.sleep(0.1)
        assert (await cancelled.status(42))['stage']=='idle'
        assert list(tmp_path.glob('.login-*')) == []
        await cancelled.start(42,'+79991234567')
        assert (await cancelled.cancel(42))['stage']=='idle'
        assert list(tmp_path.glob('.login-*')) == []
        await cancelled.start(42,'+79991234567')
        assert (await cancelled.code(42,'12345'))['stage']=='session_present'
        await cancelled.shutdown()
    asyncio.run(run())


def test_expired_code_resets_login(tmp_path):
    class Expired(FakeTelegram): code_expired=True
    login=TelegramLogin(tmp_path/'telegram.session','123','hash',Expired)
    async def run():
        await login.start(42,'+79991234567')
        with pytest.raises(LoginError): await login.code(42,'12345')
        assert (await login.status(42))['stage']=='idle'
        assert list(tmp_path.glob('.login-*')) == []
        await login.shutdown()
    asyncio.run(run())


def test_internal_login_endpoint_requires_proof(tmp_path):
    login=workflow(tmp_path); proof=shared_proof('fixture-db')
    server=LoginServer(login,proof,('127.0.0.1',0)); server.start()
    url='http://127.0.0.1:'+str(server.http.server_port)+'/internal/parser-login'
    def call(action,value='',auth=proof):
        body=json.dumps({'action':action,'actor':42,'value':value}).encode()
        req=urllib.request.Request(url,data=body,headers={'X-Parser-Auth':auth},method='POST')
        with urllib.request.urlopen(req,timeout=3) as response: return json.load(response)
    try:
        with pytest.raises(urllib.error.HTTPError) as exc: call('status',auth='incorrect')
        assert exc.value.code==403
        result = call('start','+79991234567')
        assert result=={'ok':True,'stage':'code','delivery':'app','code_length':None,'can_resend':False,'retry_after':0}
        assert call('code','12345')=={'ok':True,'stage':'session_present'}
        assert (tmp_path/'telegram.session').exists()
    finally:
        server.close()


def test_existing_session_created_during_login_is_not_overwritten(tmp_path):
    login=workflow(tmp_path)
    async def run():
        await login.start(42,'+79991234567')
        (tmp_path/'telegram.session').write_text('existing account')
        with pytest.raises(LoginError): await login.code(42,'12345')
        assert (tmp_path/'telegram.session').read_text()=='existing account'
        assert list(tmp_path.glob('.login-*')) == []
        await login.shutdown()
    asyncio.run(run())


def test_constructor_failure_removes_temporary_session(tmp_path):
    def fail_after_creating(path):
        Path(path).write_text('partial session')
        raise RuntimeError('fixture')
    login=TelegramLogin(tmp_path/'telegram.session','123','hash',fail_after_creating)
    async def run():
        with pytest.raises(LoginError): await login.start(42,'+79991234567')
        assert list(tmp_path.glob('.login-*')) == []
        await login.shutdown()
    asyncio.run(run())


def test_private_account_management_and_session_check(tmp_path):
    login=workflow(tmp_path)
    async def run():
        await login.start(42,'+79991234567',True)
        await login.code(42,'12345')
        assert (await login.status(42))['private'] is True
        for action in (lambda:login.status(43),lambda:login.check(43),lambda:login.privacy(43,'shared'),lambda:login.remove(43)):
            with pytest.raises(LoginError): await action()
        assert (await login.check(42))['checked']['authorized']
        assert (await login.status(42))['checked']['username']=='test_account'
        await login.privacy(42,'shared')
        assert not (await login.status(43))['private']
        with pytest.raises(LoginError): await login.privacy(43,'private')
        await login.privacy(42,'private')
        assert (await login.remove(42))['stage']=='idle'
        assert not (tmp_path/'telegram.session').exists()
        await login.shutdown()
    asyncio.run(run())


def test_incomplete_authorization_is_not_saved(tmp_path):
    class Unauthorized(FakeTelegram):
        async def is_user_authorized(self): return False
    login=TelegramLogin(tmp_path/'telegram.session','123','hash',Unauthorized)
    async def run():
        await login.start(42,'+79991234567')
        with pytest.raises(LoginError): await login.code(42,'12345')
        assert not (tmp_path/'telegram.session').exists()
        assert (await login.status(42))['stage']=='idle'
    asyncio.run(run())


@pytest.mark.parametrize(('kind','delivery'),[
    ('SentCodeTypeApp','app'), ('SentCodeTypeSms','sms'),
    ('SentCodeTypeCall','call'), ('SentCodeTypeMissedCall','missed_call'),
    ('SentCodeTypeEmailCode','email'),
])
def test_code_delivery_matches_telegram_response(tmp_path,kind,delivery):
    class Client(FakeTelegram):
        async def send_code_request(self, phone):
            return SimpleNamespace(type=type(kind,(),{})(),phone_code_hash='secret-hash',
                                   next_type=object(),timeout=60)
    login=TelegramLogin(tmp_path/'telegram.session','123','hash',Client)
    async def run():
        result=await login.start(42,'+79991234567')
        assert result['delivery']==delivery and result['can_resend']
        assert 0 < result['retry_after'] <= 60
        assert await login.status(42)==result
        assert 'secret-hash' not in json.dumps(result)
        with pytest.raises(LoginError,match='через'): await login.resend(42)
        with pytest.raises(LoginError): await login.resend(43)
        await login.shutdown()
    asyncio.run(run())


def test_unsupported_delivery_is_not_reported_as_code_sent(tmp_path,caplog):
    class Client(FakeTelegram):
        async def send_code_request(self, phone):
            return SimpleNamespace(type=type('SentCodeTypeFirebaseSms',(),{})(),phone_code_hash='secret-hash')
    login=TelegramLogin(tmp_path/'telegram.session','123','hash',Client)
    async def run():
        with pytest.raises(LoginError,match='не поддерживает'): await login.start(42,'+79991234567')
        assert (await login.status(42))['stage']=='idle'
        assert not list(tmp_path.glob('.login-*'))
    asyncio.run(run())
    assert 'SentCodeTypeFirebaseSms' in caplog.text
    assert '+79991234567' not in caplog.text and 'secret-hash' not in caplog.text


def test_resend_uses_latest_hash_and_respects_flood_wait(tmp_path):
    from telethon.tl import types, functions
    class FloodWaitError(Exception): seconds=30
    class Client(FakeTelegram):
        calls=0
        async def send_code_request(self,phone):
            return types.auth.SentCode(types.auth.SentCodeTypeApp(5),'first',types.auth.CodeTypeSms(),0)
        async def __call__(self,request):
            assert isinstance(request,functions.auth.ResendCodeRequest)
            assert request.phone_number=='+79991234567' and request.phone_code_hash=='first'
            self.calls+=1
            if self.calls==1: raise FloodWaitError()
            return types.auth.SentCode(types.auth.SentCodeTypeSms(5),'second')
        async def sign_in(self,**kwargs):
            assert kwargs['phone_code_hash']=='second'
            await super().sign_in(**kwargs)
    login=TelegramLogin(tmp_path/'telegram.session','123','hash',Client)
    async def run():
        await login.start(42,'+79991234567')
        with pytest.raises(LoginError,match='ограничил'): await login.resend(42)
        assert (await login.status(42))['retry_after'] > 0
        with pytest.raises(LoginError,match='через'): await login.resend(42)
        assert login.active['client'].calls==1
        login.active['resend_at']=0
        result=await login.resend(42)
        assert result['delivery']=='sms' and not result['can_resend']
        with pytest.raises(LoginError,match='не предложил'): await login.resend(42)
        assert (await login.code(42,'12345'))['stage']=='session_present'
        await login.shutdown()
    asyncio.run(run())


def test_cancelled_start_cleans_session_and_allows_retry(tmp_path):
    class Client(FakeTelegram):
        async def send_code_request(self,phone):
            await asyncio.sleep(60)
    login=TelegramLogin(tmp_path/'telegram.session','123','hash',Client)
    async def run():
        task=asyncio.create_task(login.start(42,'+79991234567'))
        await asyncio.sleep(0)
        client=login.active['client']
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
        assert client.disconnected and not list(tmp_path.glob('.login-*'))
        assert (await login.status(42))['stage']=='idle'
        login.client_factory=FakeTelegram
        assert (await login.start(42,'+79991234567'))['stage']=='code'
        await login.shutdown()
    asyncio.run(run())


def test_connection_error_logs_stage_without_exception_secrets(tmp_path,caplog):
    import logging
    caplog.set_level(logging.INFO)
    class Client(FakeTelegram):
        async def connect(self): raise OSError('secret-connection-detail')
    login=TelegramLogin(tmp_path/'telegram.session','123','hash',Client)
    async def run():
        with pytest.raises(LoginError): await login.start(42,'+79991234567')
    asyncio.run(run())
    assert 'connecting to Telegram' in caplog.text
    assert 'start failed: OSError' in caplog.text
    assert 'connected to Telegram' not in caplog.text
    assert 'secret-connection-detail' not in caplog.text
    assert '+79991234567' not in caplog.text


def test_transport_failure_is_logged_without_payload(monkeypatch,caplog):
    from bot.miniapp import parser_auth
    class FailedOpener:
        def open(self,*args,**kwargs):
            raise urllib.error.URLError(OSError('secret-network-detail'))
    monkeypatch.setattr(urllib.request,'build_opener',lambda *args:FailedOpener())
    monkeypatch.setenv('DATABASE_URL','fixture-only')
    assert not parser_auth.request('start',42,'+79991234567')['ok']
    assert 'error=URLError' in caplog.text and 'cause=OSError' in caplog.text
    assert 'secret-network-detail' not in caplog.text and '+79991234567' not in caplog.text


def test_parser_entrypoint_enables_startup_diagnostics():
    import subprocess
    import sys
    result=subprocess.run([sys.executable,'-m','parsers','--help'],capture_output=True,text=True)
    assert result.returncode==0
    assert 'INFO' in result.stderr and 'Parser process starting' in result.stderr
