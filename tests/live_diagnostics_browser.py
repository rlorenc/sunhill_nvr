"""Chromium checks of measured playback diagnostics and native observation timing."""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright

js=(Path(__file__).resolve().parents[1]/'src/sunhill_nvr/static/app.js').read_text()
parts=[js[js.index('function liveDiagnostics('):js.index('function updateLiveHealth(')],js[js.index('function alignedLiveObservation('):js.index('let nativePollBusy=')],js[js.index('let liveRecoveryCursor='):js.index("document.addEventListener?.('visibilitychange'")]]
with sync_playwright() as p:
    browser=p.chromium.launch(executable_path=os.environ.get('SUNHILL_BROWSER_EXECUTABLE','/usr/bin/chromium'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage'])
    page=browser.new_page();page.set_content('<div id="camera-view"></div>')
    page.evaluate('''()=>{window.me={id:1};window.$=id=>document.getElementById(id);window.calls=[];window.cards=Array.from({length:11},(_,i)=>({sunhillRecover(){if(calls.includes(i))return false;calls.push(i);return true;}}));window.liveLayoutCards=()=>cards;}''')
    page.evaluate("()=>{\n"+'\n'.join(parts)+"\nwindow.test={liveDiagnostics,alignedLiveObservation,recoverLivePlayers};}")
    result=page.evaluate('''()=>{const v={currentTime:10,readyState:4,paused:false,seeking:false,buffered:{length:1,start:()=>0,end:()=>14.5},getVideoPlaybackQuality:()=>({totalVideoFrames:130,droppedVideoFrames:7})};const stats=test.liveDiagnostics(v,{now:1000,frames:98,total:100,dropped:2},2000);const state={buffer:[],paths:new Map()};const frame=(t,session='s')=>({stamp_ms:t-50,received_ms:t,sampled_at_ms:t,session,objects:[{kind:'person'}]});let matches=[];for(let t=1000;t<=7000;t+=1000)matches.push(test.alignedLiveObservation(state,v,frame(t))?.received_ms??null);v.paused=true;const paused=test.alignedLiveObservation(state,v,frame(8000));v.paused=false;v.buffered={length:2,start:i=>i===0?0:18,end:i=>i===0?14.5:20};const hole=test.alignedLiveObservation(state,v,frame(9000));v.buffered={length:1,start:()=>0,end:()=>14.5};const newSession=test.alignedLiveObservation(state,v,frame(10000,'new'));for(let i=0;i<6;i++)test.recoverLivePlayers();return {stats,matches,paused,hole,newSession,calls};}''')
    assert result['stats']['fps']==25 and abs(result['stats']['droppedPercent']-100*5/30)<.001
    assert result['matches'][:4]==[None]*4 and result['matches'][4:]==[None,1000,2000],result
    assert result['paused'] is None and result['hole'] is None and result['newSession'] is None
    assert result['calls']==[0,1],result
    page.wait_for_function('calls.length===11',timeout=3000)
    assert sorted(page.evaluate('calls'))==list(range(11))
    page.evaluate('()=>{calls=[];test.recoverLivePlayers();}');assert page.evaluate('calls.length')==2
    browser.close()
print('Chromium diagnostics: browser frame counters, delayed native coordinates, paused/discontinuous video, session reset and fair bounded reconnect OK')
