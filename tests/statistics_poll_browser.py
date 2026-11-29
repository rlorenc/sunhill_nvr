"""Browser test of visibility-gated statistics refresh and duplicate guard."""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright

js=(Path(__file__).resolve().parents[1]/'src/sunhill_nvr/static/app.js').read_text()
source=js[js.index("let activeAdminSection='overview';"):js.index('async function refreshAdmin()')]
nav=js[js.index('const adminSections='):js.index('for(const section of adminSections)$')]
with sync_playwright() as p:
    browser=p.chromium.launch(executable_path=os.environ.get('SUNHILL_BROWSER_EXECUTABLE','/usr/bin/chromium'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage'])
    page=browser.new_page()
    page.set_content('<div id="admin-view"><p id="camera-statistics-status"></p><div id="manage-cameras"></div>'+''.join(f'<button id="admin-tab-{name}"></button><section data-admin-section="{name}"></section>' for name in ('overview','cameras','users','storage','network','integrations','system','audit'))+'</div>')
    page.evaluate('''()=>{window.$=id=>document.getElementById(id);window.me={role:'admin'};window.adminRefreshGeneration=1;window.requests=0;window.api=()=>{requests++;return new Promise(resolve=>{window.finish=resolve;});};}''')
    page.evaluate(source+'\n'+nav+'\nwindow.test={visible:statisticsSectionVisible,select:selectAdminSection,refresh:refreshCameraStatistics};')
    assert page.evaluate('test.visible()')
    page.evaluate('()=>{test.refresh(1);test.refresh(1);}')
    assert page.evaluate('requests')==1
    page.evaluate('test.select("users")');assert not page.evaluate('test.visible()')
    page.evaluate('test.select("cameras")');assert page.evaluate('test.visible()')
    assert page.evaluate('requests')==1
    page.evaluate('finish({cameras:{},disk:{}})');page.wait_for_timeout(20)
    page.evaluate('test.select("storage")');assert not page.evaluate('test.visible()')
    page.evaluate('test.select("overview")');assert page.evaluate('requests')==2
    page.evaluate('$("admin-view").hidden=true');assert not page.evaluate('test.visible()')
    browser.close()
print('Chromium: visibility-gated statistics and duplicate refresh guard OK')
