// Deterministic clock: exercise the actual production helper and frame watcher.
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const js=fs.readFileSync(require('node:path').join(__dirname,'../src/sunhill_nvr/static/app.js'),'utf8');
let now=0,id=0,timers=new Map(),retries=[],commits=0;
const video=new EventTarget();Object.assign(video,{currentSrc:'http://localhost/api/recordings/1/file',readyState:0,networkState:2,currentTime:150,seeking:true,videoWidth:0,videoHeight:0,buffered:{length:0}});
const view={hidden:false},status={textContent:''},record={id:1,duration:300};
const ctx=vm.createContext({document:{hidden:false},mobileArchive:()=>false,$:(key)=>({'archive-player':video,'archive-view':view,'archive-status':status}[key]),setTimeout:(fn,delay)=>{timers.set(++id,{fn,at:now+delay});return id;},clearTimeout:key=>timers.delete(key),archiveFrameWatch:null,archivePlaybackIntent:{generation:1,pending:true},playbackGeneration:1,records:[record],archiveSource:()=>'/api/recordings/1/file',cancelArchiveFrameWatch:()=>ctx.archiveFrameWatch?.(),hideArchiveBoxes:()=>{},updateArchiveControls:()=>{},playRecord:(...args)=>retries.push(args),diagnoseArchiveFailure:()=>{},drawDetectionOverlay:()=>{},drawArchiveObjects:()=>{}});
vm.runInContext(js.slice(js.indexOf('function archiveLoadWatchdog('),js.indexOf('function playRecord(')),ctx);
function advance(ms){const end=now+ms;while(true){const next=[...timers].filter(([,t])=>t.at<=end).sort((a,b)=>a[1].at-b[1].at)[0];if(!next)break;now=next[1].at;timers.delete(next[0]);next[1].fn();}now=end;}
function watch(retry=false){ctx.watchArchiveFrame(video,record,150,1,false,true,retry,()=>commits++,false);}
// 300-second segment: first data and frame arrive after 65 seconds, with ongoing network progress.
watch();for(let i=0;i<6;i++){advance(10000);video.dispatchEvent(new Event('progress'));assert.equal(retries.length,0);}
advance(5000);Object.assign(video,{readyState:2,seeking:false,videoWidth:1920,videoHeight:1080});video.dispatchEvent(new Event('seeked'));assert.equal(commits,1);assert.equal(ctx.archivePlaybackIntent.pending,false);assert.equal(timers.size,0);
// A second load extends past the new idle window itself, not just the old eight seconds.
Object.assign(video,{readyState:0,seeking:true,videoWidth:0,videoHeight:0,networkState:2});watch();for(let i=0;i<9;i++){advance(10000);video.dispatchEvent(new Event('progress'));assert.equal(retries.length,0);}
advance(5000);Object.assign(video,{readyState:2,seeking:false,videoWidth:1920,videoHeight:1080});video.dispatchEvent(new Event('seeked'));assert.equal(commits,2);assert.equal(timers.size,0);
// No new bytes, duplicate timeupdates: exactly one retry, same offset and pause.
Object.assign(video,{readyState:0,seeking:true,videoWidth:0,videoHeight:0,networkState:1});watch();advance(59000);video.dispatchEvent(new Event('timeupdate'));advance(1000);assert.deepEqual(retries,[[0,150,false,true,true]]);assert.equal(timers.size,0);
watch(true);advance(60000);assert.match(status.textContent,/Nie uzyskano klatki/);assert.equal(retries.length,1);
// Standby uses the same helper. Unrelated source events must not extend its deadline.
let idle=0;const stop=ctx.archiveLoadWatchdog(video,'/api/recordings/2/file',()=>idle++);advance(50000);video.dispatchEvent(new Event('progress'));advance(10000);assert.equal(idle,1);stop();
// Cancelled or background-tab watches do not retry.
const cancel=ctx.archiveLoadWatchdog(video,'/api/recordings/1/file',()=>idle++);ctx.document.hidden=true;advance(90000);assert.equal(idle,1);cancel();ctx.document.hidden=false;advance(90000);assert.equal(idle,1);
console.log('Archive watchdog: slow 300s segment, same-fragment retry, standby, stale source, cleanup and hidden tab OK');
