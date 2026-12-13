from __future__ import annotations

import asyncio
import base64
import hmac
import os
import secrets
import tempfile
import traceback
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path
from typing import Literal

from anyio import CancelScope
from fastapi import FastAPI, HTTPException, Request, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.middleware.gzip import GZipMiddleware

from . import backup_archive
from .common import ConflictError, DomainError, now, today, wire
from .service import Service
from .store import SCHEMA, Store
from .api_models import PortfolioRequest, EventRequest, AllocationRequest, NoteRequest, NoteMutationRequest, NoteDetail, NotePage, NoteDeletion, TransactionDetail, CancelRequest, TransactionPage, TransactionRow, SyncRequest
from .api_models import PlanCheck, AllocationResult, ReinvestmentEstimate, EventPreview, EventDeletionPreview, DividendReviewRequest, DividendReviewResult
from .api_models import (HoldingLabelRequest, PurchasePlanRequest, PurchasePlanDeletionRequest,
                         PurchasePlanDeletionPreview, PurchasePlanDeletionResult)
from .api_models import InstrumentDetail, InstrumentNameRequest, DashboardResponse, PortfolioOverviewResponse
from .research.metrics import PRIMARY_VALUATIONS, VALUATION_GROUPS

from .environment import LABELS, LedgerProcessLock, claim_environment, cookie_name, workspace_for
from .version import VERSION, NAME, release_info

from .family_api import NotificationCommand
from .family_domain import REMINDER_WINDOW

ROOT = Path(__file__).resolve().parent.parent


class BackupDownloadResponse(FileResponse):
    def __init__(self, archive, finish):
        self.finish = finish
        super().__init__(archive, media_type='application/zip',
                         filename=f'portfolio-backup-{today()}.zip',
                         headers={'Content-Encoding': 'identity'})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                await run_in_threadpool(self.finish, self.path)


def create_app(data_dir=None, *, testing=False, auto_sync=True, frontend_directory=None, environment=None,
               read_only=False, deployment_guard_path=None):
    environment = environment or 'dev'
    if testing and data_dir is None:
        raise DomainError('合成测试须显式指定独立数据目录')
    directory = Path(data_dir or os.environ.get('PORTFOLIO_DATA_DIR') or workspace_for(ROOT) / 'local/dev/data')
    directory = claim_environment(directory, environment)
    session_cookie = cookie_name(directory, environment)
    store = Store(directory)
    service = Service(store)
    from .family_api import family_router
    household_router, household_notifications = family_router(store, environment)
    from .reminders import ReminderService
    reminder_service = ReminderService(store, household_notifications)
    csrf = secrets.token_urlsafe(32)
    session = secrets.token_urlsafe(32)
    instance = secrets.token_hex(16)
    guard_path = Path(deployment_guard_path) if deployment_guard_path is not None else None

    def writes_blocked():
        return read_only or (guard_path is not None and guard_path.exists())

    @contextmanager
    def backup_write_access():
        blocked = HTTPException(status_code=503, detail='只读验收或部署期间暂不接受备份导出')
        with store.lock, ExitStack() as locks:
            if writes_blocked():
                raise blocked
            if guard_path is not None:
                try:
                    locks.enter_context(LedgerProcessLock(guard_path.parent))
                except DomainError:
                    raise blocked from None
            if writes_blocked():
                raise blocked
            yield

    def finish_backup_download(path):
        try:
            with backup_write_access():
                service.finish_backup_download(path)
        except HTTPException:
            service.finish_backup_download(path, prune=False)

    from .research.service import ResearchService
    from .research.api import router as research_router
    research = ResearchService(store, service, lambda: not writes_blocked())

    @asynccontextmanager
    async def lifespan(app):
        if writes_blocked():
            # Deployment acceptance exposes reads only; no background job,
            # notification or recovery task may write during the comparison.
            yield
            return
        store.recover_jobs()
        research.recover(resume=auto_sync)
        if auto_sync: research.tick(trigger='startup')
        async def clock():
            while True:
                await asyncio.sleep(45)
                if not writes_blocked():
                    try:await asyncio.to_thread(research.tick)
                    except Exception:
                        import logging
                        logging.getLogger(__name__).exception('公共数据调度检查失败，下一轮重试')
        async def notification_clock():
            while True:
                if not writes_blocked():
                    await asyncio.to_thread(household_notifications.reconcile)
                await asyncio.sleep(5)
        notification_task = asyncio.create_task(notification_clock())
        task = asyncio.create_task(clock()) if auto_sync else None
        try: yield
        finally:
            await asyncio.to_thread(research.shutdown)
            notification_task.cancel()
            try: await notification_task
            except asyncio.CancelledError: pass
            if task:
                task.cancel()
                try: await task
                except asyncio.CancelledError: pass

    app = FastAPI(title='知行财富 · 本地API', version=VERSION, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url='/api/openapi.json',
                  description='本机单用户投资账本。AI 客户端与界面共用服务。先 GET /api/bootstrap 获取会话与 revision；写入带 Cookie 和 X-CSRF-Token。金额为十进制字符串，收益率为比例，未知为 null。核心写入可携带 expected_revision 进行原子并发校验。详见 /api/guide。')
    app.state.service = service; app.state.store = store; app.state.instance = instance
    app.state.research = research
    app.include_router(household_router)
    app.include_router(research_router(research))
    from .waterlevel.api import router as waterlevel_router
    app.include_router(waterlevel_router(research.waterlevel, auto_sync=auto_sync))
    app.add_middleware(GZipMiddleware, minimum_size=2000, compresslevel=4)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=['127.0.0.1', 'localhost'] + (['testserver'] if testing else []))

    @app.middleware('http')
    async def local_guard(request: Request, call_next):
        if writes_blocked() and request.url.path.startswith('/api/') and request.method not in ('GET', 'HEAD', 'OPTIONS'):
            return JSONResponse({'error': '版本正在只读验收或部署已阻断，暂不接受业务写入'}, status_code=503)
        origin = request.headers.get('origin')
        if origin:
            from urllib.parse import urlparse
            parsed = urlparse(origin)
            if parsed.hostname not in ('127.0.0.1', 'localhost') or origin.rstrip('/') != str(request.base_url).rstrip('/'):
                return JSONResponse({'error': '仅允许本机同源页面访问'}, status_code=403)
        if request.url.path.startswith('/api/') and request.method not in ('GET', 'HEAD', 'OPTIONS'):
            token = request.headers.get('x-csrf-token', '')
            cookie = request.cookies.get(session_cookie, '')
            if not hmac.compare_digest(token, csrf) or not hmac.compare_digest(cookie, session):
                return JSONResponse({'error': '会话校验失败，请刷新页面后重试'}, status_code=403)
        try:
            response = await call_next(request)
        except DomainError as exc:
            return JSONResponse({'error': str(exc)}, status_code=422)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'"
        if request.url.path.startswith('/api/'): response.headers['Cache-Control'] = 'no-store'
        return response

    @app.exception_handler(DomainError)
    async def domain_error(request, exc):
        return JSONResponse({'error': str(exc)}, status_code=409 if isinstance(exc, ConflictError) else 422)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        details = [{'field': '.'.join(map(str, e['loc'])), 'message': e['msg']} for e in exc.errors()]
        return JSONResponse({'error': '；'.join(f"{e['field']}: {e['message']}" for e in details), 'detail': details}, status_code=422)

    @app.exception_handler(Exception)
    async def unexpected(request, exc):
        traceback.print_exception(exc)
        return JSONResponse({'error': '操作未完成；原账本事务已回滚。请查看本地运行日志。'}, status_code=500)

    def reply(value): return JSONResponse(wire(value))

    @app.get('/api/health')
    def health():
        return {'ok': True, 'application': 'portfolio-journal', 'version': VERSION, 'environment': environment, 'schema': SCHEMA, 'release': release_info(), 'root': str(ROOT), 'data_directory':str(store.directory), 'instance': instance, 'read_only': writes_blocked(),
                'synthetic_fixture': environment == 'dev' and (directory / '.synthetic-fixture').is_file()}

    @app.get('/api/bootstrap')
    def bootstrap():
        response = reply(dict(service.bootstrap(), csrf_token=csrf, environment=environment, environment_label=LABELS[environment], schema=SCHEMA))
        response.set_cookie(session_cookie, session, httponly=True, samesite='strict', path='/')
        return response

    @app.get('/api/guide', include_in_schema=False)
    def api_guide():
        return FileResponse(ROOT / 'docs' / 'api.md', media_type='text/plain; charset=utf-8')

    @app.get('/api/reminders', description=REMINDER_WINDOW)
    def reminders(): return reminder_service.read()

    @app.get('/api/notifications', description='系统最多登记最近一条通知；同一时刻合并。selected_count为本条包含的提醒数，deferred_count为等待后续排程数，不计入missing_count。后续排程需本机服务运行，排程不等于已送达。')
    def notification_status(): return household_notifications.status()

    @app.post('/api/notifications')
    def notification_action(command: NotificationCommand): return household_notifications.action(command.action)

    @app.get('/api/capabilities')
    def capabilities():
        return {'api_version': VERSION, 'openapi': '/api/openapi.json', 'guide': '/api/guide',
                'skills': ['zhixing-assets', 'zhixing-portfolios', 'zhixing-notes', 'zhixing-research', 'zhixing-convertible', 'zhixing-trade-management'],
                'authentication': {'bootstrap': '/api/bootstrap', 'cookie': session_cookie, 'header': 'X-CSRF-Token'},
                'concurrency': {'field': 'expected_revision', 'conflict_status': 409,
                                'domains': {'ledger': {'field': 'expected_revision', 'read': '/api/bootstrap'},
                                            'research': {'field': 'expected_research_revision', 'read': '/api/research/revision'},
                                            'settings': {'field': 'expected_settings_revision', 'read': '/api/settings/data-updates'}},
                                'operations': ['portfolios', 'allocations', 'holding_labels', 'purchase_plans', 'events', 'investment_notes', 'dividend_confirm', 'dividend_review', 'family']},
                'portfolios': {'create': '/api/portfolios', 'edit': '/api/portfolios/{portfolio_id}',
                               'description': {'max_length': 10000, 'format': 'plain text; preserve newlines',
                                               'omitted_or_null': 'preserve', 'empty_string': 'clear'},
                               'preview': 'review the current values and proposed changes; no dedicated preview endpoint'},
                'research': {'resolve':'/api/research/indices/resolve','indices':'/api/research/indices','detail':'/api/research/indices/{id}',
                             'index_list': {'method':'mcw', 'page_size':20, 'basis':'price',
                                            'valuation_group':['all', *VALUATION_GROUPS], 'valuation_metrics':list(PRIMARY_VALUATIONS),
                                            'valuation_position':{'windows':[5,10], 'dividend_yield':'1 - raw rank',
                                                                  'grades':{'low':'<=0.2','fair_low':'(0.2,0.5]',
                                                                            'fair_high':'(0.5,0.8)','high':'>=0.8'}},
                                            'changes':['annual','ytd','monthly','daily'],
                                            'sort_by':['annual_1','annual_2','annual_3','ytd','monthly','daily'],
                                            'sort_direction':['asc','desc'], 'sort_missing':'last'},
                             'catalog':'/api/research/catalog','collection_preview':'/api/research/collection/preview',
                             'collection':{'path':'/api/research/collection','method':'PUT','revision':'expected_research_revision',
                                           'primary_valuation':list(PRIMARY_VALUATIONS),
                                           'validate_new':'lixinger_identity_and_price',
                                           'validate_new_catalog_overseas':'official_identity_and_price',
                                           'verified_price_source_field':'verified_price_source',
                                           'enqueue':'full_sync_on_first_save','job_field':'job_id'},
                             'source_check':'/api/research/indices/{id}/source-check','studio':'/api/research/indices/{id}/studio','versions':'/api/research/indices/{id}/versions',
                             'studio_features':['valuation_curve','ranks','funds','volatility','concentration'],
                             'retired_features':['return_backtest','index_overlap'],
                             'financial_periods':['annual','first_quarter','half_year','third_quarter'],
                             'local_credentials':{'location':'research_data_management','manual_collection':'initial_sync_on_add_then_explicit_update', 'status':'/api/settings/lixinger','token_entry':'user_local_UI_only','never_read_token':True,'local_request_limit':None,'request_counts':'cumulative_attempts_not_provider_balance'},
                             'parts':['series','constituents','financials','sources'],'scenarios':'/api/research/indices/{id}/scenarios',
                             'projection': '/api/research/indices/{id}/{part}',
                             'scenario': {'method': 'POST', 'read_only': True, 'cli': 'scenario INDEX_ID REQUEST.json',
                                          'required_context': ['analysis_id', 'accept_fixed_basket_assumption'],
                                          'basis': 'same-date positive price and overall/mcw valuation; explicit uniform price and earnings/book-value scaling, fixed constituents/shares/weights/divisor; no total-return mapping'},
                             'revision_field':'expected_research_revision','request_id_required':False,'scope':'verified index registry including cross-market families; consult module_status; no name or prefix guessing',
                             'windows':[0,3,5,10],'bases':['price','total_return'],'valuation_methods':['mcw','ew','ewpvo','median'],'legacy_read_methods':['overall','arithmetic'],
                             'detail_fields':['scenario_metrics','scenario_assumption','scenario_unavailable_reason','module_status','changes','top10_weight','companies','financials','daily_series','valuation','drawdown','sources','collection','index_financials','market_activity'],
                             'moving_averages':[51,120,250,850],'scenario_reference_windows':[3,5,10],'high_date_policy':'latest_equal_high','method_version':'index-studio-4','missing':'null with status; UI -'},
                'market_waterlevel': {
                    'read': '/api/market-waterlevel', 'facts': '/api/market-waterlevel/facts',
                    'revision': '/api/market-waterlevel/revision', 'sources': '/api/market-waterlevel/sources',
                    'methods': ['mcw', 'ew', 'ewpvo', 'median'], 'windows': [5, 10], 'chart_windows': [5, 10, 'all'],
                    'comparisons': 'Lixinger A-share all index 1000002 PE/PB by selected method, complete-month means, normalized SSE/SZSE composites; bond inverse on PE',
                    'market_activity': {'groups':['margin_balances','market_turnover'], 'unit':'CNY',
                                        'history':'/api/market-waterlevel/activity', 'frequency':'daily',
                                        'series':['margin_balance','sh_margin_balance','sz_margin_balance','a_share_turnover'],
                                        'scored':False},
                    'settings': '/api/market-waterlevel/settings', 'settings_revision': 'expected_settings_revision',
                    'updates': '/api/market-waterlevel/updates', 'update_scope': 'market',
                    'update_fields': ['groups', 'indices', 'full', 'request_id'],
                    'snapshots': '/api/market-waterlevel/snapshots',
                    'freeze_context': ['analysis_id', 'method', 'asof', 'expected_research_revision'],
                    'export': '/api/market-waterlevel/snapshots/{id}/export',
                    'model_commentary': 'read versioned facts; UI and export contain deterministic rule summaries only',
                    'score': 'fixed index mcw and full-market median factors; inverse sovereign yield and credit spread; category medians',
                    'percentile': 'strict less-than, current included in denominator, complete 5/10 year span',
                    'mean': '60/120 consecutive completed months, monthly last observation, no fill',
                    'cadence': 'weekly and manual', 'schedule': research.waterlevel.schedule(auto_sync),
                    'historical_asof': 'truncate currently available revisions, not point-in-time knowledge',
                },
                'instrument_price_history':{'start':'six calendar months before earliest purchase; shared cache uses earliest purchase across portfolios','detail_field':'price_history_start','backfill':'next quote update backfills missing requested range once; subsequent updates are incremental'},
                'data_updates': {'settings':'/api/settings/data-updates','run':'/api/data-updates/run','jobs':'/api/data-updates/jobs',
                                 'job': '/api/data-updates/jobs/{job_id}', 'history':'/api/data-updates/history', 'history_limit':5, 'request_id_required': True,
                                 'history_areas':['portfolio','research'],
                                 'market_resources':'Use market_waterlevel.sources to discover the exact group and optional series',
                                 'current_index': {'targets':'one exact index ID','full_reconciliation_field':'full','scopes':['index_prices','memberships','valuations','financials'],'subscribed_modules_only':True,
                                                   'source_resources':'collection.resources on index detail',
                                                   'cutoffs':'completed trading day for prices; today for published information; inspect actual module dates'},
                                 'revision_field':'expected_settings_revision','scopes':['quotes','fx','index_prices','memberships','valuations','financials','market'],
                                 'retry':'unknown outcome: read back and preserve original request_id/payload; confirmed failed resource: submit a new request_id with the exact failed item.resource',
                                 'execution':'market indicators have a Friday schedule and manual updates; independent index updates are manual after initial collection'},
                'investment_summary': {'read': '/api/portfolios/{portfolio_id}/dashboard?view=summary',
                                       'field': 'capital_summary', 'cumulative_input': 'cost',
                                       'cumulative_input_basis': '历次买入及红利再投含费税成本累计；不扣卖出与分红，再投非新增个人本金',
                                       'net_input':'invested_amount', 'net_input_basis':'实际买入支出及相关费用－已到账卖出净回款－已到账现金分红；红利再投内部抵消，利息单列',
                                       'remaining_budget':'planned_amount - invested_amount', 'account_cash':'account_available_cash',
                                       'current_holding_profit':'holding_profit', 'current_holding_profit_basis':'剩余份额市值－剩余含买入费税的记账成本（锁定交易汇率）；移动平均成本；不含已卖出和分红',
                                       'current_holding_return':'holding_return', 'current_holding_return_basis':'持仓收益÷剩余含费税记账成本；无持仓、成本非正或未知时为null',
                                       'realized_sales':'realized_sale_profit',
                                       'dividend_components': ['profit_breakdown.cash_dividends_net','profit_breakdown.reinvested_dividends_net'],
                                       'dividend_total': 'profit_breakdown.dividends_net',
                                       'unpaid_dividends': '已确认应收计入分红收益，到账前不属于已回收现金'},
                'purchase_plans': {'preview':'/api/portfolios/{portfolio_id}/purchase-plans/preview',
                                   'write':'/api/portfolios/{portfolio_id}/purchase-plans', 'expected_revision_required':True,
                                   'deletion_preview':'/api/portfolios/{portfolio_id}/purchase-plans/{instrument_id}/deletion-preview',
                                   'delete':'/api/portfolios/{portfolio_id}/purchase-plans/{instrument_id}',
                                   'cash_effect':'none; no event or reserve created', 'target_pct':'percentage of total budget'},
                'allocation_analysis': {'read':'/api/portfolios/{portfolio_id}/allocation-analysis',
                                        'levels':['scope','direction','detail','instrument'],
                                        'filters':['scope','direction','detail','asset_class','instrument_id','status'],
                                        'bases':'target and net input / whole portfolio budget; market value / whole portfolio assets; filtering never rebases'},
                'holding_analysis': {'read': '/api/portfolios/{portfolio_id}/holding-analysis?basis=holdings',
                                     'bases': ['holdings', 'assets'], 'current_only': True,
                                     'labels': '/api/portfolios/{portfolio_id}/instruments/{instrument_id}/labels',
                                     'expected_revision_required': True, 'levels': ['scope', 'direction', 'detail'],
                                     'cardinality': 'one path per portfolio instrument; no duplicated values'},
                'family': {'label': '资产分析', 'read': '/api/family/overview',
                           'catalog': '/api/family/catalog', 'bounds':'/api/family/bounds', 'command_schema': '/api/family/command-schema',
                           'recommended_operations': ['item','valuation','links','unlink','income','expense_plan','expense_month','archive','restore'],
                           'comparison': {'summary_default': 'month', 'summary_baseline': 'previous_period_end', 'history_curve': 'previous',
                                          'history_options': ['previous', 'year_start', 'yoy']},
                           'skills': ['zhixing-assets','zhixing-portfolios','zhixing-notes'], 'history': '/api/family/history',
                           'preview': '/api/family/preview', 'write': '/api/family/commands',
                           'expected_revision_required': True, 'portfolio_link': 'read-only; excludes unused budget',
                           'notifications': '/api/notifications',
                           'notification_scheduling': {'mode': 'single_next', 'max_pending': 1,
                                                       'same_time': 'combined', 'continuation_requires_service': True}, 'schema': SCHEMA,
                           'cashflow': '/api/family/cashflow?year=YYYY',
                           'savings_basis':'only confirmed matched months; (sum income - sum actual expense) / sum income; zero or missing income yields null; actual replaces plan',
                           'income': '/api/family/income', 'income_summary': {'field': 'summary', 'groups': ['salary','rent','fund','custom'], 'shares': '0–1; null when total is unknown or nonpositive'}, 'history_default_comparison': 'previous', 'summary': '/api/family/summary', 'recurring_payments': True,
                           'portfolio_operations': ['links', 'unlink'], 'receivables': True},
                'reminders': {'read': '/api/reminders', 'scope': 'system', 'providers': ['family','dividend','portfolio','sync','system'],
                              'family_window': REMINDER_WINDOW},
                'pagination': {'endpoint': '/api/portfolios/{portfolio_id}/transactions', 'page_size': 20, 'max_page_size': 100,
                               'filters': ['instrument_id', 'kind', 'market', 'asset_class', 'region'],
                               'sort': ['date desc', 'sequence desc', 'id desc'], 'tag_basis': 'current portfolio allocation'},
                'portfolio_overview': {'endpoint': '/api/portfolios/overview', 'scope': 'all portfolios, including archived',
                                       'market_value_field': 'market_value',
                                       'windows': ['year_to_date', 'month_to_date', 'latest_trading_day']},
                'dashboard': {'endpoint': '/api/portfolios/{portfolio_id}/dashboard', 'default_view': 'full',
                              'views': {'full': 'summary plus historical curves, calendar and periods',
                                        'summary': 'same current financial values without historical projections'}},
                'numbers': 'decimal strings; rates are ratios except *_pct percentages; unknown values are null',
                'plan_funding': {'check_endpoint': '/api/portfolios/{portfolio_id}/instruments/{instrument_id}/plan-check?target_pct=50',
                                 'dashboard_field': 'plan_funding', 'shortfall_blocks_save': False,
                                 'allocation_fields': ['total_target_pct', 'total_target_amount', 'unallocated_target_pct', 'unallocated_target_amount'],
                                 'allocation_basis': 'total budget; negative unallocated values mean over-allocation, separate from cash shortfall'},
                'instrument_market_changes': {'endpoint': '/api/portfolios/{portfolio_id}/instruments/{instrument_id}',
                                              'field': 'market_changes', 'windows': ['daily', 'weekly'],
                                              'basis': 'same quote series; calendar week uses last close before Monday; null includes reason'},
                'forward_performance': {'endpoint': '/api/portfolios/{portfolio_id}/transactions/{event_id}',
                                        'months': [1, 3], 'basis': 'market series reference; separate from actual lot profit'},
                'investment_notes': {'endpoint': '/api/portfolios/{portfolio_id}/instruments/{instrument_id}/notes',
                                     'scope': ['portfolio_id', 'instrument_id'], 'body_storage': 'local Markdown files; DB stores paths only',
                                     'operations': ['list', 'read', 'create', 'edit', 'delete', 'undo_delete'],
                                     'expected_revision_required': True, 'included_in_full_backup': True},
                'instrument_name': {'read': '/api/bootstrap', 'write': '/api/instruments/{instrument_id}/name',
                                    'method': 'PUT', 'expected_revision_required': True, 'scope': 'global_instrument',
                                    'audit': '/api/revisions/instrument/{instrument_id}'},
                'event_kinds': ['BUY', 'SELL', 'DIVIDEND', 'REINVEST'], 'manual_prices': False,
                'event_deletion': {'preview': '/api/events/{event_id}/deletion-preview', 'preview_method': 'GET',
                                   'write': '/api/events/{event_id}', 'method': 'DELETE',
                                   'cascade_fields': ['cascade', 'event_ids', 'expected_revision', 'reason'],
                                   'shared_records': 'whole records listed explicitly; other purchase parents are retained',
                                   'audit_preserved': True, 'legacy_default': 'single event or transfer pair'},
                'corporate_actions': {'confirmation_kind': 'SPLIT', 'automatic_ledger_write': False,
                                      'cash_only_plans': 'full cash-only text including shareholder classes; cash amount conflicts remain review notes',
                                      'sync_recovery': 'latest successful corporate_actions item clears the same instrument sync reminder; retain job history',
                                      'pending_in': ['dashboard.todos', 'instrument_detail.todos'],
                                      'factor': 'new shares / old shares; 10 bonus 8 plus conversion 12 = 3',
                                      'cost_basis': 'preserve total cost; cash dividend and tax recorded separately',
                                      'effect_field': 'transactions[].facts.split; transaction_detail.facts.split',
                                      'preview_changes': 'split_changes: before/after quantities and remaining lots for affected SPLIT records',
                                      'backfill': 'replay remaining lots before ex-date; retain confirmed event; never confirm again for backfills',
                                      'duplicate_policy': 'one new SPLIT per portfolio/instrument/date; correct the existing event',
                                      'notice_link': 'source_split_id; date/factor mismatch reopens verify_split on the original event',
                                      'reference_price': 'prefer adjusted stock series; valuation uses raw prices and confirmed shares'},
                'reinvestment_estimate': {'endpoint': '/api/portfolios/{portfolio_id}/instruments/{instrument_id}/reinvestment-estimate',
                                         'query': ['date', 'gross_amount'], 'market': 'FUND', 'exact_date': True,
                                         'quantity_decimals': 2, 'rounding': 'ROUND_HALF_UP', 'read_only': True},
                'dividend_review': {'read': '/api/portfolios/{portfolio_id}/dividends',
                                    'write': '/api/dividends/{notice_id}/review', 'method': 'POST', 'mode': 'keep_recorded',
                                    'expected_revision_required': True, 'event_write': False,
                                    'receipt_binding': 'scoped decision.event_id; date corrections review the original event',
                                    'basis_lifetime': 'last explicit notice confirm/review; receipt edits never revert it',
                                    'unknown_entitlement': 'a known quantity becoming null requires review',
                                    'audit': '/api/revisions/dividend_decision/{decision_id}',
                                    'reviewed_hk_yahoo_hkd_rate': 'two Yahoo HKD references do not reopen an explicitly kept receipt on rate alone',
                                    'reviewed_hk_usd_declaration': 'match a retained HKD receipt to the first audited USD declaration by ex-date, actual pay date and corroborating HKD references; later changes reopen review',
                                    'yahoo_reference_tolerance': {'relative': '0.0001', 'per_share_absolute': '0.005',
                                                                 'both_required': True, 'anchor': 'last reviewed basis'},
                                    'entitlement_tolerance': 'none; quantity, dates, currency and split factors compare exactly'},
                'listed_fund_dividend_sync': {'markets': ['SH', 'SZ'], 'types': ['etf', 'lof'],
                                              'row_check': 'same fund code and exact ex-date cash dividend marker in NAV history',
                                              'withdrawal': 'notice absent from current dividend table and exact-day NAV explicitly has no marker; preserve receipts and audit'},
                'off_exchange_fund_dividend_sync': {'markets': ['FUND'], 'types': ['fund'],
                                                    'row_check': 'same fund code and exact ex-date cash dividend marker in NAV history',
                                                    'withdrawal': 'preserve cached notices during sync; no automatic withdrawal'},
                'storage': {'schema': SCHEMA, 'prices': 'skip identical latest automatic quote; preserve changed versions',
                            'jobs_visible': 5, 'jobs_total_retained': 20, 'jobs_finished_retained': 20, 'jobs_running_retained': True,
                            'automatic_backup_dates_retained': 30,
                            'max_full_backup_bytes': backup_archive.MAX_BACKUP_BYTES},
                'write_workflow': 'read → preview or display exact changes → confirm intent → write with original domain revision/request_id → read back',
                'idempotency': 'No automatic mutation retry. Ledger/settings commits make their original revision stale. Research creation and data updates replay the same request_id and payload; a changed payload conflicts.'}

    @app.get('/api/reference-rate')
    def reference_rate(currency: str, date: str):
        from .common import currency as valid_currency, day, today
        from .ledger import Market
        c=valid_currency(currency); d=day(date)
        if d>today(): raise DomainError('交易汇率日期不能在未来')
        result={'currency':c,'rate':'1','date':str(d),'source':'CNY'} if c=='CNY' else Market(store.state()).fx_series[c].at(d)
        return reply({'reference':result,'note':'不使用全局区间估值覆盖；确认后随交易锁定'})

    @app.post('/api/portfolios')
    def create_portfolio(payload: PortfolioRequest):
        payload = payload.model_dump(exclude_unset=True)
        value=service.save_portfolio(payload)
        if auto_sync and value.get('benchmark_id'):research.updates.after_write(value['benchmark_id'],trigger='portfolio_create')
        return reply(value)

    @app.put('/api/portfolios/{portfolio_id}')
    def edit_portfolio(portfolio_id: str, payload: PortfolioRequest):
        payload = payload.model_dump(exclude_unset=True)
        value=service.save_portfolio(payload, portfolio_id)
        if auto_sync and value.get('benchmark_id'):research.updates.after_write(value['benchmark_id'],trigger='portfolio_edit')
        return reply(value)

    @app.post('/api/instruments')
    def create_instrument(payload: dict): return reply(service.save_instrument(payload))

    @app.put('/api/instruments/{instrument_id}/name', summary='只更新已有标的的全局显示名称',
             responses={409: {'description': '账本已变化，本次未写入'},
                        422: {'description': '标的不存在、不可更名或请求无效'}})
    def rename_instrument(instrument_id: str, payload: InstrumentNameRequest):
        return reply(service.rename_instrument(instrument_id, payload.model_dump()))

    @app.put('/api/portfolios/{portfolio_id}/instruments/{instrument_id}', response_model=AllocationResult)
    def allocation(portfolio_id: str, instrument_id: str, payload: AllocationRequest):
        payload = payload.model_dump(exclude_unset=True)
        return reply(service.attach_instrument(portfolio_id, instrument_id, payload))

    @app.post('/api/portfolios/{portfolio_id}/purchase-plans/preview', summary='预览计划买入：建档、目标与标签，无交易和现金变化')
    def preview_purchase_plan(portfolio_id: str, payload: PurchasePlanRequest):
        from .allocation_planning import purchase_plan
        return reply(purchase_plan(service, portfolio_id, payload.model_dump(exclude_unset=True), preview=True))

    @app.post('/api/portfolios/{portfolio_id}/purchase-plans', summary='按原revision原子保存计划买入；保存后按正式标的ID回读')
    def create_purchase_plan(portfolio_id: str, payload: PurchasePlanRequest):
        from .allocation_planning import purchase_plan
        return reply(purchase_plan(service, portfolio_id, payload.model_dump(exclude_unset=True)))

    @app.get('/api/portfolios/{portfolio_id}/purchase-plans/{instrument_id}/deletion-preview',
             response_model=PurchasePlanDeletionPreview, summary='只读核对未买入计划、关联标签及删除资格')
    def purchase_plan_deletion_preview(portfolio_id: str, instrument_id: str):
        from .allocation_planning import preview_purchase_plan_deletion
        return reply(preview_purchase_plan_deletion(service, portfolio_id, instrument_id))

    @app.delete('/api/portfolios/{portfolio_id}/purchase-plans/{instrument_id}',
                response_model=PurchasePlanDeletionResult, summary='按原revision删除未买入计划及其组合关联与标签')
    def remove_purchase_plan(portfolio_id: str, instrument_id: str, payload: PurchasePlanDeletionRequest):
        from .allocation_planning import delete_purchase_plan
        return reply(delete_purchase_plan(service, portfolio_id, instrument_id, payload.expected_revision))

    @app.get('/api/portfolios/{portfolio_id}/allocation-analysis', summary='按一级、二级、三级标签或具体标的盘点配置；分母始终为整个组合')
    def allocation_analysis(portfolio_id: str, level: Literal['scope','direction','detail','instrument']='scope',
                            scope: str='', direction: str='', detail: str='', asset_class: str='', instrument_id: str='',
                            status: Literal['all','incomplete','over','unplanned','planned']='all', sort: Literal['gap','name']='gap'):
        return reply(service.allocation_analysis(portfolio_id, level, scope, direction, detail, asset_class, status, sort, instrument_id=instrument_id))

    @app.get('/api/portfolios/{portfolio_id}/label-options', summary='添加计划买入前读取标签选项与revision')
    def label_options(portfolio_id: str):
        state = service.store.state(); service.portfolio(state, portfolio_id)
        return reply(dict(options=service.holding_analysis.options(state, portfolio_id), revision=state['revision']))

    @app.get('/api/portfolios/{portfolio_id}/holding-analysis', summary='当前持仓层级分布；不含历史标签回看')
    def holding_analysis(portfolio_id: str, basis: Literal['holdings', 'assets'] = 'holdings'):
        return reply(service.holding_analysis.report(portfolio_id, basis))

    @app.get('/api/portfolios/{portfolio_id}/instruments/{instrument_id}/labels', summary='当前组合同标的标签、可选方向及原revision')
    def holding_labels(portfolio_id: str, instrument_id: str):
        return reply(service.holding_analysis.read(portfolio_id, instrument_id))

    @app.put('/api/portfolios/{portfolio_id}/instruments/{instrument_id}/labels', summary='原revision保存当前持仓标签；不修改计划与流水')
    def save_holding_labels(portfolio_id: str, instrument_id: str, payload: HoldingLabelRequest):
        return reply(service.holding_analysis.put(portfolio_id, instrument_id, payload.model_dump()))

    @app.get('/api/portfolios/{portfolio_id}/instruments/{instrument_id}/plan-check', response_model=PlanCheck)
    def plan_check(portfolio_id: str, instrument_id: str, target_pct: str):
        return reply(service.check_plan(portfolio_id, instrument_id, target_pct))

    @app.get('/api/portfolios/overview', response_model=PortfolioOverviewResponse, summary='全部组合收益总览',
             description='合计所有组合（含归档）的持仓市值与投资收益，另返回账面总资产。期间涨跌使用累计投资收益差额，合并实际投资现金流计算 XIRR。仅使用本机账本和行情缓存。')
    def portfolio_overview(): return service.portfolio_overview()

    @app.get('/api/portfolios/{portfolio_id}/dashboard', response_model=DashboardResponse, response_model_exclude_unset=True)
    def dashboard(portfolio_id: str, start: str | None = None, end: str | None = None,
                  grain: Literal['day', 'week', 'month', 'year'] = 'month', view: Literal['full', 'summary'] = 'full'):
        return reply(service.dashboard(portfolio_id, start=start, end=end, grain=grain, view=view))

    @app.get('/api/portfolios/{portfolio_id}/instruments/{instrument_id}', response_model=InstrumentDetail,
             summary='标的详情与最近交易日、本自然周行情涨跌幅；行情参考独立于实际投资收益')
    def detail(portfolio_id: str, instrument_id: str): return reply(service.instrument_detail(portfolio_id, instrument_id))

    @app.get('/api/portfolios/{portfolio_id}/instruments/{instrument_id}/notes', response_model=NotePage,
             summary='只读取本组合、本标的笔记；按发布时间倒序分页')
    def notes(portfolio_id: str, instrument_id: str, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=100)):
        return service.notes.list(portfolio_id, instrument_id, page=page, page_size=page_size)

    @app.get('/api/portfolios/{portfolio_id}/instruments/{instrument_id}/notes/{note_id}', response_model=NoteDetail)
    def note(portfolio_id: str, instrument_id: str, note_id: str):
        return service.notes.get(portfolio_id, instrument_id, note_id)

    @app.post('/api/portfolios/{portfolio_id}/instruments/{instrument_id}/notes', response_model=NoteDetail)
    def create_note(portfolio_id: str, instrument_id: str, payload: NoteRequest):
        return service.notes.save(portfolio_id, instrument_id, payload.model_dump())

    @app.put('/api/portfolios/{portfolio_id}/instruments/{instrument_id}/notes/{note_id}', response_model=NoteDetail)
    def edit_note(portfolio_id: str, instrument_id: str, note_id: str, payload: NoteRequest):
        return service.notes.save(portfolio_id, instrument_id, payload.model_dump(), note_id)

    @app.delete('/api/portfolios/{portfolio_id}/instruments/{instrument_id}/notes/{note_id}', response_model=NoteDeletion)
    def delete_note(portfolio_id: str, instrument_id: str, note_id: str, payload: NoteMutationRequest):
        return service.notes.set_deleted(portfolio_id, instrument_id, note_id, deleted=True, expected_revision=payload.expected_revision)

    @app.post('/api/portfolios/{portfolio_id}/instruments/{instrument_id}/notes/{note_id}/restore', response_model=NoteDeletion, summary='撤销本组合、本标的一篇笔记的删除')
    def restore_note(portfolio_id: str, instrument_id: str, note_id: str, payload: NoteMutationRequest):
        return service.notes.set_deleted(portfolio_id, instrument_id, note_id, deleted=False, expected_revision=payload.expected_revision)

    @app.post('/api/events/preview', response_model=EventPreview)
    def preview(payload: EventRequest):
        payload = payload.model_dump(exclude_unset=True)
        return reply(service.preview_event(payload, payload.get('id')))

    @app.post('/api/events')
    def event(payload: EventRequest):
        payload = payload.model_dump(exclude_unset=True)
        value=service.save_event(payload)
        if auto_sync and value.get('instrument_id'):research.updates.after_write(value['instrument_id'],trigger='event_create')
        return reply(value)

    @app.put('/api/events/{event_id}')
    def edit_event(event_id: str, payload: EventRequest):
        payload = payload.model_dump(exclude_unset=True)
        value=service.save_event(payload,event_id)
        if auto_sync and value.get('instrument_id'):research.updates.after_write(value['instrument_id'],trigger='event_edit')
        return reply(value)

    @app.get('/api/events/{event_id}/deletion-preview', response_model=EventDeletionPreview, summary='只读预览关联删除清单及账务校验结果')
    def preview_deletion(event_id: str):
        return service.preview_deletion(event_id)

    @app.delete('/api/events/{event_id}')
    def delete_event(event_id: str, payload: CancelRequest):
        payload = payload.model_dump(exclude_unset=True)
        return reply(service.delete_event(event_id, payload.get('reason'), payload.get('expected_revision'),
                                          cascade=payload.get('cascade', False), event_ids=payload.get('event_ids')))

    @app.post('/api/reservations')
    def reserve(payload: dict): return reply(service.save_reservation(payload))

    @app.put('/api/reservations/{reservation_id}')
    def edit_reserve(reservation_id: str, payload: dict): return reply(service.save_reservation(payload, reservation_id))

    @app.get('/api/portfolios/{portfolio_id}/transactions', response_model=TransactionPage | list[TransactionRow],
             summary='读取本组合流水；显式page返回筛选分页对象，无参兼容全量数组')
    def transactions(request: Request, portfolio_id: str, instrument_id: str | None = None,
                     page: int | None = Query(None, ge=1), page_size: int = Query(20, ge=1, le=100),
                     market: str = 'ALL', asset_class: str = '', region: str = '', kind: str = ''):
        if 'tag' in request.query_params:
            raise DomainError('旧主题标签筛选已移除，请使用资产类别或地区筛选')
        if 'scope' in request.query_params:
            raise DomainError('交易复盘筛选已移除，请删除 scope 参数')
        # Unparameterized legacy reads remain compatible. All new clients use the paginated envelope.
        if page is None and (market, asset_class, region, kind) == ('ALL', '', '', ''):
            return reply(service.transaction_rows(portfolio_id, instrument_id))
        return reply(service.transaction_page(portfolio_id, instrument_id, page=page or 1, page_size=page_size,
                     market=market, asset_class=asset_class, region=region, kind=kind))

    @app.get('/api/portfolios/{portfolio_id}/transactions/{event_id}', response_model=TransactionDetail, response_model_exclude_unset=True, summary='本组合流水详情、真实收益、同标的买卖导航和修订记录')
    def transaction_detail(portfolio_id: str, event_id: str):
        return service.transaction_detail(portfolio_id, event_id)

    @app.get('/api/portfolios/{portfolio_id}/sale-lots')
    def sale_lots(portfolio_id:str,instrument_id:str,date:str,exclude_event_id:str|None=None,sequence:str|None=None):
        return reply(service.sale_lots(portfolio_id,instrument_id,date,exclude_event_id,sequence))

    @app.get('/api/portfolios/{portfolio_id}/dividends', description='返回有效公告及核对状态。已明确保留原流水的港股，Yahoo 港币参考值单独波动不重开核对；已撤下的公告不进入候选。')
    def dividend_candidates(portfolio_id:str,instrument_id:str|None=None):return reply(service.dividend_candidates(portfolio_id,instrument_id))

    @app.get('/api/portfolios/{portfolio_id}/instruments/{instrument_id}/reinvestment-estimate',
             response_model=ReinvestmentEstimate, summary='按同日场外基金单位净值估算再投份额；只读、不自动记账',
             responses={422: {'description': '组合/标的作用域不匹配、日期无效或在未来、再投总价非正或无效'}})
    def reinvestment_estimate(portfolio_id: str, instrument_id: str,
                              date: str = Query(description='再投净值归属日，YYYY-MM-DD'),
                              gross_amount: str = Query(description='不含手续费的再投总价，精确十进制字符串')):
        return service.reinvestment_estimate(portfolio_id, instrument_id, date, gross_amount)

    @app.post('/api/dividends/{notice_id}/confirm')
    def confirm_dividend(notice_id:str,payload:dict):return reply(service.confirm_dividend(notice_id,payload))

    @app.post('/api/dividends/{notice_id}/review', response_model=DividendReviewResult,
              responses={409:{'description':'读取后账本已变化；不写入'},422:{'description':'候选、原流水或核对依据不匹配；不写入'}})
    def review_dividend(notice_id:str,payload:DividendReviewRequest):
        result=service.review_dividend(notice_id,payload.model_dump())
        household_notifications.invalidate()
        return result

    @app.post('/api/dividends/{notice_id}/ignore')
    def ignore_dividend(notice_id:str,payload:dict):return reply(service.ignore_dividend(notice_id,payload))

    @app.post('/api/fx')
    def fx(payload: dict): return reply(service.save_fx(payload))

    @app.post('/api/sync', description='更新行情和公告缓存，不自动记账。场内和场外基金分红均按同代码、同除息日净值分红标记逐行校验，场外基金同步保留既有公告。corporate_actions 子项核验企业行动数据，失败不代表存在送转计划；纯现金方案的金额差异保留在 notes 和分红核对说明中。按同标的最新子项状态消除已恢复的同步提醒。')
    def sync(payload: SyncRequest): return reply(service.start_sync(payload.instrument_id, full=payload.full, trigger=payload.trigger))

    @app.get('/api/jobs', summary='最近20条同步任务', description='按启动时间倒序返回最多20条，界面展示最近5条；默认最多保存20条（含运行中），运行中任务不会被清理。启动时将上次中断任务标记失败。价格项saved/unchanged统计本次全部返回序列，count为标的主序列点数。')
    def jobs(): return reply({'jobs': store.jobs(), 'syncing': service.syncing})

    @app.get('/api/revisions/{entity}/{entity_id}')
    def revisions(entity: str, entity_id: str): return reply(service.revisions(entity, entity_id))

    @app.post('/api/transfers')
    def transfer(payload: dict): return reply(service.transfer(payload))

    @app.post('/api/csv/preview')
    def csv_preview(payload: dict): return reply(service.csv_preview(payload.get('text', ''), payload.get('category', 'events'), payload.get('portfolio_id'), payload.get('instrument_id')))

    @app.post('/api/csv/import')
    def csv_import(payload: dict):
        value=service.csv_import(payload.get('text', ''), payload.get('category', 'events'), payload.get('portfolio_id'), payload.get('instrument_id'))
        if auto_sync and value['imported'] and payload.get('category','events')=='events':research.updates.after_write(trigger='import')
        return reply(value)

    @app.get('/api/portfolios/{portfolio_id}/export.csv')
    def export_csv(portfolio_id: str):
        return Response(service.csv_export(portfolio_id), media_type='text/csv; charset=utf-8',
                        headers={'Content-Disposition': 'attachment; filename="portfolio-transactions.csv"'})

    @app.get('/api/backup', response_class=FileResponse, summary='导出完整备份ZIP，最大5 GiB',
             responses={200: {'content': {'application/zip': {}, 'application/json': {}}}})
    def backup(persist_only: bool = False):
        with backup_write_access():
            archive = service.export_backup(for_download=not persist_only)
            if persist_only:
                return JSONResponse({'backup': str(archive), 'sha256': backup_archive.file_sha256(archive)})
        return BackupDownloadResponse(archive, finish_backup_download)

    def restore_archive(content):
        with research.worker_lock, store.lock:
            if research.updating():
                raise DomainError('研究数据仍在更新，请结束后恢复备份')
            value = service.restore(content)
            research.cache.clear()
        household_notifications.invalidate()
        value['notifications'] = household_notifications.reconcile(True)
        return reply(value)

    @app.post('/api/restore', summary='恢复完整备份ZIP，最大5 GiB', openapi_extra={'requestBody': {
        'required': True,
        'content': {
            'application/zip': {'schema': {'type': 'string', 'format': 'binary'},
                                'description': '请求头 X-Confirm-Restore: RESTORE'},
            'application/json': {'schema': {'type': 'object', 'required': ['content', 'confirm'],
                'properties': {'content': {'type': 'string', 'format': 'byte'},
                               'confirm': {'type': 'string', 'const': 'RESTORE'}}}},
        },
    }})
    async def restore(request: Request):
        media_type = request.headers.get('content-type', '').partition(';')[0].strip().lower()
        if media_type == 'application/zip':
            if request.headers.get('x-confirm-restore') != 'RESTORE':
                raise DomainError('恢复备份需要明确确认')
            length = request.headers.get('content-length')
            if length is not None:
                if not length.isascii() or not length.isdecimal():
                    raise DomainError('备份ZIP请求长度无效')
                backup_archive.check_size(int(length), '备份ZIP')
            with tempfile.TemporaryDirectory(prefix='restore-upload-', dir=store.directory) as staging:
                path = Path(staging) / 'backup.zip'
                size = 0
                with path.open('xb') as target:
                    async for chunk in request.stream():
                        size += len(chunk)
                        backup_archive.check_size(size, '备份ZIP')
                        await run_in_threadpool(target.write, chunk)
                return await run_in_threadpool(restore_archive, path)

        try:
            payload = await request.json()
        except (ValueError, UnicodeDecodeError):
            raise DomainError('备份文件编码无效') from None
        if not isinstance(payload, dict) or payload.get('confirm') != 'RESTORE':
            raise DomainError('恢复备份需要明确确认')
        encoded = payload.get('content')
        if not isinstance(encoded, str):
            raise DomainError('备份文件编码无效')
        if len(encoded) > (backup_archive.MAX_BACKUP_BYTES + 2) // 3 * 4:
            raise DomainError('备份ZIP超过5 GiB')
        try:
            content = base64.b64decode(encoded, validate=True)
        except ValueError:
            raise DomainError('备份文件编码无效') from None
        return await run_in_threadpool(restore_archive, content)

    @app.get('/{path:path}')
    def frontend(path: str):
        if path.startswith('api/'):
            return JSONResponse({'error': '接口不存在'}, status_code=404)
        dist = Path(frontend_directory).resolve() if frontend_directory else (ROOT / 'frontend' / 'dist').resolve()
        candidate = (dist / path).resolve()
        if not candidate.is_relative_to(dist): return Response(status_code=404)
        if candidate.is_file(): return FileResponse(candidate)
        index = dist / 'index.html'
        if index.exists(): return FileResponse(index, headers={'Cache-Control': 'no-cache'})
        return JSONResponse({'error': '界面尚未构建，请先运行frontend目录的npm run build'}, status_code=503)

    return app
