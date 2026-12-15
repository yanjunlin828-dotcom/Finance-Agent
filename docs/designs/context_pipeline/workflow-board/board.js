'use strict';
const $=id=>document.getElementById(id);
const svgNS='http://www.w3.org/2000/svg';
const stages={
 plan:['问题与规划','问题范围 · 研究问项','规划模型',40,33,'M4 4h11l5 5v12H4z M14 4v6h6 M8 14h8 M8 17h5'],
 freeze:['冻结证据要求','来源范围 · 判定标准','审阅与登记',322,33,'M6 10h12v10H6z M8 10V7a4 4 0 0 1 8 0v3 M12 14v3'],
 material:['取材与计算','来源片段 · 登记指标','确定性计算',604,33,'M4 18h16 M6 15v-3 M11 15V8 M16 15V4'],
 analysis:['分析与证据采用','问项判断 · 支持与反证','分析模型与校验',604,177,'M3 18l6-7 4 3 7-9 M16 5h4v4'],
 route:['检查证据缺口','交接、补查或暂缓','流程控制',322,177,'M12 3l9 9-9 9-9-9z M10 10a2 2 0 1 1 3 2l-1 1v1 M12 17h.1'],
 handoff:['作者交接','可用事实 · 写作边界','确定性交接',40,177,'M3 8l9-5 9 5-9 5z M3 12l9 5 9-5 M3 16l9 5 9-5'],
 writer:['成文与校验','作者原稿 · 校验结果','作者模型与校验',40,321,'M4 20l5-1L20 8l-4-4L5 15z M13 7l4 4'],
 publish:['发布与归档','正式报告 · 引用映射','归档',322,321,'M4 5h16v5H4z M6 10v10h12V10 M10 14h4'],
 loop:['有界补查','定向取材 · 增量投影','条件分支',604,321,'M5 10a7 7 0 0 1 12-5l2 2 M19 3v4h-4 M19 14a7 7 0 0 1-12 5l-2-2 M5 21v-4h4']
};
const edges=[
 ['plan','freeze','M236 72H319'],['freeze','material','M518 72H601'],['material','analysis','M702 111V174'],
 ['analysis','route','M604 216H521'],['route','handoff','M322 216H239'],['handoff','writer','M138 255V318'],
 ['writer','publish','M236 360H319'],['route','loop','M489 255V274Q489 284 499 284H552Q563 284 563 295V350Q563 360 573 360H601'],
 ['loop','analysis','M702 321V258']];
const flowInfo={plan:'研究问题拆成可回答的问项。下一步按问项登记证据要求。',freeze:'冻结证据范围、必需事实和计算口径，供取材阶段使用。',material:'将来源片段和登记计算投放到分析任务。',analysis:'逐项形成判断，绑定实际采用的证据及作用，再检查缺口。',route:'有可执行缺口且资源足够时进入补查。不能继续时，须满足有限交接条件，否则等待输入或停止。',loop:'只补当前缺口。新材料返回分析节点复核，再检查缺口。轮次、预算和无进展条件限制循环。',handoff:'把可引用事实、必需数字和限制说明冻结为写作输入。',writer:'保存作者原始回复，再检查每项主张、必需引文和边界。校验通过才能发布。',publish:'保存报告、引用映射和校验依据，可从归档回看。'};
function svg(tag,attrs,parent,content){
 const el=document.createElementNS(svgNS,tag);for(const [k,v] of Object.entries(attrs))el.setAttribute(k,v);
 if(content!==undefined)el.textContent=content;parent.append(el);return el;
}
function el(tag,text,cls){const x=document.createElement(tag);if(text!==undefined)x.textContent=text;if(cls)x.className=cls;return x}
const workbench=window.researchWorkbench;
const runSelect=$('run');
const catalog=()=>workbench?.catalog??Object.entries(ARCHIVE).map(([id,data])=>({id,title:data.title}));
function fillRuns(){
 runSelect.replaceChildren();
 for(const {id,title} of catalog()){
   const option=el('option',title);option.value=id;option.title=id;runSelect.append(option);
 }
}
fillRuns();
let run=workbench?workbench.selected:'13',chosen='publish',index=0,version=0,tab='result',playing=false,timer=null,tracking=false;
let following=true, polling=false, streamTimer, transitionEdge;
const isRunning=()=>ARCHIVE[run]?.job?.phase==='RUNNING';
const activeStage=()=>isRunning()&&liveView?.run===run&&liveView.data.currentStage||
  ARCHIVE[run]?.active;
const seq=()=>ARCHIVE[run].path??['plan','freeze','material','analysis','route',...(ARCHIVE[run].rounds?['loop','analysis','route']:[]),'handoff','writer',...(ARCHIVE[run].node.publish.length?['publish']:[])];
function versions(id=chosen){return ARCHIVE[run].node[id]}
function stop(){playing=false;clearTimeout(timer)}
function setNode(id,rev=versions(id).length-1){chosen=id;version=Math.max(0,rev)}
function alignCursor(){
 const occurrences=seq().map((step,i)=>step===chosen?i:-1).filter(i=>i>=0);
 if(occurrences[version]!==undefined)index=occurrences[version];
}
function openNode(id){
 stop();tracking=false;following=false;setNode(id);alignCursor();tab='result';render();
 if(matchMedia('(max-width:760px)').matches){
   $('name').focus({preventScroll:true});
   document.querySelector('aside').scrollIntoView({block:'start'});
 }
}
function switchRun(k,id){
 stop();run=k;runSelect.value=k;index=Math.max(0,seq().length-1);tracking=false;following=!id;
 transitionEdge=null;
 connectEvents();
 setNode(id||ARCHIVE[k].failed||ARCHIVE[k].active||seq()[index]||'plan');alignCursor();tab='result';
 if(workbench)localStorage.setItem('finresearch-last-run',k);
 render();
}
async function selectRun(k,id){
 if(!workbench){switchRun(k,id);return}
 stop();if(run)render();
 runSelect.disabled=true;
 const notice=$('notice');
 notice.hidden=false;notice.textContent='正在读取运行记录…';
 try{
   ARCHIVE[k]=await workbench.read(k);
   switchRun(k,id);
   $('workspace').hidden=false;
   $('boot').hidden=true;
   notice.hidden=true;
 }catch(error){
   runSelect.value=run;
   notice.textContent=error.message;
 }finally{
   runSelect.disabled=false;
 }
}
function go(i){index=Math.max(0,Math.min(seq().length-1,i));tracking=true;const id=seq()[index];setNode(id,seq().slice(0,index+1).filter(x=>x===id).length-1);tab='result';render()}
function tick(){if(index===seq().length-1){stop();render();return}go(index+1);timer=setTimeout(tick,1600)}
$('play').onclick=()=>{if(playing){stop();render();return}playing=true;if(!tracking||index===seq().length-1)go(0);else render();timer=setTimeout(tick,1600)};
$('prev').onclick=()=>{stop();go(index-1)};$('next').onclick=()=>{stop();go(index+1)};$('timeline').oninput=e=>{stop();go(+e.target.value)};
$('fit').onclick=()=>{const fitted=$('scroll').classList.toggle('fit');$('fit').textContent=fitted?'恢复比例':'适应画布';$('fit').setAttribute('aria-pressed',String(fitted));$('scroll').scrollLeft=0};
runSelect.onchange=e=>selectRun(e.target.value);
const views=['result','items','history'];
function showView(key){stop();following=false;tab=key;render()}
for(const key of views)$(key).onclick=()=>showView(key);
$('version').onchange=e=>{stop();tracking=false;following=false;version=Number(e.target.value);alignCursor();render()};
$('back').onclick=()=>{
 const target=nodeEls[chosen].g;
 target.focus({preventScroll:true});
 target.scrollIntoView({block:'center',inline:'center'});
};
const nodeEls={},edgeEls=[];
for(const [a,b,d] of edges){const branch=a==='loop'||b==='loop';const p=svg('path',{d,class:'edge'+(branch?' branch':'')},$('links'));edgeEls.push({a,b,d,p,branch})}
for(const [x,y,t,cls] of [[280,205,'可交接',''],[550,282,'有缺口','warm'],[745,293,'增量复核','warm']])svg('text',{x,y,'text-anchor':'middle',class:'wirelabel '+cls},$('edgelabels'),t);
for(const [id,[label,sub,kind,x,y,path]] of Object.entries(stages)){
 const g=svg('g',{class:'node',transform:'translate('+x+' '+y+')',tabindex:0,role:'button','aria-controls':'detail'},$('nodes'));
 svg('rect',{width:196,height:78,rx:11,class:'card'},g);
 svg('rect',{x:12,y:16,width:30,height:30,rx:7,class:'iconbox'},g);
 svg('path',{d:path,transform:'translate(16 20) scale(.92)',class:'iconuse',stroke:'currentColor','stroke-width':1.6,'stroke-linecap':'round','stroke-linejoin':'round',fill:'none'},g);
 svg('text',{x:51,y:31,class:'ntitle'},g,label);svg('text',{x:51,y:53,class:'nsub'},g,sub);
 const state=svg('text',{x:185,y:70,'text-anchor':'end',class:'nstate'},g);
 g.onclick=()=>openNode(id);g.onkeydown=e=>{if([' ','Enter'].includes(e.key)){e.preventDefault();openNode(id)}};
 nodeEls[id]={g,state}
}
function draw(){
 const path=seq(),visited=tracking?path.slice(0,index+1):path;
 const graph=$('links');graph.querySelector('.stream')?.remove();
 for(const e of edgeEls){
 const used=visited.some((v,i)=>v===e.b&&i>0&&visited[i-1]===e.a);
 e.p.setAttribute('class','edge'+(e.branch?' branch':'')+(!used?' future':''));
 const replay=playing&&index>0&&path[index-1]===e.a&&path[index]===e.b;
 const live=transitionEdge?.[0]===e.a&&transitionEdge?.[1]===e.b;
 if(replay||live)svg('path',{d:e.d,class:'stream'+(e.branch?' branch':'')},graph)
 }
 for(const [id,{g,state}] of Object.entries(nodeEls)){
 const data=ARCHIVE[run];
 const seen=visited.includes(id),available=versions(id).length>0;
 const fail=seen&&(workbench?data.failed===id:id==='writer'&&run==='12');
 const active=!tracking&&activeStage()===id;
 const replaying=playing&&id===path[index];
 const liveStatus=liveView?.data.stages?.[id]?.status;
 const observed={receiving:'正在接收',checking:'正在校验',ready:'已登记结果'}[liveStatus];
 const progress=observed||{SEND_INTENT:'模型已发送',RECEIPT_COMPLETE:'已收到，正在校验',SUBMITTED:'正在校验'}[data.sendState]||data.status;
 const status=fail?data.status:active?progress:!available?(id==='loop'?'未触发':'未到达'):!seen?'待回放':
   replaying?'回放中':id==='route'&&tracking&&path[index+1]==='loop'?'进入补查':id==='publish'?data.status:'已完成';
 state.textContent=status;g.setAttribute('aria-label',stages[id][0]+'，'+status);g.setAttribute('aria-pressed',String(id===chosen));g.setAttribute('class',['node',id==='loop'?'loop':'',id===chosen?'selected':'',fail?'fail':'',(!available||!seen)&&!active?'sleep':'',active||replaying?'active':''].join(' '))
 }
}
function historyButton(text,action,active){const b=el('button',text,'hist');b.setAttribute('aria-pressed',String(active));b.onclick=action;return b}
const detailTitles={
 plan:'研究问项',freeze:'各问项的证据要求',material:'登记计算',analysis:'各问项的分析判断',
 route:'路由依据',handoff:'交接内容',writer:'正文校验明细',publish:'发布记录',loop:'补查内容'
};
const readingState=new Map();
let lastDetailKey='',lastOverviewKey='',panelTransition;
let liveView=null,eventController=null;
const cardLabels={done:'已完成',pending:'待校验',limited:'有限',blocked:'已拦截',interrupted:'未校验'};
function archiveLinks(r){
 const group=el('div',undefined,'links');
 const sorted=[...r.links].sort((a,b)=>Number(b[0]==='阅读完整报告')-Number(a[0]==='阅读完整报告'));
 for(const [name,url] of sorted){
   const link=el('a',name+' ↗',name==='阅读完整报告'?'report-link':undefined);
   if(workbench&&(name==='阅读完整报告'||url==='/reports/'+run)){
     link.className='report-link';
     link.textContent=name;
     link.href='/reports/'+encodeURIComponent(run);
     group.append(link);continue;
   }
   link.href=url;link.target='_blank';link.rel='noopener';group.append(link);
   if(workbench)link.onclick=e=>{e.preventDefault();workbench.openArtifact(name,url)};
 }
 return group;
}
function showRevision(i){
 stop();tracking=false;following=false;setNode(chosen,i);alignCursor();tab='result';render();
 $('result').focus({preventScroll:true});
}
function historyContent(area,records){
 area.append(el('h4','本次运行 · '+records.length+' 份结果'));
 records.forEach((r,i)=>area.append(historyButton(r.label+'　查看产出',()=>showRevision(i),i===version)));
 if(!records.length)area.append(el('p','本次没有该节点的产出。','explain'));
 area.append(el('h4','其他运行的同一节点'));
 for(const {id:key,title} of catalog().filter(entry=>entry.id!==run)){
   const count=ARCHIVE[key]?.node[chosen].length;
   area.append(historyButton(title+(count===undefined?'':'　'+count+' 份'),async ()=>{
     await selectRun(key,chosen);$('result').focus({preventScroll:true});
   },false));
 }
}
function overviewContent(area,r,hasCards){
 if(!r){
   const skipped=chosen==='loop';
   const active=activeStage()===chosen;
   if(active&&hasCards)return;
   area.append(el('h4',active?ARCHIVE[run].status:skipped?'尚无补查记录':'本节点暂无产出'),
     el('p',active?'等待本阶段产生可用结果。':chosen==='publish'?'归档中没有正式报告。':'本次运行尚无此节点的归档结果。'));
 }else{
   if(r.label!==stages[chosen][0])area.append(el('h4',r.label));
   if(chosen==='publish'&&r.links.length)area.append(archiveLinks(r));
   area.append(el('p',r.summary));
   if(chosen==='plan'&&r.treePlan){
     const button=el('button','查看问项树和证据需求表','open-details');
     button.type='button';
     button.onclick=()=>showView('items');
     area.append(button);
   }
   const reasons=r.rows.filter(([name])=>name==='拦截原因');
   if(reasons.length){
     const box=el('div',undefined,'error-note');
     box.append(el('strong','校验未通过 · '+reasons.length+' 条拦截原因'),el('p',reasons[0][1]));
     area.append(box);
   }
   if(chosen!=='publish'&&r.links.length)area.append(archiveLinks(r));
 }
 if(!r?.items?.length)area.append(el('p',flowInfo[chosen],'explain'));
}
function overviewCards(record){
 const base=record?.items?.length?record.items:(record?.rows??[]).map(([title,summary],i)=>({
   id:'record-'+i,title,summary,status:title==='拦截原因'?'blocked':summary==='待校验'?'pending':'done',details:[]
 }));
 const job=liveView?.run===run?liveView.data:null;
 const latest=version===Math.max(0,versions().length-1);
 const liveStage=job?.stages?.[chosen];
 const sameWork=!record?.workItem||!liveStage?.workItem||record.workItem===liveStage.workItem;
 const transient=latest&&sameWork?(liveStage?.items??[]):[];
 const suppression=liveStage?.discard&&record?.items?.length;
 const rows=new Map();
 for(const item of transient){
   if(!suppression||item.status==='blocked'||item.status==='interrupted')rows.set(item.id,item);
 }
 for(const item of base){
   const prior=rows.get(item.id);
   if(item.status==='pending'&&['blocked','interrupted'].includes(prior?.status))continue;
   rows.set(item.id,item);
 }
 return [...rows.values()];
}
function scrollToLatestResult(){
 const list=$('result-list'),area=$('detail');
 if(matchMedia('(max-width:760px)').matches)list.lastElementChild?.scrollIntoView({block:'end'});
 else area.scrollTop=area.scrollHeight;
 $('new-results').hidden=true;
}
function updateCards(cards,animate){
 const list=$('result-list'),area=$('detail'),jump=$('new-results');
 const previous=new Map(Array.from(list.children,row=>[row.dataset.id,row]));
 $('result-stream').hidden=!cards.length;
 const pending=cards.filter(item=>item.status==='pending').length;
 const count=cards.length+' 项'+(pending?' · '+pending+' 项待校验':'');
 if($('result-count').textContent!==count)$('result-count').textContent=count;
 const tail=list.getBoundingClientRect().bottom;
 const nearEnd=matchMedia('(max-width:760px)').matches?tail>0&&tail<innerHeight+62:
   area.scrollHeight-area.clientHeight-area.scrollTop<62;
 const sticking=nearEnd&&!list.querySelector('details[open]')&&area.clientHeight>0;
 let fresh=0;
 for(const item of cards){
   let row=previous.get(item.id);
   previous.delete(item.id);
   const payload=JSON.stringify(item);
   if(row?.dataset.payload===payload)continue;
   const added=!row;
   if(added){row=el('li',undefined,'result-card');row.dataset.id=item.id;list.append(row);}
   row.dataset.payload=payload;
   row.dataset.status=item.status;
   const prior=row.querySelector('details')?.open||false;
   const header=el('div',undefined,'result-card-title');
   header.append(el('strong',item.title),el('span',cardLabels[item.status]||item.status,'result-state'));
   const summary=String(item.summary??''),preview=Array.from(summary).slice(0,106).join('');
   const details=item.details??[];
   row.replaceChildren(header);
   if(preview)row.append(el('p',preview+(preview.length<summary.length?'…':''),'result-preview'));
   if(details.length||preview.length<summary.length){
     const fold=el('details');fold.open=prior;
     fold.append(el('summary',chosen==='freeze'?'查看要求与来源':'查看完整内容'));
     if(preview.length<summary.length)fold.append(el('p',summary,'result-full'));
     const facts=el('dl');
     for(const [label,value] of details)facts.append(el('dt',label),el('dd',value));
     if(details.length)fold.append(facts);
     row.append(fold);
   }
   if(added&&animate){
     row.style.setProperty('--item-delay',Math.min(fresh++*32,128)+'ms');
     row.classList.add('result-arriving');
     row.addEventListener('animationend',()=>row.classList.remove('result-arriving'),{once:true});
   }
 }
 for(const row of previous.values())row.remove();
 if(fresh&&list.children.length>fresh){
   if(sticking)scrollToLatestResult();
   else jump.hidden=false;
 }
 if(!cards.length)jump.hidden=true;
}
function planningTreeContent(area,plan){
 const key=[run,'plan',plan.planning_sha256].join('/');
 if(!readingState.has(key))readingState.set(key,{open:new Map()});
 const {open}=readingState.get(key);
 const section=el('section',undefined,'planning-tree');
 const evidenceRows=new Map();
 const block=new Map(plan.blocking.map(row=>[row.evidence_id,row]));
 const states=new Map(plan.evidence_status.map(row=>[row.evidence_id,row]));
 const findings=plan.semantic_findings??[];
 const adoption=Object.entries(plan.analysis_leaf_adoption??{});
 const documents=new Map(plan.source_catalog.documents.map(doc=>[doc.document_id,doc.title]));
 const execution=new Map();
 for(const row of plan.reviewed_execution){
   const id=row.trace.evidence_id;
   if(id)execution.set(id,[...(execution.get(id)??[]),row]);
 }
 const note=(parent,label,value)=>{
   if(!value)return;
   const line=el('p',undefined,'planning-detail');
   line.append(el('strong',label+' '),document.createTextNode(value));
   parent.append(line);
 };
 const fold=(parent,id,label,expanded=false)=>{
   const row=el('details');
   row.open=open.get(id)??expanded;
   row.append(el('summary',label));
   row.ontoggle=()=>open.set(id,row.open);
   parent.append(row);
   return row;
 };
 const origin={MODEL_PROPOSAL:'原规划',PARENT_TEMPLATE:'模板新增',C2_REVIEW:'证据审阅'};
 const preparation={ADDITIONAL_BATCH_LIMIT:'追加取材已达批次上限',
   ADDITIONAL_ACTION_LIMIT:'追加取材已达动作上限',ELAPSED_TIME_LIMIT:'本次取材已达时间上限',
   READ_FAILED:'读取未能取得所需材料'};
 const location=source=>{
   const name=documents.get(source.document_id)??source.document_id;
   const range=source.line_start?(' · 第 '+source.line_start+'–'+source.line_end+' 行'):'';
   return name+' · PDF 第 '+source.pdf_page+' 页'+range;
 };
 section.append(el('h4','问项树'));
 for(const tree of plan.proposal.question_trees){
   const rows=new Map(tree.nodes.map(node=>[node.id,el('div',undefined,'planning-node')]));
   for(const node of tree.nodes){
     const holder=rows.get(node.id);
     if(node.kind==='SPLIT'){
       const branch=fold(holder,'node/'+node.id,node.question,node.id===tree.root_id);
       note(branch,'如何汇总',node.combine.check);
       note(branch,'证据不足时',node.combine.when_incomplete);
       for(const [company,review] of adoption){
         const root=review.roots[node.id];
         if(root?.pending_required_leaf_ids.length)
           note(branch,company+' 待核查',root.pending_required_leaf_ids.join('、'));
       }
       const branches=el('div',undefined,'planning-branches');
       for(const child of node.child_ids)branches.append(rows.get(child));
       branch.append(branches);
     }else{
       const leaf=fold(holder,'node/'+node.id,node.question,node.id===tree.root_id);
       note(leaf,'核查动作',node.check);
       if(plan.duplicate_leaf_refs?.[node.id])note(leaf,'重复核查','与 '+plan.duplicate_leaf_refs[node.id]+' 的问题、核查动作和证据相同');
       for(const issue of findings.filter(row=>row.leaf_id===node.id))note(leaf,'需复核',issue.detail);
       for(const [company,review] of adoption){
         const result=review.leaves[node.id];
         const evidence=result?.evidence??[];
         if(result?.answer){
           const status={ANSWERED:'已回答',LIMITED:'回答受限',OPEN:'待解决'}[result.answer.status];
           note(leaf,company+' 子问题结论（'+status+'）',result.answer.conclusion);
           note(leaf,company+' 结论限制',result.answer.limitation);
         }
         const used=evidence.filter(row=>row.used_refs.length).map(row=>row.evidence_id);
         const pending=evidence.filter(row=>row.mandatory&&!row.used_refs.length&&row.delivery_state!=='OTHER_COMPANY')
           .map(row=>row.evidence_id);
         note(leaf,company+' 实际采用',used.join('、'));
         note(leaf,company+' 待核查',pending.join('、'));
       }
       const links=el('div',undefined,'planning-evidence-links');
       for(const id of node.evidence_ids){
         const go=el('button','证据 '+id);
         go.type='button';
         go.onclick=()=>{
           const target=evidenceRows.get(id);
           if(!target)return;
           target.open=true;
           target.querySelector('summary').focus({preventScroll:true});
           target.scrollIntoView({block:'nearest'});
         };
         links.append(go);
       }
       leaf.append(links);
     }
   }
   section.append(rows.get(tree.root_id));
 }
 section.append(el('h4','证据需求表'));
 const metrics={revenue:'营业收入',operating_cash_flow_net:'经营活动现金流净额',accounts_receivable:'应收账款'};
 for(const item of plan.proposal.evidence_needs){
   const state=states.get(item.id);
   const title=item.kind==='METRIC'?item.fiscal_year+' 年'+(metrics[item.metric_id]??item.metric_id):
     item.kind==='REPORTED_AMOUNT'?item.fiscal_year+' 年 · '+item.purpose:item.purpose;
   const row=fold(section,'evidence/'+item.id,item.id+' · '+title,block.has(item.id));
   evidenceRows.set(item.id,row);
   note(row,'要求',item.mandatory?'必需':'可选');
   note(row,'证据用途',({DIRECT_OBSERVATION:'直接观察',INDIRECT_INDICATOR:'间接线索',COMPANY_STATEMENT:'公司陈述'})[item.evidence_role]);
   const target=item.source_target;
   if(state?.metric_location){
     const expected=state.metric_location;
     note(row,'计划来源',location(expected)+' · '+expected.table+' · '+expected.row_prefix.trim()+' · '+expected.fiscal_year+' 年列');
   }else if(target?.kind==='NEWS'){
     const start=target.published_from&&target.published_from!=='0001-01-01'?target.published_from:'未限定起日';
     note(row,'待检索',start+' 至 '+target.published_through+' · '+target.query);
   }else if(target?.mode==='SEARCH'){
     note(row,'待检索',target.reporting_year+' 年报 · '+target.query);
   }else if(target?.mode==='ANNUAL_METRIC'){
     note(row,'取数规则','先核对本地合并报表，缺项按研究截止日核对公开财报版本');
   }else if(item.kind==='CALCULATION'){
     note(row,'登记计算',item.calculation_slot+' · '+item.input_ids.join('、'));
   }
   note(row,'规划状态',state?.reason);
   if(block.has(item.id)){
     const gap=block.get(item.id);
     note(row,'暂停取材',gap.uses.map(use=>use.leaf_id).join('、')+' · '+gap.recovery);
   }
   const reads=execution.get(item.id)??[];
   for(const entry of reads){
     const expected=entry.expected_source?.excerpt;
     if(expected)note(row,'审阅指定来源',location(expected));
     const selected={LOCAL:'本地资料',PUBLIC_FILING:'巨潮年报',STRUCTURED_API:'公开财报接口',CALCULATION:'登记公式'};
     note(row,'选定来源',selected[entry.selected_material?.source]);
     const retrieval=entry.public_filing_retrieval;
     if(retrieval){
       note(row,'外部请求',String(retrieval.total_requests??retrieval.attempts)+' 次');
       const selection=retrieval.discovery?.selection;
       const meanings={FOUND:'已确认唯一全文',NO_MATCH:'查询范围内未找到全文',
         VERSION_REVIEW_REQUIRED:'存在多个版本或更正，等待审阅',REGISTERED_VERSION_MISMATCH:'与任务批准的公告版本不符',
         UNVERIFIABLE_SEARCH_RESULT:'公告查询结果不完整或无法核验'};
       if(selection)note(row,'公告筛选',(meanings[selection.status]??selection.status)+
         (selection.announcement_id?' · '+selection.announcement_id:''));
       note(row,'核验结果',retrieval.failure_type??(retrieval.source_confirmed?'来源已确认':'等待来源确认'));
     }
     if(!entry.actual_reads.length)note(row,'未执行',preparation[entry.preparation_status]);
     for(const result of entry.actual_reads){
       const proof=result.source_verification;
       if(proof){
         const actual=proof.row??proof.locator;
         if(actual)note(row,'实际取得',location(actual));
         if(proof.kind==='STATEMENT_FIELD'){
           note(row,'实际取得','东方财富 · '+proof.company_id+' · '+proof.fiscal_year+' 年合并利润表');
           note(row,'接口字段',proof.json_pointer);
           note(row,'版本日期',proof.version_date);
           note(row,'响应 SHA-256',proof.response_sha256);
         }
         if(proof.value!=null)note(row,'核验金额',proof.value+' 元');
         if(proof.locator)note(row,'原文',proof.locator.text);
       }else if(result.status==='FOUND'){
         for(const source of result.actual_sources??[])note(row,'实际检索命中',location(source));
         for(const number of result.calculated_values??[])note(row,'登记计算结果',
           number.unit==='PERCENTAGE_POINT'?number.value+' 个百分点':number.value+'（比率）');
       }else{
         const reason={NEGATIVE_BASE:'基期为负，普通同比不可计算',ZERO_DENOMINATOR:'分母为零',INCOMPARABLE:'输入不可比'};
         note(row,'未取得',reason[result.failure_type]??'本次读取未返回所需证据');
       }
     }
     if(entry.adopted_amount)note(row,'采用金额',entry.adopted_amount.standard_value+' 元');
     else if(entry.trace.amount_rule_id)note(row,'金额', '等待分析采用并核验对应年度列');
   }
 }
 const additions=plan.reviewed_execution.filter(row=>row.trace.origin!=='MODEL_PROPOSAL');
 if(additions.length){
   section.append(el('h4','审阅后的执行调整'));
   for(const row of additions){
     const trace=row.trace;
     const detail=fold(section,'review/'+trace.need_id,origin[trace.origin]+' · '+row.need.purpose);
     note(detail,'对应原问',trace.answer_item_ids.map(id=>plan.proposal.answer_items.find(item=>item.item_id===id)?.question??id).join('；'));
     note(detail,'原因',trace.reason);
     if(!row.actual_reads.length)note(detail,'未执行',preparation[row.preparation_status]);
   }
 }
 area.append(section);
}
function detailContent(area,r){
 if(chosen==='plan'&&r.treePlan){
   planningTreeContent(area,r.treePlan);
   return;
 }
 const stateKey=[run,chosen,version].join('/');
 if(!readingState.has(stateKey))readingState.set(stateKey,{query:'',open:null});
 const state=readingState.get(stateKey);
 const fold=chosen==='analysis'||chosen==='freeze';
 const list=el('div',undefined,fold?'questions':'values');
 area.append(el('h4',detailTitles[chosen]));
 const count=el('p',undefined,'match-count');
 count.setAttribute('role','status');
 let input,clear;
 if(r.rows.length>=5){
   const bar=el('div',undefined,'filterbar');
   input=el('input');input.type='search';input.value=state.query;input.placeholder='筛选标题或内容';
   input.setAttribute('aria-label','筛选本版'+detailTitles[chosen]);
   clear=el('button','清除');clear.onclick=()=>{input.value='';input.focus();filter()};
   input.oninput=filter;bar.append(input,clear);area.append(bar,count);
 }
 area.append(list);
 function filter(){
   if(input)state.query=input.value;
   const q=state.query.trim().toLocaleLowerCase();
   list.replaceChildren();
   let matches=0;
   for(const [i,[title,body]] of r.rows.entries()){
     if(q&&!(title+' '+body).toLocaleLowerCase().includes(q))continue;
     matches++;
     if(fold){
       const row=el('details');
       const line=el('summary',title);
       row.open=state.open===i;
       line.onclick=e=>{
         e.preventDefault();
         const expand=!row.open;
         for(const other of list.children)other.open=false;
         row.open=expand;state.open=expand?i:null;
       };
       row.append(line,el('p',body));list.append(row);
     }else{
       const row=el('div',undefined,chosen==='material'?'metric':'value-row');
       row.append(el('strong',title),el('p',body));list.append(row);
     }
   }
   if(clear)clear.disabled=state.query.length===0;
   count.textContent=q?'匹配 '+matches+' / '+r.rows.length+' 项':'共 '+r.rows.length+' 项';
   if(!matches)list.append(el('p','没有匹配项。清除筛选可查看本版全部内容。','explain'));
 }
 filter();
}
function inspect(){
 const records=versions(),r=records[version];
 const data=ARCHIVE[run];
 const awaiting=!r&&activeStage()===chosen?data.status:null;
 const cards=tab==='result'?overviewCards(r):[];
 const overviewKey=JSON.stringify([r?.label,r?.summary,r?.links,Boolean(r?.treePlan),awaiting,Boolean(cards.length)]);
 const key=JSON.stringify([run,chosen,version,tab,tab==='result'?null:r]);
 if(key===lastDetailKey){
   if(tab==='result'){
     if(overviewKey!==lastOverviewKey){
       lastOverviewKey=overviewKey;$('result-overview').replaceChildren();overviewContent($('result-overview'),r,cards.length);
     }
     const animate=liveView?.animate??true;
     updateCards(cards,isRunning()&&animate);
   }
   return;
 }
 const area=$('detail'),picker=$('version');
 const lostFocus=area.contains(document.activeElement);
 const hadContent=Boolean(lastDetailKey);
 lastDetailKey=key;
 $('kind').textContent=stages[chosen][2];$('name').textContent=stages[chosen][0];
 $('context').textContent=workbench?ARCHIVE[run].origin:run==='demo'?'工程回放':'Run '+run;
 $('version-label').hidden=records.length<=1;
 picker.replaceChildren();
 records.forEach((record,i)=>{const option=el('option',record.label);option.value=i;picker.append(option)});
 picker.value=version;
 $('items').textContent='明细'+(r?' '+r.rows.length:'');
 $('items').disabled=!r?.rows.length;
 for(const view of views)$(view).setAttribute('aria-pressed',String(tab===view));
 area.replaceChildren();area.scrollTop=0;
 if(tab==='history')historyContent(area,records);
 else if(tab==='items'&&r)detailContent(area,r);
 else{
   const overview=el('div');overview.id='result-overview';
   const stream=el('section',undefined,'result-stream');stream.id='result-stream';
   const head=el('div',undefined,'result-stream-head');
   const count=el('span');count.id='result-count';count.setAttribute('aria-live','polite');
   const jump=el('button','查看新结果');jump.id='new-results';jump.hidden=true;
   jump.onclick=scrollToLatestResult;
   head.append(el('h4',detailTitles[chosen]),count,jump);
   const list=el('ol');list.id='result-list';
   stream.append(head,list);area.append(overview,stream);
   lastOverviewKey=overviewKey;
   overviewContent(overview,r,cards.length);updateCards(cards,hadContent&&isRunning()&&following);
 }
 if(lostFocus)$(tab).focus({preventScroll:true});
 panelTransition?.cancel();
 if(hadContent&&!matchMedia('(prefers-reduced-motion: reduce)').matches){
   panelTransition=area.animate([{opacity:.68,transform:'translateY(4px)'},{opacity:1,transform:'none'}],{duration:160,easing:'ease-out'});
 }
}
function render(){
 draw();inspect();const path=seq();$('play').textContent=playing?'暂停回放':tracking&&index<path.length-1?'继续回放':'播放本次路径';
 if(workbench)$('question').textContent=ARCHIVE[run].question;
 $('play').setAttribute('aria-pressed',String(playing));
 $('play').disabled=isRunning()||!path.length;
 $('prev').disabled=isRunning()||index===0;$('next').disabled=isRunning()||index>=path.length-1;$('timeline').max=Math.max(0,path.length-1);$('timeline').value=index;
 $('timeline').disabled=isRunning()||!path.length;
 $('timeline').setAttribute('aria-valuetext',path.length?'第 '+(index+1)+' 步，'+stages[path[index]][0]:'暂无回放');
 $('step').textContent=isRunning()&&!following?'正在查看 '+stages[chosen][0]:
   versions().length?(index+1)+' / '+path.length+' · '+stages[chosen][0]:'本次未经过此节点';
 $('ending').textContent=ARCHIVE[run].status;$('origin').textContent=(ARCHIVE[run].origin??(run==='demo'?'离线工程样例':'真实模型归档 · Run '+run))+'　/　'+(isRunning()?'实时进度':'按步骤回放');
 const data=ARCHIVE[run];
 const stats=['补查 '+data.rounds+' 轮'];
 if(data.calls!==null&&data.calls!==undefined)stats.push(data.calls+' / '+data.maximumCalls+' 次订阅调用');
 if(data.tokens)stats.push(data.tokens.toLocaleString()+' tokens');
 if(data.executionMode==='CHATGPT_SUBSCRIPTION_LIVE')stats.push(data.referenceUsd==null?'API 参考费用未知':'API 参考 $'+data.referenceUsd,'实际账单未知');
 $('stats').textContent=stats.join('　·　');
 renderRunning();
}
function renderRunning(){
 const data=ARCHIVE[run];
 if(!data)return;
 const path=seq();
 const recoverable=data.job?.mode==='subscription'&&['INTERRUPTED','WORKER_ERROR'].includes(data.job.phase);
 $('running').hidden=!isRunning()&&!recoverable;
 $('recover-run').hidden=!recoverable;
 $('follow').hidden=!isRunning();
 $('cancel-run').hidden=!isRunning();
 if(recoverable)$('running-status').textContent=data.status+'。可检查已保存回执。';
 if(isRunning()){
   const stage=activeStage()||path.at(-1);
   const actual=liveView?.run===run?liveView.data.stages?.[stage]:null;
   const received=(actual?.items??[]).filter(item=>item.status==='pending').length;
   const progress={SEND_INTENT:'已发送，等待模型回复',RECEIPT_COMPLETE:'已收到模型回复，正在校验',
     SUBMITTED:'已提交回复，正在校验'}[data.sendState]||
     (data.statusCode==='AWAITING_RESPONSE'?'正在准备模型请求':data.status);
   const liveStatus={receiving:received?'已收到 '+received+' 项，待校验':'已连接，正在接收',
     checking:'已收到完整回复，正在校验',ready:'结果已登记'}[actual?.status]||
      (['freeze','material','loop'].includes(stage)&&actual?.items?.length?'已登记 '+actual.items.length+' 项':'');
   const message=data.job.cancelRequested?'已请求停止，等待当前步骤结束':liveStatus||progress;
   const label=stage?'当前执行 · '+stages[stage][0]+' · '+message:message;
   if($('running-status').textContent!==label)$('running-status').textContent=label;
   $('elapsed').textContent=actual?.startedAt&&['waiting','receiving','checking'].includes(actual.status)?
     '已用 '+Math.max(0,Math.floor((Date.now()-actual.startedAt)/1000))+' 秒':'';
   $('cancel-run').disabled=ARCHIVE[run].job.cancelRequested;
   $('follow').textContent=following?'正在跟随':'回到当前步骤';
   $('follow').setAttribute('aria-pressed',String(following));
 }
}
function connectEvents(){
 eventController?.abort();
 liveView=null;
 if(!workbench||!ARCHIVE[run]?.job)return;
 const selected=run,controller=new AbortController();
 eventController=controller;
 workbench.events(selected,controller.signal,(data,animate)=>{
   if(controller.signal.aborted||run!==selected)return;
   liveView={run:selected,data,animate};
   if(following&&activeStage()&&activeStage()!==chosen)followCurrent();
   else{draw();inspect();renderRunning();}
   if(data.finished||Object.values(data.stages).some(stage=>stage.discard))pollRun();
 });
}
function followCurrent(){
 const data=ARCHIVE[run];
 following=true;
 index=Math.max(0,seq().length-1);
 setNode(data.failed||activeStage()||seq()[index]||'plan');
 alignCursor();tab='result';render();
}
async function pollRun(){
 if(!isRunning()||polling||runSelect.disabled)return;
 const selected=run;
 polling=true;
 try{
   const latest=await workbench.read(selected);
   if(run!==selected||runSelect.disabled||JSON.stringify(latest)===JSON.stringify(ARCHIVE[run]))return;
   const previous=seq();
   ARCHIVE[run]=latest;
   if(previous.length>0&&latest.path.length===previous.length+1){
     transitionEdge=[previous.at(-1),latest.path.at(-1)];
     clearTimeout(streamTimer);
     streamTimer=setTimeout(()=>{transitionEdge=null;if(run===selected)draw()},700);
   }
   if(following)followCurrent();else render();
   $('notice').hidden=true;
 }catch(error){
   if(run===selected&&!runSelect.disabled){
     $('notice').hidden=false;
     $('notice').textContent='进度暂时无法读取，正在重新连接。';
   }
 }finally{polling=false}
}
if(workbench){
 $('page-title').textContent='研究工作台';
 $('new-run').hidden=false;
 const form=$('research-form'),dialog=$('new-research'),start=$('start-research'),error=$('start-error');
 const modeSelect=$('execution-mode'),authorization=$('authorize-run');
 const preset=workbench.subscriptionPreset;
 if(preset){
   const modelLabel=preset.model.replace(/^gpt-/,'')+' / '+preset.reasoningEffort;
   const option=el('option','真实订阅 · '+modelLabel);option.value='subscription';modeSelect.append(option);
   $('subscription-model').textContent=modelLabel+' · 一次新任务';
   $('subscription-limits').textContent='最多 '+preset.maximumCalls+' 次生成，最长 '+(preset.maximumElapsedSeconds/60)+' 分钟，保留作者调用。首错或发送结果未知即停止。';
   $('subscription-reference').textContent='API 参考费用达到 '+preset.referenceUsd+' 美元时停止后续发送。参考价格日期为 '+preset.referencePriceDate+'。订阅实际费用由账号决定。';
 }
 function modeChanged(){
   const live=modeSelect.value==='subscription';
   $('subscription-grant').hidden=!live;
   authorization.required=live;
   authorization.checked=false;
   start.textContent=live?'授权并开始研究':'开始研究';
 }
 modeSelect.onchange=modeChanged;
 $('new-run').onclick=()=>{error.hidden=true;modeChanged();dialog.showModal()};
 $('close-new').onclick=()=>dialog.close();
 $('follow').onclick=followCurrent;
 $('recover-run').onclick=async ()=>{
   const selected=run;
   $('recover-run').disabled=true;
   try{
     await workbench.post('/api/runs/'+selected+'/recover',{});
     if(run===selected)await selectRun(selected);
   }catch(error){
     $('notice').hidden=false;$('notice').textContent=error.message;
   }finally{$('recover-run').disabled=false}
 };
 $('cancel-run').onclick=async ()=>{
   const selected=run;
   $('cancel-run').disabled=true;
   try{
     const {job}=await workbench.post('/api/runs/'+selected+'/cancel',{});
     if(run===selected){ARCHIVE[run].job=job;render()}
   }catch(error){
     $('notice').hidden=false;$('notice').textContent=error.message;
   }
 };
 form.onsubmit=async event=>{
   event.preventDefault();start.disabled=true;error.hidden=true;
   try{
     const mode=$('execution-mode').value;
     const saved=JSON.parse(sessionStorage.getItem('finresearch-pending-start')||'null');
     const setting=mode==='subscription'?preset.model+'/'+preset.reasoningEffort:null;
     const submissionId=saved?.mode===mode&&saved.setting===setting?saved.submissionId:crypto.randomUUID().replaceAll('-','');
     sessionStorage.setItem('finresearch-pending-start',JSON.stringify({submissionId,mode,setting}));
     const body={submissionId,mode};
     if(mode==='subscription')Object.assign(body,{authorized:authorization.checked,model:preset.model,reasoningEffort:preset.reasoningEffort});
     const {id}=await workbench.post('/api/runs',body);
     await workbench.list();fillRuns();
     await selectRun(id);
     if(run!==id)throw new Error('任务已登记。重新提交可打开同一任务。');
     sessionStorage.removeItem('finresearch-pending-start');dialog.close();
   }catch(failure){
     error.textContent=failure.message;error.hidden=false;
   }finally{start.disabled=false}
 };
 setInterval(pollRun,1500);
 setInterval(renderRunning,1000);
}
if(run)switchRun(run);
$('workspace').dataset.ready='true';

