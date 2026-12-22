"""Real authenticated HTTP MP4 playback; synthetic camera inventory and metadata."""
import contextlib
import base64
import shutil
import threading
import sys
from socketserver import ThreadingMixIn
from wsgiref.simple_server import make_server, WSGIServer, WSGIRequestHandler
import os
import re
import subprocess
import tempfile
from pathlib import Path
from playwright.sync_api import sync_playwright

SOURCE = Path(__file__).resolve().parents[1] / 'src'
sys.path.insert(0,str(SOURCE))
from mariadb_fixture import NativeCase
from sunhill_nvr import security
from sunhill_nvr.web import Application
ROOT = SOURCE / 'sunhill_nvr/static'

class ThreadedServer(ThreadingMixIn, WSGIServer):
    daemon_threads=True
class QuietHandler(WSGIRequestHandler):
    def log_message(self,*args): pass
    def handle(self):
        try: super().handle()
        except (ConnectionResetError,BrokenPipeError): pass

@contextlib.contextmanager
def fixture_server(root,sample):
    storage=root/'archive';storage.mkdir();exports=root/'exports';exports.mkdir()
    with contextlib.ExitStack() as stack:
        case=NativeCase()
        stack.callback(case.doCleanups)
        case.setUp()
        db=case.db
        security.create_user(db,'admin','long-test-password','admin')
        with db:
            for i in range(1,12):
                db.execute('INSERT INTO cameras VALUES(?,?,?,1)',(i,f'cam-{i}',f'Camera {i}'))
                db.execute("INSERT INTO camera_details(camera_id,main_url,record_mode) VALUES(?,?,'rtsp')",(i,'rtsp://camera/live'))
                for offset,name in [(0,'120000'),(100,'120015')]:
                    file=storage/f'cam-{i}/2026/11/27/{name}.mp4';file.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(sample,file);info=file.stat()
                    db.execute('INSERT INTO recordings VALUES(?,?,?,?,?,?,?,?,?,?)',(i+offset,str(file.relative_to(storage)),f'cam-{i}',f'2026-11-27T12:00:{"00" if not offset else "15"}',f'2026-11-27T11:00:{"00" if not offset else "15"}+00:00',None,15,info.st_size,info.st_mtime_ns,0))
                    db.execute('INSERT INTO recording_identity(relative_path,device,inode,ctime_ns) VALUES(?,?,?,?)',
                               (str(file.relative_to(storage)),str(info.st_dev),str(info.st_ino),str(info.st_ctime_ns)))
        session=security.authenticate(db,'admin','long-test-password','127.0.0.1')
        app=Application(root/'state',storage,exports,allowed_origin='https://nvr.example',archive_lock=root/'archive.lock',
                        control_state=root/'control',database_target=case.target)
        server=make_server('127.0.0.1',0,app,server_class=ThreadedServer,handler_class=QuietHandler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try: yield f'http://127.0.0.1:{server.server_port}',session
        finally: server.shutdown();server.server_close();thread.join(timeout=5)

with tempfile.TemporaryDirectory() as directory:
    sample = Path(directory) / 'sample.mp4'
    subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=c=blue:s=160x90:r=10','-t','15','-c:v','libx264','-pix_fmt','yuv420p','-movflags','+faststart',str(sample)], check=True)
    with fixture_server(Path(directory),sample) as (base,session), sync_playwright() as p:
        browser=p.chromium.launch(executable_path=os.environ.get('SUNHILL_BROWSER_EXECUTABLE','/usr/bin/chromium'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage'])
        page=browser.new_page(viewport={'width':1800,'height':1000}); errors=[]
        page.on('pageerror',lambda error:errors.append(str(error)))
        html=re.sub(r'<script\b[^>]*>.*?</script>','',(ROOT/'index.html').read_text(),flags=re.S)
        # Default: actual authenticated WSGI endpoint. Explicit Blob-only
        # mode is for local restricted browsers, not HTTP acceptance.
        blob_only=os.environ.get('SUNHILL_TEST_BLOB_ONLY')=='1'
        if blob_only:
            page.set_content(html)
            page.evaluate("""sample=>{const url=URL.createObjectURL(new Blob([Uint8Array.from(atob(sample),c=>c.charCodeAt(0))],{type:'video/mp4'}));const src=Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype,'src');Object.defineProperty(HTMLMediaElement.prototype,'src',{...src,set(value){src.set.call(this,value.startsWith('/api/recordings/')?url:value)}})}""",base64.b64encode(sample.read_bytes()).decode())
        else:
            page.context.add_cookies([{'name':'sunhill_session','value':session.token,'url':base}])
            page.route(base+'/fixture',lambda route:route.fulfill(status=200,content_type='text/html',body=html))
            page.goto(base+'/fixture')
        page.add_style_tag(content=(ROOT/'app.css').read_text())
        media_responses=[]
        page.on('response',lambda response:media_responses.append((response.url,response.status)) if '/api/recordings/' in response.url else None)
        js=(ROOT/'app.js').read_text().rstrip();assert js.endswith('start();')
        page.evaluate(js[:-len('start();')]+'''\nme={timezone:'Europe/Warsaw'};cameras=Array.from({length:11},(_,i)=>({id:i+1,name:'Kamera '+(i+1)}));
        $('application').hidden=false;$('camera-view').hidden=true;$('login-panel').hidden=true;$('sync-view').hidden=false;
        $('sync-start').value='2026-11-27T12:00:00';
        for(const camera of cameras){const label=element('label'),input=element('input');input.type='checkbox';input.value=camera.id;input.checked=true;label.append(input,document.createTextNode(camera.name));$('sync-cameras').append(label);}
        api=async url=>url==='/api/time/resolve'?{utc:'2026-11-27T11:00:00Z'}:{recordings:[{id:Number(url.match(/cameras\\/(\\d+)/)[1]),utc_first:'2026-11-27T11:00:00Z',utc_second:null,duration:15}]};
        window.setBoxes=v=>{detectionBoxesVisible=v;renderDetectionBoxes();syncItems.forEach(x=>void drawSyncObjects(x));};window.prepare=prepareSync;window.syncProbe=()=>syncItems;window.setSyncApi=callback=>{api=callback;};void 0;''')
        page.evaluate("""() => {const original=api;detectionBoxesVisible=true;api=async url=>url.includes('/metadata-history')?{frames:[{stamp_ms:Number(url.split('at_ms=')[1]),objects:[{kind:'person',id:'p',box:[.1,.1,.2,.2]}],session:'native:test'}]}:original(url)}""")
        page.evaluate('prepare()');cards=page.locator('#sync-grid .sync-card');assert cards.count()==11
        for card in cards.all():
            video=card.locator('video').bounding_box(); box=card.bounding_box(); header=card.locator('.sync-card-heading').bounding_box()
            assert abs(video['width']/video['height']-16/9)<.03
            assert box['height']-video['height']<=37 and header['height']==34
            assert card.locator('.camera-actions').count()==0
        page.locator('#sync-play').click();page.wait_for_function("document.querySelectorAll('.sync-card-status[data-state=playing]').length===11",timeout=15000)
        page.wait_for_function("Array.from(document.querySelectorAll('#sync-grid .native-object-overlay')).every(o=>!o.hidden&&o.children.length>0)")
        page.wait_for_function("Array.from(document.querySelectorAll('#sync-grid video')).every(v=>v.currentTime>0.3&&!v.paused&&v.readyState>=2&&v.videoWidth>0)")
        if not blob_only:
            assert len({url for url,status in media_responses if status in (200,206)})>=11,media_responses
            assert all(status in (200,206) for _,status in media_responses),media_responses
        page.evaluate('window.setBoxes(false)');assert page.locator('#sync-grid .detection-box:visible').count()==0
        page.evaluate('window.setBoxes(true)')
        page.locator('#sync-pause').click();assert cards.first.locator('.sync-card-status').inner_text()=='Pauza'
        assert page.evaluate("Array.from(document.querySelectorAll('#sync-grid video')).every(v=>v.paused)")
        # All cameras share one clock, including paused seeking and gaps.
        page.locator('[data-sync-seek="10"]').click()
        page.wait_for_function("Array.from(document.querySelectorAll('#sync-grid video')).every(v=>v.paused&&v.currentTime>=10&&v.currentTime<14)")
        page.locator('[data-sync-seek="-10"]').click()
        page.wait_for_function("Array.from(document.querySelectorAll('#sync-grid video')).every(v=>v.paused&&v.currentTime<4)")
        page.locator('[data-sync-seek="60"]').click()
        page.wait_for_function("document.querySelectorAll('.sync-card-status[data-state=gap]').length===11")
        assert page.locator('#sync-grid .detection-box:visible').count()==0
        page.locator('[data-sync-seek="-60"]').click()
        page.wait_for_function("Array.from(document.querySelectorAll('#sync-grid video')).every(v=>v.paused&&v.readyState>=1&&v.currentTime<4)")
        page.locator('#sync-play').click()
        page.wait_for_function("document.querySelectorAll('.sync-card-status[data-state=playing]').length===11")
        page.locator('[data-sync-seek="10"]').click()
        page.wait_for_function("Array.from(document.querySelectorAll('#sync-grid video')).every(v=>!v.paused&&v.currentTime>=10)")
        # Rewind the same MP4 while playing: one explicit seek, no replacement.
        page.evaluate("""() => {window.rewindProbe=window.syncProbe().map(item=>{const video=item.video,descriptor=Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype,'currentTime'),probe={video,request:item.request,source:video.currentSrc,writes:[]};Object.defineProperty(video,'currentTime',{configurable:true,get(){return descriptor.get.call(this)},set(value){probe.writes.push(value);descriptor.set.call(this,value)}});return probe;});}""")
        page.locator('[data-sync-seek="-10"]').click()
        page.wait_for_function("window.syncProbe().every((item,i)=>item.video===rewindProbe[i].video&&!item.video.paused&&!item.video.seeking&&item.video.readyState>=2&&item.video.currentTime<5)")
        page.wait_for_timeout(1000)
        assert page.evaluate("window.syncProbe().every((item,i)=>item.request===rewindProbe[i].request&&item.video.currentSrc===rewindProbe[i].source&&rewindProbe[i].writes.length===1)")
        page.locator('#sync-pause').click()
        # Cross a local midnight while paused, and return to previous day's files.
        page.evaluate("""() => {window.setSyncApi(async url=>url==='/api/time/resolve'?{utc:'2026-11-27T22:59:55Z'}:{recordings:url.includes('/11/recordings')?[]:[{id:Number(url.match(/cameras\\/(\\d+)/)[1])+(url.includes('2026-11-28')?100:0),utc_first:url.includes('2026-11-28')?'2026-11-27T23:00:00Z':'2026-11-27T22:59:45Z',utc_second:null,duration:15}]});document.getElementById('sync-start').value='2026-11-27T23:59:55';}""")
        page.evaluate('prepare()')
        page.locator('[data-sync-seek="10"]').click()
        page.wait_for_function("Array.from(document.querySelectorAll('#sync-grid video')).slice(0,10).every(v=>v.paused&&v.readyState>=1&&Math.abs(v.currentTime-5)<.2)")
        assert cards.last.locator('.sync-card-status').inner_text()=='Brak nagrania'
        assert '28.11' in page.locator('#sync-clock').inner_text()
        page.locator('[data-sync-seek="-10"]').click()
        page.wait_for_function("Array.from(document.querySelectorAll('#sync-grid video')).slice(0,10).every(v=>v.paused&&v.readyState>=1&&Math.abs(v.currentTime-10)<.2)")
        assert '27.11' in page.locator('#sync-clock').inner_text()
        # A contiguous next segment must use the same video element, including all 11 cameras.
        page.evaluate(r"""() => {window.setSyncApi(async url=>url==='/api/time/resolve'?{utc:'2026-11-27T11:00:09Z'}:{recordings:[{id:Number(url.match(/cameras\/(\d+)/)[1]),utc_first:'2026-11-27T11:00:00Z',utc_second:null,duration:15},{id:Number(url.match(/cameras\/(\d+)/)[1])+100,utc_first:'2026-11-27T11:00:15Z',utc_second:null,duration:15}]});document.getElementById('sync-start').value='2026-11-27T12:00:09';}""")
        page.evaluate('prepare()');page.locator('#sync-play').click()
        page.wait_for_function("document.querySelectorAll('.sync-card-status[data-state=playing]').length===11")
        page.evaluate("window.originalVideos=window.syncProbe().map(x=>x.video)")
        assert page.evaluate("window.syncProbe().every(x=>!x.standby&&x.video.playbackRate===1)")
        page.wait_for_function("window.syncProbe().every((x,i)=>x.video===originalVideos[i]&&x.active===i+101)",timeout=10000)
        page.wait_for_function("document.querySelectorAll('.sync-card-status[data-state=playing]').length===11")
        assert page.locator('#sync-grid video').count()==11
        # Every decoder must make progress after the common segment boundary.
        page.evaluate("window.frameCounts=window.syncProbe().map(x=>x.video.getVideoPlaybackQuality().totalVideoFrames)")
        page.wait_for_function("window.syncProbe().every((x,i)=>!x.video.paused&&!x.video.error&&x.video.getVideoPlaybackQuality().totalVideoFrames>frameCounts[i]+3)",timeout=8000)
        page.locator('#sync-pause').click();assert page.evaluate('window.syncProbe().every(x=>!x.standby&&x.video.paused&&x.video.playbackRate===1)')
        page.set_viewport_size({'width':390,'height':844});page.wait_for_timeout(200)
        assert page.evaluate('document.documentElement.scrollWidth')<=390
        assert cards.first.bounding_box()['width']<=390
        assert not errors,errors
        browser.close();print('Chromium sync archive: 11 simultaneous '+('Blob MP4s (no HTTP acceptance)' if blob_only else 'authenticated HTTP MP4s')+', one player per camera, missing recording, synchronized skips, gaps and mobile width OK')
