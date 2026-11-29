import React,{useEffect,useState} from 'react';
import {Area,AreaChart,CartesianGrid,Legend,Line,LineChart,ReferenceArea,ReferenceDot,ReferenceLine,ResponsiveContainer,Tooltip,XAxis,YAxis} from 'recharts';
import {api,money,Obj,percent} from './api';
import {Button,Empty,ErrorBox,Field,Notice,Panel} from './components';

const num=(v:any,d=2)=>v==null?'-':money(v,d),pct=(v:any)=>v==null?'-':percent(v);
const colors=['#365f91','#bc8650','#298879','#8866a6','#6e7f8b'];

export type ValuationLine = {
 key:string;
 label:string;
 color:string;
 axis?:'price';
 dash?:string;
};

export function ValuationTrend({rows,label,lines,preserveBounds=false,unit}:{
 rows:Obj[];label:string;lines:ValuationLine[];preserveBounds?:boolean;unit?:string;
}){
 const [hidden,Hidden]=useState<string[]>([]);
 return <div role="img" aria-label={label}><ResponsiveContainer width="100%" height={350} minWidth={0}>
  <LineChart accessibilityLayer data={rows}>
   <CartesianGrid yAxisId="valuation" stroke="var(--line)" vertical={false}/>
   <XAxis dataKey="date" minTickGap={80} interval={preserveBounds?'preserveStartEnd':undefined}/>
   <YAxis yAxisId="valuation" width={60} domain={['auto','auto']}/>
   {lines.some(line=>line.axis==='price')&&<YAxis yAxisId="price" orientation="right" width={70} domain={['auto','auto']}/>}
   <Tooltip formatter={unit ? value=>num(value)+' '+unit : undefined}/>
   <Legend onClick={item=>{
    const key=String(item.dataKey);
    Hidden(current=>current.includes(key)?current.filter(value=>value!==key):[...current,key]);
   }}/>
   {lines.map(line=><Line key={line.key} dataKey={line.key} name={line.label} yAxisId={line.axis||'valuation'}
    stroke={line.color} strokeDasharray={line.dash} hide={hidden.includes(line.key)} dot={rows.length===1}
    connectNulls={false} isAnimationActive={false}/>)}
  </LineChart>
 </ResponsiveContainer></div>;
}
function HistoryTooltip({active,payload,label,rows}:Obj){if(!active||!payload?.length)return null;const r=rows.find((r:Obj)=>r.date===label);if(!r)return null;return <div className="research-tooltip"><b>{label}</b><p>收盘 {num(r.close)} 点<br/>水下回撤 {num(r.drawdown)}%<br/>年化波动率 {r.volatility==null?'—':num(r.volatility)+'%'}</p></div>;}
export function LinkedHistory({d,window}:Obj){
 const [hover,Hover]=useState<string|null>(null),[hidden,Hidden]=useState<string[]>([]);
 useEffect(()=>Hover(null),[d.analysis_id,window]);
 let high=0;
 const rows=(d.daily_series||[]).map((r:Obj)=>{const close=Number(r.close);high=Math.max(high,close);return {...r,close,drawdown:(close/high-1)*100,volatility:r.volatility==null?null:Number(r.volatility)*100,...Object.fromEntries(['ma51','ma120','ma250','ma850'].map(k=>[k,r[k]==null?null:Number(r[k])]))};});
 const latestVolatility=rows.filter((r:Obj)=>r.volatility!=null).at(-1);
 const volatilityStatus=d.module_status?.volatility;
 const active=rows.find((r:Obj)=>r.date===hover),track=(s:any)=>{if(s?.activeLabel!=null)Hover(String(s.activeLabel));};
 const shared={data:rows,syncId:'index-history-'+d.id,syncMethod:'value' as const,margin:{top:14,right:20,left:8,bottom:0},onMouseMove:track,onMouseLeave:()=>Hover(null)};
 return <div className="linked-history">
 <div className="chart-legend" aria-label="收盘与均线显示">{[['close','收盘'],['ma51','MA51'],['ma120','MA120'],['ma250','MA250'],['ma850','MA850']].map(([k,label],i)=><button key={k} aria-pressed={!hidden.includes(k)} onClick={()=>Hidden(hidden.includes(k)?hidden.filter(x=>x!==k):[...hidden,k])} style={{color:colors[i],opacity:hidden.includes(k)?.4:1}}>━ {label}</button>)}</div>
 <div className="research-linked-readout" aria-live="polite">{active?<>{active.date} · 收盘 {num(active.close)} 点 · 水下回撤 {num(active.drawdown)}% · 年化波动率 {active.volatility==null?'—':num(active.volatility)+'%'}</>:<span className="muted">移动鼠标，可对照同一天的点位、回撤和波动率。</span>}</div>
 {!rows.length?<Empty title="尚无行情">采集完成后显示收盘、均线、回撤与波动率。</Empty>:<>
 <div className="research-chart" role="img" aria-label="日收盘与51、120、250、850日均线"><ResponsiveContainer width="100%" height={320} minWidth={0}><LineChart accessibilityLayer {...shared}><CartesianGrid stroke="var(--line)" vertical={false}/><XAxis dataKey="date" minTickGap={80} tick={{fontSize:10}}/><YAxis domain={['auto','auto']} width={70} tick={{fontSize:10}}/><Tooltip formatter={(v:any)=>num(v)+' 点'}/>{hover&&<ReferenceLine x={hover} stroke="var(--muted)" strokeDasharray="3 3"/>}{['close','ma51','ma120','ma250','ma850'].map((key,i)=><Line key={key} dataKey={key} hide={hidden.includes(key)} name={key==='close'?'收盘':key.toUpperCase()} stroke={colors[i]} strokeWidth={key==='close'?1.5:1} dot={false} connectNulls={false} isAnimationActive={false}/>)}</LineChart></ResponsiveContainer></div>
 <h3>水下回撤</h3><div className="research-chart" role="img" aria-label="水下回撤图"><ResponsiveContainer width="100%" height={180} minWidth={0}><AreaChart accessibilityLayer {...shared}><CartesianGrid stroke="var(--line)" vertical={false}/><XAxis dataKey="date" minTickGap={80} tick={{fontSize:10}}/><YAxis tickFormatter={v=>v+'%'} width={70} tick={{fontSize:10}}/><Tooltip content={<HistoryTooltip rows={rows}/>}/>{hover&&<ReferenceLine x={hover} stroke="var(--muted)" strokeDasharray="3 3"/>}<Area dataKey="drawdown" name="回撤" stroke="var(--teal)" fill="var(--teal)" fillOpacity={.1} isAnimationActive={false}/></AreaChart></ResponsiveContainer></div></>}
 <h3>250日年化波动率</h3>
 {latestVolatility?<div className="research-chart" role="img" aria-label="250日年化波动率图">
  <ResponsiveContainer width="100%" height={180} minWidth={0}><LineChart accessibilityLayer {...shared}>
   <CartesianGrid stroke="var(--line)" vertical={false}/>
   <XAxis dataKey="date" minTickGap={80} tick={{fontSize:10}}/>
   <YAxis tickFormatter={v=>v+'%'} width={70} tick={{fontSize:10}}/>
   <Tooltip content={<HistoryTooltip rows={rows}/>}/>
   {hover&&<ReferenceLine x={hover} stroke="var(--muted)" strokeDasharray="3 3"/>}
   <Line dataKey="volatility" name="250日年化波动率" stroke={colors[3]} dot={false} connectNulls={false} isAnimationActive={false}/>
  </LineChart></ResponsiveContainer>
 </div>:<p className="muted small">{volatilityStatus?.reason||'当前窗口暂无理杏仁波动率数据，可在「研究工具 → 数据管理」手动更新。'}</p>}
 {latestVolatility&&<p className="muted small">理杏仁 · {latestVolatility.date} · {num(latestVolatility.volatility)}%{volatilityStatus?.status==='error'?' · 更新失败，显示上次有效数据':''}。波动率使用供应商的指数序列，切换价格 / 全收益只改变点位与回撤。</p>}
 <p className="muted small">{window?window+'年':'全历史'}窗口 · 高点 {num(d.drawdown[window]?.high_close)} 点（{d.drawdown[window]?.high_date||'-'}） · 距高点 {pct(d.drawdown[window]?.drawdown_ratio)} · 最大回撤 {pct(d.drawdown[window]?.max_drawdown_ratio)}。均线使用完整日线计算后截取窗口，不足期数留空；回撤从窗口起点累计最高收盘计算。</p></div>;
}
export function Scenario({d,method,setMethod}:Obj){
 const [growth,Growth]=useState('0'),[target,Target]=useState(String(d.valuation.pe?.current||'')),[metric,Metric]=useState('pe'),[accepted,Accepted]=useState(false),[ref,Ref]=useState(5),[result,Result]=useState<Obj|null>(null),[error,E]=useState('');
 const current=Number(d.valuation[metric]?.current),allowed=Boolean(d.scenario_metrics?.[metric])&&current>0;
 const indexReason=d.scenario_unavailable_reason;
 const supportedMethod=['overall','mcw'].includes(method);
 const unavailable=indexReason||(d.basis!=='price'?'请切换到价格指数；全收益需要另设未来分红再投资假设。':
  !supportedMethod?'请选择总市值加权进行条件试算。':'缺少同日正数估值与收盘，请补齐数据或切换指标。');
 const key=JSON.stringify([d.analysis_id,metric,target,growth,ref,accepted]),context=JSON.stringify([d.analysis_id,metric]);
 const valid=allowed&&accepted&&target!==''&&Number.isFinite(Number(target))&&Number(target)>0&&growth!==''&&Number.isFinite(Number(growth))&&Number(growth)>-100;
 const chartResult=valid&&result?.context===context?result:null,shown=chartResult?.request_key===key?chartResult:null,pending=valid&&!shown&&!error;
 useEffect(()=>{let active=true;E('');if(!valid)return;const t=setTimeout(()=>api('/research/indices/'+encodeURIComponent(d.id)+'/scenarios',{analysis_id:d.analysis_id,basis:d.basis,method,metric,target_multiple:target,change_ratio:String(Number(growth)/100),reference_window:ref,accept_fixed_basket_assumption:true}).then(v=>{if(active)Result({...v,request_key:key,context});}).catch(e=>{if(active)E(e.message);}),250);return()=>{active=false;clearTimeout(t);};},[key,d.id,d.basis,valid]);
 const quantiles=d.valuation[metric]?.windows?.[ref]?.quantiles||{},preset=Number(target)===current?'current':Object.keys(quantiles).find(q=>Number(quantiles[q])===Number(target))||'custom';
 const q=chartResult?.reference_points,low=q?.p10?.point,high=q?.p90?.point;
 const chart=chartResult?.curve.map((r:Obj)=>({change:Number(r.change_pct),point:Number(r.point)}))||[];
 return <Panel title="条件估值点位与区间示意" className="research-scenario-panel"><p className="muted small">以当前点位为锚，调整目标PE/PB和盈利/净资产变化。历史区间仅作参照，不代表合理价值、未来底部或到达概率。</p><div className="scenario-metric-selector"><Field label="估值指标"><select aria-label="估值指标" value={metric} onChange={e=>{Metric(e.target.value);Target(String(d.valuation[e.target.value]?.current||''));Growth('0');}}><option value="pe">PE TTM</option><option value="pb">PB</option></select></Field></div>{!allowed?<Notice>{unavailable}{!indexReason&&!supportedMethod&&setMethod&&<Button onClick={()=>setMethod('mcw')}>使用总市值加权</Button>}</Notice>:<><p className="muted small">{d.scenario_assumption}</p><div className="research-scenario"><Field label="历史参考窗口"><select aria-label="历史参考窗口" value={ref} onChange={e=>Ref(Number(e.target.value))}>{[3,5,10].map(y=><option key={y} value={y}>{y}年</option>)}</select></Field><Field label="历史分位快捷填入"><select aria-label="历史分位快捷填入" value={preset} onChange={e=>{if(e.target.value!=='custom')Target(String(e.target.value==='current'?current:quantiles[e.target.value]));}}><option value="custom">自定义倍数</option><option value="current">保持当前倍数 · {num(current)}</option>{Object.entries(quantiles).map(([k,v])=><option key={k} value={k}>{ref}年 {k.toUpperCase()} · {num(v)}倍</option>)}</select></Field><Field label={metric==='pe'?'盈利变化（%）':'净资产变化（%）'}><input type="number" min="-99.99" step="1" value={growth} onChange={e=>Growth(e.target.value)}/></Field><Field label="目标倍数"><input type="number" min=".01" step=".1" value={target} onChange={e=>Target(e.target.value)}/></Field></div><div className="scenario-slider"><span>−50%</span><input type="range" aria-label="分母变化滑块" min="-50" max="50" step="1" value={Math.min(50,Math.max(-50,Number(growth)||0))} onChange={e=>Growth(e.target.value)}/><span>+50%</span><b>{growth||'-'}%</b></div><label className="check"><input type="checkbox" checked={accepted} onChange={e=>Accepted(e.target.checked)}/>接受固定成分、股数、权重、除数及各成分同比例变化的试算假设</label><ErrorBox error={error}/><div className="scenario-outcome"><div className="research-scenario-result">{num(chartResult?.point)} <small>点 · {chartResult&&!shown?'上次结果':'条件结果'}</small></div><Button small onClick={()=>{Growth('0');Target(String(d.valuation[metric]?.current||''));}}>重置为当前点位</Button></div>
 <p className="scenario-update-state muted small" role="status">{chartResult&&!shown?(error?'计算失败，图中保留上次结果':'正在计算，图中保留上次结果'):pending?'正在计算…':' '}</p>{chartResult&&<><div className="scenario-reference-caption">{low!=null&&high!=null?<><span className="reference-band-key"/>{chartResult.reference_window}年估值 P10–P90 对应区间 {num(low)}–{num(high)} 点（盈利 / 净资产不变）</>:<span>参考窗口不足，不绘制历史区间</span>}</div><div role="img" aria-label="盈利估值条件区间示意图" aria-busy={pending}><ResponsiveContainer width="100%" height={290} minWidth={0}><LineChart accessibilityLayer data={chart} margin={{top:25,right:25,bottom:22,left:8}}><CartesianGrid stroke="var(--line)" vertical={false}/><XAxis type="number" dataKey="change" domain={['dataMin','dataMax']} tickFormatter={v=>num(v,Math.abs(v)<1?2:1)+'%'} label={{value:metric==='pe'?'盈利变化 · %':'净资产变化 · %',position:'insideBottom',offset:-14,fontSize:11}}/><YAxis type="number" domain={['auto','auto']} width={76} tickFormatter={v=>num(v,0)} label={{value:'条件点位',position:'insideTopLeft',fontSize:10}}/>{low!=null&&high!=null&&<ReferenceArea y1={Number(low)} y2={Number(high)} fill="#8876af" fillOpacity={.12} ifOverflow="extendDomain"/>}<ReferenceLine y={Number(chartResult.current_point)} stroke="var(--muted)" strokeDasharray="5 4" label={{value:'当前 '+num(chartResult.current_point),position:'insideTopLeft',fontSize:10}}/><Tooltip formatter={(v:any)=>num(v)+' 点'} labelFormatter={v=>'假设变化 '+num(v)+'%'}/><Line dataKey="point" name="条件点位" stroke={colors[0]} dot={false} isAnimationActive={false}/><ReferenceDot x={Number(chartResult.change_ratio)*100} y={Number(chartResult.point)} r={6} fill="#c17566" stroke="white" ifOverflow="extendDomain"/></LineChart></ResponsiveContainer></div><p className="muted small">横轴是盈利 / 净资产变化，不是时间。蓝线为图中目标倍数 {num(chartResult.target_multiple)} 下的条件点位，珊瑚点为所选假设，灰虚线为当前点位；淡紫区间仅代表历史估值参照，不随盈利滑块移动。</p></>}
 <p className="muted small">当前点位 × (1 + 分母变化) × 目标倍数 / 当前倍数。分析版本 {d.analysis_id.slice(0,12)}</p></>}</Panel>;
}
