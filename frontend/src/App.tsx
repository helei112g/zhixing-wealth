import React, {useEffect, useRef, useState} from 'react';
import {Bell, TrendingUp, Home, ArrowDownToLine, ArrowLeft, ArrowUpRight, BookOpen, Check, ChevronRight, CircleDollarSign, Copy, Database, Edit3, Layers3, LayoutDashboard, List, LoaderCircle, PieChart, Plus, RefreshCw, Settings2, ShieldCheck, Wallet} from 'lucide-react';
import {FamilyPage,NotificationSettings} from './family_ui';
import {Sidebar} from './sidebar_ui';
import {ResearchPage} from './research_ui';
import {WaterlevelPage} from './waterlevel_ui';
import {ResearchDataPage} from './research_data_ui';
import {UpdateHistory} from './sync_ui';
import {DataUpdateSettings,SettingsPriceCache} from './settings_price_cache';
import {api, amount, units, marketKey, recordMarketKey, marketNames, kindNames, money, Obj, percent, query, signedMoney, tone} from './api';
import {Button, Chips, Empty, ErrorBox, Field, Metric, Modal, Notice, Panel, PerformanceChart, PriceChart} from './components';
import {TradeDetailDrawer} from './trade_detail_ui';
import {InvestmentNotes} from './notes_ui';
import {InstrumentSummary} from './instrument_ui';
import {HoldingAnalysisPage} from './holding_analysis_ui';
import {DeletePurchasePlanModal,PurchasePlanForm} from './allocation_ui';
import {HoldingsTable} from './holdings_ui';
import {OverviewSummary,PortfolioIntroduction,CurveQuality} from './overview_ui';
import {PortfolioOverview} from './portfolio_overview_ui';
import {TransactionList} from './transaction_list';
import {DeleteEventModal} from './deletion_ui';
import {PerformanceCalendar} from './calendar_ui';
import {useReminders,RemindersBanner,ReminderCenter} from './reminders_ui';
import {DividendInbox,DividendNotices} from './dividend_ui';
import {CsvForm, EventForm, FxForm, PlanForm, PortfolioForm, RestoreForm} from './forms';

const pageNames:Record<string,string>={family:'资产分析',reminders:'提醒中心',overview:'组合收益',portfolio:'组合详情',holdings:'持仓标的',detail:'标的详情',ledger:'交易记录',holding_analysis:'持仓分析',settings:'全局设置',research:'指数研究',waterlevel:'市场水位',portfolio_data:'数据管理',research_data:'数据管理'};
const standalonePages=['family','reminders','settings','research','waterlevel','portfolio_data','research_data','overview'];
const portfolioHeaderPages=['portfolio','holdings','holding_analysis','ledger'];
const pageIcons:Record<string,React.ReactNode>={reminders:<Bell size={17}/>,overview:<LayoutDashboard size={17}/>,holdings:<PieChart size={17}/>,holding_analysis:<TrendingUp size={17}/>,ledger:<List size={17}/>,settings:<Settings2 size={17}/>};

const familyPages:Record<string,string>={overview:'总览',analysis:'趋势分析',insurance:'保险',income:'收入/开支',assets:'资产更新'};
const familyIcons:Record<string,React.ReactNode>={overview:<Home size={17}/>,analysis:<TrendingUp size={17}/>,insurance:<ShieldCheck size={17}/>,income:<CircleDollarSign size={17}/>};

export default function App(){
 const [initialRoute]=useState(()=>new URLSearchParams(location.search));
 const portfolioLink=['overview','portfolio'].includes(initialRoute.get('page')||'')&&
  !['family','reminders','dividend'].some(key=>initialRoute.has(key));
 const [page,Page]=useState(()=>{
  if(initialRoute.has('reminders')||initialRoute.get('family')==='reminders')return 'reminders';
  if(initialRoute.has('family'))return 'family';
  if(initialRoute.has('dividend')||initialRoute.get('page')==='portfolio')return 'portfolio';
  return initialRoute.get('page')==='overview'?'overview':'family';
 });
 const [boot,Boot]=useState<Obj|null>(null),[pid,Pid]=useState(()=>initialRoute.get('dividend')||initialRoute.get('portfolio')||localStorage.getItem('portfolio.selected')||''),[inst,Inst]=useState(''),[version,V]=useState(0),[modal,M]=useState<Obj|null>(null),[toast,T]=useState(''),[error,E]=useState('');
 const reloadFlight=useRef<Promise<Obj|undefined>|null>(null);
 const reloadSequence=useRef(0),[bootLoading,BootLoading]=useState(true);
 const [familyLedger,SetFamilyLedger]=useState({filter:'all',selected:''}),[returnToLedger,ReturnToLedger]=useState(false);
 const [familyTab,FamilyTab]=useState(new URLSearchParams(location.search).get('family')==='reminders'?'overview':new URLSearchParams(location.search).get('family')||'overview');
 const notificationOpened=useRef(false);
 useEffect(()=>{const target=initialRoute.get('dividend');if(boot&&target&&!notificationOpened.current&&boot.portfolios.some((p:Obj)=>p.id===target)){notificationOpened.current=true;Pid(target);Page('portfolio');M({kind:'dividends'});}},[boot,initialRoute]);
 const [tradeId,TradeId]=useState(''),[tradeOpen,TradeOpen]=useState(false);
 const [dashboard,D]=useState<Obj|null>(null),[detail,Detail]=useState<Obj|null>(null),[loading,L]=useState(false),[polling,Polling]=useState(false),[jobs,Jobs]=useState<Obj[]>([]);
 const [grain,Grain]=useState('month'),[range,Range]=useState('all'),[start,Start]=useState(''),[end,End]=useState('');
 const reminders=useReminders(version+':'+JSON.stringify(jobs));
 const overviewScope=page==='portfolio';const p=boot?.portfolios.find((p:Obj)=>p.id===pid);const expectedScope=overviewScope?'overview':'latest';const dash=dashboard?.portfolio?.id===pid&&dashboard.scope===expectedScope?dashboard:null;const currentDetail=detail?.portfolio?.id===pid&&detail?.holding?.instrument_id===inst?detail:null;
 function reload(force=false):Promise<Obj|undefined>{if(reloadFlight.current){if(force)return reloadFlight.current.catch(()=>{}).then(()=>reload());return reloadFlight.current;}const run=async()=>{const sequence=++reloadSequence.current;BootLoading(true);try{const value=await api('/bootstrap');if(sequence!==reloadSequence.current)return;Boot(value);Jobs(value.jobs||[]);Polling(value.syncing);Pid(old=>value.portfolios.some((p:Obj)=>p.id===old)?old:(value.portfolios.find((p:Obj)=>!p.archived)||value.portfolios[0])?.id||'');E('');V(v=>v+1);return value;}finally{if(sequence===reloadSequence.current)BootLoading(false);}};const promise=run().finally(()=>{if(reloadFlight.current===promise)reloadFlight.current=null;});reloadFlight.current=promise;return promise;}
 useEffect(()=>{reload().catch(e=>E(e.message));},[]);
 useEffect(()=>{localStorage.setItem('portfolio.selected',pid);},[pid]);
 useEffect(()=>{if(!pid||!boot||standalonePages.includes(page))return;let active=true;L(true);const from=!overviewScope?'':range==='year'?String(boot.today).slice(0,4)+'-01-01':range==='quarter'?new Date(Date.parse(boot.today+'T12:00:00Z')-90*86400000).toISOString().slice(0,10):range==='custom'?start:'';api('/portfolios/'+pid+'/dashboard?'+query({grain:overviewScope?grain:undefined,view:overviewScope?'full':'summary',start:from,end:overviewScope&&range==='custom'?end:''})).then(v=>{if(active)D({...v,scope:overviewScope?'overview':'latest'});}).catch(e=>{if(active)E(e.message);}).finally(()=>{if(active)L(false);});return()=>{active=false;};},[pid,version,grain,range,start,end,overviewScope,standalonePages.includes(page)]);
 useEffect(()=>{if(page!=='detail'||!pid||!inst)return;let active=true;api('/portfolios/'+pid+'/instruments/'+inst).then(v=>{if(active)Detail({...v,_clientVersion:version});}).catch(e=>{if(active)E(e.message);});return()=>{active=false;};},[pid,inst,page,version]);
 useEffect(()=>{if(!polling)return;const timer=setInterval(()=>api('/jobs').then(v=>{Jobs(v.jobs);if(!v.syncing){Polling(false);reload().catch(e=>E(e.message));}}).catch(e=>E(e.message)),2200);return()=>clearInterval(timer);},[polling]);
 useEffect(()=>{if(!toast)return;const timer=setTimeout(()=>T(''),4500);return()=>clearTimeout(timer);},[toast]);
 useEffect(()=>{TradeId('');TradeOpen(false);},[pid]);
 useEffect(()=>{if(!boot)return;let alive=true,busy=false;const refresh=async()=>{if(document.hidden||busy)return;busy=true;try{const r=await api('/family/revision');if(alive&&(r.revision!==boot.revision||(r.today&&r.today!==boot.today)))await reload();}catch{}finally{busy=false;}};const timer=setInterval(refresh,2000);window.addEventListener('focus',refresh);return()=>{alive=false;clearInterval(timer);window.removeEventListener('focus',refresh);};},[boot?.revision,boot?.today]);
 function replacePortfolioLink(next:string,id?:string){
  if(!portfolioLink)return;
  const url=new URL(location.href);
  url.searchParams.set('page',next);
  if(id)url.searchParams.set('portfolio',id);
  else url.searchParams.delete('portfolio');
  history.replaceState(history.state,'',url);
 }
 function navigate(next:string,target=''){
  if(next==='overview')replacePortfolioLink(next);
  DataTarget(target);Page(next);TradeOpen(false);E('');
 }
 function selectPortfolio(id:string,showDetail=false){
  if(id!==pid){Pid(id);Inst('');Range('all');Start('');End('');}
  if(showDetail||new URLSearchParams(location.search).get('page')==='portfolio')replacePortfolioLink('portfolio',id);
 }
 function openPortfolio(id:string){
  selectPortfolio(id,true);
  navigate('portfolio');
 }
 function openDetail(id:string){Inst(id);Page('detail');}
 async function saved(value?:any){const creating=modal?.kind==='portfolio'&&!modal?.entity;M(null);await reload(true);if(creating&&value?.id){if(page==='overview')selectPortfolio(value.id);else openPortfolio(value.id);}T(value?.imported!==undefined?'已导入'+value.imported+'行，重复跳过'+value.skipped_duplicates+'行':value?.restored?'备份已恢复，原账本已保留快照':'已保存，账本已重新计算');}
 async function purchasePlanDeleted(result:Obj){
  const refreshed = await reload(true);
  if(!refreshed || refreshed.revision < result.revision ||
     refreshed.allocations.some((a:Obj)=>a.portfolio_id===result.portfolio_id && a.instrument_id===result.instrument_id)){
   throw new Error('暂时无法确认计划已移除');
  }
  M(null);
  T('已删除计划');
 }
 async function sync(instrumentId?:string,full=false,trigger?:string){try{await api('/sync',{instrument_id:instrumentId,full,trigger:trigger||(full?'manual_full':instrumentId?'manual_instrument':'manual_update')});Polling(true);T('正在更新；记账和离线查看仍可使用');}catch(e:any){E(e.message);}}
 const action=(kind:string,extra:Obj={})=>{if(kind==='notification-plan'){FamilyTab('assets');SetFamilyLedger({filter:extra.kind==='debt'?'debt':'insurance',selected:extra.item_id});navigate('family');return;}if(kind==='reminders'||kind==='settings'){navigate(kind);return;}if(kind==='trade-detail'){TradeId(extra.eventId);TradeOpen(true);return;}TradeOpen(false);M({kind,...extra});};
 const [dataTarget,DataTarget]=useState('');
 function openResearchData(target=''){navigate('research_data',target);}
 const loadingView=<div className="loading"><LoaderCircle size={20} className="spin"/>正在读取本地账本…</div>;
 const showEnvironment=boot?.environment==='dev';
 useEffect(()=>{document.title='知行财富'+(showEnvironment?' · '+boot?.environment_label:'');},[showEnvironment,boot?.environment_label]);
 return <div className="app-shell"><Sidebar page={page} familyTab={familyTab} setFamilyTab={FamilyTab} navigate={navigate} hasPortfolio={!!p} environment={showEnvironment?boot?.environment:null} environmentLabel={boot?.environment_label}/>
 <main className="main-content">
 <header className={'page-header'+(page==='detail'?' detail-page-header':'')+(p&&portfolioHeaderPages.includes(page)?' portfolio-page-header':'')}>
  <div className="portfolio-heading">
   <div className="page-heading-title">
    <div className="eyebrow">
     {['research','waterlevel','research_data'].includes(page)?'研究工具':
      ['overview','portfolio_data'].includes(page)?'投资组合':
      page==='family'?'资产分析':['settings','reminders'].includes(page)?'适用于整个系统':p?.name||'个人投资账本'}
     {p&&!standalonePages.includes(page)&&<span className="running-days" title={'始于'+p.start_date+'，起始日计第1天'}>运行 {p.running_days} 天</span>}
    </div>
    <div className="page-heading-meta">
     <h1>{page==='family'?(familyPages[familyTab]||'总览'):pageNames[page]}</h1>
     {page==='family'&&boot&&<PageCaption>资产 · 统一换算为人民币 · 截至 {boot.today}</PageCaption>}
     {page==='overview'&&boot&&<PageCaption>估值截至 {boot.today} · 金额统一为CNY</PageCaption>}
     {page==='waterlevel'&&<PageCaption>历史相对位置 · 股票、利率债与信用债 · 各指标日期独立</PageCaption>}
     {['settings','reminders'].includes(page)&&<PageCaption>{page==='settings'?'本机账本 · 汇率与备份':'全局待办 · 按来源核对'}</PageCaption>}
     {dash&&portfolioHeaderPages.includes(page)&&<ValuationCaption dash={dash}/>}
    </div>
   </div>
   {boot&&p&&!overviewScope&&portfolioHeaderPages.includes(page)&&<div className="portfolio-header-controls">
    <label htmlFor="portfolio"><select id="portfolio" aria-label="投资组合" value={pid} onChange={e=>selectPortfolio(e.target.value)}>
     {boot.portfolios.map((entry:Obj)=><option key={entry.id} value={entry.id}>{entry.name}{entry.archived?' · 已归档':''}</option>)}
    </select></label>
    <Button onClick={()=>action('portfolio')}><Plus size={15}/>创建组合</Button>
   </div>}
  </div>
  <div className="header-actions">
   {page==='overview'&&!!boot?.portfolios.length&&<>
    <Button onClick={()=>sync()} disabled={polling}>{polling?<LoaderCircle size={15} className="spin"/>:<RefreshCw size={15}/>}更新数据</Button>
    <Button primary onClick={()=>action('portfolio')}><Plus size={15}/>创建组合</Button>
   </>}
   {p&&!standalonePages.includes(page)&&<>
    {!overviewScope&&<>
     <Button small onClick={()=>action('portfolio',{entity:p})}><Edit3 size={14}/>编辑组合</Button>
     <Button onClick={()=>sync()} disabled={polling}>{polling?<LoaderCircle size={15} className="spin"/>:<RefreshCw size={15}/>}更新数据</Button>
    </>}
    {page==='holdings'&&<Button disabled={p.archived} onClick={()=>action('purchase-plan')}>添加计划买入</Button>}
    <Button primary disabled={p.archived} onClick={()=>action('event')}><Plus size={16}/>记录一笔</Button>
   </>}
  </div>
 </header>
 {returnToLedger&&['portfolio','holdings','holding_analysis','ledger','detail'].includes(page)&&<button className="text-button back-link" onClick={()=>{FamilyTab('assets');navigate('family');ReturnToLedger(false);}}><ArrowLeft size={14}/>返回资产台账</button>}
 {overviewScope&&p&&<button className="text-button back-link" onClick={()=>{ReturnToLedger(false);navigate('overview');}}><ArrowLeft size={14}/>返回组合收益</button>}
 <ErrorBox error={error}/>{boot&&page!=='reminders'&&<RemindersBanner {...reminders} quality={portfolioHeaderPages.includes(page)?dash:null} onOpen={()=>navigate('reminders')}/>}
 {p?.archived&&!standalonePages.includes(page)&&<Notice>当前组合已归档，历史仍可查看；{overviewScope?'可在组合收益首页编辑组合并恢复记账。':'编辑组合可恢复记账。'}</Notice>}
 {!boot?loadingView:!p&&!standalonePages.includes(page)?<Panel><Empty title="从第一个组合开始" action={<Button primary onClick={()=>action('portfolio')}><Plus size={16}/>创建第一个组合</Button>}>设置组合预算，直接录入买入。你的持仓、交易与投资笔记只保存在这台机器上。</Empty><div className="onboarding-steps"><div><span>1</span><b>设置组合计划</b><small>买入和费税直接抵扣预算</small></div><div><span>2</span><b>直接记录买卖</b><small>交易确认时锁定折算汇率</small></div><div><span>3</span><b>查看收益与记录笔记</b><small>行情日频更新，数据日期可核对</small></div></div></Panel>:<>
 {page==='research'&&<ResearchPage onData={openResearchData}/>}
 {page==='waterlevel'&&<WaterlevelPage today={boot.today} onData={()=>openResearchData('market')}/>}

 {page==='research_data'&&<ResearchDataPage initialTarget={dataTarget}/>}
 {page==='portfolio_data'&&<>
  <DataUpdateSettings/>
  <SettingsPriceCache boot={boot} syncing={polling} sync={sync}/>
  <UpdateHistory area="portfolio"/>
 </>}
 {page==='reminders'&&<><NotificationSettings version={version} onOpenPlan={(row:Obj)=>action('notification-plan',row)}/><ReminderCenter {...reminders} busy={polling} onAction={(target:Obj)=>{if(target.type==='settings'){navigate('settings');return;}if(target.type==='sync'){sync(target.instrument_id,true,'retry');return;}if(target.portfolio_id)openPortfolio(target.portfolio_id);if(target.type==='dividend')action('dividends');if(target.type==='portfolio_todo'){const t=target.todo;t.type==='confirm_split'?action('event',{initialKind:'SPLIT',instrumentId:t.instrument_id,prefill:t.prefill,splitNotice:t.notice}):action('event',{entity:t.event,splitNotice:t.notice});}}}/></>}
 {page==='family'&&<FamilyPage version={version} today={boot.today} tab={familyTab} setTab={FamilyTab} ledgerState={familyLedger} setLedgerState={SetFamilyLedger} onReload={()=>reload(true)} openPortfolio={(id:string)=>{ReturnToLedger(true);openPortfolio(id);}}/>}
 {page==='overview'&&<PortfolioOverview boot={boot} version={version} onCreate={()=>action('portfolio')}
  onEdit={(portfolio:Obj)=>action('portfolio',{entity:portfolio})} onOpen={(id:string)=>{ReturnToLedger(false);openPortfolio(id);}}/>}
 {overviewScope&&(dash?<Overview dash={dash} portfolio={p} grain={grain} setGrain={Grain} range={range} setRange={Range} start={start} end={end} setStart={Start} setEnd={End} today={boot.today} action={action} openDetail={openDetail} />:loadingView)}
 {page==='holdings'&&(dash?<Holdings dash={dash} action={action} openDetail={openDetail} onLabelsSaved={async()=>{await reload();T('持仓标签已保存');}}/>:loadingView)}
 {page==='detail'&&(currentDetail?<InstrumentDetail key={pid+':'+inst} data={currentDetail} refreshing={bootLoading||currentDetail._clientVersion!==version} action={action} back={()=>navigate('holdings')} sync={()=>sync(inst)} onEvent={(e:Obj)=>action('event',{entity:e})} onReload={()=>reload(true)}/>:loadingView)}
 {page==='ledger'&&(dash?<LedgerPage version={version} refreshing={bootLoading} dash={dash} boot={boot} action={action} openDetail={openDetail} onReload={()=>reload(true)}/>:loadingView)}
 {page==='holding_analysis'&&(dash?<HoldingAnalysisPage key={pid} dash={dash} version={boot.revision+':'+version} openDetail={openDetail} action={action}/>:loadingView)}
 {page==='settings'&&<SettingsPage boot={boot} action={action}/>}
 </>}
 <footer className="app-footer"><span><Database size={12}/> 本地 SQLite 账本 · v{boot?.version||'0.9.0'}</span><span>Leo · 2026.11.02</span></footer></main>
 {loading&&dash&&<div className="refresh-indicator"><LoaderCircle size={15} className="spin"/>重算中</div>}{toast&&<div className="toast" role="status"><Check size={16}/>{toast}</div>}
 {p&&<TradeDetailDrawer key={pid} pid={pid} version={version} selected={tradeId} open={tradeOpen&&!modal} onSelect={(id:string)=>TradeId(id)} onClose={()=>TradeOpen(false)} action={action}/>}
 {boot&&modal&&(()=>{const props={boot,portfolio:p,onClose:()=>M(null),onSaved:saved};switch(modal.kind){case'dividends':return <DividendInbox pid={p.id} version={boot.revision} action={action} onReload={()=>reload(true)} onClose={()=>M(null)}/>;case'portfolio':return <PortfolioForm {...props} portfolio={modal.entity}/>;case'event':return <EventForm {...props} event={modal.entity} initialKind={modal.initialKind||'BUY'} instrumentId={modal.instrumentId||(page==='detail'?inst:'')} proposal={modal.proposal} prefill={modal.prefill} splitNotice={modal.splitNotice}/>;case'purchase-plan':return <PurchasePlanForm {...props}/>;case'delete-purchase-plan':return <DeletePurchasePlanModal {...props} holding={modal.entity} onDeleted={purchasePlanDeleted}/>;case'plan':return <PlanForm {...props} holding={modal.entity}/>;case'fx':return <FxForm {...props}/>;case'csv':return <CsvForm {...props} instrumentId={modal.instrumentId||(page==='detail'?inst:'')}/>;case'restore':return <RestoreForm {...props}/>;case'cancel':return <DeleteEventModal {...props} event={modal.entity}/>;default:return null;}})()}
 </div>;
}

function PageCaption({children}: {children:React.ReactNode}){return <div className="page-caption portfolio-valuation-caption">{children}</div>;}
function ValuationCaption({dash}:Obj){return <PageCaption>估值截至 {dash.date} · 金额统一为CNY{dash.incomplete?' · 估值待补齐':dash.estimated?' · 含暂估':''}</PageCaption>;}


function Overview({dash,portfolio,grain,setGrain,range,setRange,start,end,setStart,setEnd,today,action,openDetail}:Obj){const b=dash.benchmark;

 return <><PortfolioIntroduction key={portfolio.id} portfolio={portfolio}/><OverviewSummary dash={dash}/>

 <Panel title="收益表现" right={<div className="segmented">{[['all','记账以来'],['year','本年'],['quarter','近90天'],['custom','自定义']].map(([v,l])=><button key={v} className={range===v?'active':''} onClick={()=>setRange(v)}>{l}</button>)}</div>}>{range==='custom'&&<div className="date-range"><label>从<input type="date" value={start||dash.portfolio.start_date} min={dash.portfolio.start_date} max={end||today} onChange={e=>setStart(e.target.value)}/></label><label>至<input type="date" value={end||today} min={start||dash.portfolio.start_date} max={today} onChange={e=>setEnd(e.target.value)}/></label></div>}<div className="chart-legend"><span><i/>组合 {dash.selected_segment_count>1?"跨区段不合并":percent(dash.selected_return,true)}</span>{b?<span><i className="reference"/>{b.instrument.name} {percent(b.return,true)} · {b.label}</span>:<span>未设置比较基准</span>}{dash.target&&<span className="goal-legend"><i/>目标年化收益率 {percent(dash.target.annual_rate)} · 本区间 {percent(dash.target.return,true)}</span>}</div><CurveQuality quality={dash.curve_quality} hasTodos={dash.todos?.length>0} onReminders={()=>action('reminders')} onSettings={()=>action('settings')}/><PerformanceChart curve={dash.curve} benchmark={b} target={dash.target}/><small className="muted">{b?.note||'累计收益率以累计买入成本为分母，排除闲置预算。'} 目标线按目标年化收益率复利折算为区间参考走势；不代表实际现金流收益。</small></Panel>

 <div className="overview-analysis"><Panel title="区间收益从哪里来" right={<small className="muted">CNY · {dash.estimated?'含暂估':'按所选区间'}</small>}><div className="breakdown">{[['price','价格损益'],['dividends','分红收入（税前）'],['fx','汇率影响'],['costs','手续费及税费'],['other','利息 / 其他收入']].filter(([k])=>k!=='other'||Number(dash.selected_components[k])!==0).map(([k,label])=><div key={k}><span>{label}</span><b className={tone(k==='costs'?-(Number(dash.selected_components.fees||0)+Number(dash.selected_components.taxes||0)):dash.selected_components[k])}>{k==='costs'?(dash.selected_components.fees===null||dash.selected_components.taxes===null?'—':signedMoney(-(Number(dash.selected_components.fees)+Number(dash.selected_components.taxes)))):dash.selected_components[k]===null?'—':signedMoney(dash.selected_components[k])}</b></div>)}</div><div className="panel-total"><b>区间总收益</b><b className={tone(dash.selected_profit)}>{signedMoney(dash.selected_profit)}</b></div></Panel>
 <PerformanceCalendar dash={dash}/></div>
 </>;
}

function Holdings({dash,action,openDetail,onLabelsSaved}:Obj){return <HoldingsTable key={dash.portfolio.id} dash={dash} action={action} openDetail={openDetail} onLabelsSaved={onLabelsSaved}/>;}

function InstrumentDetail({data,refreshing,action,back,sync,onEvent,onReload}:Obj){const[h]=[data.holding];const [basis,Basis]=useState(data.price_basis||'raw'),[selected,S]=useState(''),[tab,Tab]=useState('trades'),[noteCount,NoteCount]=useState(data.note_count||0);useEffect(()=>NoteCount(data.note_count||0),[data.note_count]);useEffect(()=>{Basis(data.price_basis||'raw');S(data.trades[0]?.id||'');},[data.portfolio.id,h.instrument_id]);
 const trades=data.trades;
 const rows=data.curves[basis].filter((r:Obj)=>!data.price_history_start||r.date>=data.price_history_start);
 function select(id:string){S(id);action('trade-detail',{eventId:id});}
 return <><button className="text-button back-link" onClick={back}><ArrowLeft size={14}/>返回持仓标的</button><InstrumentSummary data={data} sync={sync} compact={tab==='notes'}/>
 <div className="instrument-tabs" role="tablist" aria-label="标的详情内容"><button role="tab" id="instrument-trades-tab" aria-controls="instrument-tab-content" aria-selected={tab==='trades'} onClick={()=>Tab('trades')}>持仓与交易</button><button role="tab" id="instrument-notes-tab" aria-controls="instrument-tab-content" aria-selected={tab==='notes'} onClick={()=>Tab('notes')}>投资笔记 {noteCount>0&&<span>{noteCount}</span>}</button></div>
 <div id="instrument-tab-content" role="tabpanel" aria-labelledby={'instrument-'+tab+'-tab'}>{tab==='notes'?<InvestmentNotes key={data.portfolio.id+':'+h.instrument_id} pid={data.portfolio.id} instrument={h.instrument} portfolioName={data.portfolio.name} onCount={NoteCount}/>:<>
 <Panel title="价格趋势与本组合买卖点" right={<div className="segmented">{[['raw','不复权'],['adjusted',['SH','SZ'].includes(h.instrument.market)?'前复权参考':'复权参考'],['total_return','含息序列']].map(([v,l])=><button key={v} disabled={v!=='raw'&&!data.curves[v].length} className={basis===v?'active':''} onClick={()=>Basis(v)}>{l}</button>)}</div>}><div className="chart-legend"><span className="up">▲ 买入 / 再投</span><span className="down">▼ 卖出</span><span>只显示 {data.portfolio.name} 的交易 · 共{data.trades.length}笔</span></div><PriceChart rows={rows} trades={trades} selected={selected} onSelect={select} currency={h.instrument.currency} kind={basis}/><small className="muted">从首次购买前6个月展示走势（基金成立较晚时从可得日期开始）。标记位于交易当日收盘价 / 净值；实际成交价见悬浮详情和交易记录。{basis==='adjusted'?'复权曲线用于观察连续走势，不是历史真实成交价；不参与持仓估值、盈亏或分红记账。':'当前为不复权价格/单位净值；除权日可能跳变，不代表等额亏损。'}</small></Panel>
 <TransactionList pid={data.portfolio.id} instrumentId={h.instrument_id} version={data} refreshing={refreshing} action={action} selected={selected} onSelect={select}/>

 <div className="two-columns"><DividendPanel data={data} action={action} onEvent={onEvent} onReload={onReload}/>
 <Panel title="成本与可用份额"><dl className="key-values"><dt>已确认可用份额</dt><dd>{units(h.available_quantity)}</dd><dt>平均成本（含费税） · {h.instrument.currency}/份</dt><dd>{money(h.average_cost,4)}</dd><dt>剩余持仓成本（含费税） · {h.instrument.currency}</dt><dd>{money(h.cost_including_fees_native)}</dd><dt>现持仓历史成本价差 · {h.instrument.currency}</dt><dd className={tone(h.reference_gain_native)}>{signedMoney(h.reference_gain_native)}</dd></dl><small className="muted">平均成本与持仓成本已含买入费税，单价由成交总价除以数量计算；历史成本价差仍单列为不含费税口径。</small><details className="advanced"><summary>复制证券ID（CSV使用）</summary><code>{h.instrument_id}</code><Button small onClick={()=>navigator.clipboard?.writeText(h.instrument_id)}>复制ID</Button></details></Panel></div>
 </>}</div></>;
}

function DividendPanel({data,action,onEvent,onReload}:Obj){return <Panel title="分红公告与记录"><p className="muted small">公开公告经本人确认现金分红或再投后才入账；历史交易变化会重新计算权益并提示差额。</p><DividendNotices rows={data.dividend_candidates} action={action} onReload={onReload}/>{data.dividends.map((e:Obj)=><div className="record-line" key={e.id}><div><b>{e.date} · {kindNames[e.kind]}</b><small>税前 {money(e.gross_amount)} / 净额 {money(e.net_amount)} {e.currency} · 到账 {e.pay_date}</small></div><Button small onClick={()=>onEvent(e)}>详情 / 更正</Button></div>)}</Panel>}

function LedgerPage({dash,boot,action,openDetail,onReload,version,refreshing}:Obj){return <>
{dash.receivables.length>0&&<Panel title="应收与在途（尚不可投入）"><div className="table-wrap"><table><thead><tr><th>项目</th><th>币种 / 金额</th><th>折算金额 · CNY</th></tr></thead><tbody>{dash.receivables.map((r:Obj)=><tr key={r.id}><td>{r.label}{r.pending&&<small>待最终确认，请更正原在途事件</small>}</td><td>{r.currency} {money(r.amount)}</td><td>{money(r.value_base)}</td></tr>)}</tbody></table></div></Panel>}
<TransactionList pid={dash.portfolio.id} version={boot.revision+":"+version} refreshing={refreshing} action={action} openDetail={openDetail}/></>}


function SettingsPage({boot,action}:Obj){return <><div className="settings-lead"><ShieldCheck size={18}/><span>数据保存在这台机器上；公开行情请求只发送代码、日期和币种。</span></div><Panel title="每日估值汇率" right={<div className="inline-actions"><Button small onClick={()=>action('fx')}>手工设置 / 恢复自动</Button></div>}><div className="table-wrap"><table><thead><tr><th>币种</th><th>报价方向</th><th>源日期</th><th>来源</th></tr></thead><tbody>{['HKD','USD'].map(c=>{const r=boot.latest_fx[c];return <tr key={c}><td>{c}</td><td>1 {c} = {money(r?.rate,6)} CNY</td><td>{r?.date||'暂无数据'}</td><td>{r?.source||'可先手工设置'}</td></tr>;})}</tbody></table></div><Notice>全局汇率用于外币证券、应收与在途的每日估值；预算余额按已结算流水的锁定汇率折CNY，历史交易不会回写。买卖时默认读取发生日参考率，而非当前全局区间覆盖。</Notice>{boot.fx_entries.length>0&&<details className="advanced"><summary>查看手工估值设置历史</summary><div className="table-wrap"><table><thead><tr><th>币种</th><th>生效日期</th><th>数值 / 模式</th><th>结束（不含）</th></tr></thead><tbody>{boot.fx_entries.slice().reverse().map((r:Obj,n:number)=><tr key={n}><td>{r.currency}</td><td>{r.date}</td><td>{r.mode==='auto'?'恢复自动':money(r.rate,6)}</td><td>{r.end_date||'下一条设置前'}</td></tr>)}</tbody></table></div></details>}</Panel>

 <Panel title="账本与备份"><div className="settings-row"><div><b>完整备份</b><small>含组合、交易锁定率、标签、投资笔记正文、行情和来源版本。</small></div><div className="inline-actions"><a className="button" href="/api/backup" download><ArrowDownToLine size={14}/>导出完整备份</a><Button onClick={()=>action('restore')}>从备份恢复</Button></div></div><div className="settings-row"><div><b>数据位置</b><small className="path-text">{boot.data_directory}/portfolio.sqlite</small></div><span className="pill">SQLite · 只在本机</span></div><p className="muted small">日常快照保留最近 3 个有备份的日期。手工导出和通过验收的发布备份各保留最近 3 次，发布前后备份算一组。导入、恢复前另建保护备份。</p></Panel></>}
