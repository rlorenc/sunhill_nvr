import threading,unittest,xml.etree.ElementTree as ET
from unittest.mock import patch
from sunhill_nvr import onvif_events as e

CONFIG=('rtsp://192.168.1.2/main','http://192.168.1.2/onvif/device_service','user','password','digest')

def event(topic='VideoSource/MotionAlarm',state='true',source='source1',rule='r1'):
    return f'<n:NotificationMessage xmlns:n="{e.WSNT}" xmlns:t="{e.SCHEMA}"><n:Topic>tns1:{topic}</n:Topic><n:Message><t:Message PropertyOperation="Changed"><t:Source><t:SimpleItem Name="VideoSourceToken" Value="{source}"/><t:SimpleItem Name="Rule" Value="{rule}"/></t:Source><t:Data><t:SimpleItem Name="State" Value="{state}"/></t:Data></t:Message></n:Message></n:NotificationMessage>'

def pull(*events):return ET.fromstring(f'<s:Envelope xmlns:s="{e.SOAP}"><s:Body><e:PullMessagesResponse xmlns:e="{e.EVENTS}">'+''.join(events)+'</e:PullMessagesResponse></s:Body></s:Envelope>')
def subscription(address='http://192.168.1.2/onvif/sub'):
    return ET.fromstring(f'<e:CreatePullPointSubscriptionResponse xmlns:e="{e.EVENTS}" xmlns:a="{e.WSA}" xmlns:r="urn:resource"><e:SubscriptionReference><a:Address>{address}</a:Address><a:ReferenceParameters><r:Id>42</r:Id></a:ReferenceParameters></e:SubscriptionReference></e:CreatePullPointSubscriptionResponse>')

class PullPointTests(unittest.TestCase):
    def test_only_known_explicit_camera_topics_and_source(self):
        root=pull(event(),event(state='false',rule='r2'),event(topic='RuleEngine/LineCrossDetector/Crossed'),event(source='other'),event(state='unknown'))
        items=e.notifications(root,{'source1'})
        self.assertEqual([(kind,active) for _,kind,active in items],[('motion',True),('motion',False)])
        self.assertNotEqual(items[0][0],items[1][0])
    def test_subscription_address_confined_and_ref_params_preserved(self):
        address,refs=e.subscription(subscription(),'192.168.1.2');self.assertEqual(address,'http://192.168.1.2/onvif/sub');self.assertEqual(refs[0].text,'42')
        for bad in ('http://192.168.1.3/sub','http://user:pass@192.168.1.2/sub','http://127.0.0.1/sub'):
            with self.assertRaises(ValueError):e.subscription(subscription(bad),'192.168.1.2')
    def test_create_pull_aggregate_rule_states_and_unsubscribe(self):
        calls=[];observations=[];stop=threading.Event()
        def request(endpoint,config,namespace,operation,action,fill=None,refs=()):
            calls.append((operation,endpoint,action,refs))
            if operation=='CreatePullPointSubscription':return subscription()
            if operation=='PullMessages':return pull(event(),event(rule='r2'),event(state='false'),event(state='false',rule='r2'))
            if operation=='Unsubscribe':return ET.Element('ok')
            raise AssertionError(operation)
        def emit(states,transport):
            observations.append((states,transport))
            if states=={'motion':False}:stop.set()
        with patch.object(e.onvif_capabilities,'service_map',return_value={e.EVENTS:'http://192.168.1.2/onvif/events'}),patch.object(e,'source_tokens',return_value={'source1'}),patch.object(e,'request',side_effect=request),patch.object(e.workers,'writes_permitted',return_value=True):
            e.run(CONFIG,stop,emit)
        self.assertEqual(observations,[({'motion':True},'onvif-events'),({'motion':False},'onvif-events')]);self.assertEqual([r[0] for r in calls],['CreatePullPointSubscription','PullMessages','Unsubscribe']);self.assertEqual(calls[1][3][0].text,'42')
    def test_multiple_video_sources_fail_closed(self):
        root=ET.fromstring(f'<m:GetVideoSourcesResponse xmlns:m="{e.MEDIA}"><m:VideoSources token="a"/><m:VideoSources token="b"/></m:GetVideoSourcesResponse>')
        with patch.object(e.discovery,'soap',return_value=root):
            with self.assertRaises(ValueError):e.source_tokens(CONFIG,{e.MEDIA:'http://192.168.1.2/onvif/media'})
