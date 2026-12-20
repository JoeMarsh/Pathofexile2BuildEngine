import test from 'node:test'
import assert from 'node:assert/strict'
import {start,step,HZ,pilot} from './combat.mjs'

function trial(){
  const mechanics={
    gems:['Convalescence','Blink'],base:{rate:1,cost:100},modifiers:{},
    params:{'Time Freeze':{resist:30000}},actions:{stormCold:{rate:1,cost:25}},
    extraSkills:{'Time Freeze':{cost:100,radius:10}},
    costs:{
      'Time Freeze':{ManaCost:100,CastRate:4,Speed:.02,Cooldown:50,Duration:3},
      Convalescence:{ManaCost:70,CastRate:3,Duration:4,Cooldown:30},
      Blink:{ManaCost:25,CastRate:2,Cooldown:3}
    }
  }
  return start({
    mechanics,life:1000,es:500,speed:1,lifeRegen:0,manaRegen:0,moveSpeedPct:0,
    skillGeometry:{archetype:'sky_drop',fallDelayS:.55,radiusM:2,rangeM:5.5,backflipM:3},
    combatSim:{mana:1000,esRegen:0,esRecharge:60,esDelay:4}
  },'boss')
}
const aim={x:1,y:0}

test('Preview animation rate and cooldown are independent at the cast boundary',()=>{
  const s=trial(),input={skill:'Time Freeze',aim}
  step(s,input)
  assert.equal(s.p.ready,16)
  while(s.t<16)step(s,input)
  assert.equal(s.p.mana,900)
  assert.equal(s.p.cooldowns['Time Freeze'],16+50*HZ)
  assert.equal(s.foes[0].stopped,16+3*HZ)
  assert.equal(s.effects.filter(e=>e.type==='windup').length,0)
})
test('Convalescence protects on release then recovers from the actual buff end',()=>{
  const s=trial()
  s.p.es=498
  s.p.last=0
  step(s,{recover:true})
  assert.equal(s.p.ready,21)
  assert.equal(s.p.mana,930)
  assert.equal(s.p.protect,undefined)
  while(s.t<21)step(s,{recover:true})
  assert.equal(s.p.protect,21+4*HZ)
  step(s)
  assert.equal(s.p.protect,0)
  assert.equal(s.p.convalReady,s.t+30*HZ)
  assert.equal(s.p.mana,930)
})
test('Blink cancels unreleased recovery, pays both costs and gates subsequent casts',()=>{
  const s=trial()
  s.p.es=100
  step(s,{recover:true})
  step(s,{roll:true})
  assert.equal(s.p.ready,s.t+30)
  assert.equal(s.p.roll,s.t+180)
  while(s.t<31)step(s,{skill:'Time Freeze',aim})
  assert.equal(s.p.protect,undefined)
  assert.equal(s.p.mana,905)
})
test('triggered damage stat sets cannot be cast as manual actions',()=>{
  const s=trial()
  step(s,{aim,skill:'stormCold'})
  assert.equal(s.p.ready,0)
  assert.equal(s.p.mana,1000)
})

test('AI keeps a defensive channel alive when mana is too low to cast Comet',()=>{
  const s=trial()
  step(s)
  s.p.mana=0
  s.p.es=0
  s.p.last=s.t-HZ-1
  s.params.Meditate={recharge:120,cooldown:5}
  s.b.mechanics.extraSkills.Meditate={cost:0}
  const input=pilot(s)
  assert.equal(input.skill,'Meditate')
  step(s,input)
  for(let i=0;i<5;i++)step(s,pilot(s))
  assert.ok(s.p.meditating)
  assert.ok(s.p.es>0)
})

test('command pilot pacing expires and allows repeat use',()=>{
  const s=trial()
  step(s)
  s.params.Command={owner:'Companion'}
  s.b.mechanics.extraSkills.Command={rate:5,cost:5}
  s.p.aiReady={Command:s.t+1}
  assert.notEqual(pilot(s).skill,'Command')
  step(s)
  assert.equal(pilot(s).skill,'Command')
})

test('Knight persistent grants report prerequisites and never create free trigger damage',()=>{
  const s=trial()
  s.b.audit={level:95}
  s.b.mechanics.gems=['Maraketh Standard','Summon Squire']
  s.costs['Maraketh Standard']={Cooldown:2.112}
  step(s)
  assert.equal(s.p.squire.level,94)
  assert.equal(s.log.find(e=>e.source==='Whirlwind').eligible,false)
  assert.equal(s.log.find(e=>e.source==='Maraketh Standard').interval,2.112)
  s.foes[0].ready=1000
  for(let i=0;i<180;i++)step(s,{aim,skill:'Whirlwind'})
  assert.equal(s.damage,0)
  assert.equal(s.p.mana,s.c.mana)
  assert.equal(s.log.filter(e=>e.source==='Summon Squire').length,1)
})
