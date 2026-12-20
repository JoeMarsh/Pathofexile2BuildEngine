// Portable 60 Hz practice rules. No rendering, clocks or DOM dependencies.
export const HZ=60, edge=9
// Preview's range_backflip_conditional_distance defines when to jump.
// Travel length is a separate practice estimate, constrained by the arena edge.
const jumpTravelM=3
export const triggersJump=(p,target,g)=>distance(p,target)<=g.backflipM
export const distance=(a,b)=>Math.hypot(a.x-b.x,a.y-b.y)
export const unit=(x,y)=>{const d=Math.hypot(x,y)||1;return {x:x/d,y:y/d}}
const toward=(a,b)=>unit(b.x-a.x,b.y-a.y)
const offset=(a,d,r)=>({x:a.x+d.x*r,y:a.y+d.y*r})
function move(a,d,r){
  const next=offset(a,d,r), k=Math.max(1,Math.hypot(next.x,next.y)/edge)
  a.x=next.x/k;a.y=next.y/k
}
export function lock(p,aim,g){
  return offset(p,toward(p,aim),Math.min(g.rangeM,distance(p,aim)))
}
export function start(b,mode='pack'){
  const warded=mode==='warded'
  if(warded)mode='boss'
  const g=b.skillGeometry,c=b.combatSim
  if(!b.mechanics?.base)throw Error('Missing Comet calculation profile')
  if(g?.archetype!=='sky_drop'||!(g.fallDelayS>0&&g.radiusM>0&&g.rangeM>0&&g.backflipM>0&&b.speed>0))throw Error('Missing Comet geometry')
  return {b,g,c,mode,warded,params:b.mechanics.params||{},costs:b.mechanics.costs||{},rng:{hit:731,guard:816,proc:371,siphon:113,rupture:738},log:[],events:[],freeMove:true,t:0,casts:0,hits:0,slain:0,total:mode==='boss'?1:18,
    p:{x:-3,y:0,life:b.life,es:b.es,mana:c.mana,face:1,cooldowns:{},ready:0,roll:0,lock:0,last:-9999,flasks:[2,2]},
    foes:[],effects:[],wave:0,next:1,lastHit:null,damage:0,taken:0,reason:'Closing distance'}
}
function spawn(s){
  const boss=s.mode==='boss'
  for(let i=0;i<(boss?1:6);i++){
    const a=s.wave*2.35+(i-2.5)*.24
    const r=boss?4.8:(i%2?7.8:5.7)
    // The optional warded drill splits the same total health budget.
    const hp=s.warded?19500000:boss?26500000:1550000
    const es=s.warded?4000000:0,mana=s.warded?3000000:0
    s.foes.push({x:boss?r:r*Math.cos(a),y:boss?0:r*Math.sin(a),hp,max:hp,
      es,maxES:es,mana,maxMana:mana,manaShield:s.warded?.25:0,
      boss,id:s.wave*6+i,ready:0,speed:boss?2.45:2.7+.22*i,r:boss?.7:.33})
  }
  s.wave++;s.next=s.t+228
}
function event(s,type,pos,time,extra={}){
  s.effects.push({type,x:pos.x,y:pos.y,start:s.t,end:s.t+time,...extra})
}
function absorb(actor,n,share){
  const shield=Math.min(actor.es,n)
  actor.es-=shield
  const mana=Math.min(actor.mana,(n-shield)*share)
  actor.mana-=mana
  return n-shield-mana
}
// Independent deterministic streams keep defensive rolls stable across targeting changes.
function random(s,stream='hit'){
  const v=(Math.imul(s.rng[stream],1664525)+1013904223)>>>0
  s.rng[stream]=v
  return v/4294967296
}
const skillName=k=>k?.startsWith('storm')?'Elemental Storm · '+k.slice(5):({curse:'Elemental Weakness',eye:'Eye of Winter',bomb:'Living Bomb',mark:"Sniper's Mark"}[k]||k||'Comet')
function note(s,message,data={}){
  const entry={tick:s.t,message,...(data.popup?{kind:'proc'}:{}),...data}
  s.events.push(entry)
  s.log.unshift(entry)
  if(s.log.length>90)s.log.pop()
}
const round=Math.round
const ticks=seconds=>Math.max(1,round(seconds*HZ))
export function rollHit(row,critical,roll,mod={}){
  const parts={}
  for(const [type,values] of Object.entries(row.types)){
    const i=critical?2:0
    const rolled=values[i]+(values[i+1]-values[i])*roll()
    parts[type]=rolled*(mod[type]??1)*(critical?(mod.CritMultiplier??1):1)
  }
  return parts
}
export function expectedHit(row){
  const mean=crit=>Object.values(rollHit(row,crit,()=>.5)).reduce((a,b)=>a+b,0)
  return mean(false)*(1-row.crit)+mean(true)*row.crit
}
function liveMods(s,f,e){
  const m=s.b.mechanics,t=s.t
  const flags=[...e.flags||[]]
  if(f.frozen>t)flags.push('Frozen')
  else if(f.chilled>t)flags.push('Chilled')
  if(f.shocked>t)flags.push('Shocked')
  if(f.Ignite?.until>t)flags.push('Ignited')
  if(f.exposed>t)flags.push('ColdExposure')
  if(f.cursed>t)flags.push(s.mode==='pack'&&m.modifiers.packAura?'packAura':'curse')
  if(f.marked>t)flags.push('mark')
  if(s.p.frenzy>t)flags.push('frenzy')
  if(s.p.iceBite>t&&m.iceBite?.[e.skill||e.profile||'base'])flags.push('Ice Bite II')
  const result={},seen=new Set()
  for(const flag of flags){
    const changes=flag==='Ice Bite II'?m.iceBite[e.skill||e.profile||'base']:m.modifiers[flag]
    if(!changes)continue
    for(const [key,factor] of Object.entries(changes)){
      // Identical conditional deltas often come from the same 'any ailment' modifier.
      const id=key+'/'+factor
      if(seen.has(id))continue
      seen.add(id)
      // Offline sensitivity check: keep the strongest positive delta per stat.
      if(s.omit?.has('comet_simultaneous_buffs')&&factor>1&&result[key]>1)
        result[key]=Math.max(result[key],factor)
      else result[key]=(result[key]??1)*factor
    }
  }
  return {result,flags}
}
export function mitigate(defence,kind,roll){
  const row=defence.hits[kind]
  if(row.evadeApplicable&&roll()<defence.evade)return {amount:0,why:'Evaded'}
  if(row.blockApplicable&&roll()<defence.block)return {amount:0,why:'Blocked'}
  const deflected=roll()<defence.deflect
  return {amount:row.mitigatedTotal*(deflected?1-defence.effect:1),why:deflected?'Deflected':'Hit'}
}
// Preserve Preview's bypass and additional mitigation for the witnessed attack.
// If the witness exhausted ES, use the actual available pool before redirection.
export function takeHit(b,p,kind,amount){
  const h=b.mechanics.defence.hits[kind]
  if(!amount||!h.mitigatedTotal)return
  const factor=amount/h.mitigatedTotal
  let direct=0,divert=0,shield=amount
  if(h.esAfter>0){
    direct=Math.max(0,b.life-h.lifeAfter)*factor
    divert=Math.max(0,b.combatSim.mana-h.manaAfter)*factor
    shield=Math.max(0,b.es-h.esAfter)*factor
  }
  const spent=Math.min(p.es,shield)
  p.es-=spent
  const overflow=shield-spent
  const mana=Math.min(p.mana,divert+overflow*b.combatSim.manaShield)
  p.mana-=mana
  p.life=Math.max(0,p.life-direct-divert-overflow+mana)
}
function hurt(s,n,source){
  const {p,c}=s
  if(p.dodging>s.t){note(s,'Dodged');return}
  if(s.b.mechanics&&[570,3200].includes(n)){
    const kind=n===570?'bite':'slam'
    const m=s.b.mechanics
    const guard=p.windStacks?{...m.defence,evade:Math.min(.95,m.defence.evade*(1+(s.params['Wind Dancer']?.evade??10)*.01*p.windStacks))}:m.defence
    const {amount,why}=mitigate(guard,kind,()=>random(s,'guard'))
    note(s,why+' · '+kind+' '+n+' → '+round(amount))
    if(!amount)return
    const before=p.es+p.mana+p.life
    takeHit(s.b,p,kind,amount)
    const damageTaken=before-p.es-p.mana-p.life
    if(p.shrouds){
      p.shrouds--
      p.ghostUntil=s.t+4*HZ
      note(s,'Ghost Dance · shroud consumed',{source:'Ghost Dance',popup:'Ghost Dance',tone:'heal'})
    }
    if(p.windStacks){
      const stages=p.windStacks
      p.windStacks=0
      const radius=2*Math.sqrt(1+stages)
      for(const f of s.foes)if(distance(f,p)<radius+f.r&&!f.boss)move(f,toward(p,f),1+.25*stages)
      note(s,'Wind Dancer · Gale Force knockback',{source:'Wind Dancer',popup:'Gale Force',tone:'arcane'})
    }
    const armour=s.costs['Arctic Armour']
    if(p.iceStacks&&source&&p.mana>=(armour?.ManaCost||0)&&kind==='bite'&&!(p.iceReady>s.t)){
      p.iceStacks--;p.mana-=armour?.ManaCost||0;p.iceReady=s.t+ticks(armour?.Cooldown||.25)
      const ice=m.utility?.['Arctic Armour']
      const reactive=m.extraSkills?.['Arctic Armour']
      if(reactive?.average>0){
        note(s,'Ice burst',{kind:'proc',source:'Arctic Armour',popup:'Arctic Armour',tone:'ice',cost:armour?.ManaCost||0})
        strike(s,source,{skill:'Arctic Armour'},reactive,random(s)<reactive.crit)
      }else if(ice?.ColdMax){
        const amount=ice.ColdMin+(ice.ColdMax-ice.ColdMin)*random(s,'proc')
        deal(s,source,amount)
        note(s,'Arctic Armour · '+round(amount)+' base cold',{source:'Arctic Armour',popup:'Arctic Armour',tone:'ice'})
      }
    }
    n=damageTaken
    note(s,'Pools −'+round(n)+' · ES '+round(p.es)+' · life '+round(p.life)+' · mana '+round(p.mana))
  }else p.life=Math.max(0,p.life-absorb(p,n,c.manaShield))
  p.meditating=false;p.last=s.t;s.taken+=n
  event(s,'hurt',p,16,{amount:n})
}
function deal(s,f,dmg){
  if(f.hp<=0)return
  const remaining=absorb(f,dmg,f.manaShield)
  s.damage+=dmg-Math.max(0,remaining-f.hp)
  f.hp-=remaining
  if(f.bomb)f.bomb.damage+=dmg
  if(f.bomb&&(f.hp<=0||f.bomb.damage>=f.bomb.threshold)){
    f.bomb=null
    const bomb=s.b.mechanics.actions.bomb
    event(s,'burst',f,1,{r:bomb.radius,skill:'bomb'})
    if(!s.omit?.has('living_bomb_fire_pickup'))event(s,'remnant',f,8*HZ,{kind:'fire',instant:!!s.params['Living Bomb']?.instant})
    note(s,'Living Bomb detonated · fire remnant',{source:'Living Bomb',popup:'Detonation',tone:'fire',major:true})
  }
  if(f.hp<=0){
    if(s.p.covenant&&distance(s.p,s.p.covenant)<=s.p.covenant.r)
      recoverMana(s,s.c.mana*s.params['Covenant of Beidat'].mana/100)
    const rupture=s.costs.EnemyExplode
    if(rupture&&f.cursed>s.t){
      const success=random(s,'rupture')<rupture.chance
      note(s,rupture.source+(success?' · explosion':' · no explosion'),{kind:success?'proc':'effect',source:'On Kill Monster Explosion',target:f.id,success,chance:rupture.chance,...(success?{popup:rupture.source,tone:'gold',major:true}:{})})
      if(success)event(s,'rupture',f,1,{r:rupture.radius,damage:f.max*rupture.lifeRatio})
    }
    const orb=s.params['Mana Remnants']
    const beetle=s.costs["Kelari's Malediction"]
    if(beetle?.minionDps&&!(s.p.beetleReady>s.t)){
      s.p.beetleReady=s.t+ticks(beetle.Cooldown||1)
      const cap=s.params["Kelari's Malediction"]?.cap??8
      s.p.beetles=Math.min(cap,(s.p.beetles||0)+1)
      note(s,'Corpse beetles ×'+s.p.beetles,{kind:'effect',source:"Kelari's Malediction"})
    }
    s.slain++;event(s,'ash',f,24)
    if(s.b.mechanics?.gems.includes('Mana Remnants')&&afflicted(s,f)&&random(s,'proc')<(orb?.kill??25)/100)event(s,'remnant',f,ticks((orb?.expiry??8000)/1000),{kind:'mana'})
  }
}
function recoverMana(s,amount){
  if(s.p.mana<s.c.mana)s.p.mana=Math.min(s.c.mana,s.p.mana+amount)
}
function afflicted(s,f){
  return f.chilled>s.t||f.shocked>s.t||f.frozen>s.t||f.Ignite?.until>s.t
}
function linked(m,skill,support){
  return m.sources?m.sources.some(g=>g.name===skill&&g.supports.includes(support)):m.gems.includes(support)
}
function strike(s,f,e,row,critical){
  const {t,p}=s,m=s.b.mechanics
  const active=p.unbound>t&&m.unbound?.[e.skill||e.profile||'base']
  if(active)row=active
  const {result:mod,flags}=liveMods(s,f,e)
  if(p.unbound>t)flags.push('Unbound Avatar')
  const parts=rollHit(row,critical,()=>random(s),mod)
  const area=p.covenant
  const covenant=area&&distance(p,area)<=area.r?1+s.params['Covenant of Beidat'].more/100:1
  const form=p.demon?1+p.demon.stacks*s.params['Demon Form'].more/100:1
  for(const key in parts){
    parts[key]*=form*covenant*(e.firstHit?1+(s.params['Eye of Winter']?.first||0)/100:1)
    if(p.unbound>t&&!active&&['Cold','Fire','Lightning'].includes(key))parts[key]*=1+s.params['Unbound Avatar'].more/100
  }
  if(p.purple>t){
    const breach=s.params['Into the Breach']
    const gain=Object.values(parts).reduce((a,b)=>a+b,0)*breach.chaos*(1+breach.effect/100)/100
    parts.Chaos=(parts.Chaos||0)+gain
  }
  const dmg=Object.values(parts).reduce((a,b)=>a+b,0)
  const name=e.echo?'Comet echo':skillName(e.skill)
  const detail=Object.entries(parts).map(([k,v])=>{
    const eff=row.types[k]?.[4]??1,factor=(mod[k]??1)*(critical?(mod.CritMultiplier??1):1)
    return k+' '+round(v/(eff*factor||1))+' × '+eff.toFixed(2)+' × '+factor.toFixed(3)+' = '+round(v)
  }).join(' + ')
  note(s,name+' → #'+(f.id+1)+(critical?' CRIT ':' hit ')+round(dmg)+' · '+detail+(flags.length?' · '+flags.join(', '):''),{kind:'hit',source:name,target:f.id,amount:round(dmg),critical,x:f.x,y:f.y,flags,parts,mod})
  const hadAilment=afflicted(s,f)
  if(critical){
    p.recent=t+4*HZ
    if(f.marked>t){
      if(f.markUses>1){
        f.markUses--
        note(s,'First activation preserved the mark',{kind:'proc',source:'Eternal Mark',target:f.id})
      }
      else f.marked=0
      p.frenzy=t+15*HZ;p.charges=Math.min(3,(p.charges||0)+(f.boss?3:1))
      if(linked(m,"Sniper's Mark",'Charged Mark')){
        event(s,'shockGround',f,6*HZ,{r:2.3})
        note(s,'Shocked ground · 6s',{source:'Charged Mark',popup:'Charged Mark',tone:'gold'})
      }
      note(s,(f.marked?'Mark activated':'Mark consumed')+' · '+p.charges+' frenzy',{source:"Sniper's Mark",popup:'Frenzy ×'+p.charges,tone:'heal'})
    }
    if(hadAilment&&m.gems.includes('Mana Remnants')&&!(p.orbReady>t)){
      const orb=s.params['Mana Remnants']
      p.orbReady=t+ticks((orb?.period??2000)/1000);event(s,'remnant',f,ticks((orb?.expiry??8000)/1000),{kind:'mana'})
    }
    if((!e.skill||['eye','bomb'].includes(e.skill))&&m.actions.stormCold&&!(p.stormReady>t)){
      const top=['Cold','Lightning','Fire'].sort((a,b)=>(parts[b]||0)-(parts[a]||0))[0]
      const skill='storm'+top,storm=m.actions[skill]
      if(parts[top]&&storm&&p.mana>=storm.cost){
        p.mana-=storm.cost;p.stormReady=t+ticks(m.stormCooldown)
        event(s,'storm',f,ticks(storm.duration),{skill,r:storm.radius,period:ticks(m.stormPeriod)})
        note(s,'Triggered '+top+' storm · '+storm.cost+' mana',{source:'Elemental Storm',popup:top+' storm',major:true,tone:'gold',key:'storm',cost:storm.cost})
      }
    }
  }
  if(e.skill==='bomb'&&parts.Chaos>0&&row.threshold&&linked(m,'Living Bomb','Withering Touch')){
    if(random(s,'proc')<1.75*parts.Chaos/row.threshold){
      f.wither=[...(f.wither||[]),t+4*HZ].slice(-10)
      note(s,'Wither ×'+f.wither.length,{source:'Withering Touch',popup:'Withered',tone:'arcane'})
    }
  }
  const proc=key=>row[key]&&random(s,'proc')<row[key][critical?1:0]
  const fury=()=>{
    const rule=s.params['Unbound Avatar']
    if(rule&&!(p.unbound>t)&&!(p.fury>=rule.cap)){
      p.fury=(p.fury||0)+1
      note(s,'Fury '+p.fury+'/'+rule.cap,{kind:'effect',source:'Unbound Avatar',count:p.fury})
    }
  }
  for(const [effect,key] of [['Chill','chilled'],['Shock','shocked']])if(proc(effect)){
    if(!(f[key]>t))note(s,effect+' · #'+(f.id+1),{kind:'effect',target:f.id,source:name})
    f[key]=t+ticks(row[effect][2]);fury()
    if(effect==='Shock')siphon(s,f,'lightning')
  }
  for(const key of ['freeze','stun']){
    const ice=key==='freeze',end=ice?'frozen':'stunned',pool=ice?'buildup':'stunBuildup'
    if(!row[key]||f[end]>t||(!ice&&!f.boss))continue
    if(f.boss&&f[key+'Start']&&s.omit?.has('comet_repeat_immobilisation'))continue
    // Scale Preview's mean by the roll of eligible damage types only.
    let actual=0,mean=0
    for(const type of row[key+'Sources']||[]){
      const [lo,hi,clo,chi]=row.types[type]
      actual+=parts[type]/(mod[type]||1)
      mean+=((lo+hi)*(1-row.crit)+(clo+chi)*row.crit)/2
    }
    const ratio=mean?actual/mean:dmg/Math.max(1,row.average)
    const stat=ice?'FreezeBuildupAvg':'HeavyStunBuildupAvg'
    f[pool]=(f[pool]||0)+row[key]*(mod[stat]??1)*ratio
    if(f.boss)note(s,(ice?'Freeze':'Heavy stun')+' buildup · '+Math.min(100,f[pool]).toFixed(1)+'%',{kind:'control',source:name,target:f.id})
    if(f[pool]>=100){
      if(ice){fury();siphon(s,f,'cold')}
      f[pool]=0
      f[key+'Start']=t
      f[end]=t+ticks(ice?4*row.freezeMod:3)
      f.wind=0
      s.effects=s.effects.filter(q=>q.type!=='threat'||q.id!==f.id)
      const source={eye:'Eye of Winter',bomb:'Living Bomb'}[e.skill]||e.skill||'Comet'
      if(ice&&linked(m,source,'Cold Exposure')){
        f.exposed=t+8*HZ
        note(s,'Cold Exposure · 8s',{source:'Cold Exposure',trigger:source,popup:'Cold Exposure',tone:'ice'})
      }
      if(ice&&linked(m,source,'Ice Bite II')){
        p.iceBite=t+(f.boss?9:6)*HZ
        note(s,'Ice Bite II · gain as cold',{source:'Ice Bite II',trigger:source,popup:'Ice Bite II',tone:'ice'})
      }
      note(s,(ice?'Freeze':'Heavy stun')+' · #'+(f.id+1),{source:name,popup:ice?'Freeze':'Heavy stun',tone:'ice'})
    }
  }
  for(const key of ['Ignite','Poison']){
    if(!proc(key))continue
    const dps=row[key][3]*(mod[key+'DPS']||1)
    if(dps>0){
      if(key==='Ignite')fury()
      const dots=f.dots??=[]
      if(!dots.some(d=>d.key===key&&d.until>t))note(s,key+' · #'+(f.id+1),{kind:'effect',target:f.id,source:name})
      dots.push({key,dps,until:t+ticks(row[key][2])})
      f[key]=dots.at(-1)
      if(key==='Ignite')siphon(s,f,'fire')
    }
  }
  deal(s,f,dmg)
  if(f.visage?.end>t&&e.type==='fall'&&distance(f.visage,e)<=e.r+f.r)deal(s,f,dmg*f.visage.share)
}
function updateTimers(s){
  const {t,p}=s,m=s.b.mechanics
  if(!m)return
  const gems=m.gems||[]
  if(p.covenant){
    const drain=(s.costs['Covenant of Beidat']?.ManaPercentPerSecondCost||0)*s.c.mana/100/HZ
    if(p.covenant.end<=t||p.mana<drain)p.covenant=null
    else p.mana-=drain
  }
  const breach=s.params['Into the Breach']
  if(breach&&t%ticks(breach.period/1000)===0){
    const a=t*2.39996
    const pos=offset(p,{x:Math.cos(a),y:Math.sin(a)},3.5)
    if(Math.hypot(pos.x,pos.y)<edge)event(s,'remnant',pos,ticks(breach.expiry/1000),{kind:['life','breachMana','chaos'][Math.floor(random(s,'proc')*3)]})
  }
  if(p.demon&&p.life>0){
    const rule=s.params['Demon Form']
    p.demon.stacks=Math.min(10,Math.floor((t-p.demon.start)/HZ))
    p.life=Math.max(1,p.life-p.demon.stacks*rule.loss/(60*HZ))
    if(p.life<=1){p.demon=null;p.cooldowns['Demon Form']=t+ticks(s.costs['Demon Form']?.Cooldown??rule.cooldown)}
  }
  // Use the actual level and quality stat set. Legacy snapshots have no parameters.
  for(const [name,key,period,cap] of [['Wind Dancer','windStacks',1.12,3],['Ghost Dance','shrouds',10.1,3],['Arctic Armour','iceStacks',.725,5]]){
    const rule=s.params[name]
    if(!gems.includes(name)||s.costs[name]?.disabled)continue
    const timer=key+'Timer'
    p[timer]=(p[timer]||0)+1
    if(p[timer]>=ticks(rule?.period?rule.period/1000:period)){
      const old=p[key]||0
      p[key]=Math.min(rule?.cap??cap,(p[key]||0)+1)
      if(old!==p[key])note(s,'Stages ×'+p[key],{kind:'effect',source:name,count:p[key]})
      p[timer]=0
    }
  }
  if(gems.includes("Alchemist's Boon")&&t%ticks(600/(s.params["Alchemist's Boon"]?.charges||40))===0)
  {
    const before=p.flasks.join('/')
    p.flasks=p.flasks.map(n=>Math.min(2,n+1))
    note(s,'Flask uses '+before+' → '+p.flasks.join('/'),{kind:'proc',source:"Alchemist's Boon"})
  }
  if(gems.includes('Blasphemy')&&gems.includes('Elemental Weakness'))
    for(const f of s.foes)if(distance(f,p)<=(s.params.Blasphemy?.radius||40)/10){
      if(!(f.cursed>t))note(s,'Elemental Weakness · #'+(f.id+1),{kind:'effect',source:'Blasphemy',target:f.id})
      f.cursed=Math.max(f.cursed||0,t+2)
    }
  if(m.conflux&&!(p.change>t)){
    p.element=['Fire','Cold','Lightning'][Math.floor(random(s,'proc')*3)]
    p.change=t+ticks(m.conflux)
    note(s,'Conflux · '+p.element,{source:'Elemental Conflux',popup:p.element+' Conflux',tone:'arcane'})
  }
  if(p.frenzy<=t)p.charges=0
  for(const f of s.foes){
    if(f.bomb?.until<=t)f.bomb=null
    if(f.wither)f.wither=f.wither.filter(end=>end>t)
    if(!f.dots?.length)continue
    f.dots=f.dots.filter(x=>x.until>=t)
    for(const key of ['Ignite','Poison']){
      const dps=Math.max(0,...f.dots.filter(x=>x.key===key).map(x=>x.dps))
      if(dps){
        deal(s,f,dps*(1+.05*(f.wither?.length||0))/HZ)
        if(t%HZ===0)note(s,key+' · #'+(f.id+1)+' · '+round(dps)+'/s')
      }
    }
  }
  for(const e of s.effects){
    if(e.type==='shockGround')for(const f of s.foes)if(distance(f,e)<=e.r+f.r)f.shocked=Math.max(f.shocked||0,t+2)
    if(e.type==='remnant'&&(e.instant||distance(p,e)<1.8*(1+(['fire','cold','lightning'].includes(e.kind)?(s.params['Siphon Elements']?.range||0)/100:0)))){
      if(breach&&['life','breachMana','chaos'].includes(e.kind)){
        const scale=1+breach.effect/100
        if(e.kind==='life')p.life=Math.min(s.b.life,p.life+s.b.life*breach.life*scale/100)
        if(e.kind==='breachMana')recoverMana(s,s.c.mana*breach.mana*scale/100)
        if(e.kind==='chaos')p.purple=t+5*HZ
      }else if(e.kind==='fire')p.infusion=true
      else if(e.kind==='cold'||e.kind==='lightning')p[e.kind+'Infusion']=true
      else p.mana=Math.min(2*s.c.mana,p.mana+(s.params['Mana Remnants']?.mana??281))
      note(s,'Picked up '+e.kind+' remnant',{kind:'proc',source:['cold','lightning'].includes(e.kind)?'Siphon Elements':e.kind==='fire'?'Fire Infusion':e.kind==='mana'?'Mana Remnants':'Into the Breach',popup:({cold:'Cold Infusion',lightning:'Lightning Infusion',mana:'Mana remnant',fire:'Fire Infusion',breachMana:'Mana flame',life:'Life flame',chaos:'Purple flame'})[e.kind],tone:e.kind==='fire'?'fire':'ice'});e.end=t
    }
    if(e.type==='storm'&&(t-e.start)%e.period===0)
      pulse(s,e,m.actions[e.skill])
  }
  s.foes=s.foes.filter(f=>f.hp>0)
}
function pulse(s,e,row){
  const crit=random(s)<row.crit
  for(const f of s.foes)if(f.hp>0&&distance(f,e)<=f.r+e.r)strike(s,f,e,row,crit)
}
function resolve(s,e){
  const {b,p,c,t}=s,m=b.mechanics
  if(e.type==='threat'){
    const source=s.foes.find(f=>f.id===e.id)
    if(!source||source.frozen>t||source.stunned>t||source.stopped>t)return
    if(distance(e,p)<=e.r)hurt(s,e.power,source)
    event(s,'fire',e,22,{r:e.r})
  }
  if(e.type==='windup'){
    if(e.cancelled)return
    const source=skillName(e.skill)
    note(s,source+' released',{source,kind:'release',started:e.start})
    if(e.grant)return releaseGrant(s,e)
    if(e.skill==='Convalescence')return protectRecharge(s)
    if(e.skill){
      const action=m.actions[e.skill]
      if(e.skill==='curse')event(s,'curse',e,ticks(m.curseDelay),{r:action.radius})
      if(e.skill==='eye'){
        const first=new Set()
        const dir=toward(p,e)
        for(let i=1;i<=(s.params['Eye of Winter']?.shards??20);i++){
          const center=offset(p,dir,i*.5)
          const angle=i*2.4
          event(s,'shard',center,i*2,{skill:'eye',first,dx:Math.cos(angle),dy:Math.sin(angle)})
        }
      }
      if(e.skill==='bomb'||e.skill==='mark'){
        const f=s.foes.find(x=>x.id===e.id)
        if(f&&e.skill==='bomb'){
          const rule=s.params['Living Bomb']
          const active=s.foes.filter(x=>x.bomb&&x!==f).sort((a,b)=>a.bomb.until-b.bomb.until)
          if(active.length>=(rule?.limit??1))active[0].bomb=null
          const threshold=action.threshold&&rule?.threshold?action.threshold*rule.threshold/100:f.max*.2
          note(s,'Seed planted · #'+(f.id+1),{kind:'effect',source:'Living Bomb',target:f.id})
          f.bomb={damage:0,threshold,until:t+ticks(action.duration)}
        }
        if(f&&e.skill==='mark'){
          const limit=s.params["Sniper's Mark"]?.limit??1
          const active=s.foes.filter(x=>x!==f&&x.marked>t).sort((a,b)=>a.marked-b.marked)
          if(active.length>=limit)active[0].marked=0
          f.marked=t+ticks(action.duration)
          note(s,'Mark applied · #'+(f.id+1),{kind:'effect',source:"Sniper's Mark",target:f.id})
          f.markUses=linked(m,"Sniper's Mark",'Eternal Mark')?2:1
        }
      }
    }else{
      event(s,'fall',e,ticks(s.g.fallDelayS),{r:e.r,flags:e.flags,profile:e.profile})
      if(random(s,'proc')<m.echo){
        event(s,'echo',e,18,{r:e.r,flags:e.flags,profile:e.profile})
        note(s,'Echo · free repeat',{source:'Comet',popup:'Echo',tone:'gold',major:true})
      }
    }
  }
  if(e.type==='echo')event(s,'fall',e,ticks(s.g.fallDelayS),{r:e.r,flags:e.flags,profile:e.profile,echo:true})
  if(e.type==='curse'&&!e.ground){
    for(const f of s.foes)if(distance(f,e)<=f.r+e.r)f.cursed=t+ticks(m.actions.curse.duration)
    note(s,'Elemental Weakness activated',{source:'Elemental Weakness',kind:'effect'})
  }
  if(e.type==='shard'){
    const hit=s.foes.find(f=>{
      const dx=f.x-e.x,dy=f.y-e.y,along=dx*e.dx+dy*e.dy
      return along>=0&&along<=4&&Math.abs(dx*e.dy-dy*e.dx)<=f.r+.17
    })
    if(hit){
      e.firstHit=!e.first.has(hit.id)
      e.first.add(hit.id)
      strike(s,hit,e,m.actions.eye,random(s)<m.actions.eye.crit)
    }
  }
  if(e.type==='rupture'){
    // Queue chained explosions on the following tick to avoid recursive deaths.
    event(s,'fire',e,22,{r:e.r})
    for(const f of s.foes)if(f.hp>0&&distance(e,f)<=e.r+f.r){
      note(s,'Explosion → #'+(f.id+1)+' · '+round(e.damage),{kind:'hit',source:'On Kill Monster Explosion',target:f.id,x:f.x,y:f.y,amount:round(e.damage),estimated:true})
      deal(s,f,e.damage)
    }
  }
  if(e.type==='burst'){pulse(s,e,m.actions.bomb);event(s,'fire',e,22,{r:e.r})}
  if(e.type!=='fall')return
  const row=m?.[e.profile||'base']
  let count=0,gap=Infinity
  const critRoll=random(s)
  for(const f of s.foes){
    if(f.hp<=0)continue
    const separation=distance(f,e)-f.r-e.r
    gap=Math.min(gap,separation)
    if(separation>0)continue
    count++;f.flash=t+9
    if(row){
      const crit=critRoll<row.crit*(liveMods(s,f,e).result.CritChance??1)
      strike(s,f,e,row,crit)
    }
  }
  if(count){
    p.life=Math.min(b.life,p.life+c.lifeLeech/b.speed)
    recoverMana(s,c.manaLeech/b.speed)
  }else note(s,'Miss · '+(isFinite(gap)?gap.toFixed(2)+' m outside impact':'no target'))
  s.hits+=Number(count>0&&!e.echo)
  s.lastHit={count,gap,t}
  event(s,'ice',e,40,{r:e.r,count})
}
// Ascendancy actions use the measured mana cost and cooldown. Cast speed on
// cooldown-limited rows is a use rate, so it cannot supply the windup.
export const grantedActions=['Command','Beetle Command','Time Freeze','Time Snap','Meditate','Demon Form','Unbound Avatar','Covenant of Beidat','Moment of Vulnerability']
function castNote(s,skill,cost,time){
  const source=skillName(skill)
  note(s,source+' · '+cost+' mana · '+(time/HZ).toFixed(2)+' s cast',{kind:'cast',key:skill||'cast',source,cost,popup:source,tone:'skill',duration:time})
}
function useGrant(s,name,aim){
  const {t,p,params}=s,rule=params[name],row=s.b.mechanics.extraSkills?.[name]
  if(name==='Demon Form'&&!p.demon&&p.life<2)return false
  if(!row||!rule||p.cooldowns[name]>t||p.mana<row.cost)return false
  if(rule.owner&&(!s.foes.length||name==='Beetle Command'&&!p.beetles))return false
  if(name==='Unbound Avatar'&&(p.unbound>t||(p.fury||0)<rule.cap))return false
  if(name==='Meditate'&&(p.meditating||!s.b.es||p.es>=2*s.b.es))return false
  // CastRate is the animation rate before Preview limits Speed by cooldown.
  // Meditate begins a channel, Unbound Avatar is instant.
  const base={'Time Freeze':.7,'Time Snap':.6,'Covenant of Beidat':.6,'Moment of Vulnerability':.65,'Demon Form':1}
  const rate=s.costs[name]?.CastRate
  const time=rule.owner?ticks(1/row.rate):base[name]?ticks(rate>0?1/rate:base[name]):1
  p.mana-=row.cost
  p.ready=t+time
  p.meditating=false
  castNote(s,name,row.cost,time)
  event(s,'windup',aim,time,{skill:name,grant:true,r:row.radius||rule.radius/10||0})
  return true
}
function releaseGrant(s,e){
  const {p,t,params}=s,name=e.skill,rule=params[name],row=s.b.mechanics.extraSkills[name]
  const duration=ticks(s.costs[name]?.Duration||row.duration||rule.duration||0)
  const cooldown=s.costs[name]?.Cooldown??rule.cooldown??0
  if(cooldown>0)p.cooldowns[name]=t+ticks(cooldown)
  if(rule.owner){
    // Preview supplies minion DPS, not individual command hits. One second of
    // measured damage per commanded minion is a labelled approximation.
    const target=s.foes.filter(f=>f.hp>0).sort((a,b)=>distance(a,e)-distance(b,e))[0]
    if(!target)return
    const count=name==='Beetle Command'?p.beetles:1
    if(name==='Beetle Command')p.beetles=0
    const damage=count*(s.costs[rule.owner]?.minionDps||0)
    deal(s,target,damage)
    note(s,'Commanded ×'+count+' · estimated '+round(damage),{source:rule.owner,kind:'proc',amount:damage,target:target.id,estimated:true})
    return
  }
  if(name==='Time Freeze'){
    for(const f of s.foes){
      if(distance(f,p)>e.r+f.r)continue
      f.stops=(f.stops||[]).filter(at=>t-at<ticks(rule.resist/1000))
      f.stopped=t+Math.max(1,Math.round(duration/2**f.stops.length))
      f.stops.push(t)
      f.wind=0
      s.effects=s.effects.filter(q=>q.type!=='threat'||q.id!==f.id)
    }
    event(s,'ice',p,24,{r:e.r,count:s.foes.length})
  }
  if(name==='Time Snap'){
    for(const k of Object.keys(p.cooldowns))if(k!==name)p.cooldowns[k]=t
    p.roll=p.stormReady=p.convalReady=t
    p.aiReady={}
  }
  if(name==='Demon Form'){
    if(p.demon){p.demon=null}
    else{p.demon={start:t,stacks:0};p.cooldowns[name]=t}
  }
  if(name==='Meditate')p.meditating=true
  if(name==='Unbound Avatar'){p.fury=0;p.unbound=t+duration}
  if(name==='Covenant of Beidat'){
    p.covenant={x:e.x,y:e.y,r:e.r,end:t+duration}
    event(s,'curse',e,duration,{r:e.r,ground:true})
  }
  if(name==='Moment of Vulnerability'){
    pulse(s,{...e,x:p.x,y:p.y},row)
    for(const f of s.foes){
      const buildup=Math.max(f.buildup||0,f.stunBuildup||0)
      if(distance(f,p)>e.r+f.r||buildup<(f.boss?90:40)||f.ripReady>t)continue
      f.ripReady=t+ticks(rule.immunity/1000)
      f.visage={x:f.x,y:f.y,end:t+ticks(f.buildup>=90?4:3),share:rule.share/100}
      note(s,'Visage · #'+(f.id+1),{source:name,popup:'Visage',tone:'arcane',major:true})
    }
  }
}
function grantPilot(s){
  const {p,t,b,foes,params}=s
  const can=(name,reserve=b.mechanics.base.cost)=>params[name]&&b.mechanics.extraSkills?.[name]&&!(p.cooldowns[name]>t)&&p.mana>=b.mechanics.extraSkills[name].cost+reserve
  if(can('Beetle Command',0)&&p.beetles)return 'Beetle Command'
  if(can('Command')&&!(p.aiReady?.Command>t))return 'Command'
  if(can('Unbound Avatar',0)&&!(p.unbound>t)&&p.fury>=params['Unbound Avatar'].cap)return 'Unbound Avatar'
  if(can('Demon Form')&&p.life>=2&&!p.demon&&p.life>b.life*.85)return 'Demon Form'
  const inNova=(f,name)=>distance(f,p)<=f.r+(b.mechanics.extraSkills[name].radius||params[name].radius/10)
  if(can('Time Freeze')&&!foes.some(f=>f.stopped>t)&&foes.some(f=>inNova(f,'Time Freeze')))return 'Time Freeze'
  if(can('Time Snap')&&p.cooldowns['Time Freeze']>t+10*HZ&&!foes.some(f=>f.stopped>t))return 'Time Snap'
  if(can('Moment of Vulnerability')&&foes.some(f=>!(f.ripReady>t)&&inNova(f,'Moment of Vulnerability')&&Math.max(f.buildup||0,f.stunBuildup||0)>=(f.boss?90:40)))return 'Moment of Vulnerability'
  if(can('Meditate',0)&&p.es<b.es*.3&&p.last<t-HZ)return 'Meditate'
  if(can('Covenant of Beidat')&&p.mana>s.c.mana*.8)return 'Covenant of Beidat'
}
function castSkill(s,aim,skill,v){
  if(grantedActions.includes(skill))return useGrant(s,skill,aim)
  const {p,t,b,g}=s,m=b.mechanics
  // Trigger stat sets are not player actions.
  if(skill&&!['curse','eye','bomb','mark'].includes(skill))return false
  const infused=p.infusion&&!skill
  const profile=s.mode==='boss'?(infused?'infused':'base'):(infused?'packInfused':'pack')
  const row=skill?m.actions[skill]:m[profile]
  if(!row||p.mana<row.cost||p.cooldowns[skill]>t)return false
  const target=lock(p,aim,g)
  const foe=s.foes.slice().sort((a,b)=>distance(a,target)-distance(b,target))[0]
  if((skill==='bomb'||skill==='mark')&&(!foe||distance(foe,p)>g.rangeM+foe.r))return false
  const flags=[]
  if(p.mana>.9*s.c.mana&&m.modifiers.zenith)flags.push('zenith')
  if(p.element)flags.push(p.element)
  if(p.recent>t)flags.push('recent')
  if(v.x||v.y)flags.push('moving')
  if(infused){note(s,'Fire Infusion consumed',{source:'Comet',popup:'Fire Infusion consumed',tone:'fire',major:true});p.infusion=false;p.infusedUntil=t+4*HZ}
  if(p.infusedUntil>t)flags.push('infusionRecent')
  const speed=row.rate*(p.demon?1+s.params['Demon Form'].speed/100:1)*(skill?1:flags.reduce((x,k)=>x*(m.modifiers[k]?.Speed??1),1))
  // Carry fractional ticks through consecutive casts to avoid rate drift.
  const exact=skill==='mark'?HZ/(s.costs["Sniper's Mark"]?.CastRate||2):HZ/Math.max(.05,speed)
  const duration=exact+(t===p.ready?p.remainder||0:0)
  const time=Math.max(1,round(duration))
  p.remainder=duration-time
  p.mana-=row.cost;p.ready=t+time
  if(!skill)s.casts++
  else {
    const cooldown=s.costs[skillName(skill)]?.Cooldown??(skill==='mark'?6:0)
    if(cooldown>0)p.cooldowns[skill]=t+ticks(cooldown)
  }
  if(!skill&&triggersJump(p,target,g)){
    const dir=distance(p,target)>.01?toward(target,p):{x:-p.face,y:0}
    const duration=Math.min(24,time)
    if(s.omit?.has('comet_close_cast_control'))p.flipUntil=t+time
    p.lock=t+duration;p.motion={dir,speed:jumpTravelM/duration,kind:'flip',start:t}
  }
  event(s,'windup',target,time,{skill,profile,r:row.radius,flags,id:foe?.id})
  castNote(s,skill,row.cost,time)
  return true
}
export function controlFill(f,t,ice){
  const end=ice?f.frozen:f.stunned
  if(end>t)return (end-t)/(end-(ice?f.freezeStart:f.stunStart))
  return ((ice?f.buildup:f.stunBuildup)||0)/100
}
function chase(s,f){
  const {p,t}=s,d=distance(f,p)
  if(t<f.wind||f.frozen>t||f.stunned>t||f.stopped>t)return
  if(d<(f.boss?7:1.55)&&t>=f.ready){
    f.wind=t+(f.boss?57:29);f.ready=f.wind+(f.boss?70:61)
    event(s,'threat',p,f.wind-t,{id:f.id,r:f.boss?3.55:1.32,power:f.boss?3200:570})
  }else if(d>1){
    const v=toward(f,p)
    for(const other of s.foes)if(other!==f&&distance(f,other)<1.02){
      const repel=toward(other,f);v.x+=.78*repel.x;v.y+=.78*repel.y
    }
    move(f,unit(v.x,v.y),f.speed/HZ*(f.chilled>t?1-s.b.mechanics.chill/100:1))
  }
}

// Score predicted clusters, then choose a safe escape direction using visible markers.
export function pilot(s,style='balanced'){
  const {p,g,t,foes}=s
  if(!foes.length)return {move:unit(-p.x,-p.y),reason:'Regrouping'}
  const horizon=g.fallDelayS+(s.b.mechanics?1/s.b.speed:0)
  const future=foes.map(f=>offset(f,toward(f,p),t<f.frozen||t<f.stunned||t<f.stopped?0:
    Math.min(f.speed*Math.max(0,horizon-Math.max(0,(f.wind||0)-t)/HZ),Math.max(0,distance(f,p)-1))))
  let score=-Infinity,aim,cast
  for(const a of future){
    const target=lock(p,a,g)
    const n=future.filter((f,i)=>distance(f,target)<=g.radiusM+foes[i].r*.7).length
    const value=n*10-distance(a,p)
    if(value>score){score=value;aim=a;cast=n>0}
  }
  const danger=s.effects.filter(e=>e.type==='threat'&&distance(p,e)<e.r+.3)
  const urgent=danger.some(e=>e.end-t<17)
  const spacing={cautious:5,balanced:3.7,aggressive:2}[style]
  let best=-Infinity,dir
  for(let i=0;i<16;i++){
    const d={x:Math.cos(i*Math.PI/8),y:Math.sin(i*Math.PI/8)}
    const q=offset(p,d,2)
    const clearance=Math.min(...foes.map(f=>distance(f,q)))
    const escape=danger.reduce((n,e)=>n+Math.min(e.r+.2,distance(q,e)),0)
    const value=escape*6-Math.abs(clearance-spacing)-Math.max(0,Math.hypot(q.x,q.y)-7)*2
    if(value>best){best=value;dir=d}
  }
  const roll=urgent&&p.mana>=(s.costs.Blink?.ManaCost||0)&&t>=p.roll&&t>=p.lock&&(s.mode==='boss'||p.ready<=t)
  const actions=s.b.mechanics?.actions
  let skill
  // Inputs are committed on the next tick. Waiting for t >= ready lets a
  // held Comet starve every setup skill at the cast boundary.
  if(actions&&t+1>=p.ready&&!roll&&distance(aim,p)<g.rangeM+1){
    const target=foes.find(f=>distance(f,aim)<4)
    if(target&&(s.mode==='boss'||s.costs.EnemyExplode)){
      for(const k of ['curse','mark','bomb','eye']){
        if(s.mode==='pack'&&k!=='curse')continue
        if(!actions[k]||p.cooldowns[k]>t||p.aiReady?.[k]>t||p.mana<actions[k].cost+s.b.mechanics.base.cost)continue
        if((k==='bomb'||k==='mark')&&distance(target,p)>g.rangeM+target.r)continue
        if(k==='curse'&&(target.cursed>t||s.effects.some(e=>e.type==='curse')))continue
        if(k==='bomb'&&target.bomb||k==='mark'&&target.marked>t)continue
        if(k==='eye'&&style!=='aggressive')continue
        // Save the setup cost if a visible strike would force an immediate roll.
        const rate=s.costs[skillName(k)]?.CastRate||actions[k].rate
        if(rate&&danger.some(e=>e.end-t<=ticks(1/rate)+16&&p.roll<=e.end))continue
        skill=k;break
      }
    }
  }
  const grant=t+1>=p.ready&&!roll&&!p.meditating&&grantPilot(s)
  if(grant){skill=grant;if(grant==='Covenant of Beidat')aim={x:p.x,y:p.y}}
  if((p.meditating||s.effects.some(e=>e.type==='windup'&&e.skill==='Meditate'))&&p.es<s.b.es&&!danger.length)return {reason:'Meditating'}
  const drop=s.effects.find(e=>e.type==='remnant'&&!['cold','lightning'].includes(e.kind)&&distance(p,e)<4)
  if(drop&&!danger.length)dir=toward(p,drop)
  if(!danger.length&&p.ready>t&&foes.every(f=>distance(f,p)>2.5))dir={x:0,y:0}
  // Hold approaching enemies over the pending strike rather than kiting
  // them out of the locked area during the wind-up.
  const pending=s.effects.find(e=>e.type==='fall'||(e.type==='windup'&&!e.skill))
  if(pending&&!danger.length&&s.mode==='pack'){
    const d=distance(p,pending)
    dir=d>1.45?toward(p,pending):{x:0,y:0}
  }
  if(!pending&&!danger.length&&s.mode==='pack'&&p.mana<s.b.mechanics?.base.cost){
    const nearest=foes.reduce((a,b)=>distance(a,p)<distance(b,p)?a:b)
    dir=distance(p,nearest)<2.4?toward(nearest,p):{x:0,y:0}
  }
  return {move:dir,aim,skill,recover:p.es<s.b.es*.55,cast:cast&&!roll,roll,life:p.life<s.b.life*.5,mana:p.mana<s.c.mana*.31,
    reason:roll?'Dodging the strike':danger.length?'Leaving the warning zone':cast?(s.mode==='boss'?'Targeting the guardian':'Leading the pack'):'Closing distance'}
}
function protectRecharge(s){
  const {p,t,c}=s,info=s.b.mechanics.utility?.Convalescence
  p.protect=t+ticks(s.costs.Convalescence?.Duration||info?.duration||4)
  p.convalReady=p.protect+ticks(s.costs.Convalescence?.Cooldown||info?.cooldown||30)
  p.last=t-ticks(c.esDelay)
  note(s,'Convalescence · protected recharge',{source:'Convalescence',popup:'Convalescence',key:'recover',tone:'heal'})
}
// Record actual ready ticks, including shortening, resets and immediate reuse.
// This state travels with a replay checkpoint and never feeds the pilot.
function inspectTimers(s){
  const {p,t}=s
  const prior=s.deadlines??={}
  const check=(key,end,source)=>{
    const old=prior[key]
    if(!old&&!(end>t))return
    function emit(phase,until){
      const remaining=Math.max(0,until-t)
      note(s,'Cooldown '+phase+(remaining?' · '+(remaining/HZ).toFixed(2)+'s':''),{kind:'cooldown',phase,source,key,end:until,previous:old})
    }
    if(old&&old<=t)emit('ready',old)
    if(end>t){
      if(end!==old)emit(old>t?'adjust':'start',end)
      prior[key]=end
    }else{
      if(old>t)emit('reset',t)
      delete prior[key]
    }
  }
  check('roll',p.roll,s.b.mechanics?.gems?.includes('Blink')?'Blink':'Dodge Roll')
  check('ice',p.iceReady,'Arctic Armour')
  check('orb',p.orbReady,'Mana Remnants')
  check('storm',p.stormReady,'Elemental Storm')
  check('beetle',p.beetleReady,"Kelari's Malediction")
  check('recover',p.convalReady,'Convalescence')
  for(const k in p.cooldowns)check(k,p.cooldowns[k],skillName(k))
}
function siphon(s,f,kind){
  const rule=s.params['Siphon Elements']
  const chance=rule?.[kind]??(kind==='fire'?5:0)
  if(!chance||!s.b.mechanics.gems.includes('Siphon Elements'))return
  if(random(s,kind==='fire'?'proc':'siphon')<chance/100){
    event(s,'remnant',f,8*HZ,{kind})
    note(s,kind+' remnant spawned',{source:'Siphon Elements',kind:'proc',target:f.id,element:kind})
  }
}
// Knight's tree grants are persistent. Neither the banner's repeat interval
// nor the hidden attack's use rate makes Whirlwind a self-cast action.
function inspectKnight(s){
  const {b,p,costs}=s,m=b.mechanics
  if(m.gems?.includes('Maraketh Standard')){
    const source='Maraketh Standard',interval=costs[source]?.Cooldown
    note(s,'Requires a placed Banner · no Banner placed',{kind:'eligibility',source,interval,eligible:false})
    note(s,'No trigger from Maraketh Standard',{kind:'eligibility',source:'Whirlwind',eligible:false})
  }
  if(m.gems?.includes('Summon Squire')){
    // Preview SquireCompanionPlayer: mercenary_companion_level_equals_player_level_minus_1.
    const source='Summon Squire',level=b.audit?.level>1?b.audit.level-1:null
    p.squire={level}
    note(s,'Persistent companion'+(level?' · level '+level:'')+' · companion attacks unmodelled',
      {kind:'effect',source,level,damageModelled:false})
  }
}
export function step(s,input={}){
  if(s.result)return
  const {b,g,c,p}=s,t=++s.t
  s.events=[]
  if(t===1){
    inspectKnight(s)
    for(const [source,row] of Object.entries(s.costs))if(row.disabled)
      note(s,row.disabled,{kind:'eligibility',source,eligible:false})
    if(b.life<2&&s.params['Demon Form'])
      note(s,'Requires at least 2 Life',{kind:'eligibility',source:'Demon Form',eligible:false})
    const gems=b.mechanics.gems||[]
    for(const [source,message] of [
      ['Archmage','Mana cost and lightning gain included in Preview'],
      ['Spellslinger','No socketed payload in the audited setup'],
      ['Abyssal Apparition','No power charge supplied by this rotation'],
      ['Elemental Surge','Requires a projectile attack']
    ])if(gems.includes(source))note(s,message,{source,kind:'eligibility',eligible:source==='Archmage'})
  }
  if(t>=s.next&&s.wave<(s.mode==='boss'?1:3))spawn(s)
  const {move:v={x:0,y:0},aim}=input
  if(input.freeMove!=null)s.freeMove=input.freeMove
  p.moving=!!(v.x||v.y||t<p.lock)
  updateTimers(s)
  s.reason=input.reason||'Manual control'
  recoverMana(s,b.manaRegen/HZ)
  p.life=Math.min(b.life,p.life+b.lifeRegen/HZ)
  const m=b.mechanics
  // Publish cooldowns before accepting another input at the exact release tick.
  const release=s.effects.find(e=>e.type==='windup'&&e.end<=t&&(e.grant||e.skill==='Convalescence'))
  if(release){
    s.effects=s.effects.filter(e=>e!==release)
    resolve(s,release)
  }
  const recovery=s.costs.Convalescence,cost=recovery?.ManaCost||0
  if(input.recover&&p.mana>=cost&&m.gems?.includes('Convalescence')&&p.es<b.es&&!(p.protect>t||p.convalReady>t)){
    if(recovery?.CastRate>0){
      if(t>=p.ready&&t>=p.lock&&!input.roll){
        const time=ticks(1/recovery.CastRate)
        p.mana-=cost;p.ready=t+time
        event(s,'windup',p,time,{skill:'Convalescence',r:0})
        note(s,'Convalescence · '+cost+' mana',{source:'Convalescence',kind:'cast',key:'recover',cost,duration:time})
      }
    }else{
      p.mana-=cost
      protectRecharge(s)
    }
  }
  const regen=p.ghostUntil>t?(s.params['Ghost Dance']?.regen??120)*m.engine.evasion/6000:0
  if(input.cast||input.roll||(input.skill&&input.skill!=='Meditate')||p.moving)p.meditating=false
  const charging=p.es<b.es&&(p.meditating||p.protect>t||t-p.last>=HZ*c.esDelay)&&c.esRecharge>0
  if(charging&&!p.charging)note(s,'Energy Shield recharge started',{source:'Energy Shield',popup:'ES recharge',tone:'heal'})
  p.charging=charging
  if(p.meditating){
    p.es=Math.min(b.es*2,p.es+c.esRecharge*(1+s.params.Meditate.recharge/100)/HZ)
    if(p.es>=b.es*2)p.meditating=false
  }else if(p.es<b.es)p.es=Math.min(b.es,p.es+(regen+c.esRegen+(p.protect>t||t-p.last>=HZ*c.esDelay?c.esRecharge:0))/HZ)
  if(p.es>=b.es&&p.protect){
    // Convalescence pauses cooldown only while the buff is active.
    if(p.convalReady>t&&p.protect>t)p.convalReady-=p.protect-t
    p.protect=0
  }
  if(input.life&&p.flasks[0]&&p.life<b.life){note(s,'Life flask',{key:'life',source:'Life flask',popup:'Life flask',tone:'heal'});p.flasks[0]--;p.life=Math.min(b.life,p.life+b.life*.55)}
  if(input.mana&&p.flasks[1]&&p.mana<c.mana){note(s,'Mana flask',{key:'mana',source:'Mana flask',popup:'Mana flask',tone:'ice'});p.flasks[1]--;p.mana=Math.min(c.mana,p.mana+c.mana*.6)}
  if(t>=p.lock){
    p.motion=null
    if(aim)p.face=aim.x>=p.x?1:-1
    if(input.roll&&t>=p.roll&&p.mana>=(s.costs.Blink?.ManaCost||0)){
      const pending=s.effects.find(e=>e.type==='windup'&&e.end>t)
      if(pending){
        s.effects=s.effects.filter(e=>e!==pending)
        if(!pending.skill)s.casts--
        const source=skillName(pending.skill)
        note(s,'Roll cancelled '+source+' before release',{source,kind:'cancel',started:pending.start})
        if(pending.skill&&p.aiReady)delete p.aiReady[pending.skill]
        p.ready=t
      }
      if(m.gems?.includes('Blink')){
        p.mana-=s.costs.Blink?.ManaCost||0
        if(s.costs.Blink?.CastRate>0)p.ready=t+ticks(1/s.costs.Blink.CastRate)
        move(p,v.x||v.y?unit(v.x,v.y):{x:-p.face,y:0},(s.params.Blink?.travel??49)/10)
        p.roll=t+ticks(s.costs.Blink?.Cooldown||m.utility?.Blink?.cooldown||3.5)
        note(s,'Blink',{source:'Blink',key:'roll',popup:'Blink',tone:'ice',cost:s.costs.Blink?.ManaCost||0})
      }else{
      note(s,'Dodge roll',{source:'Dodge Roll',key:'roll'})
      p.roll=t+60;p.lock=t+21;p.dodging=t+20
      p.motion={dir:v.x||v.y?unit(v.x,v.y):{x:-p.face,y:0},speed:3.6/21,kind:'roll',start:t}
      }
    }else{
      const started=(input.cast||input.skill)&&aim&&t>=p.ready&&castSkill(s,aim,input.skill,v)
      if(started&&input.skill&&input.reason){
        p.aiReady??={}
        p.aiReady[input.skill]=t+ticks(input.skill==='eye'?6:input.skill==='bomb'?5:8)
      }
      if(!started&&!(p.flipUntil>t&&t<p.ready)&&(s.freeMove||t>=p.ready))move(p,unit(v.x,v.y),4*(1+b.moveSpeedPct/100)/HZ)
    }
  }
  if(p.motion)move(p,p.motion.dir,p.motion.speed)
  for(const f of s.foes)chase(s,f)
  const expired=s.effects.filter(e=>e.end<=t)
  s.effects=s.effects.filter(e=>e.end>t)
  for(const e of expired)resolve(s,e)
  s.foes=s.foes.filter(f=>f.hp>0)
  s.effects=s.effects.filter(q=>q.type!=='threat'||s.foes.some(f=>f.id===q.id))
  if(p.life<=0)s.result='Defeated'
  else if(s.slain===s.total)s.result='Cleared'
  else if(t>=HZ*120)s.result='Time expired'
  inspectTimers(s)
}
