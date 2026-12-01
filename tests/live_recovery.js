// Exercise the actual production decision without a network or real clock.
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const js=fs.readFileSync(require('node:path').join(__dirname,'../src/sunhill_nvr/static/app.js'),'utf8');
const ctx=vm.createContext({});
vm.runInContext(js.slice(js.indexOf('function resetLiveRecovery('),js.indexOf('let liveRecoveryCursor')),ctx);
const state={lastRetry:-Infinity};
function reset(now=0){state.lastRetry=-Infinity;ctx.resetLiveRecovery(state,now);}
let end=0;
const video={currentTime:0,readyState:0,videoWidth:0,currentSrc:'blob:one',buffered:{get length(){return end>0?1:0;},end:()=>end}};
const check=(now,visible=true)=>ctx.liveRecoveryDecision(state,video,now,visible);
reset();assert.equal(check(0),false);
// Slow initial buffering must not be reset by either startup or steady watchdog.
for(let i=1;i<=12;i++){end=i;assert.equal(check(i*5000),false);}
video.readyState=2;video.videoWidth=640;assert.equal(check(65000),false);
video.currentTime=1;assert.equal(check(70000),false);
// Playback clock stalls but incoming media keeps advancing.
for(let i=1;i<=12;i++){end=12+i;assert.equal(check(70000+i*5000),false);}
// Genuine steady-state stall: retry at 20 seconds, preserve 30s cooldown.
assert.equal(check(145000),false);assert.equal(check(150000),true);
ctx.resetLiveRecovery(state,150000);assert.equal(check(150000),false);
assert.equal(check(170000),false);assert.equal(check(180000),true);
// Initial lack of data still retries; no competing steady-state watchdog.
reset();end=0;video.currentTime=0;video.readyState=0;video.videoWidth=0;
assert.equal(check(0),false);assert.equal(check(5000),false);assert.equal(check(10000),true);
// Hidden tab or new internal media source resets the timer, not the cooldown.
reset();assert.equal(check(0),false);assert.equal(check(100000,false),false);
assert.equal(check(101000),false);video.currentSrc='blob:two';assert.equal(check(110000),false);
assert.equal(check(115000),false);assert.equal(check(120000),true);
assert.match(js,/setInterval\(recoverLivePlayers,5000\)/);
console.log('Live recovery: 60s startup and steady buffering, actual stalls, cooldown, visibility, source changes OK');
