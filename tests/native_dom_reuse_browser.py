"""Chromium: stable native overlay nodes, trails, shrink and invalid frames."""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright
js=(Path(__file__).resolve().parents[1]/'src/sunhill_nvr/static/app.js').read_text()
code=js[js.index('function paintNativeObjects'):js.index('// Approximate alignment')]
with sync_playwright() as p:
    browser=p.chromium.launch(executable_path=os.environ.get('SUNHILL_BROWSER_EXECUTABLE','/usr/bin/chromium'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage'])
    page=browser.new_page();page.set_content('<div id="overlay"></div>')
    page.evaluate('''()=>{window.element=(tag,text,cls)=>{let n=document.createElement(tag);n.className=cls;return n;};window.removedDetection=()=>false;}''')
    page.evaluate("()=>{"+code+''';window.check=()=>{const o=document.getElementById('overlay'),v={videoWidth:100,videoHeight:100,clientWidth:100,clientHeight:100};const obj={id:1,kind:'person',box:[.1,.1,.2,.2]};const f={session:'s',stamp_ms:1000,objects:[obj]};const t={session:null,paths:new Map()};paintNativeObjects(o,v,f,t);const first=o.children[0],dot=o.children[1];paintNativeObjects(o,v,{...f,stamp_ms:2000,objects:[{...obj,box:[.2,.1,.2,.2]}]},t);if(o.children[0]!==first||o.children[1]!==dot||o.children.length!==3||first.style.left!=='20px')throw Error('not reused');paintNativeObjects(o,v,{...f,stamp_ms:3000,objects:[]},t);if(o.children.length||!o.hidden||t.paths.size)throw Error('stale nodes');paintNativeObjects(o,v,f,t);paintNativeObjects(o,v,null,t);if(o.children.length||!o.hidden)throw Error('invalid frame');return true;};}''')
    assert page.evaluate('check()');browser.close();print('Chromium: native overlay node reuse, trails and stale-node removal OK')
