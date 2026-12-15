"""Telegram interface for customer search and owner administration."""
import asyncio
import logging
import uuid
from html import escape

from aiogram import F, Router, BaseMiddleware
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import (ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, WebAppInfo,
                           InlineQueryResultArticle, InputTextMessageContent, Message, CallbackQuery, InlineQuery)
from database.client import ClientRepository, DOCUMENT_LABELS, REQUIRED, SourceCheckUnavailable
from database.repository import Repository
from database.search import normalize
from database.vacancy_text import vacancy_text, vacancy_title
from bot.post_availability import check_posts
from bot.ui_messages import UIMessageManager
from database.diagnostics import log_error

logger = logging.getLogger(__name__)


def selection_line(ordinal, text):
    return f'{ordinal}. <b>{escape(vacancy_title(text))}</b>'


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(**item) for item in row] for row in rows])


def button(text, data):
    return {'text':text, 'callback_data':data}


def link(text, url):
    return {'text':text, 'url':url}


def home_keyboard(has_filter=False):
    filter_label = 'Сменить фильтр' if has_filter else 'Мои фильтры'
    return keyboard([[button('Найти вакансии','search')],
                     [button(filter_label,'filters'),button('Сохранённое','saved')],
                     [button('Мой доступ','access')],
                     [button('Документы и помощь','documents')]])


UNAVAILABLE = 'Извините, бот сейчас недоступен. Пожалуйста, попробуйте позже.'
WELCOME = 'Привет, это ПРОЩЕ. Помогу найти вакансии по твоему направлению. Первые три подборки бесплатные.'
SPECIALTY_PROMPT = 'Напишите название специальности, по которой хотите найти вакансии.'
SPECIALTY_HINT = 'Выберите общую специальность. Инструменты и специализацию можно уточнить в разделе «Навыки».'
DOCUMENT_NUMBERS = {'terms':1, 'consent':2}
FORMATS = {'remote':'Удалённо','onsite':'Офис','hybrid':'Гибрид'}
CURRENCIES = {'RUB':'₽','USD':'$','EUR':'€'}
PERIODS = {'month':'мес.','hour':'ч','year':'год'}
RELAX_LABELS = {'salary':'Показывать вакансии без указанной зарплаты','format':'Искать в любом формате'}


def amount_label(amount):
    return format(amount, ',').replace(',', '\u202f').removesuffix('.0')


def salary_label(filters):
    amount = filters['salary_min']
    if amount is None:
        return 'без минимума по зарплате'
    amount_text = amount_label(amount)
    currency = CURRENCIES.get(filters['currency'],filters['currency'])
    period = PERIODS.get(filters['salary_period'],filters['salary_period'])
    label = f'от {amount_text} {currency}/{period}'
    if filters['unknown'].get('salary') == 'include':
        label += ', включая вакансии без суммы'
    return label


def history_labels(rows, names):
    groups = {}
    for row in rows:
        filters = normalize(row['filter_json'])
        details = (', '.join(names.get(value,str(value)) for value in filters['occupation_ids']) or 'любая специальность',
                   FORMATS.get(filters['work_format'],filters['work_format'] or 'любой формат').casefold(),
                   salary_label(filters),
                   ', '.join(names.get(value,str(value)) for value in filters['skill_ids']) or 'без навыков')
        groups.setdefault(row['name'].strip().casefold(),[]).append((row,details))
    labels = {}
    for group in groups.values():
        differing = [len(set(values)) > 1 for values in zip(*(details for _,details in group))]
        variants = [', '.join(value for value,show in zip(details,differing) if show) for _,details in group]
        for position, ((row,_),variant) in enumerate(zip(group,variants),1):
            if variants.count(variant) > 1:
                variant = ', '.join(filter(None,(variant,f'вариант {position}')))
            labels[row['id']] = f"{row['name'][:24]} ({variant})" if variant else row['name']
    return labels


class AvailabilityMiddleware(BaseMiddleware):
    def __init__(self, repository, owner_ids, ui):
        self.repository = repository
        self.owner_ids = owner_ids
        self.ui = ui

    async def __call__(self, handler, event, data):
        if isinstance(event,CallbackQuery) and retraction_callback(event.data):
            return await handler(event,data)
        user = event.from_user if isinstance(event, (Message, CallbackQuery, InlineQuery)) else None
        if user:
            try:
                role = await asyncio.to_thread(self.repository.staff_role,user.id,self.owner_ids)
            except Exception as exc:
                log_error(logger,'Staff role lookup failed',exc)
                role = None
            if role in ('owner','manager'):
                return await handler(event, data)
        try:
            available = await asyncio.to_thread(self.repository.bot_available)
        except Exception as exc:
            log_error(logger,'Bot availability lookup failed',exc)
            available = False
        if available:
            return await handler(event, data)
        if isinstance(event, CallbackQuery):
            await event.answer(UNAVAILABLE, show_alert=True)
        elif isinstance(event, InlineQuery):
            logger.info('Inline-запрос отклонён: бот временно закрыт для клиента')
            await event.answer([], cache_time=0, is_personal=True)
        elif isinstance(event, Message) and event.from_user and event.chat.type == 'private' and event.chat.id == event.from_user.id:
            await self.ui.menu(event,UNAVAILABLE)


def retraction_callback(data):
    parts = (data or '').split(':')
    return len(parts) == 4 and parts[0] == 'doc' and parts[2] == '0'


def make_router(settings):
    router = Router(name='product')
    @router.errors()
    async def unexpected_error(event):
        log_error(logger,'Telegram update failed',event.exception)
        raise event.exception
    repository, clients = Repository(), ClientRepository()
    ui = UIMessageManager()
    availability = AvailabilityMiddleware(repository, settings.owner_ids, ui)
    router.message.outer_middleware(ui)
    router.callback_query.outer_middleware(ui)
    router.message.outer_middleware(availability)
    router.callback_query.outer_middleware(availability)
    router.inline_query.outer_middleware(availability)

    async def run(method, *args, **kwargs):
        return await asyncio.to_thread(method, *args, **kwargs)

    def private(message, user):
        return bool(message and user and message.chat.type == 'private' and message.chat.id == user.id)

    async def contact_keyboard():
        config = await run(clients.settings)
        rows = [[link('Связаться с менеджером',config['manager_url'])]] if config['manager_url'] else []
        rows.append([button('Главное меню','home')])
        return keyboard(rows)

    async def home(message, user, state=None):
        if state is None:
            try:
                state = await run(clients.current_filter,user)
            except (PermissionError,ValueError):
                state = None
        has_filter = bool(state and state['active_filter_id'])
        text = await filter_summary(state['draft_filter']) if has_filter else 'Что хотите сделать?'
        await ui.menu(message,text,reply_markup=home_keyboard(has_filter))

    async def filter_summary(value):
        filters = normalize(value)
        classes = await run(clients.class_names,filters['occupation_ids']+filters['skill_ids'])
        names = {item['id']:item['name'] for item in classes}
        details = [', '.join(names[i] for i in filters['occupation_ids'] if i in names) or 'Любая специальность']
        if filters['work_format']:
            details.append(FORMATS.get(filters['work_format'],filters['work_format']).casefold())
        if filters['salary_min'] is not None:
            details.append(salary_label(filters))
        if filters['skill_ids']:
            details.extend(names[i] for i in filters['skill_ids'][:3] if i in names)
            if len(filters['skill_ids']) > 3:
                details.append(f"ещё {len(filters['skill_ids'])-3}")
        return 'Ищем: ' + ' · '.join(details)

    async def edit_retained(message, text, rows):
        try:
            await message.edit_text(text,reply_markup=keyboard(rows),parse_mode=None)
        except TelegramBadRequest as exc:
            if 'message is not modified' not in str(exc).casefold():
                await ui.delivery(message,text,reply_markup=keyboard(rows),parse_mode=None)

    async def documents(message, user, intent='home', *, edit=False):
        docs = {item['kind']:item for item in await run(clients.documents,user)}
        rows = []
        for kind in ('terms','consent','privacy','offer'):
            if kind in docs:
                prefix = f'{DOCUMENT_NUMBERS[kind]}) ' if kind in DOCUMENT_NUMBERS else ''
                rows.append([link(prefix+DOCUMENT_LABELS[kind],docs[kind]['url'])])
        confirmed = False
        if any(kind not in docs for kind in REQUIRED):
            text = 'Документов пока нет.' if not docs else 'Документы пока опубликованы не полностью.'
        else:
            confirmed = all(docs[kind]['accepted'] for kind in DOCUMENT_NUMBERS)
            text = ('Оба документа подтверждены. Чтобы отозвать подтверждение, нажмите соответствующую кнопку ещё раз.'
                    if confirmed else 'Откройте документы 1 и 2 и подтвердите каждый, чтобы пользоваться поиском.')
            for kind, label in (('terms','Принимаю условия'),('consent','Даю согласие')):
                doc = docs[kind]
                number = DOCUMENT_NUMBERS[kind]
                action = f'{number}) {label}'
                if doc['accepted']:
                    action = f'✓ {number}) Отозвать подтверждение' if kind == 'terms' else f'✓ {number}) Отозвать согласие'
                next_intent = 'home' if confirmed else intent
                rows.append([button(action,f"doc:{doc['id']}:{int(not doc['accepted'])}:{next_intent}")])
            if confirmed and intent == 'home':
                try:
                    state = await run(clients.state,user)
                except PermissionError:
                    state = None
                if state and state['pending_token_hash']:
                    rows.append([button('Активировать доступ','activate')])
        config = await run(clients.settings)
        if config['manager_url']:
            rows.append([link('Связаться с поддержкой',config['manager_url'])])
        rows.append([button('Главное меню','home')])
        if edit:
            await edit_retained(message,text,rows)
        else:
            await ui.delivery(message,text,reply_markup=keyboard(rows))
        return confirmed

    async def require_ready(message, user, intent='home'):
        try:
            await run(clients.ready,user)
            return True
        except PermissionError as exc:
            log_error(logger,'Client readiness rejected',exc,level=logging.WARNING)
            if 'ограничен' in str(exc):
                await ui.menu(message,str(exc),reply_markup=await contact_keyboard())
            else:
                await documents(message,user,intent)
        except ValueError as exc:
            log_error(logger,'Client documents unavailable',exc,level=logging.WARNING)
            await documents(message,user,intent)
        return False

    async def specialty_prompt(message, *, retry=False):
        text = SPECIALTY_PROMPT + (' Совпадений нет. Попробуйте другое название.' if retry else '')
        text += '\n\n'+SPECIALTY_HINT
        await ui.menu(message,text,reply_markup=ForceReply(input_field_placeholder='Например, графический дизайнер'))

    async def begin(message, user):
        state = await run(clients.current_filter,user)
        if state['pending_token_hash']:
            await activation_prompt(message)
        elif state['active_filter_id']:
            await home(message,user,state)
        else:
            await specialty_prompt(message)

    async def activation_prompt(message):
        await ui.menu(message,'Доступ готов к активации.',reply_markup=keyboard([
            [button('Активировать доступ','activate')],[button('Главное меню','home')]]))

    async def filter_menu(message, user):
        state = await run(clients.current_filter,user)
        if not state['active_filter_id']:
            await specialty_prompt(message)
            return
        f = normalize(state['draft_filter'])
        classes = await run(clients.class_names,f['occupation_ids']+f['skill_ids'])
        names = {item['id']:item['name'] for item in classes}
        occupation = ', '.join(names.get(i,str(i)) for i in f['occupation_ids']) or 'Не важно'
        skills = ', '.join(names.get(i,str(i)) for i in f['skill_ids']) or 'Не важно'
        salary = salary_label(f)
        text = (f"Настройки поиска: {state['draft_name']}\n\nСпециальность: {occupation}\n"
                f"Формат: {FORMATS.get(f['work_format'],f['work_format'] or 'Не важно')}\nЗарплата: {salary}\nНавыки: {skills}")
        rows = [[button('Найти вакансии','search')],
                [button('Специальность','edit:occupation'),button('Формат','edit:format')],
                [button('Зарплата','salary:settings'),button('Навыки','edit:skill')],
                [button('Название фильтра','edit:name')],
                [button('История фильтров','filter:history')],[button('Главное меню','home')]]
        broader = await run(clients.broader_specialty,f['occupation_ids'])
        if broader:
            rows.insert(2,[button('Расширить до «'+broader[1]+'»','filter:broaden')])
        await ui.menu(message,text,reply_markup=keyboard(rows))

    async def filter_history(message, user):
        rows = await run(clients.filters,user)
        ids = sorted({value for row in rows for kind in ('occupation_ids','skill_ids')
                      for value in row['filter_json'].get(kind,[])})
        classes = await run(clients.class_names,ids)
        labels = history_labels(rows,{item['id']:item['name'] for item in classes})
        buttons = [[button(labels[row['id']],f"filter:select:{row['id'].hex}")] for row in rows]
        buttons.append([button('Другая специальность','edit:occupation'),button('К настройкам','filter:edit')])
        text = 'История фильтров. Выберите вариант для следующего поиска.' if rows else 'Здесь появятся настройки, с которыми вы искали вакансии.'
        await ui.menu(message,text,reply_markup=keyboard(buttons))

    async def access(message, user):
        value = await run(clients.status,user)
        config = await run(clients.settings)
        if value['paid']:
            description = 'Доступ активен до ' + value['until'].strftime('%d.%m.%Y %H:%M UTC') + '.'
        elif value['staff']:
            description = 'Доступ открыт для команды.'
        else:
            description = f"Осталось бесплатных подборок: {value['remaining']} из 3."
        if not value['staff']:
            description += '\nПосле окончания доступа фильтры и сохранённые вакансии останутся доступны.'
        description += '\n\n' + (config['pricing_text'] or 'Стоимость доступа уточняйте у менеджера.')
        rows = []
        state = await run(clients.state,user)
        if state['pending_token_hash']:
            rows.append([button('Активировать доступ','activate')])
        if config['manager_url']:
            rows.append([link('Связаться с менеджером',config['manager_url'])])
        offer = next((doc for doc in await run(clients.documents,user) if doc['kind'] == 'offer'),None)
        if offer:
            rows.append([link('Открыть оферту',offer['url'])])
        rows.extend([[button('Документы','documents')],[button('Главное меню','home')]])
        await ui.menu(message,description,reply_markup=keyboard(rows))

    async def card(message, user, identity, ordinal, *, edit=False):
        item = await run(clients.item,user,identity,ordinal)
        if not item:
            raise ValueError('Вакансия недоступна.')
        title = vacancy_title(item['text'])
        body = vacancy_text(item['text'])
        first_line, _, rest = body.partition('\n')
        if first_line.strip() == title:
            body = rest.lstrip('\n')
        elif not body:
            body = 'Текст вакансии отсутствует.'
        if len(body) > 3000:
            body = body[:3000]+'…'
        header = [title]
        if item['work_format']:
            header.append(FORMATS.get(item['work_format'],item['work_format']))
        low, high = item['salary_from'],item['salary_to']
        if low is not None or high is not None:
            if low is not None and high is not None and low != high:
                pay = amount_label(low)+'–'+amount_label(high)
            elif low is not None:
                pay = ('от ' if high is None else '')+amount_label(low)
            else:
                pay = 'до '+amount_label(high)
            currency = CURRENCIES.get(item['currency'],item['currency'] or '')
            period = PERIODS.get(item['salary_period'],item['salary_period'])
            header.append(f"Оплата: {pay} {currency}{'/'+period if period else ''}".rstrip())
        else:
            header.append('Оплата не указана')
        source = [item['source_name']] if item['source_name'] else []
        if item['published_at']:
            source.append(item['published_at'].strftime('%d.%m.%Y'))
        if source:
            header.append(' · '.join(source))
        text = '\n'.join(header)
        if body:
            text += '\n\n'+body
        rows = []
        if item['source_url'] and item['source_url'].startswith('https://'):
            rows.append([link('Оригинал',item['source_url'])])
        key = identity.hex
        rows.append([button('Убрать из сохранённого' if item['saved'] else 'Сохранить вакансию',f"mark:{'unsave' if item['saved'] else 'save'}:{key}:{ordinal}")])
        rows.append([button('Не подходит',f'reason:{key}:{ordinal}'),button('Уже откликнулся',f'mark:applied:{key}:{ordinal}')])
        rows.append([button('К подборке',f'selection:{key}'),button('Сохранённое','saved')])
        rows.append([button('Главное меню','home')])
        if edit:
            await edit_retained(message,text,rows)
        else:
            await ui.delivery(message,text,reply_markup=keyboard(rows),parse_mode=None)

    async def after_vacancy_action(message, user, identity, ordinal, text):
        rows = [[button('К подборке',f'selection:{identity.hex}')]]
        items = await run(clients.selection,user,identity)
        next_item = next((item for item in items if item['ordinal'] > ordinal),None)
        if next_item:
            rows[0].insert(0,button('Следующая вакансия',f"card:{identity.hex}:{next_item['ordinal']}"))
        rows.append([button('Главное меню','home')])
        await ui.menu(message,text,reply_markup=keyboard(rows))

    async def search(message, user):
        state = await run(clients.current_filter,user)
        if not state['active_filter_id']:
            status = await run(clients.status,user)
            if not (status['paid'] or status['staff'] or status['remaining']):
                await access(message,user)
            else:
                await specialty_prompt(message)
            return
        try:
            selection = await run(clients.prepare_selection,user,message.message_id,check_posts)
        except PermissionError as exc:
            log_error(logger,'Selection access rejected',exc,level=logging.WARNING)
            await access(message,user)
            return
        except SourceCheckUnavailable as exc:
            await ui.menu(message,str(exc),reply_markup=keyboard([
                [button('Попробовать снова','search')],[button('Главное меню','home')]]))
            return
        if not selection:
            current = await run(clients.current_filter,user)
            filters = normalize(current['draft_filter'])
            summary = await filter_summary(filters)
            option = await run(clients.suggest_relaxation,user,filters,check_posts)
            rows = [[button('Настроить поиск','filter:edit')],[button('Главное меню','home')]]
            if option:
                rows.insert(0,[button(RELAX_LABELS[option],f'search:relax:{option}')])
            status = await run(clients.status,user)
            trial_notice = '' if status['paid'] or status['staff'] else ' Бесплатная попытка сохранилась.'
            await ui.menu(message,summary+'\n\nНовых предложений по этим условиям пока нет.'+trial_notice,reply_markup=keyboard(rows))
            return
        if 'existing_id' in selection:
            await ui.menu(message,'Эта подборка уже выдана.',reply_markup=keyboard([[button('Открыть подборку',f"selection:{selection['existing_id'].hex}")],[button('Главное меню','home')]]))
            return
        label = f"Пробная подборка {selection['number']} из 3.\n" if selection['trial'] else ''
        lines = []
        for index,item in enumerate(selection['items'],1):
            lines.append(selection_line(index,item['text']))
        text = label + f"Нашлось {len(lines)} предложений:\n\n" + '\n'.join(lines)
        if selection['trial'] and selection['number'] == 2:
            text += '\n\nОсталась одна бесплатная подборка.'
        elif selection['trial'] and selection['number'] == 3:
            text += '\n\nЭто последняя бесплатная подборка. Условия доступа можно посмотреть в меню.'
        choices = [button(str(i),f"card:{selection['id'].hex}:{i}") for i in range(1,len(lines)+1)]
        rows = [choices[i:i+5] for i in range(0,len(choices),5)]
        if selection['trial'] and selection['number'] == 3:
            rows.append([button('Посмотреть стоимость','access')])
        else:
            rows.append([button('Найти ещё','search')])
        rows.append([button('Сменить фильтр','filters')])
        rows.append([button('Мой доступ','access'),button('Главное меню','home')])
        try:
            sent = await ui.delivery(message,text,reply_markup=keyboard(rows),parse_mode='HTML')
        except TelegramBadRequest as exc:
            await run(clients.finish_selection,user,selection['id'],'failed')
            log_error(logger,'Telegram rejected selection delivery',exc,level=logging.WARNING)
            await ui.menu(message,'Не удалось отправить подборку. Попробуйте ещё раз.',reply_markup=keyboard([
                [button('Попробовать снова','search')],[button('Главное меню','home')]]))
            return
        except TelegramForbiddenError:
            await run(clients.finish_selection,user,selection['id'],'failed')
            raise
        except Exception:
            await run(clients.finish_selection,user,selection['id'],'uncertain')
            raise
        await run(clients.finish_selection,user,selection['id'],'delivered',sent.message_id)

    async def continue_after_documents(message, user, intent):
        if not await require_ready(message,user,intent):
            return
        if intent == 'activate':
            await activation_prompt(message)
        elif intent == 'search':
            await search(message,user)
        elif intent == 'filters':
            await filter_menu(message,user)
        elif intent == 'begin':
            await begin(message,user)
        elif intent == 'resume':
            await home(message,user)

    @router.message(Command('start','help','menu'))
    async def start(message):
        if not private(message,message.from_user):
            return
        user = message.from_user.id
        await run(clients.register,user,message.from_user.first_name,message.from_user.last_name,message.from_user.username)
        args = (message.text or '').split(maxsplit=1)
        if len(args) == 2 and args[1].startswith('grant_'):
            try:
                await run(clients.remember_activation,user,args[1][6:])
                if await require_ready(message,user,'activate'):
                    await activation_prompt(message)
            except ValueError as exc:
                log_error(logger,'Activation link rejected',exc,level=logging.WARNING)
                await ui.menu(message,str(exc),reply_markup=await contact_keyboard())
            return
        if await run(repository.staff_role,user,settings.owner_ids):
            state = await run(clients.current_filter,user)
            await ui.menu(message,'Привет, это ПРОЩЕ. Доступ для команды открыт.',
                          reply_markup=home_keyboard(bool(state['active_filter_id'])))
            return
        try:
            await run(clients.ready,user)
        except (ValueError,PermissionError):
            await ui.menu(message,WELCOME.replace('ПРОЩЕ','<a href="https://proshe.work/">ПРОЩЕ</a>'),
                          parse_mode='HTML',link_preview_options=LinkPreviewOptions(is_disabled=True),reply_markup=keyboard([
                [button('Начать','begin')],[button('Как это работает','how')],[button('Документы и помощь','documents')]]))
        else:
            state = await run(clients.current_filter,user)
            if state['pending_token_hash']:
                await activation_prompt(message)
            else:
                await home(message,user,state)

    @router.inline_query()
    async def issue_inline(query):
        actor = query.from_user.id
        if not await run(clients.can_issue,actor):
            logger.info('Inline-запрос отклонён: нет прав на выдачу')
            await query.answer([],cache_time=0,is_personal=True)
            return
        raw = query.query.strip()
        try:
            days = int(raw) if raw else (await run(repository.public_settings))['default_access_days']
            if not 1 <= days <= 3650:
                raise ValueError()
            bot = await query.bot.get_me()
            if not bot.username:
                raise ValueError()
            token = await run(clients.create_activation,actor,days)
            result = InlineQueryResultArticle(
                id=uuid.uuid4().hex,title=f'Доступ на {days} дн.',
                description='Отправить клиенту кнопку одноразовой активации',
                input_message_content=InputTextMessageContent(message_text='Доступ готов к активации. Откройте бота, ознакомьтесь с условиями и активируйте доступ.'),
                reply_markup=keyboard([[link('Активировать доступ',f'https://t.me/{bot.username}?start=grant_{token}')]]))
            await query.answer([result],cache_time=0,is_personal=True)
            logger.info('Inline-запрос обработан: карточка доступа отправлена Telegram')
        except ValueError:
            logger.info('Inline-запрос отклонён: неверный срок или отсутствует username бота')
            await query.answer([],cache_time=0,is_personal=True)

    @router.message(Command('admin'))
    async def admin(message):
        if not private(message,message.from_user) or message.from_user.id not in settings.owner_ids:
            return
        if not settings.miniapp_url:
            await ui.menu(message,'Админ-панель пока не настроена.')
            return
        await ui.menu(message,'Управление системой:',reply_markup=keyboard([[{'text':'Открыть админ-панель','web_app':WebAppInfo(url=settings.miniapp_url)}]]))

    @router.callback_query()
    async def callback(query):
        if not private(query.message,query.from_user):
            await query.answer('Откройте личный чат с ботом.',show_alert=True)
            return
        await query.answer()
        user, message, data = query.from_user.id, query.message, query.data or ''
        await run(clients.register,user,query.from_user.first_name,query.from_user.last_name,query.from_user.username)
        try:
            if data == 'home':
                await home(message,user); return
            if data == 'how':
                await ui.menu(message,'Настройте поиск и получите три бесплатные подборки. После этого можно подключить платный доступ через менеджера.',
                    reply_markup=keyboard([[button('Начать','begin')],[button('Документы и помощь','documents')]])); return
            if data == 'documents':
                await documents(message,user); return
            if data == 'documents:resume':
                await documents(message,user,'resume'); return
            if data.startswith('doc:'):
                _, document_id, decision, intent = data.split(':')
                if decision not in ('0','1') or intent not in ('home','begin','search','filters','activate','resume'):
                    raise ValueError('Неизвестное действие с документом.')
                accepted = decision == '1'
                try:
                    changed = await run(clients.confirm_document,user,int(document_id),accepted)
                except ValueError:
                    await documents(message,user,intent)
                    return
                next_intent = intent if accepted else 'resume'
                confirmed = await documents(message,user,next_intent,edit=True)
                if changed and not accepted:
                    await ui.menu(message,'Подтверждение отозвано. Для поиска снова подтвердите оба документа.',
                                  reply_markup=keyboard([[button('К подтверждениям','documents:resume')]]))
                elif changed and confirmed and intent != 'home':
                    await continue_after_documents(message,user,intent)
                return
            if data.startswith('accept:'):
                await run(clients.accept,user,int(data.split(':')[1]))
                if await documents(message,user,'begin'):
                    await continue_after_documents(message,user,'begin')
                return
            if data == 'services':
                await home(message,user); return
            intent = data if data in ('begin','search','activate','filters') else 'home'
            if not await require_ready(message,user,intent):
                return
            if data == 'begin':
                await begin(message,user)
            elif data == 'activate':
                end = await run(clients.redeem_activation,user)
                state = await run(clients.current_filter,user)
                label = 'Найти вакансии' if state['active_filter_id'] else 'Настроить поиск'
                await ui.menu(message,'Доступ подключён до '+end.strftime('%d.%m.%Y %H:%M UTC')+'.',
                              reply_markup=keyboard([[button(label,'search')],[button('Главное меню','home')]]))
            elif data == 'filters':
                await filter_menu(message,user)
            elif data == 'filter:history':
                await filter_history(message,user)
            elif data == 'filter:broaden':
                await run(clients.broaden_specialty,user)
                await filter_menu(message,user)
            elif data in ('filter:new','edit:occupation','clear:occupation'):
                await specialty_prompt(message)
            elif data in ('filter:edit','filter:save','filter:update') or data.startswith('wizard:'):
                state = await run(clients.current_filter,user)
                if state['awaiting']:
                    await run(clients.draft,user,state['draft_filter'])
                await filter_menu(message,user)
            elif data.startswith('filter:select:'):
                await run(clients.select_filter,user,uuid.UUID(hex=data.split(':')[2]))
                await filter_menu(message,user)
            elif data.startswith('filter:delete:'):
                key = uuid.UUID(hex=data.split(':')[2]).hex
                await ui.menu(message,'Удалить этот сохранённый фильтр?',reply_markup=keyboard([[button('Да, удалить',f'filter:confirmdelete:{key}'),button('Назад','filter:edit')]]))
            elif data.startswith('filter:confirmdelete:'):
                await run(clients.delete_filter,user,uuid.UUID(hex=data.split(':')[2]))
                await filter_menu(message,user)
            elif data == 'edit:format':
                await ui.menu(message,'Выберите формат работы:',reply_markup=keyboard([[button('Удалённо','format:remote'),button('Офис','format:onsite')],[button('Гибрид','format:hybrid'),button('Не важно','format:any')],[button('Назад','filter:edit')]]))
            elif data.startswith('format:'):
                value = data.split(':')[1]
                if value not in ('remote','onsite','hybrid','any'):
                    raise ValueError('Некорректный формат.')
                state = await run(clients.state,user); draft = normalize(state['draft_filter']); draft['work_format'] = None if value == 'any' else value
                await run(clients.draft,user,draft)
                await filter_menu(message,user)
            elif data == 'salary:settings':
                state = await run(clients.state,user); draft = normalize(state['draft_filter'])
                missing = draft['unknown'].get('salary','exclude') == 'include'
                await ui.menu(message,'Настройте сумму, валюту и период. Вакансии без зарплаты: '+('показывать' if missing else 'скрывать')+'.',reply_markup=keyboard([
                    [button('Ввести сумму','edit:salary'),button('Не важно','clear:salary')],
                    [button('₽','currency:RUB'),button('$','currency:USD'),button('€','currency:EUR')],
                    [button('В месяц','period:month'),button('В час','period:hour'),button('В год','period:year')],
                    [button('Скрывать без зарплаты' if missing else 'Показывать без зарплаты','salary:toggle')],
                    [button('Назад','filter:edit')]]))
            elif data.startswith(('currency:','period:')) or data == 'salary:toggle':
                state = await run(clients.state,user); draft = normalize(state['draft_filter'])
                if data == 'salary:toggle':
                    if draft['unknown'].get('salary') == 'include':
                        draft['unknown'].pop('salary')
                    else:
                        draft['unknown']['salary'] = 'include'
                else:
                    key,value = data.split(':')
                    allowed = {'currency':('RUB','USD','EUR'),'period':('month','hour','year')}
                    if value not in allowed[key] or draft['salary_min'] is None:
                        raise ValueError('Сначала укажите сумму.')
                    draft['currency' if key == 'currency' else 'salary_period'] = value
                await run(clients.draft,user,draft)
                await filter_menu(message,user)
            elif data.startswith('edit:'):
                kind = data.split(':')[1]
                if kind not in ('skill','salary','name'):
                    raise ValueError('Неизвестное поле.')
                state = await run(clients.state,user)
                await run(clients.draft,user,state['draft_filter'],awaiting=kind)
                prompt = {'skill':'Введите название навыка.','salary':'Введите минимальную зарплату целым числом. Затем можно выбрать валюту и период.','name':'Введите название фильтра.'}[kind]
                rows = [[button('Назад','filter:edit')]]
                if kind != 'name':
                    rows[0].insert(0,button('Не важно','clear:'+kind))
                if kind == 'skill':
                    filters = normalize(state['draft_filter'])
                    suggestions = await run(repository.find_classes,'skill','',filters['occupation_ids'])
                    choices = [[button(row['name'][:65],f"choose:skill:{row['id']}")] for row in suggestions
                               if row['id'] not in filters['skill_ids']]
                    if choices:
                        prompt += '\nДля этой специальности часто указывают следующие навыки.'
                        rows = choices[:5]+rows
                await ui.menu(message,prompt,reply_markup=keyboard(rows))
            elif data.startswith('clear:'):
                kind = data.split(':')[1]; state = await run(clients.state,user); draft = normalize(state['draft_filter'])
                if kind == 'skill': draft['skill_ids'] = []
                elif kind == 'salary':
                    draft.update(salary_min=None,currency=None,salary_period=None)
                    draft['unknown'].pop('salary',None)
                elif kind != 'name': raise ValueError('Неизвестное поле.')
                await run(clients.draft,user,draft)
                await filter_menu(message,user)
            elif data.startswith('choose:'):
                _,kind,raw = data.split(':'); identity = int(raw)
                if kind == 'occupation':
                    await run(clients.choose_specialty,user,identity)
                else:
                    chosen = await run(clients.class_by_id,kind,identity)
                    state = await run(clients.state,user); draft = normalize(state['draft_filter'])
                    existing = await run(clients.class_names,draft['skill_ids'])
                    draft['skill_ids'] = [item['id'] for item in existing if item['class_key'] != chosen['class_key']]
                    draft['skill_ids'].append(chosen['id'])
                    await run(clients.draft,user,draft)
                await filter_menu(message,user)
            elif data == 'search':
                await search(message,user)
            elif data.startswith('search:relax:'):
                option = data.rsplit(':',1)[1]
                state = await run(clients.current_filter,user)
                filters = normalize(state['draft_filter'])
                if option == 'salary':
                    filters['unknown']['salary'] = 'include'
                elif option == 'format':
                    filters['work_format'] = None
                    filters['unknown'].pop('work_format',None)
                else:
                    raise ValueError('Неизвестная настройка поиска.')
                await run(clients.draft,user,filters)
                await search(message,user)
            elif data == 'access':
                await access(message,user)
            elif data == 'saved' or data.startswith('saved:'):
                page = int(data.split(':')[1]) if ':' in data else 0
                items = await run(clients.saved,user,page)
                rows = [[button(vacancy_title(item['text'],60),f"card:{item['selection_id'].hex}:{item['ordinal']}")] for item in items[:10]]
                navigation = []
                if page > 0: navigation.append(button('← Назад',f'saved:{page-1}'))
                if len(items) > 10: navigation.append(button('Далее →',f'saved:{page+1}'))
                if navigation: rows.append(navigation)
                rows.append([button('Главное меню','home')])
                text = f'Сохранённые вакансии · страница {page+1}:' if items else ('На этой странице вакансий больше нет.' if page else 'Пока нет сохранённых вакансий.')
                await ui.menu(message,text,reply_markup=keyboard(rows))
            elif data.startswith('card:'):
                _,key,ordinal = data.split(':'); await card(message,user,uuid.UUID(hex=key),int(ordinal))
            elif data.startswith('selection:'):
                key = uuid.UUID(hex=data.split(':')[1])
                items = await run(clients.selection,user,key)
                if not items:
                    raise ValueError('Подборка недоступна.')
                lines = [selection_line(item['ordinal'],item['text']) for item in items]
                choices = [button(str(item['ordinal']),f"card:{key.hex}:{item['ordinal']}") for item in items]
                rows = [choices[i:i+5] for i in range(0,len(choices),5)]
                rows.append([button('Главное меню','home')])
                await ui.delivery(message,'Ваша подборка:\n\n'+'\n'.join(lines),reply_markup=keyboard(rows),parse_mode='HTML')
            elif data.startswith('reason:'):
                _,key,ordinal = data.split(':')
                await ui.menu(message,'Почему вакансия не подошла?',reply_markup=keyboard([[button('Специализация',f'hide:{key}:{ordinal}:specialty'),button('Оплата',f'hide:{key}:{ordinal}:salary')],[button('Опыт',f'hide:{key}:{ordinal}:experience'),button('Формат',f'hide:{key}:{ordinal}:format')],[button('Другое',f'hide:{key}:{ordinal}:other')],[button('Назад',f'card:{key}:{ordinal}')]]))
            elif data.startswith('hide:'):
                _,key,ordinal,reason = data.split(':'); await run(clients.mark,user,uuid.UUID(hex=key),int(ordinal),'hide',reason)
                await after_vacancy_action(message,user,uuid.UUID(hex=key),int(ordinal),'Вакансия скрыта.')
            elif data.startswith('mark:'):
                _,action,key,ordinal = data.split(':'); identity=uuid.UUID(hex=key)
                await run(clients.mark,user,identity,int(ordinal),action)
                if action in ('save','unsave'):
                    await card(message,user,identity,int(ordinal),edit=True)
                else:
                    await after_vacancy_action(message,user,identity,int(ordinal),'Отметили, что вы откликнулись.')
            else:
                await home(message,user)
        except (ValueError,PermissionError,KeyError,TypeError,OverflowError) as exc:
            log_error(logger,'Telegram action rejected',exc,level=logging.WARNING)
            await ui.menu(message,str(exc) or 'Не удалось выполнить действие.',reply_markup=keyboard([[button('Главное меню','home')]]))

    @router.message(F.text)
    async def text_input(message):
        if not private(message,message.from_user):
            return
        user = message.from_user.id
        await run(clients.register,user,message.from_user.first_name,message.from_user.last_name,message.from_user.username)
        if not await require_ready(message,user):
            return
        try:
            state = await run(clients.current_filter,user); kind = state['awaiting']; value = (message.text or '').strip()
            reply = message.reply_to_message
            if (not state['active_filter_id'] or
                (reply and reply.from_user and reply.from_user.id == message.bot.id and
                 (reply.text or '').startswith(SPECIALTY_PROMPT))):
                kind = 'occupation'
            draft = normalize(state['draft_filter'])
            if kind in ('occupation','skill'):
                if not value or len(value)>160: raise ValueError('Введите название длиной до 160 символов.')
                rows = await run(repository.find_classes,kind,value,draft['occupation_ids'])
                if not rows and kind == 'occupation':
                    await specialty_prompt(message,retry=True)
                    return
                choices = [[button(row['name'][:50],f"choose:{kind}:{row['id']}")] for row in rows[:10]]
                if kind == 'occupation':
                    choices.append([button('Другая специальность','edit:occupation')])
                choices.append([button('Назад','filter:edit' if state['active_filter_id'] else 'home')])
                prompt = ('Выберите подходящий вариант.' if rows else 'Совпадений нет. Попробуйте другое название.')
                if rows and kind == 'occupation':
                    prompt += '\n\n'+SPECIALTY_HINT
                await ui.menu(message,prompt,reply_markup=keyboard(choices))
            elif kind == 'salary':
                number = int(value.replace(' ',''))
                if not 0 <= number <= 1000000000: raise ValueError('Введите сумму от 0 до 1 000 000 000.')
                draft.update(salary_min=number,currency=draft['currency'] or 'RUB',
                             salary_period=draft['salary_period'] or 'month')
                await run(clients.draft,user,draft)
                await filter_menu(message,user)
            elif kind == 'name':
                await run(clients.rename_filter,user,value); await filter_menu(message,user)
            else:
                await home(message,user)
        except (ValueError,PermissionError,TypeError) as exc:
            log_error(logger,'Telegram input rejected',exc,level=logging.WARNING)
            await ui.menu(message,str(exc) or 'Не удалось обработать ответ.',reply_markup=keyboard([[button('Назад','filter:edit')]]))

    @router.message()
    async def other_input(message):
        if not private(message,message.from_user):
            return
        await ui.menu(message,'Пожалуйста, используйте кнопки меню.',reply_markup=keyboard([[button('Главное меню','home')]]))

    return router
