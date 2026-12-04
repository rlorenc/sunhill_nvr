"""Exercise the desktop montage editor and touch-device exclusion in Chromium."""
import re, os
from pathlib import Path
from playwright.sync_api import sync_playwright
ROOT=Path(__file__).resolve().parents[1]/'src/sunhill_nvr/static'
html=re.sub(r'<script\b[^>]*>.*?</script>','',(ROOT/'index.html').read_text(),flags=re.S)
js=(ROOT/'app.js').read_text().rstrip();assert js.endswith('start();')
setup=js[:-len('start();')]+r'''
me={timezone:'Europe/Warsaw'};cameras=[{id:1,name:'Drzwi',may_download:true},{id:2,name:'Salon',may_download:true},{id:4,name:'Garaż',may_download:true}];
$('application').hidden=false;$('camera-view').hidden=true;$('login-panel').hidden=true;$('sync-view').hidden=false;
$('sync-start').value='2026-12-01T13:29:00';
for(const camera of cameras){const input=element('input');input.type='checkbox';input.value=camera.id;input.checked=true;$('sync-cameras').append(input);}
window.requests=[];api=async(url,method,body)=>{requests.push({url,method,body});if(url==='/api/time/resolve')return {utc:'2026-12-01T12:29:00Z'};if(url==='/api/montage/jobs')return {id:42};if(url==='/api/montage/preview')return {missing_seconds:0};if(url==='/api/export-jobs/42')return {status:'done'};return {recordings:[]};};
window.prepare=prepareSync;window.setTime=offset=>{syncSeconds=Date.parse('2026-12-01T12:29:00Z')/1000+offset;};window.switchAt=offset=>showMontageCamera(Date.parse('2026-12-01T12:29:00Z')/1000+offset);window.getMontage=()=>montageDraft;void 0;
'''
with sync_playwright() as p:
    browser=p.chromium.launch(executable_path=os.environ.get('SUNHILL_BROWSER_EXECUTABLE','/usr/bin/chromium'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage'])
    page=browser.new_page(viewport={'width':1500,'height':1000});errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
    page.set_content(html);page.add_style_tag(content=(ROOT/'app.css').read_text());page.evaluate(setup);page.evaluate('prepare()')
    cards=page.locator('#sync-grid .sync-card');grid=page.locator('#sync-grid');assert cards.count()==3
    page.evaluate("document.querySelector('#sync-cameras input[value=\"4\"]').checked=false;");page.evaluate('prepare()')
    assert cards.count()==2;assert all(c.bounding_box()['width']>grid.bounding_box()['width']*.48 for c in cards.all())
    page.evaluate("document.querySelector('#sync-cameras input[value=\"4\"]').checked=true;");page.evaluate('prepare()');assert cards.count()==3
    assert all(c.bounding_box()['width']>grid.bounding_box()['width']*.30 for c in cards.all())
    page.evaluate("window.originalVideos=Array.from(document.querySelectorAll('#sync-grid video'))")
    cards.first.locator('.sync-resize').click();assert cards.first.bounding_box()['width']>=grid.bounding_box()['width']-2
    cards.first.locator('.sync-resize').click();assert cards.first.bounding_box()['width']<grid.bounding_box()['width']*.5
    assert page.evaluate("originalVideos.every((v,i)=>v===document.querySelectorAll('#sync-grid video')[i])")
    cards.first.locator('.sync-resize').click();page.evaluate('prepare()');assert not cards.first.locator('.sync-resize').get_attribute('aria-pressed')=='true'
    page.locator('#montage-panel summary').first.click();cards.first.locator('.montage-camera').click();assert page.locator('#montage-track button').count()==1
    page.evaluate('setTime(50)');cards.nth(1).locator('.montage-camera').click()
    page.evaluate('setTime(90)');cards.nth(2).locator('.montage-camera').click()
    # Same-second correction replaces a mark without creating a zero-length segment.
    cards.first.locator('.montage-camera').click();assert page.evaluate('getMontage().marks.map(m=>m.camera_id)')==[1,2,1]
    cards.nth(2).locator('.montage-camera').click()
    # Insert a return to the first camera before the last mark, after rewinding.
    page.evaluate('setTime(75)');cards.first.locator('.montage-camera').click()
    assert page.evaluate('getMontage().marks.map(m=>m.camera_id)')==[1,2,1,4]
    page.evaluate('setTime(120)');page.locator('#montage-end').click();assert page.locator('#montage-track button').count()==4
    page.locator('.montage-edit summary').click();page.locator('.montage-cut input').first.fill('49');page.locator('.montage-cut input').first.press('Tab')
    assert page.evaluate('getMontage().marks[1].start-getMontage().marks[0].start')==49
    page.locator('.montage-edit summary').click();page.locator('#montage-preview').click();page.wait_for_function("!document.getElementById('montage-preview-stop').hidden")
    for offset,name in [(10,'Drzwi'),(50,'Salon'),(80,'Drzwi'),(100,'Garaż')]:
        page.evaluate(f'switchAt({offset})');assert page.locator('#sync-grid .sync-card:visible').count()==1;assert page.locator('#sync-grid .sync-card:visible strong').inner_text()==name
    page.locator('#montage-preview-stop').click();assert page.locator('#sync-grid .sync-card:visible').count()==3
    page.locator('#montage-export').click();page.locator('#montage-result button').click();page.wait_for_selector('#montage-result a');assert page.locator('#montage-result a').get_attribute('href')=='/api/export-jobs/42/file'
    payload=page.evaluate("requests.find(r=>r.url==='/api/montage/jobs').body")
    assert payload=={'montage':[{'camera_id':1,'start':'2026-12-01T12:29:00.000Z','end':'2026-12-01T12:29:49.000Z'},{'camera_id':2,'start':'2026-12-01T12:29:49.000Z','end':'2026-12-01T12:30:15.000Z'},{'camera_id':1,'start':'2026-12-01T12:30:15.000Z','end':'2026-12-01T12:30:30.000Z'},{'camera_id':4,'start':'2026-12-01T12:30:30.000Z','end':'2026-12-01T12:31:00.000Z'}]},payload
    assert not errors,errors
    phone=browser.new_page(viewport={'width':390,'height':844},has_touch=True,is_mobile=True,user_agent='iPhone');phone.set_content(html);phone.add_style_tag(content=(ROOT/'app.css').read_text());phone.evaluate(setup);phone.evaluate('prepare()')
    assert phone.locator('.sync-resize').count()==0;assert phone.locator('#montage-panel').is_hidden();assert phone.locator('.montage-camera').count()==0;assert not phone.evaluate("requests.some(r=>r.url.startsWith('/api/montage'))")
    browser.close();print('Desktop montage 1->2->1->4, out-of-order and same-second edits, preview and payload; adaptive resize and reset, original video nodes, mobile exclusion OK')
