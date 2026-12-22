"""Browser test of visibility-gated statistics refresh and duplicate guard."""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright

js=(Path(__file__).resolve().parents[1]/'src/sunhill_nvr/static/app.js').read_text()
source=js[js.index("let activeAdminSection='overview';"):js.index('async function refreshAdmin()')]
html=(Path(__file__).resolve().parents[1]/'src/sunhill_nvr/static/index.html').read_text()
nav=js[js.index('let holdsGeneration='):js.index('function openAdminCamera(')]
element=js[js.index('function element('):js.index('function formData(')]
with sync_playwright() as p:
    browser=p.chromium.launch(executable_path=os.environ.get('SUNHILL_BROWSER_EXECUTABLE','/usr/bin/chromium'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage'])
    page=browser.new_page()
    page.set_content(html)
    page.evaluate("document.getElementById('application').hidden=false;document.getElementById('admin-view').hidden=false;")
    page.evaluate('''()=>{window.$=id=>document.getElementById(id);window.me={role:'admin'};window.adminRefreshGeneration=1;window.requests=0;window.api=()=>{requests++;return new Promise(resolve=>{window.finish=resolve;});};}''')
    # Inject a script, not a Playwright expression. A fragment beginning
    # with a function declaration is otherwise parsed as one function.
    page.add_script_tag(content=element+source+'\n'+nav+'\nwindow.test={visible:statisticsSectionVisible,select:selectAdminSection,refresh:refreshCameraStatistics};')
    assert page.evaluate('test.visible()')
    page.evaluate('()=>{test.refresh(1);test.refresh(1);}')
    assert page.evaluate('requests')==1
    page.evaluate('test.select("users")');assert not page.evaluate('test.visible()')
    page.evaluate('test.select("cameras")');assert page.evaluate('test.visible()')
    assert page.evaluate('requests')==1
    page.evaluate('finish({cameras:{},disk:{}})');page.wait_for_timeout(20)
    page.evaluate('test.select("storage")');assert not page.evaluate('test.visible()')
    page.evaluate('test.select("overview")');assert page.evaluate('requests')==2
    page.evaluate('''()=>{
      window.notify=()=>{};window.confirm=()=>true;
      window.api=async(url,method,data)=>{
        if(method==='POST'){window.released={url,data};return {remaining:1};}
        return {alarm:{paused:true,resume_at:1000},exports:[],bytes:10,recordings:[
          {id:11,path:'cam/2026/12/22/140000.mp4',duration:60,bytes:10,holds:[
            {kind:'manual',created:1,created_by:3,ref:'manual'},
            {kind:'backup',event:'ev',incident:'incident',job_id:'job',protocol:'ftp',status:'failed',ref:'alarm'}]}]};
      };
    }''')
    page.locator('#admin-tab-protections').click()
    assert not page.evaluate('test.visible()')
    page.locator('#archive-holds .hold-line button').nth(1).click()
    assert page.evaluate('released')=={'url':'/api/admin/protections','data':{'recording_id':11,'ref':'alarm'}}
    page.evaluate('test.select("overview")')
    page.evaluate('$("admin-view").hidden=true');assert not page.evaluate('test.visible()')
    browser.close()
print('Chromium: visibility-gated statistics and duplicate refresh guard OK')
