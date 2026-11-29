from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from functools import cache
from pathlib import Path

from .common import CURRENCIES, DomainError, ONE, ZERO, currency, day, dec, ds, json_dumps, month_after, now, ratio, classification, canonical_region, today, wire
from .ledger import Ledger, Market, normalize_event, periods, split_notice_records, split_notice_confirmed
from . import backup_archive
from .store import SCHEMA, Store, cached_query
from .version import VERSION, NAME
from .notes import MAX_NOTE_BYTES, MAX_NOTES_BYTES, validate_path
from .investment_notes import InvestmentNotes
from .holding_analysis import HoldingAnalysis, label_map, resolve_labels, normalize_labels
from .event_deletion import deletion_plan
from .dividend_review import (CHANGE_LABELS, audited_hk_basis, audited_us_basis, hk_usd_declaration_matches,
                              overseas_review_history, reference_basis, review_changes)
from . import market
from . import dividends
from .sync_meta import TRIGGERS, trigger_metadata
from .instruments import BENCHMARKS, describe, identity
from .transactions import transaction_facts, split_effects
from .planning import plan_funding, plan_percentage
from .trade_windows import forward_performance
from .market_changes import instrument_market_changes
from .trade_analytics import lot_projection, instrument_projection, annual_summary, dividend_segments, target_path, investment_summary
from .portfolio_overview import portfolio_overview
from .family_domain import portfolio_snapshot


def uid(): return uuid.uuid4().hex


def running_days(portfolio):
    return max(0, (today() - day(portfolio['start_date'])).days + 1)


def event_fingerprint(record):
    canonical = {k: v for k, v in record.items() if k not in ('id', 'created_at', 'updated_at', 'sequence', 'change_reason', 'allow_duplicate', 'locked_base_amount', 'fingerprint', 'tags')}
    if 'region' in canonical:canonical['region']=canonical_region(canonical['region'])
    if canonical.get('record_date') is None:canonical.pop('record_date',None)
    if record['kind'] not in ('DIVIDEND', 'REINVEST'):
        canonical.pop('tax_known', None); canonical.pop('ex_date_known', None)
    return hashlib.sha256(json_dumps(canonical).encode()).hexdigest()


class Service:
    def __init__(self, store: Store):
        self.store = store
        self.holding_analysis = HoldingAnalysis(self)
        self.notes = InvestmentNotes(store)
        self.job_lock = threading.Lock()
        self.active_backup_downloads = set()
        self.syncing = False
        self.pending_sync = {}
        self.overseas_retries = {}
        self.overseas_outcomes = {}
        self.upgrade_budget_model()

    def upgrade_budget_model(self):
        """One reversible upgrade; original transaction JSON/IDs remain intact."""
        with self.store.connection() as db:
            marker=db.execute("SELECT value FROM meta WHERE key='experience_version'").fetchone()
        if marker and marker[0]=='2': return
        with self.store.transaction(protected='before-budget-upgrade-'+uid()) as db:
            state=self.store.state(db)
            for old in state['portfolios']:
                if old.get('funding_mode'): continue
                updated=dict(old,funding_mode='budget',budget_history=[{'date':old['start_date'],'amount':old['planned_amount']}])
                Ledger(state,updated).validate()
                db.execute('UPDATE portfolios SET data=? WHERE id=?',(json_dumps(updated),old['id']))
                self.store.audit(db,'portfolio',old['id'],old,updated,'切换预算抵扣；原入金仅保留历史，不重复计入')
            for old in state['instruments']:
                if old.get('builtin'): continue
                new=describe(old)
                if old['market']!=new['market']:
                    updated=dict(old,market=new['market'])
                    db.execute('UPDATE instruments SET data=? WHERE id=?',(json_dumps(updated),old['id']))
                    self.store.audit(db,'instrument',old['id'],old,updated,'按代码自动纠正交易所；保持原流水和标的ID')
            db.execute("INSERT OR REPLACE INTO meta VALUES ('experience_version','2')")

    def ensure_benchmarks(self):
        state=self.store.state()
        missing=[i for i in BENCHMARKS if not any(j['id']==i['id'] for j in state['instruments'])]
        if not missing:return
        with self.store.transaction() as db:
            for item in missing:
                item=dict(item,created_at=now(),updated_at=now())
                db.execute('INSERT OR IGNORE INTO instruments VALUES (?,?,?)',(item['id'],'BENCHMARK:'+item['code'],json_dumps(item)))

    def portfolio(self, state, portfolio_id):
        result = next((p for p in state['portfolios'] if p['id'] == portfolio_id), None)
        if not result: raise DomainError('组合不存在')
        return dict(result, target_annual_pct=result.get('target_annual_pct', '5'))

    def bootstrap(self):
        result = self.store.cached_read(('bootstrap',), self._bootstrap, clock=today)
        result.update(jobs=self.store.jobs(), syncing=self.syncing,
            last_backup=max((p.name for p in self.store.backups.iterdir() if p.suffix in ('.sqlite', '.zip') and not p.name.endswith('.notes.zip')), default=None))
        return result

    def _bootstrap(self):
        state = self.store.state(); m = Market(state)
        return wire({k: state[k] for k in ('portfolios', 'instruments', 'allocations', 'revision')} | {
            'portfolios': [dict(p, target_annual_pct=p.get('target_annual_pct', '5'), running_days=running_days(p)) for p in state['portfolios']],
            'today': today(), 'version': VERSION, 'data_directory': str(self.store.directory),
            'benchmarks':BENCHMARKS,
            'holding_label_options': self.holding_analysis.options(state, None),
            'event_refs':[{k:e.get(k) for k in ('id','portfolio_id','instrument_id','kind','date','quantity')} for e in state['events'] if e['kind'] in ('BUY','SELL','DIVIDEND','REINVEST','OPENING_POSITION')],
            'latest_fx': {c: m.fx(c, today()) for c in CURRENCIES},
            'fx_entries': [r for r in state['fx'] if r.get('manual') and r.get('mode') != 'daily'][-60:],
            'price_status': [{'instrument_id': i['id'], 'latest': m.price(i['id'], today(),i.get('series_kind','raw')),
                              'count': len(m.price_series[(i['id'], i.get('series_kind','raw'))].rows) if (i['id'], i.get('series_kind','raw')) in m.price_series else 0}
                             for i in state['instruments']],
        })

    def save_portfolio(self, data, portfolio_id=None):
        name = str(data.get('name') or '').strip()
        if not name or len(name) > 80: raise DomainError('组合名称须为1到80字')
        planned = dec(data.get('planned_amount'), '总计划投资金额', positive=True)
        start = day(data.get('start_date') or today())
        if start > today() or start.year < 1970: raise DomainError('起始日须为1970年至今天')
        with self.store.transaction(expected_revision=data.get('expected_revision')) as db:
            state = self.store.state(db)
            before = self.portfolio(state, portfolio_id) if portfolio_id else None
            description = data.get('description')
            if description is None: description = (before or {}).get('description', '')
            if not isinstance(description, str) or len(description) > 10000:
                raise DomainError('组合介绍须为不超过10000字的纯文字')
            target = dec(data.get('target_annual_pct', (before or {}).get('target_annual_pct', '5')), '目标年化收益率', nonnegative=True)
            if target > 100: raise DomainError('目标年化收益率须为0到100%')
            if before and any(e['portfolio_id'] == portfolio_id and e['date'] < start.isoformat() for e in state['events']):
                raise DomainError('已有更早流水，起始日不能移到这些流水之后')
            if before and any(e['portfolio_id'] == portfolio_id and e['kind'].startswith('OPENING_') and e['date'] != start.isoformat() for e in state['events']):
                raise DomainError('存在期初资产时，起始日须与期初记录日期一致')
            benchmark = data.get('benchmark_id') or None
            builtin=next((i for i in BENCHMARKS if i['id']==benchmark),None)
            if builtin and not any(i['id']==benchmark for i in state['instruments']):
                item=dict(builtin,created_at=now(),updated_at=now())
                db.execute('INSERT INTO instruments VALUES (?,?,?)',(item['id'],'BENCHMARK:'+item['code'],json_dumps(item)))
                state['instruments'].append(item)
            if benchmark and not any(i['id'] == benchmark for i in state['instruments']):
                raise DomainError('基准标的不存在，请先添加标的或导入序列')
            result = {'id': portfolio_id or uid(), 'name': name, 'planned_amount': ds(planned),
                      'description': description,
                      'start_date': start.isoformat(), 'base_currency': 'CNY', 'target_annual_pct': ds(target),
                      'benchmark_id': benchmark, 'benchmark_basis': 'total_return' if builtin else data.get('benchmark_basis', 'raw'),
                      'funding_mode':data.get('funding_mode') or (before or {}).get('funding_mode') or 'budget',
                      'archived': bool(data.get('archived', False)),
                      'created_at': before['created_at'] if before else now(), 'updated_at': now()}
            if result['benchmark_basis'] not in ('raw', 'total_return'): raise DomainError('基准口径无效')
            if result['funding_mode'] not in ('budget','cash'):raise DomainError('资金口径无效')
            if result['funding_mode']=='budget':
                history=[dict(r) for r in (before or {}).get('budget_history',[])]
                if not history: history=[{'date':str(start),'amount':ds(planned)}]
                else:
                    history[0]['date']=str(start)
                    delta=planned-dec(before['planned_amount'])
                    if delta:history.append({'date':str(today()),'amount':ds(delta)})
                result['budget_history']=history
                Ledger(state,result).validate()
            db.execute('INSERT OR REPLACE INTO portfolios VALUES (?,?)', (result['id'], json_dumps(result)))
            self.store.audit(db, 'portfolio', result['id'], before, result, data.get('change_reason', '编辑组合' if before else '创建组合'))
        return result

    def inline_instrument(self, state, payload):
        """Preview and commit use the same pure code resolution; preview never saves a stub."""
        if not payload.get('instrument'): return state,payload,None
        if payload.get('kind') not in ('BUY','OPENING_POSITION','SUBSCRIBE_PENDING','REINVEST'):
            raise DomainError('新标的请在买入时填写')
        portfolio=self.portfolio(state,payload.get('portfolio_id'))
        description=describe(payload['instrument']); key=description.pop('identity')
        existing=[i for i in state['instruments'] if not i.get('builtin') and identity(i)==key]
        if len(existing)>1: raise DomainError('历史存在多份同代码档案，请先核对后合并，原数据未修改')
        old=existing[0] if existing else None
        if old and old['currency']!=description['currency']:raise DomainError('同代码的交易币种不能改写，请沿用既有币种')
        name=str(payload['instrument'].get('name') or (old or {}).get('name') or description['code']).strip()[:100]
        inst=dict(old or {},**description,id=old['id'] if old else uuid.uuid5(uuid.UUID(self.store.get_id()),key).hex,
                  name=name,custom_name=bool(payload['instrument'].get('name') or (old or {}).get('custom_name')),
                  created_at=(old or {}).get('created_at') or now(),updated_at=now())
        old_alloc=next((a for a in state['allocations'] if a['portfolio_id']==portfolio['id'] and a['instrument_id']==inst['id']),None)
        allocation=dict(old_alloc or {},portfolio_id=portfolio['id'],instrument_id=inst['id'],
                        target_pct=(old_alloc or {}).get('target_pct','0'),**classification(old_alloc or {}))
        differences=[]
        if old and old['name']!=name:differences.append({'field':'名称','before':old['name'],'after':name})
        info={'instrument':inst,'allocation':allocation,'before_instrument':old,'before_allocation':old_alloc,
              'identity':key,'differences':differences,'is_new':old is None}
        candidate=dict(state,instruments=[i for i in state['instruments'] if i['id']!=inst['id']]+[inst],
                       allocations=[a for a in state['allocations'] if (a['portfolio_id'],a['instrument_id'])!=(portfolio['id'],inst['id'])]+[allocation])
        return candidate,dict(payload,instrument_id=inst['id']),info

    def persist_inline(self,db,info):
        if not info:return
        inst,allocation=info['instrument'],info['allocation']
        db.execute('INSERT OR REPLACE INTO instruments VALUES (?,?,?)',(inst['id'],info['identity'],json_dumps(inst)))
        db.execute('INSERT OR REPLACE INTO allocations VALUES (?,?,?)',(allocation['portfolio_id'],inst['id'],json_dumps(allocation)))
        self.store.audit(db,'instrument',inst['id'],info['before_instrument'],inst,'买入时按代码合并标的；名称以最新填写为准')
        self.store.audit(db,'allocation',allocation['portfolio_id']+':'+inst['id'],info['before_allocation'],allocation,'建立本组合持仓关联及分类')

    def save_instrument(self, data):
        scope = data.get('portfolio_id')
        market_code = str(data.get('market') or 'SH').upper()
        kind = data.get('type') or 'stock'
        c = currency(data.get('currency') or ('USD' if market_code=='US' else 'HKD' if market_code == 'HK' else 'CNY'))
        code = str(data.get('code') or '').strip().upper()
        if market_code not in ('SH', 'SZ', 'HK', 'US', 'FUND', 'CUSTOM'): raise DomainError('市场无效')
        if kind not in ('stock', 'etf', 'lof', 'fund', 'custom', 'index'): raise DomainError('标的类型无效')
        if market_code=='US':
            info=describe({'market':'US','code':code,'currency':c,'type':kind});code=info['code']
        if market_code == 'HK' and code.isdigit(): code = code.zfill(5)
        if market_code in ('SH', 'SZ', 'FUND') and not re.fullmatch(r'\d{6}', code): raise DomainError('内地证券/基金代码须为6位数字')
        if market_code == 'HK' and not re.fullmatch(r'\d{5}', code): raise DomainError('港股代码须为5位数字')
        if not re.fullmatch(r'[A-Z0-9_.-]{1,40}', code): raise DomainError('代码只接受字母、数字、点、横线和下划线')
        share_class = str(data.get('share_class') or '')[:100]
        identity = '|'.join((market_code, code, kind, c, share_class))
        with self.store.transaction() as db:
            state = self.store.state(db)
            if scope: self.portfolio(state, scope)
            old = db.execute('SELECT data FROM instruments WHERE identity=?', (identity,)).fetchone()
            item = json.loads(old[0]) if old else None
            result = item or {'id': uid(), 'market': market_code, 'code': code, 'type': kind,
                             'currency': c, 'share_class': share_class, 'created_at': now()}
            result = dict(result, name=str(data.get('name') or result.get('name') or code + '.' + market_code).strip()[:100],
                          custom_name=bool(data.get('name') or result.get('custom_name')), updated_at=now())
            db.execute('INSERT OR REPLACE INTO instruments VALUES (?,?,?)', (result['id'], identity, json_dumps(result)))
            self.store.audit(db, 'instrument', result['id'], item, result, '标的建档')
            if scope:
                existing = next((a for a in state['allocations'] if a['portfolio_id'] == scope and a['instrument_id'] == result['id']), None)
                if not existing:
                    allocation = {'portfolio_id': scope, 'instrument_id': result['id'],
                                  'target_pct': '0', **classification(data)}
                    db.execute('INSERT INTO allocations VALUES (?,?,?)', (scope, result['id'], json_dumps(allocation)))
        return result

    def rename_instrument(self, instrument_id, data):
        name = data['name'].strip()
        if not name:
            raise DomainError('标的名称不能为空')

        with self.store.transaction(expected_revision=data['expected_revision']) as db:
            row = db.execute('SELECT data FROM instruments WHERE id=?', (instrument_id,)).fetchone()
            if not row:
                raise DomainError('标的不存在')
            original = json.loads(row['data'])
            if original.get('builtin'):
                raise DomainError('内置标的不可更名')

            instrument = dict(original, name=name, custom_name=True, updated_at=now())
            db.execute('UPDATE instruments SET data=? WHERE id=?', (json_dumps(instrument), instrument_id))
            self.store.audit(db, 'instrument', instrument_id, original, instrument, '更改标的显示名称')
        return instrument

    def attach_instrument(self, portfolio_id, instrument_id, data):
        with self.store.transaction(expected_revision=data.get('expected_revision')) as db:
            state = self.store.state(db); portfolio = self.portfolio(state, portfolio_id)
            if not any(i['id'] == instrument_id for i in state['instruments']): raise DomainError('标的不存在')
            old = next((a for a in state['allocations'] if a['portfolio_id'] == portfolio_id and a['instrument_id'] == instrument_id), None)
            if portfolio.get('archived'): raise DomainError('组合已归档，请先恢复后再设置计划')
            pct = plan_percentage(data.get('target_pct', (old or {}).get('target_pct', '0')))
            plan_snapshot = self.plan_snapshot(state, portfolio)
            funding = plan_funding(plan_snapshot, instrument_id=instrument_id, target_pct=pct)
            merged = dict(old or {}, **{k: v for k, v in data.items() if k in ('asset_class', 'region')})
            item = dict(old or {}, portfolio_id=portfolio_id, instrument_id=instrument_id, target_pct=ds(pct), **classification(merged))
            if pct == ZERO:
                item['planned_buy'] = False
            if 'planned_buy' in data:
                from .allocation_planning import purchase_ids
                if type(data['planned_buy']) is not bool: raise DomainError('计划买入标记须为布尔值')
                if data['planned_buy'] and pct <= ZERO: raise DomainError('计划买入须设置正数目标比例')
                item['planned_buy'] = data['planned_buy']
                if data['planned_buy'] and any(h['instrument_id'] == instrument_id and (dec(h['quantity']) > ZERO or h.get('unconfirmed_split')) for h in plan_snapshot['holdings']):
                    raise DomainError('已有持仓请直接调整目标比例，无需标记计划买入')
                if data['planned_buy']: item['planned_buy_after'] = purchase_ids(state, portfolio_id, instrument_id)
            if old and 'region' not in data: item['region'] = old.get('region', '未分类')
            if data.get('holding_labels') is not None:
                if type(data.get('expected_revision')) is not int: raise DomainError('合并保存须携带读取时的 expected_revision')
                _, instrument = self.holding_analysis.context(state, portfolio_id, instrument_id)
                self.holding_analysis.write(db, state, portfolio_id, instrument, data['holding_labels'])
            db.execute('INSERT OR REPLACE INTO allocations VALUES (?,?,?)', (portfolio_id, instrument_id, json_dumps(item)))
            self.store.audit(db, 'allocation', portfolio_id + ':' + instrument_id, old, item, '更新持仓计划及资产类别、地区')
        return wire(dict(item, plan_funding=funding))

    def plan_snapshot(self, state, portfolio):
        end = str(today()); key = ('plan-snapshot', state['revision'], portfolio['id'], end)
        snap = self.store.cache.get(key)
        if snap is None:
            ledger = Ledger(state, portfolio)
            for op in ledger.ops:
                if op[0] > end: break
                ledger.apply(op)
            snap = ledger.snapshot(end)
            self.store.cache[key] = snap
        return snap

    def check_plan(self, portfolio_id, instrument_id, target_pct):
        state = self.store.state(); portfolio = self.portfolio(state, portfolio_id)
        if not any(a['portfolio_id'] == portfolio_id and a['instrument_id'] == instrument_id for a in state['allocations']):
            raise DomainError('标的不属于当前组合')
        pct = plan_percentage(target_pct)
        return wire({'portfolio_id': portfolio_id, 'instrument_id': instrument_id, 'revision': state['revision'],
                     'target_pct': pct, 'target_amount': dec(portfolio['planned_amount']) * pct / 100,
                     'plan_funding': plan_funding(self.plan_snapshot(state, portfolio), instrument_id=instrument_id, target_pct=pct)})

    def sale_lots(self,portfolio_id,instrument_id,at,exclude_event_id=None,sequence=None,*,state=None):
        state=state or self.store.state();p=self.portfolio(state,portfolio_id);date=str(day(at))
        if date<p['start_date'] or date>str(today()):raise DomainError('卖出日期须在记账区间内')
        if not any(a['portfolio_id']==portfolio_id and a['instrument_id']==instrument_id for a in state['allocations']):raise DomainError('标的不属于当前组合')
        old=next((e for e in state['events'] if e['id']==exclude_event_id and e['portfolio_id']==portfolio_id),None)
        try:boundary=int(sequence) if sequence not in (None,'') else old['sequence'] if old else max((e['sequence'] for e in state['events'] if e['portfolio_id']==portfolio_id and e['date']==date),default=0)+1
        except (TypeError,ValueError):raise DomainError('同日顺序必须是整数') from None
        candidate=dict(state,events=[e for e in state['events'] if e['id']!=exclude_event_id])
        ledger=Ledger(candidate,p)
        for op in ledger.ops:
            if op[0]>date:break
            if op[0]==date and op[1]>=boundary and op[4] not in ('SPLIT','BUDGET_OPEN','BUDGET_CHANGE','DIV_ACCRUE','DIV_RECEIPT','INTEREST','SELL_RECEIPT','OPENING_RECEIPT'):continue
            ledger.apply(op)
        events={e['id']:e for e in state['events']};rows=[]
        for lot in ledger.position(instrument_id)['lots']:
            if lot['quantity']<=0 or lot['available_on']>date:continue
            e=events[lot['event_id']]
            rows.append({'buy_event_id':e['id'],'date':lot['date'],'kind':e['kind'],'available_quantity':lot['quantity'],
                         'original_quantity':e.get('reinvest_quantity') if e['kind']=='REINVEST' else e.get('quantity'),
                         'price':e.get('reinvest_price') if e['kind']=='REINVEST' else e.get('price'),'currency':e['currency']})
        return wire(rows)

    def prepare_sale_selection(self,state,payload,event_id=None):
        if payload.get('kind') not in ('SELL','REDEEM_PENDING'):return payload
        payload=dict(payload)
        if str(payload.get('sell_all',False)).lower() in ('true','1'):
            rows=self.sale_lots(payload.get('portfolio_id'),payload.get('instrument_id'),payload.get('date'),event_id,payload.get('sequence'),state=state)
            payload['sell_lots']=[{'buy_event_id':r['buy_event_id'],'quantity':r['available_quantity']} for r in rows]
        elif isinstance(payload.get('sell_lots'),str):
            try:payload['sell_lots']=json.loads(payload['sell_lots'])
            except json.JSONDecodeError:raise DomainError('卖出关联批次JSON无效') from None
        if not isinstance(payload.get('sell_lots'),list) or not payload['sell_lots']:raise DomainError('卖出必须选择一笔或多笔买入批次，或选择全部卖出；总数量自动合计')
        return payload

    def prepared_event(self, state, payload, event_id=None):
        payload=self.prepare_sale_selection(state,payload,event_id)
        if payload.get('kind') in ('FEE','TAX') and payload.get('related_event_id'):
            related=next((e for e in state['events'] if e['id']==payload['related_event_id'] and e['portfolio_id']==payload.get('portfolio_id') and e['kind'] in ('BUY','SELL','DIVIDEND','REINVEST','OPENING_POSITION')),None)
            if not related or related['date']>payload.get('date',''):raise DomainError('费税须关联本组合已发生的买卖或分红')
            payload=dict(payload,instrument_id=related['instrument_id'])
        portfolio = self.portfolio(state, payload.get('portfolio_id'))
        if portfolio.get('funding_mode')=='budget' and payload.get('kind') in ('DEPOSIT','OPENING_CASH','WITHDRAW','FX'):
            raise DomainError('本组合按预算直接抵扣，无需入金、出金或手工换汇；调整资金规模请编辑组合预算')
        if portfolio.get('archived'): raise DomainError('组合已归档，请先恢复后再记账')
        before = next((e for e in state['events'] if e['id'] == event_id), None) if event_id else None
        if event_id and not before: raise DomainError('流水不存在或已取消')
        if before and before['portfolio_id'] != portfolio['id']: raise DomainError('不能把流水移动到其他组合')
        if before and before.get('transfer_id'): raise DomainError('组合转移不能单边修改；请取消整笔转移后重新记录')
        if before and before.get('source_split_id') and payload.get('kind')=='SPLIT':
            payload=dict(payload,source_split_id=payload.get('source_split_id') or before['source_split_id'])
        if payload.get('source_dividend_id') and any(e.get('source_dividend_id')==payload['source_dividend_id'] and e['portfolio_id']==portfolio['id'] and e['id']!=event_id for e in state['events']):
            raise DomainError('这条分红公告已确认入账，请更正原分红，不能重复确认')
        instruments = {i['id']: i for i in state['instruments']}
        allocation = next((a for a in state['allocations'] if a['portfolio_id'] == portfolio['id'] and a['instrument_id'] == payload.get('instrument_id')), None)
        if payload.get('instrument_id') and allocation is None: raise DomainError('该标的尚未添加到当前组合')
        event = normalize_event(payload, portfolio, instruments, allocation)
        unchanged_split_key = before and before['kind'] == 'SPLIT' and before.get('instrument_id') == event.get('instrument_id') and before['date'] == event['date']
        if event.get('source_split_id'):
            notice=next((a for a in state['corporate_actions'] if a['id']==event['source_split_id'] and a.get('kind')=='split_notice'),None)
            if event['kind']!='SPLIT' or not notice or notice['instrument_id']!=event['instrument_id']:
                raise DomainError('送转公告关联无效，请从本标的待核对事项重新读取')
        if event['kind']=='SPLIT':
            owned=[e for e in state['events'] if e['portfolio_id']==portfolio['id']]
            for notice in state['corporate_actions']:
                if notice.get('kind')!='split_notice' or notice['instrument_id']!=event['instrument_id']:continue
                if notice['id']!=event.get('source_split_id') and notice['date']!=event['date']:continue
                if not unchanged_split_key and any(e['id']!=event_id for e in split_notice_records(owned,notice)):
                    raise DomainError('该公告已有送转/拆股记录或登记日记录，请核对并更正原记录，不能再次确认')
                if any(e['id']!=event_id and e.get('source_split_id')==notice['id'] for e in owned):
                    raise DomainError('该公告已有送转/拆股记录，请更正原记录，不能重复关联')
        if event['kind'] == 'SPLIT' and not unchanged_split_key and any(e['portfolio_id'] == portfolio['id'] and e['kind'] == 'SPLIT'
                and e.get('instrument_id') == event['instrument_id'] and e['date'] == event['date']
                and e['id'] != event_id for e in state['events']):
            raise DomainError('本组合同标的同日已有送转/拆股记录，请更正原记录；历史补录会自动重算参与批次，无需再次确认')
        event.update(id=event_id or uid(), created_at=before['created_at'] if before else now(), updated_at=now())
        if payload.get('sequence') in (None, ''):
            event['sequence'] = before['sequence'] if before else 0 if event['kind'].startswith('OPENING_') else max((e['sequence'] for e in state['events'] if e['portfolio_id'] == portfolio['id'] and e['date'] == event['date']), default=0) + 1
        fingerprint = event_fingerprint(event)
        duplicate = next((e['id'] for e in state['events'] if event_fingerprint(e) == fingerprint and e['id'] != event_id), None)
        event['fingerprint'] = fingerprint
        candidate = dict(state, events=[e for e in state['events'] if e['id'] != event_id] + [event])
        self.validate_fee_links(candidate)
        Ledger(candidate, portfolio).validate()
        return event, before, duplicate, candidate

    def validate_fee_links(self,state):
        events={e['id']:e for e in state['events']}
        for e in state['events']:
            if e['kind'] not in ('FEE','TAX') or not e.get('related_event_id'):continue
            ref=events.get(e['related_event_id'])
            if not ref or ref['portfolio_id']!=e['portfolio_id'] or ref['instrument_id']!=e['instrument_id'] or ref['date']>e['date'] or ref['kind'] not in ('BUY','SELL','DIVIDEND','REINVEST','OPENING_POSITION'):
                raise DomainError('后补费税的关联记录将失效，请先更正或取消关联费税')

    def preview_event(self, payload, event_id=None):
        label_input = payload.get('holding_labels')
        payload = {k: v for k, v in payload.items() if k != 'holding_labels'}
        original = self.store.state();state,payload,inline=self.inline_instrument(original,payload)
        event, before, duplicate, candidate = self.prepared_event(state, payload, event_id)
        proposed_labels = self.first_buy_labels(state, event, label_input, event_id)
        portfolio = self.portfolio(state, event['portfolio_id'])
        old_ledger = Ledger(original, portfolio); new_ledger = Ledger(candidate, portfolio)
        old = old_ledger.run(include_history=False)
        new = new_ledger.run(include_history=False)
        old_splits, new_splits = old_ledger.split_effects, new_ledger.split_effects
        changes = [{'event_id': key, 'before': old_splits.get(key), 'after': new_splits.get(key)}
                   for key in sorted(old_splits.keys() | new_splits.keys())
                   if old_splits.get(key) != new_splits.get(key)]
        changes.sort(key=lambda r: ((r['after'] or r['before'])['date'], r['event_id']))
        return wire({'revision': original['revision'], 'event': event, 'duplicate_of': duplicate,'instrument_merge':inline,
            'split_changes': changes, 'holding_labels': proposed_labels,
            'cash_changes': [{'currency': c, 'before': old['cash'][n]['balance'], 'after': new['cash'][n]['balance'],
                              'change': new['cash'][n]['balance'] - old['cash'][n]['balance']} for n, c in enumerate(CURRENCIES)],
            'before': {k: old[k] for k in ('total_assets', 'capital', 'available_cash', 'pnl')},
            'after': {k: new[k] for k in ('total_assets', 'capital', 'available_cash', 'pnl')},
            'warnings': new['warnings'], 'recalculate_from': min(event['date'], before['date'] if before else event['date'])})

    def save_event(self, payload, event_id=None):
        label_input = payload.get('holding_labels')
        payload = {k: v for k, v in payload.items() if k != 'holding_labels'}
        if label_input is not None and type(payload.get('expected_revision')) is not int:
            raise DomainError('首次买入附带标签须携带预览时的 expected_revision')
        with self.store.transaction(expected_revision=payload.get('expected_revision')) as db:
            state,payload,inline = self.inline_instrument(self.store.state(db),payload)
            event, before, duplicate, candidate = self.prepared_event(state, payload, event_id)
            proposed_labels = self.first_buy_labels(state, event, label_input, event_id)
            if duplicate and not payload.get('allow_duplicate'):
                raise DomainError('发现相同流水；如确为另一笔相同成交，请在确认预览中允许重复')
            if before and not str(payload.get('change_reason') or '').strip(): raise DomainError('更正历史流水请填写更正原因')
            self.persist_inline(db,inline)
            if proposed_labels is not None:
                instrument = next(i for i in state['instruments'] if i['id'] == event['instrument_id'])
                self.holding_analysis.write(db, state, event['portfolio_id'], instrument, proposed_labels)
            db.execute('INSERT OR REPLACE INTO events VALUES (?,?,?,?,?,?,0)', (event['id'], event['portfolio_id'], event['date'], event['sequence'], event['fingerprint'], json_dumps(event)))
            self.store.audit(db, 'event', event['id'], before, event, payload.get('change_reason', '记账'))
        return wire(event)

    def first_buy_labels(self, state, event, data, event_id):
        if data is None:
            return None
        if not isinstance(data, dict) or event_id or event['kind'] != 'BUY':
            raise DomainError('仅首次买入可附带标签；已有标的请通过设置标签修改')
        if any(e['portfolio_id'] == event['portfolio_id'] and e.get('instrument_id') == event['instrument_id']
               and e['kind'] in ('BUY', 'OPENING_POSITION', 'REINVEST', 'SUBSCRIBE_PENDING') for e in state['events']):
            raise DomainError('已有本标的投资记录，请通过设置标签修改')
        if label_map(state, event['portfolio_id']).get(event['instrument_id']):
            raise DomainError('已有持仓标签，请通过设置标签修改')
        instrument = next(i for i in state['instruments'] if i['id'] == event['instrument_id'])
        return resolve_labels(instrument, normalize_labels(data, instrument))

    def preview_deletion(self, event_id, state=None):
        state = self.store.state() if state is None else state
        plan = deletion_plan(state, event_id)
        candidate = dict(state, events=[e for e in state['events'] if e['id'] not in plan['event_ids']])
        try:
            self.validate_fee_links(candidate)
            for pid in {item['event']['portfolio_id'] for item in plan['items']}:
                Ledger(candidate, self.portfolio(state, pid)).validate()
            plan.update(can_delete=True, validation_error=None)
        except DomainError as exc:
            plan.update(can_delete=False, validation_error=str(exc))
        return wire(plan)

    def delete_event(self, event_id, reason, expected_revision=None, *, cascade=False, event_ids=None):
        if not str(reason or '').strip(): raise DomainError('删除流水必须填写原因')
        if cascade and expected_revision is None: raise DomainError('关联删除必须提供预览的 expected_revision')
        with self.store.transaction(expected_revision=expected_revision) as db:
            state = self.store.state(db); event = next((e for e in state['events'] if e['id'] == event_id), None)
            if not event: raise DomainError('流水不存在')
            if cascade:
                plan = self.preview_deletion(event_id, state)
                if not isinstance(event_ids, list) or sorted(event_ids) != plan['event_ids']:
                    raise DomainError('删除清单与预览不一致，请重新预览并核对全部关联流水')
                if not plan['can_delete']: raise DomainError(plan['validation_error'])
                related = [e for e in state['events'] if e['id'] in plan['event_ids']]
            else:
                related = [e for e in state['events'] if e.get('transfer_id') == event.get('transfer_id')] if event.get('transfer_id') else [event]
            ids = {e['id'] for e in related}
            candidate = dict(state, events=[e for e in state['events'] if e['id'] not in ids])
            self.validate_fee_links(candidate)
            for pid in {e['portfolio_id'] for e in related}:
                Ledger(candidate, self.portfolio(state, pid)).validate()
            for item in related:
                db.execute('UPDATE events SET deleted=1 WHERE id=?', (item['id'],))
                self.store.audit(db, 'event', item['id'], item, None, reason)
        return {'cancelled': event_id, 'deleted_event_ids': sorted(ids)}

    def save_reservation(self, payload, reservation_id=None):
        raise DomainError('预留资金功能已移除，可投入预算直接等于预算余额')

    @cached_query
    def allocation_analysis(self, portfolio_id, level='scope', scope='', direction='', detail='', asset_class='', status='all', sort='gap', *, instrument_id=''):
        from .allocation_planning import allocation_report
        return allocation_report(self, portfolio_id, level, scope, direction, detail, asset_class, status, sort, instrument_id=instrument_id)

    def _investment_projection(self, state, portfolio, as_of, market_data):
        portfolio_id = portfolio['id']
        key = ('snapshot', state['revision'], portfolio_id, as_of)
        snap = self.store.cache.get(key)
        if snap is None:
            snap = Ledger(state, portfolio, market=market_data).run(as_of)
            self.store.cache[key] = snap
        perf_key=('instrument-performance',state['revision'],portfolio_id,as_of)
        performance = self.store.cache.get(perf_key)
        if performance is None:
            performance = instrument_projection(state,portfolio,snap['holdings'],as_of,market=market_data)
            self.store.cache[perf_key] = performance
        return snap, performance

    @cached_query
    def portfolio_overview(self):
        state = self.store.state()
        as_of = today()
        market_data = Market(state)
        projections = []
        for entry in state['portfolios']:
            portfolio = dict(entry, target_annual_pct=entry.get('target_annual_pct', '5'))
            snap, performance = self._investment_projection(state, portfolio, str(as_of), market_data)
            summary = investment_summary(state, portfolio, snap, performance, as_of, annualize=False)
            projections.append((portfolio, snap, summary))

        @cache
        def investment_at(portfolio_id, at):
            portfolio = self.portfolio(state, portfolio_id)
            snap = portfolio_snapshot(state, portfolio, at, market=market_data)
            performance = instrument_projection(state, portfolio, snap['holdings'], at,
                                                market=market_data, annualize=False)
            return investment_summary(state, portfolio, snap, performance, at, annualize=False)

        return portfolio_overview(projections, as_of, state['revision'], investment_at=investment_at)

    @cached_query
    def dashboard(self, portfolio_id, *, start=None, end=None, grain='month', view='full'):
        state = self.store.state(); portfolio = self.portfolio(state, portfolio_id)
        as_of = min(day(end or today()), today()).isoformat()
        if start and day(start) > day(as_of): raise DomainError('区间开始日期不能晚于结束日期')
        if grain not in ('day', 'week', 'month', 'year'): raise DomainError('收益周期无效')
        if view not in ('full', 'summary'): raise DomainError('总览视图须为full或summary')
        market_data = Market(state)
        snap, performance = self._investment_projection(state, portfolio, as_of, market_data)
        result = {k: v for k, v in snap.items() if k != 'history'}
        from .allocation_planning import holding_status
        saved_labels = label_map(state, portfolio_id)
        result['holdings']=[dict(h, status=holding_status(state, portfolio_id, h), performance=performance.get(h['instrument_id']),
                                 holding_labels=resolve_labels(h['instrument'], saved_labels.get(h['instrument_id']))) for h in snap['holdings']]
        result['capital_summary']=investment_summary(state,portfolio,snap,performance,as_of)
        result['plan_funding']=plan_funding(snap)
        result['running_days']=running_days(portfolio)
        result['todos']=self.todo_items(state,portfolio_id,as_of,market_data=market_data)
        result['annual_performance']=annual_summary(portfolio,result['capital_summary'],as_of)
        result['cumulative_return']=result['capital_summary']['return_on_cost']
        proposals=self.dividend_candidates(portfolio_id,state=state,market_data=market_data)
        pending=[r for r in proposals if r['status'] in ('pending','needs_review')]
        result['dividend_summary']={'pending_count':len(pending),'review_count':sum(r['status']=='needs_review' for r in pending),
            'estimated_gross':sum((dec(r['estimated_gross']) for r in pending if r['estimated_gross'] is not None and r['notice']['currency']=='CNY'),ZERO),
            'note':'待核对金额未计入收益；含未知金额或外币时人民币合计仅供参考'}
        if view == 'summary': return wire(result)
        selected_history = [r for r in snap['history'] if not start or r['date'] >= str(start)]
        selected_profit = ZERO; invalid = False; curve = []
        for r in selected_history:
            if r['day_profit'] is None or r['incomplete']: invalid = True
            else: selected_profit += r['day_profit']
            curve.append({'date': r['date'], 'assets': r['assets'], 'pnl': r['pnl'],
                          'portfolio_return': ratio(selected_profit,r['investment_cost']) if not invalid else None,
                          'segment': 1, 'estimated': r['estimated'] or r['incomplete']})
        result['curve'] = curve
        missing_points = [p for p, r in zip(curve, selected_history)
                          if p['portfolio_return'] is None and (r['investment_cost'] > ZERO or r['incomplete'])]
        reasons = {}
        for r in selected_history:
            if not r['incomplete'] and r['day_profit'] is not None: continue
            for message in r.get('quality_reasons', []) or ['缺少连续的历史估值，无法计算当日收益']:
                detail = reasons.setdefault(message, {'message': message, 'from': r['date'], 'to': r['date']})
                detail['to'] = r['date']
        result['curve_quality'] = {'missing_days': len(missing_points),
            'from': missing_points[0]['date'] if missing_points else None,
            'to': missing_points[-1]['date'] if missing_points else None,
            'reasons': list(reasons.values()) if missing_points else [],
            'note': '缺口后的累计收益无法连续衔接；请核对待办或补齐历史行情、汇率后重算。基准和目标线仍独立展示。'}
        result['target'], target_points = target_path(selected_history, portfolio)
        for point, target in zip(curve, target_points): point['target_return'] = target
        result['periods'] = periods(snap['history'], grain, start, as_of, investment_basis=True)
        result['selected_return'] = curve[-1]['portfolio_return'] if curve and not invalid else None
        result['selected_segment_count'] = 1 if not invalid else 0
        result['selected_profit'] = sum((r['day_profit'] for r in selected_history if r['day_profit'] is not None), ZERO) if not invalid else None
        result['selected_components'] = {k: sum((r['components'][k] for r in selected_history), ZERO)
                                         if not invalid and all(r['components'][k] is not None for r in selected_history) else None
                                         for k in snap['components']}
        result['benchmark'] = self.benchmark(state, portfolio, selected_history, result['selected_return'], market_data=market_data)
        result['calendar']={key:periods(snap['history'],key,investment_basis=True) for key in ('day','week','month','year')}
        return wire(result)

    def todo_items(self,state,portfolio_id,as_of=None,*,market_data=None):
        end=str(as_of or today());instruments={i['id']:i for i in state['instruments']};rows=[]
        for e in state['events']:
            if e['portfolio_id']!=portfolio_id or e['date']>end:continue
            if e['kind'] in ('DIVIDEND','REINVEST') and (not e.get('tax_known',True) or not e.get('ex_date_known',True)):
                fields=[]
                if not e.get('tax_known',True):fields.append('分红税额')
                if not e.get('ex_date_known',True):fields.append('除息日')
                rows.append({'id':'verify:'+e['id'],'type':'verify_dividend','title':instruments[e['instrument_id']]['name']+' · '+e['date']+' · '+'、'.join(fields)+'待核对','event':e})
        for action in state['corporate_actions']:
            if action.get('kind')!='split_notice' or action['date']>end:continue
            iid=action['instrument_id']
            if not any(a['portfolio_id']==portfolio_id and a['instrument_id']==iid for a in state['allocations']):continue
            owned_events=[e for e in state['events'] if e['portfolio_id']==portfolio_id]
            records=split_notice_records(owned_events,action)
            if split_notice_confirmed(records,action):continue
            if market_data is None: market_data=Market(state)
            ledger=Ledger(state,self.portfolio(state,portfolio_id),market=market_data)
            for op in ledger.ops:
                if op[0]>=action['date']:break
                ledger.apply(op)
            if ledger.position(iid)['quantity']<=0:continue
            existing_split=next(iter(records),None)
            if existing_split:
                rows.append({'id':'split:'+action['id'],'type':'verify_split','label':'核对送转/拆股记录','title':instruments[iid]['name']+' · 公告除权日'+action['date']+'、倍数'+action['factor']+'；已录日期'+existing_split['date']+'、倍数'+existing_split['factor']+'，请核对原记录',
                             'notice':action,'event':dict(existing_split,source_split_id=action['id'])});continue
            rows.append({'id':'split:'+action['id'],'type':'confirm_split','title':instruments[iid]['name']+' · '+action['date']+' · 送转/拆股倍数'+action['factor']+'待确认','instrument_id':iid,'notice':action,'prefill':{'kind':'SPLIT','date':action['date'],'factor':action['factor'],'instrument_id':iid,'source_split_id':action['id'],'reason':'核对公开送转/拆股事件：'+action['source']}})
        return rows

    def benchmark(self, state, portfolio, history, portfolio_return, *, market_data=None):
        inst_id = portfolio.get('benchmark_id')
        if not inst_id or not history: return None
        instrument = next((i for i in state['instruments'] if i['id'] == inst_id), None)
        if not instrument: return None
        market_data = market_data if market_data is not None else Market(state); kind = portfolio.get('benchmark_basis', 'raw')
        before_day = day(history[0]['date']) - timedelta(days=1)
        base_price = market_data.price(inst_id, before_day, kind)
        base_fx = market_data.fx(instrument['currency'], before_day)
        if not base_price or not base_fx:
            base_price = market_data.price(inst_id, history[0]['date'], kind)
            base_fx = market_data.fx(instrument['currency'], history[0]['date'])
        base = dec(base_price['price']) * dec(base_fx['rate']) if base_price and base_fx else None
        curve = []; complete = base is not None
        for row in history:
            p = market_data.price(inst_id, row['date'], kind); fx = market_data.fx(instrument['currency'], row['date'])
            val = (dec(p['price']) * dec(fx['rate']) / base - ONE) if p and fx and base else None
            if val is None: complete = False
            curve.append({'date': row['date'], 'return': val})
        comparable = kind == 'total_return' and complete and not any(r['estimated'] or r['incomplete'] for r in history)
        end_return = curve[-1]['return'] if curve else None
        return {'instrument': instrument, 'kind': kind, 'label': ('全收益基准' if instrument.get('builtin') else '含息基准（用户提供）') if kind == 'total_return' else '价格参考（不含分红）',
                'curve': curve, 'return': end_return, 'comparable': False,
                'excess': None,
                'note': '组合收益率按累计买入成本计算；基准和目标线仅供走势参考，资金投入时点不同，不直接计算超额。'}

    @cached_query
    def instrument_detail(self, portfolio_id, instrument_id):
        state = self.store.state(); snap = self.dashboard(portfolio_id, view='summary')
        holding = next((h for h in snap['holdings'] if h['instrument_id'] == instrument_id), None)
        if not holding: raise DomainError('当前组合未添加此标的')
        events = [e for e in state['events'] if e['portfolio_id'] == portfolio_id and e.get('instrument_id') == instrument_id]
        trades = []
        for e in events:
            if e['kind'] in ('BUY', 'SELL'): trades.append(e)
            elif e['kind'] == 'REINVEST':
                trades.append(dict(e, trade_kind='BUY', trade_date=e['reinvest_date'],
                                   quantity=e['reinvest_quantity'], price=e['reinvest_price'], fx_rate=e['reinvest_fx_rate']))
        market_data = Market(state)
        dividend_values = {}
        for e in events:
            if e['kind'] not in ('DIVIDEND', 'REINVEST') or e['date'] > snap['date']: continue
            parts = dividend_segments(e, market_data, snap['date'])
            dividend_values[e['id']] = {
                'net_base': transaction_facts(e,market_data,events,snap['date'])['distribution_base'],
                'pending': any(p['pending'] for p in parts),
                'provisional': not e.get('tax_known', True) or not e.get('ex_date_known', True)}
        curves = {}
        first_purchase=min((e['date'] for e in events if e['kind']=='BUY'),default=self.portfolio(state,portfolio_id)['start_date'])
        price_history_start=str(month_after(day(first_purchase),-6))
        for kind in ('raw', 'adjusted', 'total_return'):
            series = market_data.price_series.get((instrument_id, kind))
            curves[kind] = series.rows if series else []
        profit_rows=self.trade_results(portfolio_id,instrument_id,state=state)
        return wire({'transactions':self.transaction_rows(portfolio_id,instrument_id,state=state,profit_rows=profit_rows),'portfolio': self.portfolio(state, portfolio_id), 'holding': holding, 'events': events,
                     'trades': trades, 'curves': curves, 'price_history_start':price_history_start, 'price_basis': 'adjusted' if curves['adjusted'] and holding['instrument']['market'] in ('SH','SZ','HK','US') else 'raw',
                     'todos': [t for t in snap['todos'] if t.get('instrument_id',t.get('event',{}).get('instrument_id'))==instrument_id], 'dividend_values': dividend_values,
                     'dividends': [e for e in events if e['kind'] in ('DIVIDEND', 'REINVEST')],
                     'dividend_candidates':self.dividend_candidates(portfolio_id,instrument_id,state=state),
                     'trade_results': profit_rows, 'note_count': self.notes.count(portfolio_id, instrument_id),
                     'market_changes': instrument_market_changes(state, holding['instrument'], snap['date'], market=market_data)})

    def withdraw_fund_notices(self, db, state, instrument_id, dates):
        receipts = [e for e in state['events'] if e.get('instrument_id') == instrument_id
                    and e['kind'] in ('DIVIDEND', 'REINVEST')]
        recorded_ids = {e.get('source_dividend_id') for e in receipts}
        recorded_dates = {e['date'] for e in receipts}
        receipt_ids = {e['id'] for e in receipts}
        recorded_ids.update(a.get('notice_id') for a in state['corporate_actions']
                            if a.get('kind') == 'dividend_decision' and a.get('event_id') in receipt_ids)

        withdrawn = []
        for notice in state['corporate_actions']:
            if (notice.get('kind') != 'dividend_notice' or notice['instrument_id'] != instrument_id
                    or notice.get('source') != '天天基金·分红送配' or notice.get('status') == 'withdrawn'
                    or notice['ex_date'] not in dates or notice['id'] in recorded_ids
                    or notice['ex_date'] in recorded_dates):
                continue
            item = dict(notice, status='withdrawn')
            db.execute('UPDATE corporate_actions SET data=? WHERE id=?', (json_dumps(item), notice['id']))
            self.store.audit(db, 'dividend_notice', notice['id'], notice, item,
                             '现行分红表已无该行，且同代码除息日净值无分红标记，撤下未入账公告')
            withdrawn.append(notice['ex_date'])
        return withdrawn

    def cache_dividends(self,instrument_id,rows,*,withdrawn_fund_dates=()):
        with self.store.transaction() as db:
            state=self.store.state(db)
            inst=next((i for i in state['instruments'] if i['id']==instrument_id),None)
            if not inst:raise DomainError('标的不存在')
            incoming_currencies = {}
            if inst['market'] == 'HK':
                for row in rows:
                    incoming_currencies.setdefault(row['ex_date'], set()).add(row['currency'])
            for source in rows:
                if source['code']!=inst['code']:raise DomainError('分红源返回代码不匹配')
                notice_id=uuid.uuid5(uuid.UUID(self.store.get_id()),'dividend|'+instrument_id+'|'+source['source_ref']).hex
                before=next((r for r in state['corporate_actions'] if r['id']==notice_id),None)
                if inst['market'] in ('HK', 'US'):
                    same_day = [r for r in state['corporate_actions']
                                if r.get('kind') == 'dividend_notice' and r['instrument_id'] == instrument_id
                                and r.get('ex_date') == source['ex_date']]
                    reference = dividends.is_overseas_reference(source)
                    if reference and any(not dividends.is_overseas_reference(r) for r in same_day):
                        # A secondary observation must not replace issuer dates or create
                        # another entitlement in the alternate provider's trading currency.
                        continue
                    if not before:
                        matches = [r for r in same_day if r.get('currency') == source['currency']]
                        if not matches and inst['market'] == 'HK' and not reference:
                            matches = [r for r in same_day if dividends.is_overseas_reference(r)
                                       and r.get('currency') == inst['currency']]
                            if matches and (len(same_day) != 1 or len(incoming_currencies[source['ex_date']]) != 1):
                                raise DomainError('同日跨币种分派存在歧义，请先人工核对')
                        if len(matches) > 1:
                            raise DomainError('同日多份分派存在歧义，请先人工核对')
                        if matches:
                            before = matches[0]
                            notice_id = before['id']
                    if (inst['market'] == 'HK' and before and not reference
                            and any(r['id'] != notice_id and dividends.is_overseas_reference(r) for r in same_day)):
                        raise DomainError('同日已有独立的参考分派，请先核对既有记录')
                    if (before and before.get('source', '').startswith(('State Street·', 'Vanguard·'))
                            and source.get('source') == 'Nasdaq现金派息表'):
                        continue
                item=dict(source,id=notice_id,kind='dividend_notice',instrument_id=instrument_id,
                          ex_date=str(day(source['ex_date'])),per_share=ds(dec(source['per_share'],'每份分红',positive=True)),
                          currency=currency(source['currency']),fetched_at=now())
                for key in ('record_date','pay_date'):
                    item[key]=str(day(source[key])) if source.get(key) else None
                anchor=(before or {}).get('notification_basis')
                if not anchor and before:anchor=reference_basis(before,None,before.get('record_date'))
                current_basis=reference_basis(item,None,item.get('record_date'),anchor)
                item['notification_basis']=current_basis if review_changes(anchor,current_basis,us_market=inst['market']=='US') else anchor
                if inst['market'] == 'US' and before:
                    if (before['source'] == 'Tiingo·现金分派参考' and item['source'] == 'Yahoo现金分派参考'
                            and before['currency'] == item['currency'] == 'USD' and before['ex_date'] == item['ex_date']
                            and dec(item.get('split_restore_factor') or '1') == 1):
                        # Yahoo fills gaps. An unadjusted secondary quote for the same
                        # distribution cannot undo an already published Tiingo correction.
                        continue
                    if before['source'] == item['source'] and before['source'] != 'Yahoo现金分派参考' and before['per_share'] != item['per_share']:
                        item['notification_basis'] = current_basis
                db.execute('INSERT OR REPLACE INTO corporate_actions VALUES (?,?,?)',(notice_id,instrument_id,json_dumps(item)))
                old={k:v for k,v in (before or {}).items() if k!='fetched_at'}
                current={k:v for k,v in item.items() if k!='fetched_at'}
                if old!=current:self.store.audit(db,'dividend_notice',notice_id,before,item,'更新公开分红公告，待本人核对，不自动入账')
            return self.withdraw_fund_notices(db, state, instrument_id, withdrawn_fund_dates) if withdrawn_fund_dates else []

    def sync_dividend_notices(self, inst, notices):
        notes = ['公告只进入待核对列表，不自动记收益']
        if getattr(notices, 'coverage', None):
            notes.append(notices.coverage)
        missing = []
        withdrawn_dates = set()
        listed_fund = inst['market'] in ('SH', 'SZ') and inst['type'] in ('etf', 'lof')
        if listed_fund or (inst['market'] == 'FUND' and notices):
            hints = market.fund_dividend_hints(inst)
            published_dates = {row['ex_date'] for row in notices}
            checked = [row for row in notices if hints.get(row['ex_date'])]
            unverified = published_dates - {row['ex_date'] for row in checked}
            as_of = str(today())
            missing = sorted(date for date in unverified if date <= as_of)
            if unverified - set(missing):
                notes.append('未到除息日的记录等待当日净值分红标记')
            # Only listed funds support automatic withdrawal. An incomplete or
            # lagging off-exchange source must not revoke a cached notice.
            if listed_fund:
                withdrawn_dates = {date for date, cash in hints.items() if not cash} - published_dates
            notices = checked

        withdrawn = self.cache_dividends(inst['id'], notices, withdrawn_fund_dates=withdrawn_dates)
        if withdrawn:
            notes.append('已撤下未入账的分红缓存：' + '、'.join(sorted(withdrawn)))
        item = dict(status='error' if missing else 'ok', count=len(notices),
                    date=max((row['ex_date'] for row in notices), default='—'),
                    source=notices[0]['source'] if notices else getattr(notices, 'source', '公开分红表'), notes=notes)
        if missing:
            item['message'] = '同代码净值缺少现金分红标记，未同步：' + '、'.join(missing)
        elif getattr(notices, 'coverage_error', None):
            item.update(status='error', message=notices.coverage_error)
        return item

    def cache_actions(self,instrument_id,actions):
        if not actions:return
        with self.store.transaction() as db:
            for action in actions:
                if action.get('kind')!='split_notice':continue
                key=uuid.uuid5(uuid.UUID(self.store.get_id()),'split|'+instrument_id+'|'+action['date']).hex
                item=dict(action,id=key,instrument_id=instrument_id,date=str(day(action['date'])),factor=ds(dec(action['factor'],positive=True)))
                db.execute('INSERT OR REPLACE INTO corporate_actions VALUES (?,?,?)',(key,instrument_id,json_dumps(item)))

    def reinvestment_estimate(self, portfolio_id, instrument_id, date, gross_amount):
        """Read-only estimate from the exact day's automatic fund unit NAV."""
        state = self.store.state()
        self.portfolio(state, portfolio_id)
        if not any(a['portfolio_id'] == portfolio_id and a['instrument_id'] == instrument_id
                   for a in state['allocations']):
            raise DomainError('标的不属于当前组合')
        inst = next(i for i in state['instruments'] if i['id'] == instrument_id)
        selected_date = day(date)
        if selected_date > today():
            raise DomainError('再投净值归属日不能在未来；请核对日期或手填实际确认份额')
        gross = dec(gross_amount, '再投总价', positive=True)
        result = {'portfolio_id': portfolio_id, 'instrument_id': instrument_id,
                  'date': str(selected_date), 'gross_amount': ds(gross), 'currency': inst['currency'],
                  'revision': state['revision'], 'reference': None, 'quantity': None,
                  'quantity_decimals': 2, 'rounding': 'ROUND_HALF_UP',
                  'status': 'unsupported_market', 'note': '仅场外基金支持按单位净值估算；请填写实际确认份额。'}
        if inst['market'] != 'FUND':
            return result
        quote = Market(state).price(instrument_id, selected_date, 'raw')
        if not quote or quote['date'] != str(selected_date):
            return dict(result, status='missing_nav', note='缺少所选日单位净值，请在投资组合的数据管理中同步该基金历史行情后重新读取，或填写实际确认份额。')
        nav = dec(quote['price'], '单位净值', positive=True)
        quantity = dec(gross / nav, '估算份额').quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
        result['reference'] = {'date': quote['date'], 'nav': ds(nav), 'source': quote['source']}
        if quantity <= 0:
            return dict(result, status='rounded_zero', note='估算份额四舍五入至两位小数后为0，请按确认单填写实际份额。')
        return dict(result, status='available', quantity=ds(quantity),
                    note='再投总价（不含手续费）÷当日单位净值，四舍五入至两位小数；仅供估算，请按确认单核对。')

    def dividend_candidates(self,portfolio_id,instrument_id=None,*,state=None,market_data=None):
        state=state or self.store.state();p=self.portfolio(state,portfolio_id)
        attached={a['instrument_id'] for a in state['allocations'] if a['portfolio_id']==portfolio_id}
        instruments={i['id']:i for i in state['instruments']};result=[]
        review_history = None
        for notice in state['corporate_actions']:
            if notice.get('kind')!='dividend_notice' or notice.get('status')=='withdrawn' or notice['instrument_id'] not in attached:continue
            if instrument_id and notice['instrument_id']!=instrument_id:continue
            if notice['ex_date']<p['start_date']:continue
            inst=instruments[notice['instrument_id']]
            decision=next((r for r in state['corporate_actions'] if r.get('kind')=='dividend_decision' and r.get('portfolio_id')==portfolio_id and r.get('notice_id')==notice['id']),None)
            existing=next((e for e in state['events'] if e['portfolio_id']==portfolio_id and e.get('source_dividend_id')==notice['id']),None)
            # keep_recorded links manual receipts without changing their source
            # fields. Consume that explicit link before trying the date heuristic.
            bound=next((e for e in state['events'] if decision and e['id']==decision.get('event_id') and
                e['portfolio_id']==portfolio_id and e.get('instrument_id')==inst['id'] and
                e['kind'] in ('DIVIDEND','REINVEST') and e.get('source_dividend_id') in (None,'',notice['id'])),None)
            manual=bound or next((e for e in state['events'] if e['portfolio_id']==portfolio_id and e.get('instrument_id')==inst['id'] and e['kind'] in ('DIVIDEND','REINVEST') and e['date']==notice['ex_date'] and not e.get('source_dividend_id')),None)
            recorded=existing or manual
            # Receipt corrections do not revoke the accepted entitlement. Only
            # an explicit notice confirmation/review advances the decision.
            reviewed=bool(bound and recorded and bound['id']==recorded['id'] and decision.get('mode')=='keep_recorded')
            baseline=decision.get('review_basis') if reviewed else (recorded or {}).get('dividend_basis')
            previous_basis = baseline
            if baseline:
                baseline=dict(baseline)
                # Confirming a notice has always required matching currencies;
                # the receipt therefore supplies this missing legacy basis fact.
                baseline.setdefault('currency',recorded['currency'])
                previous_basis = baseline
                us_reference = (inst['market'] == 'US' and (existing or reviewed)
                                and baseline.get('source') in (None, 'Yahoo现金分派参考'))
                hk_declaration = (inst['market'] == 'HK' and reviewed and baseline.get('currency') == 'HKD'
                                  and baseline.get('source') == 'Yahoo现金分派参考'
                                  and hk_usd_declaration_matches(notice, recorded, baseline)
                                  and not any(other['id'] != notice['id'] and other.get('kind') == 'dividend_notice'
                                              and other.get('status') != 'withdrawn' and other['instrument_id'] == inst['id']
                                              and other['ex_date'] == notice['ex_date'] for other in state['corporate_actions']))
                if hk_declaration or us_reference:
                    if review_history is None:
                        with self.store.connection() as db:
                            review_history = overseas_review_history(db, state, portfolio_id, instruments)
                    if hk_declaration:
                        baseline = audited_hk_basis(review_history, recorded, decision, notice, baseline)
                    else:
                        baseline = audited_us_basis(review_history, recorded, decision if reviewed else None, notice, baseline)
            cutoff=(day(notice['ex_date'])-timedelta(days=1)).isoformat() if inst['market'] in ('HK','US') else notice.get('record_date')
            if not cutoff and recorded:cutoff=(baseline or {}).get('record_date') or recorded.get('record_date')
            qty=None
            if cutoff and p['start_date']<=cutoff<=str(today()):
                if market_data is None: market_data=Market(state)
                ledger=Ledger(state,p,market=market_data)
                for op in ledger.ops:
                    if op[0]>cutoff:break
                    ledger.apply(op)
                pos=ledger.position(inst['id'])
                qty=sum((lot['quantity'] for lot in pos['lots'] if lot['available_on']<=cutoff),ZERO) if inst['market']=='FUND' else pos['quantity']
                if qty<=0 and not (existing or manual):continue
            relevant=any(e['portfolio_id']==portfolio_id and e.get('instrument_id')==inst['id'] and e['date']<=notice['ex_date'] for e in state['events'])
            if qty is None and not relevant and not recorded:continue
            gross=(qty*dec(notice['per_share'])).quantize(Decimal('.01'),rounding=ROUND_HALF_UP) if qty is not None and notice['currency']==inst['currency'] else None
            pending_date=notice['ex_date']>str(today())
            basis=reference_basis(notice,ds(qty) if qty is not None else None,cutoff,baseline)
            basis['estimated_gross']=ds(gross) if gross is not None else None
            changes = []
            if recorded and (baseline or existing):
                changes = review_changes(baseline, basis, keep_yahoo_hkd=reviewed and inst['market'] == 'HK',
                                         us_market=inst['market'] == 'US')
            elif manual and gross is not None and dec(manual['gross_amount']) != gross:
                changes = ['missing_basis']
            if reviewed and recorded['date']!=decision.get('event_date',baseline.get('ex_date',recorded['date'])):
                changes.append('event_date')
            changed=bool(changes)
            status='needs_review' if changed else 'confirmed' if existing else 'manual_recorded' if manual else 'ignored' if decision and decision.get('ignored') else 'future' if pending_date else 'pending'
            if inst['currency']!='CNY' and market_data is None: market_data=Market(state)
            rate=market_data.fx_series[inst['currency']].at(notice['ex_date']) if inst['currency']!='CNY' else {'rate':'1','date':notice['ex_date']}
            suggested={'kind':'DIVIDEND','portfolio_id':portfolio_id,'instrument_id':inst['id'],'date':notice['ex_date'],
                'gross_amount':ds(gross) if gross is not None else '', 'net_amount':ds(gross) if gross is not None else '',
                'tax':'0','fee':'0','tax_known':False,'ex_date_known':True,'pay_date':notice.get('pay_date') or '',
                'fx_rate':rate['rate'] if rate else '', 'fx_source_date':rate['date'] if rate else notice['ex_date'],
                'reason':'核对自动抓取分红：'+notice['source'],'source_dividend_id':notice['id'],'record_date':notice.get('record_date'),'dividend_basis':basis}
            if changed:
                suggested={**recorded,**{'gross_amount':ds(gross) if gross is not None and gross>0 else '',
                    'net_amount':ds(max(ZERO,gross-dec(recorded['tax']))) if gross is not None and gross>0 else '',
                    'tax_known':False,'source_dividend_id':notice['id'],'dividend_basis':basis,
                    'change_reason':'补录历史交易或公告变化后重新核对分红'}}
            result.append({'notice':notice,'instrument':inst,'portfolio_id':portfolio_id,'eligible_quantity':qty,'eligibility_date':cutoff,
                'estimated_gross':gross,'status':status,'event_id':(existing or manual or {}).get('id'),'suggested_event':suggested,
                'revision':state['revision'],'review_basis':basis,'review_changes':[CHANGE_LABELS[k] for k in changes],
                'review_revision':(decision or {}).get('review_revision',0),'review_decision':decision if reviewed else None,
                'recorded_event':recorded,'previous_basis':previous_basis,'gross_difference':gross-dec(recorded['gross_amount']) if recorded and gross is not None else None,
                'note':(('按登记日账本份额估算，税费、实际到账金额和再投确认份额须本人核对。' if notice['currency']==inst['currency'] else '派息币种与标的币种不一致，请先按实际到账核对并折算，未自动估算金额。')+notice.get('coverage_note',''))})
        return wire(sorted(result,key=lambda r:r['notice']['ex_date'],reverse=True))

    def confirm_dividend(self,notice_id,payload):
        with self.store.transaction(expected_revision=payload.get('expected_revision')) as db:
            state=self.store.state(db);pid=payload.get('portfolio_id')
            candidate=next((r for r in self.dividend_candidates(pid,state=state) if r['notice']['id']==notice_id),None)
            if not candidate:raise DomainError('未找到本组合有权益的分红公告，请先更新数据并核对持仓日期')
            if candidate['status'] in ('confirmed','manual_recorded'):raise DomainError('该分红已记账，请修改原流水，不能重复确认')
            if candidate['notice']['ex_date']>str(today()):raise DomainError('除息日未到，不能提前作为本期分红入账')
            if candidate['notice'].get('pay_date') and candidate['notice']['pay_date']<candidate['notice']['ex_date']:raise DomainError('该分派为先派付后除息的特殊安排，请按实际交割单手工核对，不直接确认公告')
            if candidate['notice']['currency']!=candidate['instrument']['currency']:raise DomainError('派息币种与标的不同，请先手工核对折算，不直接确认来源金额')
            if payload.get('kind') not in ('DIVIDEND','REINVEST'):raise DomainError('请选择现金分红或红利再投')
            if payload.get('dividend_basis')!=candidate['suggested_event']['dividend_basis']:raise DomainError('持仓或公告已变化，请刷新分红金额后重新核对')
            before=next((e for e in state['events'] if e['id']==candidate.get('event_id')),None) if candidate['status']=='needs_review' else None
            info=None;data=dict(payload,instrument_id=candidate['instrument']['id'],source_dividend_id=notice_id,dividend_basis=candidate['suggested_event']['dividend_basis'])
            data.pop('instrument',None)
            if data['kind']=='REINVEST':
                data['instrument']={k:candidate['instrument'][k] for k in ('code','market','name','currency','type')}
                state,data,info=self.inline_instrument(state,data)
            event,_,duplicate,_=self.prepared_event(state,data,before['id'] if before else None)
            if duplicate:raise DomainError('已存在相同分红流水，请核对原记录')
            self.persist_inline(db,info)
            db.execute('INSERT OR REPLACE INTO events VALUES (?,?,?,?,?,?,0)',(event['id'],pid,event['date'],event['sequence'],event['fingerprint'],json_dumps(event)))
            self.store.audit(db,'event',event['id'],before,event,'历史持仓变化后重新核对分红' if before else '本人核对公开分红后确认入账')
            decision_id='decision:'+pid+':'+notice_id
            decision={'id':decision_id,'kind':'dividend_decision','instrument_id':event['instrument_id'],'portfolio_id':pid,'notice_id':notice_id,'event_id':event['id'],'ignored':False,'review_revision':state['revision']+1,'updated_at':now()}
            db.execute('INSERT OR REPLACE INTO corporate_actions VALUES (?,?,?)',(decision_id,event['instrument_id'],json_dumps(decision)))
        return wire(event)

    def review_dividend(self,notice_id,payload):
        """Acknowledge the current reference without touching any event column."""
        revision=payload.get('expected_revision')
        if type(revision) is not int or revision<0:raise DomainError('分红核对必须提供读取时的 expected_revision')
        reason=str(payload.get('reason') or '').strip()
        if not reason:raise DomainError('请填写保留实际到账记录的核对说明')
        if payload.get('mode')!='keep_recorded':raise DomainError('请选择保留原分红记录')
        with self.store.transaction(expected_revision=revision) as db:
            state=self.store.state(db);pid=payload.get('portfolio_id')
            candidate=next((r for r in self.dividend_candidates(pid,state=state) if r['notice']['id']==notice_id),None)
            if not candidate or candidate['status']!='needs_review':raise DomainError('该分红没有待核对的原记录，请刷新后核对')
            event=candidate['recorded_event']
            if event['kind'] not in ('DIVIDEND','REINVEST') or event.get('instrument_id')!=candidate['instrument']['id']:
                raise DomainError('来源关联的原记录不是本标的的分红或再投，请先更正原流水')
            if payload.get('event_id')!=event['id']:raise DomainError('原分红流水不匹配，请刷新后核对')
            if payload.get('review_basis')!=candidate['review_basis']:raise DomainError('持仓或公告已变化，请刷新后重新核对')
            key='decision:'+pid+':'+notice_id
            before=next((r for r in state['corporate_actions'] if r['id']==key),None)
            decision=dict(id=key,kind='dividend_decision',portfolio_id=pid,instrument_id=event['instrument_id'],
                          notice_id=notice_id,event_id=event['id'],ignored=False,mode='keep_recorded',
                          review_basis=candidate['review_basis'],event_fingerprint=event_fingerprint(event),
                          event_date=event['date'],
                          review_revision=revision+1,reason=reason,updated_at=now())
            db.execute('INSERT OR REPLACE INTO corporate_actions VALUES (?,?,?)',(key,event['instrument_id'],json_dumps(decision)))
            self.store.audit(db,'dividend_decision',key,before,decision,reason)
        return wire(dict(decision=decision,event=event,revision=revision+1))

    def ignore_dividend(self,notice_id,payload):
        with self.store.transaction() as db:
            state=self.store.state(db);pid=payload.get('portfolio_id');self.portfolio(state,pid)
            notice=next((r for r in state['corporate_actions'] if r['id']==notice_id and r.get('kind')=='dividend_notice'),None)
            if not notice or not any(a['portfolio_id']==pid and a['instrument_id']==notice['instrument_id'] for a in state['allocations']):raise DomainError('分红公告不属于本组合标的')
            key='decision:'+pid+':'+notice_id;before=next((r for r in state['corporate_actions'] if r['id']==key),None)
            item=dict(before or {},id=key,kind='dividend_decision',instrument_id=notice['instrument_id'],portfolio_id=pid,notice_id=notice_id,ignored=bool(payload.get('ignored',True)),updated_at=now())
            db.execute('INSERT OR REPLACE INTO corporate_actions VALUES (?,?,?)',(key,notice['instrument_id'],json_dumps(item)))
            self.store.audit(db,'dividend_decision',key,before,item,'调整分红待核对提示，不影响资产收益')
        return item

    def transaction_rows(self, portfolio_id, instrument_id=None, *, state=None, profit_rows=None):
        state=state or self.store.state();portfolio=self.portfolio(state,portfolio_id)
        profit_rows=self.trade_results(portfolio_id,instrument_id,state=state) if profit_rows is None else profit_rows
        results={r['event']['id']:r for r in profit_rows};instruments={i['id']:i for i in state['instruments']};market_data=Market(state)
        owned=[e for e in state['events'] if e['portfolio_id']==portfolio_id and (not instrument_id or e.get('instrument_id')==instrument_id)]
        splits=split_effects(state,portfolio)
        rows=[]
        for event in owned:
            result=results.get(event['id']);legacy=portfolio.get('funding_mode')=='budget' and event['kind'] in ('DEPOSIT','OPENING_CASH','WITHDRAW','FX')
            rows.append({'event':event,'instrument':instruments.get(event.get('instrument_id')),
                'facts':transaction_facts(event,market_data,owned,split=splits.get(event['id'])),'actual':result['actual'] if result else None,
                'can_view_profit':result is not None,
                'can_edit':not legacy and not event.get('transfer_id'),'can_cancel':not legacy})
        return wire(sorted(rows,key=lambda r:(r['event']['date'],r['event']['sequence'],r['event']['id']),reverse=True))

    @cached_query
    def transaction_page(self, portfolio_id, instrument_id=None, **filters):
        from .transaction_query import paginate
        state = self.store.state()
        if instrument_id and not any(a['portfolio_id'] == portfolio_id and a['instrument_id'] == instrument_id for a in state['allocations']):
            raise DomainError('标的不属于当前组合')
        key = ('transaction-rows', state['revision'], portfolio_id, instrument_id)
        rows = self.store.cache.get(key)
        if rows is None:
            rows = self.transaction_rows(portfolio_id, instrument_id, state=state)
            self.store.cache[key] = rows
        allocations = [a for a in state['allocations'] if a['portfolio_id'] == portfolio_id]
        result = paginate(rows, allocations, **filters)
        result.update(portfolio_id=portfolio_id, instrument_id=instrument_id, revision=state['revision'])
        return result

    def trade_results(self, portfolio_id, instrument_id=None, *, state=None):
        state = state or self.store.state()
        portfolio = self.portfolio(state, portfolio_id)
        actual = lot_projection(state, portfolio)
        instruments = {i['id']: i for i in state['instruments']}
        todos = self.todo_items(state, portfolio_id)
        out = []
        for event in state['events']:
            if event['portfolio_id'] != portfolio_id or event['kind'] not in ('BUY', 'SELL', 'REINVEST'):
                continue
            if instrument_id and event['instrument_id'] != instrument_id:
                continue
            trade_date = event['reinvest_date'] if event['kind'] == 'REINVEST' else event['date']
            out.append({'event': event, 'instrument': instruments[event['instrument_id']], 'trade_date': trade_date,
                        'actual': actual.get(event['id']),
                        'todos': [t for t in todos if (t.get('instrument_id') or t.get('event', {}).get('instrument_id')) == event['instrument_id']]})
        return wire(sorted(out, key=lambda r: (r['trade_date'], r['event']['sequence'], r['event']['id']), reverse=True))

    def transaction_detail(self, portfolio_id, event_id):
        # Hold the store lock so facts, neighbors and revision history describe one revision.
        with self.store.connection() as db:
            state = self.store.state(db)
            self.portfolio(state, portfolio_id)
            raw = db.execute('SELECT data,deleted FROM events WHERE id=? AND portfolio_id=?', (event_id, portfolio_id)).fetchone()
            if not raw:
                raise DomainError('当前组合找不到这笔流水')
            event = json.loads(raw['data'])
            instrument_id = event.get('instrument_id')
            results = self.trade_results(portfolio_id, instrument_id, state=state) if instrument_id else []
            current = next((r for r in results if r['event']['id'] == event_id), None)
            owned = [e for e in state['events'] if e['portfolio_id'] == portfolio_id]
            history = [dict(r) for r in db.execute("SELECT * FROM revisions WHERE entity='event' AND entity_id=? ORDER BY id DESC", (event_id,))]
            for revision in history:
                for key in ('before_data', 'after_data'):
                    revision[key] = json.loads(revision[key]) if revision[key] is not None else None
            return wire({'portfolio_id': portfolio_id, 'revision': state['revision'], 'event': event,
                         'instrument': next((i for i in state['instruments'] if i['id'] == instrument_id), None),
                         'facts': transaction_facts(event, Market(state), owned,
                             split=split_effects(state,self.portfolio(state,portfolio_id)).get(event_id) if event['kind']=='SPLIT' and not raw['deleted'] else None),
                         'actual': current['actual'] if current and not raw['deleted'] else None,
                         'forward_performance': forward_performance(state, event) if current and not raw['deleted'] else None,
                         'todos': current['todos'] if current else [], 'cancelled': bool(raw['deleted']),
                         'neighbors': [{'id': r['event']['id'], 'date': r['trade_date'], 'kind': r['event']['kind']} for r in results] if current else [],
                         'revisions': history})

    def cache_prices(self, instrument_id, rows):
        counts = {'saved': 0, 'unchanged': 0}
        with self.store.transaction() as db:
            state = self.store.state(db)
            if not any(i['id'] == instrument_id for i in state['instruments']): raise DomainError('标的不存在')
            for row in rows:
                d = day(row.get('date'))
                if d > today(): raise DomainError('不能录入未来价格')
                kind = row.get('kind', 'raw')
                if kind not in ('raw', 'adjusted', 'total_return'): raise DomainError('价格序列口径无效')
                item = dict(row, instrument_id=instrument_id, date=d.isoformat(), kind=kind,
                            price=ds(dec(row.get('price'), '价格/净值', positive=True)),
                            manual=False, source=str(row.get('source') or '数据源同步')[:120], fetched_at=now())
                previous = db.execute('''SELECT data FROM prices WHERE instrument_id=? AND date=?
                    AND kind=? AND manual=0 ORDER BY id DESC LIMIT 1''', (instrument_id, item['date'], kind)).fetchone()
                meaningful = lambda value: {k: v for k, v in value.items() if k != 'fetched_at'}
                if previous and meaningful(json.loads(previous['data'])) == meaningful(item):
                    counts['unchanged'] += 1
                    continue
                db.execute('INSERT INTO prices(instrument_id,date,kind,manual,data) VALUES (?,?,?,?,?)',
                           (instrument_id, item['date'], kind, 0, json_dumps(item)))
                counts['saved'] += 1
            if counts['saved']:
                self.store.audit(db, 'price', instrument_id, None, {'count': counts['saved'], 'manual': False}, '同步价格序列，保留变化版本')
        return counts

    def save_fx(self, payload):
        c = currency(payload.get('currency'))
        if c == 'CNY': raise DomainError('CNY本位汇率固定为1')
        d = day(payload.get('date')); end = day(payload['end_date']).isoformat() if payload.get('end_date') else None
        if end and end <= d.isoformat(): raise DomainError('恢复自动的日期必须晚于生效日')
        mode = payload.get('mode', 'manual')
        if mode not in ('manual', 'daily', 'auto'): raise DomainError('汇率设置模式无效')
        item = {'currency': c, 'date': d.isoformat(), 'end_date': end, 'mode': mode,
                'rate': ds(dec(payload.get('rate'), '估值汇率', positive=True)) if mode != 'auto' else None,
                'manual': True, 'source': str(payload.get('source') or '手工估值设置')[:120], 'fetched_at': now()}
        with self.store.transaction() as db:
            action, before = self.store.upsert_fx(db, item)
            if action != 'unchanged':
                self.store.audit(db, 'fx', c + ':' + item['date'], before, item, '修改估值汇率；交易锁定率不变')
        return item

    def cache_fx(self, rows):
        counts = {'inserted': 0, 'updated': 0, 'unchanged': 0}
        with self.store.transaction() as db:
            for row in rows:
                c = currency(row.get('currency'))
                d = day(row.get('date'))
                if c == 'CNY' or d > today():
                    raise DomainError('只缓存不晚于今天的外币兑CNY日频汇率')
                item = {'currency': c, 'date': d.isoformat(),
                        'rate': ds(dec(row.get('rate'), '汇率', positive=True)),
                        'source': str(row.get('source') or '数据源同步')[:120],
                        'manual': False, 'fetched_at': now()}
                action, _ = self.store.upsert_fx(db, item)
                counts[action] += 1
        return counts

    def revisions(self, entity, entity_id):
        if entity == 'investment_note':
            raise DomainError('投资笔记请通过指定组合和标的的笔记接口读取')
        with self.store.connection() as db:
            rows = db.execute('SELECT * FROM revisions WHERE entity=? AND entity_id=? ORDER BY id DESC', (entity, entity_id)).fetchall()
            return [dict(r, before_data=json.loads(r['before_data']) if r['before_data'] else None,
                         after_data=json.loads(r['after_data']) if r['after_data'] else None) for r in rows]

    def transfer(self, payload):
        source_id, target_id = payload.get('source_id'), payload.get('target_id')
        if source_id == target_id: raise DomainError('转入和转出组合不能相同')
        state = self.store.state(); self.portfolio(state, source_id); self.portfolio(state, target_id)
        link = uid(); base = {'date': payload['date'], 'currency': payload.get('currency', 'CNY'),
                             'amount': payload['amount'], 'fx_rate': payload.get('fx_rate', '1'),
                             'reason': '组合间现金转移：' + str(payload.get('reason') or ''), 'transfer_id': link}
        with self.store.transaction() as db:
            state = self.store.state(db); created = []
            for pid, kind in ((source_id, 'WITHDRAW'), (target_id, 'DEPOSIT')):
                e, _, _, candidate = self.prepared_event(state, dict(base, portfolio_id=pid, kind=kind))
                db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,0)', (e['id'], pid, e['date'], e['sequence'], e['fingerprint'], json_dumps(e)))
                self.store.audit(db, 'event', e['id'], None, e, '组合现金转移（双边原子记账）')
                state = candidate; created.append(e)
        return wire(created)

    def csv_preview(self, text, category='events', portfolio_id=None, instrument_id=None):
        if category not in ('events','fx'): raise DomainError('价格仅通过数据源同步，不支持人工价格导入')
        if len(text.encode()) > 10 * 1024 * 1024: raise DomainError('CSV超过10MB')
        try: rows = list(csv.DictReader(io.StringIO(text.lstrip('\ufeff'))))
        except csv.Error as exc: raise DomainError('CSV格式无法读取') from exc
        if len(rows) > 30000: raise DomainError('一次最多导入30,000行')
        if not rows: raise DomainError('CSV为空，或缺少标题行')
        state = self.store.state(); preview = []; errors = []; seen = set()
        for n, raw in enumerate(rows, 2):
            raw = {str(k).strip(): v for k, v in raw.items() if k is not None}
            try:
                if category == 'events':
                    payload = dict(raw, portfolio_id=portfolio_id)
                    # Legacy CSV columns are ignored and cannot reintroduce retired tags.
                    payload.pop('tags', None)
                    if payload.get('region') == '混合': payload['region'] = '未分类'
                    instrument_input=None
                    if payload.get('code') and str(payload.get('kind','')).upper() in ('BUY','OPENING_POSITION','SUBSCRIBE_PENDING','REINVEST') and not any(i['id']==payload.get('instrument_id') for i in state['instruments']):
                        instrument_input={'market':payload.get('market') or ('HK' if len(payload['code'])==5 else 'CN'),
                                          'code':payload['code'],'name':payload.get('name') or '',
                                          'currency':payload.get('currency') or 'CNY'}
                        state_for_row,payload,_=self.inline_instrument(state,dict(payload,instrument=instrument_input))
                    else:state_for_row=state
                    if not payload.get('instrument_id') and payload.get('code'):
                        matching = [i for i in state['instruments'] if i['code'] == payload['code'].zfill(5 if raw.get('market') == 'HK' else 6) and (not raw.get('market') or i['market'] == raw['market'])]
                        if len(matching) != 1: raise DomainError('请用instrument_id或准确市场+代码指定标的')
                        payload['instrument_id'] = matching[0]['id']
                    source_id = raw.get('event_id') or None
                    e, duplicate, candidate = self.prepared_csv_event(state_for_row, payload, source_id)
                    if not source_id: duplicate = duplicate or (e['fingerprint'] if e['fingerprint'] in seen else None)
                    seen.add(e['fingerprint'])
                    if not duplicate: state = candidate
                    preview.append({'line': n, 'data': e, 'source_event_id': source_id,'instrument_input':instrument_input, 'duplicate': bool(duplicate)})
                elif category == 'fx':
                    d = day(raw.get('date')); c = currency(raw.get('currency'))
                    if d > today() or c == 'CNY': raise DomainError('请导入不晚于今天的HKD/USD汇率')
                    preview.append({'line': n, 'data': {'date': str(d), 'currency': c, 'rate': ds(dec(raw.get('rate'), '汇率', positive=True)), 'manual': True, 'mode': 'daily', 'source': raw.get('source') or '手工CSV', 'fetched_at': now()}, 'duplicate': False})
                else: raise DomainError('CSV类型无效')
            except (DomainError, ValueError, KeyError, json.JSONDecodeError) as exc:
                errors.append({'line': n, 'message': str(exc)})
        return wire({'rows': preview, 'errors': errors, 'count': len(rows), 'duplicates': sum(r['duplicate'] for r in preview),
                     'category': category, 'portfolio_id': portfolio_id, 'instrument_id': instrument_id})

    def prepared_csv_event(self, state, payload, source_id=None):
        if source_id and not re.fullmatch(r'[a-f0-9]{32}', source_id): raise DomainError('event_id须保留本应用导出的32位ID，手工模板可留空')
        existing = next((e for e in state['events'] if e['id'] == source_id), None) if source_id else None
        if isinstance(payload.get('sell_lots'),str) and payload['sell_lots']:
            try:payload=dict(payload,sell_lots=json.loads(payload['sell_lots']))
            except json.JSONDecodeError:raise DomainError('卖出关联批次JSON无效') from None
        if isinstance(payload.get('dividend_basis'),str) and payload['dividend_basis']:
            try:payload=dict(payload,dividend_basis=json.loads(payload['dividend_basis']))
            except json.JSONDecodeError:raise DomainError('分红核对基准JSON无效') from None
        if existing:
            if existing['portfolio_id'] != payload.get('portfolio_id'): raise DomainError('原event_id属于另一组合，不能移动流水')
            portfolio = self.portfolio(state, existing['portfolio_id'])
            instruments = {i['id']: i for i in state['instruments']}
            allocation = next((a for a in state['allocations'] if a['portfolio_id'] == portfolio['id'] and a['instrument_id'] == payload.get('instrument_id')), None)
            event = normalize_event(payload, portfolio, instruments, allocation)
            if event_fingerprint(existing) != event_fingerprint(event):
                raise DomainError('同一event_id内容已变化，请通过流水更正并留痕，不能用CSV覆盖')
            return existing, True, state
        event, _, duplicate, candidate = self.prepared_event(state, payload)
        if source_id:
            with self.store.connection() as db:
                cancelled = db.execute('SELECT deleted FROM events WHERE id=?', (source_id,)).fetchone()
            if cancelled: raise DomainError('此event_id已取消，不能通过CSV恢复；请新建正确记录')
            generated_id = event['id']; event['id'] = source_id
            candidate = dict(candidate, events=[e for e in candidate['events'] if e['id'] != generated_id] + [event])
            Ledger(candidate, self.portfolio(state, event['portfolio_id'])).validate()
            duplicate = False  # Distinct original IDs preserve intentionally identical fills.
        return event, duplicate, candidate

    def csv_import(self, text, category, portfolio_id=None, instrument_id=None):
        preview = self.csv_preview(text, category, portfolio_id, instrument_id)
        if preview['errors']: raise DomainError('CSV有错误，请修正后整批导入；没有写入任何行')
        records = [r for r in preview['rows'] if not r['duplicate']]
        rows = [r['data'] for r in records]; imported = 0
        with self.store.transaction(protected='before-import-' + uid()) as db:
            state = self.store.state(db)
            if category == 'events':
                for row in records:
                    info=None;current=state;payload=row['data']
                    if row.get('instrument_input'):current,payload,info=self.inline_instrument(state,dict(payload,instrument=row['instrument_input']))
                    event, duplicate, candidate = self.prepared_csv_event(current, payload, row.get('source_event_id'))
                    if duplicate: continue
                    self.persist_inline(db,info)
                    db.execute('INSERT INTO events VALUES (?,?,?,?,?,?,0)', (event['id'], event['portfolio_id'], event['date'], event['sequence'], event['fingerprint'], json_dumps(event)))
                    self.store.audit(db, 'event', event['id'], None, event, 'CSV批量导入')
                    state = candidate
                    imported += 1
            else:
                for e in rows:
                    self.store.upsert_fx(db, e)
            self.store.audit(db, 'import', uid(), None, {'category': category, 'count': len(rows)}, '整批CSV原子导入')
        return {'imported': imported if category == 'events' else len(rows), 'skipped_duplicates': preview['duplicates']}

    def csv_export(self, portfolio_id):
        state = self.store.state(); self.portfolio(state, portfolio_id)
        fields = ['event_id', 'kind', 'date', 'sequence', 'instrument_id', 'market','code','name','currency', 'amount', 'quantity', 'price', 'gross_amount', 'fee', 'tax',
                  'fx_rate', 'fx_type', 'fx_source_date', 'payment_date', 'confirmation_date', 'net_amount', 'pay_date', 'pay_fx_rate',
                  'reinvest_quantity', 'reinvest_price', 'reinvest_gross_amount', 'reinvest_date', 'reinvest_fx_rate', 'pay_fx_source_date', 'pay_fx_type', 'reinvest_fx_source_date', 'reinvest_fx_type', 'tax_known', 'ex_date_known',
                  'from_currency', 'to_currency', 'from_amount', 'to_amount', 'from_fx_rate', 'to_fx_rate', 'factor',
                  'new_quantity', 'new_cost', 'historical_cost', 'initial_net_invested', 'asset_class', 'region', 'reason', 'external_ref', 'reservation_id', 'transfer_id','source_dividend_id','source_split_id','sell_lots','dividend_basis','record_date','related_event_id','costs_combined']
        buf = io.StringIO(); writer = csv.DictWriter(buf, fieldnames=fields, extrasaction='ignore'); writer.writeheader()
        for e in state['events']:
            if e['portfolio_id'] == portfolio_id:
                inst=next((i for i in state['instruments'] if i['id']==e.get('instrument_id')),{})
                writer.writerow(dict(e, event_id=e['id'], market=inst.get('market',''),code=inst.get('code',''),name=inst.get('name',''),sell_lots=json_dumps(e.get('sell_lots',[])) if e.get('sell_lots') else '',dividend_basis=json_dumps(e['dividend_basis']) if e.get('dividend_basis') else ''))
        return '\ufeff' + buf.getvalue()

    def export_backup(self, *, for_download=False):
        with self.store.lock:
            with self.store.connection() as db:
                backup_archive.check_database_capacity(db)
            snapshot = self.store.backup()
            sidecar = snapshot.with_suffix('.notes.zip')
            target = snapshot.with_suffix('.zip')
            pending = target.with_name(target.name + '.pending-' + uid())
            try:
                backup_archive.check_size(snapshot.stat().st_size, '备份数据库')
                with zipfile.ZipFile(sidecar) as notes:
                    backup_archive.write_archive(
                        pending, snapshot, ((name, notes.read(name)) for name in notes.namelist()),
                        schema=SCHEMA, application=NAME,
                    )
                backup_archive.check_size(pending.stat().st_size, '备份ZIP')
                with pending.open('rb') as handle:
                    os.fsync(handle.fileno())
                os.link(pending, target)
                directory_fd = os.open(self.store.backups, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
                snapshot.unlink()
                sidecar.unlink()
            finally:
                pending.unlink(missing_ok=True)
            if for_download:
                self.active_backup_downloads.add(target)
            backup_archive.prune_manual_archives(self.store.backups, in_use=self.active_backup_downloads | {target})
            return target

    def finish_backup_download(self, path, *, prune=True):
        with self.store.lock:
            self.active_backup_downloads.discard(path)
            if prune:
                backup_archive.prune_manual_archives(self.store.backups, in_use=self.active_backup_downloads)

    def backup_download(self):
        with self.store.lock:
            return self.export_backup().read_bytes()

    def restore(self, content):
        if isinstance(content, bytes):
            backup_archive.check_size(len(content), '备份ZIP')
            source = io.BytesIO(content)
        else:
            backup_archive.check_size(content.stat().st_size, '备份ZIP')
            source = content

        with tempfile.TemporaryDirectory(prefix='restore-db-', dir=self.store.directory) as staging:
            database = Path(staging) / 'portfolio.sqlite'
            files = self._extract_backup(source, database)
            with self.job_lock:
                if self.syncing:
                    raise DomainError('行情仍在更新，请更新结束后恢复备份，避免写入相互覆盖')
                preserved = self.store.restore(database, files)
                self.upgrade_budget_model()
        return {'restored': True, 'preserved_backup': preserved}

    def _extract_backup(self, source, database):
        try:
            with zipfile.ZipFile(source) as z:
                entries = z.infolist()
                if len(entries) > 10000 or len({i.filename for i in entries}) != len(entries):
                    raise DomainError('备份包含重复文件名或文件数超过10000')
                if any((i.external_attr >> 16) & 0o170000 == 0o120000 or i.flag_bits & 1 for i in entries):
                    raise DomainError('备份不能包含符号链接或加密文件')
                info = z.getinfo('portfolio.sqlite')
                backup_archive.check_size(info.file_size, '备份解压后的SQLite')
                if z.getinfo('manifest.json').file_size > 1024 * 1024:
                    raise DomainError('备份清单过大')
                manifest = json.loads(z.read('manifest.json'))
                if not isinstance(manifest, dict) or manifest.get('format', 1) not in (1, 2):
                    raise DomainError('备份格式不受支持')
                expected = manifest.get('note_files', {})
                if not isinstance(expected, dict) or set(z.namelist()) != {'portfolio.sqlite', 'manifest.json', *expected}:
                    raise DomainError('备份文件与清单不一致')
                if backup_archive.extract_database(z, database, info) != manifest.get('sha256'):
                    raise DomainError('备份校验码不匹配')
                files = {}
                total = 0
                for name, checksum in expected.items():
                    validate_path(name)
                    size = z.getinfo(name).file_size
                    total += size
                    if size > MAX_NOTE_BYTES or total > MAX_NOTES_BYTES:
                        raise DomainError('笔记文件超过单篇1 MiB或总计128 MiB限制')
                    files[name] = z.read(name)
                    if hashlib.sha256(files[name]).hexdigest() != checksum:
                        raise DomainError('备份笔记文件校验码不匹配，现有账本未替换')
                return files
        except (zipfile.BadZipFile, KeyError, UnicodeDecodeError, json.JSONDecodeError):
            raise DomainError('请选择本应用导出的完整ZIP备份') from None

    def _sync_instrument_prices(self, inst, state, start, full, job):
        try:
            existing = [r['date'] for r in state['prices'] if r['instrument_id'] == inst['id'] and r['kind'] == inst.get('series_kind','raw') and not r.get('manual')]
            first_purchase=min((e['date'] for e in state['events'] if e.get('instrument_id')==inst['id'] and e['kind']=='BUY'),default=None)
            history_start=str(month_after(day(first_purchase),-6)) if first_purchase else start
            requested=inst.get('quote_history_requested_start')
            backfill=not requested or requested>history_start
            beginning = history_start if full or backfill or not existing else max(history_start, (day(max(existing)) - timedelta(days=7)).isoformat())
            result = market.quotes(inst, beginning, today().isoformat(), adjusted_start=history_start)
            raw = [r for r in result['rows'] if r['kind'] == inst.get('series_kind','raw')]
            if not raw:raise market.ProviderError('未返回该标的有效价格，历史请求范围未推进')
            price_counts = self.cache_prices(inst['id'], result['rows'])
            self.cache_actions(inst['id'],result.get('actions',[]))
            # Remember the successful requested range, including a fund
            # launched later than that range, to avoid daily full retries.
            with self.store.transaction() as db:
                fresh=db.execute('SELECT data FROM instruments WHERE id=?',(inst['id'],)).fetchone()
                if fresh:
                    obj=json.loads(fresh['data']);obj['quote_history_requested_start']=min(history_start,obj.get('quote_history_requested_start') or history_start)
                    db.execute('UPDATE instruments SET data=? WHERE id=?',(json_dumps(obj),inst['id']))
            if result.get('name') and not inst.get('custom_name') and not inst.get('builtin'):
                with self.store.transaction() as db:
                    fresh = db.execute('SELECT identity,data FROM instruments WHERE id=?', (inst['id'],)).fetchone()
                    if fresh:
                        obj = json.loads(fresh['data'])
                        if not obj.get('custom_name'):
                            obj['name'] = result['name']
                            db.execute('UPDATE instruments SET data=? WHERE id=?', (json_dumps(obj), inst['id']))
            job['items'].append({'source_kind':'prices','instrument_id':inst['id'],'name': inst['code'] + ' ' + (result.get('name') or inst['name']), 'status': 'ok', 'count': len(raw), 'saved':price_counts['saved'], 'unchanged':price_counts['unchanged'], 'date': max(r['date'] for r in raw), 'source': result['source'], 'notes': result['notes']})
        except Exception as exc:
            job['items'].append({'source_kind':'prices','instrument_id':inst['id'],'name': inst['code'], 'status': 'error', 'message': str(exc)[:500]})

    def _overseas_retry_kinds(self, instrument_id, *, include_unknown=True):
        latest = {}
        for job in self.store.jobs():
            for item in job.get('items', []):
                if item.get('instrument_id') == instrument_id:
                    latest.setdefault(item.get('source_kind'), item.get('status'))
        # An in-process retry can outlive the 20 most recent display jobs.
        with self.job_lock:
            for kind, outcome in self.overseas_outcomes.get(instrument_id, {}).items():
                latest.setdefault(kind, outcome)
        return {kind for kind in ('prices', 'dividends')
                if latest.get(kind) == 'error' or (include_unknown and kind not in latest)}

    def _track_overseas_results(self, instruments, items, *, automatic):
        overseas = {i['id'] for i in instruments if i['market'] in ('US', 'HK')}
        with self.job_lock:
            for item in items:
                target, kind = item.get('instrument_id'), item.get('source_kind')
                if target not in overseas or kind not in ('prices', 'dividends'):
                    continue
                self.overseas_outcomes.setdefault(target, {})[kind] = item['status']
                if (automatic and item['status'] == 'error'
                        and any(code in item.get('message', '') for code in ('HTTP 403', 'HTTP 429'))):
                    self.overseas_retries.setdefault(target, time.monotonic() + 600)

    def dispatch_overseas_retries(self, submit):
        # The existing scheduler owns write guards, policy settings and shutdown.
        with self.job_lock:
            due = [k for k, deadline in self.overseas_retries.items() if deadline <= time.monotonic()]
        for target in due:
            with self.store.connection() as db:
                exists = db.execute('SELECT 1 FROM instruments WHERE id=?', (target,)).fetchone()
            if exists and self._overseas_retry_kinds(target, include_unknown=False):
                submit(target)
            with self.job_lock:
                self.overseas_retries.pop(target, None)

    def start_sync(self, instrument_id=None, *, full=False, trigger='manual_update', _triggers=None, _queued=False, scopes=None, fx_currencies=None):
        fx_currencies=set(fx_currencies if fx_currencies is not None else ('HKD','USD'))
        if not fx_currencies or not fx_currencies.issubset({'HKD','USD'}): raise DomainError('汇率币种无效')
        scopes=set(scopes if scopes is not None else ('quotes','fx'))
        if not scopes or not scopes.issubset({'quotes','fx'}): raise DomainError('无效的行情或汇率更新范围')
        causes=set(_triggers or [trigger])
        if not causes or not causes.issubset(TRIGGERS):raise DomainError('无效的更新触发原因')
        if causes.issubset({'startup', 'schedule'}):
            # A fresh installation stays empty, including jobs and FX caches.
            # Existing investment or family records retain automatic syncing.
            from .family_domain import TABLES
            with self.store.connection() as db:
                populated = any(db.execute('SELECT 1 FROM '+table+' LIMIT 1').fetchone()
                                for table in ('portfolios', 'instruments', *TABLES))
            if not populated:
                return {'skipped': True, 'reason': 'empty_ledger'}
        with self.job_lock:
            if self.syncing:
                pending=self.pending_sync.setdefault(instrument_id or '*',{'full':False,'triggers':set(),'scopes':set(),'fx_currencies':set()})
                pending['full'] |= full
                pending['triggers'].update(causes)
                pending['scopes'].update(scopes)
                pending['fx_currencies'].update(fx_currencies)
                return {'already_running': True,'queued':True}
            self.syncing = True
        job = {'id': uid(), 'created_order': time.time_ns(), 'status': 'running', 'started_at': now(), 'items': [], 'message': '正在更新本地缓存',
               'instrument_id':instrument_id,'full':full,'scopes':sorted(scopes),**trigger_metadata(causes,_queued)}
        self.store.save_job(job)
        def work():
            try:
                state = self.store.state(); instruments = state['instruments']
                if instrument_id: instruments = [i for i in instruments if i['id'] == instrument_id]
                overseas_retry = (causes == {'retry'} and instrument_id and len(instruments) == 1
                                  and instruments[0]['market'] in ('HK', 'US') and 'quotes' in scopes)
                retry_kinds = self._overseas_retry_kinds(instrument_id) if overseas_retry else {'prices', 'dividends'}
                start = min((p['start_date'] for p in state['portfolios']), default=(today() - timedelta(days=90)).isoformat())
                start = (day(start) - timedelta(days=14)).isoformat()
                # Only public symbol/date queries leave the device. No portfolio data is transmitted.
                for c in (sorted(fx_currencies) if 'fx' in scopes and not overseas_retry else ()):
                    try:
                        existing = [r['date'] for r in state['fx'] if r['currency'] == c and not r.get('manual')]
                        beginning = start if full or not existing else max(start, (day(max(existing)) - timedelta(days=7)).isoformat())
                        rows = market.exchange_rates(c, beginning, today().isoformat())
                        # The latest feed may contain a newer date than a market's last close.
                        latest = market.exchange_rates(c)
                        by_date = {r['date']: r for r in rows + latest}
                        counts = self.cache_fx(by_date.values())
                        job['items'].append({'source_kind':'fx','currency':c,'name': c + '/CNY', 'status': 'ok', 'count': len(by_date), **counts, 'date': max(by_date), 'source': latest[-1]['source']})
                    except Exception as exc:
                        job['items'].append({'source_kind':'fx','currency':c,'name': c + '/CNY', 'status': 'error', 'message': str(exc)[:500]})
                    self.store.save_job(job)
                for inst in (instruments if 'quotes' in scopes else []):
                    if inst['market'] == 'CUSTOM':
                        job['items'].append({'source_kind':'prices','instrument_id':inst['id'],'name':inst['name'],'status':'error','message':'该标的暂无可用同步数据源，请检查代码或稍后重试'})
                        self.store.save_job(job)
                        continue
                    if inst['market'] in ('SH','SZ') and inst['type']=='stock':
                        try:
                            review_notes=[]
                            actions=dividends.fetch_stock_splits(inst,notes=review_notes)
                            self.cache_actions(inst['id'],actions)
                            job['items'].append({'source_kind':'corporate_actions','instrument_id':inst['id'],'name':inst['code']+' 企业行动数据','status':'ok','count':len(actions),'source':'东方财富·已实施权益分派','notes':['仅生成待核对事项；确认后才调整份额，总成本不变',*review_notes]})
                        except Exception as exc:
                            job['items'].append({'source_kind':'corporate_actions','instrument_id':inst['id'],'name':inst['code']+' 企业行动数据','status':'error','message':str(exc)[:500]})
                    if 'prices' in retry_kinds:
                        self._sync_instrument_prices(inst, state, start, full, job)
                    if 'dividends' in retry_kinds and not inst.get('builtin') and inst['type']!='index':
                        try:
                            notices=dividends.fetch_notices(inst)
                            if notices is None:
                                job['items'].append({'source_kind':'dividends','instrument_id':inst['id'],'name':inst['code']+' 分红','status':'manual','message':'暂未提供适用的分红源，可手工核对录入'})
                            else:
                                item = self.sync_dividend_notices(inst, notices)
                                job['items'].append(dict(item, source_kind='dividends', instrument_id=inst['id'],
                                                         name=inst['code']+' 分红'))
                        except Exception as exc:
                            job['items'].append({'source_kind':'dividends','instrument_id':inst['id'],'name':inst['code']+' 分红','status':'error','message':str(exc)[:500]})
                    self.store.save_job(job)
                job['status'] = 'partial' if any(r['status'] == 'error' for r in job['items']) else 'complete'
                job['message'] = '部分数据未更新；旧缓存保留，可重试' if job['status'] == 'partial' else '更新完成'
                self._track_overseas_results(instruments, job['items'], automatic=bool(causes & {'startup', 'schedule'}))
            except Exception as exc:
                job.update(status='error', message=str(exc)[:500])
            finally:
                job['finished_at'] = now(); self.store.save_job(job)
                with self.job_lock:
                    self.syncing = False
                    pending=self.pending_sync;self.pending_sync={}
                if pending:
                    if '*' in pending:
                        self.start_sync(full=any(r['full'] for r in pending.values()),
                            _triggers=set().union(*(r['triggers'] for r in pending.values())),_queued=True,scopes=set().union(*(r['scopes'] for r in pending.values())),fx_currencies=set().union(*(r['fx_currencies'] for r in pending.values())))
                    else:
                        for target,request in sorted(pending.items()):
                            self.start_sync(target,full=request['full'],_triggers=request['triggers'],_queued=True,scopes=request['scopes'],fx_currencies=request['fx_currencies'])
        threading.Thread(target=work, daemon=True, name='portfolio-market-update').start()
        return {'job_id': job['id'], 'status': 'running'}
