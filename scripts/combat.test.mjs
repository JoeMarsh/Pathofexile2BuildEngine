import test from 'node:test'
import assert from 'node:assert/strict'
import {start,step,pilot} from './combat.mjs'
const spell={rate:1,radius:2.2,crit:0,cost:200,types:{Cold:[2e6,2e6,2e6,2e6,1]}}
const b={mechanics:{base:spell,pack:spell,gems:[],actions:{},modifiers:{},echo:0,
  defence:{hits:{bite:{mitigatedTotal:570,esAfter:3630,lifeAfter:2200,manaAfter:2000},
    slam:{mitigatedTotal:3200,esAfter:1000,lifeAfter:2200,manaAfter:2000}}}},life:2200,es:4200,manaRegen:0,lifeRegen:0,speed:1,dps:2e6,moveSpeedPct:25,
  skillGeometry:{archetype:'sky_drop',radiusM:2.2,rangeM:5.5,fallDelayS:.55,backflipM:3},
  combatSim:{mana:2000,manaSpend:200,lifeSpend:0,manaShield:0,esDelay:4,esRegen:0,esRecharge:100,lifeLeech:0,manaLeech:0}}
test('distant cast stays planted, resource commitment, delayed boundary hit',()=>{
  const s=start(b,'boss')
  step(s,{aim:{x:20,y:0},cast:true})
  const e=s.effects[0]
  assert.equal(e.x,2.5)
  assert.equal(s.p.mana,1800)
  for(let i=1;i<93;i++)step(s)
  assert.equal(s.p.x,-3)
  assert.equal(s.casts,1)
  assert.equal(s.damage,0)
  step(s)
  assert.equal(s.damage,2e6)
})
test('running out of range misses and zero mana blocks casts',()=>{
  const s=start(b)
  s.p.mana=0
  step(s,{cast:true,aim:{x:1,y:0}})
  assert.equal(s.casts,0)
  s.p.mana=500
  step(s,{cast:true,aim:{x:-7,y:0}})
  for(let i=0;i<93;i++)step(s)
  assert.equal(s.lastHit.count,0)
  assert.ok(s.lastHit.gap>0)
})
for(const mode of ['pack','boss'])test('deterministic '+mode+' replay',()=>{
  const s=start(b,mode),r=start(b,mode)
  for(let i=0;i<7200&&!s.result;i++){
    const cmd=pilot(s);step(s,cmd);step(r,cmd)
  }
  assert.deepEqual(s,r)
  assert.ok(s.damage>0)
})

test('a roll evades a telegraphed slam and recharge respects delay',()=>{
  const s=start(b,'boss')
  step(s)
  s.foes[0].x=0
  step(s)
  const hit=s.effects.find(e=>e.type==='threat').end
  while(s.t<hit-4)step(s)
  const dodged=structuredClone(s)
  step(dodged,{roll:true,move:{x:1,y:0}})
  while(dodged.t<hit)step(dodged)
  while(s.t<hit)step(s)
  assert.equal(dodged.taken,0)
  assert.equal(s.taken,3200)
  s.foes=[]
  for(let i=0;i<s.c.esDelay*60-1;i++)step(s)
  assert.equal(s.p.es,1000)
  step(s)
  assert.ok(s.p.es>1000)
})
test('repeat casts obey rate and the target cannot be moved after commitment',()=>{
  const s=start(b,'boss')
  const aim={x:1,y:0}
  step(s,{cast:true,aim})
  aim.x=-7
  assert.equal(s.effects[0].x,1)
  for(let i=1;i<60;i++)step(s,{cast:true,aim})
  assert.equal(s.casts,1)
  step(s,{cast:true,aim})
  assert.equal(s.casts,2)
})

test('only close targeting triggers a jump, with no dodge window',()=>{
  for(const [range,jump] of [[2.99,true],[3,true],[3.01,false],[5.5,false]]){
    const s=start(b,'boss')
    s.effects.push({type:'threat',id:0,x:-3,y:0,r:1,end:1,power:200})
    step(s,{aim:{x:-3+range,y:0},cast:true})
    assert.equal(s.p.motion?.kind==='flip',jump)
    assert.equal(s.taken,200)
    assert.equal(s.p.roll,0)
    for(let i=1;i<24;i++)step(s)
    assert.equal(s.p.x,jump?-6:-3)
  }
})

test('warded boss uses shield then mana and life, capped at available mana',()=>{
  const boosted=structuredClone(b)
  boosted.mechanics.base.types.Cold=[8e6,8e6,8e6,8e6,1]
  const s=start(boosted,'warded')
  step(s)
  const f=s.foes[0]
  function impact(){
    s.effects.push({type:'fall',x:f.x,y:f.y,r:2,end:s.t+1})
    step(s)
  }
  impact()
  assert.deepEqual([f.es,f.mana,f.hp],[0,2000000,16500000])
  impact();impact()
  assert.deepEqual([f.es,f.mana,f.hp],[0,0,2500000])
  impact()
  assert.equal(s.damage,26500000)
  assert.equal(s.result,'Cleared')
})
