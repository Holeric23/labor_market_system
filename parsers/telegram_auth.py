"""Short-lived, owner-scoped Telegram login; secrets never enter PostgreSQL."""
import asyncio
import json
import logging
import math
import os
import re
import secrets
import time
from pathlib import Path
from parsers.session_guard import session_guard, SessionBusyError

logger = logging.getLogger(__name__)

SESSION_LOSS_ERRORS = {'AuthKeyUnregisteredError','SessionRevokedError','SessionExpiredError',
                       'AuthKeyDuplicatedError','UserDeactivatedError','UserDeactivatedBanError'}

class LoginError(Exception):
    pass


class TelegramLogin:
    def __init__(self, session_file, api_id, api_hash, client_factory=None, timeout=600):
        self.session_file = Path(session_file)
        self.api_id, self.api_hash = api_id, api_hash
        self.client_factory = client_factory
        self.timeout = timeout
        self.lock = asyncio.Lock()
        self.active = None
        self.expiry_task = None
        self.checked = None
        self.qr_task = None
        self.last_error = None

    def _metadata(self):
        path = self.session_file.with_suffix('.meta.json')
        if not path.exists():
            return {'owner':None,'private':False}
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if set(data) != {'owner','private'} or type(data['private']) is not bool or (data['owner'] is not None and (type(data['owner']) is not int or data['owner'] <= 0)) or (data['private'] and data['owner'] is None):
                raise ValueError()
            return data
        except (OSError,ValueError,TypeError) as exc:
            logger.warning('Session metadata read failed: %s',type(exc).__name__)
            raise LoginError('Не удалось проверить права на аккаунт парсера.') from None

    def _write_metadata(self, data):
        path = self.session_file.with_suffix('.meta.json')
        temporary = path.with_name('.account-'+secrets.token_hex(16)+'.tmp')
        try:
            temporary.write_text(json.dumps(data),encoding='utf-8')
            try: temporary.chmod(0o600)
            except OSError as exc: logger.warning('Session file operation failed: %s',type(exc).__name__)
            os.replace(temporary,path)
        finally:
            temporary.unlink(missing_ok=True)

    def _access(self, actor):
        metadata = self._metadata()
        if metadata['private'] and metadata['owner'] != actor:
            raise LoginError('Этот аккаунт доступен только владельцу сессии.')
        return metadata

    def _make_client(self, path):
        if self.client_factory:
            return self.client_factory(path)
        from telethon import TelegramClient
        return TelegramClient(str(path),int(self.api_id),self.api_hash,timeout=15,connection_retries=1,flood_sleep_threshold=0)

    @staticmethod
    def _error(exc):
        name = type(exc).__name__
        messages = {
            'PhoneNumberInvalidError': 'Номер телефона указан неверно.',
            'PhoneNumberBannedError': 'Telegram не разрешает вход для этого номера.',
            'PhoneCodeInvalidError': 'Код неверный. Проверьте его и попробуйте ещё раз.',
            'PhoneCodeExpiredError': 'Код истёк. Начните вход заново.',
            'PasswordHashInvalidError': 'Пароль неверный. Попробуйте ещё раз.',
            'ApiIdInvalidError': 'Telegram не принял API ID или API hash парсера.',
            'PhoneNumberFloodError': 'Слишком много попыток входа. Повторите позже.',
            'FloodWaitError': 'Telegram временно ограничил попытки входа. Повторите позже.',
            'SendCodeUnavailableError': 'Telegram больше не разрешает повторную отправку. Попробуйте войти позже.',
            'TimeoutError': 'Telegram не ответил вовремя. Проверьте соединение и повторите позже.',
        }
        return messages.get(name,'Не удалось связаться с Telegram или выполнить вход. Попробуйте позже.')

    def _code_status(self):
        active = self.active
        return {'stage':active['stage'], 'delivery':active['delivery'],
                'code_length':active['code_length'],
                'can_resend':active['can_resend'],
                'retry_after':max(0,math.ceil(active['resend_at']-time.monotonic()))}

    def _sent_code(self, sent):
        delivery_type = type(getattr(sent,'type',None)).__name__
        delivery = {
            'SentCodeTypeApp':'app', 'SentCodeTypeSms':'sms',
            'SentCodeTypeCall':'call', 'SentCodeTypeMissedCall':'missed_call',
            'SentCodeTypeEmailCode':'email',
        }.get(delivery_type)
        # Do not pretend that unsupported flows (Firebase, email setup, etc.)
        # have sent a code to the Telegram app.
        if not delivery:
            logger.warning('Parser login unsupported delivery: %s',delivery_type)
            raise LoginError('Telegram выбрал способ входа, который панель пока не поддерживает. Откройте официальный Telegram на телефоне и попробуйте позже.')
        self.active.update(stage='code',code_hash=sent.phone_code_hash,
                           code_length=getattr(sent.type,'length',None),
                           delivery=delivery,can_resend=getattr(sent,'next_type',None) is not None,
                           resend_at=time.monotonic()+max(0,getattr(sent,'timeout',None) or 0))
        logger.info('Parser login code requested: delivery=%s next_type=%s timeout_seconds=%s',
                    delivery,type(getattr(sent,'next_type',None)).__name__,getattr(sent,'timeout',None))
        return self._code_status()

    def _owner(self, actor):
        if type(actor) is not int or not 0 < actor < 2**63:
            raise LoginError('Некорректный пользователь.')
        if self.active and self.active['owner'] != actor:
            raise LoginError('Другой владелец уже выполняет вход. Дождитесь окончания попытки.')

    async def _clear(self):
        qr_task, self.qr_task = self.qr_task, None
        if qr_task and qr_task is not asyncio.current_task():
            qr_task.cancel()
        active, self.active = self.active, None
        task, self.expiry_task = self.expiry_task, None
        if task and task is not asyncio.current_task():
            task.cancel()
        if active:
            try:
                await active['client'].disconnect()
            except Exception as exc:
                logger.warning('Session disconnect failed: %s',type(exc).__name__)
            for suffix in ('','-journal','-wal','-shm'):
                try:
                    Path(str(active['path'])+suffix).unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning('Session cleanup failed: %s',type(exc).__name__)

    async def _expire(self, marker):
        try:
            await asyncio.sleep(self.timeout)
            async with self.lock:
                if self.active and self.active['marker'] == marker:
                    await self._clear()
        except asyncio.CancelledError:
            pass

    async def status(self, actor):
        async with self.lock:
            self._owner(actor)
            if self.active:
                if self.active['stage'] == 'qr':
                    return {'stage':'qr','qr_url':self.active['qr'].url}
                if self.active['stage'] == 'code':
                    return self._code_status()
                return {'stage':self.active['stage']}
            if not self.session_file.is_file():
                return {'stage':'idle','login_error':self.last_error} if self.last_error else {'stage':'idle'}
            metadata = self._access(actor)
            return {'stage':'session_present','private':metadata['private'],'checked':self.checked}

    async def start(self, actor, phone, private=False, *, use_qr=False):
        async with self.lock:
            self._owner(actor)
            if self.active:
                raise LoginError('Вход уже начат. Продолжите его или отмените.')
            if self.session_file.exists():
                raise LoginError('Файл сессии уже существует. Повторный вход сейчас недоступен.')
            if not self.api_id or not str(self.api_id).isdigit() or not self.api_hash:
                raise LoginError('Не настроены TELEGRAM_API_ID и TELEGRAM_API_HASH парсера.')
            phone = phone.strip() if isinstance(phone,str) else ''
            if not use_qr and not re.fullmatch(r'\+[1-9][0-9]{6,14}',phone):
                raise LoginError('Укажите номер в международном формате, например +79991234567.')
            client = None
            path = None
            try:
                self.last_error = None
                self.session_file.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
                path = self.session_file.parent / ('.login-'+secrets.token_hex(16)+'.session')
                client = self._make_client(path)
                self.active = {'owner':actor,'client':client,'path':path,'phone':phone,'private':bool(private),'stage':'starting','marker':secrets.token_hex(16)}
                self.expiry_task = asyncio.create_task(self._expire(self.active['marker']))
                logger.info('Parser login connecting to Telegram')
                await client.connect()
                logger.info('Parser login connected to Telegram')
                if path.exists():
                    try: path.chmod(0o600)
                    except OSError as exc: logger.warning('Session file operation failed: %s',type(exc).__name__)
                if use_qr:
                    qr = await client.qr_login()
                    self.active.update(stage='qr',qr=qr)
                    self.qr_task = asyncio.create_task(self._wait_qr(self.active))
                    # Install Telethon's update listener before exposing the QR.
                    await asyncio.sleep(0)
                    logger.info('Parser QR login ready')
                    return {'stage':'qr'}
                logger.info('Parser login sending code request to Telegram')
                sent = await client.send_code_request(phone)
                return self._sent_code(sent)
            except asyncio.CancelledError:
                logger.warning('Parser login start cancelled')
                await self._clear()
                raise
            except Exception as exc:
                logger.warning('Parser login start failed: %s',type(exc).__name__)
                if self.active:
                    await self._clear()
                elif client:
                    try: await client.disconnect()
                    except Exception as cleanup_error: logger.warning('Session disconnect failed: %s',type(cleanup_error).__name__)
                if path:
                    for suffix in ('','-journal','-wal','-shm'):
                        try: Path(str(path)+suffix).unlink(missing_ok=True)
                        except OSError as cleanup_error: logger.warning('Session file operation failed: %s',type(cleanup_error).__name__)
                if isinstance(exc,LoginError):
                    raise
                raise LoginError(self._error(exc)) from None

    async def qr(self, actor, private=False):
        if type(private) is not bool:
            raise LoginError('Некорректный режим доступа.')
        return await self.start(actor,'',private,use_qr=True)

    async def _wait_qr(self, active):
        try:
            while True:
                try:
                    await active['qr'].wait()
                except asyncio.TimeoutError:
                    async with self.lock:
                        if self.active is not active:
                            return
                        await active['qr'].recreate()
                        logger.info('Parser QR login refreshed')
                    continue
                async with self.lock:
                    if self.active is active:
                        await self._finish()
                        logger.info('Parser QR login completed')
                return
        except asyncio.CancelledError:
            return
        except Exception as exc:
            async with self.lock:
                if self.active is not active:
                    return
                if type(exc).__name__ == 'SessionPasswordNeededError':
                    active['stage'] = 'password'
                    logger.info('Parser QR login requires two-factor password')
                else:
                    logger.warning('Parser QR login failed: %s',type(exc).__name__)
                    self.last_error = 'Не удалось завершить вход по QR. Попробуйте заново.'
                    await self._clear()

    async def resend(self, actor):
        async with self.lock:
            self._owner(actor)
            if not self.active or self.active['stage'] != 'code':
                raise LoginError('Сначала запросите код для входа.')
            if not self.active['can_resend']:
                raise LoginError('Telegram не предложил повторную отправку. Проверьте указанный способ доставки или отмените вход.')
            remaining = self._code_status()['retry_after']
            if remaining:
                raise LoginError(f'Повторный запрос будет доступен через {remaining} сек. Обновите страницу позже.')
            try:
                from telethon.tl.functions.auth import ResendCodeRequest
                logger.info('Parser login resending code request to Telegram')
                sent = await self.active['client'](ResendCodeRequest(
                    self.active['phone'],self.active['code_hash']))
                return self._sent_code(sent)
            except asyncio.CancelledError:
                await self._clear()
                raise
            except Exception as exc:
                logger.warning('Parser login resend failed: %s',type(exc).__name__)
                if isinstance(exc,LoginError):
                    await self._clear()
                    raise
                name = type(exc).__name__
                if name == 'PhoneCodeExpiredError':
                    await self._clear()
                elif name == 'SendCodeUnavailableError':
                    self.active['can_resend'] = False
                elif name == 'FloodWaitError':
                    self.active['resend_at'] = time.monotonic()+max(1,getattr(exc,'seconds',60))
                raise LoginError(self._error(exc)) from None

    async def _finish(self):
        active = self.active
        try:
            if not await active['client'].is_user_authorized():
                raise LoginError('Вход не завершён. Начните авторизацию заново.')
            await active['client'].disconnect()
            # An exclusive link cannot overwrite an existing session, even if
            # another process creates it between the existence check and save.
            with session_guard():
                os.link(active['path'],self.session_file)
                try:
                    self._write_metadata({'owner':active['owner'],'private':active['private']})
                except Exception:
                    self.session_file.unlink(missing_ok=True)
                    raise
        except FileExistsError:
            await self._clear()
            raise LoginError('Файл сессии уже появился; существующая сессия сохранена.') from None
        except Exception as exc:
            logger.warning('Parser login save failed: %s',type(exc).__name__)
            await self._clear()
            raise LoginError('Не удалось сохранить сессию парсера. Проверьте доступ к папке state.') from None
        try: active['path'].unlink(missing_ok=True)
        except OSError as exc: logger.warning('Session file operation failed: %s',type(exc).__name__)
        self.active = None
        self.checked = {'authorized':True}
        if self.expiry_task:
            self.expiry_task.cancel()
            self.expiry_task = None
        return {'stage':'session_present'}

    async def probe_session(self):
        """Check authorization while the collection worker is idle, without exposing account details."""
        if not self.session_file.is_file():
            return 'disconnected'
        try:
            with session_guard():
                client = self._make_client(self.session_file)
                try:
                    async with asyncio.timeout(10):
                        await client.connect()
                        return 'connected' if await client.get_me() else 'disconnected'
                finally:
                    await client.disconnect()
        except SessionBusyError:
            return 'checking'
        except Exception as exc:
            if type(exc).__name__ in SESSION_LOSS_ERRORS:
                return 'disconnected'
            logger.warning('Parser session probe failed: %s',type(exc).__name__)
            return 'error'

    async def check(self, actor):
        async with self.lock:
            self._owner(actor)
            self._access(actor)
            if not self.session_file.is_file():
                raise LoginError('Аккаунт ещё не подключён.')
            try:
                with session_guard():
                    client = self._make_client(self.session_file)
                    try:
                        await client.connect()
                        authorized = await client.is_user_authorized()
                        account = await client.get_me() if authorized else None
                        self.checked = {'authorized':bool(authorized),'name':getattr(account,'first_name',None),
                                        'username':getattr(account,'username',None)}
                    finally:
                        await client.disconnect()
            except SessionBusyError as exc:
                raise LoginError(str(exc)) from None
            except Exception as exc:
                logger.warning('Parser login check failed: %s',type(exc).__name__)
                self.checked = None
                raise LoginError('Не удалось проверить аккаунт. Проверьте соединение с Telegram.') from None
            return {'stage':'session_present','checked':self.checked}

    async def privacy(self, actor, value):
        async with self.lock:
            self._owner(actor)
            metadata = self._access(actor)
            if not self.session_file.is_file() or value not in ('private','shared'):
                raise LoginError('Некорректное изменение доступа к аккаунту.')
            if value == 'private' and metadata['owner'] not in (None,actor):
                raise LoginError('Личным аккаунт может сделать только добавивший его владелец.')
            self._write_metadata({'owner':metadata['owner'] or actor,'private':value == 'private'})
            return {'stage':'session_present'}

    async def remove(self, actor):
        async with self.lock:
            self._owner(actor)
            self._access(actor)
            if not self.session_file.is_file():
                raise LoginError('Аккаунт уже отключён.')
            try:
                with session_guard():
                    self.session_file.unlink()
                    self.session_file.with_suffix('.meta.json').unlink(missing_ok=True)
                    for suffix in ('-journal','-wal','-shm'):
                        Path(str(self.session_file)+suffix).unlink(missing_ok=True)
            except SessionBusyError as exc:
                raise LoginError(str(exc)) from None
            except OSError as exc:
                logger.warning('Session removal failed: %s',type(exc).__name__)
                raise LoginError('Не удалось отключить аккаунт. Проверьте доступ к папке state.') from None
            self.checked = None
            return {'stage':'idle'}

    async def code(self, actor, value):
        async with self.lock:
            self._owner(actor)
            if not self.active or self.active['stage'] != 'code':
                raise LoginError('Сначала запросите код для входа.')
            value = value.strip() if isinstance(value,str) else ''
            if not re.fullmatch(r'[0-9]{3,12}',value):
                raise LoginError('Введите код подтверждения цифрами.')
            try:
                await self.active['client'].sign_in(phone=self.active['phone'],code=value,phone_code_hash=self.active['code_hash'])
                return await self._finish()
            except LoginError:
                raise
            except asyncio.CancelledError:
                await self._clear()
                raise
            except Exception as exc:
                name = type(exc).__name__
                if name == 'SessionPasswordNeededError':
                    logger.info('Parser login requires two-factor password')
                    self.active['stage'] = 'password'
                    return {'stage':'password'}
                logger.warning('Parser login code failed: %s',name)
                message = self._error(exc)
                if name == 'PhoneCodeExpiredError': await self._clear()
                raise LoginError(message) from None

    async def password(self, actor, value):
        async with self.lock:
            self._owner(actor)
            if not self.active or self.active['stage'] != 'password':
                raise LoginError('Сначала введите код из Telegram.')
            if not isinstance(value,str) or not 1 <= len(value) <= 1024:
                raise LoginError('Введите пароль двухэтапной защиты.')
            try:
                await self.active['client'].sign_in(password=value)
                return await self._finish()
            except LoginError:
                raise
            except asyncio.CancelledError:
                await self._clear()
                raise
            except Exception as exc:
                logger.warning('Parser login password failed: %s',type(exc).__name__)
                raise LoginError(self._error(exc)) from None

    async def cancel(self, actor):
        async with self.lock:
            self._owner(actor)
            await self._clear()
            self.last_error = None
            return {'stage':'session_present' if self.session_file.is_file() else 'idle'}

    async def shutdown(self):
        async with self.lock:
            await self._clear()
