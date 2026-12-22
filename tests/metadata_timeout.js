'use strict';
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const app=fs.readFileSync(__dirname+'/../src/sunhill_nvr/static/app.js','utf8');
function section(begin,end){
  const a=app.indexOf(begin),b=app.indexOf(end,a);
  assert(a>=0&&b>a);
  return app.slice(a,b);
}
const timers=new Map(),calls=[];
let id=0;
const players=[1,2].map(n=>({video:{},sunhillOverlay:{hidden:true}}));
const cards=players.map((p,i)=>({dataset:{cameraId:String(i+1)},querySelector:()=>p}));
const item={id:1,active:5,records:[{id:5,utc_first:'2026-01-01T00:00:00Z'}],
  video:{readyState:3,currentTime:0},overlay:{},request:1};
const ctx={
  me:{id:5},document:{hidden:false},mobileArchive:()=>false,AbortController,
  $:()=>({hidden:false,querySelectorAll:()=>cards}),
  setTimeout:(fn,delay)=>{timers.set(++id,{fn,delay});return id;},
  clearTimeout:key=>timers.delete(key),
  fetch:(url,{signal})=>new Promise((resolve,reject)=>{
    calls.push({url,signal,finish:data=>resolve({ok:true,json:async()=>data})});
    signal.addEventListener('abort',()=>reject(new Error('aborted')));
  }),
  alignedLiveObservation:(state,video,frame)=>frame,
  paintNativeObjects:(overlay,video,frame)=>{overlay.hidden=!frame;},
  syncGeneration:1,syncItems:[item],syncLoading:false,detectionBoxesVisible:true,
  performance:{now:()=>1000},archiveObservation:frames=>frames[0],mergeArchiveObservations:(prev,next)=>next
};
function fire(delay){
  const ready=[...timers].filter(([,timer])=>timer.delay===delay);
  assert(ready.length>0);
  for(const [key,timer] of ready){timers.delete(key);timer.fn();}
}
vm.runInNewContext(section('async function api(','function element(')+
  section('let nativePollBusy=','setInterval(pollNativeObjects')+
  section('async function drawSyncObjects(','// A user transport operation'),ctx);
(async()=>{
  const data={cameras:{1:{},2:{}}};
  let work=ctx.pollNativeObjects();
  calls[0].finish(data);await work;
  assert(players.every(p=>!p.sunhillOverlay.hidden));
  work=ctx.pollNativeObjects();
  for(let i=0;i<20;i++)await ctx.pollNativeObjects();
  assert.equal(calls.length,2);
  fire(3000);await work;
  assert(calls[1].signal.aborted&&players.every(p=>p.sunhillOverlay.hidden));
  work=ctx.pollNativeObjects();calls[2].finish(data);await work;
  assert(players.every(p=>!p.sunhillOverlay.hidden));
  work=ctx.drawSyncObjects(item);fire(5000);await work;
  assert(calls[3].signal.aborted&&!item.metadataPending);
  ctx.performance.now=()=>4000;
  work=ctx.drawSyncObjects(item);calls[4].finish({frames:[{}]});await work;
  assert(!item.metadataPending&&!item.overlay.hidden);
  item.video.currentTime=5;
  work=ctx.drawSyncObjects(item);ctx.syncItems=[];calls[5].finish({frames:[]});await work;
  assert.equal(item.metadataCache.frames.length,1);
  console.log('Live expiry, single-flight recovery, sync retry and stale responses OK');
})().catch(error=>{console.error(error);process.exitCode=1;});
