"""One service notice per expiring paid access period."""
import asyncio
import logging

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from bot.telegram import button, keyboard
from database.connection import connect
from database.diagnostics import log_error


logger = logging.getLogger(__name__)


def claim_notice():
    with connect() as con:
        return con.execute('''WITH expiry AS (
            SELECT c.telegram_id,c.access_until FROM clients c
            WHERE c.status='active' AND c.access_until > now() AND c.access_until <= now()+interval '3 days'
                AND (SELECT customer_bot_enabled FROM app_settings WHERE singleton)
                AND NOT EXISTS (SELECT 1 FROM staff s WHERE s.telegram_id=c.telegram_id AND s.active)
                AND NOT EXISTS (SELECT 1 FROM access_renewal_notices n
                    WHERE n.telegram_id=c.telegram_id AND n.access_until=c.access_until)
            ORDER BY c.access_until,c.telegram_id LIMIT 1 FOR UPDATE OF c SKIP LOCKED
        ) INSERT INTO access_renewal_notices(telegram_id,access_until)
        SELECT telegram_id,access_until FROM expiry ON CONFLICT DO NOTHING
        RETURNING telegram_id,access_until''').fetchone()


def release_notice(notice):
    with connect() as con:
        con.execute('DELETE FROM access_renewal_notices WHERE telegram_id=%s AND access_until=%s',
                    (notice['telegram_id'],notice['access_until']))


async def send_renewal_notices(bot):
    while True:
        try:
            for _ in range(50):
                notice = await asyncio.to_thread(claim_notice)
                if not notice:
                    break
                until = notice['access_until'].strftime('%d.%m.%Y %H:%M UTC')
                try:
                    await bot.send_message(notice['telegram_id'],f'Доступ к поиску вакансий действует до {until}.',
                                           reply_markup=keyboard([[button('Как продлить доступ','access')]]))
                except TelegramRetryAfter as exc:
                    await asyncio.to_thread(release_notice,notice)
                    await asyncio.sleep(exc.retry_after)
                    break
                except (TelegramBadRequest,TelegramForbiddenError) as exc:
                    log_error(logger,'Renewal notice was rejected',exc,level=logging.WARNING)
                except Exception as exc:
                    # The Telegram request may have been delivered despite the error.
                    log_error(logger,'Renewal notice delivery could not be confirmed',exc)
        except Exception as exc:
            log_error(logger,'Renewal notices could not be checked',exc)
        await asyncio.sleep(15*60)
