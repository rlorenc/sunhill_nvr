// Exercise the real transport functions with a controllable media clock.
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const js=fs.readFileSync(require('node:path').join(__dirname,'../src/sunhill_nvr/static/app.js'),'utf8');
let now=0;
const nodes=new Map();
const $=id=>{if(!nodes.has(id))nodes.set(id,{textContent:'',hidden:false,dataset:{},addEventListener(){},replaceChildren(){}});return nodes.get(id);};
class Video extends EventTarget{
  constructor(){super();this.paused=true;this.seeking=false;this.readyState=0;this.position=0;this.seeks=[];this.sources=[];this.error=null;this.playbackRate=1;this.setBuffer([]);}
  setBuffer(ranges){this.buffered={length:ranges.length,start:i=>ranges[i][0],end:i=>ranges[i][1]};}
  set src(value){this.sources.push(value);this.readyState=0;this.seeking=false;this.position=0;this.error=null;this.paused=true;}
  set currentTime(value){this.seeks.push(value);this.position=value;this.seeking=true;this.readyState=1;}
  get currentTime(){return this.position;}
  pause(){this.paused=true;}
  play(){this.paused=false;return Promise.resolve();}
  removeAttribute(){this.readyState=0;this.seeking=false;}
  metadata(){this.readyState=1;this.dispatchEvent(new Event('loadedmetadata'));}
  settle(){this.readyState=4;this.seeking=false;this.dispatchEvent(new Event('seeked'));}
}
const ctx=vm.createContext({mobileArchive:()=>false,$,document:{querySelectorAll:()=>[]},performance:{now:()=>now},me:{timezone:'UTC'},cameraDay:ms=>new Date(ms).toISOString().slice(0,10),setInterval:()=>1,clearInterval:()=>{},detectionBoxesVisible:false,notify:()=>{}});
vm.runInContext(js.slice(js.indexOf('function containsInstant('),js.indexOf("for(const button of document.querySelectorAll('[data-recent]'))")),ctx);
vm.runInContext(js.slice(js.indexOf('let syncItems=[]'),js.indexOf("$('sync-pause').addEventListener('click',pauseSync);"))+"$('sync-pause').addEventListener('click',pauseSync);",ctx);
const run=code=>vm.runInContext(code,ctx);
const base=Date.parse('2026-12-01T12:00:00Z')/1000;
function setup(n=11,offset=60){
  now=0;run('stopSync()');ctx.items=Array.from({length:n},(_,i)=>({id:i+1,video:new Video(),status:{dataset:{}},overlay:{hidden:true},active:null,records:[{id:i+1,utc_first:'2026-12-01T12:00:00Z',utc_second:null,duration:120}]}));ctx.base=base;ctx.offset=offset;
  run("syncItems=items;syncDay='2026-12-01';syncSeconds=base+offset;syncItems.forEach(item=>bindSyncObjects(item,item.video));syncBase=syncSeconds;syncStarted=performance.now();syncPlaying=true;beginSyncHold();renderSync(true)");
  return ctx.items.map(item=>item.video);
}
function tick(ms){now+=ms;run('tickSync()');}
async function main(){
  let videos=setup();
  for(const v of videos)v.metadata();
  assert(videos.every(v=>v.seeks.length===1&&v.seeks[0]===60&&v.paused));
  tick(2500);assert.equal(run('syncCurrentSeconds()'),base+60);
  assert(videos.every(v=>v.seeks.length===1));
  for(const v of videos.slice(0,10))v.settle();
  assert(videos.every(v=>v.paused));
  videos[10].settle();assert.equal(run('syncHold'),null);assert(videos.every(v=>!v.paused));
  // Wait for promises before performing the next transport operation.
  await Promise.resolve();await Promise.resolve();await Promise.resolve();
  await run('seekSync(-10)');assert.equal(run('syncCurrentSeconds()'),base+50);
  assert(videos.every(v=>v.seeks.length===2&&v.seeks[1]===50&&v.sources.length===1));
  tick(2000);await run('seekSync(-10)');await run('seekSync(-10)');
  assert.equal(run('syncCurrentSeconds()'),base+30);
  assert(videos.every(v=>v.seeks.length===2)); // in-flight seek never cancelled
  for(const v of videos)v.settle();assert(videos.every(v=>v.seeks.length===3&&v.seeks[2]===30));
  for(const v of videos)v.settle();assert(videos.every(v=>!v.paused&&v.sources.length===1));
  assert.equal(run('syncHold'),null);
  // Paused seeks do not resume playback, even after late metadata or seeked.
  run('pauseSync()');await run('seekSync(-10)');for(const v of videos)v.settle();
  assert(videos.every(v=>v.paused&&v.currentTime===20));
  // One nonresponsive camera cannot hold the other ten indefinitely.
  videos=setup();for(const v of videos.slice(0,10)){v.metadata();v.settle();}
  tick(4999);assert(videos.every(v=>v.paused));tick(1);assert(videos.slice(0,10).every(v=>!v.paused));assert(videos[10].paused);
  await Promise.resolve();await Promise.resolve();await Promise.resolve();
  // No automatic correction outside the buffered range, and no repeated seek while seeking.
  for(const v of videos.slice(0,10)){v.position=60;v.setBuffer([[0,61]]);}
  tick(6000);assert(videos.slice(0,10).every(v=>v.seeks.length===1));
  for(const v of videos.slice(0,10))v.setBuffer([[0,100]]);
  tick(500);assert(videos.slice(0,10).every(v=>v.seeks.length===2));
  tick(500);assert(videos.slice(0,10).every(v=>v.seeks.length===2));
  // No recording / error are excluded from the hold; stale source events ignored.
  videos=setup(3);ctx.items[2].records=[];run('renderSync()');videos[0].metadata();videos[0].settle();videos[1].error={code:3};videos[1].dispatchEvent(new Event('error'));
  assert.equal(run('syncHold'),null);assert.equal(ctx.items[2].status.dataset.state,'gap');assert(!videos[0].paused);
  run('stopSync()');videos[0].settle();assert.equal(run('syncItems.length'),0);
  console.log('Sync seek: 11 fixed targets, event-driven release, rapid skips, same source, pause, slow/error/gap camera, buffered-only drift and stale events OK');
}
main().catch(error=>{console.error(error);process.exitCode=1;});
