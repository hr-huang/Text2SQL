const API='/api';
let ds='ecommerce_db';

// ══════════════════════════════════════════════════════════════
// LangGraph flowchart
// Horizontal lanes with explicit edge routing to avoid overlaps.
// ══════════════════════════════════════════════════════════════

const SVG_W=1040, SVG_H=700;
const CW=132, CH=64;

const NODES = [
  {id:'context',           em:'💬', lb:'会话上下文',   cx:170, cy:200, lane:'side'},
  {id:'answer_non_data',   em:'💬', lb:'非数据回答',   cx:170, cy:118, lane:'side'},
  {id:'decompose',         em:'🧩', lb:'拆解问题',     cx:462, cy:118, lane:'side'},
  {id:'orchestrator',      em:'🎯', lb:'编排执行',     cx:616, cy:118, lane:'side'},
  {id:'detect_intent',     em:'🔍', lb:'意图识别',     cx:170, cy:280, lane:'main'},
  {id:'classify',          em:'🏷️', lb:'复杂度分类',   cx:316, cy:280, lane:'main'},
  {id:'semantic',          em:'📝', lb:'语义解析',     cx:462, cy:280, lane:'main'},
  {id:'schema',            em:'🗄️', lb:'Schema 检索',  cx:616, cy:280, lane:'main'},
  {id:'sql_gen',           em:'⚡', lb:'生成 SQL',     cx:770, cy:280, lane:'main'},
  {id:'validate',          em:'🛡️', lb:'SQL 校验',     cx:924, cy:280, lane:'main'},
  {id:'sql_review',        em:'🔍', lb:'SQL 审查',     cx:924, cy:354, lane:'main'},
  {id:'validate_review',   em:'🛡️', lb:'复验 SQL',     cx:924, cy:428, lane:'exec'},
  {id:'self_reflection',   em:'🪞', lb:'自反思',       cx:770, cy:354, lane:'reflect'},
  {id:'execute',           em:'▶️', lb:'执行查询',     cx:770, cy:428, lane:'exec'},
  {id:'answer',            em:'💬', lb:'汇总回答',     cx:616, cy:428, lane:'exec'},
  {id:'answer_validation_failed', em:'❌', lb:'校验失败', cx:616, cy:590, lane:'fail'},
  {id:'sql_repair',        em:'🔧', lb:'ReAct 修复',   cx:770, cy:590, lane:'fail'},
  {id:'answer_exec_failed', em:'❌', lb:'执行失败',     cx:924, cy:590, lane:'fail'},
];

const POS = {};
NODES.forEach(n => {
  POS[n.id] = {cx:n.cx, cy:n.cy, lane:n.lane};
});

const EDGES = [
  {f:'START',         t:'context',            d:'M58 280 L78 280 L78 200 L104 200'},
  {f:'context',       t:'detect_intent',      d:'M170 232 L170 248'},
  {f:'detect_intent', t:'classify',           c:'是数据问题', d:'M236 280 L250 280'},
  {f:'detect_intent', t:'answer_non_data',    c:'非数据',     d:'M170 248 L170 150', lx:184, ly:202, ta:'start'},
  {f:'classify',      t:'semantic',           c:'简单',       d:'M382 280 L396 280'},
  {f:'classify',      t:'decompose',          c:'复杂',       d:'M316 248 L316 118 L396 118', lx:328, ly:168, ta:'start'},
  {f:'decompose',     t:'orchestrator',       d:'M528 118 L550 118'},
  {f:'orchestrator',  t:'END',                d:'M682 118 L734 118'},
  {f:'semantic',      t:'schema',             d:'M528 280 L550 280'},
  {f:'schema',        t:'sql_gen',            d:'M682 280 L704 280'},
  {f:'sql_gen',       t:'validate',           d:'M836 280 L858 280'},
  {f:'validate',      t:'sql_review',         d:'M924 312 L924 322'},
  {f:'sql_review',    t:'validate_review',    d:'M924 386 L924 396'},
  {f:'validate',      t:'self_reflection',    d:'M858 300 L847 320 L847 354 L836 354'},
  {f:'validate_review',t:'self_reflection',   d:'M858 410 L847 390 L847 354 L836 354'},
  {f:'self_reflection',t:'execute',           d:'M770 386 L770 396'},
  {f:'validate',      t:'execute',            d:'M858 287 L693 287 L693 410 L704 410'},
  {f:'validate_review',t:'execute',           d:'M858 428 L836 428'},
  {f:'validate',      t:'answer_validation_failed', d:'M990 280 L1025 280 L1025 530 L616 530 L616 558'},
  {f:'validate_review',t:'answer_validation_failed', d:'M924 460 L924 530 L616 530 L616 558'},
  {f:'validate',      t:'sql_repair',         d:'M1000 280 L1010 290 L1010 545 L770 545 L770 558'},
  {f:'validate_review',t:'sql_repair',        d:'M885 460 L885 545 L770 545 L770 558'},
  {f:'execute',       t:'answer',             c:'成功',       d:'M704 428 L682 428'},
  {f:'execute',       t:'sql_repair',         c:'可修复',     d:'M770 460 L770 558', lx:784, ly:512, ta:'start'},
  {f:'execute',       t:'answer_exec_failed', c:'终止',       d:'M820 460 L820 502 L1000 502 L1000 558 L924 558', lx:932, ly:492, ta:'start'},
  {f:'sql_repair',    t:'answer',             c:'复用结果',   d:'M704 590 L690 590 L690 450 L682 450', lx:682, ly:518, ta:'end'},
  {f:'sql_repair',    t:'answer_exec_failed', c:'失败',       d:'M836 590 L858 590'},
  {f:'answer',        t:'END',                d:'M616 460 L616 512'},
  {f:'answer_non_data',   t:'END',            d:'M236 118 L288 118'},
  {f:'answer_validation_failed',t:'END',      d:'M616 622 L616 662'},
  {f:'answer_exec_failed',t:'END',            d:'M924 622 L924 662'},
];

let visited=[], current=null, isComplex=false;

// ══════════════════════════════════════════════════════════════
// SVG build
// ══════════════════════════════════════════════════════════════

function buildSvg(){
  const svg=document.getElementById('graphSvg');
  let h='';
  svg.setAttribute('viewBox', `0 0 ${SVG_W} ${SVG_H}`);

  h+=`<defs>
    <marker id="arrow" markerWidth="10" markerHeight="8" refX="9" refY="4" orient="auto" markerUnits="strokeWidth">
      <path d="M0 0 L10 4 L0 8 Z" class="ge-arrow"/>
    </marker>
  </defs>`;

  h+=`<g class="flow-lanes">
    <rect x="28" y="56" width="984" height="120" rx="18" class="lane-bg lane-side"/>
    <rect x="28" y="214" width="984" height="120" rx="18" class="lane-bg lane-main"/>
    <rect x="28" y="322" width="984" height="60" rx="14" class="lane-bg lane-reflect"/>
    <rect x="28" y="362" width="984" height="120" rx="18" class="lane-bg lane-exec"/>
    <rect x="28" y="526" width="984" height="118" rx="18" class="lane-bg lane-fail"/>
    <text x="48" y="78" class="lane-label">BRANCH</text>
    <text x="48" y="236" class="lane-label">MAIN PIPELINE</text>
    <text x="48" y="344" class="lane-label">REFLECT</text>
    <text x="48" y="384" class="lane-label">RUN & ANSWER</text>
    <text x="48" y="548" class="lane-label">REPAIR / FAILURE</text>
  </g>`;

  // Draw edges
  EDGES.forEach(e => {
    const edgeClass=e.t==='END'?'ge ge-end':(e.f==='sql_repair'&&e.t==='execute'?'ge ge-loop':'ge');
    h+=`<path id="E_${e.f}_${e.t}" d="${e.d}" class="${edgeClass}" marker-end="url(#arrow)"/>`;
    if(e.c){
      const lx=e.lx ?? ((POS[e.f]?.cx || 0) + (POS[e.t]?.cx || 0)) / 2;
      const ly=e.ly ?? ((POS[e.f]?.cy || 0) + (POS[e.t]?.cy || 0)) / 2 - 10;
      const ta=e.ta || 'middle';
      h+=`<text id="L_${e.f}_${e.t}" class="ge-cond" x="${lx}" y="${ly}" text-anchor="${ta}">${e.c}</text>`;
    }
  });

  const endCaps=[
    {id:'orchestrator', x:760, y:118},
    {id:'answer_non_data', x:316, y:118},
    {id:'answer', x:616, y:536},
    {id:'answer_valid_fail', x:616, y:680},
    {id:'answer_exec_fail', x:924, y:680},
  ];
  endCaps.forEach(e=>{
    h+=`<g id="N_END_${e.id}" class="gn-end"><rect x="${e.x-18}" y="${e.y-10}" width="36" height="20" rx="10" class="gn-end-bg"/><text x="${e.x}" y="${e.y+4}" class="gn-end-txt">END</text></g>`;
  });

  // START marker
  h+=`<g id="N_START"><rect x="22" y="264" width="52" height="32" rx="16" class="gn-start-bg"/><text x="48" y="284" text-anchor="middle" class="gn-start-txt">START</text></g>`;

  // Node cards
  NODES.forEach(n => {
    const p=POS[n.id], x=p.cx-CW/2, y=p.cy-CH/2;
    h+=`<g id="N_${n.id}" class="gn">`;
    h+=`<rect x="${x}" y="${y}" width="${CW}" height="${CH}" rx="10" class="gn-bg"/>`;
    h+=`<rect x="${x+4}" y="${y+7}" width="3.5" height="${CH-14}" rx="1.5" class="gn-bar"/>`;
    h+=`<text x="${p.cx}" y="${y+28}" text-anchor="middle" font-size="18" class="gn-em">${n.em}</text>`;
    h+=`<text x="${p.cx}" y="${y+50}" text-anchor="middle" font-size="13" font-weight="700" font-family="Inter,sans-serif" class="gn-lb">${n.lb}</text>`;
    h+=`<rect x="${x+14}" y="${y+CH-7}" width="${CW-28}" height="3" rx="1.5" class="gn-pb"/>`;
    h+=`</g>`;
  });

  svg.innerHTML=h;
  resetGraph();
}
buildSvg();

// ══════════════════════════════════════════════════════════════
// State machine
// ══════════════════════════════════════════════════════════════

function $(sel){return document.querySelectorAll(sel)}
function $1(id){return document.getElementById(id)}

function resetGraph(){
  $('.gn').forEach(g=>g.setAttribute('data-state','pending'));
  $('.ge,.ge-cond,.ge-dot,.ge-loop,.ge-loop-tag').forEach(l=>l.setAttribute('data-lit','0'));
  visited=[]; current=null; isComplex=false;
}

function setState(id, state){
  const g=$1('N_'+id);
  if(g) g.setAttribute('data-state', state);
  if(state==='active') current=id;
}

function lightEdge(f,t){
  const el=$1('E_'+f+'_'+t);
  if(el) el.setAttribute('data-lit','1');
  const label=$1('L_'+f+'_'+t);
  if(label) label.setAttribute('data-lit','1');
}

function nodeEvent(name){
  if(!POS[name])return;
  if(name==='detect_intent' && visited.length===0) resetGraph();
  if(visited.includes(name)) return;
  if(current && current!==name) setState(current, 'done');
  visited.push(name);
  if(name==='decompose'||name==='orchestrator') isComplex=true;
  setState(name, 'active');
  for(let i=1; i<visited.length; i++) lightEdge(visited[i-1], visited[i]);
  if(visited.length===1) lightEdge('START', visited[0]);
  dimSkipped(name);
}

// Only dim peer branches when a fork is resolved
function dimSkipped(nodeName){
  // Fork 1: detect_intent → classify | answer_non_data
  if(nodeName==='classify'){
    setState('answer_non_data','skipped');
  }
  // Fork 2: classify → semantic (simple) | decompose (complex)
  if(nodeName==='semantic'){
    setState('decompose','skipped');
    setState('orchestrator','skipped');
  }
  if(nodeName==='decompose'){
    ['semantic','schema','sql_gen','sql_review','validate','execute','answer'].forEach(id=>setState(id,'skipped'));
  }
  // Fork 3: validate → execute | answer_valid_fail
  if(nodeName==='execute'){
    setState('answer_validation_failed','skipped');
  }
  // Fork 4: execute → answer | sql_repair | answer_exec_fail
  if(nodeName==='answer'){
    if(!visited.includes('sql_repair'))setState('sql_repair','skipped');
    setState('answer_exec_failed','skipped');
  }
}

function doneAll(){
  $('.gn').forEach(g=>{
    const s=g.getAttribute('data-state');
    if(s==='active')g.setAttribute('data-state','done');
    if(s==='pending')g.setAttribute('data-state','skipped');
  });
  if(visited.length)lightEdge(visited.at(-1),'END');
}

// ── Schema ──
async function loadSchema(){
  const el=$1('schemaList');
  el.innerHTML='<div class="loading">Loading...</div>';
  try{
    const r=await fetch(API+'/schema?datasource_id='+ds);
    const d=await r.json();
    let html='';
    for(const t of d.tables){
      html+=`<div class="tbl"><div class="tbl-name" onclick="tg('cols_${t.table_name}')"><span class="caret open" id="caret_cols_${t.table_name}">▼</span>${t.table_name}<span class="meta">${t.row_count||'?'}R × ${t.columns.length}C</span></div><div class="tbl-cols open" id="cols_${t.table_name}">`;
      for(const c of t.columns){
        html+=`<div class="col-line">${c.is_primary_key?'<span class="pk">PK</span>':''}${c.column_name}<span class="type">${c.type}</span></div>`;
        if(c.sample_values&&c.sample_values.length)html+=`<span class="col-sample">${c.sample_values.slice(0,2).join(', ')}</span>`;
      }
      html+='</div></div>';
    }
    el.innerHTML=html;
    // 示例问题: pie, pie, line, line, bar, bar
    const qs=[];
    qs.push('各品类的商品数量占比');   // → 饼图（品类数少）
    qs.push('各状态订单的数量分布');   // → 饼图（状态数少）
    qs.push('按月份统计下单数量趋势'); // → 折线图（月份含-）
    qs.push('每日新增订单的数量变化'); // → 折线图（日期含-）
    qs.push('每个地区的客户数量统计'); // → 柱状图（地区多）
    qs.push('销售额最高的前10个商品'); // → 柱状图（10>8）
    $1('chips').innerHTML='<div class="chip-hd">示例问题</div>'+qs.map(q=>`<button class="chip" onclick="ask('${q}')">${q}</button>`).join('');
  }catch(e){el.innerHTML='<div class="loading" style="color:var(--red)">Failed to load schema</div>'}
}
function tg(id){$1(id).classList.toggle('open');$1('caret_'+id).classList.toggle('open')}
function onDS(){ds=$1('ds').value;loadSchema();newConversation()}

// ── Chat ──
const sessionKey=()=>`text2sql.session.${ds}`;
const taskKey=()=>`text2sql.task.${ds}`;
let busy=false;

function newConversation(){
  if(busy)return;
  sessionStorage.removeItem(sessionKey());
  sessionStorage.removeItem(taskKey());
  $1('chatMsgs').replaceChildren();
  hideBlocks();
  $1('progressCard').style.display='none';
  $1('emptyState').style.display='';
  $1('qInput').focus();
}

function beginProgress(){
  setBusy(true);hideBlocks();resetGraph();
  $1('emptyState').style.display='none';
  const card=$1('progressCard');
  card.style.display='block';card.style.maxHeight='700px';card.style.opacity='1';card.style.marginBottom='';
  $1('warnList').replaceChildren();$1('costWarn').textContent='0';
  setTaskProgress('正在获取任务');
}

function setTaskProgress(text){$1('taskProgress').textContent=text}

async function jsonRequest(url, options){
  const response=await fetch(url,{cache:'no-store',...options});
  if(!response.ok){
    const payload=await response.json().catch(()=>({}));
    const error=new Error(payload.error?.message||`请求失败 (${response.status})`);
    error.code=payload.error?.code;
    error.status=response.status;
    throw error;
  }
  return response;
}

async function readEvents(response, onEvent){
  const reader=response.body.getReader();
  const decoder=new TextDecoder();
  let buffer='', id='', data=[];
  try{
    while(true){
      const {done,value}=await reader.read();
      if(done)break;
      buffer+=decoder.decode(value,{stream:true});
      const lines=buffer.split('\n');
      buffer=lines.pop();
      for(const raw of lines){
        const line=raw.replace(/\r$/,'');
        if(line.startsWith('id:'))id=line.slice(3).trim();
        else if(line.startsWith('data:'))data.push(line.slice(5).trimStart());
        else if(!line&&data.length){
          onEvent(id,JSON.parse(data.join('\n')));
          data=[];
        }
      }
    }
  }finally{reader.releaseLock()}
}

function showResult(result){
  doneAll();
  if(result.sql){$1('sqlCard').style.display='block';$1('sqlBlock').textContent=result.sql}
  $1('answerCard').style.display='block';
  $1('answerBlock').textContent=result.answer;
  addMsg(result.answer);
  const preview=result.rows.slice(0,50);
  if(preview.length){
    $1('tableCard').style.display='block';
    const allVisible=preview.length===result.rows.length&&!result.truncated;
    $1('rowCount').textContent=allVisible?`${preview.length} 行`:`显示 ${preview.length} 行 · 结果有截断`;
    renderTable(preview);renderChart(preview);
  }
  if(result.warnings?.length)renderWarnings(result.warnings);
  const confidence=Math.round(result.confidence*100);
  if(confidence){
    $1('confBar').style.display='flex';$1('confFill').style.width=confidence+'%';
    $1('confText').textContent=confidence+'%';
  }
  $1('costCard').style.display='block';
  $1('costTokens').textContent=(result.usage?.total_tokens||0).toLocaleString();
  $1('costCalls').textContent=result.usage?.calls||0;
}

async function trackTask(taskId, initialTask){
  const url=API+'/tasks/'+encodeURIComponent(taskId);
  let task=initialTask, after='0', retryDelay=250, terminalSeen=false;
  while(true){
    try{
      task??=await (await jsonRequest(url)).json();
      if(task.recoverable)task=await (await jsonRequest(url+'/resume',{method:'POST'})).json();
      if(task.status==='PENDING')setTaskProgress(task.dispatch_error?.message||'等待执行');
      else if(task.status==='RUNNING')setTaskProgress('正在执行');
      const events=await jsonRequest(`${url}/events?after=${after}`);
      await readEvents(events, (id,event)=>{
        after=id;
        retryDelay=250;
        if(event.type==='task_started')setTaskProgress('正在执行');
        if(event.type==='task_dispatch_failed')setTaskProgress('任务已保存，等待重新调度');
        if(event.type==='task_retry_scheduled')setTaskProgress('等待重试');
        if(event.type==='task_succeeded'||event.type==='task_failed')terminalSeen=true;
        if((event.type==='node_started'||event.type==='node_finished')&&event.payload?.node){
          nodeEvent(event.payload.node);
        }
      });
      task=await (await jsonRequest(url)).json();
      if(terminalSeen&&(task.status==='SUCCEEDED'||task.status==='FAILED')){
        sessionStorage.removeItem(taskKey());
        if(task.status==='SUCCEEDED'){
          setTaskProgress('查询已完成');
          showResult(task.result);
        }else{
          setTaskProgress('查询失败');
          addMsg(task.error?.message||'查询失败。');
        }
        return;
      }
      if(task.recoverable)continue;
    }catch(error){
      if(error.status===404)sessionStorage.removeItem(taskKey());
      if(!(error instanceof TypeError)&&!(error.status>=500))throw error;
      task=null;
    }
    setTaskProgress('连接中断，正在重新订阅');
    await new Promise(resolve=>setTimeout(resolve,retryDelay));
    retryDelay=Math.min(5000,retryDelay*2);
  }
}

async function ask(q){
  const question=q||$1('qInput').value.trim();
  if(!question||busy)return;
  if(!q)$1('qInput').value='';
  addMsg(question,true);beginProgress();
  try{
    setTaskProgress('正在提交');
    const idempotencyKey=Array.from(crypto.getRandomValues(new Uint8Array(16)),byte=>
      byte.toString(16).padStart(2,'0')).join('');
    const send=()=>jsonRequest(API+'/tasks',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({question,datasource_id:ds,session_id:sessionStorage.getItem(sessionKey()),
        idempotency_key:idempotencyKey})
    });
    let response;
    try{response=await send()}
    catch(error){
      if(error.code!=='SESSION_NOT_FOUND')throw error;
      sessionStorage.removeItem(sessionKey());
      response=await send();
    }
    const task=await response.json();
    sessionStorage.setItem(sessionKey(),task.session_id);
    sessionStorage.setItem(taskKey(),task.task_id);
    await trackTask(task.task_id,task);
  }catch(error){
    setTaskProgress('无法查看任务');
    addMsg(error.message);
  }finally{setBusy(false)}
}

function addMsg(text,isUser){
  const message=document.createElement('div');
  message.className='msg '+(isUser?'user':'ai');
  message.textContent=text;
  const container=$1('chatMsgs');
  container.append(message);container.scrollTop=container.scrollHeight;
}

function setBusy(value){
  busy=value;
  $1('sendBtn').disabled=value;
  $1('newChatBtn').disabled=value;
  $1('ds').disabled=value;
  $1('dot').className='status-dot '+(value?'busy':'online');
  $1('statusLabel').textContent=value?'BUSY':'ONLINE';
}

function hideBlocks(){
  ['sqlCard','answerCard','chartCard','tableCard','confBar','costCard'].forEach(id=>$1(id).style.display='none');
}

function renderWarnings(warnings){
  const list=$1('warnList');
  for(const text of warnings){
    const warning=document.createElement('div');
    warning.textContent='• '+text;
    list.append(warning);
  }
  $1('costWarn').textContent=list.children.length;
}

function renderTable(rows){
  const table=$1('dataTable');
  table.replaceChildren();
  const columns=Object.keys(rows[0]);
  const header=table.createTHead().insertRow();
  for(const name of columns){
    const cell=document.createElement('th');
    cell.textContent=name;header.append(cell);
  }
  const body=table.createTBody();
  for(const row of rows){
    const tr=body.insertRow();
    for(const name of columns){
      const cell=tr.insertCell();
      cell.textContent=row[name]??'null';
      if(typeof row[name]==='number')cell.className='num';
    }
  }
}

// ── Charts ──
function renderChart(rows){
  const cols=Object.keys(rows[0]);
  if(cols.length<2||rows.length<1)return;
  let catCol=null,numCol=null,timeCol=null;
  for(const c of cols){const v=rows[0][c];if(typeof v==='string'&&!catCol)catCol=c;else if(typeof v==='number'&&!numCol)numCol=c;if(typeof v==='string'&&(v.includes('-')||v.includes(':'))&&!timeCol)timeCol=c}
  if(!catCol||!numCol)return;
  let ct='bar',co={};if(timeCol&&catCol===timeCol){ct='line';catCol=timeCol;co={smooth:true,symbol:'circle',symbolSize:4}}else if(rows.length<=8&&catCol&&numCol){ct='pie'}
  $1('chartCard').style.display='block';
  setTimeout(()=>{
    const dom=$1('chartBox');let c=echarts.getInstanceByDom(dom);if(c)c.dispose();c=echarts.init(dom);
    const catData=rows.map(r=>String(r[catCol]||''));
    const o={tooltip:{trigger:ct==='pie'?'item':'axis',renderMode:'richText'}};
    if(ct!=='pie'){
      o.grid={left:80,right:20,top:20,bottom:ct==='bar'?80:40};
      o.xAxis={type:'category',data:catData,axisLabel:{color:'#6b7280',fontSize:11,rotate:ct==='bar'?35:0,overflow:'truncate',width:ct==='bar'?100:undefined}};
      o.yAxis={type:'value',axisLabel:{color:'#6b7280',fontSize:11},splitLine:{lineStyle:{color:'rgba(255,255,255,0.04)'}}};
    }
    if(ct==='pie')o.series=[{type:'pie',radius:['40%','70%'],data:rows.map(r=>({name:r[catCol],value:r[numCol]})),label:{color:'#6b7280',fontSize:11}}];
    else if(ct==='line')o.series=[{type:'line',data:rows.map(r=>r[numCol]),...co,lineStyle:{color:'#3b82f6',width:2},itemStyle:{color:'#3b82f6'},areaStyle:{color:new echarts.graphic.LinearGradient(0,0,0,1,[{offset:0,color:'rgba(59,130,246,0.3)'},{offset:1,color:'rgba(6,182,212,0.02)'}])}}];
    else o.series=[{type:'bar',data:rows.map(r=>r[numCol]),itemStyle:{borderRadius:[4,4,0,0],color:new echarts.graphic.LinearGradient(0,0,0,1,[{offset:0,color:'#3b82f6'},{offset:1,color:'#06b6d4'}])}}];
    c.setOption(o,true);window.addEventListener('resize',()=>c.resize());
  },200);
}

(async function ping(){
  try{
    const response=await fetch('/health');
    if(response.ok&&!busy)setBusy(false);
  }catch{
    if(!busy){$1('dot').className='status-dot';$1('statusLabel').textContent='OFFLINE'}
  }
  setTimeout(ping,30000);
})();
loadSchema();

if(sessionStorage.getItem(taskKey())){
  beginProgress();
  trackTask(sessionStorage.getItem(taskKey()))
    .catch(error=>{setTaskProgress('无法查看任务');addMsg(error.message)})
    .finally(()=>setBusy(false));
}
