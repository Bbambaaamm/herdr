'use strict';
const statusNode=document.getElementById('status'), project=document.getElementById('project'), board=document.getElementById('board'), sources=document.getElementById('sources');
const filter=document.getElementById("filter"), count=document.getElementById("count");
let snapshot=null;
const overview=document.getElementById("overview"),grafana=document.getElementById("grafana");
function view(name){board.hidden=name!=="kanban";overview.hidden=name!=="overview";grafana.hidden=name!=="grafana";}
for(const name of ["overview","kanban","grafana"])document.getElementById(name+"-tab").addEventListener("click",()=>view(name));
function node(tag,text,cls){const n=document.createElement(tag);n.textContent=text;if(cls)n.className=cls;return n;}
const roadmapStatus=document.getElementById("roadmap-status"),roadmapStages=document.getElementById("roadmap-stages");
const stageNames=["RC13 & Hermes","Autonomous control","Distributed execution","Durable recovery","Fleet authority & security","Control Center","End-to-end"];
function renderRoadmap(data){
  roadmapStages.replaceChildren();roadmapStatus.textContent="Evidence unavailable · UNKNOWN";
  const states=new Set(["PASS","FAIL","BLOCKED","NOT_RUN","UNKNOWN"]);
  if(!data||data.status!=="operator_published"||!Number.isSafeInteger(data.observed_at)||Date.now()/1000-data.observed_at>129600||data.observed_at>Date.now()/1000||data.total!==35||!Array.isArray(data.stages)||data.stages.length!==7)return;
  let passed=0;
  for(let i=0;i<7;i++){
    const stage=data.stages[i];
    if(!stage||stage.stage!=="ABCDEFG"[i]||!Array.isArray(stage.checks)||stage.checks.length!==5||!stage.checks.every(s=>states.has(s))||stage.passed!==stage.checks.filter(s=>s==="PASS").length)return;
    passed+=stage.passed;
  }
  if(passed!==data.passed)return;
  roadmapStatus.textContent=`${passed}/35 verified checks · ${(passed/35*100).toFixed(1)}% evidence coverage · operator-published ${new Date(data.observed_at*1000).toLocaleString()} · not release approval`;
  for(let i=0;i<7;i++){
    const stage=data.stages[i],row=node("div","","roadmap-row");
    row.append(node("strong",`${stage.stage} · ${stageNames[i]}`));
    const progress=node("progress","");progress.max=5;progress.value=stage.passed;
    progress.setAttribute("aria-label",`${stage.stage}: ${stage.passed} of 5`);
    row.append(progress,node("span",`${stage.passed}/5 · ${stage.checks.join(", ")}`));roadmapStages.append(row);
  }
}
function render(){board.replaceChildren();sources.replaceChildren();count.textContent="";overview.replaceChildren();if(!snapshot)return;const selected=snapshot.sources.filter(s=>s.profile===project.value);for(const s of selected)overview.append(node("p",`${s.kind}: ${s.status} · ${s.rows.length} observed records`));for(const s of selected)sources.append(node('p',`${s.kind}: ${s.status} (${s.reason})`));const queue=selected.find(s=>s.kind==='queue');if(!queue||queue.status!=='available'){board.append(node('p','Task source unavailable'));return;}const groups=new Map(["pending","running","blocked","done","failed"].map(k=>[k,[]]));const term=filter.value.trim().toLowerCase();let visible=0;for(const task of queue.rows){if(term&&!`${task.issue??""} ${task.issue_title??""} ${task.agent??""} ${task.task_id??""} ${task.blocker??""}`.toLowerCase().includes(term))continue;visible++;const key=String(task.status||'unknown');if(!groups.has(key))groups.set(key,[]);groups.get(key).push(task);}count.textContent=`${visible} / ${queue.rows.length} observed tasks`;for(const [key,rows] of groups){const lane=node('section','','lane');lane.dataset.state=key;lane.append(node('h2',`${key} (${rows.length})`));if(!rows.length)lane.append(node('p','No matching tasks','empty'));for(const t of rows){const card=node('article','','task');card.append(node('strong',`${t.issue??''} ${t.issue_title??t.task_id??"Unknown task"}`),node('p',String(t.agent??'')),node('p',String(t.blocker??'')));const detail=node("details","");detail.append(node("summary","Task details"));for(const k of ["task_id","repo","scheduler_state","attempts","max_attempts","pr_number","updated_at"])if(t[k]!=null)detail.append(node("p",`${k}: ${t[k]}`));if(typeof t.repo==="string"&&/^Bbambaaamm\/[A-Za-z0-9_.-]+$/.test(t.repo)){for(const [kind,id] of [["issues",t.issue],["pull",t.pr_number]])if(Number.isSafeInteger(id)&&id>0){const a=node("a",`${kind} #${id}`);a.href=`https://github.com/${t.repo}/${kind}/${id}`;a.target="_blank";a.rel="noopener noreferrer";detail.append(a);}}card.append(detail);lane.append(card);}board.append(lane);}}
async function refresh(){try{const r=await fetch('/agent-platform/api/v1/overview',{cache:'no-store'});if(!r.ok)throw Error('unavailable');const d=await r.json();if(!Array.isArray(d.sources)||!Number.isFinite(d.generated_at)||Date.now()/1000-d.generated_at>90||d.generated_at>Date.now()/1000+5)throw Error('stale');const old=project.value;snapshot=d;renderRoadmap(d.roadmap);project.replaceChildren();for(const p of new Set(d.sources.map(s=>s.profile))){const o=node('option',p);o.value=p;project.append(o);}if([...project.options].some(o=>o.value===old))project.value=old;statusNode.textContent='Snapshot: '+new Date(d.generated_at*1000).toLocaleString();render();document.querySelector(".server-fallback")?.setAttribute("hidden", "");}catch{snapshot=null;renderRoadmap(null);overview.replaceChildren();board.replaceChildren();sources.replaceChildren();count.textContent='';statusNode.textContent='Data unavailable or stale';}finally{setTimeout(refresh,30000);}}
project.addEventListener('change',render);filter.addEventListener('input',render);refresh();
