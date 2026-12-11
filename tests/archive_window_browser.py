"""Chromium: single desktop track, four windows, capability evidence and seek controls."""
import os,re
from pathlib import Path
from playwright.sync_api import sync_playwright
ROOT=Path(__file__).resolve().parents[1]/'src/sunhill_nvr/static'
with sync_playwright() as p:
    browser=p.chromium.launch(executable_path=os.environ.get('SUNHILL_BROWSER_EXECUTABLE','/usr/bin/chromium'),headless=True,args=['--no-sandbox','--disable-dev-shm-usage'])
    page=browser.new_page(viewport={'width':1440,'height':1000})
    page.set_default_timeout(5000)
    errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
    page.set_content(re.sub(r'<script\b[^>]*>.*?</script>','',(ROOT/'index.html').read_text(),flags=re.S));page.add_style_tag(content=(ROOT/'app.css').read_text())
    js=(ROOT/'app.js').read_text().rstrip();assert js.endswith('start();')
    page.evaluate(js[:-len('start();')]+'''
        me={timezone:'Europe/Warsaw'};activeCamera={id:1,name:'Test',may_download:true};
        $('application').hidden=false;$('archive-view').hidden=false;$('archive-date').value='2026-11-25';
        records=['05:59:50','11:59:50','17:59:50'].map((time,i)=>({id:i+1,local_time:'2026-11-25T'+time,utc_first:new Date(Date.parse('2026-11-25T'+time+'+01:00')).toISOString(),utc_second:null,duration:20,protected:true}));
        const stamp=s=>Date.parse('2026-11-25T'+s+'+01:00')/1000;
        eventMarkers=[{type:'motion',timestamp:stamp('05:59:59')},{type:'person',timestamp:stamp('11:59:59')},{type:'vehicle',timestamp:stamp('12:00:00')},{type:'animal',timestamp:stamp('23:59:59')}];
        window.probe=code=>eval(code);setArchiveTimelinePosition(43199);renderTimeline();renderEvents();
    ''')
    assert page.locator('#archive-afternoon').count()==0
    assert page.locator('#archive-view .archive-timeline-scrubber').count()==1
    assert page.locator('#archive-window').is_visible()
    assert page.locator('#archive-window option').all_text_contents()==['00:00 - 06:00','06:00 - 12:00','12:00 - 18:00','18:00 - 24:00']
    slider=page.locator('#timeline-position')
    track=page.locator('#timeline-track')
    for i,labels in enumerate([
        ['00:00','01:30','03:00','04:30','06:00'],
        ['06:00','07:30','09:00','10:30','12:00'],
        ['12:00','13:30','15:00','16:30','18:00'],
        ['18:00','19:30','21:00','22:30','24:00'],
    ]):
        start=i*21600
        page.evaluate(f"probe('setArchiveTimelinePosition({start})')")
        assert page.locator('#archive-window').input_value()==str(start)
        assert slider.get_attribute('min')==str(start) and slider.get_attribute('max')==str(start+21599)
        assert page.locator('#archive-ruler').inner_text().split()==labels
        assert track.locator('.timeline-segment').count()==(1 if i in (0,3) else 2)
        assert track.locator('.timeline-protected').count()==(1 if i in (0,3) else 2)
        for segment in track.locator('.timeline-segment').all():
            width=segment.evaluate('el=>parseFloat(el.style.width)')
            assert abs(width-10/21600*100)<1e-5,width
        assert track.locator('.timeline-event').count()==1
        kind=['motion','person','vehicle','animal'][i]
        assert track.locator(f'.timeline-event[data-kind={kind}]').count()==1
        if i==2:assert track.locator('.timeline-event[data-kind=vehicle]').evaluate('el=>el.style.left')=='0%'
    page.evaluate("probe('setArchiveTimelinePosition(43200)')")
    assert page.locator('#archive-legend-face').is_hidden() and page.locator('#archive-legend-plate').is_hidden()
    assert page.locator('#archive-filter-face').evaluate('el=>el.disabled') and page.locator('#archive-filter-plate').evaluate('el=>el.disabled')
    page.evaluate("probe(\"archiveNativeKinds=new Set(['face']);renderTimeline();renderEvents()\")")
    assert page.locator('#archive-legend-face').is_visible() and not page.locator('#archive-filter-face').evaluate('el=>el.disabled')
    page.evaluate("probe(\"eventMarkers.push({type:'plate',timestamp:stamp('13:00:00')});renderTimeline();renderEvents()\")")
    assert page.locator('#archive-legend-plate').is_visible() and page.locator('#timeline-track .timeline-event[data-kind=plate]').count()==1
    page.locator('#event-filter').evaluate("el=>{el.value='plate';el.dispatchEvent(new Event('change'))}")
    assert page.locator('#timeline-track .timeline-event').count()==1 and page.locator('#timeline-track .timeline-event[data-kind=plate]').count()==1
    page.evaluate("probe(\"archiveNativeKinds=new Set();eventMarkers=[];renderTimeline();renderEvents()\")")
    assert page.locator('#event-filter').input_value()=='all' and page.locator('#archive-legend-face').is_hidden() and page.locator('#archive-legend-plate').is_hidden()
    page.evaluate("probe(\"window.seeks=[];timelineMatch=async(value,manual)=>{if(manual)seeks.push(value);return null;};void 0\")")
    for start in (0,21600,43200,64800):
        page.locator('#archive-window').select_option(str(start))
        page.wait_for_function(f"probe('seeks[seeks.length-1]==={start}')")
        assert page.locator('#archive-window').input_value()==str(start)
        slider.scroll_into_view_if_needed();box=slider.bounding_box();page.mouse.click(box['x']+box['width']/2,box['y']+box['height']/2)
        expected=start+10800
        page.wait_for_function(f"probe('Math.abs(seeks[seeks.length-1]-{expected})<120')")
        assert page.evaluate(f"probe('Math.abs(archiveTimelineValue-{expected})<120')")
        slider.press('Home');page.wait_for_function(f"probe('seeks[seeks.length-1]==={start}')")
        slider.press('End');page.wait_for_function(f"probe('seeks[seeks.length-1]==={start+21599}')")
    for boundary in (21600,43200,64800):
        page.evaluate(f"probe('setArchiveTimelinePosition({boundary-1});setArchiveTimelinePosition({boundary})')")
        assert slider.input_value()==str(boundary)
        assert page.locator('#archive-window').input_value()==str(boundary)
    page.evaluate("probe('setArchiveTimelinePosition(86399);setArchiveTimelinePosition(0)')")
    assert slider.input_value()=='0' and page.locator('#archive-window').input_value()=='0'
    assert not errors,errors
    print('Desktop archive: single track, all four windows, boundary clipping, event and protection colours, capability/history filters, window selection, pointer/keyboard seeks and automatic playhead windows OK')
    browser.close()
