"""Exercise the camera source chooser, submitted fields and RTSP reset."""
import os,re
from pathlib import Path
from playwright.sync_api import sync_playwright
ROOT=Path(__file__).resolve().parents[1]/'src/sunhill_nvr/static'
html=re.sub(r'<script\b[^>]*>.*?</script>','',(ROOT/'index.html').read_text(),flags=re.S)
js=(ROOT/'app.js').read_text().rstrip();assert js.endswith('start();')
setup=js[:-len('start();')]+r'''
$('application').hidden=false;$('login-panel').hidden=true;
for(let node=$('camera-form');node;node=node.parentElement){node.hidden=false;if(node.tagName==='DETAILS')node.open=true;}
window.requests=[];api=async(url,method,body)=>{requests.push({url,method,body});return {id:12,source_type:'fully_kiosk',sub_configured:false};};refreshCameras=async()=>{};refreshAdmin=async()=>{};openAdminCamera=()=>{};void 0;
'''
with sync_playwright() as p:
    browser=p.chromium.launch(executable_path=os.environ.get('SUNHILL_BROWSER_EXECUTABLE','/usr/bin/chromium'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage'])
    page=browser.new_page(viewport={'width':1500,'height':1000});page.set_default_timeout(5000);errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
    page.set_content(html);page.add_style_tag(content=(ROOT/'app.css').read_text());page.evaluate(setup)
    form=page.locator('#camera-form');assert form.locator('[name=port]').is_disabled();form.locator('[name=source_type]').select_option('fully_kiosk')
    assert form.locator('[name=username]').is_disabled();assert form.locator('[name=port]').input_value()=='2323';assert form.locator('[name=fps]').input_value()=='1';assert form.locator('[name=password]').get_attribute('required') is not None
    form.locator('[name=ip]').fill('192.168.1.40');form.locator('[name=password]').fill('test&pass');form.locator('[name=name]').fill('Tablet');form.locator('[name=fps]').select_option('3');page.locator('#camera-discover-submit').click()
    page.wait_for_function('requests.length===1 && document.querySelector("#camera-form [name=source_type]").value==="rtsp"')
    payload=page.evaluate('requests[0].body');assert payload['source_type']=='fully_kiosk' and payload['ip']=='192.168.1.40' and payload['fps']=='3' and payload['port']=='2323' and payload['password']=='test&pass' and 'username' not in payload,payload
    assert form.locator('[name=port]').is_disabled();assert not form.locator('[name=username]').is_disabled();assert not errors,errors
    browser.close();print('Fully Kiosk source selector, fields, request and RTSP reset OK')
