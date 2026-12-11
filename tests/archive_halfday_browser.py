"""Chromium: two desktop tracks, capability evidence and seek controls."""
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
        records=[{id:1,local_time:'2026-11-25T11:59:50',utc_first:'2026-11-25T10:59:50Z',utc_second:null,duration:20,protected:true}];
        const stamp=s=>Date.parse('2026-11-25T'+s+'+01:00')/1000;
        eventMarkers=[{type:'person',timestamp:stamp('11:59:59')},{type:'vehicle',timestamp:stamp('12:00:00')},{type:'animal',timestamp:stamp('23:59:59')}];
        window.probe=code=>eval(code);setArchiveTimelinePosition(43199);renderTimeline();renderEvents();
    ''')
    assert page.locator('#archive-afternoon').is_visible()
    assert page.locator('#archive-ruler').inner_text().split()==['00:00','03:00','06:00','09:00','12:00']
    assert page.locator('#archive-ruler-pm').inner_text().split()==['12:00','15:00','18:00','21:00','24:00']
    for suffix in ('','-pm'):
        assert page.locator(f'#timeline-track{suffix} .timeline-segment').count()==1
        assert page.locator(f'#timeline-track{suffix} .timeline-protected').count()==1
        width=page.locator(f'#timeline-track{suffix} .timeline-segment').evaluate('el=>parseFloat(el.style.width)')
        assert abs(width-10/43200*100)<1e-5,width
    assert page.locator('#timeline-track .timeline-event[data-kind=person]').count()==1
    assert page.locator('#timeline-track-pm .timeline-event[data-kind=vehicle]').evaluate('el=>el.style.left')=='0%'
    assert page.locator('#timeline-track-pm .timeline-event[data-kind=animal]').count()==1
    assert page.locator('#archive-legend-face').is_hidden() and page.locator('#archive-legend-plate').is_hidden()
    assert page.locator('#archive-filter-face').evaluate('el=>el.disabled') and page.locator('#archive-filter-plate').evaluate('el=>el.disabled')
    page.evaluate("probe(\"archiveNativeKinds=new Set(['face']);renderTimeline();renderEvents()\")")
    assert page.locator('#archive-legend-face').is_visible() and not page.locator('#archive-filter-face').evaluate('el=>el.disabled')
    page.evaluate("probe(\"eventMarkers.push({type:'plate',timestamp:stamp('13:00:00')});renderTimeline();renderEvents()\")")
    assert page.locator('#archive-legend-plate').is_visible() and page.locator('#timeline-track-pm .timeline-event[data-kind=plate]').count()==1
    page.locator('#event-filter').evaluate("el=>{el.value='plate';el.dispatchEvent(new Event('change'))}")
    assert page.locator('#timeline-track-pm .timeline-event').count()==1 and page.locator('#timeline-track .timeline-event').count()==0
    page.evaluate("probe(\"archiveNativeKinds=new Set();eventMarkers=[];renderTimeline();renderEvents()\")")
    assert page.locator('#event-filter').input_value()=='all' and page.locator('#archive-legend-face').is_hidden() and page.locator('#archive-legend-plate').is_hidden()
    page.evaluate("probe(\"window.seeks=[];timelineMatch=async(value,manual)=>{if(manual)seeks.push(value);return null;};void 0\")")
    for suffix,expected in [('',21600),('-pm',64800)]:
        slider=page.locator('#timeline-position'+suffix);slider.scroll_into_view_if_needed();box=slider.bounding_box();page.mouse.click(box['x']+box['width']/2,box['y']+box['height']/2)
        page.wait_for_function(f'probe(\'Math.abs(seeks[seeks.length-1]-{expected})<120\')')
        assert page.evaluate(f"probe('Math.abs(archiveTimelineValue-{expected})<120')")
        slider.press('Home');page.wait_for_function(f"probe('seeks[seeks.length-1]==={0 if not suffix else 43200}')")
        slider.press('End');page.wait_for_function(f"probe('seeks[seeks.length-1]==={43199 if not suffix else 86399}')")
    page.evaluate("probe('setArchiveTimelinePosition(43199);setArchiveTimelinePosition(43200)')")
    assert page.locator('#timeline-position').evaluate("el=>el.classList.contains('inactive-playhead')")
    assert not page.locator('#timeline-position-pm').evaluate("el=>el.classList.contains('inactive-playhead')")
    assert page.locator('#timeline-position-pm').input_value()=='43200'
    assert not errors,errors
    print('Desktop archive: two tracks, noon clipping, events and protection, capabilities/history, filter reset, pointer/keyboard seek and playhead OK')
    browser.close()
