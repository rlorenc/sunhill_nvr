"""Chromium archive playback using two real synthetic MP4s, not production data."""
import base64, subprocess, tempfile
import os
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT=Path(__file__).resolve().parents[1]/'src/sunhill_nvr/static'
with tempfile.TemporaryDirectory() as directory:
    samples=[]
    for color,duration in (('red',24),('blue',24),('green',300)):
        path=Path(directory)/(color+'.mp4')
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i',f'color={color}:s=160x90:r=10','-t',str(duration),'-c:v','libx264','-pix_fmt','yuv420p','-movflags','+faststart',str(path)],check=True)
        samples.append(base64.b64encode(path.read_bytes()).decode())
    with sync_playwright() as p:
        browser=p.chromium.launch(executable_path=os.environ.get('SUNHILL_BROWSER_EXECUTABLE','/usr/bin/chromium'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage'])
        page=browser.new_page(viewport={'width':1280,'height':800});errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
        # No network: browser decodes actual media from local Blob URLs.
        html=(ROOT/'index.html').read_text();html=html.replace('<script src="/assets/app.js?v=__SUNHILL_VERSION__" defer></script>','')
        import re
        html=re.sub(r'<script\b[^>]*>.*?</script>','',html,flags=re.S)
        page.set_content(html);page.add_style_tag(content=(ROOT/'app.css').read_text())
        page.evaluate('(samples)=>{window.sampleURLs=samples.map(s=>URL.createObjectURL(new Blob([Uint8Array.from(atob(s),c=>c.charCodeAt(0))],{type:"video/mp4"})));}',samples)
        js=(ROOT/'app.js').read_text();assert js.rstrip().endswith('start();')
        js=js.rstrip()[:-len('start();')]
        page.evaluate(js+'''\nme={timezone:'Europe/Warsaw'};activeCamera={id:1,name:'Test',may_download:true};
        $('application').hidden=false;$('archive-view').hidden=false;$('archive-date').value='2026-11-25';
        records=[{id:1,utc_first:'2026-11-25T12:00:00Z',utc_second:null,duration:24},{id:2,utc_first:'2026-11-25T12:00:24Z',utc_second:null,duration:24}];
        archiveSource=id=>sampleURLs[id-1];
        window.archiveTest={play:()=>playRecord(0,12,true,true),warm:warmArchiveNeighbours,seek:()=>playRecord(1,1,false,true),back:()=>playRecord(0,2,false,true),id:()=>archiveRecordId,count:()=>archiveBuffers.size,clear:clearArchiveBuffers,pending:()=>Boolean(archiveSwitch)};
        window.runArchiveTest=code=>eval(code);archiveTest.play();''')
        page.wait_for_function('document.querySelector("#archive-player").readyState>=2 && Math.abs(document.querySelector("#archive-player").currentTime-12)<0.15')
        page.evaluate('archiveTest.warm()');page.wait_for_function('archiveTest.count()===1 && document.querySelector(".archive-standby").readyState>=2')
        page.evaluate('window.oldVideo=document.querySelector("#archive-player");archiveTest.seek()')
        page.wait_for_function('archiveTest.id()===2 && !archiveTest.pending() && Math.abs(document.querySelector("#archive-player").currentTime-1)<0.15')
        assert page.evaluate('oldVideo!==document.querySelector("#archive-player") && document.querySelector("#archive-player").paused')
        page.locator('#archive-fullscreen').click();page.wait_for_function('document.fullscreenElement?.id==="archive-stage"')
        assert page.locator('#archive-player').bounding_box()['height']>=795
        page.evaluate('archiveTest.back()');page.wait_for_function('archiveTest.id()===1 && !archiveTest.pending() && Math.abs(document.querySelector("#archive-player").currentTime-2)<0.15')
        assert page.evaluate('document.fullscreenElement?.id==="archive-stage"')
        page.locator('#archive-exit-fullscreen').click();page.wait_for_function('!document.fullscreenElement')
        page.evaluate('archiveTest.clear()');assert page.evaluate('archiveTest.count()===0 && document.querySelectorAll("#archive-stage video").length===1')
        # Seek twice while the browser is still opening the file, with an unrelated event present.
        page.evaluate("code=>runArchiveTest(code)","""(async()=>{const video=$('archive-player');video.pause();video.removeAttribute('src');video.load();eventMarkers=[{id:1,timestamp:Date.parse(records[0].utc_first)/1000+5,type:'person'}];playRecord(0,22,false,true);await seekArchive(-10);await seekArchive(-10);})()""")
        page.wait_for_function('document.querySelector("#archive-player").readyState>=2 && Math.abs(document.querySelector("#archive-player").currentTime-2)<0.15')
        assert page.evaluate('archiveTest.id()===1 && document.querySelector("#archive-player").paused')
        # A new seek with no compositor acknowledgement must not show stale boxes.
        # Drop only the first frame callback, accelerate the watchdog, then let
        # the same MP4 decode normally after its one retry.
        page.wait_for_function("runArchiveTest('archivePlaybackIntent.pending===false')")
        page.evaluate("code=>runArchiveTest(code)","""playRecord(0,12,false,true)""")
        page.wait_for_function("runArchiveTest('archivePlaybackIntent.pending===false')")
        page.evaluate("code=>runArchiveTest(code)","""(()=>{
          const video=$('archive-player'),request=video.requestVideoFrameCallback.bind(video),timer=window.setTimeout;
          video.requestVideoFrameCallback=()=>{video.requestVideoFrameCallback=request;return -1;};
          window.setTimeout=(fn,ms,...args)=>timer(fn,ms===60000?700:ms,...args);
          window.seekGeneration=playbackGeneration;window.restoreTimer=()=>{window.setTimeout=timer;};
          $('archive-detection-overlay').hidden=false;$('archive-object-overlay').hidden=false;
          eventMarkers=[{id:9,timestamp:Date.parse(records[0].utc_first)/1000+2,type:'motion',source:'reolink',box:[.1,.1,.2,.2]}];
          seekArchive(-10);drawDetectionOverlay(video,Date.parse(records[0].utc_first)/1000+2);
        })()""")
        assert page.locator('#archive-object-overlay').is_hidden()
        assert page.locator('#archive-detection-overlay').is_hidden()
        assert page.evaluate("runArchiveTest('archivePlaybackIntent.pending')")
        page.wait_for_function("runArchiveTest('playbackGeneration===seekGeneration+2 && archivePlaybackIntent.pending===false && archiveRecordId===1')",timeout=10000)
        page.evaluate('restoreTimer()')
        assert page.evaluate("Math.abs(document.querySelector('#archive-player').currentTime-2)<.15 && document.querySelector('#archive-player').paused")
        # Check rendered pixels rather than only readyState or currentTime.
        screenshot=base64.b64encode(page.locator('#archive-player').screenshot()).decode()
        r,g,b=page.evaluate("""async data=>{const image=new Image();image.src='data:image/png;base64,'+data;await image.decode();const canvas=document.createElement('canvas');canvas.width=image.width;canvas.height=image.height;const ctx=canvas.getContext('2d');ctx.drawImage(image,0,0);return Array.from(ctx.getImageData(Math.floor(image.width/2),Math.floor(image.height/2),1,1).data).slice(0,3);}""",screenshot)
        assert r>150 and g<60 and b<60,(r,g,b)
        # Protection has its own stripe and does not replace recording/event colours.
        page.evaluate("code=>runArchiveTest(code)","records[0].protected=true;eventMarkers=[{id:1,timestamp:1795608002,type:'person'}];renderTimeline()")
        assert page.locator('#timeline-track-pm .timeline-segment').count()==1
        assert page.locator('#timeline-track-pm .timeline-protected').count()==1
        assert page.locator('#timeline-track-pm .timeline-event[data-kind=person]').count()==1
        # Global list is paginated, and unprotect uses the existing audited DELETE endpoint.
        page.evaluate("code=>runArchiveTest(code)","""cameras=[activeCamera];window.protectionCalls=[];window.confirm=()=>true;
        window.protectionRows=[{id:1,camera_id:1,camera_name:'Test',local_time:'2026-11-25T13:00:00',utc_first:'2026-11-25T12:00:00Z',utc_second:null,duration:4,bytes:1024},{id:2,camera_id:1,camera_name:'Test',local_time:'2026-11-25T13:00:04',utc_first:'2026-11-25T12:00:04Z',utc_second:null,duration:4,bytes:1024}];
        api=async(url,method)=>{protectionCalls.push([url,method]);if(method==='DELETE'){protectionRows=protectionRows.filter(r=>r.id!==1);records[0].protected=false;return {protected:false};}if(url.includes('protected-recordings'))return url.includes('before=')?{recordings:protectionRows.slice(1),next_cursor:null}:{recordings:protectionRows.slice(0,1),next_cursor:protectionRows.length>1?'1':null};if(url.includes('/recordings?'))return {recordings:records,next_cursor:null};if(url.includes('/events?'))return {events:[],next_cursor:null};return {days:[]};};
        $('protected-panel').open=true;""")
        page.wait_for_function("document.querySelectorAll('#protected-list .recording-row').length===1")
        page.locator('#protected-more').click();page.wait_for_function("document.querySelectorAll('#protected-list .recording-row').length===2")
        page.locator('#protected-list').get_by_role('button',name='Usuń ochronę').first.click()
        page.wait_for_function("document.querySelectorAll('#protected-list .recording-row').length===1 && document.querySelectorAll('#timeline-track-pm .timeline-protected').length===0")
        assert page.evaluate("protectionCalls.some(([url,method])=>url==='/api/recordings/1/protection'&&method==='DELETE')")
        page.evaluate("code=>runArchiveTest(code)","$('protected-panel').open=false")
        # Only supplied coordinates at the observation time are drawn, never a fabricated box.
        page.evaluate("code=>runArchiveTest(code)","eventMarkers=[{id:99,timestamp:1795608002,type:'person',source:'reolink',box:[0.1,0.2,0.3,0.4]}];drawDetectionOverlay($('archive-player'),1795608002)")
        assert page.locator('#archive-detection-overlay .detection-box').count()==1, page.evaluate("runArchiveTest('JSON.stringify({detectionBoxesVisible, ready:archiveFrameReady($(\"archive-player\")), playbackGeneration, intent:archivePlaybackIntent, count:$(\"archive-detection-overlay\").children.length, events:eventMarkers, seeking:$(\"archive-player\").seeking, state:$(\"archive-player\").readyState})')")
        assert page.locator('#archive-detection-overlay .detection-box').inner_text()==''
        assert page.locator('#archive-detection-overlay .detection-box').evaluate("el=>getComputedStyle(el).borderTopColor")=='rgb(239, 100, 100)'
        page.evaluate("code=>runArchiveTest(code)","paintNativeObjects($('archive-object-overlay'),$('archive-player'),{stamp_ms:1,session:'test',objects:[{kind:'motion',id:9,label:'Ruch',box:[.1,.2,.3,.4]},{kind:'plate',id:10,plate_number:'TEST',box:[.2,.3,.2,.1]},{kind:'face',id:11,face_match:'Name',box:[.3,.4,.2,.1]}]})")
        assert page.locator('#archive-object-overlay .detection-box').count()==3
        assert page.locator('#archive-object-overlay .detection-box').all_inner_texts()==['','','']
        assert page.locator('#archive-object-overlay .detection-box').first.evaluate("el=>getComputedStyle(el).borderTopColor")=='rgb(248, 237, 54)'
        assert page.locator('#archive-detection-overlay .detection-box').bounding_box()['width']>0
        page.evaluate("code=>runArchiveTest(code)","eventMarkers=Array.from({length:24},(_,i)=>({id:i,timestamp:1795608002,type:'person',source:'reolink',box:[0.1,0.2,0.3,0.4]}));drawDetectionOverlay($('archive-player'),1795608002)")
        assert page.locator('#archive-detection-overlay .detection-box').count()==24
        page.evaluate("code=>runArchiveTest(code)","drawDetectionOverlay($('archive-player'),1795608004)")
        assert page.locator('#archive-detection-overlay').is_hidden()
        page.evaluate("code=>runArchiveTest(code)","eventMarkers=[{id:100,timestamp:1795608002,type:'animal'}];drawDetectionOverlay($('archive-player'),1795608002)")
        assert page.locator('#archive-detection-overlay').is_hidden()
        # Calendar renders a real month grid, disables empty days, and highlights indexed days.
        page.evaluate("code=>runArchiveTest(code)","$('archive-date').value='2026-10-23';syncArchiveDateLabel();renderCalendar('2026-10',['2026-10-02','2026-10-23']);$('archive-calendar-panel').open=true;api=async()=>({days:['2026-10-02','2026-10-23']});$('archive-month').value='2026-10'")
        page.wait_for_function("document.querySelectorAll('#calendar-days button.available').length===2")
        assert page.locator('#calendar-days button').count()==31
        assert page.locator('#calendar-days button:disabled').count()==29
        assert page.locator('#calendar-days button[aria-current=date]').inner_text()=='23'
        # Bad newest segment: actual HTML5 decoder fails, then previous real MP4 plays.
        page.evaluate("code=>runArchiveTest(code)","""$('archive-calendar-panel').open=false;playbackGeneration++;clearArchiveBuffers();
        const video=$('archive-player');video.pause();video.removeAttribute('src');video.load();
        const day=cameraDay();$('archive-date').value=day;
        const good={id:1,local_time:day+'T10:00:00',utc_first:day+'T09:00:00Z',utc_second:null,duration:4};
        const bad={id:2,local_time:day+'T10:00:04',utc_first:day+'T09:00:04Z',utc_second:null,duration:4};
        window.badURL=URL.createObjectURL(new Blob(['not a valid mp4'],{type:'video/mp4'}));
        archiveCompatCameras.clear();archiveSource=id=>id===2?badURL:sampleURLs[0];
        api=async url=>url.includes('media-info')?{streams:[{type:'video',codec:'hevc',tag:'hev1'}]}:url.includes('/recordings?')?{recordings:[good,bad],next_cursor:null}:{events:[],next_cursor:null};
        fetch=async()=>({ok:true,status:200,headers:{get:()=> 'video/mp4'}});
        archiveRecordId=null;loadedArchiveDate=null;loadArchive(true);""")
        page.wait_for_function("document.querySelector('#archive-player').readyState>=2 && !document.querySelector('#archive-player').paused && document.querySelector('#archive-playback-note').textContent.includes('Nagranie #2')", timeout=10000)
        assert page.evaluate('archiveTest.id()===1')
        assert 'hevc' in page.locator('#archive-playback-note').inner_text()
        # Simulate a browser that rejects the original tag but accepts its remux.
        page.evaluate("code=>runArchiveTest(code)","""archiveCompatCameras.clear();playbackGeneration++;clearArchiveBuffers();const player=$('archive-player');player.pause();player.removeAttribute('src');player.load();archiveRecordId=null;loadedArchiveDate=null;archiveSource=id=>id===2&&!archiveCompatCameras.has(activeCamera.id)?badURL:sampleURLs[id-1];loadArchive(true);""")
        page.wait_for_function("archiveTest.id()===2 && document.querySelector('#archive-player').readyState>=2 && !document.querySelector('#archive-player').paused && document.querySelector('#archive-playback-note').hidden", timeout=15000)
        # An inflated container duration must not keep playback in the older
        # segment once its verified wall-clock coverage has ended.
        page.evaluate("code=>runArchiveTest(code)","""archiveCompatCameras.clear();clearArchiveBuffers();archiveSource=id=>sampleURLs[id-1];records=[{id:1,utc_first:'2026-11-25T12:00:00Z',utc_second:null,duration:12,indexed_duration:24},{id:2,utc_first:'2026-11-25T12:00:12Z',utc_second:null,duration:24}];$('archive-date').value='2026-11-25';playRecord(0,11,false,false,true);""")
        page.wait_for_function("archiveTest.id()===2 && !document.querySelector('#archive-player').paused",timeout=15000)
        # After a verified index correction there is no inflated indexed_duration;
        # the browser still reports the original container length.
        page.evaluate("code=>runArchiveTest(code)","""clearArchiveBuffers();records=[{id:1,utc_first:'2026-11-25T12:00:00Z',utc_second:null,duration:12},{id:2,utc_first:'2026-11-25T12:00:12Z',utc_second:null,duration:24}];playRecord(0,11,false,false,true);""")
        page.wait_for_function("archiveTest.id()===1 && document.querySelector('#archive-player').readyState>=2",timeout=10000)
        page.wait_for_function("archiveTest.id()===2 && !document.querySelector('#archive-player').paused",timeout=15000)
        # Actual five-minute H.264 file, seek in the middle and near the end.
        page.evaluate("code=>runArchiveTest(code)","""clearArchiveBuffers();records=[{id:3,utc_first:'2026-11-25T12:00:00Z',utc_second:null,duration:300}];playRecord(0,150,false,true,true);""")
        page.wait_for_function("runArchiveTest('archivePlaybackIntent.pending===false && archiveRecordId===3') && Math.abs(document.querySelector('#archive-player').currentTime-150)<.15",timeout=15000)
        page.evaluate("code=>runArchiveTest(code)","playRecord(0,290,false,true)")
        page.wait_for_function("runArchiveTest('archivePlaybackIntent.pending===false') && Math.abs(document.querySelector('#archive-player').currentTime-290)<.15",timeout=15000)
        assert page.evaluate("document.querySelector('#archive-player').paused && document.querySelector('#archive-player').duration>=299")
        # The logo follows the same navigation path as Na żywo, including playback cleanup.
        page.evaluate("code=>runArchiveTest(code)","$('brand-live').disabled=false;$('app-nav').hidden=false;$('camera-view').hidden=true;$('login-panel').hidden=true;ensureLivePlayer=()=>{}")
        page.locator('#brand-live').click()
        assert page.locator('#camera-view').is_visible() and page.locator('#archive-view').is_hidden()
        assert page.locator('#archive-player').evaluate('(e)=>e.paused')
        assert page.locator('#show-cameras').get_attribute('aria-current')=='page'
        page.evaluate("code=>runArchiveTest(code)","view('admin')")
        assert page.locator('#admin-view').is_visible()
        page.locator('#brand-live').focus();page.keyboard.press('Enter')
        assert page.locator('#camera-view').is_visible() and page.locator('#admin-view').is_hidden()
        assert not errors,errors
        browser.close()
        print('Chromium: real MP4 decoding, adjacent prefetch, forward/back seek while paused, full-screen video stage remains active, cleanup OK')
