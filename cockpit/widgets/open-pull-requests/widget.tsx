import React from 'react';
import {Tile,EmptyState,StatusPill,PendingState} from '@veetbot/cockpit-kit';
type Tone='ok'|'error'|'attention'|'neutral';
type Signal=[string,Tone];
const s=(s:string,t:Tone='neutral'):Signal=>[s,t];
const reviews:Record<string,Signal>={approved:s('approved','ok'),changes_requested:s('changes requested','error'),review_required:s('required','attention'),pending:s('requested','attention'),commented:s('commented, not approved'),none:s('none submitted')};
const checks:Record<string,Signal>={passing:s('passed','ok'),failing:s('failed','error'),pending:s('pending','attention'),none:s('none reported'),skipped:s('skipped / neutral')};
const merges:Record<string,Signal>={clean:s('clean','ok'),blocked:s('blocked','error'),dirty:s('conflicts','error'),behind:s('behind base','attention'),unstable:s('unstable','attention'),draft:s('draft'),has_hooks:s('hooks apply')};
const labels=['needs action','waiting','ready','draft','unconfirmed'];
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
const group={display:'flex',flexWrap:'wrap' as const,alignItems:'center',gap:4};
export default function Widget({feeds,size}:any){
 const f=feeds['agent.github-pull-requests'],d=f?.data,arr=Array.isArray(d?.repositories),repos=arr?d.repositories:[];
 const active:any[]=[],clear:string[]=[],gaps:string[]=[],counts=[0,0,0,0,0];
 let total=0,missing=0;
 for(const r of repos){
  const repo=txt(r?.name)||'Repository';
  if(r?.status!=='ok'||!Number.isInteger(r.totalOpen)||r.totalOpen<0){gaps.push(repo+' unavailable');continue;}
  if(!r.totalOpen){clear.push(repo);continue;}
  const rows=(Array.isArray(r.pullRequests)?r.pullRequests:[]).filter((p:any)=>p&&typeof p==='object').slice(0,Math.min(300,r.totalOpen)).map((p:any)=>{
   const a=classify(p);counts[a.rank]++;return {...a,p};
  }).sort((a:any,b:any)=>a.rank-b.rank||(Number(b.p.number)||0)-(Number(a.p.number)||0));
  const gap=r.totalOpen-rows.length;
  total+=r.totalOpen;missing+=gap;
  active.push({repo,rows,count:r.totalOpen,rank:rows[0]?.rank??4,gap});
 }
 active.sort((a,b)=>a.rank-b.rank||b.count-a.count||a.repo.localeCompare(b.repo));
 const partial=!arr||gaps.length>0;
 const sec=Number.isFinite(d?.expectedIntervalSec)&&d.expectedIntervalSec>0?d.expectedIntervalSec:180;
 const dt=Date.parse(d?.observedAt||'');const freshness={observedAt:Number.isFinite(dt)?dt:null,expectedIntervalSec:sec,error:f?.error?'Refresh failed':d&&partial?(gaps.join(' · ')||'Repository data unavailable'):null};
 const empty=partial?'No open PRs confirmed':!repos.length?'No repositories configured':'No open pull requests';
 const compact=size==='tall';
 const short=(repo:string)=>{const leaf=repo.split('/').pop()||repo;return repos.some((r:any)=>r?.name!==repo&&txt(r?.name).split('/').pop()===leaf)?repo:leaf;};
 const footer=clear.length?`No open PRs: ${clear.map(short).join(' · ')}`:`Refreshes every ${Math.round(sec/60)} min`;
 return <Tile title={d&&active.length?`Open pull requests · ${total}${partial?'+':''}`:'Open pull requests'} size={size} freshness={freshness} footer={footer}>
 {!d?<PendingState/>:!active.length?<EmptyState title={empty}/>:<div style={{display:'flex',flexDirection:'column',flex:1,minHeight:0,height:'100%',gap:8}}>
 {active.length>1&&<div style={{...group,columnGap:14,fontSize:13,overflowWrap:'anywhere',maxHeight:'30%',overflowY:'auto',flexShrink:0}}>{active.map(({repo,count})=><span key={repo}><strong>{short(repo)}</strong> · {count}</span>)}</div>}
 {total>1&&<div style={group}>{counts.map((n,i)=>n?<StatusPill key={i} tone={tones[i]}>{n} {labels[i]}</StatusPill>:null)}{missing>0&&<StatusPill>{missing} without details</StatusPill>}</div>}
 <div tabIndex={0} role="region" aria-label="Open pull requests by repository" style={{flex:1,minHeight:0,overflowY:'auto',overflowWrap:'anywhere'}}>
 {active.map(({repo,rows,count,gap},i)=><section key={repo} aria-label={repo} style={{paddingBottom:10}}>
 {i>0&&<div style={{height:1,background:'currentColor',opacity:0.18,marginBottom:10}}/>}
 <div style={{...group,justifyContent:'space-between',gap:8}}>
 <strong role="heading" aria-level={3} style={{fontSize:compact?17:19,fontWeight:750,lineHeight:1.25,letterSpacing:'-0.02em'}}>{repo}</strong>
 <StatusPill tone="neutral"><strong>{count} open</strong></StatusPill>
 </div>
 {rows.map(({p,rank,pairs,draft}:any,j:number)=><div key={j} style={{paddingLeft:compact?10:16,marginTop:9}}>
 <div style={{...group,columnGap:7}}><span style={{fontSize:14,fontWeight:600,lineHeight:1.35}}><span style={{opacity:0.72}}>#{Number.isInteger(p.number)?p.number:'?'} </span>{txt(p.title,500)||'Untitled pull request'}</span>
 {txt(p.author)&&<span style={{fontSize:12,opacity:0.74}}>@{txt(p.author,100)}</span>}
 <StatusPill tone={tones[rank]}>{labels[rank]}</StatusPill>{draft&&rank!==3&&<StatusPill>Draft</StatusPill>}</div>
 <div style={{...group,marginTop:5}}>{pairs.map(([name,state]:[string,Signal],k:number)=><StatusPill key={k} tone={state[1]}>{name}: {state[0]}</StatusPill>)}</div>
 </div>)}
 {gap>0&&<div style={{paddingLeft:12,fontSize:13,marginTop:6}}>{gap} open without status details</div>}
 </section>)}
 </div></div>}
 </Tile>;
}
