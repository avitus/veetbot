import React from 'react';
import {Tile, EmptyState, PendingState, useNow} from '@veetbot/cockpit-kit';

function Bookplate(){
 return <svg aria-hidden="true" width="34" height="42" viewBox="0 0 34 42" fill="none" style={{flexShrink:0}}>
  <rect x="2" y="2" width="29" height="38" rx="3" fill="currentColor" opacity="0.07"/>
  <path d="M31 34H5a3 3 0 0 0 0 6h26V2H5a3 3 0 0 0-3 3v32M7 2v32" stroke="currentColor" strokeWidth="1.4" opacity="0.72" strokeLinejoin="round"/>
  <path d="M17 1h8v16l-4-3-4 3Z" fill="currentColor"/>
  <path d="M7 37h21" stroke="currentColor" opacity="0.35"/>
 </svg>;
}
export default function Widget({feeds,size}:any){
 const d=new Date(useNow());
 const day=Date.UTC(d.getFullYear(),d.getMonth(),d.getDate())/86400000;
 const data=feeds['agent.kindle-daily']?.data;
 const card=Array.isArray(data?.cards)?data.cards.find((c:any)=>c?.day===day&&typeof c.quote==='string'&&c.quote.trim()):null;
 const fresh={observedAt:data?.observedAt??null,expectedIntervalSec:86400,error:data?.error??null};
 const quote=card?.quote.trim()||'';
 const book=String(card?.book||'');
 const title=book.length>54?book.split(': ')[0]:book;
 const author=String(card?.author||'');
 const compact=size==='tall', wide=size==='wide';
 const n=quote.length;
 const fontSize=compact?(n<110?24:n<190?20:n<300?17:16):wide?(n<135?30:n<260?24:n<425?20:17):(n<110?28:n<210?23:n<340?19:16);
 const stamp=d.toLocaleDateString('en-US',{weekday:'short',month:'short',day:'numeric'});
 return <Tile title="Kindle · Daily highlight" size={size} freshness={fresh}>
 {!data?<PendingState/>:!card?<EmptyState title="No highlight for today" detail="Waiting for the next library refresh."/>:
 <figure key={day} style={{display:'flex',flexDirection:'column',flex:1,height:'100%',minHeight:0,minWidth:0,margin:0,padding:compact?'0 2px':'0 8px',gap:compact?8:12,boxSizing:'border-box'}}>
  <div style={{display:'flex',alignItems:'center',gap:12,flexShrink:0}}>
   <svg width="27" height="20" viewBox="0 0 27 20" fill="currentColor" aria-hidden="true"><path d="M0 20v-7C0 6 4 2 11 0v3C7 5 6 7 6 10h5v10ZM15 20v-7c0-7 4-11 11-13v3c-4 2-5 4-5 7h5v10Z"/></svg>
   <span style={{flex:1,height:1,background:'currentColor',opacity:0.2}}/>
   <time style={{fontSize:11,fontWeight:600,letterSpacing:'0.12em',textTransform:'uppercase',opacity:0.74}}>{stamp}</time>
  </div>
  <div tabIndex={0} role="region" aria-label="Highlight text" style={{display:'flex',flexDirection:'column',flex:'1 1 auto',minHeight:0,overflowY:'auto'}}>
   <blockquote style={{margin:'auto 0',flexShrink:0,maxWidth:'56ch',fontFamily:'Iowan Old Style, Georgia, serif',fontSize,lineHeight:n>300?1.4:1.34,letterSpacing:fontSize>20?'-0.022em':'normal',overflowWrap:'anywhere',whiteSpace:'pre-line',textWrap:n<135?'balance':'pretty'}}>{quote}</blockquote>
  </div>
  <figcaption style={{display:'flex',alignItems:'center',gap:12,flexShrink:0,padding:'2px 0 4px'}}>
   <Bookplate/>
   <div style={{minWidth:0,lineHeight:1.3}}>
    <div title={book} style={{fontWeight:600,fontSize:compact?14:15,letterSpacing:'-0.01em',display:'-webkit-box',WebkitLineClamp:2,WebkitBoxOrient:'vertical',overflow:'hidden',overflowWrap:'anywhere'}}>{title}</div>
    <div title={author} style={{fontSize:13,marginTop:3,opacity:0.78,overflow:'hidden',textOverflow:'ellipsis',whiteSpace:'nowrap'}}>{author}</div>
   </div>
  </figcaption>
 </figure>}
 </Tile>;
}
