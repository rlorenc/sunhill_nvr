"""Exercise the desktop montage editor and touch-device exclusion in Chromium."""
import re, os
from pathlib import Path
from playwright.sync_api import sync_playwright
ROOT=Path(__file__).resolve().parents[1]/'src/sunhill_nvr/static'
html=re.sub(r'<script\b[^>]*>.*?</script>','',(ROOT/'index.html').read_text(),flags=re.S)
js=(ROOT/'app.js').read_text().rstrip();assert js.endswith('start();')
setup=js[:-len('start();')]+r'''
me={timezone:'Europe/Warsaw'};cameras=[{id:1,name:'Drzwi',may_download:true},{id:2,name:'Salon',may_download:true}];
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
    page.locator('#montage-panel summary').click();page.locator('#montage-start').click()
    page.evaluate('setTime(50)');page.locator('.montage-camera').nth(1).click()
    page.evaluate('setTime(120)');page.locator('#montage-end').click();assert page.locator('#montage-track button').count()==2
    page.locator('.montage-cut input').fill('49');page.locator('.montage-cut input').press('Tab')
    assert page.evaluate('getMontage().marks[1].start-getMontage().marks[0].start')==49
    page.locator('#montage-preview').click();page.wait_for_function("!document.getElementById('montage-preview-stop').hidden")
    page.evaluate('switchAt(10)');assert page.locator('#sync-grid .sync-card:visible').count()==1;assert page.locator('#sync-grid .sync-card:visible strong').inner_text()=='Drzwi'
    page.evaluate('switchAt(50)');assert page.locator('#sync-grid .sync-card:visible strong').inner_text()=='Salon'
    page.locator('#montage-preview-stop').click();assert page.locator('#sync-grid .sync-card:visible').count()==2
    page.locator('#montage-export').click();page.locator('#montage-result button').click();page.wait_for_selector('#montage-result a');assert page.locator('#montage-result a').get_attribute('href')=='/api/export-jobs/42/file'
    payload=page.evaluate("requests.find(r=>r.url==='/api/montage/jobs').body")
    assert payload=={'montage':[{'camera_id':1,'start':'2026-12-01T12:29:00.000Z','end':'2026-12-01T12:29:49.000Z'},{'camera_id':2,'start':'2026-12-01T12:29:49.000Z','end':'2026-12-01T12:31:00.000Z'}]},payload
    assert not errors,errors
    phone=browser.new_page(viewport={'width':390,'height':844},has_touch=True,is_mobile=True,user_agent='iPhone');phone.set_content(html);phone.add_style_tag(content=(ROOT/'app.css').read_text());phone.evaluate(setup);phone.evaluate('prepare()')
    assert phone.locator('#montage-panel').is_hidden();assert phone.locator('.montage-camera').count()==0;assert not phone.evaluate("requests.some(r=>r.url.startsWith('/api/montage'))")
    browser.close();print('Desktop montage editor: marks, corrected cut, continuous payload, preview selection, queue/download; mobile hidden, no montage API calls OK')
