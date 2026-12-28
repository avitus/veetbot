import React from 'react';
import {Tile,EmptyState,StatusPill,PendingState} from '@veetbot/cockpit-kit';
type Tone='ok'|'error'|'attention'|'neutral';
type Signal=[string,Tone];
const s=(s:string,t:Tone='neutral'):Signal=>[s,t];
const reviews:Record<string,Signal>={approved:s('approved','ok'),changes_requested:s('changes requested','error'),review_required:s('required','attention'),pending:s('requested','attention'),commented:s('commented, not approved'),none:s('none submitted')};
const checks:Record<string,Signal>={passing:s('passed','ok'),failing:s('failed','error'),pending:s('pending','attention'),none:s('none reported'),skipped:s('skipped / neutral')};
const merges:Record<string,Signal>={clean:s('clean','ok'),blocked:s('blocked','error'),dirty:s('conflicts','error'),behind:s('behind base','attention'),unstable:s('unstable','attention'),draft:s('draft'),has_hooks:s('hooks apply')};
const tones:Tone[]=['error','attention','ok','neutral','neutral'];
const txt=(v:any,n=200)=>typeof v==='string'?v.slice(0,n):'';
const known=(v:string)=>['passing','none','skipped'].includes(v);
function classify(p:any){
 const v=p.classificationVersion===2, rev=reviews[p.review]||s('unknown');
 const old=p.reviewOnOlderCommit===true, draft=p.draft===true||p.mergeState==='draft';
 const ck=(k:string)=>v?(checks[p[k]]||s('unknown')):s('unclassified');
 const ci=ck('checks'),auto=ck('automatedReview'),sec=ck('security');
 const merge=p.merge==='conflicting'?s('conflicts','error'):merges[p.mergeState]||s('unknown');
 const bad=p.merge==='conflicting'||p.mergeState==='dirty'||rev[1]==='error'||[ci,auto,sec].some(a=>a[1]==='error')||p.mergeState==='blocked'&&!draft;
 const wait=rev[1]==='attention'||[ci,auto,sec].some(a=>a[1]==='attention')||['unstable','behind'].includes(p.mergeState)||old;
 const ready=!draft&&p.draft===false&&p.merge==='mergeable'&&p.mergeState==='clean'&&v&&p.review==='approved'&&!old&&p.checks==='passing'&&known(p.security)&&known(p.automatedReview);
 const rank=bad?0:draft?3:wait?1:ready?2:4;
 const pairs:[string,Signal][]=[['Review',old?s(rev[0]+' · older commit',rev[1]==='error'?'error':'attention'):rev],['CI',ci],['Merge',merge]];
 if(p.merge!=='conflicting'&&p.mergeState!=='dirty'&&p.mergeState!=='clean'&&p.merge==='mergeable')pairs.push(['Conflicts',s('none')]);
 if(p.merge!=='conflicting'&&p.merge!=='mergeable'&&p.mergeState!=='dirty')pairs.push(['Conflicts',s('unknown')]);
 if(!v||p.automatedReview!=='none')pairs.push([txt(p.automatedReviewNames,50)||'Auto-review',auto]);
 if(!v||p.security!=='none')pairs.push(['Security',sec]);
 return {rank,pairs,draft};
}
function reason(p:any,rank:number){
 const v=p.classificationVersion===2;
 if(p.merge==='conflicting'||p.mergeState==='dirty')return 'Conflicts';
 if(v&&p.security==='failing')return 'Security failed';
 if(v&&p.checks==='failing')return 'CI failed';
 if(v&&p.automatedReview==='failing')return 'Auto-review failed';
 if(p.review==='changes_requested')return 'Changes requested';
 if(rank===0)return 'Merge blocked';
 if(rank===3)return 'Draft';
 if(rank===2)return 'Ready';
 if(p.mergeState==='behind')return 'Behind base';
 if(v&&p.checks==='pending')return 'CI pending';
 if(v&&p.security==='pending')return 'Security pending';
 if(p.reviewOnOlderCommit)return 'Old review';
 if(p.review==='review_required')return 'Review required';
 if(p.review==='pending')return 'Review requested';
 if(v&&p.automatedReview==='pending')return 'Auto-review pending';
 if(p.mergeState==='unstable')return 'Unstable';
 if(p.review==='none')return 'No review';
 if(p.review==='commented')return 'Not approved';
 if(v&&p.checks==='none')return 'No CI reported';
 return 'Unconfirmed';
}
const line={display:'flex',alignItems:'center',gap:8};
const muted={fontSize:12,opacity:0.72,fontWeight:450};
function Entry({row,compact}:any){
 const {p,rank,draft,pairs}=row;
 const [open,setOpen]=React.useState(false);
 const number=<span style={{...muted,fontVariantNumeric:'tabular-nums',whiteSpace:'nowrap'}}>#{Number.isInteger(p.number)?p.number:'?'}</span>;
 const state=<StatusPill tone={tones[rank]}>{reason(p,rank)}</StatusPill>;
 const title=<span style={{fontSize:14,fontWeight:500,letterSpacing:'-0.01em',minWidth:0,flex:1}}>{draft&&rank!==3?'Draft · ':''}{txt(p.title,500)||'Untitled pull request'}</span>;
 return <div>
 <button type="button" aria-expanded={open} onClick={()=>setOpen(!open)} style={{...line,textAlign:'left',width:'100%',minHeight:38,border:0,padding:compact?'6px 0':'7px 0 7px 8px',background:'none',color:'inherit',font:'inherit',lineHeight:1.35,overflowWrap:'anywhere',cursor:'pointer'}}>
 {compact?<span style={{flex:1,minWidth:0}}>{title}<span style={{...line,marginTop:4}}>{number}{state}</span></span>:<>{number}{title}{state}</>}
 <span aria-hidden="true" style={{width:6,height:6,margin:'0 5px',flexShrink:0,opacity:0.6,borderRight:'1.5px solid currentColor',borderBottom:'1.5px solid currentColor',transform:open?'rotate(225deg)':'rotate(45deg)'}}/>
 </button>
 {open&&<div style={{padding:'2px 6px 12px',fontSize:12}}>
 <div style={{...muted,marginBottom:7}}>{txt(p.author,100)?'@'+txt(p.author,100):'Author unknown'}</div>
 <div style={{display:'grid',gridTemplateColumns:'repeat(auto-fit,minmax(min(122px,100%),1fr))',gap:8}}>{pairs.map(([label,signal]:[string,Signal],i:number)=><div key={i} style={{minWidth:0}}><div style={{marginBottom:3,opacity:0.8}}>{label}</div><StatusPill tone={signal[1]}>{signal[0]}</StatusPill></div>)}</div>
 </div>}
 </div>;
}
export default function Widget({feeds,size}:any){
 const f=feeds['agent.github-pull-requests'],d=f?.data,arr=Array.isArray(d?.repositories),repos:any[]=arr?d.repositories:[];
 const leaf=(name:string)=>name.split('/').pop()||name;
 let total=0,partial=!arr;
 const projects=repos.map(r=>{
  const name=txt(r?.name)||'Repository',short=repos.some(o=>o?.name!==name&&leaf(txt(o?.name))===leaf(name))?name:leaf(name);
  const ok=r?.status==='ok'&&Number.isInteger(r.totalOpen)&&r.totalOpen>=0;
  const count=ok?r.totalOpen:0;
  total+=count;if(!ok)partial=true;
  const rows=(Array.isArray(r?.pullRequests)?r.pullRequests:[]).filter((p:any)=>p&&typeof p==='object').slice(0,Math.min(count,300)).map((p:any)=>({...classify(p),p})).sort((a:any,b:any)=>a.rank-b.rank||b.p.number-a.p.number);
  return {name,short,count,ok,rows,gap:count-rows.length,order:!ok?0:!count?9:rows[0]?.rank??4};
 }).filter(project=>project.count>0).sort((a,b)=>a.order-b.order||b.count-a.count||a.name.localeCompare(b.name));
 const sec=Number.isFinite(d?.expectedIntervalSec)&&d.expectedIntervalSec>0?d.expectedIntervalSec:180;
 const dt=Date.parse(d?.observedAt||'');const freshness={observedAt:Number.isFinite(dt)?dt:null,expectedIntervalSec:sec,error:f?.error?'Refresh failed':d&&partial?'Incomplete project data':null};
 const compact=size==='tall';
 return <Tile title={d&&total?`Open pull requests · ${total}${partial?'+':''}`:'Open pull requests'} size={size} freshness={freshness}>
 {!d?<PendingState/>:!projects.length?<EmptyState title={!arr?'Projects unavailable':partial||f?.error?'No open PRs confirmed':!repos.length?'No projects configured':'No open pull requests'}/>:<div tabIndex={0} role="region" aria-label="Pull requests by project" style={{minHeight:0,flex:1,height:'100%',overflowY:'auto',overflowWrap:'anywhere',lineHeight:1.35}}>
 {projects.map(({name,short,count,rows,gap},i)=><section key={name} aria-label={name} style={{paddingBottom:compact?6:9}}>
 {i>0&&<div style={{height:1,background:'currentColor',opacity:0.13,marginBottom:compact?6:9}}/>}
 <div style={{...line,minHeight:26,flexWrap:'wrap',rowGap:2}}>
 <svg aria-hidden="true" width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.45" strokeLinecap="round" strokeLinejoin="round" style={{opacity:0.65,flexShrink:0}}><path d="M13 14H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9v9H4a2 2 0 0 0-2 2M12 11v3M5 5h4"/></svg>
 <strong role="heading" aria-level={3} title={name} style={{fontSize:16,letterSpacing:'-0.02em',fontWeight:680}}>{short}</strong>
 <span style={muted}>{count} open</span>
 </div>
 {rows.map((row:any)=><Entry key={row.p.number} row={row} compact={compact}/>)}
 {gap>0&&<div style={{fontSize:13,marginTop:5}}>{gap} open without details</div>}
 </section>)}
 </div>}
 </Tile>;
}
