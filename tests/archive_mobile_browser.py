"""Touch-emulated Chromium with real local MP4s; not a Safari acceptance test."""
import base64, os, re, subprocess, tempfile
from pathlib import Path
from playwright.sync_api import sync_playwright
ROOT=Path(__file__).resolve().parents[1]/'src/sunhill_nvr/static'
with tempfile.TemporaryDirectory() as directory:
    samples=[]
    for color in ('red','blue'):
        path=Path(directory)/(color+'.mp4')
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i',f'color={color}:s=160x90:r=10','-t','24','-c:v','libx264','-pix_fmt','yuv420p','-movflags','+faststart',str(path)],check=True)
        samples.append(base64.b64encode(path.read_bytes()).decode())
    with sync_playwright() as p:
        browser=p.chromium.launch(executable_path=os.environ.get('SUNHILL_BROWSER_EXECUTABLE','/usr/bin/chromium'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage'])
        page=browser.new_page(viewport={'width':393,'height':852},has_touch=True,is_mobile=True,device_scale_factor=3)
        errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
        page.set_default_timeout(6000)
        page.set_content(re.sub(r'<script\b[^>]*>.*?</script>','',(ROOT/'index.html').read_text(),flags=re.S));page.add_style_tag(content=(ROOT/'app.css').read_text())
        page.evaluate('(samples)=>{window.sampleURLs=samples.map(s=>URL.createObjectURL(new Blob([Uint8Array.from(atob(s),c=>c.charCodeAt(0))],{type:"video/mp4"})));}',samples)
        js=(ROOT/'app.js').read_text().rstrip();assert js.endswith('start();')
        page.evaluate(js[:-len('start();')]+'''\nme={timezone:'Europe/Warsaw'};activeCamera={id:1,name:'Test',may_download:true};
        $('application').hidden=false;renderDetectionBoxes();$('archive-view').hidden=false;$('archive-date').value='2026-11-25';
        records=[{id:1,local_time:'2026-11-25T13:00:00',utc_first:'2026-11-25T12:00:00Z',utc_second:null,duration:24},{id:2,local_time:'2026-11-25T13:00:24',utc_first:'2026-11-25T12:00:24Z',utc_second:null,duration:24}];
        archiveSource=id=>sampleURLs[id-1];window.probe=code=>eval(code);window.oldVideo=$('archive-player');
        oldVideo.requestVideoFrameCallback=()=>{throw Error('Mobile should not wait for compositor callback');};
        playRecord(0,12,true,true);''')
        page.wait_for_function("probe('!archivePlaybackIntent.pending && archiveRecordId===1')")
        assert page.evaluate("probe('mobileArchive() && archiveBuffers.size===0 && $(\"archive-player\")===oldVideo')")
        page.evaluate("probe('warmArchiveNeighbours();playRecord(1,1,false,true)')")
        page.wait_for_function("probe('!archivePlaybackIntent.pending && archiveRecordId===2')")
        assert page.evaluate("probe('archiveBuffers.size===0 && $(\"archive-player\")===oldVideo && oldVideo.paused')")
        page.evaluate("probe('playRecord(1,15,false,true)')");page.wait_for_function("probe('!archivePlaybackIntent.pending && Math.abs(oldVideo.currentTime-15)<.2')");page.evaluate("probe('seekArchive(-10)')")
        page.wait_for_function("probe('!archivePlaybackIntent.pending && Math.abs(oldVideo.currentTime-5)<.2')")
        assert page.evaluate('document.querySelectorAll("#archive-stage video").length===1')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')
        assert page.evaluate('document.querySelector(".archive-transport").getBoundingClientRect().bottom <= document.querySelector("#archive-view .timeline").getBoundingClientRect().top')
        assert page.evaluate('document.querySelector("#archive-view .timeline").getBoundingClientRect().bottom <= document.querySelector(".archive-tools").getBoundingClientRect().top')
        assert page.evaluate('getComputedStyle(document.querySelector("#timeline-position")).touchAction')=='none'
        assert page.locator('#archive-afternoon').is_hidden()
        assert page.evaluate('document.querySelector("#timeline-position").min')=='43200'
        assert page.evaluate('document.querySelector("#timeline-position").max')=='64799'
        assert page.evaluate('document.querySelector("#archive-ruler").textContent')=='12:0013:3015:0016:3018:00'
        assert page.evaluate('getComputedStyle(document.querySelector("#archive-detection-boxes")).display')=='none'
        assert page.evaluate('getComputedStyle(document.querySelector("#motion-search-panel")).display')=='none'
        assert page.evaluate('document.querySelectorAll("#timeline-track .timeline-event").length')==0
        # Actual touch input through Chromium's device protocol. One commit, not a series of seeks.
        page.evaluate("probe('window.matches=0;timelineMatch=async()=>{matches++;return {index:0,offset:8};};void 0;')")
        slider=page.locator('#archive-touch-target');slider.scroll_into_view_if_needed();box=slider.bounding_box();x=box['x']+box['width']*.55;y=box['y']+box['height']/2
        page.touchscreen.tap(x,y)
        page.wait_for_function("probe('!archivePlaybackIntent.pending && archiveRecordId===1 && matches===1')")
        assert page.evaluate("probe('oldVideo===$(\"archive-player\") && archiveBuffers.size===0 && matches===1')")
        assert not errors,errors
        print('Mobile archive: single video, cross-segment seek, rapid -10, touch single commit, layout and compositor-independent readiness OK')
        browser.close()
