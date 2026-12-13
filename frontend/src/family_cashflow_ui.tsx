import {useEffect,useRef,useState} from 'react';
import {Edit3,Plus} from 'lucide-react';
import {Bar,BarChart,CartesianGrid,Line,LineChart,ResponsiveContainer,Tooltip,XAxis,YAxis} from 'recharts';
import {api,money,Obj,percent,query,signedMoney} from './api';
import {Button,ErrorBox,Field,Modal,Notice,Panel} from './components';

const cashflowTabs={overview:'收支总览',income:'收入明细',expense:'支出明细'};
type CashflowTab=keyof typeof cashflowTabs;

export function FamilyCashflow({version,today,onReload,renderIncome}:Obj){
 const currentMonth=today.slice(0,7);
 const [month,setMonth]=useState<string>(currentMonth);
 const [tab,setTab]=useState<CashflowTab>('overview');
 const [report,setReport]=useState<Obj|null>(null);
 const [error,setError]=useState('');
 const [editor,setEditor]=useState<Obj|null>(null);
 const toolbar=useRef<HTMLDivElement>(null);
 const year=Number(month.slice(0,4));
 const currentYear=Number(today.slice(0,4));
 const lastYear=Math.max(currentYear,year,...(report?.years||[]));
 const data=report?.year===year&&report?.version===version?report:null;
 const row=data?.rows.find((entry:Obj)=>entry.month===month);

 useEffect(()=>{
  let active=true;
  setError('');
  api('/family/cashflow?'+query({year})).then(value=>{if(active)setReport({...value,version});})
   .catch(reason=>{if(active)setError(reason.message);});
  return()=>{active=false;};
 },[version,year]);

 function show(next:CashflowTab,at:string){
  setMonth(at);
  setTab(next);
  toolbar.current?.scrollIntoView({block:'nearest'});
 }
 function close(){setEditor(null);}
 async function saved(){
  try{await onReload();}finally{close();}
 }
 const review=row?.needs_review?'收入有变化，请到支出明细重新核对本月收支。':
  row?.confirmed?'本月已核对。新增或修改收入后，需重新核对本月收支。':'';

 return <>
  <div className="cashflow-toolbar" ref={toolbar}>
   <div className="instrument-tabs" role="tablist" aria-label="收入开支内容">
    {(Object.keys(cashflowTabs) as CashflowTab[]).map(key=><button key={key} role="tab" aria-selected={tab===key} onClick={()=>setTab(key)}>{cashflowTabs[key]}</button>)}
   </div>
   <div className="cashflow-period">
    <select aria-label="收支年份" value={year} onChange={event=>setMonth(event.target.value+month.slice(4))}>
     {Array.from({length:lastYear-1899},(_,index)=>lastYear-index).map(value=><option key={value} value={value}>{value} 年</option>)}
    </select>
    {tab!=='overview'&&<select aria-label="收支月份" value={month} onChange={event=>setMonth(event.target.value)}>
     {Array.from({length:12},(_,index)=>String(index+1).padStart(2,'0')).map(value=><option key={value} value={year+'-'+value}>{value} 月</option>)}
    </select>}
    {(tab==='overview'?year!==currentYear:month!==currentMonth)&&<button className="text-button" onClick={()=>setMonth(currentMonth)}>{tab==='overview'?'回到今年':'回到本月'}</button>}
   </div>
  </div>
  <ErrorBox error={error}/>
  {tab==='income'?renderIncome({month,review,onMonthChange:(at:string)=>show('income',at)}):
   error?null:!data||!row?<p>读取月度收支…</p>:
   tab==='overview'?<CashflowOverview data={data} currentMonth={currentMonth} show={show}/>:
   <ExpenseDetails data={data} row={row} currentMonth={currentMonth} show={show}
    onEdit={(entry:Obj)=>{setMonth(entry.month);setEditor({data,row:entry});}}
    onPlans={()=>setEditor({data,month})}/>}
  {editor&&(editor.row?
   <ExpenseMonth row={editor.row} data={editor.data} today={today} onClose={close} onSaved={saved}/>:
   <ExpensePlans data={editor.data} month={editor.month} onClose={close} onSaved={saved}/>)}
 </>;
}

function monthStatus(row:Obj){
 if(row.needs_review)return '需重新核对收入';
 if(row.actual!=null&&!row.confirmed)return '支出待核对';
 return row.status;
}

function CashflowOverview({data,currentMonth,show}:Obj){
 const {summary,income_summary:income}=data;
 const chart=data.rows.map((row:Obj)=>({
  month:row.month,
  income:row.income==null?null:Number(row.income),
  actual:row.actual==null?null:Number(row.actual),
  planned:row.planned==null?null:Number(row.planned),
  savings_rate:row.savings_rate==null?null:Number(row.savings_rate)*100
 }));
 return <>
  <Panel title={data.year+' 年收支 · CNY'}>
   <div className="cashflow-summary">
    <div data-cashflow-metric="income"><span>全年已录入收入</span><strong>{money(income.total)}</strong>
     <small>{income.missing_fx_months.length?'部分收入缺少汇率，已知合计 '+money(income.known_total)+' CNY':income.months.length?'含公积金 · 已录入 '+income.months.length+' 个月':'本年尚无收入记录'}</small>
    </div>
    {Object.entries({expense:'已核对支出',surplus:'已核对结余',savings_rate:'已核对储蓄率'}).map(([key,label])=><div key={key} data-cashflow-metric={key}>
     <span>{label}</span><strong>{key==='savings_rate'?percent(summary[key]):money(summary[key])}</strong>
     {key==='savings_rate'&&summary.confirmed_months>0&&Number(summary.income)===0&&<small>零收入不计算比例</small>}
    </div>)}
   </div>
   <p className="muted small cashflow-summary-note">{summary.confirmed_months?
    <>已核对 {summary.confirmed_months} 个月（{summary.months.map((at:string)=>at.slice(5)+'月').join('、')}），支出、结余及储蓄率只按这些月份计算，对应收入 {money(summary.income)} CNY。</>:
    '本年尚无已核对月份。录入实际支出并核对后，才计算年度支出、结余和储蓄率。'}</p>
   <div className="table-wrap"><table className="cashflow-months">
    <thead><tr>{['月份','收入','计划支出','实际支出','结余','储蓄率','状态','查看与录入'].map(label=><th key={label}>{label}</th>)}</tr></thead>
    <tbody>{data.rows.map((row:Obj)=>{
     const estimated=!row.confirmed&&row.estimated_surplus!=null;
     return <tr key={row.month}>
      <td>{row.month}</td>
      <td data-label="收入">{money(row.income)}{row.income==null&&row.income_records.length>0&&<small>缺少汇率</small>}</td>
      <td data-label="计划支出">{money(row.planned)}</td>
      <td data-label="实际支出">{money(row.actual)}</td>
      <td data-label="结余">{signedMoney(row.confirmed?row.surplus:row.estimated_surplus)}{estimated&&<small>按预算估算</small>}</td>
      <td data-label="储蓄率">{percent(row.confirmed?row.savings_rate:row.estimated_savings_rate)}{estimated&&row.estimated_savings_rate!=null&&<small>按预算估算</small>}</td>
      <td className="month-status">{monthStatus(row)}{row.income!=null&&Number(row.income)===0&&<small>零收入不计算比例</small>}</td>
      <td><div className="cashflow-links">
       {row.month<=currentMonth&&<button className="text-button" onClick={()=>show('income',row.month)}>收入明细</button>}
       <button className="text-button" onClick={()=>show('expense',row.month)}>支出明细</button>
      </div></td>
     </tr>;
    })}</tbody>
   </table></div>
   <p className="muted small">{data.basis}</p>
  </Panel>
  <Panel title="月度收支对比 · CNY">
   <div className="chart-legend"><span><i style={{background:'#809fb6'}}/>收入</span><span><i style={{background:'#bc9d78'}}/>实际支出</span><span><i style={{background:'#e3d7c7'}}/>计划支出</span></div>
   <div className="family-history-chart"><ResponsiveContainer width="100%" height={270} minWidth={0}><BarChart data={chart}>
    <CartesianGrid vertical={false} strokeDasharray="3 3"/><XAxis dataKey="month" tickFormatter={value=>value.slice(5)+'月'}/><YAxis tickFormatter={value=>value>=10000?value/10000+'万':String(value)}/>
    <Tooltip formatter={(value:any,name:any)=>[money(value)+' CNY',name]}/>
    <Bar dataKey="income" name="收入" fill="#809fb6" isAnimationActive={false} cursor="pointer" onClick={entry=>show('income',entry.payload.month)}/>
    <Bar dataKey="actual" name="实际支出" fill="#bc9d78" isAnimationActive={false} cursor="pointer" onClick={entry=>show('expense',entry.payload.month)}/>
    <Bar dataKey="planned" name="计划支出" fill="#e3d7c7" isAnimationActive={false} cursor="pointer" onClick={entry=>show('expense',entry.payload.month)}/>
   </BarChart></ResponsiveContainer></div>
   <div className="cashflow-rate-chart"><span className="muted small">月储蓄率 · 仅已核对月份</span>
    <ResponsiveContainer width="100%" height={150} minWidth={0}><LineChart data={chart}>
     <XAxis dataKey="month" tickFormatter={value=>value.slice(5)+'月'}/><YAxis tickFormatter={value=>value+'%'}/><Tooltip formatter={(value:any)=>[money(value)+'%','储蓄率']}/>
     <Line dataKey="savings_rate" stroke="#829e8c" strokeWidth={2} isAnimationActive={false} connectNulls={false}/>
    </LineChart></ResponsiveContainer>
   </div>
  </Panel>
 </>;
}

function ExpenseDetails({data,row,currentMonth,show,onEdit,onPlans}:Obj){
 const future=row.month>currentMonth;
 return <>
  <Panel title={row.month+' 支出明细'} className="cashflow-detail" right={<div className="inline-actions">
   <Button small onClick={onPlans}>设置固定开支</Button>
   <Button primary small onClick={()=>onEdit(row)}>{row.actual==null?<Plus size={14}/>:<Edit3 size={14}/>}{future?'设置预算':row.actual==null?'录入支出':'编辑支出'}</Button>
  </div>}>
   <div className="expense-figures">
    <div><span>实际支出 · CNY</span><strong>{row.actual==null?'未录入':money(row.actual)}</strong><small>{monthStatus(row)}</small></div>
    <div><span>计划支出 · CNY</span><strong>{money(row.planned)}</strong><small>固定计划 + 当月额外计划</small></div>
    <div><span>已核对结余 · CNY</span><strong>{signedMoney(row.surplus)}</strong><small>当月收入 {money(row.income)} CNY</small></div>
   </div>
   {row.needs_review&&<Notice>收入已变化，原支出金额仍保留。请在「编辑支出」中重新核对。</Notice>}
   {row.note&&<p className="expense-note">备注：{row.note}</p>}
   <div className="expense-month-plan">
    <h3>预算明细 · CNY</h3>
    {row.fixed_plan.rows.map((plan:Obj)=><p key={plan.id}><span>{plan.name} · {plan.source_item_id?'引用付款计划':'固定开支'}</span><b>{money(plan.amount)}</b></p>)}
    {!row.fixed_plan.rows.length&&<p className="muted">本月没有固定开支计划</p>}
    <p>当月额外计划<b>{money(row.extra_plan)}</b></p>
   </div>
   <p className="muted small">{future?'未来月份只能设置预算。':'每月只记一个实际支出总额，包含固定和临时支出，不再加上预算。'}贷款本金还款计入支出，投资申购和本人账户间转账不计入。</p>
  </Panel>
  <Panel title="各月支出 · CNY">
   <div className="table-wrap"><table className="expense-months">
    <thead><tr>{['月份','固定计划','额外计划','计划合计','实际支出','状态','操作'].map(label=><th key={label}>{label}</th>)}</tr></thead>
    <tbody>{data.rows.map((entry:Obj)=><tr key={entry.month} className={entry.month===row.month?'selected-month':undefined}>
     <td><button className="text-button" onClick={()=>show('expense',entry.month)}>{entry.month}</button></td>
     <td data-label="固定计划">{money(entry.fixed_plan.total)}</td><td data-label="额外计划">{money(entry.extra_plan)}</td>
     <td data-label="计划合计">{money(entry.planned)}</td><td data-label="实际支出">{money(entry.actual)}</td>
     <td className="month-status">{monthStatus(entry)}</td>
     <td><button className="text-button" onClick={()=>onEdit(entry)}>{entry.month>currentMonth?'预算':entry.actual==null?'录入':'编辑'}</button></td>
    </tr>)}</tbody>
   </table></div>
  </Panel>
 </>;
}

function useExpenseCommand(data:Obj,onSaved:()=>Promise<void>){
 const[preview,P]=useState<Obj|null>(null),[error,E]=useState(''),[busy,B]=useState(false),[revision,R]=useState(data.revision);
 async function submit(operation:string,payload:Obj,record_id?:string){B(true);E('');try{const body={operation,payload,record_id:record_id||null,expected_revision:preview?.revision??revision};if(!preview)P(await api('/family/preview',body));else{const result=await api('/family/commands',body);const catalog=await api('/family/catalog');const group=operation==='expense_plan'?catalog.expense_plans:catalog.expense_months;if(!group.some((r:Obj)=>r.id===result.result.id))throw Error('保存后未找到记录，请重新读取核对');await onSaved();}}catch(e:any){E(e.message);P(null);}finally{B(false);}}
 async function reread(){B(true);try{const r=await api('/family/revision');R(r.revision);P(null);E('已重新读取版本，请核对草稿后重新预览。');}catch(e:any){E(e.message);}finally{B(false);}}
 return {preview,error,busy,submit,reread,invalidate:()=>P(null)};
}

function planAtMonth(versions:Obj[],month:string){
 let effective:Obj|undefined;
 for(const version of versions){
  if(version.effective_month<=month&&(!effective||version.effective_month>=effective.effective_month))effective=version;
 }
 return effective??versions.at(-1)!;
}

function ExpensePlans({data,month,onClose,onSaved}:Obj){
 const[id,Id]=useState(''),[f,F]=useState<Obj>({name:'',amount:'',effective_month:month,end_month:'',source_item_id:''});
 const command=useExpenseCommand(data,onSaved);const set=(k:string,v:string)=>{F({...f,[k]:v});command.invalidate();};
 return <Modal title="固定开支计划" subtitle="按生效月份生成预算；已核对月份保留原计划" className="holding-label-drawer" busy={command.busy} onClose={onClose}>
  <div className="expense-plan-list">{data.plans.map((plan:Obj)=>{
   const version=planAtMonth(plan.versions,month);
   const inactive=version.effective_month>month||(version.end_month&&version.end_month<month);
   return <div key={plan.id}>
    <span>{version.name}<small>{version.effective_month} 起{version.end_month?' 至 '+version.end_month:''} · {version.source_item_id?'引用贷款 / 保费计划':money(version.amount)+' CNY/月'}{inactive?' · 当月未生效':''}</small></span>
    <Button small disabled={command.busy} onClick={()=>{
     Id(plan.id);
     F({...version,effective_month:month,end_month:version.end_month||'',source_item_id:version.source_item_id||'',amount:version.amount??''});
     command.invalidate();
    }}>编辑</Button>
   </div>;
  })}</div>
  <form onSubmit={e=>{e.preventDefault();command.submit('expense_plan',{name:f.name,effective_month:f.effective_month,amount:f.source_item_id?null:f.amount,end_month:f.end_month||null,source_item_id:f.source_item_id||null},id);}}><fieldset disabled={command.busy}><h3>{id?'修改计划':'新增固定开支'}</h3><div className="form-grid"><Field label="开支名称" wide><input required maxLength={80} value={f.name} onChange={e=>set('name',e.target.value)}/></Field><Field label="计划来源" wide><select value={f.source_item_id} onChange={e=>set('source_item_id',e.target.value)}><option value="">手工设置每月金额</option>{data.source_items.map((r:Obj)=><option key={r.id} value={r.id}>{r.name} · 引用付款计划</option>)}</select></Field>{!f.source_item_id&&<Field label="每月金额 · CNY" wide><input required type="number" min="0" step="any" value={f.amount} onChange={e=>set('amount',e.target.value)}/></Field>}<Field label="生效月份"><input required type="month" value={f.effective_month} onChange={e=>set('effective_month',e.target.value)}/></Field><Field label="结束月份（含，可选）"><input type="month" min={f.effective_month} value={f.end_month} onChange={e=>set('end_month',e.target.value)}/></Field></div>
 <Notice>停止计划可以填写结束月份。引用贷款或保费后，请勿再手工重复设置同一笔开支；引用仅用于预算，不生成实际支出。</Notice><ErrorBox error={command.error}/>{command.error&&<Button small onClick={command.reread}>重新读取并核对</Button>}{command.preview&&<p className="expense-preview">将从 {f.effective_month} 起保存“{f.name}”的固定开支计划。已核对月份保留原预算，资产余额不变。</p>}<footer className="form-actions"><Button onClick={onClose}>关闭</Button>{id&&<Button onClick={()=>{Id('');F({name:'',amount:'',effective_month:month,end_month:'',source_item_id:''});command.invalidate();}}>新增另一项</Button>}<button className="button primary">{command.preview?'确认保存':'预览计划'}</button></footer></fieldset></form></Modal>;
}

function ExpenseMonth({row,data,today,onClose,onSaved}:Obj){
 const[f,F]=useState<Obj>({month:row.month,extra_plan:row.extra_plan||'0',actual_amount:row.actual??'',confirmed:row.confirmed,note:row.note||''});
 const command=useExpenseCommand(data,onSaved),future=row.month>today.slice(0,7);const set=(k:string,v:any)=>{F({...f,[k]:v});command.invalidate();};
 return <Modal title={row.month+' 月度支出'} subtitle="按月保存，更正保留历史。实际支出不与预算相加。" busy={command.busy} onClose={onClose}>{row.needs_review&&<Notice>收入已有变动，请重新核对当月收入和实际支出。</Notice>}<p>已记录收入 {money(row.income)} CNY{data.include_fund?' · 含公积金':' · 不含公积金'}</p><details><summary>查看本月收入组成</summary>{row.income_records.length?row.income_records.map((r:Obj)=><p key={r.id}>{r.name} · {money(r.amount)} {r.currency}</p>):<p className="muted">尚无收入记录；确认完整收支时表示已核实本月收入为零。</p>}</details><div className="expense-month-plan"><h3>本月计划开支</h3>{row.fixed_plan.rows.map((r:Obj)=><p key={r.id}>{r.name}<b>{money(r.amount)} CNY</b></p>)}{!row.fixed_plan.rows.length&&<p className="muted">没有固定开支计划</p>}</div>
 <form onSubmit={e=>{e.preventDefault();command.submit('expense_month',{...f,actual_amount:f.actual_amount===''?null:f.actual_amount},f.month);}}><fieldset disabled={command.busy}><Field label="当月额外计划开支 · CNY"><input type="number" min="0" step="any" required value={f.extra_plan} onChange={e=>set('extra_plan',e.target.value)}/></Field><Field label="实际开支总额 · CNY" hint="包含所有固定和临时开支；此总额替代预算，不再与固定开支相加。"><input type="number" min="0" step="any" disabled={future} value={f.actual_amount} onChange={e=>{set('actual_amount',e.target.value);}}/></Field><Field label="备注（可选）"><textarea maxLength={300} rows={2} value={f.note} onChange={e=>set('note',e.target.value)}/></Field><label className="check"><input type="checkbox" disabled={future} checked={f.confirmed} onChange={e=>set('confirmed',e.target.checked)}/>本月收入与实际开支已完整核对，纳入实际储蓄率</label><ErrorBox error={command.error}/>{command.error&&<Button small onClick={command.reread}>重新读取并核对</Button>}{command.preview&&<p className="expense-preview">{command.preview.result.versions.at(-1).confirmed?'保存后纳入实际月度与年度统计':'保存预算 / 待核对开支，不纳入实际年度统计'}；不会改变资产余额。</p>}<footer className="form-actions"><Button onClick={onClose}>取消</Button><button className="button primary">{command.preview?'确认保存':'预览月度收支'}</button></footer></fieldset></form></Modal>;
}
