import React from 'react';
import {Tile,EmptyState,PendingState,useNow} from '@veetbot/cockpit-kit';
export default function Widget({feeds,size}:any){
 const d=new Date(useNow());
 const day=Date.UTC(d.getFullYear(),d.getMonth(),d.getDate())/86400000;
 const data=feeds['agent.kindle-daily']?.data;
 const card=Array.isArray(data?.cards)?data.cards.find((c:any)=>c?.day===day&&typeof c.quote==='string'):null;
 const fresh={observedAt:data?.observedAt??null,expectedIntervalSec:86400,error:data?.error??null};
 const title=String(card?.book||'').split(': ')[0];
 const n=card?.quote.length||0;
 const fs=(n<105?24:n<210?20:n<340?17:15)+(size==='wide'?2:0);
 return <Tile title="Kindle · Daily highlight" size={size} freshness={fresh}>
 {!data?<PendingState/>:!card?<EmptyState title="No highlight for today" detail="Waiting for the next library refresh."/>:
 <div key={day} style={{display:'flex',flexDirection:'column',height:'100%',flex:1,minHeight:0,gap:12,padding:'4px 0'}}>
  <div style={{flex:'1 1 auto',minHeight:0,overflowY:'auto',padding:'0 10px 0 14px',borderLeft:'3px solid currentColor',display:'flex',flexDirection:'column'}}>
   <div style={{margin:'auto 0',fontFamily:'Georgia, serif',fontSize:fs,lineHeight:1.38,overflowWrap:'anywhere',letterSpacing:'-0.01em'}}>“{card.quote}”</div>
  </div>
  <div style={{flexShrink:0,paddingLeft:17,lineHeight:1.35}}>
   <div style={{fontSize:14,fontWeight:600,overflow:'hidden',whiteSpace:'nowrap',textOverflow:'ellipsis'}}>{card.author}</div>
   <div title={card.book} style={{fontSize:13,fontStyle:'italic',opacity:0.78,overflow:'hidden',whiteSpace:'nowrap',textOverflow:'ellipsis'}}>{title}</div>
  </div>
 </div>}
 </Tile>;
}