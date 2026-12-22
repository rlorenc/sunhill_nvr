const $ = (id) => document.getElementById(id);
let me = null;
let cameras = [];
let cameraListState = "loading";
let layouts = [];
let activeCamera = null;
let records = [];
let eventMarkers = [];
let archiveEventPage=0;
const ARCHIVE_EVENT_LIST_PAGE=200;
let archiveEventPositions=new WeakMap();
let recordPosition = 0;
let playbackGeneration = 0;
let archiveLoadGeneration = 0;
let archiveListController=null;
let loadedArchiveDate = null;
let archiveRecordId = null;
let archiveRequestedDate = null;
let archiveScrubbing = false;
let calendarGeneration = 0;
let archiveAutoRecovery=null;
let archiveErrorGeneration=-1;
const archiveCompatCameras=new Set();
let archivePlaybackIntent=null,archiveSeekRequest=0,archiveFrameWatch=null;
let exportListGeneration = 0;
let exportListPending = false;
let exportListRefreshAgain = false;
let timelineRequestGeneration = 0;
let timelineSelection = null;
let timelineFormatter = null;
let timelineFormatterZone = null;
let cameraRefreshGeneration = 0;
let cameraRefreshPending = false;
let statusRefreshPending = false;
let adminRefreshGeneration = 0;
let storageDirty=false, storageRequest=null, storagePolling=false, storageCurrent=null, storageLocalMessage=null;
function renderStorage(storage){
  const form=$('archive-form');
  storageCurrent=storage;
  $('archive-path').textContent='Nagrania: '+storage.archive+' | Eksporty: '+storage.exports+' | Bufor: '+(storage.staging||'nieznany');
  const state=storage.change_status||{};
  if(storageRequest){
    if(state.request_id===storageRequest && ['done','failed','recovery_required'].includes(state.state) && !storage.change_pending){
      storageRequest=null;storageLocalMessage=state.message;
      storageDirty=state.state!=='done';
      $('storage-change-status').textContent=state.message;
    }else if(!storage.change_pending && state.request_id!==storageRequest){
      // An old recovery coordinator cannot handle a correlated request.
      storageRequest=null;storageDirty=true;
      storageLocalMessage='Brak potwierdzenia bieżącej operacji. Sprawdź wersję recovery i dziennik usługi.';$('storage-change-status').textContent=storageLocalMessage;
    }else $('storage-change-status').textContent=state.request_id===storageRequest?state.message:'Zmiana katalogów oczekuje na przetworzenie.';
  }else $('storage-change-status').textContent=storage.change_pending?'Zmiana katalogów oczekuje na przetworzenie.':storageLocalMessage||(state.message?'Ostatnia operacja: '+state.message:'');
  for(const name of ['archive','exports','staging'])form.elements[name].readOnly=Boolean(storageRequest||storage.change_pending);
  if(!storageDirty&&!storageRequest){form.elements.archive.value=storage.archive;form.elements.exports.value=storage.exports;form.elements.staging.value=storage.staging||'';}
}
async function pollStorage(){
  if(storagePolling||!me||me.role!=='admin'||(!storageRequest&&$('admin-view').hidden))return;
  storagePolling=true;
  try{const value=await api('/api/settings/storage');if(me&&me.role==='admin')renderStorage(value);}catch(error){/* Maintenance may temporarily return 503. Preserve draft and retry. */}finally{storagePolling=false;}
}
let exportViewGeneration = 0;
let exportTimer = null;
let exportSubmitting = false;
let protectionSubmitting = false;
let livePlayerLoading = false;
let livePlayerRetry = null;
let livePlayerAttempts = 0;
const livePreferences = new Map();
// The personal workspace is separate from server-side named camera layouts.
// CSS order/spans update in place: moving a custom element in the DOM would
// disconnect its live WebSocket and reset audio and MSE state.
let liveLayoutEditing=false,liveLayoutOrder=[],liveLayoutGesture=null;
const liveLayoutSizes=new Map();
let workspaceOwner=null,workspaceReady=false,workspacePending=null,workspaceSavePromise=null;
let detectionBoxesVisible=true;
function renderDetectionBoxes(){
  $('application').classList.toggle('hide-detection-boxes',mobileArchive()||!detectionBoxesVisible);
  $('application').classList.toggle('mobile-basic',mobileArchive());
  for(const id of ['live-detection-boxes','archive-detection-boxes','sync-detection-boxes']){
    const button=$(id);if(!button)continue;button.textContent=detectionBoxesVisible?'Ukryj ramki AI':'Pokaż ramki AI';
    button.setAttribute('aria-pressed',String(detectionBoxesVisible));button.disabled=!workspaceReady;
  }
}
function toggleDetectionBoxes(){if(!workspaceReady||!me||me.id!==workspaceOwner)return;detectionBoxesVisible=!detectionBoxesVisible;if(!detectionBoxesVisible){for(const overlay of document.querySelectorAll('.native-object-overlay,#archive-detection-overlay')){overlay.hidden=true;overlay.replaceChildren();}nativeTracks.clear();nativeArchivePending?.controller?.abort();}renderDetectionBoxes();for(const item of syncItems)void drawSyncObjects(item);queueLiveWorkspace();}
for(const id of ['live-detection-boxes','archive-detection-boxes','sync-detection-boxes'])$(id)?.addEventListener('click',toggleDetectionBoxes);
function queueLiveWorkspace(){
  if(!workspaceReady||typeof me==='undefined'||me?.id!==workspaceOwner)return;
  workspacePending={layout_id:Number($('layout-select').value)||null,order:liveLayoutOrder.map(Number),sizes:Object.fromEntries(liveLayoutSizes),detection_boxes:detectionBoxesVisible};
  void flushLiveWorkspace();
}
async function flushLiveWorkspace(){
  if(workspaceSavePromise)return workspaceSavePromise;
  if(!workspacePending||!workspaceReady)return;
  const owner=workspaceOwner;
  workspaceSavePromise=(async()=>{
    while(workspacePending&&me?.id===owner){
      const payload=workspacePending;workspacePending=null;
      try{await api('/api/live-workspace','POST',payload);}
      catch(error){if(me?.id===owner){workspacePending=workspacePending||payload;notify('Nie zapisano układu kamer: '+error.message,'error');}break;}
    }
  })();
  try{await workspaceSavePromise;}finally{workspaceSavePromise=null;}
}
async function restoreLiveWorkspace(layoutReady=null,stillCurrent=()=>true,bootstrap=null){
  if(!me||workspaceReady&&workspaceOwner===me.id)return;
  const owner=me.id;workspaceOwner=owner;workspaceReady=false;workspacePending=null;liveLayoutOrder=[];liveLayoutSizes.clear();detectionBoxesVisible=true;renderDetectionBoxes();
  const result=bootstrap??await api('/api/live-workspace','GET',null,5000);if(layoutReady)await layoutReady;if(me?.id!==owner||!stillCurrent())return;
  const state=result.workspace;
  if(state){liveLayoutOrder=state.order.map(String);for(const [id,size] of Object.entries(state.sizes))liveLayoutSizes.set(id,size);$('layout-select').value=state.layout_id==null?'':String(state.layout_id);}
  detectionBoxesVisible=state?.detection_boxes!==false;reconcileLiveLayout();workspaceReady=true;renderDetectionBoxes();
}

function liveGridMetrics(width,count){
  width=Math.max(1,width||960);
  const columns=Math.max(1,Math.min(count||1,4,Math.floor((width+10)/(width<1000?330:390))));
  return {defaultSpan:12/columns,minSpan:width<600?12:Math.min(12,Math.ceil(12*280/width)),step:(width+10)/12};
}
function reconcileLiveLayout(){
  const ids=cameras.map(camera=>String(camera.id)),valid=new Set(ids);
  liveLayoutOrder=liveLayoutOrder.filter(id=>valid.has(id));
  for(const id of ids)if(!liveLayoutOrder.includes(id))liveLayoutOrder.push(id);
  for(const id of liveLayoutSizes.keys())if(!valid.has(id))liveLayoutSizes.delete(id);
}
function liveLayoutCards(){return Array.from($('cameras').querySelectorAll('.camera'));}
function liveLayoutMetrics(){const area=$('cameras');return liveGridMetrics(area.clientWidth,Number(area.dataset.count)||1);}
function liveOrderedCards(){return liveLayoutCards().sort((a,b)=>liveLayoutOrder.indexOf(a.dataset.cameraId)-liveLayoutOrder.indexOf(b.dataset.cameraId));}
function liveSpan(value,metrics){return Math.max(metrics.minSpan,Math.min(12,Math.round(value)));}
function liveHeight(value){return Math.max(140,Math.min(900,Math.round(value)));}
function applyLiveLayout(){
  const area=$('cameras'),cards=liveLayoutCards(),metrics=liveLayoutMetrics();
  const reordered=liveLayoutOrder.join(',')!==cameras.map(c=>String(c.id)).join(',');
  area.classList.toggle('live-custom-grid',liveLayoutEditing||reordered||liveLayoutSizes.size>0);
  area.classList.toggle('live-layout-editing',liveLayoutEditing);
  $('edit-live-layout').textContent=liveLayoutEditing?'Zakończ edycję':'Edytuj widok';
  $('edit-live-layout').setAttribute('aria-pressed',String(liveLayoutEditing));
  $('live-layout-help').hidden=!liveLayoutEditing;
  $('reset-live-layout').hidden=!(liveLayoutEditing||reordered||liveLayoutSizes.size);
  for(const card of cards){
    const id=card.dataset.cameraId,size=liveLayoutSizes.get(id)||{};
    card.style.order=String(liveLayoutOrder.indexOf(id));
    card.style.setProperty('--live-span',String(liveSpan(size.span??metrics.defaultSpan,metrics)));
    if(size.height!=null)card.style.setProperty('--live-height',size.height+'px');
    else card.style.removeProperty('--live-height');
  }
}
function moveLiveCamera(id,target){
  const visible=liveOrderedCards().map(card=>card.dataset.cameraId),from=visible.indexOf(id),to=visible.indexOf(target);
  if(from<0||to<0||from===to)return false;
  visible.splice(from,1);visible.splice(to,0,id);
  const chosen=new Set(visible);let next=0;
  liveLayoutOrder=liveLayoutOrder.map(key=>chosen.has(key)?visible[next++]:key);
  applyLiveLayout();queueLiveWorkspace();return true;
}
function stopLiveLayoutGesture(){if(liveLayoutGesture)liveLayoutGesture.cancel();}
function setLiveLayoutEditing(editing){stopLiveLayoutGesture();liveLayoutEditing=editing;applyLiveLayout();}
function resetLiveLayout(){stopLiveLayoutGesture();liveLayoutOrder=cameras.map(c=>String(c.id));liveLayoutSizes.clear();applyLiveLayout();queueLiveWorkspace();}
function installLiveLayoutHandles(card,camera){
  const id=String(camera.id),controls=element('div',null,'live-layout-handles');
  const move=element('button','Przesuń','live-move-handle'),resize=element('button','Zmień rozmiar','live-resize-handle');
  for(const handle of [move,resize])handle.type='button';
  move.setAttribute('aria-label','Przesuń kamerę '+camera.name+' (strzałki: poprzednie lub następne miejsce)');
  resize.setAttribute('aria-label','Zmień rozmiar kamery '+camera.name+' (strzałki: szerokość i wysokość)');
  const expanded=()=>card.classList.contains('expanded');
  const mediaHeight=()=>{const media=card.querySelector('video-stream, p.camera-actions');return media?media.getBoundingClientRect().height:card.getBoundingClientRect().width*9/16;};
  function start(event,isResize,handle){
    if(!liveLayoutEditing||event.isPrimary===false||event.button!==0||liveLayoutGesture)return;
    event.preventDefault();
    const pointer=event.pointerId,metrics=liveLayoutMetrics(),initial=liveLayoutSizes.get(id),rect=card.getBoundingClientRect();
    const baseSpan=liveSpan(initial?.span??Math.round((rect.width+10)/metrics.step),metrics),baseHeight=mediaHeight();
    const startX=event.clientX,startY=event.clientY;let target=null,moved=false;
    const clearTarget=()=>{if(target)target.classList.remove('live-drop-target');target=null;};
    function update(e){
      if(e.pointerId!==pointer)return;
      const dx=e.clientX-startX,dy=e.clientY-startY;
      if(Math.abs(dx)+Math.abs(dy)<4&&!moved)return;
      moved=true;
      if(isResize){
        const size={...initial};
        if(!expanded()&&Math.abs(dx)>=metrics.step/2)size.span=liveSpan(baseSpan+dx/metrics.step,metrics);
        else if(!expanded()&&size.span!=null)size.span=initial.span;
        if(Math.abs(dy)>=4)size.height=liveHeight(baseHeight+dy);
        if(size.span==null&&size.height==null)liveLayoutSizes.delete(id);else liveLayoutSizes.set(id,size);
        applyLiveLayout();
      }else{
        const hovered=document.elementFromPoint(e.clientX,e.clientY)?.closest('.camera');
        const next=hovered!==card&&hovered&&hovered.parentElement===$('cameras')?hovered:null;
        if(next!==target){clearTarget();target=next;if(target)target.classList.add('live-drop-target');}
      }
    }
    function finish(commit){
      if(liveLayoutGesture?.pointer!==pointer)return;
      liveLayoutGesture=null;
      if(isResize&&!commit){if(initial)liveLayoutSizes.set(id,initial);else liveLayoutSizes.delete(id);}
      const destination=target?.dataset.cameraId;clearTarget();card.classList.remove('live-tile-moving','live-tile-resizing');
      for(const [name,fn] of listeners)handle.removeEventListener(name,fn);
      if(handle.hasPointerCapture(pointer))handle.releasePointerCapture(pointer);
      if(commit&&!isResize&&destination)moveLiveCamera(id,destination);else {applyLiveLayout();if(commit&&isResize&&moved)queueLiveWorkspace();}
    }
    const end=e=>{if(e.pointerId===pointer){update(e);finish(true);}};
    const cancel=e=>{if(e.pointerId===pointer)finish(false);};
    const listeners=[['pointermove',update],['pointerup',end],['pointercancel',cancel],['lostpointercapture',cancel]];
    try{handle.setPointerCapture(pointer);}catch{return;}
    liveLayoutGesture={pointer,cancel:()=>finish(false)};
    card.classList.add(isResize?'live-tile-resizing':'live-tile-moving');
    for(const [name,fn] of listeners)handle.addEventListener(name,fn);
  }
  move.addEventListener('pointerdown',event=>start(event,false,move));
  resize.addEventListener('pointerdown',event=>start(event,true,resize));
  move.addEventListener('keydown',event=>{
    if(!liveLayoutEditing||!['ArrowLeft','ArrowUp','ArrowRight','ArrowDown'].includes(event.key))return;
    event.preventDefault();const cards=liveOrderedCards(),at=cards.indexOf(card),next=cards[at+(['ArrowLeft','ArrowUp'].includes(event.key)?-1:1)];
    if(next)moveLiveCamera(id,next.dataset.cameraId);
  });
  resize.addEventListener('keydown',event=>{
    if(!liveLayoutEditing||!['ArrowLeft','ArrowUp','ArrowRight','ArrowDown'].includes(event.key))return;
    event.preventDefault();const metrics=liveLayoutMetrics(),size={...liveLayoutSizes.get(id)};
    if(['ArrowLeft','ArrowRight'].includes(event.key)){
      if(expanded())return;
      const span=size.span??Math.round((card.getBoundingClientRect().width+10)/metrics.step);
      size.span=liveSpan(liveSpan(span,metrics)+(event.key==='ArrowRight'?1:-1),metrics);
    }else size.height=liveHeight((size.height??mediaHeight())+(event.key==='ArrowDown'?40:-40));
    liveLayoutSizes.set(id,size);applyLiveLayout();queueLiveWorkspace();
  });
  controls.append(move,resize);card.append(controls);
}
$('edit-live-layout').addEventListener('click',()=>setLiveLayoutEditing(!liveLayoutEditing));
$('reset-live-layout').addEventListener('click',resetLiveLayout);
if(typeof ResizeObserver!=='undefined'){
  let lastWidth=0;
  new ResizeObserver(entries=>{const width=entries[0].contentRect.width;if(width&&width!==lastWidth){lastWidth=width;applyLiveLayout();}}).observe($('cameras'));
}

// Zoom only the decoded picture, not the surrounding tile or controls.
// Translation is normalized to the viewport so resizing preserves the crop.
function digitalZoomGeometry(state,scale,ax,ay){
  const next=Math.max(1,Math.min(8,scale)),ratio=next/state.scale;
  return {scale:next,x:Math.max(1-next,Math.min(0,ax-(ax-state.x)*ratio)),y:Math.max(1-next,Math.min(0,ay-(ay-state.y)*ratio))};
}
function installDigitalZoom(viewport,targets,enabled=()=>true){
  let state={scale:1,x:0,y:0},gesture=null,suppressClickUntil=0;
  const apply=()=>{
    for(const target of targets().filter(Boolean)){
      if(state.scale===1){target.style.removeProperty('transform');target.style.removeProperty('transform-origin');}
      else{target.style.transformOrigin='0 0';target.style.transform=`translate(${state.x*100}%,${state.y*100}%) scale(${state.scale})`;}
    }
    viewport.classList.toggle('digital-zoom-active',state.scale>1);
  };
  const reset=()=>{state={scale:1,x:0,y:0};apply();};
  viewport.addEventListener('wheel',event=>{
    if(!enabled()||event.ctrlKey||event.deltaY===0||!targets()[0])return;
    event.preventDefault();const rect=viewport.getBoundingClientRect();if(!rect.width||!rect.height)return;
    const ax=Math.max(0,Math.min(1,(event.clientX-rect.left)/rect.width)),ay=Math.max(0,Math.min(1,(event.clientY-rect.top)/rect.height));
    state=digitalZoomGeometry(state,state.scale*(event.deltaY<0?1.25:0.8),ax,ay);apply();
  },{passive:false});
  viewport.addEventListener('pointerdown',event=>{
    if(!enabled()||state.scale===1||event.button!==0||event.isPrimary===false||gesture||event.target.closest?.('button,input,select'))return;
    const rect=viewport.getBoundingClientRect();if(!rect.width||!rect.height)return;
    gesture={pointer:event.pointerId,startX:event.clientX,startY:event.clientY,x:state.x,y:state.y,width:rect.width,height:rect.height,moved:false};
  });
  viewport.addEventListener('pointermove',event=>{
    if(!gesture||event.pointerId!==gesture.pointer)return;
    const dx=event.clientX-gesture.startX,dy=event.clientY-gesture.startY;
    if(!gesture.moved&&Math.abs(dx)+Math.abs(dy)<4)return;
    if(!gesture.moved){try{viewport.setPointerCapture(event.pointerId);}catch{}gesture.moved=true;}
    event.preventDefault();state={scale:state.scale,x:Math.max(1-state.scale,Math.min(0,gesture.x+dx/gesture.width)),y:Math.max(1-state.scale,Math.min(0,gesture.y+dy/gesture.height))};apply();
  });
  function finish(event){if(!gesture||event.pointerId!==gesture.pointer)return;const moved=gesture.moved;gesture=null;if(moved&&event.type==='pointerup')suppressClickUntil=Date.now()+500;if(viewport.hasPointerCapture?.(event.pointerId))viewport.releasePointerCapture(event.pointerId);}
  for(const name of ['pointerup','pointercancel','lostpointercapture'])viewport.addEventListener(name,finish);
  viewport.addEventListener('pointerleave',()=>{if(gesture&&!gesture.moved)gesture=null;});
  viewport.addEventListener('click',event=>{if(suppressClickUntil&&Date.now()<=suppressClickUntil){suppressClickUntil=0;event.preventDefault();event.stopImmediatePropagation();}},true);
  viewport.addEventListener('keydown',event=>{if(event.key==='Escape'&&state.scale>1){event.preventDefault();reset();}});
  return {apply,reset};
}

function liveQualityCookie(camera){return 'sunhill_quality_'+encodeURIComponent(String(me?.id??me?.username??me?.role??'user')+'_'+camera.id+'_'+camera.slug);}
function savedLiveQuality(camera){
  try{const value=(document.cookie||'').split(';').map(x=>x.trim()).find(x=>x.startsWith(liveQualityCookie(camera)+'='))?.split('=')[1];return ['sub','main'].includes(value)?value:null;}catch{return null;}
}
function saveLiveQuality(camera,value){
  if(!['sub','main'].includes(value))return;
  try{document.cookie=liveQualityCookie(camera)+'='+value+'; Path=/; Max-Age=31536000; SameSite=Lax'+(location.protocol==='https:'?'; Secure':'');}catch{/* Browser may disable cookies. In-memory preference remains. */}
}
function selectedLiveAlias(camera, quality, enlarged){
  if(quality==='compatible')return '~'+camera.slug;
  if(quality==='sub'&&camera.sub_configured)return camera.slug+'_sub';
  if(quality==='auto'&&!enlarged&&camera.sub_configured)return camera.slug+'_sub';
  return camera.slug;
}
const liveControlObservers=new WeakMap();
function suppressNativeLiveControls(owner){
  const native=owner.video;
  if(native)native.controls=false;
}
function watchNativeLiveControls(owner){
  suppressNativeLiveControls(owner);
  if(typeof MutationObserver==='undefined')return;
  let observed=null;
  const observer=new MutationObserver(()=>sync());
  function sync(){
    const native=owner.video;
    if(native!==observed){
      observer.disconnect();observer.observe(owner,{childList:true,subtree:true,attributes:true,attributeFilter:['controls']});
      if(owner.shadowRoot)observer.observe(owner.shadowRoot,{childList:true,subtree:true,attributes:true,attributeFilter:['controls']});
      if(native)observer.observe(native,{attributes:true,attributeFilter:['controls']});
      observed=native;
    }
    // Avoid an attribute mutation loop when upstream enables controls.
    if(native&&native.controls)native.controls=false;
  }
  observer.observe(owner,{childList:true,subtree:true,attributes:true,attributeFilter:['controls']});
  sync();liveControlObservers.set(owner,observer);
}
// go2rtc creates the native video inside connectedCallback/oninit, not in
// createElement. Set mute before its first play(), and restore the overlay
// after video-stream.oninit replaces the element's innerHTML.
function prepareLivePlayer(owner,initialAudio){
  const init=owner.oninit;
  if(typeof init!=='function')return;
  owner.oninit=function(...args){
    const result=init.apply(this,args);
    if(this.video){this.video.muted=!initialAudio?.audible;this.video.controls=false;if(Number.isFinite(initialAudio?.volume))this.video.volume=initialAudio.volume;}
    if(this.sunhillOverlay&&!this.contains(this.sunhillOverlay))this.append(this.sunhillOverlay);
    return result;
  };
}
function closeLivePlayer(player){
  liveControlObservers.get(player)?.disconnect();liveControlObservers.delete(player);
  // A removed go2rtc element may still have a scheduled reconnect. Disable
  // its source before closing; a late close event cannot reopen the socket.
  player.wsURL='';
  for(const timer of ['reconnectTID','disconnectTID'])if(player[timer]){clearTimeout(player[timer]);player[timer]=0;}
  if(player.video&&typeof player.ondisconnect==='function')player.ondisconnect();
  else if(typeof player.ondisconnect==='function'&&typeof player.oninit!=='function')player.ondisconnect();
}
// A single progress clock per tile. Keep the startup retry and the original
// 20-second steady-state threshold, but do not replace a buffering player
// whose media timeline is still advancing. Preserve the retry cooldown.
function resetLiveRecovery(state,now){
  Object.assign(state,{native:null,source:null,time:null,bufferEnd:null,since:now,started:false});
}
function liveRecoveryDecision(state,native,now,visible){
  if(!visible){resetLiveRecovery(state,now);return false;}
  const source=native?.srcObject||native?.currentSrc||native?.src||null;
  if(state.native!==native||state.source!==source){
    resetLiveRecovery(state,now);state.native=native;state.source=source;
  }
  const time=Number.isFinite(native?.currentTime)?native.currentTime:null;
  const ranges=native?.buffered;
  const end=ranges?.length?ranges.end(ranges.length-1):null;
  const started=Boolean(native?.readyState>=2&&native.videoWidth>0||time!==null&&time>0.05);
  const progress=(!state.started&&started)||
    (time!==null&&(state.time===null||Math.abs(time-state.time)>0.05))||
    (end!==null&&(state.bufferEnd===null||end>state.bufferEnd+0.001));
  state.started=state.started||started;
  if(progress)state.since=now;
  state.time=time;state.bufferEnd=end;
  if(progress||now-state.since<(state.started?20000:8000)||now-state.lastRetry<30000)return false;
  state.lastRetry=now;state.since=now;return true;
}
let liveRecoveryCursor=0,liveRecoveryTimer=null;
function recoverLivePlayers(){
  if(liveRecoveryTimer!==null||!me||$('camera-view').hidden||document.hidden)return;
  const cards=liveLayoutCards();if(!cards.length)return;
  let visited=0;const start=liveRecoveryCursor%cards.length;
  const batch=()=>{
    liveRecoveryTimer=null;
    if(!me||$('camera-view').hidden||document.hidden)return;
    let attempts=0;
    while(visited<cards.length&&attempts<2){
      const card=cards[(start+visited)%cards.length];visited++;
      if(card.isConnected!==false&&card.sunhillRecover?.())attempts++;
    }
    liveRecoveryCursor=(start+visited)%cards.length;
    if(visited<cards.length)liveRecoveryTimer=setTimeout(batch,250);
  };
  batch();
}
document.addEventListener?.('visibilitychange',()=>{for(const card of liveLayoutCards())card.sunhillResetRecovery?.();});

function livePlayerReady(){return typeof customElements!=='undefined'&&Boolean(customElements.get('video-stream'));}
function ensureLivePlayer(){
  if(!me||typeof customElements==='undefined'||livePlayerReady()||livePlayerLoading||livePlayerRetry!==null)return;
  livePlayerLoading=true;
  const script=document.createElement('script');script.type='module';
  const attempt=++livePlayerAttempts;
  // Keep the original gateway route as a compatibility fallback after two failures.
  const nativeFallback=attempt>=3;
  script.src=(nativeFallback?'/live/player/':'/assets/live-player/')+attempt+'/video-stream.js';
  const retry=()=>{
    livePlayerLoading=false;script.remove();
    if(!me||livePlayerReady())return;
    const delay=Math.min(60000,1000*2**Math.min(livePlayerAttempts-1,6));
    livePlayerRetry=setTimeout(()=>{livePlayerRetry=null;ensureLivePlayer();},delay);
  };
  script.onerror=retry;
  script.onload=()=>{
    if(!livePlayerReady()){retry();return;}
    if(nativeFallback)globalThis.sunhillMsePolicy='native';
    livePlayerLoading=false;livePlayerAttempts=0;script.remove();
    // Create players only after their custom element has been registered.
    if(me&&!cameraRefreshPending&&!$('camera-view').hidden&&!$('cameras').querySelectorAll('video-stream').length)renderCameras();
  };
  document.head.append(script);
}

let noticeTimer=null;
function notify(message,kind='info') {
  clearTimeout(noticeTimer);$('notice').textContent=message||'';$('notice').dataset.kind=kind;
  if(message)noticeTimer=setTimeout(()=>{$('notice').textContent='';noticeTimer=null;},10000);
}
function cookie(name) {
  const item = document.cookie.split('; ').find((part) => part.startsWith(name + '='));
  return item ? decodeURIComponent(item.slice(name.length + 1)) : '';
}
async function api(url, method = 'GET', data = null, timeoutMs = 0, signal = null) {
  const options = {method, credentials:'same-origin', headers:{}};
  if (method !== 'GET') options.headers['X-CSRF-Token'] = cookie('sunhill_csrf');
  if (data !== null) {options.headers['Content-Type']='application/json';options.body=JSON.stringify(data);}
  const controller=timeoutMs&&typeof AbortController!=='undefined'?new AbortController():null;
  const timer=controller?setTimeout(()=>controller.abort(),timeoutMs):null;
  if(controller)options.signal=controller.signal;else if(signal)options.signal=signal;
  try{
    const response=await fetch(url,options);
    let value;try{value=await response.json();}catch(error){if(controller?.signal.aborted)throw error;throw new Error(response.status===503?'Serwer jest chwilowo niedostępny.':'Nieprawidłowa odpowiedź serwera.');}
    if(!response.ok){const error=new Error(value.error||'Błąd żądania');error.status=response.status;throw error;}
    return value;
  }catch(error){if(controller?.signal.aborted)throw new Error('Przekroczono czas pobierania ustawień widoku.');throw error;}finally{if(timer!==null)clearTimeout(timer);}
}
function element(tag, text, className) {
  const node=document.createElement(tag);if(text)node.textContent=text;if(className)node.className=className;return node;
}
function formData(form) { return Object.fromEntries(new FormData(form)); }
async function archivePages(url,key,stillCurrent=()=>true,signal=null,onPage=null){
  const items=[];let cursor=null;const seen=new Set();
  do {
    if(!stillCurrent())return {[key]:[]};
    const page=await api(url+(cursor?'&cursor='+encodeURIComponent(cursor):''),'GET',null,0,signal);
    if(!stillCurrent())return {[key]:[]};
    if(!Array.isArray(page[key]))throw new Error('Nieprawidłowa odpowiedź archiwum.');
    items.push(...page[key]);
    cursor=page.next_cursor||null;
    if(cursor&&(typeof cursor!=='string'||seen.has(cursor)||seen.size>=100))throw new Error('Nie można wczytać pełnej listy archiwum.');
    if(cursor)seen.add(cursor);
    if(onPage)onPage(items,Boolean(cursor));
  } while(cursor);
  return {[key]:items};
}
function cameraHealthText(camera){
  if(!camera.enabled)return 'Kamera wyłączona';
  const recording={unknown:'brak danych',waiting:'oczekiwanie',recording:'nagrywa',stale:'brak nowych plików',clock_skew:'nieprawidłowy czas nagrań',offline:'niedostępny',disabled:'wyłączony'};
  const stream={unknown:'brak danych',available:'dostępny',unavailable:'niedostępny'};
  const paused={disk_low:'wstrzymany - mało miejsca',disk_unavailable:'wstrzymany - niedostępny dysk'};
  return `Obraz: ${camera.stream_gateway_failed?'bramka niedostępna':(stream[camera.stream_health]||'brak danych')} | Zapis: ${paused[camera.recording_pause_reason]||recording[camera.health]||'brak danych'}`;
}
function view(which) {
  closeAccountMenu();
  const cameraWasHidden=$('camera-view').hidden;
  if(which!=='archive'&&!$('archive-view').hidden){protectedGeneration++;protectedBusy=false;$('protected-panel').open=false;$('archive-object-overlay').hidden=true;nativeArchiveCache={camera:null,at:0,frames:[]};resetMotionSearch();cancelArchiveFrameWatch();playbackGeneration++;archiveLoadGeneration++;archiveListController?.abort();calendarGeneration++;archiveAutoRecovery=null;$('archive-calendar-panel').open=false;clearTimeout(previewTimer);$('timeline-preview').hidden=true;$('archive-player').pause();clearArchiveBuffers();}
  if(which!=='admin'&&$('backup-token')){$('backup-token').value='';$('backup-token').type='password';}
  if(which!=='sync')stopSync();$('camera-view').hidden=which!=='cameras';$('archive-view').hidden=which!=='archive';$('sync-view').hidden=which!=='sync';$('admin-view').hidden=which!=='admin';$('settings-view').hidden=which!=='settings';
  for(const [id,active] of [['show-cameras',which==='cameras'],['show-archive',which==='archive'||which==='sync'],['show-sync',which==='sync'],['show-settings',which==='settings'],['show-admin',which==='admin']]){const tab=$(id);if(active)tab.setAttribute('aria-current','page');else tab.removeAttribute('aria-current');}
  if(which==='cameras'&&cameraWasHidden&&!cameraRefreshPending)renderCameras();
  else if(which!=='cameras'){
    stopTalkback();closeLiveMenu();stopLiveLayoutGesture();liveLayoutEditing=false;nativeTracks.clear();
    for(const player of $('cameras').querySelectorAll('video-stream'))closeLivePlayer(player);
    $('cameras').replaceChildren();
  }
}
async function refreshCameras() {
  const generation=++cameraRefreshGeneration;cameraRefreshPending=true;
  let inventoryReady=false;
  try{
    let bootstrap=null;
    try{const data=await api('/api/live-bootstrap','GET',null,5000);if(Array.isArray(data.cameras)&&Array.isArray(data.layouts)&&'workspace' in data)bootstrap=data;}catch(error){if(error.status===401)throw error;}
    if(generation!==cameraRefreshGeneration)return;
    const incoming=bootstrap?.cameras??(await api('/api/cameras')).cameras;
    if(generation!==cameraRefreshGeneration)return;
    if(!Array.isArray(incoming))throw new Error('Nieprawidłowa lista kamer.');
    cameras=incoming;cameraListState='ready';inventoryReady=true;
    // Restore the named layout and personal workspace before creating
    // players. Even a failed auxiliary endpoint must not hide cameras.
    let layoutError=null;const current=()=>generation===cameraRefreshGeneration;
    // Independent requests share one bounded wait instead of two consecutive
    // network round trips. Apply the saved selection only after options exist.
    const layoutReady=refreshLayouts(current,bootstrap).catch(error=>{layoutError=error;});
    const workspaceReady=restoreLiveWorkspace(layoutReady,current,bootstrap).catch(error=>{layoutError=layoutError||error;});
    await Promise.all([layoutReady,workspaceReady]);
    if(!current())return;
    if(layoutError)throw layoutError;
  }finally{
    if(generation===cameraRefreshGeneration){cameraRefreshPending=false;if(inventoryReady&&!$('camera-view').hidden)renderCameras();}
  }
}
async function refreshCameraStatus(){
  if(cameraRefreshPending)return;
  const generation=++cameraRefreshGeneration,incoming=(await api('/api/cameras')).cameras;
  if(generation!==cameraRefreshGeneration||$('camera-view').hidden)return;
  if(!Array.isArray(incoming))throw new Error('Nieprawidłowa lista kamer.');
  const shape=list=>JSON.stringify(list.map(c=>[c.id,c.name,c.slug,c.enabled,c.sub_configured,c.may_download]));
  const changed=shape(cameras)!==shape(incoming),wasReady=cameraListState==='ready';cameras=incoming;cameraListState='ready';
  if(changed){try{await refreshLayouts(()=>generation===cameraRefreshGeneration);}finally{if(generation===cameraRefreshGeneration&&!$('camera-view').hidden)renderCameras();}return;}
  if(!wasReady&&!cameras.length){renderCameras();return;}
  for(const card of $('cameras').querySelectorAll('.camera')){
    const camera=incoming.find(item=>String(item.id)===card.dataset.cameraId),label=card.querySelector('.health');
    if(camera&&label){updateLiveHealth(label,camera);const detail=card.querySelector('.live-health-detail');if(detail)detail.textContent=cameraHealthText(camera);}
  }
}
async function refreshLayouts(stillCurrent=()=>true,bootstrap=null){
  const incoming=bootstrap?.layouts??(await api('/api/layouts','GET',null,5000)).layouts;if(!stillCurrent())return;if(!Array.isArray(incoming))throw new Error('Nieprawidłowa lista układów kamer.');layouts=incoming;const select=$('layout-select'),old=select.value;
  select.replaceChildren(new Option('Wszystkie kamery',''));for(const layout of layouts)select.add(new Option(layout.name,String(layout.id)));select.value=layouts.some(layout=>String(layout.id)===old)?old:'';
  const manage=$('manage-layout-select'),managed=manage.value;manage.replaceChildren(new Option('Wybierz układ',''));for(const layout of layouts)manage.add(new Option(layout.name,String(layout.id)));manage.value=layouts.some(layout=>String(layout.id)===managed)?managed:'';$('delete-layout').disabled=!manage.value;
  const choices=$('layout-cameras');choices.replaceChildren();for(const camera of cameras){const label=element('label');const input=element('input');input.type='checkbox';input.value=String(camera.id);input.checked=true;label.append(input,document.createTextNode(camera.name));choices.append(label);}
}
function liveDiagnostics(native, previous, now){
  const ranges=native.buffered,time=native.currentTime;let ahead=null;
  if(ranges&&Number.isFinite(time))for(let i=0;i<ranges.length;i++){
    if(time>=ranges.start(i)&&time<=ranges.end(i)){ahead=ranges.end(i)-time;break;}
  }
  const gap=ranges&&ranges.length&&Number.isFinite(time)?Math.max(0,ranges.end(ranges.length-1)-time):null;
  const quality=typeof native.getVideoPlaybackQuality==='function'?native.getVideoPlaybackQuality():null;
  const total=quality&&Number.isFinite(quality.totalVideoFrames)?quality.totalVideoFrames:null;
  const dropped=quality&&Number.isFinite(quality.droppedVideoFrames)?quality.droppedVideoFrames:null;
  const frames=total!==null&&dropped!==null?Math.max(0,total-dropped):null;
  const fps=previous&&frames!==null&&previous.frames!==null&&frames>=previous.frames&&now>previous.now?(frames-previous.frames)*1000/(now-previous.now):null;
  const totalDelta=previous&&total!==null&&Number.isFinite(previous.total)&&total>=previous.total?total-previous.total:null;
  const droppedDelta=previous&&dropped!==null&&Number.isFinite(previous.dropped)&&dropped>=previous.dropped?dropped-previous.dropped:null;
  const droppedPercent=totalDelta>0&&droppedDelta!==null&&droppedDelta<=totalDelta?100*droppedDelta/totalDelta:null;
  return {now,frames,fps,ahead,gap,dropped,total,droppedPercent};
}
function updateLiveHealth(label,camera){
  const full=cameraHealthText(camera);
  const recording=camera.enabled&&!camera.recording_pause_reason&&camera.health==='recording';
  const problem=camera.enabled&&(camera.stream_gateway_failed||camera.stream_health==='unavailable'||camera.recording_pause_reason||['stale','clock_skew','offline'].includes(camera.health));
  label.textContent=!camera.enabled?'Wył.':problem?'Uwaga':recording?'REC':camera.health==='waiting'?'Oczekuje':camera.health==='disabled'?'Bez zapisu':'Brak danych';
  label.dataset.state=problem?'warning':recording?'recording':'idle';
  label.title=full;label.setAttribute('aria-label',full);
}
let activeLiveMenu=null;
function closeLiveMenu(restoreFocus=false){
  if(!activeLiveMenu)return;
  const {card,trigger,panel}=activeLiveMenu;activeLiveMenu=null;
  panel.hidden=true;trigger.setAttribute('aria-expanded','false');card.classList.remove('live-menu-open');
  if(restoreFocus)trigger.focus();
}
if(typeof document.addEventListener==='function'){
  document.addEventListener('pointerdown',event=>{if(activeLiveMenu&&!activeLiveMenu.card.contains(event.target))closeLiveMenu();});
  document.addEventListener('focusin',event=>{if(activeLiveMenu&&!activeLiveMenu.card.contains(event.target))closeLiveMenu();});
  document.addEventListener('keydown',event=>{if(event.key==='Escape'&&activeLiveMenu){event.preventDefault();closeLiveMenu(true);}});
}
// Prefetch one camera at a time; do not starve Gunicorn or restart live players.
const deviceCache=new Map();let deviceQueue=Promise.resolve();
function loadDeviceInfo(camera,force=false,extended=false){
  const owner=me,key=String(owner?.id??owner?.username??owner?.role)+':'+camera.id+':'+camera.slug+(extended?':settings':':controls');
  const old=deviceCache.get(key);
  if(!force&&old&&(old.pending||Date.now()-old.time<120000))return old.promise;
  const entry={pending:true,time:Date.now()};
  entry.promise=deviceQueue.then(()=>{if(me!==owner||me?.role!=='admin')throw new Error('Sesja została zmieniona.');return api('/api/cameras/'+camera.id+(extended?'/settings':'/controls')+(force?'?refresh=1':''));});
  deviceQueue=entry.promise.catch(()=>{});deviceCache.set(key,entry);
  entry.promise.then(()=>{entry.pending=false;entry.time=Date.now();},()=>{entry.pending=false;entry.time=Date.now();});
  if(deviceCache.size>256){for(const [k,v] of deviceCache)if(!v.pending&&k!==key){deviceCache.delete(k);break;}}
  return entry.promise;
}

function invalidateDeviceInfo(camera){for(const key of deviceCache.keys())if(key.endsWith(':'+camera.id+':'+camera.slug+':settings')||key.endsWith(':'+camera.id+':'+camera.slug+':controls'))deviceCache.delete(key);}
function deviceControlPanel(camera){
  const panel=element('details',null,'device-controls');
  const summary=element('summary','Ustawienia sprzętowe kamery');panel.append(summary);const identity=element('p','Model: wykrywanie…','device-model');panel.append(identity);
  const status=element('p','');status.setAttribute('role','status');
  const fields=element('div',null,'device-control-fields');
  const refresh=element('button','Odśwież stan');refresh.type='button';
  panel.append(status,fields,refresh);
  const url='/api/cameras/'+camera.id+'/settings';let busy=false,loaded=false;
  function disable(value){refresh.disabled=value;for(const el of fields.querySelectorAll('button,input,select'))el.disabled=value;}
  async function send(control,value){
    if(busy)return;busy=true;disable(true);status.textContent='Wysyłanie polecenia…';
    try{await api(url,'POST',{control,value});invalidateDeviceInfo(camera);status.textContent='Kamera przyjęła polecenie. Odczytywanie stanu…';try{await read();}catch(error){status.textContent='Polecenie przyjęte; odczyt stanu nie powiódł się. '+error.message;}}
    catch(error){status.textContent=error.message;}
    finally{busy=false;disable(false);}
  }
  function button(label,control,value){const item=element('button',label);item.type='button';item.addEventListener('click',()=>send(control,value));return item;}
  function range(label,control,info){
    const group=element('div',null,'device-control-range');const caption=element('label',label+' · '+info.value);
    const slider=element('input');slider.type='range';slider.min=String(info.min);slider.max=String(info.max);slider.step='1';slider.value=String(info.value);slider.setAttribute('aria-label',label);
    slider.addEventListener('input',()=>{caption.textContent=label+' · '+slider.value;});
    const apply=element('button','Zastosuj');apply.type='button';apply.addEventListener('click',()=>send(control,Number(slider.value)));
    group.append(caption,slider,apply);return group;
  }
  async function read(force=false){
    const result=await loadDeviceInfo(camera,force,true);const c=result.controls||{};const settings=result.settings||[];fields.replaceChildren();
    const model=result.device?.model||'';const manufacturer=result.device?.manufacturer||'';
    identity.textContent=[manufacturer&& !model.toLowerCase().startsWith(manufacturer.toLowerCase())?manufacturer:'',model].filter(Boolean).join(' ')||'Model niedostępny przez API kamery';
    summary.textContent='Ustawienia sprzętowe kamery';
    if(model)summary.textContent+=' · '+model;
    if(result.device?.hardware)identity.textContent+=' · '+result.device.hardware;
    if(result.device?.firmware)identity.textContent+=' · FW '+result.device.firmware;
    if(result.device?.protocol)identity.textContent+=' · '+result.device.protocol;
    else if(result.device?.identity_source)identity.textContent+=' · '+result.device.identity_source;
    refresh.hidden=false;
    if(typeof c.light==='boolean'||c.light_available===true){const led=button(c.light===true?'Wyłącz reflektor':'Włącz reflektor','light',c.light!==true);if(c.light_source==='command'||typeof c.light!=='boolean')led.title='Kamera nie raportuje stanu fizycznego; ostatnie potwierdzone polecenie lub pierwsze włączenie.';fields.append(led);}
    if(Number.isInteger(c.brightness))fields.append(range('Jasność reflektora (%)','brightness',{value:c.brightness,min:0,max:100}));
    if(c.ir&&Array.isArray(c.ir.options)&&c.ir.options.length){
      const label=element('label','Podczerwień','device-select-row');const select=element('select');select.setAttribute('aria-label','Podczerwień');
      for(const mode of c.ir.options)select.add(new Option({Auto:'Automatycznie',Off:'Wyłączona',On:'Włączona'}[mode],mode));select.value=c.ir.value;
      const apply=element('button','Zastosuj');apply.type='button';apply.addEventListener('click',()=>send('ir',select.value));label.append(select,apply);fields.append(label);
    }
    if(c.zoom)fields.append(range('Zoom optyczny','zoom',c.zoom));if(typeof c.autofocus==='boolean')fields.append(button(c.autofocus?'Wyłącz autofocus':'Włącz autofocus','autofocus',!c.autofocus));if(c.focus)fields.append(range('Ostrość','focus',c.focus));
    if(Array.isArray(c.presets)&&c.presets.length){const label=element('label','Pozycja PTZ','device-select-row');const select=element('select');select.setAttribute('aria-label','Pozycja PTZ');for(const preset of c.presets)select.add(new Option(preset.name||'Pozycja '+preset.id,String(preset.id)));const go=element('button','Przejdź do pozycji');go.type='button';go.addEventListener('click',()=>send('preset',Number(select.value)));label.append(select,go);fields.append(label);}
    const groups=new Map();
    const translations={Auto:'Automatycznie',Color:'Kolor','Black&White':'Czarno-biały',On:'Włączona',Off:'Wyłączona',BackLightControl:'BLC',DynamicRangeControl:'WDR'};
    for(const info of settings){
      if(!groups.has(info.group)){const section=element('fieldset',null,'device-settings-group');section.append(element('legend',info.group));fields.append(section);groups.set(info.group,section);}
      const group=groups.get(info.group);
      if(info.type==='bool')group.append(button(info.label+': '+(info.value?'włączone':'wyłączone')+' (zmień)',info.key,!info.value));
      else if(info.type==='range')group.append(range(info.label,info.key,info));
      else if(info.type==='select'){const label=element('label',info.label,'device-select-row');const select=element('select');select.setAttribute('aria-label',info.label);for(const option of info.options)select.add(new Option(translations[option]||option,option));select.value=info.value;const apply=element('button','Zastosuj');apply.type='button';apply.addEventListener('click',()=>send(info.key,select.value));label.append(select,apply);group.append(label);}
    }
    loaded=true;
    status.textContent=(Object.keys(c).length||settings.length)?(result.partial?'Nie wszystkie funkcje odpowiedziały. Dostępne sterowanie poniżej.':'Stan odczytany z kamery.'):(result.partial?'Nie udało się odczytać możliwości kamery. Spróbuj ponownie.':'Kamera nie zgłasza obsługiwanych funkcji sterowania.');
    if(result.checked_at)status.textContent+=' Diagnoza: '+new Date(result.checked_at*1000).toLocaleString('pl-PL')+'.';
    refresh.textContent='Ponów diagnozę kamery';if(result.message){
      if(!Object.keys(c).length&&model)status.textContent='Brak potwierdzonych funkcji sterowania. '+result.message;
      else status.textContent=result.message;
    }
  }
  async function load(force=false){if(busy)return;busy=true;disable(true);status.textContent='Wykrywanie możliwości kamery…';try{await read(force);}catch(error){identity.textContent='Model niedostępny przez API kamery';status.textContent=error.message;}finally{busy=false;disable(false);}}
  refresh.addEventListener('click',()=>load(true));panel.addEventListener('toggle',()=>{if(panel.open&&!loaded)load();});loadDeviceInfo(camera,false,true).catch(()=>{});return panel;
}
function liveLightControl(camera){
  const panel=element('div',null,'live-light');panel.hidden=true;
  let busy=false,request=0;const url='/api/cameras/'+camera.id+'/controls';
  function render(result){
    const c=result.controls||{};panel.replaceChildren();panel.hidden=typeof c.light!=='boolean'&&c.light_available!==true;if(panel.hidden)return;
    const button=element('button',c.light===true?'Wyłącz LED':'Włącz LED');button.type='button';panel.append(button);
    if(c.light_source==='command'||typeof c.light!=='boolean')button.title='Kamera nie raportuje stanu fizycznego; ostatnie potwierdzone polecenie lub pierwsze włączenie.';
    button.addEventListener('click',async()=>{
      if(busy)return;
      busy=true;request++;button.disabled=true;
      try{await api(url,'POST',{control:'light',value:c.light!==true});invalidateDeviceInfo(camera);render(await loadDeviceInfo(camera));}
      catch(error){button.disabled=false;notify(error.message,'error');}
      finally{busy=false;}
    });
  }
  async function refresh(){
    if(busy)return;const generation=++request;
    try{await loadDeviceInfo(camera);const result=await api(url+'?state=1');if(generation===request)render(result);}
    catch(error){if(generation===request)notify(error.message,'error');}
  }
  panel.refreshLight=refresh;return panel;
}
let activeTalkback=null;
function stopTalkback(session=activeTalkback,message=''){
  if(!session||activeTalkback!==session)return;
  activeTalkback=null;clearTimeout(session.timer);
  if(session.socket){session.socket.onclose=null;session.socket.onerror=null;try{session.socket.close();}catch{}}
  if(session.processor){session.processor.onaudioprocess=null;try{session.processor.disconnect();}catch{}}
  if(session.source)try{session.source.disconnect();}catch{}
  if(session.stream)for(const track of session.stream.getTracks())track.stop();
  if(session.context)void session.context.close().catch(()=>{});
  session.button.textContent='Mów do kamery';session.button.setAttribute('aria-pressed','false');
  if(message)notify(message,'error');
}
async function startTalkback(camera,button){
  if(activeTalkback?.button===button){stopTalkback();return;}
  stopTalkback();
  if(!globalThis.isSecureContext||!navigator.mediaDevices?.getUserMedia||!globalThis.AudioContext){notify('Mikrofon wymaga HTTPS oraz obsługi audio przez przeglądarkę.','error');return;}
  const session={button};activeTalkback=session;button.textContent='Zatrzymaj mikrofon';button.setAttribute('aria-pressed','true');
  session.timer=setTimeout(()=>stopTalkback(session,'Zakończono sesję mikrofonu.'),120000);
  try{
    const context=new AudioContext();session.context=context;await context.resume();
    if(activeTalkback!==session)return;
    const stream=await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,echoCancellation:true,noiseSuppression:true,autoGainControl:true},video:false});
    if(activeTalkback!==session){for(const track of stream.getTracks())track.stop();return;}
    session.stream=stream;
    for(const track of stream.getTracks())track.addEventListener('ended',()=>stopTalkback(session));
    const endpoint=new URL('/live/talk?src='+encodeURIComponent(camera.slug),location.origin);endpoint.protocol=endpoint.protocol==='https:'?'wss:':'ws:';
    const socket=new WebSocket(endpoint);session.socket=socket;
    socket.onclose=()=>stopTalkback(session,'Kanał mikrofonu został zamknięty.');
    socket.onerror=()=>stopTalkback(session,'Nie można otworzyć kanału głosowego kamery.');
    socket.onmessage=event=>{
      if(activeTalkback!==session)return;
      if(event.data!=='ready'){stopTalkback(session,'Nie udało się zestawić kanału głosowego kamery (ONVIF lub Reolink). Ponów diagnozę.');return;}
      if(session.processor)return;
      try{
        const source=context.createMediaStreamSource(stream),processor=context.createScriptProcessor(1024,1,1),silent=context.createGain();
        session.source=source;session.processor=processor;silent.gain.value=0;
        // Downsample by averaging the input samples that contribute to each 8 kHz sample.
        let phase=0,total=0,count=0,offset=0,packet=new DataView(new ArrayBuffer(320));
        processor.onaudioprocess=e=>{
          if(activeTalkback!==session||socket.readyState!==WebSocket.OPEN)return;
          if(socket.bufferedAmount>32000){stopTalkback(session,'Zbyt duże opóźnienie kanału głosowego.');return;}
          for(const sample of e.inputBuffer.getChannelData(0)){
            total+=sample;count++;phase+=8000;
            if(phase<context.sampleRate)continue;
            phase-=context.sampleRate;const value=Math.max(-1,Math.min(1,total/count));total=0;count=0;
            packet.setInt16(offset,value<0?Math.round(value*32768):Math.round(value*32767),true);offset+=2;
            if(offset===320){socket.send(packet.buffer);offset=0;packet=new DataView(new ArrayBuffer(320));}
          }
        };
        source.connect(processor);processor.connect(silent);silent.connect(context.destination);
      }catch{stopTalkback(session,'Nie można przetworzyć sygnału mikrofonu.');}
    };
  }catch{stopTalkback(session,'Nie można uzyskać dostępu do mikrofonu.');}
}
function renderCameras() {
  stopTalkback();const area=$('cameras');closeLiveMenu();stopLiveLayoutGesture();for(const player of area.querySelectorAll('video-stream'))closeLivePlayer(player);area.replaceChildren();
  if($('camera-view').hidden)return;
  ensureLivePlayer();reconcileLiveLayout();
  const keys=new Set(cameras.filter(c=>c.enabled).map(c=>String(c.id)+':'+c.slug));
  for(const key of livePreferences.keys())if(!keys.has(key))livePreferences.delete(key);
  const layout=layouts.find(x=>String(x.id)===$('layout-select').value);const visible=layout?cameras.filter(c=>layout.cameras.includes(c.id)):cameras;
  $('camera-count').textContent=cameraListState==='ready'?String(visible.length):'';
  area.dataset.count=String(visible.length);
  for (const camera of visible) {
const card=element('article',null,'camera');card.dataset.cameraId=String(camera.id);const top=element('div',null,'camera-heading');
    top.append(element('strong',camera.name));
    const health=element('span',null,'health');updateLiveHealth(health,camera);top.append(health);
    const menu=element('button','Opcje','live-options-trigger');menu.type='button';menu.title='Opcje kamery';menu.setAttribute('aria-label','Opcje kamery '+camera.name);menu.setAttribute('aria-expanded','false');menu.setAttribute('aria-controls','live-options-'+camera.id);top.append(menu);card.append(top);
    const key=String(camera.id)+':'+camera.slug,previous=livePreferences.get(key)||{quality:savedLiveQuality(camera)||(camera.sub_configured?'sub':'main'),enlarged:false};
    let enlarged=Boolean(previous.enlarged&&camera.enabled),selected=previous.quality;
    if(!['sub','main'].includes(selected)||selected==='sub'&&!camera.sub_configured)selected=camera.sub_configured?'sub':'main';
    if(enlarged)card.classList.toggle('expanded');
    const remember=()=>livePreferences.set(key,{quality:selected,enlarged});
    function player(alias,initialAudio=null){const item=document.createElement('video-stream');item.mode='mse';item.media='video,audio';item.background=false;item.sunhillBufferTarget=alias===camera.slug+'_sub'?4.5:0;item.sunhillStartupBuffer=2.5;if(item.video)item.video.muted=!initialAudio?.audible;watchNativeLiveControls(item);const overlay=element('div',null,'native-object-overlay');overlay.hidden=true;item.append(overlay);item.sunhillOverlay=overlay;prepareLivePlayer(item,initialAudio);const zoom=installDigitalZoom(item,()=>[item.video,overlay],()=>!liveLayoutEditing);item.addEventListener('loadedmetadata',zoom.apply,true);item.title='Rolka: zoom cyfrowy; przeciągnij: przesuń; dwuklik: rozmiar kafelka';item.addEventListener('dblclick',event=>{if(item!==video||!camera.enabled||document.fullscreenElement||liveLayoutGesture)return;event.preventDefault();event.stopPropagation();closeLiveMenu();toggleExpanded();});item.src=new URL('/live/api/ws?src='+encodeURIComponent(alias),location.origin);return item;}
    let video=null,currentAlias=null,compatibility=false;
    if(camera.enabled){if(livePlayerReady()){currentAlias=selectedLiveAlias(camera,selected,enlarged);video=player(currentAlias);card.append(video);}else card.append(element('p','Oczekiwanie na usługę podglądu.','camera-actions'));}else card.append(element('p','Podgląd wyłączony','camera-actions'));
    const actions=element('div',null,'camera-actions live-options');actions.hidden=true;actions.id='live-options-'+camera.id;actions.setAttribute('role','group');actions.setAttribute('aria-label','Opcje kamery '+camera.name);
    menu.addEventListener('click',()=>{
      const wasOpen=activeLiveMenu?.trigger===menu;closeLiveMenu();if(wasOpen)return;
      activeLiveMenu={card,trigger:menu,panel:actions};actions.hidden=false;menu.setAttribute('aria-expanded','true');card.classList.add('live-menu-open');
    });
    const quality=element('select');quality.setAttribute('aria-label','Jakość podglądu '+camera.name);if(camera.sub_configured)quality.add(new Option('Niski strumień','sub'));quality.add(new Option('Pełna jakość','main'));quality.value=selected;quality.hidden=!camera.enabled;
    const sound=element('button','Włącz dźwięk');sound.type='button';sound.hidden=!camera.enabled;
    let audioGeneration=0,audioPending=false,audioRequested=false;
    const audioPrompt=element('div',null,'live-audio-prompt');audioPrompt.hidden=true;audioPrompt.setAttribute('role','group');audioPrompt.setAttribute('aria-label','Dźwięk kamery '+camera.name);
    const audioMessage=element('p');audioMessage.setAttribute('role','status');
    const audioRetry=element('button','Włącz dźwięk');audioRetry.type='button';
    const audioDismiss=element('button','Pozostań bez dźwięku');audioDismiss.type='button';
    const audioControls=element('div',null,'live-audio-controls');audioControls.append(audioRetry,audioDismiss);audioPrompt.append(audioMessage,audioControls);
    function audioLabel(audible){sound.textContent=audible?'Wycisz':'Włącz dźwięk';sound.setAttribute('aria-pressed',String(audible));sound.setAttribute('aria-label',sound.textContent+' kamery '+camera.name);}
    audioLabel(false);
    function hideAudioPrompt(){audioPrompt.hidden=true;audioMessage.textContent='';}
    function showAudioPrompt(message){audioMessage.textContent=message;audioPrompt.hidden=false;}
    const diagnostics=element('details',null,'live-diagnostics');diagnostics.hidden=!camera.enabled;
    diagnostics.append(element('summary',globalThis.sunhillMsePolicy==='native'?'Diagnostyka podglądu - tryb fabryczny':'Diagnostyka podglądu'));
    const diagnosticText=element('p','Oczekiwanie na dane odtwarzacza.');diagnostics.append(diagnosticText);
    const compat=element('button','Tryb zgodności H.264');compat.type='button';compat.addEventListener('click',()=>{if(!video)return;compatibility=!compatibility;compat.textContent=compatibility?'Powróć do wybranej jakości':'Tryb zgodności H.264';replacePlayer(selectedLiveAlias(camera,compatibility?'compatible':selected,enlarged));});diagnostics.append(compat);
    function observeAudio(owner){
      if(!owner)return;
      suppressNativeLiveControls(owner);
      let previousSample=null,observedNative=null,initializedNative=null,firstFrameMs=null,metadataMs=null,playingMs=null,presentedMs=null;const openedAt=performance.now();
      const updateDiagnostics=event=>{
        if(owner!==video||!owner.video||event.target!==owner.video)return;
        const native=owner.video,now=performance.now();
        if(observedNative!==native){observedNative=native;previousSample=null;if(typeof native.requestVideoFrameCallback==='function')native.requestVideoFrameCallback(()=>{if(owner===video&&native===owner.video){presentedMs=Math.max(0,performance.now()-openedAt);updateDiagnostics({type:'frame',target:native});}});}
        if(event.type==='timeupdate'&&previousSample&&now-previousSample.now<1000)return;
        const sample=liveDiagnostics(native,previousSample,now);previousSample=sample;
        if(metadataMs===null&&native.readyState>=1)metadataMs=Math.max(0,now-openedAt);if(playingMs===null&&event.type==='playing')playingMs=Math.max(0,now-openedAt);
        if(firstFrameMs===null&&native.readyState>=2&&native.videoWidth>0&&native.videoHeight>0)firstFrameMs=Math.max(0,now-openedAt);
        const number=(value,precision)=>value===null?'-':value.toFixed(precision);
        const mode=globalThis.sunhillMsePolicy==='smooth'?'płynny MSE':'fabryczny MSE (poprawka niedostępna)';
        const state=event.type==='waiting'||event.type==='stalled'?'buforowanie':native.paused?'pauza':'odtwarzanie';
        diagnosticText.textContent=mode+' | '+state+' | '+(native.videoWidth&&native.videoHeight?native.videoWidth+'×'+native.videoHeight:'rozdzielczość nieznana')+' | FPS wyświetlane '+number(sample.fps,1)+' | pominięte klatki '+number(sample.dropped,0)+' ('+number(sample.droppedPercent,1)+'% próbki) | bufor '+number(sample.ahead,1)+' s | do końca bufora '+number(sample.gap,1)+' s | pierwsze dane obrazu '+number(firstFrameMs===null?null:firstFrameMs/1000,2)+' s | metadane '+number(metadataMs===null?null:metadataMs/1000,2)+' s | klatka prezentowana '+number(presentedMs===null?null:presentedMs/1000,2)+' s | start odtwarzania '+number(playingMs===null?null:playingMs/1000,2)+' s | '+number(Number.isFinite(native.playbackRate)?native.playbackRate:null,2)+'× | straty RTP i opóźnienie kamera–ekran: brak pomiaru';
      };
      for(const type of ['timeupdate','playing','waiting','stalled','loadeddata'])owner.addEventListener(type,updateDiagnostics,true);
      const sync=event=>{
        if(owner!==video||!owner.video||event.target!==owner.video)return;
        suppressNativeLiveControls(owner);
        if(event.type==='loadedmetadata'&&initializedNative!==owner.video){
          if(initializedNative){audioGeneration++;audioPending=false;audioRequested=false;}
          initializedNative=owner.video;
          if(!audioRequested)owner.video.muted=true;
        }
        const audible=!owner.video.muted&&owner.video.volume!==0;audioLabel(audible);if(Number.isFinite(owner.video.volume))volume.value=String(owner.video.volume);
        if(audible&&!audioPending)hideAudioPrompt();
        if(event.type==='loadedmetadata')updateDiagnostics(event);
      };
      // Media events do not bubble, but the native video is a child of the
      // player. Capture browser/native control changes and reconnections.
      owner.addEventListener('volumechange',sync,true);
      owner.addEventListener('loadedmetadata',sync,true);
    }
    observeAudio(video);
    async function setAudio(enable){
      const owner=video,native=owner&&owner.video;
      if(!native){showAudioPrompt('Odtwarzacz nie jest jeszcze gotowy. Spróbuj ponownie, gdy pojawi się obraz.');return;}
      const generation=++audioGeneration;audioPending=enable;audioRequested=enable;
      const current=()=>generation===audioGeneration&&video===owner&&owner.video===native&&card.isConnected!==false;
      hideAudioPrompt();
      if(enable&&native.volume===0)native.volume=1;
      native.muted=!enable;audioLabel(enable);
      if(!enable){audioPending=false;return;}
      try{
        // No asynchronous work before play(): retain the browser user gesture.
        await native.play();
        if(current())audioPending=false;
        if(current()&&(native.muted||native.volume===0)){audioLabel(false);showAudioPrompt('Dźwięk nadal jest wyciszony. Spróbuj ponownie lub sprawdź ustawienia odtwarzania tej witryny.');}
      }catch(error){
        // An older rejected play() must not mute a newer user choice or player.
        if(!current())return;
        audioPending=false;audioRequested=false;native.muted=true;audioLabel(false);
        showAudioPrompt(error&&error.name==='NotAllowedError'?'Przeglądarka zablokowała dźwięk. Kliknij Włącz dźwięk. Jeśli blokada się powtórzy, sprawdź ustawienia automatycznego odtwarzania tej witryny.':'Nie udało się uruchomić dźwięku. Spróbuj ponownie. Jeśli problem pozostanie, sprawdź strumień audio kamery.');
        // Preserve muted video after a rejected audible play, without reconnecting.
        if(native.paused){try{await native.play();}catch{/* Existing player retry remains available. */}}
      }
    }
    sound.addEventListener('click',()=>{const native=video&&video.video;return setAudio(!native||native.muted||native.volume===0);});
    audioRetry.addEventListener('click',()=>setAudio(true));
    audioDismiss.addEventListener('click',async()=>{
      const generation=++audioGeneration,owner=video,native=owner&&owner.video;audioPending=false;audioRequested=false;
      if(native)native.muted=true;audioLabel(false);hideAudioPrompt();
      if(native&&native.paused){try{await native.play();}catch{
        if(generation===audioGeneration&&video===owner&&owner.video===native&&card.isConnected!==false)showAudioPrompt('Nie udało się wznowić obrazu bez dźwięku. Użyj Połącz ponownie.');
      }}
    });
    function replacePlayer(alias,automatic=false){if(!video)return;const old=video,native=old.video;const initialAudio=automatic&&native?{audible:audioRequested&&!native.muted,volume:native.volume}:null;const replacement=player(alias,initialAudio);audioGeneration++;audioPending=false;audioRequested=Boolean(initialAudio?.audible);diagnosticText.textContent=automatic?'Brak postępu obrazu - ponowne połączenie.':'Oczekiwanie na dane odtwarzacza.';closeLivePlayer(old);video=replacement;currentAlias=alias;audioLabel(audioRequested);hideAudioPrompt();observeAudio(replacement);old.replaceWith(replacement);resetLiveRecovery(recovery,Date.now());}
    const recovery={lastRetry:-Infinity};resetLiveRecovery(recovery,Date.now());
    card.sunhillResetRecovery=()=>resetLiveRecovery(recovery,Date.now());
    card.sunhillRecover=()=>{if(!video)return;const native=video.video;const visible=!document.hidden&&!$('camera-view').hidden&&card.isConnected!==false;if(!liveRecoveryDecision(recovery,native,Date.now(),visible))return;replacePlayer(currentAlias,true);return true;};
    function changeQuality(){selected=quality.value;remember();saveLiveQuality(camera,selected);compatibility=false;compat.textContent='Tryb zgodności H.264';if(!video)return;const alias=selectedLiveAlias(camera,selected,enlarged);if(alias!==currentAlias)replacePlayer(alias);}
    quality.addEventListener('change',changeQuality);actions.append(quality,sound);
    const retry=element('button','Połącz ponownie');retry.type='button';retry.hidden=!camera.enabled;retry.addEventListener('click',()=>{if(video)replacePlayer(currentAlias);else{ensureLivePlayer();if(livePlayerReady())renderCameras();}});actions.append(retry);
    function toggleExpanded(){enlarged=card.classList.toggle('expanded');remember();}
    const button=element('button','Archiwum');
    button.addEventListener('click',()=>{closeLiveMenu();return openArchive(camera);});actions.append(button);
    const volume=element('input');volume.type='range';volume.min='0';volume.max='1';volume.step='0.05';volume.value='1';volume.setAttribute('aria-label','Głośność kamery '+camera.name);
    const volumeLabel=element('label','Głośność','live-volume');volumeLabel.hidden=!camera.enabled;volumeLabel.append(volume);actions.append(volumeLabel);
    volume.addEventListener('input',()=>{if(video?.video)video.video.volume=Number(volume.value);});
    const full=element('button','Pełny ekran');full.type='button';full.hidden=!camera.enabled;full.addEventListener('click',()=>{closeLiveMenu();const native=video?.video;if(document.fullscreenElement){document.exitFullscreen?.();}else if(card.requestFullscreen){card.requestFullscreen().catch(()=>{if(native?.webkitEnterFullscreen)native.webkitEnterFullscreen();else notify('Pełny ekran niedostępny.');});}else if(native?.webkitEnterFullscreen)native.webkitEnterFullscreen();});actions.append(full);
    if(camera.enabled&&me&&me.role==='admin'){const lightControl=liveLightControl(camera);actions.append(lightControl);menu.addEventListener('click',()=>{if(!actions.hidden)void lightControl.refreshLight();});const talk=element('button','Mów do kamery');talk.type='button';talk.hidden=true;menu.addEventListener('click',()=>{if(!actions.hidden)loadDeviceInfo(camera).then(result=>{talk.hidden=result.talkback!==true;},()=>{});});talk.setAttribute('aria-pressed','false');talk.addEventListener('click',()=>startTalkback(camera,talk));actions.append(talk);}
    actions.append(element('p',cameraHealthText(camera),'live-health-detail'),diagnostics);card.append(actions,audioPrompt);installLiveLayoutHandles(card,camera);area.append(card);
  }
  if(!visible.length){
    const empty=element('div',null,'empty-state');
    if(cameraListState==='loading'){empty.append(element('h2','Wczytywanie kamer…'),element('p','Trwa pobieranie listy kamer.'));}
    else if(cameraListState==='error'){empty.append(element('h2','Nie udało się pobrać kamer'),element('p','Użyj przycisku Odśwież, aby ponowić próbę.'));}
    else if(!cameras.length){empty.append(element('h2','Brak dostępnych kamer'),element('p',me&&me.role==='admin'?'Dodaj kamerę w sekcji Administracja.':'Żadna kamera nie jest dostępna dla tego konta. Skontaktuj się z administratorem, aby sprawdzić przypisane uprawnienia.'));}
    else{empty.append(element('h2','Brak kamer w tym układzie'),element('p','Wybierz widok Wszystkie kamery lub zmień układ w ustawieniach.'));}
    area.append(empty);
  }
  applyLiveLayout();
}
async function openArchive(camera, date=null, event=null, autoStart=!event) {
  exportViewGeneration++;if(exportTimer!==null)clearInterval(exportTimer);exportTimer=null;exportSubmitting=false;protectionSubmitting=false;
  clearTimeout(previewTimer);$('timeline-preview').hidden=true;
  clearTimelineSelection();
  activeCamera=camera;archiveNativeKinds=new Set();const capabilityRequest=++archiveCapabilityGeneration;const selector=$('archive-camera-select');selector.replaceChildren();for(const item of cameras)selector.add(new Option(item.name,String(item.id)));selector.value=String(camera.id);$('archive-selection').hidden=!camera.may_download;resetArchiveContents();loadedArchiveDate=null;$('archive-title').textContent='Archiwum - '+camera.name;
  cancelArchiveFrameWatch();playbackGeneration++;resetMotionSearch();$('motion-search-panel').hidden=true;const nativeCameraId=camera.id;if(!mobileArchive())void api(`/api/cameras/${nativeCameraId}/native-capabilities`).then(data=>{if(capabilityRequest!==archiveCapabilityGeneration||activeCamera!==camera||$('archive-view').hidden)return;archiveNativeKinds=new Set(data.supported);$('motion-search-panel').hidden=!archiveNativeKinds.has('boxes');renderTimeline();renderEvents();}).catch(()=>{});$('archive-object-overlay').hidden=true;archiveDigitalZoom.reset();$('archive-date').value=date||cameraDay();$('archive-timezone').textContent='Strefa czasowa kamer: '+me.timezone;$('archive-player').pause();$('archive-player').removeAttribute('src');if($('archive-player').load)$('archive-player').load();
  $('archive-month').value=$('archive-date').value.slice(0,7);$('calendar-days').replaceChildren();$('archive-calendar-panel').open=false;$('save-frame').hidden=!camera.may_download;$('export-panel').hidden=!camera.may_download;$('export-result').replaceChildren();$('archive-player').muted=true;updateArchiveControls();view('archive');const loaded=await loadArchive(autoStart);if(loaded&&event&&activeCamera===camera&&!$('archive-view').hidden&&$('archive-date').value===date)seekToEvent(event);
}
async function refreshExports(){
  if(exportListPending){exportListRefreshAgain=true;return;}
  exportListPending=true;
  const generation=++exportListGeneration;
  try{
    const result=await api('/api/export-jobs');
    if(generation!==exportListGeneration)return;
    const box=$('exports-list');box.replaceChildren();
    const labels={queued:'W kolejce',running:'Przetwarzanie',done:'Gotowe',failed:'Błąd'};
    for(const job of result.jobs){
      const row=element('div',null,'recording-row');
      const percent=job.status==='running'?' - '+Math.round(Math.max(0,Math.min(1,Number(job.progress)||0))*100)+'%':'';
      const created=new Intl.DateTimeFormat('pl-PL',{timeZone:me.timezone,dateStyle:'short',timeStyle:'medium'}).format(new Date(job.created*1000));
      row.append(element('span',`${job.camera} | ${created} | ${job.cancel_requested?'Anulowanie':job.cancelled?'Anulowano':labels[job.status]||job.status}${percent}`));
      if(job.download_ready){const link=element('a','Pobierz MP4');link.href=`/api/export-jobs/${job.id}/file`;row.append(link);}
      if(job.status==='failed'&&job.error)row.append(element('span',job.error));
      if((job.status==='queued'||job.status==='running')&&!job.cancel_requested){
        const cancel=element('button','Anuluj eksport');cancel.type='button';
        cancel.addEventListener('click',async()=>{if(!window.confirm('Anulować ten eksport?'))return;cancel.disabled=true;try{await api(`/api/export-jobs/${job.id}/cancel`,'POST',{});await refreshExports();}catch(error){cancel.disabled=false;notify(error.message,'error');}});row.append(cancel);
      }
      if(job.status!=='running'){
        const remove=element('button',job.status==='queued'?'Usuń zadanie':'Usuń eksport');remove.type='button';
        remove.addEventListener('click',async()=>{if(!window.confirm('Usunąć zadanie i jego gotowy plik eksportu?'))return;remove.disabled=true;try{await api(`/api/export-jobs/${job.id}`,'DELETE');await refreshExports();}catch(error){remove.disabled=false;notify(error.message,'error');}});row.append(remove);
      }
      box.append(row);
    }
    if(!result.jobs.length)box.append(element('p','Brak eksportów.'));
  }catch(error){notify(error.message,'error');}
  finally{exportListPending=false;if(exportListRefreshAgain){exportListRefreshAgain=false;refreshExports();}}
}
$('exports-refresh').addEventListener('click',refreshExports);
setInterval(()=>{if(me&&!document.hidden&&!$('settings-view').hidden)refreshExports();},5000);
function syncArchiveDateLabel(){
  const day=$('archive-date').value;$('archive-date-label').textContent=day?day.split('-').reverse().join('.'):'Wybierz datę';
}
function renderCalendar(month,days){
  const box=$('calendar-days');box.replaceChildren();
  const match=/^(\d{4})-(\d{2})$/.exec(month);if(!match)return;
  const year=Number(match[1]),m=Number(match[2]);if(year<1970||year>2099||m<1||m>12)return;
  const first=new Date(Date.UTC(year,m-1,1)),count=new Date(Date.UTC(year,m,0)).getUTCDate(),available=new Set(days);
  for(let n=0;n<(first.getUTCDay()+6)%7;n++)box.append(element('span',null,'archive-calendar-blank'));
  for(let n=1;n<=count;n++){
    const day=month+'-'+String(n).padStart(2,'0'),enabled=available.has(day),button=element('button',String(n),enabled?'archive-day available':'archive-day');button.type='button';button.disabled=!enabled;
    button.setAttribute('aria-label',day+(enabled?' - nagrania dostępne':' - brak nagrań'));
    if(day===$('archive-date').value)button.setAttribute('aria-current','date');
    if(enabled)button.addEventListener('click',()=>{if(button.disabled)return;$('archive-date').value=day;syncArchiveDateLabel();$('archive-calendar-panel').open=false;loadArchive(true);});
    box.append(button);
  }
}
async function loadCalendar(){
  const generation=++calendarGeneration,camera=activeCamera,month=$('archive-month').value;
  renderCalendar(month,[]);if(!camera)return;
  $('archive-calendar-status').textContent='Wczytywanie dostępnych dni…';
  const current=()=>generation===calendarGeneration&&camera===activeCamera&&month===$('archive-month').value;
  try{
    const result=await api(`/api/cameras/${camera.id}/calendar?month=${encodeURIComponent(month)}`);
    if(!current())return;
    renderCalendar(month,result.days);$('archive-calendar-status').textContent=result.days.length?'Podświetlone dni zawierają nagrania.':'Brak nagrań w wybranym miesiącu.';
  }catch(error){if(current())$('archive-calendar-status').textContent='Nie udało się pobrać dni: '+error.message;}
}
function changeArchiveMonth(delta){
  const value=$('archive-month').value,parts=value.split('-').map(Number);if(parts.length!==2||!parts.every(Number.isFinite))return;
  const target=new Date(Date.UTC(parts[0],parts[1]-1+delta,1)).toISOString().slice(0,7);if(target<'1970-01'||target>'2099-12')return;
  $('archive-month').value=target;loadCalendar();
}
$('load-calendar').addEventListener('click',loadCalendar);
$('archive-month').addEventListener('change',loadCalendar);
$('archive-month-prev').addEventListener('click',()=>changeArchiveMonth(-1));
$('archive-month-next').addEventListener('click',()=>changeArchiveMonth(1));
$('archive-calendar-panel').addEventListener('keydown',event=>{if(event.key==='Escape'){$('archive-calendar-panel').open=false;$('archive-date-label').focus();}});
function resetArchiveContents(){
  clearArchiveBuffers();archiveAutoRecovery=null;setArchiveNote('');
  records=[];eventMarkers=[];archiveEventPage=0;archiveEventPositions=new WeakMap();recordPosition=0;archiveRecordId=null;archiveRequestedDate=null;archiveScrubbing=false;
  $('timeline-track').replaceChildren();syncArchiveEventKinds();$('events').replaceChildren();if($('archive-detection-overlay'))$('archive-detection-overlay').hidden=true;
  setArchiveTimelinePosition(0);$('timeline-time').textContent='00:00:00';$('archive-status').textContent='';$('archive-events-status').textContent='';
  updateArchiveControls();
}
function updateArchiveControls(){
  const player=$('archive-player'),record=archiveRecordId===null?null:records.find(item=>item.id===archiveRecordId);
  $('archive-play').disabled=!record||Boolean(archiveSwitch);$('archive-play').textContent=player.paused===false?'Pauza':'Odtwórz';
  $('archive-audio').textContent=player.muted?'Włącz dźwięk':'Wycisz';$('archive-audio').setAttribute('aria-pressed',String(!player.muted));
  $('archive-file-actions').hidden=!(record&&activeCamera&&activeCamera.may_download);
  if(record&&activeCamera&&activeCamera.may_download){$('archive-download').href=`/api/recordings/${record.id}/file?download=1`;$('archive-protect').textContent=record.protected?'Usuń ochronę':'Chroń nagranie';}
  else $('archive-download').removeAttribute('href');
}
let protectedGeneration=0,protectedCursor=null,protectedBusy=false;
async function refreshProtected(append=false){
  if(append&&(protectedBusy||!protectedCursor))return;
  const generation=++protectedGeneration,cursor=append?protectedCursor:null;
  protectedBusy=true;$('protected-more').disabled=true;
  if(!append){protectedCursor=null;$('protected-list').replaceChildren();$('protected-more').hidden=true;}
  $('protected-status').textContent='Wczytywanie chronionych nagrań…';
  try{
    const result=await api('/api/protected-recordings'+(cursor?'?before='+encodeURIComponent(cursor):''));
    if(generation!==protectedGeneration||$('archive-view').hidden)return;
    for(const record of result.recordings){
      const row=element('div',null,'recording-row');
      row.append(element('span',`${record.camera_name} | ${record.local_time.replace('T',' ')}${record.utc_second?' (niejednoznaczny czas)':''} | ${Math.round(record.duration)} s | ${(record.bytes/1048576).toFixed(1)} MB`));
      const open=element('button','Otwórz');open.type='button';open.addEventListener('click',async()=>{
        const camera=cameras.find(c=>c.id===record.camera_id);if(!camera)return;
        const day=record.local_time.slice(0,10);await openArchive(camera,day,null,false);
        if(activeCamera===camera&&$('archive-date').value===day&&!$('archive-view').hidden){const index=records.findIndex(r=>r.id===record.id);if(index>=0)playRecord(index);}
      });
      const remove=element('button','Usuń ochronę');remove.type='button';remove.addEventListener('click',async()=>{
        if(!window.confirm('Usunąć ochronę całego pliku? Rotacja będzie mogła go usunąć.'))return;
        remove.disabled=true;try{await api(`/api/recordings/${record.id}/protection`,'DELETE');if(!$('archive-view').hidden){await loadArchive();if($('protected-panel').open)await refreshProtected();}}catch(error){remove.disabled=false;notify(error.message,'error');}
      });row.append(open,remove);$('protected-list').append(row);
    }
    protectedCursor=result.next_cursor;$('protected-more').hidden=!protectedCursor;
    $('protected-status').textContent=!append&&!result.recordings.length?'Brak chronionych nagrań dostępnych dla tego konta.':'';
  }catch(error){if(generation===protectedGeneration)$('protected-status').textContent=error.message;}
  finally{if(generation===protectedGeneration){protectedBusy=false;$('protected-more').disabled=false;}}
}
$('protected-panel').addEventListener('toggle',()=>{if($('protected-panel').open)void refreshProtected();});
$('protected-refresh').addEventListener('click',()=>refreshProtected());
$('protected-more').addEventListener('click',()=>refreshProtected(true));
async function loadArchive(autoStart=false) {
  syncArchiveDateLabel();
  archiveListController?.abort();archiveListController=typeof AbortController==='function'?new AbortController():null;const signal=archiveListController?.signal;
  const generation=++archiveLoadGeneration,date=$('archive-date').value,camera=activeCamera;
  if(!camera)return false;
  const player=$('archive-player');
  if(loadedArchiveDate!==null?loadedArchiveDate!==date:archiveRequestedDate!==null&&archiveRequestedDate!==date){
    clearTimelineSelection();resetMotionSearch();cancelArchiveFrameWatch();playbackGeneration++;player.pause();player.removeAttribute('src');if(player.load)player.load();resetArchiveContents();loadedArchiveDate=null;
  }
  archiveRequestedDate=date;archiveScrubbing=false;
  const current=()=>generation===archiveLoadGeneration&&camera===activeCamera&&date===$('archive-date').value;
  $('archive-status').textContent='Wczytywanie nagrań…';notify('');
  try {
    const recordingData=await archivePages(`/api/cameras/${camera.id}/recordings?date=${encodeURIComponent(date)}`,'recordings',current,signal);
    if(!current())return false;
    // Keep playback attached to the recording ID even before loadedmetadata.
    const playingId=loadedArchiveDate===date?(archiveRecordId??(player.currentSrc?records[recordPosition]?.id:null)):null;
    records=recordingData.recordings;loadedArchiveDate=date;
    if(playingId!=null){
      const position=records.findIndex(record=>record.id===playingId);
      if(position>=0){recordPosition=position;archiveRecordId=playingId;}
      else{cancelArchiveFrameWatch();playbackGeneration++;clearArchiveBuffers();player.pause();player.removeAttribute('src');if(player.load)player.load();recordPosition=0;archiveRecordId=null;}
    }
    if(autoStart===true&&archiveRecordId===null){
      const playable=records.map((record,index)=>({record,index})).filter(({record})=>record.utc_first&&!record.utc_second);
      const first=date===cameraDay()?playable[playable.length-1]:playable[0];
      if(first){archiveAutoRecovery={camera,date,remaining:2,failures:[]};const spans=timelineSpans(first.record);const offset=spans.length?Math.max(0,spans[0][0]-seconds(first.record.local_time)):0;playRecord(first.index,offset,true);}
    }
    if(archiveRecordId===null)$('archive-status').textContent=records.length?'Wybierz czas nagrania na osi.':'Brak nagrań w wybranym dniu.';
    else if(playingId===archiveRecordId)$('archive-status').textContent='';
    renderTimeline();renderEvents();updateArchiveControls();
    // Mobile intentionally does not request optional analytics.
    if(mobileArchive()){eventMarkers=[];return true;}
    // Events are optional metadata. Never delay the video for them or the calendar.
    $('archive-events-status').textContent='Wczytywanie zdarzeń…';
    let receivedEvents=false;
    void archivePages(`/api/cameras/${camera.id}/events?date=${encodeURIComponent(date)}`,'events',current,signal,(items,more)=>{
      if(!current())return;receivedEvents=true;
      eventMarkers=items.filter(e=>!removedDetection(e.type));renderTimeline();renderEvents();
      $('archive-events-status').textContent=more?('Wczytywanie zdarzeń… '+eventMarkers.length):eventMarkers.length?'':'Brak zdarzeń.';
    }).catch(error=>{if(current())$('archive-events-status').textContent='Nie udało się pobrać '+(receivedEvents?'pełnej listy zdarzeń: ':'zdarzeń: ')+error.message;});
    return true;
  }catch(e){if(current()){$('archive-status').textContent=e.message;notify(e.message);}return false;}
}
// Keep the current decoded frame visible until the target MP4 is ready. At most
// two neighbouring segments are prefetched, only near their boundaries.
const archiveBuffers=new Map();
let archiveSwitch=null;
function archiveSource(id){return `/api/recordings/${id}/file`+(archiveCompatCameras.has(activeCamera?.id)?'?compat=hvc1':'');}
function disposeArchiveBuffer(id){
  const item=archiveBuffers.get(id);if(!item)return;
  archiveBuffers.delete(id);item.video.pause();item.video.removeAttribute('src');item.video.load();item.video.remove();
}
function clearArchiveBuffers(){
  if(archiveSwitch){archiveSwitch.cancel();archiveSwitch=null;}
  for(const id of archiveBuffers.keys())disposeArchiveBuffer(id);
}
// Touch devices keep a single media element for the entire archive session.
// iPadOS may advertise a desktop user agent, so include its touch capability.
function mobileArchive(){return typeof window.matchMedia==='function'&&window.matchMedia('(pointer: coarse)').matches||typeof navigator!=='undefined'&&(/iPad|iPhone|iPod/.test(navigator.userAgent||'')||navigator.platform==='MacIntel'&&navigator.maxTouchPoints>1);}
function canBufferArchive(){return typeof HTMLVideoElement!=='undefined'&&$('archive-player') instanceof HTMLVideoElement&&Boolean($('archive-stage'));}
function prepareArchiveBuffer(record,offset){
  let item=archiveBuffers.get(record.id);
  if(!item){
    const video=document.createElement('video');video.className='archive-media archive-standby';video.playsInline=true;video.muted=true;video.preload='auto';video.tabIndex=-1;video.setAttribute('aria-hidden','true');
    item={video,offset};archiveBuffers.set(record.id,item);bindArchiveMedia(video);
    video.addEventListener('loadedmetadata',()=>{if(archiveBuffers.get(record.id)===item)try{video.currentTime=item.offset;}catch{}});
    $('archive-stage').append(video);video.src=archiveSource(record.id);
  }else if(Math.abs(item.offset-offset)>0.1){item.offset=offset;if(item.video.readyState>=1)try{item.video.currentTime=offset;}catch{}}
  return item;
}
function warmArchiveNeighbours(){
  if(mobileArchive()){clearArchiveBuffers();return;}
  if(!canBufferArchive()||archiveSwitch||$('archive-view').hidden)return;
  const player=$('archive-player'),record=records[recordPosition];if(!record||archiveRecordId!==record.id||!player.currentSrc.endsWith(archiveSource(record.id))||player.readyState<2||player.seeking||!record.utc_first||record.utc_second)return;
  const wanted=new Map(),t=player.currentTime;
  const prev=records[recordPosition-1],next=records[recordPosition+1];
  if(t<=15&&prev?.utc_first&&!prev.utc_second)wanted.set(prev.id,[prev,Math.max(0,prev.duration-10)]);
  if(record.duration-t<=15&&next?.utc_first&&!next.utc_second)wanted.set(next.id,[next,0]);
  for(const id of archiveBuffers.keys())if(!wanted.has(id))disposeArchiveBuffer(id);
  for(const [id,[candidate,offset]] of wanted)if(!archiveBuffers.has(id))prepareArchiveBuffer(candidate,offset);
}
function setArchiveNote(message){const note=$('archive-playback-note');note.textContent=message;note.hidden=!message;}
function archiveMediaMessage(error){
  if(error?.name==='NotAllowedError')return 'Przeglądarka wymaga kliknięcia Odtwórz.';
  switch(error?.code){case 1:return 'Odtwarzanie zostało przerwane.';case 2:return 'Błąd pobierania nagrania.';case 3:return 'Przeglądarka nie może zdekodować nagrania.';case 4:return 'Przeglądarka nie obsługuje źródła lub kodeka nagrania.';default:return error?.name==='NotSupportedError'?'Przeglądarka nie obsługuje źródła lub kodeka nagrania.':'Nie udało się odtworzyć nagrania.';}
}
async function diagnoseArchiveFailure(record,error,generation){
  if(generation!==playbackGeneration||archiveErrorGeneration===generation)return;
  archiveErrorGeneration=generation;
  const camera=activeCamera,date=$('archive-date').value;
  const current=()=>generation===playbackGeneration&&camera===activeCamera&&date===$('archive-date').value;
  const base=archiveMediaMessage(error),label='Nagranie #'+record.id+' ('+record.local_time?.replace('T',' ')+')';
  $('archive-status').textContent=base+' Sprawdzanie pliku…';
  let detail='',needsCompatibility=false;
  const intent=archivePlaybackIntent;
  const compatible=archiveCompatCameras.has(camera?.id);
  try{
    const head=await fetch(archiveSource(record.id),{method:'HEAD',credentials:'same-origin',cache:'no-store'});
    if(!head.ok)detail='HTTP '+head.status+' - serwer nie udostępnił pliku.';
    else if(!head.headers.get('Content-Type')?.includes('video/mp4'))detail='Serwer nie zwrócił MP4.';
    else{
      const info=await api(`/api/recordings/${record.id}/media-info`);
      needsCompatibility=info.streams.some(item=>item.type==='video'&&item.codec==='hevc'&&item.tag!=='hvc1');
      detail=info.streams.map(item=>`${item.type}: ${item.codec}${item.tag?' ('+item.tag+')':''}`).join(', ');
      if(detail)detail='HTTP '+head.status+'; '+detail+'.';
    }
  }catch(e){detail='Diagnostyka pliku: '+e.message;}
  if(!current())return;
  if(!compatible&&needsCompatibility&&camera&&(error?.code===3||error?.code===4||error?.name==='NotSupportedError')){
    const index=records.findIndex(item=>item.id===record.id);
    if(index>=0){
      archiveCompatCameras.add(camera.id);clearArchiveBuffers();
      const offset=intent?.generation===generation?intent.offset:0;
      playRecord(index,offset,intent?.automatic||false,intent?.keepPaused||false);
      setArchiveNote('Przygotowywanie zgodnego nagrania HEVC (hvc1), bez rekompresji.');
      return;
    }
  }
  const message=label+': '+base+(detail?' '+detail:'')+(compatible?' Próba zgodności hvc1 nie powiodła się.':'');
  const recovery=archiveAutoRecovery;
  if(recovery&&recovery.camera===camera&&recovery.date===date&&recovery.remaining>0){
    const index=records.findIndex(item=>item.id===record.id);let previous=index-1;
    while(previous>=0&&(!records[previous].utc_first||records[previous].utc_second))previous--;
    if(previous>=0){recovery.remaining--;recovery.failures.push(message);setArchiveNote(recovery.failures.join(' | ')+' Automatyczna próba odtworzenia wcześniejszego segmentu.');playRecord(previous,0,true);return;}
  }
  archiveAutoRecovery=null;setArchiveNote(message);$('archive-status').textContent=archiveRecordId===record.id?'Wybierz inny czas lub kliknij Odtwórz, aby ponowić próbę.':'Poprzedni fragment pozostaje dostępny. Wybierz czas ponownie.';updateArchiveControls();
}
function hideArchiveBoxes(){for(const id of ['archive-detection-overlay','archive-object-overlay'])if($(id))$(id).hidden=true;}
function cancelArchiveFrameWatch(){if(archiveFrameWatch){archiveFrameWatch();archiveFrameWatch=null;}if(nativeArchivePending){nativeArchivePending.controller?.abort();nativeArchivePending=null;}}
function archiveFrameReady(video){
  return video===$('archive-player')&&!archiveSwitch&&!video.seeking&&video.readyState>=2&&video.videoWidth>0&&video.videoHeight>0&&!(archivePlaybackIntent?.generation===playbackGeneration&&archivePlaybackIntent.pending);
}
// A slow response is not a failed response. Restart only after inactivity,
// not after a fixed total load time. Ignore unrelated/stale media events.
function archiveLoadWatchdog(video,source,onIdle){
  const idle=source.includes('?compat=hvc1')?90000:60000;
  const events=['progress','loadedmetadata','loadeddata','canplay','seeked'];
  let timer=null,stopped=false,bestReady=-1,buffered='';
  const arm=()=>{clearTimeout(timer);timer=setTimeout(expire,idle);};
  const expire=()=>{if(stopped)return;if(document.hidden){arm();return;}onIdle();};
  const progress=event=>{
    if(stopped||!video.currentSrc?.endsWith(source)||video.error)return;
    const ranges=video.buffered;let signature='';
    if(ranges)for(let i=0;i<ranges.length;i++)signature+=`${ranges.start(i)}:${ranges.end(i)};`;
    const advanced=video.readyState>bestReady||signature!==buffered;
    bestReady=Math.max(bestReady,video.readyState);buffered=signature;
    if(advanced||event.type==='progress'&&video.networkState===2)arm();
  };
  for(const event of events)video.addEventListener(event,progress);
  arm();
  return ()=>{stopped=true;clearTimeout(timer);for(const event of events)video.removeEventListener(event,progress);};
}
// A seek is not complete just because currentTime changed. Wait for current
// media data at the target, and use the compositor callback where available.
// Never retry a different recording or leave stale metadata over a black tile.
function watchArchiveFrame(video,record,offset,generation,automatic,keepPaused,retry,commit,needsFrame=true){
  cancelArchiveFrameWatch();
  let done=false,stopWatch=null,frame=null,shown=false;
  const current=()=>generation===playbackGeneration&&video===$('archive-player')&&!$('archive-view').hidden;
  // Paused seeks on iOS need not deliver a compositor callback. Require
  // current decoded data, matching source and completed seek instead.
  const mobile=mobileArchive();
  const supported=needsFrame&&!mobile&&typeof video.requestVideoFrameCallback==='function';
  const events=['loadeddata','canplay','seeked','timeupdate'];
  const cleanup=()=>{if(done)return;done=true;stopWatch?.();for(const ev of events)video.removeEventListener?.(ev,check);if(frame!==null)video.cancelVideoFrameCallback?.(frame);if(archiveFrameWatch===cleanup)archiveFrameWatch=null;};
  const check=()=>{
    if(done)return;if(!current()){cleanup();return;}
    if(video.error){cleanup();return;}
    if(mobile&&archivePlaybackIntent?.generation===generation&&!archivePlaybackIntent.seekStarted)return;
    if(video.seeking||video.readyState<2||!video.videoWidth||!video.videoHeight||!video.currentSrc?.endsWith(archiveSource(record.id))||(Math.abs(video.currentTime-offset)>0.5&&!(mobile&&archivePlaybackIntent?.generation===generation&&archivePlaybackIntent.userPlay&&archivePlaybackIntent.seekStarted&&!video.paused&&video.currentTime>=offset))||supported&&!shown)return;
    cleanup();if(archivePlaybackIntent?.generation===generation)archivePlaybackIntent.pending=false;
    $('archive-status').textContent='';commit(video);
    // Paused seeks need not emit a subsequent timeupdate.
    if(record.utc_first&&!record.utc_second){const instant=Date.parse(record.utc_first)+video.currentTime*1000;drawDetectionOverlay(video,instant/1000);void drawArchiveObjects(video,instant);}
  };
  const requestFrame=()=>{frame=video.requestVideoFrameCallback((_,meta)=>{frame=null;if(done||!current())return;if(Math.abs(meta.mediaTime-offset)<=0.5){shown=true;check();}else requestFrame();});};
  archiveFrameWatch=cleanup;for(const ev of events)video.addEventListener(ev,check);
  if(supported)requestFrame();
  const onTimeout=()=>{
    if(done)return;if(!current()){cleanup();return;}if(video.error){cleanup();hideArchiveBoxes();void diagnoseArchiveFailure(record,video.error,generation);return;}check();if(done)return;cleanup();hideArchiveBoxes();
    const index=records.findIndex(r=>r.id===record.id);
    if(!retry&&index>=0){playRecord(index,offset,automatic,archivePlaybackIntent?.generation===generation&&typeof archivePlaybackIntent.keepPaused==='boolean'?archivePlaybackIntent.keepPaused:keepPaused,true);return;}
    $('archive-status').textContent='Nie uzyskano klatki obrazu. Kliknij Odtwórz, aby ponowić ten sam fragment.';updateArchiveControls();
  };
  stopWatch=archiveLoadWatchdog(video,archiveSource(record.id),onTimeout);
  return check;
}
function playRecord(index,offset=0,automatic=false,keepPaused=false,forceReload=false) {
  hideArchiveBoxes();cancelArchiveFrameWatch();
  const record=records[index];if(!record)return;
  if(!automatic){archiveAutoRecovery=null;setArchiveNote('');}
  if(archiveSwitch){archiveSwitch.cancel();archiveSwitch=null;}
  const player=$('archive-player'),generation=++playbackGeneration,source=archiveSource(record.id);
  archivePlaybackIntent={generation,recordId:record.id,offset,automatic,keepPaused,pending:true};
  archiveSeekRequest++;
  if(record.utc_first&&!record.utc_second){const instant=Date.parse(record.utc_first)/1000+offset;if(cameraDay(instant*1000)===$('archive-date').value){const position=eventSeconds(instant);setArchiveTimelinePosition(position);$('timeline-time').textContent=clock(position);}}
  const commit=(target)=>{
    if(generation!==playbackGeneration)return;
    recordPosition=records.findIndex(item=>item.id===record.id);if(recordPosition<0)return;
    archiveRecordId=record.id;target.playbackRate=Number($('playback-speed').value)||1;
    if(automatic&&!archivePlaybackIntent?.userPlay)target.muted=true;
    if(!(archivePlaybackIntent?.generation===generation?archivePlaybackIntent.keepPaused:keepPaused))target.play().catch(error=>{if(generation!==playbackGeneration)return;if(error.name==='NotAllowedError'){const wasMuted=target.muted;target.muted=true;updateArchiveControls();const prompt=()=>{if(generation===playbackGeneration)$('archive-status').textContent='Kliknij Odtwórz, aby rozpocząć odtwarzanie.';};if(wasMuted)prompt();else target.play().catch(prompt);}else if(error.name!=='AbortError')void diagnoseArchiveFailure(record,target.error||error,generation);});
    else {$('archive-status').textContent='';target.pause();}
    updateArchiveControls();warmArchiveNeighbours();
  };
  // Initial load and same-file seek use the existing element; no redundant reload.
  if(forceReload||mobileArchive()||!canBufferArchive()||!player.currentSrc||player.error||player.readyState<2||player.currentSrc.endsWith(source)){
    recordPosition=index;archiveRecordId=record.id;
    $('archive-status').textContent='Wczytywanie obrazu…';if(automatic)player.muted=true;
    if(!canBufferArchive()){const start=()=>{if(generation!==playbackGeneration)return;player.currentTime=offset;commit(player);};if(player.currentSrc?.endsWith(source)&&player.readyState>=1&&!player.error)start();else{clearArchiveBuffers();player.addEventListener('loadedmetadata',start,{once:true});player.src=source;}updateArchiveControls();return;}
    const same=!forceReload&&player.currentSrc?.endsWith(source)&&player.readyState>=1&&!player.error;
    if(mobileArchive())clearArchiveBuffers();
    const needsFrame=!same||player.readyState<2||player.seeking||Math.abs(player.currentTime-offset)>0.05;
    player.pause();
    const check=watchArchiveFrame(player,record,offset,generation,automatic,keepPaused,forceReload,commit,needsFrame);
    const start=()=>{if(generation!==playbackGeneration||!player.currentSrc?.endsWith(source))return;try{if(!mobileArchive()||Math.abs(player.currentTime-offset)>0.01)player.currentTime=offset;if(archivePlaybackIntent?.generation===generation)archivePlaybackIntent.seekStarted=true;}catch{}check();};
    if(same)start();
    else{clearArchiveBuffers();player.addEventListener('loadedmetadata',start,{once:true});player.preload='auto';if(forceReload){player.removeAttribute('src');player.load();}if(!mobileArchive()||forceReload||player.getAttribute('src')!==source||player.error)player.src=source;}
    updateArchiveControls();return;
  }
  // Do not change the active record or its actions until the replacement is ready.
  const muted=player.muted,volume=player.volume;player.pause();
  for(const id of archiveBuffers.keys())if(id!==record.id)disposeArchiveBuffer(id);
  const item=prepareArchiveBuffer(record,offset),target=item.video;
  $('archive-status').textContent='Przygotowywanie fragmentu…';
  let stopWatch,finished=false;
  const cleanup=()=>{stopWatch?.();for(const event of ['loadeddata','canplay','seeked'])target.removeEventListener(event,ready);target.removeEventListener('error',fail);};
  const cancel=()=>{if(finished)return;finished=true;cleanup();};
  const fail=()=>{if(finished)return;const error=target.error;cancel();archiveSwitch=null;disposeArchiveBuffer(record.id);$('archive-status').textContent='Nie udało się przygotować fragmentu. Poprzedni obraz pozostaje dostępny.';updateArchiveControls();if(error)void diagnoseArchiveFailure(record,error,generation);else{const index=records.findIndex(item=>item.id===record.id);if(index>=0)playRecord(index,offset,automatic,keepPaused,true);}};
  const ready=()=>{
    if(finished||generation!==playbackGeneration)return;
    if(target.readyState<2||target.seeking||Math.abs(target.currentTime-offset)>0.2)return;
    if(!records.some(item=>item.id===record.id)){fail();return;}
    cancel();archiveSwitch=null;archiveBuffers.delete(record.id);
    const focused=document.activeElement===player;
    player.removeAttribute('id');player.classList.add('archive-standby');player.pause();
    target.id='archive-player';target.classList.remove('archive-standby');archiveDigitalZoom.apply();target.removeAttribute('aria-hidden');target.tabIndex=0;target.setAttribute('aria-label','Odtwarzacz archiwum');target.volume=volume;target.muted=automatic||muted;
    player.removeAttribute('src');player.load();player.remove();if(focused)target.focus();
    const check=watchArchiveFrame(target,record,offset,generation,automatic,keepPaused,false,commit,false);check();
  };
  archiveSwitch={cancel,target:Date.parse(record.utc_first)/1000+offset,paused:keepPaused};updateArchiveControls();
  for(const event of ['loadeddata','canplay','seeked'])target.addEventListener(event,ready);target.addEventListener('error',fail);
  stopWatch=archiveLoadWatchdog(target,source,()=>{if(!target.error)ready();if(!finished)fail();});if(target.error)fail();else ready();
}
$('archive-calendar-panel').addEventListener('toggle',()=>{if($('archive-calendar-panel').open&&activeCamera){$('archive-month').value=$('archive-date').value.slice(0,7);loadCalendar();}});
$('archive-play').addEventListener('click',()=>{const player=$('archive-player'),record=records.find(item=>item.id===archiveRecordId);if(!record)return;archiveAutoRecovery=null;if(mobileArchive()&&archiveFrameWatch&&archivePlaybackIntent?.pending&&archivePlaybackIntent.generation===playbackGeneration&&!player.error){const intent=archivePlaybackIntent,generation=playbackGeneration;if(player.paused===false){intent.keepPaused=true;intent.userPlay=false;player.pause();return;}intent.keepPaused=false;intent.userPlay=true;player.play().catch(error=>{if(generation!==playbackGeneration)return;if(error.name==='NotAllowedError')$('archive-status').textContent=archiveMediaMessage(error);else if(error.name!=='AbortError')void diagnoseArchiveFailure(record,player.error||error,generation);});return;}if(player.error||player.readyState===0||archivePlaybackIntent?.pending&&archivePlaybackIntent.generation===playbackGeneration){const intent=archivePlaybackIntent;playRecord(records.indexOf(record),intent?.generation===playbackGeneration?intent.offset:Number.isFinite(player.currentTime)?player.currentTime:0,false,false,true);return;}if(player.paused!==false){const generation=playbackGeneration;player.play().catch(error=>{if(generation!==playbackGeneration)return;if(error.name==='NotAllowedError')$('archive-status').textContent=archiveMediaMessage(error);else if(error.name!=='AbortError')void diagnoseArchiveFailure(record,player.error||error,generation);});}else player.pause();});
$('archive-audio').addEventListener('click',()=>{const player=$('archive-player');player.muted=!player.muted;updateArchiveControls();});
$('archive-volume').addEventListener('input',event=>{const player=$('archive-player');player.volume=Number(event.target.value);player.muted=player.volume===0;updateArchiveControls();});
function toggleArchiveFullscreen(){const stage=$('archive-stage'),player=$('archive-player');try{if(document.fullscreenElement===stage||document.webkitFullscreenElement===stage){const exit=document.exitFullscreen||document.webkitExitFullscreen;Promise.resolve(exit.call(document)).catch(()=>notify('Nie udało się zamknąć pełnego ekranu.'));return;}const request=stage.requestFullscreen||stage.webkitRequestFullscreen;if(request){Promise.resolve(request.call(stage)).catch(()=>notify('Pełny ekran niedostępny.'));}else if(player.webkitEnterFullscreen)player.webkitEnterFullscreen();else notify('Pełny ekran niedostępny.');}catch{notify('Pełny ekran niedostępny.');}}
$('archive-fullscreen').addEventListener('click',toggleArchiveFullscreen);
$('archive-exit-fullscreen').addEventListener('click',toggleArchiveFullscreen);
$('archive-protect').addEventListener('click',async()=>{const record=records.find(item=>item.id===archiveRecordId),camera=activeCamera,date=$('archive-date').value,button=$('archive-protect');if(!record||!camera?.may_download||button.disabled)return;button.disabled=true;try{await api(`/api/recordings/${record.id}/protection`,record.protected?'DELETE':'POST',record.protected?null:{});if(camera===activeCamera&&date===$('archive-date').value){await loadArchive();if($('protected-panel').open)void refreshProtected();}}catch(e){if(camera===activeCamera&&date===$('archive-date').value)notify(e.message);}finally{button.disabled=false;}});
function bindArchiveMedia(video){
  const active=()=>video===$('archive-player');let coverageAdvance=-1;
  const advance=()=>{if(coverageAdvance===playbackGeneration)return;coverageAdvance=playbackGeneration;playNextRecording().catch(error=>notify(error.message,'error'));};
  video.addEventListener('click',()=>{if(active()&&archiveRecordId!==null)$('archive-play').click();});
  video.addEventListener('keydown',event=>{if(active()&&(event.key===' '||event.key==='Enter')){event.preventDefault();if(archiveRecordId!==null)$('archive-play').click();}});
  for(const event of ['play','pause','volumechange'])video.addEventListener(event,()=>{if(active())updateArchiveControls();});
  video.addEventListener('playing',()=>{if(active()&&!archiveSwitch){archiveAutoRecovery=null;if($('archive-playback-note').textContent.startsWith('Przygotowywanie zgodnego nagrania HEVC'))setArchiveNote('');$('archive-status').textContent='';updateArchiveControls();warmArchiveNeighbours();}});
  video.addEventListener('waiting',()=>{if(active()&&!archiveSwitch&&archiveRecordId!==null){$('archive-status').textContent='Buforowanie obrazu…';$('archive-detection-overlay').hidden=true;$('archive-object-overlay').hidden=true;}});
  video.addEventListener('seeking',()=>{if(active()){$('archive-detection-overlay').hidden=true;$('archive-object-overlay').hidden=true;}});
  video.addEventListener('error',()=>{if(active()&&!archiveSwitch&&archiveRecordId!==null){cancelArchiveFrameWatch();hideArchiveBoxes();const record=records.find(item=>item.id===archiveRecordId);if(record)void diagnoseArchiveFailure(record,video.error,playbackGeneration);}});
  video.addEventListener('ended',()=>{if(active()&&!archiveSwitch)advance();});
  video.addEventListener('seeked',()=>{if(active()&&archiveFrameReady(video))updateArchiveControls();});
  video.addEventListener('timeupdate',()=>{if(!active()||archiveScrubbing||!archiveFrameReady(video))return;
    const record=records[recordPosition];if(!record||!video.currentSrc||!record.utc_first||record.utc_second)return;
    if((record.indexed_duration>record.duration||video.duration>record.duration+2)&&video.currentTime>=record.duration){video.pause();hideArchiveBoxes();advance();return;}
    const instant=Date.parse(record.utc_first)+video.currentTime*1000;if(!Number.isFinite(instant)||cameraDay(instant)!==$('archive-date').value)return;drawDetectionOverlay(video,instant/1000);void drawArchiveObjects(video,instant);const position=eventSeconds(instant/1000);setArchiveTimelinePosition(position);$('timeline-time').textContent=clock(position);warmArchiveNeighbours();});
}
bindArchiveMedia($('archive-player'));
const archiveDigitalZoom=installDigitalZoom($('archive-stage'),()=>[$('archive-player'),$('archive-detection-overlay'),$('archive-object-overlay')],()=>archiveRecordId!==null&&$('motion-region-layer').hidden);
let motionRegion=null,motionGesture=null,motionSearchEpoch=0;
function resetMotionSearch(){
  motionSearchEpoch++;motionRegion=null;motionGesture=null;$('motion-region-layer').hidden=true;$('motion-region-box').hidden=true;$('motion-search-results').replaceChildren();$('motion-search-status').textContent='';$('motion-search-run').disabled=false;$('motion-search-cancel').disabled=true;
}
function motionImageRect(){
  const video=$('archive-player'),layer=$('motion-region-layer'),r=layer.getBoundingClientRect();
  if(!video.videoWidth||!video.videoHeight||!r.width||!r.height)return null;
  const scale=Math.min(r.width/video.videoWidth,r.height/video.videoHeight),width=video.videoWidth*scale,height=video.videoHeight*scale;
  return {left:r.left+(r.width-width)/2,top:r.top+(r.height-height)/2,width,height,layerLeft:r.left,layerTop:r.top};
}
function motionPoint(event,rect){return [Math.max(0,Math.min(1,(event.clientX-rect.left)/rect.width)),Math.max(0,Math.min(1,(event.clientY-rect.top)/rect.height))];}
function showMotionRegion(box,rect){const el=$('motion-region-box');el.hidden=false;el.style.left=rect.left-rect.layerLeft+box[0]*rect.width+'px';el.style.top=rect.top-rect.layerTop+box[1]*rect.height+'px';el.style.width=box[2]*rect.width+'px';el.style.height=box[3]*rect.height+'px';}
$('motion-region-select').addEventListener('click',()=>{
  const video=$('archive-player'),record=records.find(r=>r.id===archiveRecordId);
  if(!record||video.readyState<2||archiveSwitch){notify('Uruchom najpierw nagranie.');return;}
  resetMotionSearch();archiveDigitalZoom.reset();video.pause();$('motion-region-layer').hidden=false;
  $('motion-search-start').value=String(Math.max(0,Math.min(record.duration-1,Math.floor(video.currentTime*2)/2)));
  $('motion-search-duration').value=String(Math.min(120,Math.floor((record.duration-Number($('motion-search-start').value))*2)/2));
  $('motion-search-status').textContent='Przeciągnij myszą po obrazie.';
});
const motionLayer=$('motion-region-layer');
motionLayer.addEventListener('pointerdown',event=>{
  if(event.button!==0||event.isPrimary===false||motionGesture)return;const rect=motionImageRect();if(!rect)return;
  event.preventDefault();try{motionLayer.setPointerCapture(event.pointerId);}catch{return;}
  motionGesture={pointer:event.pointerId,rect,from:motionPoint(event,rect),rid:archiveRecordId};motionRegion=null;
});
function motionDrag(event){
  if(!motionGesture||event.pointerId!==motionGesture.pointer)return;
  const {rect,from}=motionGesture,to=motionPoint(event,rect),box=[Math.min(from[0],to[0]),Math.min(from[1],to[1]),Math.abs(to[0]-from[0]),Math.abs(to[1]-from[1])];
  showMotionRegion(box,rect);return box;
}
motionLayer.addEventListener('pointermove',motionDrag);
motionLayer.addEventListener('pointerup',event=>{
  const box=motionDrag(event);if(!box)return;const rid=motionGesture.rid;motionGesture=null;
  if(motionLayer.hasPointerCapture(event.pointerId))motionLayer.releasePointerCapture(event.pointerId);
  if(box[2]<.02||box[3]<.035||rid!==archiveRecordId){$('motion-region-box').hidden=true;$('motion-search-status').textContent='Wybierz większy obszar.';return;}
  motionRegion={rid,box};motionLayer.hidden=true;$('motion-search-status').textContent='Obszar zaznaczony. Ustaw zakres i kliknij Szukaj.';
});
for(const type of ['pointercancel','lostpointercapture'])motionLayer.addEventListener(type,()=>{if(motionGesture){motionGesture=null;$('motion-region-box').hidden=true;}});
$('motion-search-panel').addEventListener('toggle',()=>{if(!$('motion-search-panel').open)resetMotionSearch();});
// Split searches into small bounded requests; overlap adjacent windows so a
// transition exactly on a chunk boundary can still be observed.
function motionWindows(record,start,end){
  const result=[];
  for(let offset=start;end-offset>=1;){
    const duration=Math.min(120,end-offset);result.push({record,start:offset,duration});
    if(offset+duration>=end)break;
    if(result.length>=10000)throw new Error('Zbyt wiele odcinków. Wybierz krótszy zakres.');
    offset+=duration-0.5;
  }
  return result;
}
$('motion-search-cancel').addEventListener('click',()=>{
  motionSearchEpoch++;$('motion-search-run').disabled=false;$('motion-search-cancel').disabled=true;
  $('motion-search-status').textContent='Przerwano. Widoczne są częściowe wyniki; trwające żądanie może jeszcze zakończyć się na serwerze.';
});
$('motion-search-run').addEventListener('click',async()=>{
  const record=records.find(r=>r.id===archiveRecordId),camera=activeCamera,button=$('motion-search-run');
  if(!record||!motionRegion||motionRegion.rid!==record.id){notify('Zaznacz obszar w bieżącym nagraniu.');return;}
  const start=Number($('motion-search-start').value),duration=Number($('motion-search-duration').value),day=$('motion-search-scope').value==='day';
  if(!day&&(!Number.isFinite(start)||!Number.isFinite(duration)||start<0||duration<1||start+duration>record.duration+.000001)){notify('Nieprawidłowy zakres w bieżącym pliku.');return;}
  const selected=day?records.slice():[record],windows=[],box=motionRegion.box.slice();let skipped=0;
  try{for(const r of selected){if(!Number.isFinite(r.duration)||r.duration<1){skipped++;continue;}windows.push(...motionWindows(r,day?0:start,day?r.duration:start+duration));if(windows.length>10000)throw new Error('Zbyt wiele odcinków. Wybierz krótszy zakres.');}}catch(error){notify(error.message);return;}
  if(!windows.length){notify('Brak odcinków możliwych do analizy.');return;}
  const epoch=++motionSearchEpoch;button.disabled=true;$('motion-search-cancel').disabled=false;$('motion-search-results').replaceChildren();
  const current=()=>epoch===motionSearchEpoch&&camera===activeCamera&&!$('archive-view').hidden;
  let hits=0,failed=0;const lastEnd=new Map();
  try{
    for(let i=0;i<windows.length;i++){
      if(!current())return;const part=windows[i];
      $('motion-search-status').textContent=`Metadane ${i+1}/${windows.length} · wyniki ${hits} · błędy ${failed}`;
      let data;
      try{data=await api(`/api/recordings/${part.record.id}/motion-search`,'POST',{box,start:part.start,duration:part.duration});}
      catch(error){if(!current())return;if([401,403,429].includes(error.status))throw error;failed++;continue;}
      if(!current())return;
      if(data.sample_count===0){skipped++;continue;}
      for(const hit of data.hits){
        if(hit.end<=(lastEnd.get(part.record.id)??-1))continue;lastEnd.set(part.record.id,hit.end);hits++;
        // Keep the browser bounded even for a very busy day.
        if(hits>1000)continue;
        const go=element('button',`${part.record.local_time||'Nagranie '+part.record.id} · obiekt ${hit.start.toFixed(1)}–${hit.end.toFixed(1)} s`);go.type='button';
        go.addEventListener('click',()=>{const index=records.findIndex(r=>r.id===part.record.id);if(index>=0&&camera===activeCamera)playRecord(index,hit.start);});$('motion-search-results').append(go);
      }
    }
    if(current())$('motion-search-status').textContent=`Zakończono: ${hits} trafień, ${failed} nieprzeanalizowanych odcinków, ${skipped} pominiętych plików.`+(hits>1000?' Pokazano pierwsze 1000 trafień.':'')+' Brak metadanych nie oznacza braku ruchu.';
  }catch(error){if(current())$('motion-search-status').textContent='Analiza niepełna: '+error.message;}
  finally{if(current()){button.disabled=false;$('motion-search-cancel').disabled=true;}}
});
let archiveClockZone=null,archiveDayFormatter=null,archiveSecondsFormatter=null;
function archiveClockFormatters(){if(archiveClockZone!==me.timezone){archiveClockZone=me.timezone;archiveDayFormatter=new Intl.DateTimeFormat('en-GB',{timeZone:me.timezone,year:'numeric',month:'2-digit',day:'2-digit'});archiveSecondsFormatter=new Intl.DateTimeFormat('en-GB',{timeZone:me.timezone,hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'});}}
function cameraDay(at=Date.now()){
  archiveClockFormatters();const parts=archiveDayFormatter.formatToParts(new Date(at));
  const value=(type)=>parts.find(part=>part.type===type).value;
  return `${value('year')}-${value('month')}-${value('day')}`;
}
function seconds(text){const parts=text.split('T'),t=parts[1].split(':').map(Number);const offset=parts[0]<$('archive-date').value?-86400:parts[0]>$('archive-date').value?86400:0;return offset+t[0]*3600+t[1]*60+t[2];}
function clock(value){const n=Math.max(0,Math.min(86399,Number(value)));return [Math.floor(n/3600),Math.floor(n%3600/60),n%60].map(x=>String(x).padStart(2,'0')).join(':');}
function clearTimelineSelection(){timelineSelection=null;$('timeline-selection').textContent='';}
function rememberTimelineSelection(position){
  timelineSelection={date:$('archive-date').value,position:Number(position),fold:$('timeline-fold').value};
  $('timeline-selection').textContent='Zaznaczono: '+timelineSelection.date+' '+clock(timelineSelection.position);
}
async function timelineMatch(value,allowManualAmbiguous=false){
  const date=$('archive-date').value,fold=$('timeline-fold').value;
  const result=await api('/api/time/resolve','POST',{local:date+'T'+clock(value),fold:fold===''?null:Number(fold)});
  const instant=Date.parse(result.utc)/1000;
  if(!Number.isFinite(instant))throw new Error('Nieprawidłowy czas osi.');
  const index=recordIndexAt(records,instant);
  if(index<0)return null;
  if(records[index].utc_second){if(allowManualAmbiguous)return {index,offset:0,ambiguous:true};throw new Error('Starsze nagranie ma niejednoznaczny czas i nie da się ustalić jego wystąpienia.');}
  return {index,offset:instant-Date.parse(records[index].utc_first)/1000};
}
function timelineSpans(record){
  const parts=$('archive-date').value.split('-').map(Number),day=Date.UTC(parts[0],parts[1]-1,parts[2])/1000;
  if(timelineFormatterZone!==me.timezone){timelineFormatterZone=me.timezone;timelineFormatter=new Intl.DateTimeFormat('en-GB',{timeZone:me.timezone,year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'});}
  function offset(instant){
    const fields=timelineFormatter.formatToParts(new Date(instant*1000));const get=name=>Number(fields.find(field=>field.type===name).value);
    return Date.UTC(get('year'),get('month')-1,get('day'),get('hour'),get('minute'),get('second'))/1000-Math.floor(instant);
  }
  const spans=[];
  for(const timestamp of [record.utc_first,record.utc_second]){
    if(!timestamp)continue;
    let start=Date.parse(timestamp)/1000,end=Math.min(start+Number(record.duration),record.coverage_as_of??Infinity);
    if(!Number.isFinite(start)||!Number.isFinite(end)||end<=start)continue;
    while(start<end){
      const current=offset(start),last=offset(Math.max(start,end-0.001));let boundary=end;
      if(current!==last){
        let low=start,high=end;
        while(high-low>0.001){const mid=(low+high)/2;if(offset(mid)===current)low=mid;else high=mid;}
        boundary=high;
      }
      const left=Math.max(0,start+current-day),right=Math.min(86400,boundary+current-day);
      if(right>left)spans.push([left,right]);
      start=boundary;
    }
  }
  return spans;
}
function archiveWindow(position){return Math.min(64800,Math.max(0,Math.floor(Number(position)/21600)*21600));}
let archiveWindowStart=0,archiveTimelineValue=0,archiveNativeKinds=new Set(),archiveCapabilityGeneration=0;
function syncArchiveEventKinds(){
  // Positive capability evidence is tied to the current camera configuration.
  // Actual historical events remain visible even after a camera is replaced.
  const filter=$('event-filter');
  for(const kind of ['face','plate']){
    const visible=archiveNativeKinds.has(kind)||eventMarkers.some(event=>event.type===kind);
    $('archive-legend-'+kind).hidden=!visible;
    const option=$('archive-filter-'+kind);option.hidden=!visible;option.disabled=!visible;
    if(!visible&&filter.value===kind)filter.value='all';
  }
}
function syncArchivePlayhead(position){
  const value=Math.max(0,Math.min(86399,Math.floor(Number(position)||0)));
  archiveTimelineValue=value;
  const range=$('timeline-position'),start=archiveWindow(value),end=start+21599;
  const changed=Number(range.min)!==start||Number(range.max)!==end;
  archiveWindowStart=start;range.min=String(start);range.max=String(end);range.value=String(value);
  range.setAttribute('aria-label','Oś czasu nagrań '+clock(start).slice(0,5)+' - '+(start+21600===86400?'24:00':clock(start+21600).slice(0,5)));
  return changed;
}
function setArchiveTimelinePosition(position){if(syncArchivePlayhead(position))renderTimeline();}
function renderTimeline(){
  const mobile=mobileArchive(),start=archiveWindowStart,width=21600,end=start+width,track=$('timeline-track');
  syncArchiveEventKinds();
  const spans=records.flatMap(timelineSpans).sort((a,b)=>a[0]-b[0]);const merged=[];for(const span of spans){const last=merged[merged.length-1];if(last&&span[0]<=last[1]+0.01)last[1]=Math.max(last[1],span[1]);else merged.push(span.slice());}
  const protectedSpans=mobile?[]:records.filter(r=>r.protected).flatMap(timelineSpans);
  const selected=$('event-filter').value;
  track.replaceChildren();
  Array.from($('archive-ruler').children).forEach((node,i)=>{const sec=start+i*width/4;node.textContent=sec===86400?'24:00':clock(sec).slice(0,5);});
  function blockSpan(kind,a,b){a=Math.max(a,start);b=Math.min(b,end);if(b<=a)return;const block=element('span',null,kind);block.style.left=((a-start)/width*100)+'%';block.style.width=((b-a)/width*100)+'%';track.append(block);}
  for(const [a,b] of merged)blockSpan('timeline-segment',a,b);
  for(const [a,b] of protectedSpans)blockSpan('timeline-protected',a,b);
  // Multiple events at the same visible pixel/type need only one marker.
  // The full event objects remain available in the paginated list and overlays.
  const pixels=track.clientWidth>0?Math.ceil(track.clientWidth):1200;
  const bins=new Map();
  if(!mobile)for(const event of eventMarkers){
    if(selected!=='all'&&event.type!==selected)continue;
    const position=archiveEventPosition(event);
    if(position<start||position>=end)continue;
    const key=event.type+'|'+Math.floor((position-start)*pixels/width);
    const bin=bins.get(key);
    if(bin)bin.count++;else bins.set(key,{event,position,count:1});
  }
  for(const {event,position,count} of bins.values()){
    const marker=element('span',null,'timeline-event');marker.style.left=((position-start)/width*100)+'%';marker.title=event.type+(count>1?' ('+count+' zdarzeń)':'');marker.dataset.kind=event.type;track.append(marker);
  }
  $('archive-window').value=String(archiveWindowStart);
  if(records.some(r=>r.utc_second))notify('Uwaga: część nagrań ma niejednoznaczną godzinę po zmianie czasu.');
}
function eventSeconds(timestamp){archiveClockFormatters();const pieces=archiveSecondsFormatter.formatToParts(new Date(timestamp*1000));const get=(type)=>Number(pieces.find(p=>p.type===type).value);return get('hour')*3600+get('minute')*60+get('second');}
function archiveEventPosition(event){
  const timestamp=event.day_timestamp??event.timestamp,zone=me.timezone;
  let value=archiveEventPositions.get(event);
  if(!value||value.zone!==zone||value.timestamp!==timestamp){value={zone,timestamp,position:eventSeconds(timestamp)};archiveEventPositions.set(event,value);}
  return value.position;
}
const removedDetection=kind=>['package','line_cross','intrusion','abandoned'].includes(kind);
const eventLabels={motion:'Ruch',person:'Człowiek',vehicle:'Pojazd',animal:'Zwierzę',face:'Twarz',plate:'Tablica rejestracyjna',visitor:'Dzwonek',tamper:'Sabotaż'};
function eventLabel(kind){return eventLabels[kind]||({line_cross:'Przekroczenie linii',intrusion:'Wtargnięcie',abandoned:'Pozostawiony przedmiot',plate:'Tablica rejestracyjna',object:'Obiekt'})[kind]||kind;}
function seekToEvent(event){
  const position=eventSeconds(event.day_timestamp??event.timestamp),fold=event.fold===0||event.fold===1?String(event.fold):'';
  timelineRequestGeneration++;clearTimeout(previewTimer);$('timeline-preview').hidden=true;
  $('timeline-fold').value=fold;setArchiveTimelinePosition(position);$('timeline-time').textContent=clock(position);rememberTimelineSelection(position);
  const instant=event.day_timestamp??event.timestamp;
  const index=recordIndexAt(records,instant,true);
  if(index>=0){if(!removedDetection(event.type)&&event.box&&!eventMarkers.some(e=>e.id===event.id))eventMarkers=[...eventMarkers,event];playRecord(index,instant-Date.parse(records[index].utc_first)/1000);}else notify('Brak jednoznacznego nagrania dla tego zdarzenia.');
}
function renderEvents(){
  const area=$('events');area.replaceChildren();const selected=$('event-filter').value;
  const filtered=eventMarkers.filter(e=>selected==='all'||e.type===selected);
  const pages=Math.max(1,Math.ceil(filtered.length/ARCHIVE_EVENT_LIST_PAGE));
  archiveEventPage=Math.max(0,Math.min(pages-1,archiveEventPage));
  const offset=archiveEventPage*ARCHIVE_EVENT_LIST_PAGE;
  for(const event of filtered.slice(offset,offset+ARCHIVE_EVENT_LIST_PAGE)){
    const fold=event.fold===0||event.fold===1?String(event.fold):'';
    const suffix=fold===''?'':` (${Number(fold)+1}. wystąpienie)`;
    const duration=event.ended_at!=null?` · ${Math.max(0,event.ended_at-event.timestamp)} s`:'';
    const button=element('button',clock(archiveEventPosition(event))+suffix+' - '+eventLabel(event.type)+duration+(event.zone?' · '+event.zone:''));
    button.addEventListener('click',()=>seekToEvent(event));area.append(button);
  }
  if(pages>1){
    const navigation=element('div',null,'timeline-actions');
    const previous=element('button','Poprzednie');previous.disabled=archiveEventPage===0;
    previous.addEventListener('click',()=>{archiveEventPage--;renderEvents();});
    const next=element('button','Kolejne');next.disabled=archiveEventPage===pages-1;
    next.addEventListener('click',()=>{archiveEventPage++;renderEvents();});
    navigation.append(previous,element('span',(offset+1)+' - '+Math.min(filtered.length,offset+ARCHIVE_EVENT_LIST_PAGE)+' / '+filtered.length),next);area.append(navigation);
  }
}
// A box belongs to a single observation, never the whole event duration.
// Render only close to that observation and align to the actual contained video.
let boxEventSource=null,boxEvents=[];
function drawDetectionOverlay(video,instant){
  const overlay=$('archive-detection-overlay');if(!overlay)return;overlay.hidden=true;overlay.replaceChildren();if(mobileArchive())return;
  if(video===$('archive-player')&&!archiveFrameReady(video))return;
  if(!video.videoWidth||!video.videoHeight||!video.clientWidth||!video.clientHeight||!Number.isFinite(instant))return;
  if(boxEventSource!==eventMarkers){boxEventSource=eventMarkers;boxEvents=eventMarkers.filter(e=>['reolink','camera-plate'].includes(e.source)&&Array.isArray(e.box)&&e.box.length===4);}
  const observed=boxEvents.filter(e=>Math.abs(e.timestamp-instant)<=0.5);
  if(!observed.length)return;
  const scale=Math.min(video.clientWidth/video.videoWidth,video.clientHeight/video.videoHeight),w=video.videoWidth*scale,h=video.videoHeight*scale;
  const x=(video.clientWidth-w)/2,y=(video.clientHeight-h)/2;
  for(const e of observed){const [bx,by,bw,bh]=e.box;if(![bx,by,bw,bh].every(Number.isFinite)||bx<0||by<0||bw<=0||bh<=0||bx+bw>1.000001||by+bh>1.000001)continue;
    const box=element('span',null,'detection-box');box.dataset.kind=e.type;box.style.left=(x+bx*w)+'px';box.style.top=(y+by*h)+'px';box.style.width=(bw*w)+'px';box.style.height=(bh*h)+'px';overlay.append(box);}
  overlay.hidden=!overlay.children.length;
}
// Use only observed camera coordinates, never generated boxes. Keep trails session-local.
function paintNativeObjects(overlay,video,frame,tracks=null){
  if(!overlay)return;overlay.hidden=true;let used=0;
  const reuse=(kind)=>{let node=overlay.children[used];if(!node||node.className!==kind){const fresh=element('span',null,kind);if(node)node.replaceWith(fresh);else overlay.append(fresh);node=fresh;}used++;return node;};
  if(!frame||!video?.videoWidth||!video.videoHeight||!video.clientWidth||!video.clientHeight){overlay.replaceChildren();return;}
  const scale=Math.min(video.clientWidth/video.videoWidth,video.clientHeight/video.videoHeight),w=video.videoWidth*scale,h=video.videoHeight*scale,x=(video.clientWidth-w)/2,y=(video.clientHeight-h)/2;
  if(tracks&&tracks.session!==frame.session){tracks.session=frame.session;tracks.paths.clear();}
  const seen=new Set();
  for(const obj of frame.objects||[]){if(removedDetection(obj.kind))continue;const b=obj.box;if(!Array.isArray(b)||b.length!==4||!b.every(Number.isFinite))continue;const [bx,by,bw,bh]=b;if(bx<0||by<0||bw<=0||bh<=0||bx+bw>1.000001||by+bh>1.000001)continue;
    const box=reuse('detection-box');box.dataset.kind=obj.kind;Object.assign(box.style,{left:(x+bx*w)+'px',top:(y+by*h)+'px',width:bw*w+'px',height:bh*h+'px'});seen.add(obj.id);
    if(tracks&&obj.tracked!==false){let path=tracks.paths.get(obj.id)||[];if(path.length&&frame.stamp_ms-path[path.length-1].t>3000)path=[];if(!path.length||path[path.length-1].t<frame.stamp_ms)path.push({t:frame.stamp_ms,x:bx+bw/2,y:by+bh/2});path=path.slice(-12);tracks.paths.set(obj.id,path);for(const point of path){const dot=reuse('native-track-dot');dot.style.left=(x+point.x*w)+'px';dot.style.top=(y+point.y*h)+'px';}}
  }
  if(tracks)for(const key of tracks.paths.keys())if(!seen.has(key))tracks.paths.delete(key);
  while(overlay.children.length>used)overlay.lastElementChild.remove();
  overlay.hidden=!used;
}
// Approximate alignment using the local MSE buffer and server receipt clock.
// No camera-to-screen clock is established by RTSP; never invent coordinates
// or pretend this is frame-exact. Wait for an observation close to the target.
function alignedLiveObservation(state,video,frame){
  if(!video)return null;
  if(frame&&Number.isFinite(frame.received_ms)&&Number.isFinite(frame.sampled_at_ms)){
    if(state.bufferSession!==frame.session){state.bufferSession=frame.session;state.buffer=[];state.paths.clear();}
    state.serverAt=frame.sampled_at_ms;state.sampleTick=performance.now();
    if(!state.buffer.some(item=>item.received_ms===frame.received_ms&&item.stamp_ms===frame.stamp_ms))state.buffer.push(frame);
  }
  if(!Number.isFinite(state.serverAt)||performance.now()-state.sampleTick>3000)return null;
  const now=state.serverAt+performance.now()-state.sampleTick;
  state.buffer=state.buffer.filter(item=>item.received_ms>=now-21000&&item.received_ms<=now+1000).slice(-48);
  if(video.paused||video.seeking||video.readyState<3)return null;
  const diagnostics=liveDiagnostics(video,null,0),gap=diagnostics.ahead;
  if(!Number.isFinite(gap)||gap>18||!Number.isFinite(diagnostics.gap)||diagnostics.gap-gap>0.01)return null;
  const target=now-gap*1000;
  const match=state.buffer.filter(item=>item.received_ms<=target+300&&item.received_ms>=target-1200).sort((a,b)=>b.received_ms-a.received_ms)[0];
  return match||null;
}
let nativePollBusy=false,nativeExpiry=null;const nativeTracks=new Map();
async function pollNativeObjects(){
  if(mobileArchive()||nativePollBusy||!me||document.hidden||$('camera-view').hidden)return;
  nativePollBusy=true;
  const owner=me;
  let frames={};
  try{
    const result=await api('/api/metadata/live','GET',null,3000);
    frames=result.cameras||{};
  }catch(error){}finally{nativePollBusy=false;}
  if(me!==owner||document.hidden||$('camera-view').hidden){nativeTracks.clear();return;}
  // Expire the overlay independently of the next response.
  clearTimeout(nativeExpiry);
  nativeExpiry=setTimeout(()=>{
    for(const state of nativeTracks.values()){
      if(state.player.sunhillOverlay)state.player.sunhillOverlay.hidden=true;
    }
  },3000);
  const visible=new Set();for(const card of $('cameras').querySelectorAll('.camera')){const id=card.dataset.cameraId;visible.add(id);const player=card.querySelector('video-stream');if(!player?.sunhillOverlay)continue;const frame=frames[id]||null;if(!nativeTracks.has(id)||nativeTracks.get(id).player!==player)nativeTracks.set(id,{session:null,paths:new Map(),player,buffer:[]});const state=nativeTracks.get(id);const aligned=alignedLiveObservation(state,player.video,frame);paintNativeObjects(player.sunhillOverlay,player.video,aligned,state);}
  for(const id of nativeTracks.keys())if(!visible.has(id))nativeTracks.delete(id);
}
setInterval(pollNativeObjects,500);
// Keep explicit empty observations: never extend a box across a known clear.
function archiveObservation(frames,instant){
  let before=null,after=null;
  for(const frame of frames){
    if(frame.stamp_ms<=instant){if(!before||frame.stamp_ms>before.stamp_ms)before=frame;}
    else if(!after||frame.stamp_ms<after.stamp_ms)after=frame;
  }
  if(before&&instant-before.stamp_ms<=1200){
    if(!before.objects?.length)return before;
    if(after?.objects?.length&&after.session===before.session&&after.stamp_ms-instant<=600&&after.stamp_ms-instant<instant-before.stamp_ms)return after;
    return before;
  }
  // No valid earlier observation: retain the old 600 ms look-ahead only
  // when there is no explicit preceding clear or incompatible session.
  return after&&after.stamp_ms-instant<=600&&(!before||(before.objects?.length&&before.session===after.session))?after:null;
}
function mergeArchiveObservations(previous,frames,instant){
  const byStamp=new Map();for(const f of [...previous,...frames])if(Math.abs(f.stamp_ms-instant)<=7000)byStamp.set(f.stamp_ms,f);
  return [...byStamp.values()].sort((a,b)=>a.stamp_ms-b.stamp_ms).slice(-384);
}
let nativeArchiveCache={camera:null,at:0,frames:[]},nativeArchivePending=null;
async function drawArchiveObjects(video,instant){
  const overlay=$('archive-object-overlay');if(!overlay||!activeCamera)return;if(mobileArchive()||!detectionBoxesVisible){overlay.hidden=true;nativeArchivePending?.controller?.abort();return;}if(!archiveFrameReady(video)){overlay.hidden=true;return;}
  const cid=activeCamera.id,gen=playbackGeneration;
  if(nativeArchiveCache.camera!==cid||nativeArchiveCache.gen!==gen)nativeArchiveCache={camera:cid,gen,at:NaN,frames:[]};
  const paint=()=>{if(!me||!detectionBoxesVisible||activeCamera?.id!==cid||gen!==playbackGeneration||$('archive-view').hidden||!archiveFrameReady(video))return;
    const record=records[recordPosition],now=record?Date.parse(record.utc_first)+video.currentTime*1000:NaN;if(Number.isFinite(now))paintNativeObjects(overlay,video,archiveObservation(nativeArchiveCache.frames,now));};
  paint();
  if(!Number.isFinite(nativeArchiveCache.at)||Math.abs(nativeArchiveCache.at-instant)>2000){
    if(nativeArchivePending?.gen===gen&&nativeArchivePending.cid===cid)return;
    if(performance.now()<(nativeArchiveCache.retryAt||0))return;
    nativeArchivePending?.controller?.abort();
    const pending={gen,cid,controller:typeof AbortController==='function'?new AbortController():null};nativeArchivePending=pending;
    const timeout=pending.controller?setTimeout(()=>pending.controller.abort(),5000):null;
    try{const result=await api(`/api/cameras/${cid}/metadata-history?at_ms=${Math.round(instant)}`,'GET',null,0,pending.controller?.signal);if(activeCamera?.id!==cid||gen!==playbackGeneration||$('archive-view').hidden)return;nativeArchiveCache={camera:cid,gen,at:instant,frames:mergeArchiveObservations(nativeArchiveCache.frames,result.frames||[],instant)};}
    catch(error){if(nativeArchiveCache.camera===cid&&nativeArchiveCache.gen===gen)nativeArchiveCache.retryAt=performance.now()+1000;return;}
    finally{if(timeout!==null)clearTimeout(timeout);if(nativeArchivePending===pending)nativeArchivePending=null;}
    paint();
  }
}
function firmwareSettingsPanel(camera){
  const panel=element('details'),status=element('p'),endpoint=`/api/cameras/${camera.id}/firmware`;
  panel.append(element('summary','Aktualizacja firmware kamery'),element('p','Używaj wyłącznie pliku i SHA-256 z zaufanego źródła producenta. Porównaj model i rewizję. Nie odłączaj zasilania. Przy utracie odpowiedzi nie ponawiaj automatycznie.'));
  const read=element('button','Odczytaj tożsamość kamery');read.type='button';
  const fields=['Manufacturer','Model','HardwareId'].map(k=>[k,labeledInput(k,'text','')]);
  const hash=labeledInput('SHA-256 producenta','text',''),targetVersion=labeledInput('Oczekiwana wersja firmware (dokładna)','text','');const file=element('input');file.type='file';const send=element('button','Wyślij firmware');send.type='button';send.disabled=true;
  let verified=null,busy=false;
  read.onclick=async()=>{if(busy)return;busy=true;send.disabled=true;verified=null;try{const data=await api(endpoint);verified=data;for(const [k,f] of fields)f.input.value=data[k]||'';status.textContent='Aktualna wersja: '+data.FirmwareVersion+'; porównaj dane z dokumentacją producenta.';send.disabled=false;}catch(error){status.textContent=error.message;}finally{busy=false;}};
  send.onclick=async()=>{if(busy||!verified)return;const selected=file.files?.[0],sha=hash.input.value.trim(),version=targetVersion.input.value.trim();const expected=Object.fromEntries(fields.map(([k,f])=>[k,f.input.value.trim()]));
    if(!selected||selected.size<1||selected.size>128*1024*1024||!version||version.length>256||version===verified.FirmwareVersion||!(/^[0-9a-fA-F]{64}$/).test(sha)||fields.some(([k])=>expected[k]!==verified[k])){status.textContent='Sprawdź plik, SHA-256, tożsamość sprzętu i nową wersję firmware.';return;}
    if(!window.confirm('Potwierdzasz zgodność firmware z modelem i rewizją kamery '+camera.name+'? Aktualizacja może przerwać nagrywanie.'))return;
    busy=true;send.disabled=read.disabled=true;status.textContent='Przesyłanie i weryfikacja. Nie odłączaj kamery.';
    try{const params=new URLSearchParams({...expected,sha256:sha,confirm:'yes'});const response=await fetch(endpoint+'?'+params,{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/octet-stream','X-CSRF-Token':cookie('sunhill_csrf')},body:selected});const result=await response.json();if(!response.ok||!result.uploaded)throw new Error(result.error||'Brak potwierdzenia');status.textContent='Kamera potwierdziła upload. Oczekiwanie na wersję '+version+'; nie odłączaj zasilania.';
      const deadline=Date.now()+180000;let confirmed=false;
      while(panel.isConnected&&Date.now()<deadline){
        await new Promise(resolve=>setTimeout(resolve,5000));if(!panel.isConnected)break;
        let found;try{found=await api(endpoint);}catch(error){continue;}
        if(fields.some(([key])=>found[key]!==expected[key]))throw new Error('Tożsamość kamery zmieniła się po uploadzie.');
        if(found.FirmwareVersion===version){confirmed=true;status.textContent='Potwierdzona nowa wersja: '+version;break;}
        status.textContent='Odczytana wersja: '+found.FirmwareVersion+'; oczekiwana: '+version+'.';
      }
      if(!confirmed&&panel.isConnected)status.textContent='Upload potwierdzony, lecz nowa wersja niepotwierdzona. Nie ponawiaj automatycznie.';}catch(error){status.textContent=error.message+' Nie ponawiaj bez sprawdzenia kamery.';}finally{busy=false;read.disabled=false;verified=null;}
  };
  panel.append(read,...fields.map(([,f])=>f.label),hash.label,targetVersion.label,file,send,status);return panel;
}
function metadataSettingsPanel(camera){
  const panel=element('details');panel.hidden=true;panel.append(element('summary','Metadane kamery'));const status=element('p'),fields=element('div');panel.append(status,fields);
  const endpoint=`/api/cameras/${camera.id}/metadata-settings`;
  async function load(){try{const cfg=await api(endpoint);panel.hidden=!cfg.supported?.includes('boxes');if(panel.hidden)return;fields.replaceChildren();const enabled=element('input');enabled.type='checkbox';enabled.checked=cfg.enabled;const label=element('label','Zapisuj współrzędne przekazywane przez kamerę','inline');label.prepend(enabled);const save=element('button','Zapisz');save.type='button';save.onclick=async()=>{try{await api(endpoint,'PATCH',{enabled:enabled.checked,rules:[]});status.textContent='Zapisano.';}catch(error){status.textContent=error.message;}};fields.append(label,save);status.textContent='Wyłącznie dane kamery.';}catch(error){panel.hidden=true;}}
  void load();panel.addEventListener('toggle',()=>{if(panel.open)void load();});return panel;
}
$('database-refresh').addEventListener('click',async()=>{try{const d=await api('/api/settings/database');$('database-status').textContent=`MariaDB / InnoDB · ~${(d.bytes/1e6).toFixed(1)} MB · Nagrania ${d.recordings} · Zdarzenia ${d.events}`;}catch(error){$('database-status').textContent=error.message;}});
for(const [id,operation] of [['database-check','quick_check'],['database-optimize','optimize']])$(id).addEventListener('click',async()=>{const status=$('database-maintenance-status');$('database-check').disabled=$('database-optimize').disabled=true;status.textContent='Trwa operacja bazy…';try{const result=await api('/api/settings/database/maintenance','POST',{operation});status.textContent=result.ok?(operation==='quick_check'?'Kontrola integralności: OK.':'Optymalizacja statystyk zakończona.'):'Kontrola integralności wykazała nieprawidłowości.';}catch(error){status.textContent=error.message;}finally{$('database-check').disabled=$('database-optimize').disabled=false;}});
function eventSettingsPanel(camera){
  const panel=element('details');panel.hidden=true;panel.append(element('summary','Detekcja i zdarzenia AI'));
  const status=element('p','Odczyt ustawień…'),fields=element('div');panel.append(status,fields);let busy=false;
  const endpoint=`/api/cameras/${camera.id}/event-settings`;
  async function load(){if(busy)return;busy=true;try{const cfg=await api(endpoint);panel.hidden=!cfg.supported?.length;if(panel.hidden)return;fields.replaceChildren();const enabled=element('input');enabled.type='checkbox';enabled.checked=cfg.enabled;const label=element('label','Rejestruj zdarzenia kamery','inline');label.prepend(enabled);fields.append(label);
    const types=[];for(const [value,title] of Object.entries(eventLabels)){if(!cfg.supported?.includes(value))continue;const check=element('input');check.type='checkbox';check.checked=true;check.disabled=true;const l=element('label',title,'inline');l.prepend(check);fields.append(l);types.push([value,check]);}
    fields.append(element('p','Wyłącznie potwierdzone zdarzenia kamery. Metadane pozostają wraz z dostępnymi nagraniami.'));
    const save=element('button','Zapisz ustawienia zdarzeń');save.type='button';save.addEventListener('click',async()=>{if(busy)return;busy=true;save.disabled=true;try{await api(endpoint,'PATCH',{enabled:enabled.checked,types:types.map(x=>x[0])});status.textContent='Zapisano. Zmiany zostaną zastosowane w tle.';}catch(error){status.textContent=error.message;}finally{busy=false;save.disabled=false;}});const refresh=element('button','Odśwież status');refresh.type='button';refresh.addEventListener('click',load);fields.append(save,refresh);
    const st=cfg.status;status.textContent=!cfg.enabled?'Rejestracja wyłączona.':st?`${st.state==='active'&&Date.now()/1000-st.checked_at<90?'Połączono':'Brak aktualnego połączenia'} · ${st.transport||'wykrywanie'} · ${new Date(st.checked_at*1000).toLocaleString()}`:'Oczekiwanie na wykrycie obsługi.';
  }catch(error){status.textContent=error.message;}finally{busy=false;}}
  void load();panel.addEventListener('toggle',()=>{if(panel.open)void load();});return panel;
}
$('event-filter').addEventListener('change',()=>{archiveEventPage=0;renderEvents();renderTimeline();});
let backupRefreshPending=false;
async function refreshBackup(){
  if(backupRefreshPending||document.hidden||mobileArchive()||!me||me.role!=='admin'||$('admin-view').hidden||$('backup-admin').hidden)return;
  backupRefreshPending=true;const owner=me;let data;try{data=await api('/api/settings/backup');}finally{backupRefreshPending=false;}
  if(mobileArchive()||me!==owner||!me||me.role!=='admin'||$('admin-view').hidden||$('backup-admin').hidden)return;
  $('backup-token-status').textContent=data.enabled?'API aktywne':'API wyłączone - utwórz token';
}
$('backup-token-create')?.addEventListener('click',async()=>{if(!window.confirm('Utworzyć token? Poprzedni token zostanie unieważniony.'))return;try{const data=await api('/api/settings/backup/token','POST',{});$('backup-token').value=data.token;$('backup-token').type='password';await refreshBackup();}catch(e){notify(e.message,'error');}});
$('backup-token-revoke')?.addEventListener('click',async()=>{if(!window.confirm('Unieważnić token? Przyjęte zlecenia będą kontynuowane.'))return;try{await api('/api/settings/backup/token','DELETE');$('backup-token').value='';await refreshBackup();}catch(e){notify(e.message,'error');}});
$('backup-token-show')?.addEventListener('click',()=>{$('backup-token').type=$('backup-token').type==='password'?'text':'password';});
$('event-token-create').addEventListener('click',async()=>{if(!window.confirm('Utworzenie tokenu unieważni poprzedni. Kontynuować?'))return;try{const result=await api('/api/integrations/events/token','POST',{});$('event-token').value=result.token;notify('Token pokazany tylko teraz. Skopiuj go w bezpieczne miejsce.');}catch(error){notify(error.message,'error');}});
$('event-token-revoke').addEventListener('click',async()=>{if(!window.confirm('Unieważnić token zdarzeń?'))return;try{await api('/api/integrations/events/token','DELETE');$('event-token').value='';notify('Token unieważniony.');}catch(error){notify(error.message,'error');}});
let previewTimer=null;
function archiveTimelineInput(event){
  const position=Number(event.target.value),camera=activeCamera,generation=archiveLoadGeneration,request=++timelineRequestGeneration;
  archiveScrubbing=true;setArchiveTimelinePosition(position);rememberTimelineSelection(position);
  $('timeline-time').textContent=clock(position);clearTimeout(previewTimer);$('timeline-preview').hidden=true;
  if(mobileArchive())return;
  previewTimer=setTimeout(async()=>{
    try{
      const match=await timelineMatch(position);
      if(request!==timelineRequestGeneration||camera!==activeCamera||generation!==archiveLoadGeneration||!match)return;
      const image=$('timeline-preview');image.src=`/api/recordings/${records[match.index].id}/frame?offset=${match.offset}`;image.hidden=false;
    }catch(error){/* A preview is optional; the selection reports errors. */}
  },300);
}
async function archiveTimelineChange(event){
  const position=Number(event.target.value),camera=activeCamera,generation=archiveLoadGeneration,request=++timelineRequestGeneration;
  archiveScrubbing=true;setArchiveTimelinePosition(position);rememberTimelineSelection(position);$('timeline-time').textContent=clock(position);
  clearTimeout(previewTimer);$('timeline-preview').hidden=true;
  try{
    const match=await timelineMatch(position,true);
    if(request!==timelineRequestGeneration||camera!==activeCamera||generation!==archiveLoadGeneration)return;
    if(match?.ambiguous){if(window.confirm('Nie można ustalić dokładnej godziny tego starszego nagrania. Odtworzyć oryginalny plik od początku?'))playRecord(match.index,0);}
    else if(match)playRecord(match.index,match.offset);else notify('Brak nagrania w wybranym czasie.');
  }catch(error){if(request===timelineRequestGeneration&&camera===activeCamera&&generation===archiveLoadGeneration)notify(error.message,'error');}
  finally{if(request===timelineRequestGeneration)archiveScrubbing=false;}
}
const archiveRange=$('timeline-position'),archiveTouchTarget=$('archive-touch-target');
archiveRange.addEventListener('input',archiveTimelineInput);archiveRange.addEventListener('change',archiveTimelineChange);
$('archive-window')?.addEventListener('change',event=>{const position=Number(event.target.value);if(![0,21600,43200,64800].includes(position))return;$('archive-player').pause();if(archivePlaybackIntent?.pending)archivePlaybackIntent.keepPaused=true;setArchiveTimelinePosition(position);$('timeline-time').textContent=clock(position);archiveRange.dispatchEvent(new Event('change',{bubbles:true}));});
let archiveTouchSeek=null;
function touchArchivePosition(event){
  const rect=archiveRange.getBoundingClientRect();if(!rect.width)return;
  const lo=Number(archiveRange.min)||0,hi=Number(archiveRange.max)||86399;
  const value=String(Math.max(lo,Math.min(hi,Math.round(lo+(event.clientX-rect.left)/rect.width*(hi-lo)))));
  if(archiveRange.value!==value){archiveRange.value=value;archiveRange.dispatchEvent(new Event('input',{bubbles:true}));}
}
archiveTouchTarget.addEventListener('pointerdown',event=>{
  if(event.button!==0||event.isPrimary===false||archiveTouchSeek!==null)return;
  event.preventDefault();try{archiveTouchTarget.setPointerCapture(event.pointerId);}catch{return;}
  archiveTouchSeek={id:event.pointerId,value:archiveRange.value,selection:timelineSelection};archiveScrubbing=true;touchArchivePosition(event);
});
archiveTouchTarget.addEventListener('pointermove',event=>{if(archiveTouchSeek?.id===event.pointerId){event.preventDefault();touchArchivePosition(event);}});
archiveTouchTarget.addEventListener('pointerup',event=>{
  if(archiveTouchSeek?.id!==event.pointerId)return;event.preventDefault();touchArchivePosition(event);archiveTouchSeek=null;archiveRange.dispatchEvent(new Event('change',{bubbles:true}));
});
function cancelArchiveTouch(event){if(archiveTouchSeek?.id!==event.pointerId)return;syncArchivePlayhead(Number(archiveTouchSeek.value));timelineSelection=archiveTouchSeek.selection;archiveTouchSeek=null;archiveScrubbing=false;timelineRequestGeneration++;clearTimeout(previewTimer);$('timeline-preview').hidden=true;$('timeline-time').textContent=clock(Number(archiveRange.value));if(timelineSelection)rememberTimelineSelection(timelineSelection.position);else clearTimelineSelection();}
archiveTouchTarget.addEventListener('pointercancel',cancelArchiveTouch);archiveTouchTarget.addEventListener('lostpointercapture',cancelArchiveTouch);
{
  const range=archiveRange,track=$('timeline-track');
  range.addEventListener('pointercancel',()=>{archiveScrubbing=false;});
  range.addEventListener('blur',()=>{archiveScrubbing=false;});
  track.addEventListener('click',event=>{const rect=track.getBoundingClientRect();if(!rect.width)return;const lo=Number(range.min)||0,hi=Number(range.max)||86399;const position=Math.max(lo,Math.min(hi,Math.round(lo+(event.clientX-rect.left)/rect.width*(hi-lo))));range.value=String(position);$('timeline-time').textContent=clock(position);range.dispatchEvent(new Event('change'));});
}
$('timeline-fold').addEventListener('change',()=>{timelineRequestGeneration++;clearTimeout(previewTimer);$('timeline-preview').hidden=true;if(timelineSelection)timelineSelection.fold=$('timeline-fold').value;});
function setExportBoundary(which){
  const selection=timelineSelection||{date:$('archive-date').value,position:archiveTimelineValue,fold:$('timeline-fold').value};
  $('export-form').elements[which].value=selection.date+'T'+clock(selection.position);
  $('export-form').elements[which+'_fold'].value=selection.fold;
  clearTimelineSelection();
}
$('set-export-start').addEventListener('click',()=>setExportBoundary('start'));
$('set-export-end').addEventListener('click',()=>setExportBoundary('end'));
$('save-frame').addEventListener('click',()=>{
  const record=records[recordPosition],player=$('archive-player');
  if(!activeCamera||!activeCamera.may_download||!record)return;
  try{
    const current=new URL(player.currentSrc,location.origin);
    if(current.origin!==location.origin||current.pathname!==`/api/recordings/${record.id}/file`||player.readyState<2||!Number.isFinite(player.currentTime))throw new Error();
  }catch{notify('Najpierw uruchom nagranie i poczekaj na obraz.');return;}
  const a=element('a');a.href=`/api/recordings/${record.id}/frame?offset=${Math.max(0,player.currentTime)}&download=1`;a.click();
});
function labeledInput(labelText,type,value=''){
  const label=element('label',labelText);const input=element('input');input.type=type;input.value=value;label.append(input);return {label,input};
}
function formatStorageBytes(value){
  if(!Number.isFinite(value)||value<0)return '—';
  if(value>=1e12)return (value/1e12).toFixed(2)+' TB';
  if(value>=1e9)return (value/1e9).toFixed(1)+' GB';
  if(value>=1e6)return (value/1e6).toFixed(1)+' MB';
  return value+' B';
}
function formatStreamMeasurement(profile){
  if(!profile)return 'Brak pomiaru';
  const seconds=Number.isFinite(profile.sample_span_seconds)?profile.sample_span_seconds.toFixed(2)+' s':'brak próbki pakietów';
  const count=Number.isFinite(profile.packet_count)?profile.packet_count+' pakietów':'liczba pakietów nieznana';
  const rate=Number.isFinite(profile.video_packets_per_second)?profile.video_packets_per_second.toFixed(1)+' pakietów/s':'częstotliwość pakietów nieznana';
  const probe=Number.isFinite(profile.probe_elapsed_ms)?(profile.probe_elapsed_ms/1000).toFixed(2)+' s':'brak pomiaru czasu sondy';
  return `${profile.transport||'RTSP'} (sonda przez go2rtc) · ${seconds} · ${count} · ${rate} · czas sondy ${probe} · straty RTP: brak pomiaru · opóźnienie kamera–ekran: brak pomiaru`;
}
function formatCameraProfile(profile,state,stamp){
  if(!profile)return ({pending:'Oczekuje na pomiar',failed:'Pomiar nieudany - ponowię automatycznie',not_configured:'Nie skonfigurowano'})[state]||'Brak aktualnego pomiaru';
  const label=state==='last_known'?' · ostatni udany pomiar'+(stamp?' ('+new Date(stamp*1000).toLocaleString('pl-PL')+')':''):'';
  return `${profile.width} × ${profile.height} · ${profile.fps==null?'—':Number(profile.fps).toFixed(2).replace(/\.?0+$/,'')} FPS (deklarowane) · ${profile.codec.toUpperCase()} · ${profile.video_bitrate==null?'bitrate nieznany':(profile.video_bitrate/1e6).toFixed(2)+' Mb/s'}${label}`;
}
let activeAdminSection='overview';
const pendingStatisticsGenerations=new Set();
function statisticsSectionVisible(){return ['overview','cameras'].includes(activeAdminSection)&&!$('admin-view').hidden;}
async function refreshCameraStatistics(generation){
  const status=$('camera-statistics-status');if(!status||!me||me.role!=='admin'||pendingStatisticsGenerations.has(generation))return;
  pendingStatisticsGenerations.add(generation);
  status.textContent='Odczyt statystyk…';
  try{
    const report=await api('/api/admin/camera-statistics');
    if(generation!==adminRefreshGeneration||!me||me.role!=='admin')return;
    for(const card of $('manage-cameras').querySelectorAll('.camera-config')){
      const data=report.cameras[card.dataset.cameraId],target=card.querySelector('.camera-statistics');
      if(!target||!data)continue;
      target.replaceChildren();
      const health={recording:'Nagrywa',stale:'Brak nowych nagrań',offline:'Offline',waiting:'Oczekiwanie',disabled:'Wyłączone',clock_skew:'Błąd czasu',unknown:'Nieznany'};
      const items=[['Główny',formatCameraProfile(data.main,data.main_state,data.main_checked_at)],['Pomocniczy',data.sub_configured?formatCameraProfile(data.sub,data.sub_state,data.sub_checked_at):'Nie skonfigurowano'],['Pomiar główny',formatStreamMeasurement(data.main)],['Pomiar pomocniczy',data.sub_configured?formatStreamMeasurement(data.sub):'Nie skonfigurowano'],['Zapis 24 h',formatStorageBytes(data.bytes_24h)+' · '+data.files_24h+' plików'+(data.full_day?'':' (niepełna doba)')],['Archiwum',`${data.files} plików · ${formatStorageBytes(data.bytes)}`],['Nagrywanie',health[data.health]||'Nieznany'],['Pokrycie ostatnich 24 h',(data.covered_seconds/3600).toFixed(1)+' h'],['Przerwy > 30 s',`${data.gaps} między segmentami · ${(data.gap_seconds/60).toFixed(1)} min`]];
      for(const [name,value] of items){const item=element('span',null,'camera-statistics-item');item.append(element('span',name),element('strong',value));target.append(item);}
      if(data.native_diagnostics){const n=data.native_diagnostics;const discovery={pending:'Oczekuje',partial:'Częściowa',confirmed:'Zapisana',disabled:'Wyłączona'};const metadata={pending:'Oczekuje',active:'Aktywne',streaming:'Odbieranie',unavailable:'Niedostępne',last_known:'Nieaktualne',disabled:'Wyłączone'};
        const native=element('span',null,'camera-statistics-item');native.append(element('span','Discovery / metadane'),element('strong',(discovery[n.discovery]||'Nieznana')+' · '+(metadata[n.metadata_state]||'Nieznane')+(n.metadata_transport?' · '+n.metadata_transport:'')));target.append(native);
        const confirmed=(n.confirmed||[]).filter(k=>!k.startsWith('baichuan_')&&k!=='reolink_alarms').map(k=>k==='boxes'?'Ramki':eventLabel(k));if(confirmed.length)target.append(element('span','Potwierdzone dane kamery: '+confirmed.join(', '),'camera-statistics-note'));
      }
      if(data.ambiguous)target.append(element('span',`${data.ambiguous} nagrań z niejednoznacznym czasem pominięto w analizie przerw.`,'camera-statistics-note'));
      if(data.last_file_at)target.append(element('span','Ostatnie nagranie do: '+new Date(data.last_file_at*1000).toLocaleString('pl-PL'),'camera-statistics-note'));
      if(data.checked_at)target.append(element('span','Pomiar strumieni: '+new Date(data.checked_at*1000).toLocaleString('pl-PL')+(data.stream_fresh?'':' (nie wszystkie profile aktualne)'),'camera-statistics-note'));
    }
    const disk=report.disk;$('overview-disk-free').textContent=formatStorageBytes(disk.free_bytes);
    $('overview-disk-daily').textContent=formatStorageBytes(disk.active_bytes_24h);
    $('overview-retention').textContent=disk.forecast_ready?disk.retention_days.toFixed(1)+' dni':'Brak pełnej próbki';
    $('overview-reserve-days').textContent=disk.forecast_ready?disk.days_until_reserve.toFixed(1)+' dni':'—';
    status.textContent='Statystyki z indeksu nagrań i okresowych prób strumieni. Bitrate to pomiar krótkiej próbki wideo. Czas sondy nie jest opóźnieniem obrazu; pominięte klatki przeglądarki nie są stratami RTP.';
  }catch(error){if(generation===adminRefreshGeneration)status.textContent='Nie udało się odczytać statystyk: '+error.message;}
  finally{pendingStatisticsGenerations.delete(generation);}
}
async function refreshAdmin() {
  const generation=++adminRefreshGeneration;
  const {users,cameras:adminCameras}=await api('/api/admin/inventory');
  if(generation!==adminRefreshGeneration)return;
  const [ha,storage,monitoring,recording]=await Promise.all([api('/api/settings/home-assistant'),api('/api/settings/storage'),api('/api/settings/monitoring'),api('/api/settings/recording')]);
  if(generation!==adminRefreshGeneration)return;
  const usersBox=$('users');usersBox.replaceChildren();
  for(const user of users){
    const details=element('details');details.append(element('summary',user.username+' - '+user.role+(user.enabled?'':' - wyłączony')));
    const role=element('select');role.add(new Option('Użytkownik','viewer'));role.add(new Option('Administrator','admin'));role.value=user.role;const roleLabel=element('label','Rola');roleLabel.append(role);details.append(roleLabel);const roleSave=element('button','Zmień rolę');roleSave.type='button';roleSave.addEventListener('click',async()=>{try{await api(`/api/users/${user.id}`,'PATCH',{role:role.value});await refreshAdmin();}catch(error){notify(error.message,'error');}});details.append(roleSave);
    const toggle=element('button',user.enabled?'Wyłącz konto':'Włącz konto');toggle.type='button';toggle.addEventListener('click',async()=>{try{await api(`/api/users/${user.id}`,'PATCH',{enabled:!user.enabled});await refreshAdmin();}catch(error){notify(error.message,'error');}});details.append(toggle);
    const change=labeledInput('Nowe hasło (min. 6 znaków)','password');change.input.minLength=6;change.input.maxLength=1024;change.input.autocomplete='new-password';details.append(change.label);const save=element('button','Zmień hasło');save.type='button';save.addEventListener('click',async()=>{try{await api(`/api/users/${user.id}`,'PATCH',{password:change.input.value});change.input.value='';notify('Hasło zmienione.');}catch(error){notify(error.message,'error');}});details.append(save);
    if(user.role!=='admin'){
      const grants=user.permissions;const list=element('div');const controls=[];
      for(const camera of adminCameras){const current=grants.find(g=>g.id===camera.id);const label=element('label',camera.name,'inline');const access=element('input');access.type='checkbox';access.checked=Boolean(current);label.prepend(access);const downloadLabel=element('label','Pobieranie','inline');const download=element('input');download.type='checkbox';download.checked=Boolean(current&&current.download);downloadLabel.prepend(download);list.append(label,downloadLabel);controls.push({id:camera.id,access,download});}
      const apply=element('button','Zapisz uprawnienia');apply.type='button';apply.addEventListener('click',async()=>{try{await api(`/api/users/${user.id}/permissions`,'POST',{cameras:controls.filter(c=>c.access.checked).map(c=>({id:c.id,download:c.download.checked}))});notify('Uprawnienia zapisane.');}catch(error){notify(error.message,'error');}});details.append(list,element('p','Wyłączenie pobierania ukrywa funkcje zapisu, ale osoba mająca dostęp do odtwarzania może skopiować obraz.'),apply);
    }
    usersBox.append(details);
  }
  $('ha-form').elements.url.value=ha.url;$('ha-form').elements.enabled.checked=ha.enabled;
  if(!storageRequest&&!storagePolling)renderStorage(storage);
  $('recording-segment').value=String(recording.segment_seconds||300);
  $('monitoring-form').elements.stale_after.value=monitoring.stale_after;
  $('monitoring-config-status').textContent=monitoring.invalid?'Nieprawidłowy zapis ustawienia - używany jest domyślny czas 900 sekund. Zapisz poprawną wartość.':'';


  $('storage-form').elements.minimum.value=storage.limits_invalid?'':storage.minimum_free/1e9;$('storage-form').elements.buffer.value=storage.limits_invalid?'':storage.free_buffer/1e9;
  $('storage-limit-status').textContent=storage.limits_invalid?'Nieprawidłowe limity dysku. Zapis i rotacja są wstrzymane. Wprowadź i zapisz poprawne wartości.':'';
  const cameraBox=$('manage-cameras');cameraBox.replaceChildren();
  for(const camera of adminCameras){const data=camera;
    const details=element('details',null,'camera-config');details.dataset.search=(camera.name+' '+camera.slug).toLowerCase();details.dataset.cameraId=String(camera.id);const summary=element('summary',camera.name+' · '+camera.recording.toUpperCase()+(camera.enabled?'':' · wyłączona'));details.append(summary);const stats=element('span',null,'camera-statistics');stats.append(element('span','Oczekiwanie na statystyki…','camera-statistics-note'));summary.append(stats);
    const name=labeledInput('Nazwa','text',camera.name),main=labeledInput('Nowy adres RTSP główny - puste zachowuje obecny','text'),sub=labeledInput('Nowy adres RTSP pomocniczy - puste zachowuje obecny','text');details.append(name.label);const manual=element('details');manual.append(element('summary','Ręczne adresy RTSP (zaawansowane)'),main.label,sub.label);
    const cameraUser=labeledInput('Nowy użytkownik kamery - puste zachowuje dane','text'),cameraPassword=labeledInput('Nowe hasło kamery','password');cameraPassword.input.autocomplete='new-password';details.append(cameraUser.label,cameraPassword.label);
    const clear=element('input');clear.type='checkbox';const clearLabel=element('label','Usuń strumień pomocniczy','inline');clearLabel.prepend(clear);manual.append(clearLabel);details.append(manual);
    const ip=labeledInput('Adres IP do ponownego wykrycia','text');ip.input.placeholder='192.168.0.100';details.append(ip.label);
    const rediscover=element('button','Wykryj ponownie strumienie');rediscover.type='button';const discoveryStatus=element('p');discoveryStatus.setAttribute('role','status');details.append(rediscover,discoveryStatus);
    rediscover.addEventListener('click',async()=>{if(rediscover.disabled)return;if(!ip.input.value.trim()){notify('Podaj adres IP kamery.');return;}if(!window.confirm('Wykryć ponownie i zastąpić dotychczasowe adresy strumieni? Podaj aktualne dane logowania kamery, jeśli są wymagane.'))return;rediscover.disabled=true;discoveryStatus.textContent='Wykrywanie strumieni...';try{const result=await api(`/api/cameras/${camera.id}`,'PATCH',{ip:ip.input.value.trim(),username:cameraUser.input.value,password:cameraPassword.input.value});cameraPassword.input.value='';invalidateDeviceInfo(camera);void loadDeviceInfo(camera,true,true).catch(()=>{});await refreshCameras();await refreshAdmin();notify(result.sub_configured?'Zaktualizowano oba strumienie.':'Zaktualizowano strumień główny; nie wykryto pomocniczego.');}catch(error){discoveryStatus.textContent=error.message;notify(error.message,'error');}finally{rediscover.disabled=false;}});
    const mode=element('select');for(const [value,text] of [['rtsp','RTSP'],['none','Bez zapisu']])mode.add(new Option(text,value));mode.value=data.recording;const modeLabel=element('label','Nagrywanie');modeLabel.append(mode);details.append(modeLabel);
    const save=element('button','Zapisz kamerę');save.type='button';save.addEventListener('click',async()=>{try{const values={name:name.input.value,recording:mode.value};if(main.input.value)values.main_url=main.input.value;if(clear.checked)values.sub_url='';else if(sub.input.value)values.sub_url=sub.input.value;if(cameraUser.input.value||cameraPassword.input.value){values.username=cameraUser.input.value;values.password=cameraPassword.input.value;}await api(`/api/cameras/${camera.id}`,'PATCH',values);cameraPassword.input.value='';invalidateDeviceInfo(camera);void loadDeviceInfo(camera,false,true).catch(()=>{});await refreshCameras();await refreshAdmin();notify('Kamera zapisana.');}catch(error){notify(error.message,'error');}});details.append(save);
    const enable=element('button',camera.enabled?'Wyłącz kamerę':'Włącz kamerę');enable.type='button';enable.addEventListener('click',async()=>{try{await api(`/api/cameras/${camera.id}`,'PATCH',{enabled:!camera.enabled});await refreshCameras();await refreshAdmin();}catch(error){notify(error.message,'error');}});details.append(enable);
    const onvif=camera.onvif;const clockDetails=element('details');clockDetails.append(element('summary','Kontrola czasu ONVIF'));
    const endpoint=labeledInput('Adres usługi ONVIF','url',onvif.url),onvifUser=labeledInput('Użytkownik ONVIF','text',onvif.username),onvifPassword=labeledInput(onvif.password_configured?'Nowe hasło ONVIF - puste zachowuje obecne':'Hasło ONVIF','password');
    endpoint.input.placeholder='http://192.168.1.10/onvif/device_service';clockDetails.append(endpoint.label,onvifUser.label,onvifPassword.label);
    const auth=element('select');auth.add(new Option('HTTP Digest','digest'));auth.add(new Option('WS-Security UsernameToken','wsse'));auth.value=onvif.auth_mode;const authLabel=element('label','Uwierzytelnianie ONVIF');authLabel.append(auth);clockDetails.append(authLabel,element('p','UsernameToken to starsza metoda o słabszych zabezpieczeniach. Używaj jej w zaufanej sieci lub przez HTTPS. Kamera może odmówić dostępu, jeśli jej czas znacznie różni się od czasu serwera.'));
    let clockStatus='Czas kamery nie został jeszcze sprawdzony.';
    if(onvif.checked!==null&&onvif.fresh===false)clockStatus='Brak aktualnego odczytu czasu ONVIF.';
    else if(onvif.error)clockStatus=onvif.error;else if(onvif.checked!==null&&onvif.offset!==null)clockStatus=`Różnica czasu: ${Number(onvif.offset).toFixed(1)} s. Sprawdzono: ${new Date(onvif.checked*1000).toLocaleString('pl-PL')}.`;
    clockDetails.append(element('p',clockStatus));const clockSave=element('button','Zapisz ustawienia ONVIF');clockSave.type='button';clockSave.addEventListener('click',async()=>{try{await api(`/api/cameras/${camera.id}/onvif`,'PATCH',{url:endpoint.input.value,username:onvifUser.input.value,password:onvifPassword.input.value,auth_mode:auth.value});onvifPassword.input.value='';invalidateDeviceInfo(camera);void loadDeviceInfo(camera,true,true).catch(()=>{});notify('Ustawienia ONVIF zapisane.');}catch(error){notify(error.message,'error');}});clockDetails.append(clockSave);details.append(clockDetails);
    if(camera.enabled&&onvif.url){
      const reboot=element('button','Uruchom ponownie kamerę');reboot.type='button';
      reboot.addEventListener('click',async()=>{if(reboot.disabled||!window.confirm('Uruchomić ponownie kamerę '+camera.name+'? Nastąpi przerwa w obrazie i nagrywaniu.'))return;reboot.disabled=true;try{await api(`/api/cameras/${camera.id}/reboot`,'POST',{confirm:true});notify('Kamera potwierdziła polecenie restartu.','success');}catch(error){notify(error.message,'error');}finally{reboot.disabled=false;}});
      const capabilities=element('button','Sprawdź usługi i profile ONVIF');capabilities.type='button';const capabilityStatus=element('p');
      capabilities.onclick=async()=>{capabilities.disabled=true;try{const data=await api(`/api/cameras/${camera.id}/onvif-capabilities`);capabilityStatus.textContent=[data.media1?'Media1':null,data.media2?'Media2':null,data.analytics?'Analytics':null,data.events?'Events':null].filter(Boolean).join(' · ')||'Brak rozpoznanych usług.';for(const profile of data.profiles){capabilityStatus.append(element('div',`${profile.encoding} ${profile.width}×${profile.height} · metadane: ${profile.metadata?'tak':'nie'} · audio wejście: ${profile.audio_input?'tak':'nie'} · audio wyjście: ${profile.audio_output&&profile.audio_decoder?'tak':'nie'}`));}if(data.media2_error)capabilityStatus.append(element('div','Media2 zgłoszony, odczyt profili nieudany.'));}catch(error){capabilityStatus.textContent=error.message;}finally{capabilities.disabled=false;}};
      const firmware=firmwareSettingsPanel(camera);reboot.hidden=true;firmware.hidden=true;
      details.addEventListener('toggle',()=>{if(details.open)loadDeviceInfo(camera).then(result=>{reboot.hidden=result.reboot!==true;firmware.hidden=result.firmware_upgrade!==true;},()=>{});});
      details.append(reboot,capabilities,capabilityStatus,firmware);
    }
    if(camera.enabled)details.append(deviceControlPanel(camera));details.append(eventSettingsPanel(camera),metadataSettingsPanel(camera));
    const remove=element('button','Usuń kamerę z konfiguracji');remove.type='button';remove.addEventListener('click',async()=>{if(!window.confirm('Usunąć kamerę z konfiguracji? Pliki nagrań pozostaną na dysku.'))return;try{await api(`/api/cameras/${camera.id}`,'DELETE');await refreshCameras();await refreshAdmin();}catch(error){notify(error.message,'error');}});details.append(remove);cameraBox.append(details);
  }
  $('overview-cameras').textContent=adminCameras.filter(c=>c.enabled).length+' / '+adminCameras.length;$('overview-rtsp').textContent=String(adminCameras.filter(c=>c.enabled&&c.recording==='rtsp').length);filterAdminCameras();
  if(statisticsSectionVisible())void refreshCameraStatistics(generation);
  const results=await Promise.allSettled([refreshRotation(),refreshServices()]);
  if(generation!==adminRefreshGeneration)return;
  const failed=results.find(result=>result.status==='rejected');if(failed)notify('Nie udało się odświeżyć części statusów: '+failed.reason.message);
}

// Periodically confirm the identity and privileges displayed by the panel.
// Reload on a security-context change so no previous account's player,
// archive, exports, credentials or pending callbacks remain in the DOM.
async function refreshUserContext(){
  const previous=me;if(!previous)return false;
  let current;
  try{current=await api('/api/me');}
  catch(error){if(error.status===401&&me===previous){location.reload();return false;}throw error;}
  if(me!==previous)return false;
  if(current.id!==previous.id||current.role!==previous.role){location.reload();return false;}
  if(!$('archive-view').hidden||!$('sync-view').hidden){
    const incoming=(await api('/api/cameras')).cameras;
    if(me!==previous)return false;
    const grants=list=>JSON.stringify(list.map(c=>[c.id,c.may_download]).sort((a,b)=>a[0]-b[0]));
    if(grants(cameras)!==grants(incoming)){location.reload();return false;}
  }
  return true;
}

async function start() {
  try {me=await api('/api/me');}
  catch(error) {me=null;$('signed-in-user').textContent='';$('login-panel').hidden=false;$('application').hidden=true;$('app-nav').hidden=true;$('brand-live').disabled=true;$('signed-in-user').hidden=true;$('account-options').hidden=true;if(error.status!==401)notify(error.message,'error');try{$('setup-panel').hidden=!(await api('/api/setup')).available;}catch{$('setup-panel').hidden=true;}return;}
  $('login-panel').hidden=true;$('application').hidden=false;$('app-nav').hidden=false;$('brand-live').disabled=false;$('signed-in-user').hidden=false;$('show-admin').hidden=me.role!=='admin';$('signed-in-user').textContent=me.username+' - '+(me.role==='admin'?'administrator':'użytkownik');view('cameras');
  renderCameras();
  try{await refreshCameras();}catch(error){if(cameraListState!=='ready'){cameraListState='error';renderCameras();}notify('Nie udało się wczytać pełnego widoku: '+error.message);}
}
$('refresh-cameras').addEventListener('click',async()=>{try{await refreshCameras();notify('Lista kamer odświeżona.','success');}catch(error){if(cameraListState!=='ready'){cameraListState='error';renderCameras();}notify(error.message,'error');}});
$('login-form').addEventListener('submit',async(event)=>{event.preventDefault();try{notify('');await api('/api/login','POST',formData(event.target));event.target.reset();await start();}catch(e){notify(e.message);}});
$('setup-form').addEventListener('submit',async(event)=>{event.preventDefault();const value=formData(event.target);
  if(value.password!==value.confirmation){notify('Hasła nie są identyczne.');return;}
  try{await api('/api/setup','POST',{token:value.token,username:value.username,password:value.password});event.target.reset();$('setup-panel').hidden=true;notify('Administrator utworzony. Możesz się zalogować.');}
  catch(error){notify(error.message,'error');}
});
function closeAccountMenu(){ $('account-options').hidden=true;$('signed-in-user').setAttribute('aria-expanded','false'); }
$('signed-in-user').addEventListener('click',()=>{const open=$('account-options').hidden;$('account-options').hidden=!open;$('signed-in-user').setAttribute('aria-expanded',String(open));});
if(typeof document.addEventListener==='function'){document.addEventListener('pointerdown',event=>{if(!$('account-menu').contains(event.target))closeAccountMenu();});
document.addEventListener('focusin',event=>{if(!$('account-options').hidden&&!$('account-menu').contains(event.target))closeAccountMenu();});
document.addEventListener('keydown',event=>{if(event.key==='Escape'&&!$('account-options').hidden){event.preventDefault();closeAccountMenu();$('signed-in-user').focus();}});}
$('logout').addEventListener('click',async()=>{stopTalkback();try{await flushLiveWorkspace();await api('/api/logout','POST',{});location.reload();}catch(e){notify(e.message);}});
$('own-password-form').addEventListener('submit',async(event)=>{
  event.preventDefault();const form=event.target;
  if(form.elements.new.value!==form.elements.confirmation.value){notify('Nowe hasła nie są identyczne.');return;}
  try{await api('/api/account/password','POST',{current:form.elements.current.value,new:form.elements.new.value});form.reset();location.reload();}
  catch(error){notify(error.message,'error');}
});
$('layout-select').addEventListener('change',()=>{renderCameras();queueLiveWorkspace();});
$('layout-form').addEventListener('submit',async(event)=>{event.preventDefault();try{const name=event.target.elements.name.value;const ids=Array.from($('layout-cameras').querySelectorAll('input:checked')).map(x=>Number(x.value));await api('/api/layouts','POST',{name,cameras:ids});event.target.reset();await refreshLayouts();notify('Układ zapisany.');}catch(error){notify(error.message,'error');}});
$('manage-layout-select').addEventListener('change',()=>{$('delete-layout').disabled=!$('manage-layout-select').value;});
$('delete-layout').addEventListener('click',async()=>{const id=$('manage-layout-select').value;if(!id)return;if(!window.confirm('Usunąć wybrany układ kamer?'))return;try{await api(`/api/layouts/${id}`,'DELETE');await refreshLayouts();renderCameras();queueLiveWorkspace();notify('Układ usunięty.');}catch(error){notify(error.message,'error');}});
let holdsGeneration=0,holdsCursor=null,holdBytes=0,holdFiles=0;
function renderHold(record,hold){
  const line=element('div',null,'hold-line');
  const label=hold.kind==='manual'?'Ręczna, użytkownik '+hold.created_by+' z '+new Date(hold.created*1000).toLocaleString('pl-PL')+' '+hold.reason:
    hold.kind==='export'?'Eksport '+hold.job_id+' ('+hold.status+'). Rezerwacja wygasa po zakończeniu eksportu.':
    'Alarm '+hold.incident+' / '+hold.event+' ('+hold.status+', '+hold.protocol.toUpperCase()+') - zlecenie '+hold.job_id;
  line.append(element('span',label));
  if(hold.ref){
    const button=element('button','Zwolnij tę ochronę');button.type='button';
    button.addEventListener('click',async()=>{
      const warning=hold.kind==='backup'?' Kopia tego segmentu nie została potwierdzona.':'';
      const other=record.holds.length-1;
      if(!window.confirm('Zwolnić tylko to zabezpieczenie?'+warning+'\n'+record.path+'\n'+label+'\nPozostałe zabezpieczenia: '+other+'. Plik pozostanie w archiwum.'))return;
      button.disabled=true;
      try{
        const result=await api('/api/admin/protections','POST',{recording_id:record.id,ref:hold.ref});
        notify('Zwolniono zabezpieczenie. Pozostałe: '+result.remaining+'.');
        await refreshHolds();
      }catch(error){notify(error.message,'error');button.disabled=false;}
    });
    line.append(button);
  }
  return line;
}
async function refreshHolds(append=false){
  const generation=++holdsGeneration,kind=$('hold-filter').value||'all';
  const list=$('hold-items'),more=$('hold-more'),status=$('hold-status');
  if(!append){list.replaceChildren();holdBytes=holdFiles=0;holdsCursor=null;more.hidden=true;}
  more.disabled=true;status.textContent='Wczytywanie zabezpieczeń…';
  try{
    const page=await api('/api/admin/protections?kind='+encodeURIComponent(kind)+(holdsCursor?'&before='+holdsCursor:''));
    if(generation!==holdsGeneration||!me||me.role!=='admin')return;
    $('hold-pause').textContent=page.alarm.paused?'Alarm. Planowane wznowienie zwykłej retencji o '+new Date(page.alarm.resume_at*1000).toLocaleTimeString('pl-PL')+'.':'Zwykła retencja bez pauzy alarmowej.';
    $('hold-exports').textContent=page.exports.map(e=>'Eksport '+e.job_id+' ('+e.status+'), rezerwacje: '+e.files).join(' | ');
    for(const r of page.recordings){
      const card=element('article',null,'hold-card');
      card.append(element('strong',r.path+' | '+Math.round(r.duration)+' s | '+(r.bytes/1048576).toFixed(1)+' MiB'));
      for(const h of r.holds)card.append(renderHold(r,h));
      list.append(card);
    }
    holdsCursor=page.next_cursor;more.hidden=!holdsCursor;holdBytes+=page.bytes;holdFiles+=page.recordings.length;
    status.textContent=holdFiles||holdsCursor?'Wczytane pliki: '+holdFiles+' ('+(holdBytes/1048576).toFixed(1)+' MiB).':'Brak zabezpieczonych plików dla wybranego filtra.';
  }catch(error){if(generation===holdsGeneration)status.textContent=error.message;}
  finally{if(generation===holdsGeneration)more.disabled=false;}
}
$('hold-filter').addEventListener('change',()=>refreshHolds());
$('hold-refresh').addEventListener('click',()=>refreshHolds());
$('hold-more').addEventListener('click',()=>refreshHolds(true));
const adminSections=['overview','cameras','users','storage','protections','integrations'];
function selectAdminSection(section){
  if(!adminSections.includes(section))return;
  const changed=activeAdminSection!==section;activeAdminSection=section;
  for(const panel of document.querySelectorAll('[data-admin-section]'))panel.hidden=panel.dataset.adminSection!==section||(panel.id==='backup-admin'&&mobileArchive());
  if(section==='protections')void refreshHolds();
  if(section==='integrations'&&!mobileArchive())void refreshBackup().catch(e=>notify(e.message,'error'));
  else if($('backup-token')){$('backup-token').value='';$('backup-token').type='password';}
  for(const name of adminSections){const button=$('admin-tab-'+name);if(name===section)button.setAttribute('aria-current','page');else button.removeAttribute('aria-current');}
  if(changed&&statisticsSectionVisible())void refreshCameraStatistics(adminRefreshGeneration);
}
for(const section of adminSections)$('admin-tab-'+section).addEventListener('click',()=>selectAdminSection(section));
function openAdminCamera(id){for(const card of $('manage-cameras').querySelectorAll('.camera-config'))if(card.dataset.cameraId===String(id)){card.open=true;card.hidden=false;if(card.scrollIntoView)card.scrollIntoView({block:'nearest'});}}
function filterAdminCameras(){const search=$('camera-admin-search').value.trim().toLowerCase();for(const card of $('manage-cameras').querySelectorAll('.camera-config'))card.hidden=!card.dataset.search.includes(search);}
$('camera-admin-search').addEventListener('input',filterAdminCameras);
if($('camera-statistics-refresh'))$('camera-statistics-refresh').addEventListener('click',()=>refreshCameraStatistics(adminRefreshGeneration));
setInterval(()=>{if(me&&me.role==='admin'&&!document.hidden&&statisticsSectionVisible())void refreshCameraStatistics(adminRefreshGeneration);},60000);
async function enterArchive(){try{const camera=cameras.find(c=>activeCamera&&c.id===activeCamera.id)||cameras[0];if(!camera){notify('Brak dostępnych kamer.');return;}await openArchive(camera);}catch(error){notify(error.message,'error');}}
$('show-archive').addEventListener('click',enterArchive);
$('sync-back-archive').addEventListener('click',enterArchive);
$('archive-sync').addEventListener('click',openSync);
$('archive-camera-select').addEventListener('change',async()=>{const camera=cameras.find(c=>String(c.id)===$('archive-camera-select').value);if(camera)await openArchive(camera);});
function enterLive(){if(!me)return;notify('');view('cameras');}
$('show-cameras').addEventListener('click',enterLive);
$('brand-live').addEventListener('click',enterLive);
$('show-settings').addEventListener('click',()=>{closeAccountMenu();notify('');view('settings');refreshExports();});
$('back-cameras').addEventListener('click',()=>{ $('archive-player').pause();view('cameras');});
$('show-sync').addEventListener('click',openSync);
$('show-admin').addEventListener('click',async()=>{try{if(!me||me.role!=='admin')return;view('admin');selectAdminSection('overview');await refreshAdmin();}catch(e){notify(e.message);}});
$('load-archive').addEventListener('click',()=>loadArchive(true));
$('archive-date').addEventListener('change',()=>loadArchive(true));
function containsInstant(record,instant){
  if(!Number.isFinite(instant)||instant>=(record.coverage_as_of??Infinity))return false;
  return [record.utc_first,record.utc_second].some(value=>value&&Date.parse(value)/1000<=instant&&instant<Date.parse(value)/1000+record.duration);
}
// An older overlapping segment must not shadow a newer valid recording.
// Prefer an unambiguous offset; preserve the legacy DST warning when it is
// the only match. Stable tie-break avoids switching identical-start files.
function recordIndexAt(list,instant,requireUnambiguous=false){
  let best=-1,bestStart=-Infinity,bestAmbiguous=true;
  for(let i=0;i<list.length;i++){
    const record=list[i],ambiguous=Boolean(record.utc_second);
    if((requireUnambiguous&&ambiguous)||!containsInstant(record,instant))continue;
    const start=Math.max(...[record.utc_first,record.utc_second].filter(Boolean).map(v=>Date.parse(v)/1000).filter(v=>v<=instant&&instant<v+record.duration));
    if(best<0||(!ambiguous&&bestAmbiguous)||(ambiguous===bestAmbiguous&&start>bestStart)){best=i;bestStart=start;bestAmbiguous=ambiguous;}
  }
  return best;
}
for(const button of document.querySelectorAll('[data-recent]'))button.addEventListener('click',async()=>{
  const target=Date.now()/1000-Number(button.dataset.recent)*60;$('archive-date').value=cameraDay(target*1000);
  if(!await loadArchive())return;
  const index=recordIndexAt(records,target);
  if(index<0){notify('Brak ukończonego nagrania dla wybranego czasu.');return;}
  if(records[index].utc_second){notify('Czas nagrania jest niejednoznaczny po zmianie czasu.');return;}
  playRecord(index,target-Date.parse(records[index].utc_first)/1000);
});
async function playNextRecording(){
  const current=records[recordPosition];if(!current||!current.utc_first)return;
  if(current.utc_second){notify('Nie można automatycznie przejść przez niejednoznaczną godzinę po zmianie czasu.');return;}
  const end=Date.parse(current.utc_first)/1000+current.duration;
  let next=records.findIndex((record,index)=>index>recordPosition&&record.utc_first&&Date.parse(record.utc_first)/1000+record.duration>end+0.05);
  if(next<0){
    const generation=playbackGeneration,camera=activeCamera,date=$('archive-date').value;
    const upcoming=await api(`/api/cameras/${camera.id}/next-recording?after_ms=${Math.floor(end*1000)}&exclude=${current.id}`);
    if(generation!==playbackGeneration||camera!==activeCamera||date!==$('archive-date').value)return;
    const candidate=upcoming.recording;
    if(!candidate)return;
    if(candidate.utc_second){notify('Kolejne nagranie ma niejednoznaczną godzinę po zmianie czasu.');return;}
    $('archive-date').value=cameraDay(Date.parse(candidate.utc_first));if(!await loadArchive())return;
    next=records.findIndex(record=>record.id===candidate.id);
  }
  if(next<0)return;
  const record=records[next];if(record.utc_second){notify('Kolejne nagranie ma niejednoznaczną godzinę po zmianie czasu.');return;}
  const start=Date.parse(record.utc_first)/1000;if(start>end+1)notify('Między nagraniami występuje przerwa.');
  playRecord(next,Math.max(0,end-start));
}
$('playback-speed').addEventListener('change',event=>{$('archive-player').playbackRate=Number(event.target.value);});
async function seekArchive(delta){
  const record=records.find(r=>r.id===archiveRecordId),player=$('archive-player');if(!record||!record.utc_first)return;
  if(record.utc_second){notify('Nie można przewijać przez niejednoznaczną godzinę po zmianie czasu.');return;}
  const intent=archivePlaybackIntent?.generation===playbackGeneration&&archivePlaybackIntent.recordId===record.id?archivePlaybackIntent:null;
  const pending=intent?.pending;
  const paused=archiveSwitch?.paused??(pending?intent.keepPaused:player.paused===true);
  const target=(archiveSwitch?.target??(Date.parse(record.utc_first)/1000+(pending?intent.offset:player.currentTime)))+delta;
  if(!Number.isFinite(target))return;
  const request=++archiveSeekRequest;
  timelineRequestGeneration++;clearTimeout(previewTimer);$('timeline-preview').hidden=true;archiveScrubbing=false;archiveAutoRecovery=null;
  const day=cameraDay(target*1000),camera=activeCamera;
  if(day!==$('archive-date').value){$('archive-date').value=day;if(!await loadArchive()||activeCamera!==camera||request!==archiveSeekRequest)return;}
  const index=recordIndexAt(records,target);
  if(index<0){notify('Brak nagrania w wybranym czasie.');return;}
  if(records[index].utc_second){notify('Wybrany czas jest niejednoznaczny po zmianie czasu.');return;}
  const offset=target-Date.parse(records[index].utc_first)/1000;
  playRecord(index,offset,false,paused);
}
for(const button of document.querySelectorAll('[data-seek]'))button.addEventListener('click',()=>{seekArchive(Number(button.dataset.seek)).catch(error=>notify(error.message,'error'));});
$('camera-form').addEventListener('submit',async(event)=>{event.preventDefault();const button=$('camera-discover-submit'),status=$('camera-discover-status');if(button.disabled)return;button.disabled=true;status.textContent='Wykrywanie strumieni wideo...';try{const result=await api('/api/cameras','POST',formData(event.target));event.target.reset();status.textContent=result.sub_configured?'Wykryto strumień główny i pomocniczy.':'Kamera dodana ze strumieniem głównym (brak potwierdzonego pomocniczego).';await Promise.all([refreshCameras(),refreshAdmin()]);openAdminCamera(result.id);notify('Kamera dodana.');}catch(e){status.textContent=e.message;notify(e.message);}finally{button.disabled=false;}});
$('camera-manual-form').addEventListener('submit',async(event)=>{event.preventDefault();try{const result=await api('/api/cameras','POST',formData(event.target));event.target.reset();await Promise.all([refreshCameras(),refreshAdmin()]);openAdminCamera(result.id);notify('Kamera dodana.');}catch(e){notify(e.message);}});
$('user-form').addEventListener('submit',async(event)=>{event.preventDefault();try{await api('/api/users','POST',formData(event.target));event.target.reset();await refreshAdmin();notify('Użytkownik dodany.');}catch(e){notify(e.message);}});
async function refreshRotation(){
  const data=await api('/api/rotation'),labels={unknown:'Brak zapisanych operacji',rotation_ok:'Rotacja działa poprawnie',rotation_blocked:'Nie udało się odzyskać wymaganego miejsca',rotation_error:'Błąd rotacji',rotation_progress:'Odzyskiwanie miejsca w toku',rotation_deferred:'Rotacja odroczona'};
  const latest=data.history[0];let status=labels[data.state]||'Brak danych';
  if(data.state==='rotation_blocked'&&latest&&latest.state==='rotation_blocked'&&latest.protected_count)
    status+=`. Pominięto ${latest.protected_count} chronionych plików (${(latest.protected_bytes/1e9).toFixed(2)} GB).`;
  const cycle=data.cycle;
  if(cycle&&Number.isFinite(cycle.updated)&&Date.now()/1000-cycle.updated<900){
    const states={error:'Błąd rotacji',idle:'Rotacja działa poprawnie',progress:'Odzyskiwanie miejsca w toku',deferred:'Rotacja odroczona',blocked:'Nie udało się odzyskać wymaganego miejsca',complete:'Odzyskano wymagane miejsce'};
    status=states[cycle.status]||status;
    if(cycle.reason)status+=` (${cycle.reason})`;
    if(Number.isFinite(cycle.unindexed))status+=` | bez indeksu: ${cycle.unindexed}, doindeksowano: ${cycle.priority_indexed}, błędy indeksu: ${cycle.index_failed}, blokady: ${cycle.busy}, aktywne: ${cycle.active}, zmienione: ${cycle.changed}, chronione: ${cycle.protected}, nieznany czas: ${cycle.unknown_time}`;
  }
  $('rotation-state').textContent=status;const box=$('rotation-history');box.replaceChildren();
  for(const item of data.history){const before=item.before===null?'-':(item.before/1e9).toFixed(2)+' GB',after=item.after===null?'-':(item.after/1e9).toFixed(2)+' GB';box.append(element('p',`${new Date(item.created*1000).toLocaleString('pl-PL')} | ${labels[item.state]||item.state} | usunięto: ${item.files_count} | wolne: ${before} do ${after} | chronione: ${item.protected_count} (${(item.protected_bytes/1e9).toFixed(2)} GB)`));}
  if(!data.history.length)box.append(element('p','Brak historii rotacji.'));
}
async function refreshServices(){
  const value=await api('/api/system/health'),box=$('service-status');box.replaceChildren();
  const labels={active:'działa',inactive:'awaria lub usługa zatrzymana',unknown:'brak danych'};
  for(const service of value.services)box.append(element('p',`${service.name}: ${service.fresh===false?'brak aktualnych danych':(labels[service.state]||'brak danych')}`));
  if(!value.services.length)box.append(element('p','Oczekiwanie na pierwsze sprawdzenie usług.'));
  const problems={disk_unavailable:'Dysk nagrań niedostępny',disk_low:'Mało wolnego miejsca',rotation_blocked:'Rotator nie może zwolnić wymaganego miejsca',rotation_error:'Błąd rotatora',monitor_error:'Nie można sprawdzić usług',stream_service_error:'Serwer strumieni niedostępny',ha_delivery_error:'Ostatnia próba wysłania powiadomienia do Home Assistanta nie powiodła się'};
  for(const item of value.system){
    if(problems[item.state])box.append(element('p',problems[item.state]));
    else if(item.name.startsWith('clock:')&&item.fresh===false){
      const camera=cameras.find(c=>String(c.id)===item.name.slice(6));
      box.append(element('p','Brak aktualnego odczytu czasu ONVIF: '+(camera?camera.name:item.name.slice(6))));
    }
    else if(item.state==='clock_skew'&&item.name.startsWith('clock:')){
      const camera=cameras.find(c=>String(c.id)===item.name.slice(6));
      box.append(element('p','Różnica czasu kamery: '+(camera?camera.name:item.name.slice(6))));
    }
    else if(item.state==='clock_unavailable'&&item.name.startsWith('clock:')){
      const camera=cameras.find(c=>String(c.id)===item.name.slice(6));
      box.append(element('p','Nie można odczytać czasu ONVIF: '+(camera?camera.name:item.name.slice(6))));
    }
    else if(item.state==='recording_corrupt'&&item.name.startsWith('recorder_corrupt:')){
      const slug=item.name.slice('recorder_corrupt:'.length),camera=cameras.find(c=>c.slug===slug);
      box.append(element('p','Nie można odczytać segmentu RTSP: '+(camera?camera.name:slug)+'. Plik pozostawiono do sprawdzenia.'));
    }
    else if(item.state==='recording_publish_error'&&item.name.startsWith('recorder_publish:')){
      const slug=item.name.slice('recorder_publish:'.length),camera=cameras.find(c=>c.slug===slug);
      box.append(element('p','Nie można zapisać segmentu RTSP w archiwum: '+(camera?camera.name:slug)+'. Plik pozostawiono w katalogu roboczym.'));
    }
    else if(item.state==='recording_staging_error'&&item.name.startsWith('recorder_staging:')){
      const slug=item.name.slice('recorder_staging:'.length),camera=cameras.find(c=>c.slug===slug);
      box.append(element('p','Nie można przygotować katalogu zapisu RTSP: '+(camera?camera.name:slug)+'. Pozostałe kamery pracują niezależnie.'));
    }
    else if(item.state==='recording_audio_missing'&&item.name.startsWith('recorder_audio:')){
      const slug=item.name.slice('recorder_audio:'.length),camera=cameras.find(c=>c.slug===slug);
      box.append(element('p','Ostatnio sprawdzony segment nie ma ścieżki audio: '+(camera?camera.name:slug)+'. Obraz został zachowany.'));
    }
    else if(item.state==='recording_process_error'&&item.name.startsWith('recorder_process:')){
      const slug=item.name.slice('recorder_process:'.length),camera=cameras.find(c=>c.slug===slug);
      box.append(element('p','Błąd procesu nagrywania RTSP: '+(camera?camera.name:slug)+'. Rejestrator ponawia próbę.'));
    }
  }
}
setInterval(recoverLivePlayers,5000);
setInterval(async()=>{
  if(!me||document.hidden||statusRefreshPending)return;
  statusRefreshPending=true;
  try{
    if(!await refreshUserContext())return;
    if(!$('camera-view').hidden)await refreshCameraStatus();
    if(me.role==='admin'&&!$('admin-view').hidden)await refreshServices();
  }catch(error){notify(error.message,'error');}finally{statusRefreshPending=false;}
},30000);
$('service-refresh').addEventListener('click',async()=>{try{await refreshServices();}catch(error){notify(error.message,'error');}});
$('monitoring-form').addEventListener('submit',async(event)=>{
  event.preventDefault();const value=Number(event.target.elements.stale_after.value);
  if(!Number.isInteger(value)||value<60||value>86400){notify('Czas alarmu musi wynosić od 60 do 86400 sekund.');return;}
  try{await api('/api/settings/monitoring','PATCH',{stale_after:value});$('monitoring-config-status').textContent='';notify('Czas alarmu zapisany.');}catch(error){notify(error.message,'error');}
});
$('rotation-preview').addEventListener('click',async()=>{
  const button=$('rotation-preview'),box=$('rotation-preview-result');button.disabled=true;
  try{
    const job=await api('/api/rotation/previews','POST',{});box.replaceChildren(element('p','Podgląd w kolejce.'));
    const poll=async()=>{
      try{
        const value=await api(`/api/rotation/previews/${job.id}`);
        if(value.status==='queued'||value.status==='running'){box.replaceChildren(element('p',value.status==='queued'?'Podgląd w kolejce.':'Skanowanie nagrań...'));setTimeout(poll,3000);return;}
        button.disabled=false;
        if(value.status!=='done'){box.replaceChildren(element('p',value.error||'Podgląd nie powiódł się.'));return;}
        const result=value.result;box.replaceChildren(element('p',`Do usunięcia: ${result.files_count} plików. Szacowane wolne miejsce: ${(result.before/1e9).toFixed(2)} do ${(result.after/1e9).toFixed(2)} GB.`));
        if(result.protected_count)box.append(element('p',`Chronione pliki: ${result.protected_count} (${(result.protected_bytes/1e9).toFixed(2)} GB). Nie zostaną usunięte.`));
        if(!result.reached_target)box.append(element('p','Nie osiągnięto zapasu - brak dostatecznej liczby plików możliwych do usunięcia.'));
        if(result.unknown_time_count)box.append(element('p',`Pominięto ${result.unknown_time_count} plików (${(result.unknown_time_bytes/1e9).toFixed(2)} GB) z nieistniejącym czasem lokalnym.`));
        if(result.files.length){const list=element('details');list.append(element('summary',result.truncated?'Pierwsze 500 plików':'Pliki do usunięcia'));for(const name of result.files)list.append(element('p',name));box.append(list);}
      }catch(error){button.disabled=false;notify(error.message,'error');}
    };await poll();
  }catch(error){button.disabled=false;notify(error.message,'error');}
});
let syncItems=[],syncTimer=null,syncSeconds=0,syncStarted=0,syncBase=0,syncPlaying=false,syncDay='',syncGeneration=0,syncLoading=null,syncHold=null;
let montageDraft=null,montagePreview=null,montageRevision=0,montageBusy=false;
const montageColors=['#315c96','#247e68','#98672f','#7656a4','#317e8d','#a84e53'];
function montageCameras(){return syncItems.map(item=>cameras.find(c=>c.id===item.id)).filter(c=>c?.may_download);}
function montageAction(fn){try{fn();}catch(error){notify(error.message,'error');}}
function setupMontage(){
  const panel=$('montage-panel');if(!panel)return;panel.hidden=true;panel.open=false;
  if(mobileArchive())return;
  const available=montageCameras();if(!available.length)return;
  const select=$('montage-first-camera');select.replaceChildren();
  for(const c of available){const option=element('option',c.name);option.value=String(c.id);select.append(option);}
  panel.hidden=false;renderMontage();
}
function resetMontage(){
  endMontagePreview();montageDraft=null;montageRevision++;montageBusy=false;
  if($('montage-panel')){$('montage-panel').hidden=true;$('montage-panel').open=false;$('montage-status').textContent='';$('montage-result').replaceChildren();}
  for(const item of syncItems)if(item.montageButton)item.montageButton.hidden=true;
}
function showMontageCamera(epoch){
  if(!montagePreview)return;const cut=montagePreview.find(c=>epoch>=c.start&&epoch<c.end);
  for(const item of syncItems)if(item.card)item.card.classList.toggle('montage-inactive',Boolean(cut&&item.id!==cut.camera_id));
}
function endMontagePreview(){
  if(!montagePreview)return;montagePreview=null;
  for(const item of syncItems)if(item.card)item.card.classList.remove('montage-inactive');
  $('montage-preview-stop').hidden=true;renderMontage();
}
function montageTime(){if(!syncItems.length||syncLoading)throw new Error('Najpierw przygotuj widok.');return Math.floor(syncCurrentSeconds());}
function startMontage(){
  if(mobileArchive()||montageBusy)return;const id=Number($('montage-first-camera').value);
  if(!montageCameras().some(c=>c.id===id))throw new Error('Brak uprawnień do kamery.');
  if(montageDraft&&!window.confirm('Rozpocząć nowy montaż? Dotychczasowy wybór zostanie usunięty.'))return;
  if(montagePreview){pauseSync();endMontagePreview();}
  montageDraft={marks:[{camera_id:id,start:montageTime()}],end:null};montageRevision++;$('montage-status').textContent='';$('montage-result').replaceChildren();renderMontage();
}
function markMontage(id){
  if(mobileArchive()||montageBusy||montagePreview||!$('montage-panel').open)return;
  if(!montageCameras().some(c=>c.id===id))throw new Error('Brak uprawnień do kamery.');
  const at=montageTime();
  if(!montageDraft){$('montage-first-camera').value=String(id);startMontage();return;}
  const {marks,end}=montageDraft;
  if(at<marks[0].start||at-marks[0].start>=86400||end!==null&&at>=end)throw new Error('Ustaw zegar w zakresie montażu.');
  const index=marks.findIndex(m=>m.start>=at);
  if(index>=0&&marks[index].start===at){if(marks[index].camera_id===id)return;marks[index].camera_id=id;}
  else{
    const insert=index<0?marks.length:index;
    if(marks[insert-1]?.camera_id===id)return;
    if(marks.length>=100)throw new Error('Limit 100 fragmentów.');
    marks.splice(insert,0,{camera_id:id,start:at});
  }
  montageRevision++;renderMontage();
}
function refreshMontageCursor(){
  if(mobileArchive()||!$('montage-panel').open)return;
  const at=Math.floor(syncCurrentSeconds()),draft=montageDraft;
  let active=null;if(draft&&at>=draft.marks[0].start&&(draft.end===null||at<draft.end)){for(let i=draft.marks.length-1;i>=0;i--)if(draft.marks[i].start<=at){active=draft.marks[i];break;}}
  for(const item of syncItems)if(item.montageButton){const selected=active?.camera_id===item.id;
    item.card.classList.toggle('montage-selected',selected);item.montageButton.setAttribute('aria-pressed',String(selected));
    const label=!draft?'Rozpocznij tutaj':selected?'Wybrana':'Przełącz tutaj';
    if(item.montageButton.textContent!==label)item.montageButton.textContent=label;
  }
  const track=$('montage-track'),cursor=$('montage-cursor');
  if(draft){const first=draft.marks[0].start,last=draft.end??Math.max(first+1,draft.marks.at(-1).start+1,at);cursor.hidden=at<first||at>last;cursor.style.left=100*Math.max(0,Math.min(1,(at-first)/(last-first)))+'%';
    if(draft.end===null&&track.lastElementChild)track.lastElementChild.style.flexGrow=String(Math.max(1,last-draft.marks.at(-1).start));
  }else cursor.hidden=true;
}
function finishMontage(){
  if(!montageDraft||montageBusy||montagePreview)return;
  const at=montageTime(),marks=montageDraft.marks;
  if(at<=marks.at(-1).start||at-marks[0].start>86400)throw new Error('Koniec musi być po ostatnim cięciu, w ciągu 24 godzin.');
  montageDraft.end=at;montageRevision++;renderMontage();
}
function montageCuts(){
  if(!montageDraft||montageDraft.end===null)throw new Error('Ustaw początek i koniec montażu.');
  const {marks,end}=montageDraft;
  return marks.map((m,i)=>({camera_id:m.camera_id,start:m.start,end:marks[i+1]?.start??end}));
}
function montagePayload(cuts){return {montage:cuts.map(c=>({camera_id:c.camera_id,start:new Date(c.start*1000).toISOString(),end:new Date(c.end*1000).toISOString()}))};}
function renderMontage(){
  if(mobileArchive())return;
  const draft=montageDraft,locked=montageBusy||Boolean(montagePreview),finished=Boolean(draft&&draft.end!==null);
  $('montage-start').disabled=locked;$('montage-end').disabled=!draft||locked;$('montage-reset').disabled=locked||!draft;
  $('montage-preview').disabled=!finished||locked;$('montage-export').disabled=!finished||locked;
  $('montage-first-camera').disabled=locked;
  for(const item of syncItems)if(item.montageButton){item.montageButton.hidden=!$('montage-panel').open;item.montageButton.disabled=locked;if(item.montageButton.hidden)item.card.classList.remove('montage-selected');}
  const track=$('montage-track'),rows=$('montage-cuts');track.replaceChildren();rows.replaceChildren();
  $('montage-range').textContent=draft?`${syncClock(draft.marks[0].start)} - ${finished?syncClock(draft.end):'otwarty'} | ${draft.marks.length} ${draft.marks.length===1?'fragment':'fragm.'}${finished?' | '+(draft.end-draft.marks[0].start)+' s':''}`:'Wybierz kamerę początkową.';
  track.parentElement?.classList.toggle('montage-empty',!draft);
  if(!draft){refreshMontageCursor();return;}
  const available=montageCameras(),name=id=>available.find(c=>c.id===id)?.name||'Kamera niedostępna';
  const start=draft.marks[0].start;
  draft.marks.forEach((mark,i)=>{
    const color=montageColors[Math.max(0,available.findIndex(c=>c.id===mark.camera_id))%montageColors.length];
    const end=draft.marks[i+1]?.start??draft.end;
    {const part=element('button',name(mark.camera_id));part.type='button';part.style.flexGrow=String(Math.max(1,(end??Math.floor(syncCurrentSeconds()))-mark.start));part.style.backgroundColor=color;part.title=syncClock(mark.start)+' - '+(end===null?'otwarty':syncClock(end));part.disabled=locked;part.addEventListener('click',()=>{pauseSync();seekSync(mark.start-syncCurrentSeconds()).catch(e=>notify(e.message,'error'));});track.append(part);}
    const row=element('div',null,'montage-cut');const position=element('button',syncClock(mark.start),'secondary montage-jump');position.type='button';position.disabled=locked;position.addEventListener('click',()=>{pauseSync();seekSync(mark.start-syncCurrentSeconds()).catch(e=>notify(e.message,'error'));});const select=element('select');select.setAttribute('aria-label','Kamera fragmentu '+(i+1));
    for(const c of available){const option=element('option',c.name);option.value=String(c.id);select.append(option);}select.value=String(mark.camera_id);select.disabled=locked;select.addEventListener('change',()=>{mark.camera_id=Number(select.value);montageRevision++;renderMontage();});
    row.append(position,select);
    if(i>0){const input=element('input');input.type='number';input.step='1';input.min=String(draft.marks[i-1].start-start+1);input.max=String((end??start+86400)-start-1);input.value=String(mark.start-start);input.setAttribute('aria-label','Sekunda przełączenia od początku');input.disabled=locked;
      input.addEventListener('change',()=>{const n=Number(input.value);if(!input.value||!Number.isInteger(n)||n<Number(input.min)||n>Number(input.max)){notify('Nieprawidłowa sekunda przełączenia.','error');input.value=String(mark.start-start);return;}mark.start=start+n;montageRevision++;renderMontage();});
      const remove=element('button','Usuń cięcie','secondary');remove.type='button';remove.disabled=locked;remove.addEventListener('click',()=>{draft.marks.splice(i,1);montageRevision++;renderMontage();});row.append(input,remove);}
    rows.append(row);
  });
  refreshMontageCursor();
}
async function previewMontage(){
  if(mobileArchive()||montageBusy||montagePreview)return;
  const cuts=montageCuts(),revision=montageRevision;montageBusy=true;renderMontage();
  try{const plan=await api('/api/montage/preview','POST',montagePayload(cuts));if(revision!==montageRevision)return;
    if(plan.missing_seconds>0)throw new Error(`Brak ${plan.missing_seconds.toFixed(2)} s nagrań w montażu.`);
    pauseSync();await seekSync(cuts[0].start-syncCurrentSeconds());if(revision!==montageRevision)return;
    montagePreview=cuts;showMontageCamera(cuts[0].start);$('montage-preview-stop').hidden=false;$('montage-status').textContent='Podgląd montażu (bez eksportu).';$('sync-play').click();
  }catch(error){if(revision===montageRevision)$('montage-status').textContent=error.message;}
  finally{if(revision===montageRevision){montageBusy=false;renderMontage();}}
}
async function exportMontage(){
  if(mobileArchive()||montageBusy||montagePreview)return;
  const cuts=montageCuts(),revision=montageRevision;montageBusy=true;renderMontage();
  try{const result=await api('/api/montage/jobs','POST',montagePayload(cuts));if(revision!==montageRevision)return;
    $('montage-status').textContent=`Eksport #${result.id} dodany do kolejki. Postęp jest również w Ustawieniach.`;
    const button=element('button','Sprawdź stan','secondary');button.type='button';const box=$('montage-result');box.replaceChildren(button);
    button.addEventListener('click',async()=>{button.disabled=true;try{const job=await api(`/api/export-jobs/${result.id}`);if(revision!==montageRevision||!button.isConnected)return;$('montage-status').textContent=job.status==='done'?'Eksport gotowy.':job.error||`Eksport #${result.id}: ${job.status==='queued'?'w kolejce':Math.round(job.progress*100)+'%'}`;if(job.status==='done'){const link=element('a','Pobierz MP4');link.href=`/api/export-jobs/${result.id}/file`;box.replaceChildren(link);}}catch(error){notify(error.message,'error');}finally{button.disabled=false;}});
  }catch(error){if(revision===montageRevision)$('montage-status').textContent=error.message;}
  finally{if(revision===montageRevision){montageBusy=false;renderMontage();}}
}
// Do not bind the desktop editing interface on touch devices.
if(!mobileArchive()){
  $('montage-panel')?.addEventListener('toggle',()=>renderMontage());
  $('montage-start')?.addEventListener('click',()=>montageAction(startMontage));
  $('montage-end')?.addEventListener('click',()=>montageAction(finishMontage));
  $('montage-reset')?.addEventListener('click',()=>{montageDraft=null;montageRevision++;$('montage-status').textContent='';$('montage-result').replaceChildren();renderMontage();});
  $('montage-preview')?.addEventListener('click',()=>previewMontage().catch(e=>notify(e.message,'error')));
  $('montage-preview-stop')?.addEventListener('click',()=>{pauseSync();endMontagePreview();});
  $('montage-export')?.addEventListener('click',()=>exportMontage().catch(e=>notify(e.message,'error')));
}
function setSyncSeekEnabled(enabled){for(const button of document.querySelectorAll('[data-sync-seek]'))button.disabled=!enabled;}
function resetSyncMedia(item){
  item.overlay.hidden=true;item.metadataCache=null;
  item.request=(item.request||0)+1;item.active=null;item.playPending=null;item.syncTarget=null;item.metadataReady=false;item.correctedAt=null;item.video.pause();item.video.removeAttribute('src');item.video.load?.();item.video.playbackRate=1;
}
function layoutSyncGrid(){
  const grid=$('sync-grid');if(!grid)return;const desktop=!mobileArchive();grid.classList.toggle('sync-adaptive',desktop);if(!desktop||!syncItems.length)return;
  const n=syncItems.length,preferred=n<=3?n:n===4?2:n<=9?3:4;
  grid.style.setProperty('--sync-columns',String(Math.max(1,Math.min(preferred,Math.floor((grid.clientWidth+10)/310)))));
}
if(typeof ResizeObserver==='function'){const observer=new ResizeObserver(()=>layoutSyncGrid());observer.observe($('sync-grid'));}
else if(typeof window!=='undefined')window.addEventListener?.('resize',layoutSyncGrid);
function stopSync(){if(montageDraft||montagePreview||montageBusy)resetMontage();else if($('montage-panel'))$('montage-panel').hidden=true;setSyncSeekEnabled(false);syncGeneration++;syncLoading=null;syncHold=null;if(syncTimer)clearInterval(syncTimer);syncTimer=null;syncPlaying=false;for(const item of syncItems)resetSyncMedia(item);syncItems=[];$('sync-grid').replaceChildren();$('sync-grid').style?.removeProperty('--sync-columns');}
function openSync(){
  view('sync');$('sync-zone').textContent='Strefa kamer: '+me.timezone;$('sync-start').value=cameraDay()+'T12:00:00';
  const box=$('sync-cameras');box.replaceChildren();
  for(const camera of cameras){const label=element('label');const input=element('input');input.type='checkbox';input.value=String(camera.id);input.checked=true;label.append(input,document.createTextNode(camera.name));box.append(label);}
}
function setSyncStatus(item,text,state){if(item.status.textContent!==text)item.status.textContent=text;item.status.dataset.state=state;item.status.title=text;}
function syncClock(epoch){
  return new Intl.DateTimeFormat('pl-PL',{timeZone:me.timezone,dateStyle:'short',timeStyle:'medium'}).format(new Date(epoch*1000));
}
async function prepareSync(){
  stopSync();const value=$('sync-start').value;if(!value)throw new Error('Wybierz datę i czas.');
  const ids=Array.from($('sync-cameras').querySelectorAll('input:checked')).map(x=>Number(x.value));
  if(!ids.length)throw new Error('Wybierz co najmniej jedną kamerę.');
  const generation=syncGeneration,fold=$('sync-fold').value;
  const instant=await api('/api/time/resolve','POST',{local:value,fold:fold===''?null:Number(fold)});
  if(generation!==syncGeneration)return;
  const initial=Date.parse(instant.utc)/1000;if(!Number.isFinite(initial))throw new Error('Nieprawidłowy czas serwera.');
  const day=cameraDay(initial*1000),grid=$('sync-grid');
  const selected=ids.map(id=>cameras.find(c=>c.id===id)).filter(Boolean);
  const lists=await Promise.all(selected.map(camera=>archivePages(`/api/cameras/${camera.id}/recordings?date=${encodeURIComponent(day)}`,'recordings',()=>generation===syncGeneration)));
  if(generation!==syncGeneration)return;
  syncSeconds=initial;syncDay=day;
  for(let i=0;i<selected.length;i++){const camera=selected[i],list=lists[i].recordings;
    const box=element('article',null,'camera sync-card');const header=element('div',null,'sync-card-heading');const title=element('strong',camera.name,'sync-card-name');title.title=camera.name;const status=element('span','Gotowe','sync-card-status');status.dataset.state='ready';header.append(title,status);const video=element('video');video.controls=true;video.playsInline=true;video.muted=true;video.className='sync-video';video.setAttribute('aria-label',camera.name+' - archiwum');const stage=element('div',null,'sync-video-stage');const overlay=element('div',null,'native-object-overlay');overlay.hidden=true;stage.append(video,overlay);box.append(header,stage);grid.append(box);
    const item={id:camera.id,video,status,records:list,active:null,overlay,metadataCache:null,metadataPending:false,card:box};syncItems.push(item);bindSyncObjects(item,video);
    if(!mobileArchive()){
      const resize=element('button','Powiększ','sync-resize secondary');resize.type='button';resize.setAttribute('aria-pressed','false');
      resize.addEventListener('click',()=>{const expanded=box.classList.toggle('sync-expanded');resize.textContent=expanded?'Zmniejsz':'Powiększ';resize.setAttribute('aria-pressed',String(expanded));});
      header.append(resize);
      if(camera.may_download){const choose=element('button','Rozpocznij tutaj','montage-camera secondary');choose.type='button';choose.hidden=true;choose.addEventListener('click',()=>montageAction(()=>markMontage(camera.id)));header.append(choose);item.montageButton=choose;}
    }
  }
  $('sync-clock').textContent=syncClock(syncSeconds);setSyncSeekEnabled(syncItems.length>0);layoutSyncGrid();if(!mobileArchive()){const selection=document.querySelector('.sync-selection');if(selection)selection.open=false;}setupMontage();
}
async function loadSyncDay(day){
  if(syncLoading)return;const generation=syncGeneration,items=syncItems.slice();syncLoading=day;
  for(const item of items){resetSyncMedia(item);setSyncStatus(item,'Wczytywanie','loading');}
  try{
    const lists=await Promise.all(items.map(item=>archivePages(`/api/cameras/${item.id}/recordings?date=${encodeURIComponent(day)}`,'recordings',()=>generation===syncGeneration)));
    if(generation!==syncGeneration)return;
    for(let i=0;i<items.length;i++)items[i].records=lists[i].recordings;
    syncDay=day;if(syncHold)syncHold.started=performance.now();
  }catch(error){if(generation===syncGeneration){pauseSync();notify(error.message,'error');}}
  finally{if(generation===syncGeneration)syncLoading=null;}
}
function bindSyncObjects(item,video){
  for(const event of ['seeking','waiting','emptied','error'])video.addEventListener(event,()=>{if(item.video===video)item.overlay.hidden=true;});
  for(const event of ['timeupdate','seeked','loadeddata','canplay','playing','pause','resize','error'])video.addEventListener(event,()=>{if(item.video!==video||!syncItems.includes(item))return;if(['seeked','loadeddata','canplay','playing','error'].includes(event))refreshSyncItem(item);void drawSyncObjects(item);});
}
async function drawSyncObjects(item){
  const video=item.video,record=item.records.find(r=>r.id===item.active),generation=syncGeneration,request=item.request;
  const instant=record&&!record.utc_second&&record.utc_first?Date.parse(record.utc_first)+video.currentTime*1000:NaN;
  const current=()=>!$('sync-view').hidden&&syncItems.includes(item)&&item.video===video&&item.request===request&&generation===syncGeneration&&!syncLoading&&!item.syncTarget&&video.readyState>=2&&!video.seeking&&!video.error;
  if(mobileArchive()||!current()||!Number.isFinite(instant)||!detectionBoxesVisible){item.overlay.hidden=true;return;}
  const paint=()=>{if(!current()||!detectionBoxesVisible)return;const now=Date.parse(record.utc_first)+video.currentTime*1000;paintNativeObjects(item.overlay,video,archiveObservation(item.metadataCache?.frames||[],now));};
  paint();
  if(!item.metadataCache||Math.abs(item.metadataCache.at-instant)>2000){
    if(item.metadataPending||performance.now()<(item.metadataRetryAt||0))return;item.metadataPending=true;
    try{const data=await api(`/api/cameras/${item.id}/metadata-history?at_ms=${Math.round(instant)}`,'GET',null,5000);if(!current()||!detectionBoxesVisible)return;item.metadataCache={at:instant,frames:mergeArchiveObservations(item.metadataCache?.frames||[],data.frames||[],instant)};}
    catch(error){if(current())item.metadataRetryAt=performance.now()+2000;return;}finally{item.metadataPending=false;if(syncItems.includes(item)&&(generation!==syncGeneration||request!==item.request))void drawSyncObjects(item);}
    paint();
  }
}
// A user transport operation owns one fixed UTC position. Do not advance it
// while its initial frames are being fetched. A slow camera cannot block the
// group indefinitely; the deadline is a maximum, never a minimum wait.
const syncHoldLimit=5000,syncCorrectionInterval=5000;
function syncCurrentSeconds(){return syncPlaying&&!syncHold?syncBase+(performance.now()-syncStarted)/1000:syncSeconds;}
function beginSyncHold(){
  if(!syncPlaying)return;
  syncHold={started:performance.now()};
  for(const item of syncItems){item.video.pause();item.video.playbackRate=1;}
}
function syncFrameReady(item){
  const video=item.video;return item.metadataReady&&!item.syncTarget&&video.readyState>=2&&!video.seeking&&!video.error;
}
function syncOffsetBuffered(video,offset){
  for(let i=0;i<(video.buffered?.length||0);i++)if(video.buffered.start(i)<=offset&&offset<video.buffered.end(i)-0.05)return true;
  return false;
}
function advanceSyncItem(item,record){
  const video=item.video;
  if(!item.metadataReady||video.readyState<1||video.error)return;
  const target=item.syncTarget;
  if(target){
    // Coalesce rapid clicks: do not cancel a seek that is already in flight.
    // Its seeked event will apply the newest requested position, if any.
    if(video.seeking)return;
    if(!target.issued){
      const instant=target.instant??syncCurrentSeconds();
      if(!containsInstant(record,instant))return;
      const offset=Math.max(0,instant-Date.parse(record.utc_first)/1000);
      target.issued=true;
      if(Math.abs(video.currentTime-offset)>0.05){video.currentTime=offset;video.playbackRate=1;}
    }
    if(video.seeking||video.readyState<2)return;
    item.syncTarget=null;item.correctedAt=performance.now();
  }
  if(syncHold||!syncPlaying)return;
  const now=syncCurrentSeconds();if(!containsInstant(record,now))return;
  const offset=Math.max(0,now-Date.parse(record.utc_first)/1000);
  // Automatic drift correction is not a new network seek. Only correct into
  // already buffered media, never during startup, buffering or a pending seek.
  if(!video.seeking&&video.readyState>=3&&!item.playPending&&Math.abs(offset-video.currentTime)>1.5&&
      performance.now()-(item.correctedAt??-Infinity)>=syncCorrectionInterval&&syncOffsetBuffered(video,offset)){
    item.correctedAt=performance.now();video.currentTime=offset;video.playbackRate=1;
  }
  if(video.paused&&!video.seeking&&video.readyState>=2&&!item.playPending){
    const attempt=video.play();item.playPending=attempt;
    attempt.catch(()=>{}).finally(()=>{if(item.playPending===attempt)item.playPending=null;});
  }
}
function updateSyncItemStatus(item){
  if(item.active===null)return;
  const video=item.video;
  if(video.error)setSyncStatus(item,'Błąd nagrania','error');
  else if(!syncFrameReady(item)||syncHold||(syncPlaying&&video.paused))setSyncStatus(item,'Wczytywanie','loading');
  else if(!syncPlaying)setSyncStatus(item,'Pauza','ready');
  else setSyncStatus(item,'Odtwarzanie','playing');
}
function finishSyncHold(){
  if(!syncHold||!syncPlaying||syncLoading||cameraDay(syncSeconds*1000)!==syncDay)return;
  const pending=syncItems.some(item=>item.active!==null&&!item.video.error&&!syncFrameReady(item));
  if(pending&&performance.now()-syncHold.started<syncHoldLimit)return;
  syncHold=null;syncBase=syncSeconds;syncStarted=performance.now();
  for(const item of syncItems){const record=item.records.find(r=>r.id===item.active);if(record){advanceSyncItem(item,record);updateSyncItemStatus(item);}}
}
function refreshSyncItem(item){
  if(!syncItems.includes(item)||syncLoading||cameraDay(syncSeconds*1000)!==syncDay)return;
  const record=item.records.find(r=>r.id===item.active);if(!record)return;
  advanceSyncItem(item,record);updateSyncItemStatus(item);finishSyncHold();
}
function renderSync(force=false){
  if(syncLoading||cameraDay(syncSeconds*1000)!==syncDay)return;
  for(const item of syncItems){
    const record=item.records[recordIndexAt(item.records,syncSeconds)];
    if(!record||record.utc_second){if(item.active!==null)resetSyncMedia(item);setSyncStatus(item,record?'Niejednoznaczny czas':'Brak nagrania','gap');continue;}
    if(item.active!==record.id){
      item.overlay.hidden=true;item.metadataCache=null;item.active=record.id;item.playPending=null;item.metadataReady=false;item.correctedAt=null;
      item.syncTarget={instant:force||syncHold||!syncPlaying?syncSeconds:null,issued:false};
      const request=(item.request||0)+1;item.request=request;
      item.video.pause();item.video.playbackRate=1;
      item.video.addEventListener('loadedmetadata',()=>{if(item.request===request&&syncItems.includes(item)){item.metadataReady=true;refreshSyncItem(item);}},{once:true});
      item.video.src=`/api/recordings/${record.id}/file`;
    }else{
      if(force){item.overlay.hidden=true;item.syncTarget={instant:syncSeconds,issued:false};item.video.pause();item.video.playbackRate=1;}
      advanceSyncItem(item,record);
    }
    void drawSyncObjects(item);updateSyncItemStatus(item);
  }
  finishSyncHold();
}
function tickSync(){
  if(!syncPlaying)return;
  syncSeconds=syncCurrentSeconds();if(montagePreview&&syncSeconds>=montagePreview.at(-1).end){const end=montagePreview.at(-1).end;pauseSync();syncSeconds=end;$('sync-clock').textContent=syncClock(end);endMontagePreview();return;}if(montagePreview)showMontageCamera(syncSeconds);const day=cameraDay(syncSeconds*1000);$('sync-clock').textContent=syncClock(syncSeconds);refreshMontageCursor();
  if(day!==syncDay){
    if(!syncLoading){beginSyncHold();const generation=syncGeneration;void loadSyncDay(day).then(()=>{if(generation===syncGeneration&&syncDay===day)renderSync(true);});}return;
  }
  renderSync();
}
async function seekSync(delta){
  if(!syncItems.length||!Number.isFinite(delta))return;
  syncSeconds=syncCurrentSeconds()+delta;syncBase=syncSeconds;syncStarted=performance.now();beginSyncHold();
  $('sync-clock').textContent=syncClock(syncSeconds);refreshMontageCursor();
  const day=cameraDay(syncSeconds*1000);
  // Invalidate any in-flight date request, including a seek back to the loaded day.
  const generation=++syncGeneration;syncLoading=null;
  if(day!==syncDay)await loadSyncDay(day);
  if(generation!==syncGeneration)return;
  renderSync(true);
}
function pauseSync(){if(syncPlaying)syncSeconds=syncCurrentSeconds();syncPlaying=false;refreshMontageCursor();syncHold=null;if(syncTimer)clearInterval(syncTimer);syncTimer=null;for(const item of syncItems){item.video.pause();item.video.playbackRate=1;updateSyncItemStatus(item);}}
for(const button of document.querySelectorAll('[data-sync-seek]'))button.addEventListener('click',()=>{if(montagePreview)endMontagePreview();seekSync(Number(button.dataset.syncSeek)).catch(error=>notify(error.message,'error'));});
$('sync-load').addEventListener('click',async()=>{try{await prepareSync();notify('Widok przygotowany.');}catch(error){notify(error.message,'error');}});
$('sync-play').addEventListener('click',()=>{if(syncPlaying)return;if(!syncItems.length){notify('Najpierw przygotuj widok.');return;}syncBase=syncSeconds;syncStarted=performance.now();syncPlaying=true;beginSyncHold();renderSync(true);syncTimer=setInterval(tickSync,500);});
$('sync-pause').addEventListener('click',pauseSync);
$('ha-form').addEventListener('submit',async(event)=>{event.preventDefault();try{
 const form=event.target;await api('/api/settings/home-assistant','PATCH',{url:form.elements.url.value,token:form.elements.token.value,enabled:form.elements.enabled.checked});form.elements.token.value='';notify('Ustawienia Home Assistant zapisane.');
}catch(error){notify(error.message,'error');}});
$('storage-form').addEventListener('submit',async(event)=>{event.preventDefault();try{
  const value=formData(event.target);const minimum=Math.round(Number(value.minimum)*1e9),buffer=Math.round(Number(value.buffer)*1e9);
  if(!Number.isSafeInteger(minimum)||!Number.isSafeInteger(buffer)||minimum<0||buffer<0)throw new Error('Nieprawidłowe limity.');
  await api('/api/settings/storage','PATCH',{minimum_free:minimum,free_buffer:buffer});$('storage-limit-status').textContent='';notify('Limity miejsca zapisane.');
}catch(error){notify(error.message,'error');}});
$('archive-form').addEventListener('input',()=>{storageDirty=true;});
$('archive-form').addEventListener('submit',async(event)=>{event.preventDefault();
  if(storageRequest||storagePolling||storageCurrent?.change_pending)return;
  if(!window.confirm('Zapisać katalogi? Poprzednie nagrania pozostaną na starej ścieżce. Przy zmianie nagrywanie zostanie chwilowo wstrzymane.'))return;
  const form=event.target,archive=form.elements.archive.value.trim(),exports=form.elements.exports.value.trim(),stage=form.elements.staging.value.trim();
  // A nonempty field is always an explicit choice, even when the archive changes.
  const staging=stage||null;
  const id=Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join('');
  storageDirty=true;storagePolling=true;storageLocalMessage=null;
  try{const result=await api('/api/settings/storage/archive','POST',{archive,exports,...(staging?{staging}:{}),request_id:id});
    if(result.unchanged){storageDirty=false;const current=await api('/api/settings/storage');storageLocalMessage='Katalogi są już ustawione. Nie wprowadzono zmian.';renderStorage(current);}
    else {storageRequest=id;for(const name of ['archive','exports','staging'])form.elements[name].readOnly=true;$('storage-change-status').textContent='Zmiana katalogów oczekuje na przetworzenie.';}
  }catch(error){storageLocalMessage=error.message;$('storage-change-status').textContent=error.message;notify(error.message,'error');}finally{storagePolling=false;}
});
setInterval(pollStorage,3000);
let indexPollPending=false,indexActionPending=false,indexEpoch=0;
function renderIndexState(value){
  const labels={idle:'Oczekiwanie',queued:'W kolejce',running:'Indeksowanie w toku',paused:'Wstrzymane',done:'Zakończono',error:'Błąd indeksowania'};
  $('archive-index-status').textContent=(labels[value.state]||'Brak danych')+(value.error?' ('+value.error+')':'');
  $('archive-index-progress').hidden=!['queued','running'].includes(value.state);
  $('archive-index-run').disabled=indexActionPending||['queued','running'].includes(value.state);
  $('archive-index-pause').disabled=indexActionPending||!['running','queued'].includes(value.state);
  const n=x=>Number(x||0).toLocaleString('pl-PL');
  $('archive-index-counts').textContent='Sprawdzono: '+n(value.scanned)+' | Zapisano / zweryfikowano: '+n(value.accepted)+' | Bez zmian: '+n(value.unchanged)+' | Pominięto (otwarte): '+n(value.skipped)+' | Usunięto pustych: '+n(value.empty_removed)+' | Puste odroczone: '+n(value.empty_deferred)+' | Błędy: '+n(value.failed)+(value.state==='running'&&value.started?' | Średnio: '+n(Math.round((value.scanned||0)/Math.max(1,Date.now()/1000-value.started)))+' plików/s':'');
  if(Number.isInteger(value.units_total))$('archive-index-counts').textContent+=' | Dni kamer: '+n(value.units_done)+' / '+n(value.units_total)+(value.current_camera?' | '+value.current_camera+' '+(value.current_day||''):'');
}
async function pollIndex(){
  if(indexPollPending||indexActionPending||!me||me.role!=='admin'||document.hidden||$('admin-view').hidden||$('archive-index-panel').closest('[data-admin-section]')?.hidden)return;
  indexPollPending=true;const epoch=indexEpoch;
  try{
    const select=$('archive-index-camera'),selected=select.value;
    const options=cameras.map(c=>[c.slug,c.name]).filter(c=>c[0]);
    if(select.options.length!==options.length+1||options.some((c,i)=>select.options[i+1]?.value!==c[0]||select.options[i+1]?.textContent!==c[1])){
      select.replaceChildren(new Option('Wszystkie kamery',''),...options.map(c=>new Option(c[1],c[0])));select.value=selected;
    }
    const value=await api('/api/settings/index');if(epoch===indexEpoch&&!indexActionPending)renderIndexState(value);
  }catch(error){/* storage updates can briefly interrupt polling */}finally{indexPollPending=false;}
}
$('archive-index-run').addEventListener('click',async()=>{
  if(indexActionPending||$('archive-index-run').disabled)return;
  const start=$('archive-index-start').value||null,end=$('archive-index-end').value||null;
  if(Boolean(start)!==Boolean(end)){notify('Podaj obie daty indeksowania lub pozostaw obie puste.','error');return;}
  if(start&&end&&start>end){notify('Data początkowa nie może być późniejsza niż końcowa.','error');return;}
  await submitIndexAction({action:'start',camera:$('archive-index-camera').value||null,start,end});
});
$('archive-index-pause').addEventListener('click',async()=>{
  await submitIndexAction({action:'pause'});
});
async function submitIndexAction(data){
  if(indexActionPending)return;
  indexActionPending=true;indexEpoch++;
  $('archive-index-run').disabled=true;$('archive-index-pause').disabled=true;
  $('archive-index-status').textContent=data.action==='start'?'Przyjmowanie zlecenia…':'Wstrzymywanie…';
  try{
    const value=await api('/api/settings/index','POST',data);
    indexActionPending=false;renderIndexState(value);
  }catch(error){
    indexActionPending=false;$('archive-index-status').textContent='Nie potwierdzono zlecenia - sprawdzanie stanu';
    $('archive-index-run').disabled=false;$('archive-index-pause').disabled=false;
    notify(error.message,'error');await pollIndex();
  }finally{indexActionPending=false;}
}
setInterval(pollIndex,3000);

$('recording-segment-save').addEventListener('click',async()=>{
  const seconds=Number($('recording-segment').value);
  if(!window.confirm('Zmienić długość nowych segmentów RTSP? Procesy zapisu zostaną na krótko ponownie uruchomione.'))return;
  try{await api('/api/settings/recording','PATCH',{segment_seconds:seconds});$('recording-segment-status').textContent='Zapisano. Ustawienie zostanie zastosowane do nowych segmentów RTSP.';}catch(error){$('recording-segment-status').textContent=error.message;}
});
$('protect-range').addEventListener('click',async()=>{
  if(protectionSubmitting)return;
  const camera=activeCamera,generation=exportViewGeneration;protectionSubmitting=true;
  const value=formData($('export-form'));
  try{
    if(!value.start||!value.end)throw new Error('Wybierz początek i koniec zakresu.');
    const request={start_local:value.start,end_local:value.end,start_fold:value.start_fold===''?null:Number(value.start_fold),end_fold:value.end_fold===''?null:Number(value.end_fold),gaps:value.gaps};
    const result=await api(`/api/cameras/${camera.id}/export-protect`,'POST',request);
    if(generation!==exportViewGeneration||camera!==activeCamera)return;
    await loadArchive();if($('protected-panel').open)void refreshProtected();if(generation===exportViewGeneration&&camera===activeCamera)notify(`Ochroną objęto pliki: ${result.files}. Nowo zabezpieczone: ${result.protected}.`);
  }catch(error){if(generation===exportViewGeneration&&camera===activeCamera)notify(error.message,'error');}
  finally{if(generation===exportViewGeneration)protectionSubmitting=false;}
});
$('export-form').addEventListener('submit',async(event)=>{
  event.preventDefault();if(exportSubmitting)return;
  const camera=activeCamera,generation=exportViewGeneration;exportSubmitting=true;const value=formData(event.target);
  try{
    if(!value.start||!value.end)throw new Error('Wybierz zakres czasu.');
    const request={start_local:value.start,end_local:value.end,start_fold:value.start_fold===''?null:Number(value.start_fold),end_fold:value.end_fold===''?null:Number(value.end_fold),gaps:value.gaps};
    const preview=await api(`/api/cameras/${camera.id}/export-preview`,'POST',request);
    if(generation!==exportViewGeneration||camera!==activeCamera||$('archive-view').hidden)return;
    if(preview.gaps.length && !window.confirm(`W zaznaczonym czasie są ${preview.gaps.length} przerwy o łącznym czasie ${Math.round(preview.missing_seconds)} s. Czas wynikowego pliku: ${Math.round(preview.output_seconds)} s. Przygotować plik?`))return;
    const job=await api(`/api/cameras/${camera.id}/export-jobs`,'POST',request);
    if(generation!==exportViewGeneration||camera!==activeCamera){await refreshExports();return;}
    const box=$('export-result');box.replaceChildren(element('p','Eksport w kolejce.'));await refreshExports();
    if(generation!==exportViewGeneration||camera!==activeCamera)return;
    if(exportTimer!==null)clearInterval(exportTimer);let polling=false;
    const timer=setInterval(async()=>{
      if(polling)return;polling=true;
      try{const state=await api(`/api/export-jobs/${job.id}`);if(generation!==exportViewGeneration||camera!==activeCamera||exportTimer!==timer)return;
        const labels={queued:'W kolejce',running:'Przetwarzanie',done:'Gotowe',failed:'Błąd'};const progress=state.status==='running'?' - '+Math.round(Math.max(0,Math.min(1,state.progress))*100)+'%':'';box.replaceChildren(element('p','Status: '+(state.cancel_requested?'Anulowanie':state.cancelled?'Anulowano':labels[state.status]||state.status)+progress));
        if(state.status==='done'){clearInterval(timer);if(exportTimer===timer)exportTimer=null;refreshExports();const link=element('a','Pobierz gotowy MP4');link.href=`/api/export-jobs/${job.id}/file`;box.append(link);}
        if(state.status==='failed'){clearInterval(timer);if(exportTimer===timer)exportTimer=null;refreshExports();box.append(element('p',state.error||'Eksport nie powiódł się.'));}
      }catch(error){clearInterval(timer);if(exportTimer===timer){exportTimer=null;if(generation===exportViewGeneration&&camera===activeCamera)notify(error.message,'error');}}
      finally{polling=false;}
    },3000);
    exportTimer=timer;
  }catch(error){if(generation===exportViewGeneration&&camera===activeCamera)notify(error.message,'error');}
  finally{if(generation===exportViewGeneration)exportSubmitting=false;}
});
if(typeof window.addEventListener==='function'){window.addEventListener('pagehide',()=>stopTalkback());document.addEventListener('visibilitychange',()=>{if(document.hidden)stopTalkback();});}
start();
