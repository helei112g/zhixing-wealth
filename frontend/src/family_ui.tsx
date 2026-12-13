import {FamilyCashflow} from './family_cashflow_ui';
import {useEffect, useRef, useState} from 'react';
import {ArrowLeft, Bell, Edit3, Link2, Plus} from 'lucide-react';
import {Bar, CartesianGrid, ComposedChart, ResponsiveContainer, Tooltip, XAxis, YAxis} from 'recharts';
import {api, money, Obj, percent} from './api';
import {Button, Empty, ErrorBox, Field, Modal, Notice, Panel} from './components';
import './family.css';
import {ArchiveEditor} from './family_archive_ui';
import {FamilyLedger, SnapshotEditor} from './family_ledger_ui';
import {FamilyOverview} from './family_overview_ui';

const categories:Obj={cash:'现金',fixed:'固定资产',investment:'投资理财',receivable:'应收款（别人欠我的钱）',insurance:'保单现金价值',debt:'负债'};
const colors:Obj={cash:'#76aaa4',fixed:'#8d9fbd',investment:'#b5a5c7',receivable:'#9ead75',insurance:'#d9b27c'};
const planNames:Obj={none:'暂不设置',once:'一次付清',annual:'按年缴费',fixed:'每月固定金额',annuity:'等额本息',equal_principal:'等额本金'};
const pick=(row:Obj,fields:string)=>Object.fromEntries(fields.split(' ').filter(k=>row[k]!==undefined).map(k=>[k,row[k]]));
const dueLabel=(r:Obj)=>r.days<0?'逾期 '+(-r.days)+' 天':r.days===0?'今日到期':r.days+' 天后';
const kindLabel:Obj={debt:'还款提醒',debt_end:'预计还清日',receivable:'预计收回日',premium:'缴保费',renewal:'保险到期 / 续保'};
const amountLabels:Obj={cash:'当前余额',fixed:'现在大约值多少',investment:'当前金额',debt:'目前还欠多少',receivable:'还有多少没收回',insurance:'保单现金价值'};


export function FamilyPage({version,today,tab,setTab,ledgerState,setLedgerState,onReload,openPortfolio}:Obj){
 const[data,S]=useState<Obj|null>(null),[catalog,C]=useState<Obj|null>(null),[error,E]=useState(''),[modal,M]=useState<Obj|null>(null);
 const [savedRevision,setSavedRevision]=useState(0);
 const {filter,selected}=ledgerState;
 const F=(filter:string)=>setLedgerState((s:Obj)=>({...s,filter})),Select=(selected:string)=>setLedgerState((s:Obj)=>({...s,selected}));
 const needsLedger=tab!=='overview'||!!modal;
 const[bounds,Bounds]=useState<Obj|null>(null);
 useEffect(()=>{let active=true;E('');const request=needsLedger?Promise.all([api('/family/overview'),api('/family/catalog')]):api('/family/bounds');request.then(value=>{if(!active)return;if(needsLedger){const[d,c]=value;S(d);C(c);Bounds(c.bounds);}else Bounds(value.bounds);}).catch(e=>{if(active)E(e.message);});return()=>{active=false;};},[version,needsLedger]);
 useEffect(()=>{if(['debt','receivable'].includes(tab)){F(tab);Select('');setTab('assets');}},[tab]);
 const ledgerReady=data&&catalog&&catalog.revision>=savedRevision;
 if(!bounds||(tab!=='overview'&&!ledgerReady))return <><ErrorBox error={error}/><p>读取资产…</p></>;
 const open=(operation:string,row?:Obj)=>M({operation,row});
 function savedRecord({revision}:Obj){
  setSavedRevision(revision);
  M(null);
  return onReload();
 }
 const table=(rows:Obj[])=> <div className="table-wrap"><table className="family-asset-table"><thead><tr><th>名称</th><th>金额 · CNY</th><th>说明</th><th className="family-action-cell">操作</th></tr></thead><tbody>{rows.map(r=><tr key={r.id}><td><b>{r.name}</b><small>{r.linked?'来自投资组合 · 自动更新':categories[r.category]}</small></td><td><b>{money(r.value)}</b>{r.currency!=='CNY'&&<small>{money(r.household_amount)} {r.currency}</small>}</td><td>{r.category==='insurance'&&<small>{r.insured||'未填写被保险人'} · {r.coverage_type||'保险'}{r.coverage_amount!=null&&' · 保额 '+money(r.coverage_amount)+' '+r.currency}</small>}{r.category==='insurance'&&<small>保障期限：{r.policy_lifetime?'终身':r.policy_end||'未填写'}</small>}{r.category==='debt'&&<small>借款日期：{r.started_on||'未填写'}</small>}{r.payment_plan&&r.payment_plan.mode!=='none'&&<small>{planNames[r.payment_plan.mode]} · {r.payment_plan.first_due} 起 · {r.payment_plan.periods} {r.payment_plan.mode==='annual'?'年':'期'} · {r.payment_end} 结束</small>}<small>金额更新：{r.source_date||'尚未填写'}</small>{r.currency!=='CNY'&&<small>汇率 {r.fx?.rate||'未知'} · {r.fx?.date||'缺失'}</small>}</td><td className="family-action-cell"><div className="family-row-actions">{r.linked?<><button className="text-button" onClick={()=>openPortfolio(r.portfolio_id)}>查看组合</button><button className="text-button" onClick={()=>open('unlink',r)}>解除关联</button></>:<button className="text-button" onClick={()=>open('item',r)}>编辑</button>}</div></td></tr>)}</tbody></table>{!rows.length&&<Empty title="还没有记录">请在「总览 → 资产更新」中添加保单。</Empty>}</div>;
 return <div className="family-page"><ErrorBox error={error}/>
 {tab==='overview'&&<div className="family-intro"><div className="inline-actions">
  <Button small onClick={()=>setTab('assets')}><Edit3 size={14}/>资产更新</Button>
  <Button small onClick={()=>open('links')}><Link2 size={14}/>关联投资组合</Button>
 </div></div>}
 {tab==='assets'&&<div className="family-intro"><div className="inline-actions">
  <Button small onClick={()=>setTab('overview')}><ArrowLeft size={14}/>返回总览</Button>
  <Button primary small onClick={()=>open('item',['all','archived'].includes(filter)?undefined:{category:filter})}><Plus size={14}/>新增记录</Button>
 </div></div>}
 {needsLedger&&data?.incomplete&&<Notice>{data.missing_items.join('；')}。请编辑对应记录补充金额，或在投资组合的数据管理中更新汇率。</Notice>}
 {needsLedger&&data?.reconciliation_todos.length>0&&<p className="muted small">组合资金有变化，请同时检查银行卡等手工现金余额，避免重复计入。</p>}
 {tab==='overview'&&<FamilyOverview version={version} today={today} bounds={bounds}/>}
 {tab==='assets'&&<FamilyLedger data={data} catalog={catalog} today={today} filter={filter} setFilter={F} selected={selected} setSelected={Select} onEdit={(r:Obj)=>open('item',r)} onUnlink={(r:Obj)=>open('unlink',r)} onArchive={(r:Obj)=>open('archive',r)} onRestore={(r:Obj)=>open('restore',r)} openPortfolio={openPortfolio} onReload={onReload}/> }
 {tab==='insurance'&&<><Panel title="保单与保障">{table(data!.items.filter((r:Obj)=>r.category==='insurance'))}</Panel><p className="muted small">在保单中设置一次付清或按年缴费，填写金额与首次缴费日期即可自动提醒。</p></>}
 {tab==='income'&&<FamilyCashflow version={version} today={today} onReload={onReload}
  renderIncome={(props:Obj)=><FamilyIncome {...props} version={version} today={today} catalog={catalog} overview={data} onReload={onReload}/>}/>}
 {modal&&(!ledgerReady?<Modal title="读取资产资料" onClose={()=>M(null)}><p>正在读取…</p></Modal>:['archive','restore'].includes(modal.operation)?<ArchiveEditor row={modal.row} operation={modal.operation} catalog={catalog} today={today} onClose={()=>M(null)} onSaved={async()=>{M(null);F(modal.operation==='archive'?'archived':modal.row.category||'all');Select('');await onReload();}}/>:modal.operation==='snapshot'?<Modal title={modal.row.name+' · 更新余额'} onClose={()=>M(null)}><SnapshotEditor row={modal.row} catalog={catalog} today={today} onSaved={async()=>{M(null);F(modal.row.category);Select(modal.row.id);setTab('assets');await onReload();}}/></Modal>:<FamilyForm key={modal.operation+':'+(modal.row?.id||'new')} operation={modal.operation} row={modal.row} catalog={catalog} data={data} today={today} onUseExisting={(row:Obj,amount:string,date:string)=>open('snapshot',{...row,draftAmount:amount,draftDate:date})} onClose={()=>M(null)} onSaved={savedRecord}/>)}
 </div>;
}

const incomeNames:Obj={salary:'工资',rent:'租金',fund:'公积金',custom:'自定义'};
const incomeColors:Obj={salary:'#7b9dbc',rent:'#76aaa4',fund:'#c2a36b',custom:'#ae94be'};
function FamilyIncome({version,today,catalog,overview,onReload,month,onMonthChange,review}:Obj){
 const selectedYear=month.slice(0,4);
 const [report,setReport]=useState<Obj|null>(null);
 const [error,setError]=useState('');
 const [edit,setEdit]=useState<Obj|null>(null);
 const future=month>today.slice(0,7);
 useEffect(()=>{
  let active=true;
  setError('');
  if(selectedYear<=today.slice(0,4)){
   api('/family/income?year='+selectedYear).then(value=>{if(active)setReport({...value,version});})
    .catch(reason=>{if(active)setError(reason.message);});
  }
  return()=>{active=false;};
 },[selectedYear,version,today]);
 const data=report?.year===Number(selectedYear)&&report?.version===version?report:null;
 const rows=(data?.rows||[]).filter((row:Obj)=>row.month<=today.slice(0,7)).map((row:Obj)=>({
  ...row,
  ...Object.fromEntries(Object.keys(incomeNames).map(kind=>[kind,row.recorded&&row.total!==null?Number(row.groups[kind]):null]))
 }));
 const records=(data?.records||[]).filter((record:Obj)=>record.month===month);
 const selected=rows.find((row:Obj)=>row.month===month);
 const open=(record:Obj)=>setEdit({record,revision:data!.revision});
 return <>
  <Panel title={month+' 收入明细'} className="cashflow-detail" right={!future&&<Button small primary disabled={!data||!!error} onClick={()=>open({month})}><Plus size={14}/>新增收入</Button>}>
   <ErrorBox error={error}/>
   {future?<p className="muted">未来月份不能录入实际收入。</p>:!data?!error&&<p>读取收入…</p>:<>
    {review&&<p className="muted small">{review}</p>}
    {records.length?<div className="table-wrap"><table className="cashflow-records">
     <thead><tr><th>收入名称</th><th>类别</th><th>原币金额</th><th>折合人民币</th><th>操作</th></tr></thead>
     <tbody>{records.map((record:Obj)=><tr key={record.id}>
      <td>{record.name}<small>{record.date}</small></td><td className="record-kind">{incomeNames[record.kind]}</td>
      <td data-label="原币金额">{money(record.amount)} {record.currency}</td>
      <td data-label="折合人民币">{money(record.value)}{record.currency!=='CNY'&&<small>汇率 {record.fx?.rate||'未知'} · {record.fx?.date||'缺失'}</small>}</td>
      <td><button className="text-button" disabled={!!error} onClick={()=>open(record)}>编辑</button></td>
     </tr>)}</tbody>
    </table></div>:<Empty title="这个月还没有收入记录">点击「新增收入」补录 {month} 的收入。</Empty>}
    {records.length>0&&<p className="cashflow-total">{records.length} 笔收入 · 合计 <b>{selected?.total==null?'缺少汇率':money(selected.total)+' CNY'}</b></p>}
   </>}
  </Panel>
  {edit&&<FamilyForm operation="income" row={edit.record} catalog={catalog} data={overview} today={today} initialRevision={edit.revision}
   onClose={()=>setEdit(null)} onSaved={async({month:savedMonth}:Obj)=>{
    try{await onReload();}finally{setEdit(null);onMonthChange(savedMonth);}
   }}/>}
  {selectedYear<=today.slice(0,4)&&!error&&<Panel title="每月收入 · CNY">
  <p className="muted small">点击柱形或月份切换上方明细。收入不自动增加现金余额。</p>
 {!data?<p>读取收入…</p>:<>{data.summary?<div className="income-summary"><div className="income-year-total"><span>{selectedYear} 年已记录收入累计 · CNY</span><strong>{money(data.summary.total)}</strong><small>已记录 {data.summary.recorded_months} 个月；未记录不等于零。</small>{data.summary.missing_count>0&&<small>有 {data.summary.missing_count} 条缺少汇率；已知收入 {money(data.summary.known_total)} CNY，占比暂不计算。</small>}</div><div className="income-composition" aria-label="年度收入组成"><div className="income-share-bar" role="img" aria-label={'年度收入占比：'+Object.keys(incomeNames).map(k=>incomeNames[k]+' '+percent(data.summary.groups[k].share)).join('，')}>{Object.keys(incomeNames).filter(k=>Number(data.summary.groups[k].share)>0).map(k=><span key={k} title={incomeNames[k]+' '+percent(data.summary.groups[k].share)+' · '+money(data.summary.groups[k].amount)+' CNY'} style={{width:(Number(data.summary.groups[k].share)*100)+'%',background:incomeColors[k]}}/>)}</div><div className="income-composition-legend">{Object.keys(incomeNames).map(k=><div key={k}><span><i style={{background:incomeColors[k]}}/>{incomeNames[k]}</span><b>{money(data.summary.groups[k].amount)} CNY</b><span className="income-share-label">{percent(data.summary.groups[k].share)}</span></div>)}</div></div></div>:<Notice>当前服务尚未提供收入累计统计，请重启本环境服务后刷新。已有收入明细仍可查看和编辑。</Notice>}<div className="chart-legend income-legend">{Object.keys(incomeNames).map(k=><span key={k}><i style={{background:incomeColors[k],height:8}}/>{incomeNames[k]}</span>)}</div>
 <div className="family-history-chart income-stacked-chart"><ResponsiveContainer width="100%" height={300}><ComposedChart data={rows}><CartesianGrid vertical={false} strokeDasharray="3 3"/><XAxis dataKey="month" tickFormatter={v=>v.slice(5)+'月'}/><YAxis tickFormatter={v=>v<10000?money(v,0):money(v/10000,1)+'万'}/><Tooltip formatter={(v:any,name:any)=>[money(v)+' CNY',name]}/>{Object.keys(incomeNames).map(k=><Bar key={k} dataKey={k} name={incomeNames[k]} stackId="income" onClick={(entry:any)=>{if(entry?.payload?.month)onMonthChange(entry.payload.month);}} fill={incomeColors[k]} maxBarSize={60} isAnimationActive={false} cursor="pointer"/>)}</ComposedChart></ResponsiveContainer></div>
 <div className="table-wrap"><table className="income-months"><thead><tr><th>月份</th>{Object.values(incomeNames).map(v=><th key={String(v)}>{String(v)}</th>)}<th>合计 · CNY</th></tr></thead><tbody>{rows.map((r:Obj)=><tr key={r.month} onClick={()=>onMonthChange(r.month)} className={r.month===month?'selected-month':undefined}><td><button className="text-button" aria-label={'查看 '+r.month+' 收入'}>{r.month}</button></td>{Object.keys(incomeNames).map(k=><td key={k}>{r.recorded?money(r.groups[k]):'—'}</td>)}<td>{r.recorded?money(r.total):'未记录'}{r.recorded&&r.total===null&&<small>缺少汇率</small>}</td></tr>)}</tbody></table></div></>}
  </Panel>}
 </>;
}

export function NotificationSettings({version,onOpenPlan}:Obj){
 const[data,D]=useState<Obj|null>(null),[error,E]=useState(''),[busy,B]=useState(false),[message,M]=useState('');
 const mounted=useRef(false),requestSequence=useRef(0),acting=useRef(false),reading=useRef(false);
 useEffect(()=>{mounted.current=true;return()=>{mounted.current=false;};},[]);
 useEffect(()=>{
  let active=true;
  async function refresh(){
   if(acting.current||reading.current)return;
   const request=++requestSequence.current;reading.current=true;
   try{const value=await api('/notifications');if(active&&request===requestSequence.current){D(value);E('');}}
   catch(e:any){if(active&&request===requestSequence.current)E(e.message);}
   finally{reading.current=false;}
  }
  refresh();const timer=setInterval(refresh,5000);window.addEventListener('focus',refresh);
  return()=>{active=false;requestSequence.current++;clearInterval(timer);window.removeEventListener('focus',refresh);};
 },[version]);
 async function act(action:string){
  if(acting.current)return;acting.current=true;requestSequence.current++;B(true);E('');M('');
  try{const value=await api('/notifications',{action});if(!mounted.current)return;D(value);M(value.settings_opened?'已打开 macOS 通知设置；调整权限后请回来重试排程。':value.test_scheduled?'已向系统提交测试通知，请确认是否实际看到；未据此标记已送达。':value.error?'通知状态已刷新，仍有问题需要处理。':'通知状态已刷新');}
  catch(e:any){if(mounted.current)E(e.message);}
  finally{acting.current=false;if(mounted.current)B(false);}
 }
 return <Panel title="macOS 系统通知" right={<Bell size={18}/>}><ErrorBox error={error}/>{data&&<>
 <div className="record-line"><div><b>{data.enabled?'已启用':'尚未启用'} · {{authorized:'系统已授权',denied:'系统已拒绝',not_requested:'待授权',provisional:'临时授权',unknown:'状态未知'}[data.authorization as string]||data.authorization}</b><small>系统待发 {data.pending_count||0} 条 · 下一条通知 {data.next_notification_at?.slice(0,16).replace('T',' ')||'暂无'} · {{dev:'开发',test:'测试',production:'本机'}[data.environment as string]||data.environment} 环境</small>{data.scheduling_mode==='single_next'&&<small>本次合并 {data.selected_count||0} 项提醒 · 等待后续排程 {data.deferred_count||0} 项（不计为失败）</small>}{data.test_pending_until&&<small>测试通知正在排程，稍后自动恢复业务提醒。</small>}{data.checked_at&&<small>最近核对：{data.checked_at.slice(0,19).replace('T',' ')}</small>}</div><div className="inline-actions">{data.enabled?<><Button small disabled={busy} onClick={()=>act('refresh')}>{busy?'正在核对…':'重试排程'}</Button><Button small disabled={busy} onClick={()=>act('test')}>发送测试通知</Button><Button small disabled={busy} onClick={()=>act('disable')}>关闭系统通知</Button></>:<Button primary disabled={busy||!data.supported} onClick={()=>act('enable')}>{busy?'等待系统授权…':'启用 macOS 通知'}</Button>}</div></div>
 {data.error&&<div className="notification-issues"><h3>系统通知需要处理</h3><p>{data.error}</p>{data.missing_requests?.length>0?<ul>{data.missing_requests.map((r:Obj)=><li key={r.id}><div><b>{r.name} · {kindLabel[r.kind]||'分红核对'}</b><small>计划日期 {r.due_date||'待核对'} · 通知时间 {r.at.slice(0,16).replace('T',' ')}（上海时区）</small><small>{r.reason}{r.error_domain&&' · '+r.error_domain+' / '+r.error_code}</small></div>{r.item_id&&onOpenPlan&&<button className="text-button" onClick={()=>onOpenPlan(r)}>查看相关计划</button>}</li>)}</ul>:<p className="muted small">{data.missing_count?'旧排程尚未记录具体失败事项，请点“重试排程”重新核对。':'请点“重试排程”重新核对当前计划和系统队列；权限问题可在下方打开系统设置处理。'}</p>}{data.failures?.length>0&&<p className="muted small">系统返回：{data.failures.join('；')}</p>}<div className="inline-actions"><Button small disabled={busy||!data.supported} onClick={()=>act('open_settings')}>打开 macOS 通知设置</Button></div><small>重试排程会重新核对系统队列，不会确认还款、缴费或改写账本。</small></div>}
 <p className="muted small">提前 7 天、1 天及当天 09:00（上海时区）提醒；还款、保费和续保按计划提醒；分红需要核对时另行通知。通知默认隐藏账户名称与金额。{data.note}</p>{message&&<Notice>{message}</Notice>}</>}</Panel>;
}

function FamilyForm({operation,row,catalog,data,today,initialRevision,onClose,onSaved,onUseExisting}:Obj){
 const editing=Boolean(row?.id), initialPlan=row?.payment_plan||{mode:'none'};
 const[form,F]=useState<Obj>(operation==='item'?{category:row?.category||'cash',effective_on:today,currency:row?.currency||'CNY',name:row?.name||'',household_amount:row?.household_amount??'',started_on:row?.started_on||today,insured:row?.insured||'',coverage_type:row?.coverage_type||'',coverage_amount:row?.coverage_amount??'',policy_end:row?.policy_end||'',policy_term:row?.policy_lifetime?'lifetime':row?.policy_end?'dated':'unspecified',plan_mode:initialPlan.mode,plan_amount:initialPlan.amount||'',plan_date:initialPlan.first_due||today,plan_periods:initialPlan.periods||1,plan_rate:initialPlan.annual_rate||'0'}:operation==='income'?{kind:row?.kind||'salary',name:row?.name||'',month:row?.month||today.slice(0,7),currency:row?.currency||'CNY',amount:row?.amount||''}:{portfolio_ids:[]});
 const[preview,P]=useState<Obj|null>(null),[error,E]=useState(''),[busy,B]=useState(false),[revision,R]=useState(initialRevision??catalog.revision);
 const set=(k:string,v:any)=>{F(s=>({...s,[k]:v,...(k==='category'?{plan_mode:'none',...(v==='income'?{kind:'salary',month:today.slice(0,7),amount:''}:{})}:{})}));P(null);};
 const input=(k:string,label:string,type='text',hint?:string)=> <Field label={label} hint={hint}><input type={type} value={form[k]??''} min={type==='number'?'0':undefined} step={type==='number'?'any':undefined} onChange={e=>set(k,e.target.value)}/></Field>;
 const select=(k:string,label:string,options:Obj,disabled=false)=> <Field label={label}><select value={form[k]} disabled={disabled} onChange={e=>set(k,e.target.value)}>{Object.entries(options).map(([k,v])=><option key={k} value={k}>{String(v)}</option>)}</select></Field>;
 const linked=new Set(data.links.map((l:Obj)=>l.portfolio_id)),available=catalog.portfolios.filter((p:Obj)=>!linked.has(p.id)&&!p.archived);
 const income=operation==='income'||form.category==='income';
 const duplicate=!editing&&operation==='item'&&['cash','fixed','investment','receivable'].includes(form.category)?data.items.find((r:Obj)=>!r.linked&&r.category===form.category&&r.currency===form.currency&&r.name===form.name.trim()):null;
 async function submit(commit=false){B(true);E('');try{
   let op=operation,payload:Obj={};
   if(income){op='income';payload=pick(form,'kind name month currency amount');if(!payload.kind)payload.kind='salary';if(!payload.month||payload.month<'1900-01'||payload.month>today.slice(0,7))throw Error('请选择有效的收入月份');if(row?.date&&payload.month===row.month)payload.date=row.date;if(payload.amount===''||payload.amount==null)throw Error('请填写收入金额');}
   else if(operation==='item'){
     if(form.household_amount===''&&form.category!=='insurance')throw Error('请填写金额，金额为零时请填 0');
     payload={...pick(form,'name category currency household_amount'),effective_on:['cash','fixed','investment','receivable'].includes(form.category)?form.effective_on:today};
     if(form.category==='debt')payload.started_on=form.started_on;
     if(form.category==='insurance'&&form.policy_term==='dated'&&!form.policy_end)throw Error('请填写保险到期日期');
     if(form.category==='insurance')Object.assign(payload,pick(form,'insured coverage_type coverage_amount'),{policy_lifetime:form.policy_term==='lifetime',policy_end:form.policy_term==='dated'?form.policy_end:null});
     if(['debt','insurance'].includes(form.category)){
       const mode=form.plan_mode;payload.payment_plan={mode};
       if(mode!=='none'){payload.payment_plan={mode,first_due:form.plan_date,periods:Number(form.plan_periods)};
         if(mode==='annual'||mode==='fixed'||(mode==='once'&&form.category==='insurance'))payload.payment_plan.amount=form.plan_amount;
         if(['annuity','equal_principal'].includes(mode))payload.payment_plan.annual_rate=form.plan_rate;
       }
     }
   }else if(operation==='links')payload={portfolio_ids:form.portfolio_ids};
   else if(operation==='unlink')payload={link_ids:[row.link_id||row.id]};
   const command={operation:op,payload,record_id:editing&&['item','income'].includes(op)?row.id:null,expected_revision:preview?.revision??revision};
   const result=await api('/family/'+(commit?'commands':'preview'),command);
   if(commit){
    if(income){
     const saved=await api('/family/income?year='+payload.month.slice(0,4));
     if(!saved.records.some((record:Obj)=>record.id===result.result.id&&record.month===payload.month))throw Error('保存后未找到收入，请重新读取核对');
    }else await api('/family/overview');
    await onSaved({month:payload.month,revision:result.revision});
   }else P(result);
 }catch(e:any){E(e.message);if(e.status===409){P(null);R((await api('/family/catalog')).revision);}}finally{B(false);}}
 const labels:Obj={cash:'现金形式 / 渠道',fixed:'固定资产名称',investment:'理财名称',receivable:'谁欠我 / 款项名称',debt:'借款名称',insurance:'保单名称'};
 return <Modal title={operation==='income'?(editing?'编辑收入':'新增收入'):operation==='links'?'关联投资组合':operation==='unlink'?'解除组合关联':editing?(operation==='item'?(form.category==='debt'?'更新负债':'更新信息'):'编辑记录'):'新增记录'} subtitle={income?'按所选月份记录，不改变资产余额。更正保留历史，已核对月份需重新核对。':'保存后更新金额，历史记录保留。'} wide onClose={onClose} busy={busy}><div className="form-grid family-form">
 {(operation==='item'||operation==='income')&&<>
 {operation==='item'&&select('category','类别',{...categories,insurance:'保险',income:'收入'},editing)}
 {select('currency','币种',{CNY:'人民币 CNY',HKD:'港币 HKD',USD:'美元 USD'},editing)}
 {income?<>
 {select('kind','收入类型',{salary:'工资',rent:'租金',fund:'公积金',custom:'自定义'})}
 {form.kind==='custom'&&input('name','收入名称')}<Field label="收入月份"><input type="month" min="1900-01" max={today.slice(0,7)} value={form.month} onChange={event=>set('month',event.target.value)}/></Field>{input('amount','收入金额（必填）','number')}
 </>:<>
 {input('name',labels[form.category])}{input('household_amount',form.category==='cash'?'现金金额（必填）':form.category==='insurance'?'保单现金价值':amountLabels[form.category]+'（必填）','number',form.category==='insurance'?'不是保额或已交保费；不清楚可留空。':undefined)}
 {['cash','fixed','investment','receivable'].includes(form.category)&&<Field label="金额日期" hint="这笔金额对应的日期。补录过去的金额会保留后来的记录。"><input type="date" value={form.effective_on} max={today} onChange={e=>set('effective_on',e.target.value)}/></Field>}
 {form.category==='debt'&&input('started_on','借款日期','date')}
 {form.category==='insurance'&&<>{input('insured','被保险人')}{input('coverage_type','保什么（可选）')}{input('coverage_amount','保额（可选）','number')}{select('policy_term','保障期限',{unspecified:'未填写',dated:'指定到期日',lifetime:'终身'})}{form.policy_term==='dated'&&input('policy_end','保险到期日期（必填）','date')}</>}
 {['debt','insurance'].includes(form.category)&&<>
 {select('plan_mode',form.category==='debt'?'还款方式':'保费支付方式',form.category==='debt'?{none:'暂不设置',once:'到期一次还清',fixed:'每月固定金额',annuity:'等额本息',equal_principal:'等额本金'}:{none:'暂不设置',once:'一次性付清',annual:'按年付费'})}
 {form.plan_mode!=='none'&&<>{input('plan_date',form.category==='insurance'?'首次缴费日期':'本次计划首期还款日期','date')}{form.plan_mode!=='once'&&input('plan_periods',form.plan_mode==='annual'?'缴费年数':'剩余还款月数','number')}{(form.plan_mode==='fixed'||form.plan_mode==='annual'||(form.plan_mode==='once'&&form.category==='insurance'))&&input('plan_amount',form.category==='insurance'?'每次保费':'每月还款金额','number')}{['annuity','equal_principal'].includes(form.plan_mode)&&input('plan_rate','年利率（%）','number')}<p className="muted small wide">保存后自动生成到期提醒，不会自动扣款或更改资产余额。{form.category==='debt'&&'按当前欠款和剩余期数计算；新建或调整计划请从今天或之后开始。实际金额以银行账单为准。'}</p></>}
 </>}
 </>}
 </>}
 {operation==='links'&&<div className="wide family-link-picker"><div className="family-link-toolbar"><b>选择组合，可多选</b><button className="text-button" onClick={()=>set('portfolio_ids',form.portfolio_ids.length===available.length?[]:available.map((p:Obj)=>p.id))}>全选 / 取消</button></div>{catalog.portfolios.filter((p:Obj)=>!p.archived||linked.has(p.id)).map((p:Obj)=><label className="family-link-option" key={p.id}><input type="checkbox" checked={linked.has(p.id)||form.portfolio_ids.includes(p.id)} disabled={linked.has(p.id)} onChange={e=>set('portfolio_ids',e.target.checked?[...form.portfolio_ids,p.id]:form.portfolio_ids.filter((id:string)=>id!==p.id))}/><span>{p.name}<small>{linked.has(p.id)?'已关联，可在资产列表解除':'金额随组合自动更新'}</small></span></label>)}</div>}
 {operation==='unlink'&&<p className="wide">解除“{row.name}”的关联？组合与交易保留，今天起不再计入资产。</p>}
 </div>{duplicate&&onUseExisting&&<Notice>已有项目“{duplicate.name}”，可以直接补录或更新余额。<Button small onClick={()=>onUseExisting(duplicate,form.household_amount,form.effective_on)}>更新此项目</Button></Notice>}<ErrorBox error={error}/>{preview&&<div className="family-preview">{income?<b>收入记录已检查，保存后计入 {form.month||today.slice(0,7)}，不会自动改变现金余额。</b>:<><b>保存后的资产 · CNY</b><div>资产 {money(preview.summary.provisional_assets)}　欠款 {money(preview.summary.total_debt)}　净资产 {money(preview.summary.provisional_net)}</div></>}</div>}
 <>{preview?.result?.payment_preview&&<p className="notice">预计首期付款：{money(preview.result.payment_preview.first.amount)} {form.currency} · {preview.result.payment_preview.first.due_date}；共 {preview.result.payment_preview.periods} 期，预计总付款 {money(preview.result.payment_preview.total)} {form.currency}，最后一期 {preview.result.payment_preview.last_due}。</p>}</><footer className="form-actions"><Button onClick={onClose} disabled={busy}>返回</Button><Button primary disabled={busy||(operation==='links'&&!form.portfolio_ids.length)} onClick={()=>submit(Boolean(preview))}>{preview?'确认保存':'检查并继续'}</Button></footer></Modal>;
}
