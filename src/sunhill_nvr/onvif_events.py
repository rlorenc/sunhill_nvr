"""Native ONVIF PullPoint alarms for positively identified single-source cameras.

No image decoding. Only explicit recognized alarm topics and class lists are accepted.
Subscription addresses must remain on the configured camera; no redirects.
"""
from __future__ import annotations
import copy
import datetime as dt
import http.client
import time
import urllib.request
import xml.etree.ElementTree as ET
from . import camera_discovery as discovery, onvif_capabilities, workers
from .camera_reboot import target
from .onvif_time import wsse_request
from .home_assistant import _NoRedirect

EVENTS=onvif_capabilities.EVENTS
MEDIA=onvif_capabilities.MEDIA1
SOAP=discovery.SOAP
SCHEMA=discovery.SCHEMA
WSA='http://www.w3.org/2005/08/addressing'
WSNT='http://docs.oasis-open.org/wsn/b-2'
WSNT_ACTION='http://docs.oasis-open.org/wsn/bw-2/SubscriptionManager/'
TOPICS={
    'VideoSource/MotionAlarm':('motion',('State','IsMotion')),
    'RuleEngine/CellMotionDetector/Motion':('motion',('IsMotion',)),
    'RuleEngine/MotionRegionDetector/Motion':('motion',('IsMotion',)),
    'RuleEngine/TamperDetector/Tamper':('tamper',('IsTamper','State')),
    'VideoSource/Tamper':('tamper',('IsTamper','State')),
    # Reolink native topics. Only explicit boolean State; no inference from
    # the presence of a message and no enabling camera-side rules.
    'RuleEngine/MyRuleDetector/PeopleDetect':('person',('State',)),
    'RuleEngine/MyRuleDetector/VehicleDetect':('vehicle',('State',)),
    'RuleEngine/MyRuleDetector/DogCatDetect':('animal',('State',)),
    'RuleEngine/MyRuleDetector/FaceDetect':('face',('State',)),
}

def tag(ns,name):return '{%s}%s'%(ns,name)

def value(node,ns,name):
    child=node.find(tag(ns,name))
    return child.text.strip() if child is not None and child.text else None

def source_tokens(config,services):
    """Require proof of a single physical source, avoiding cross-channel alarms."""
    endpoint=services.get(MEDIA)
    if not endpoint:raise ValueError('Media1 source identity unavailable')
    _,ip,user,password,mode=target(*config)
    root=discovery.soap(endpoint,ip,user,password,MEDIA,'GetVideoSources',mode=mode)
    sources={n.get('token') for n in root.iter(tag(MEDIA,'VideoSources')) if n.get('token')}
    if len(sources)!=1:raise ValueError('single video source not confirmed')
    source=next(iter(sources));tokens={source}
    profiles=discovery.soap(endpoint,ip,user,password,MEDIA,'GetProfiles',mode=mode)
    for node in profiles.iter():
        if node.tag not in (tag(SCHEMA,'VideoSourceConfiguration'),tag(MEDIA,'VideoSourceConfiguration')):continue
        if value(node,SCHEMA,'SourceToken')==source and node.get('token'):tokens.add(node.get('token'))
    return tokens

OBJECT_TOPIC='RuleEngine/ObjectDetection/Object'
OBJECT_CLASSES={'person':'person','vehicle':'vehicle','animal':'animal','face':'face'}

def notifications(root,tokens,class_states=None):
    """Return (rule key, kind, boolean) for explicit native notification states."""
    result=[]
    if class_states is None:class_states={}
    for notification in root.iter(tag(WSNT,'NotificationMessage')):
        topic=value(notification,WSNT,'Topic')
        if not topic:continue
        topic='/'.join(part.split(':')[-1] for part in topic.split('/'))
        if topic not in TOPICS and topic!=OBJECT_TOPIC:continue
        outer=notification.find(tag(WSNT,'Message'))
        msg=outer.find(tag(SCHEMA,'Message')) if outer is not None else None
        if msg is None:continue
        source=msg.find(tag(SCHEMA,'Source'));data=msg.find(tag(SCHEMA,'Data'))
        if data is None and msg.get('PropertyOperation')!='Deleted':continue
        def items(parent):
            return {n.get('Name'):n.get('Value') for n in parent.findall(tag(SCHEMA,'SimpleItem')) if n.get('Name') and n.get('Value') is not None} if parent is not None else {}
        origin=items(source)
        source_fields=[v for k,v in origin.items() if k in ('VideoSourceToken','VideoSourceConfigurationToken','SourceToken')]
        if any(v not in tokens for v in source_fields):continue
        key=(topic,tuple(sorted(origin.items())))
        if topic==OBJECT_TOPIC:
            # ONVIF A.7: complete list of currently detected classes, including
            # an explicit empty list when none remain. Only previously observed
            # classes can be cleared; an empty list proves no new capability.
            previous=class_states.get(key,set())
            fields=items(data)
            if msg.get('PropertyOperation')=='Deleted':current=set()
            elif 'ClassTypes' in fields:
                current={OBJECT_CLASSES[v.lower()] for v in fields['ClassTypes'].split() if v.lower() in OBJECT_CLASSES}
            else:continue
            if len(class_states)>=1024 and key not in class_states:raise ValueError('ONVIF class rule limit')
            if current:class_states[key]=current
            else:class_states.pop(key,None)
            result.extend(((key,kind),kind,kind in current) for kind in sorted(previous|current))
            continue
        kind,keys=TOPICS[topic]
        values={v.lower() for k,v in items(data).items() if k in keys}
        # An explicit deletion ends this one rule, not other active rules.
        if msg.get('PropertyOperation')=='Deleted':state=False
        elif values and values<= {'true','1'}:state=True
        elif values and values<= {'false','0'}:state=False
        else:continue
        key=(topic,tuple(sorted(origin.items())))
        result.append((key,kind,state))
    return result

def request(endpoint,config,namespace,operation,action,fill=None,refs=()):
    _,ip,user,password,mode=target(*config)
    discovery.same_camera(endpoint,ip,('http','https'))
    if mode=='wsse':
        root=ET.fromstring(wsse_request(user,password));body=root.find(tag(SOAP,'Body'));body.clear();header=root.find(tag(SOAP,'Header'))
    else:
        root=ET.Element(tag(SOAP,'Envelope'));header=ET.SubElement(root,tag(SOAP,'Header'));body=ET.SubElement(root,tag(SOAP,'Body'))
    ET.SubElement(header,tag(WSA,'Action')).text=action
    ET.SubElement(header,tag(WSA,'To')).text=endpoint
    import uuid
    ET.SubElement(header,tag(WSA,'MessageID')).text='urn:uuid:'+str(uuid.uuid4())
    reply=ET.SubElement(header,tag(WSA,'ReplyTo'));ET.SubElement(reply,tag(WSA,'Address')).text=WSA+'/anonymous'
    for ref in refs:
        node=copy.deepcopy(ref);node.set(tag(WSA,'IsReferenceParameter'),'true');header.append(node)
    node=ET.SubElement(body,tag(namespace,operation))
    if fill:fill(node)
    manager=urllib.request.HTTPPasswordMgrWithDefaultRealm()
    if user:manager.add_password(None,endpoint,user,password)
    handlers=[urllib.request.ProxyHandler({}),_NoRedirect()]
    if user:handlers.append(urllib.request.HTTPDigestAuthHandler(manager))
    opener=urllib.request.build_opener(*handlers)
    req=urllib.request.Request(endpoint,data=ET.tostring(root,encoding='utf-8',xml_declaration=True),headers={'Content-Type':f'application/soap+xml; charset=utf-8; action="{action}"'},method='POST')
    with opener.open(req,timeout=5) as response:return discovery.parse_xml(response.read(262145))

def subscription(root,ip):
    ref=root.find('.//'+tag(EVENTS,'SubscriptionReference'))
    if ref is None:raise ValueError('missing PullPoint subscription')
    endpoint=value(ref,WSA,'Address')
    discovery.same_camera(endpoint,ip,('http','https'))
    params=ref.find(tag(WSA,'ReferenceParameters'));refs=tuple(params) if params is not None else ()
    # Reference parameters are opaque resource identifiers, not SOAP/security
    # headers. Limit size and prevent injection of addressing/auth headers.
    if len(refs)>8:raise ValueError('too many subscription parameters')
    for node in refs:
        for child in node.iter():
            if child.tag.startswith(('{'+SOAP+'}','{'+WSA+'}')) or 'wssecurity' in child.tag or 'ws-security' in child.tag:raise ValueError('unsafe subscription parameter')
        if len(ET.tostring(node))>4096:raise ValueError('subscription parameter limit')
    return endpoint,refs

def lease_seconds(root,default=60):
    current=next((n.text for n in root.iter() if n.tag.rsplit('}',1)[-1]=='CurrentTime'),None)
    end=next((n.text for n in root.iter() if n.tag.rsplit('}',1)[-1]=='TerminationTime'),None)
    if not current or not end:return default
    seconds=(dt.datetime.fromisoformat(end.replace('Z','+00:00'))-dt.datetime.fromisoformat(current.replace('Z','+00:00'))).total_seconds()
    if seconds<3:raise ValueError('PullPoint lease too short')
    return min(seconds,default)

def run(config,stop,emit):
    services=onvif_capabilities.service_map(config);endpoint=services.get(EVENTS)
    if not endpoint:raise ValueError('ONVIF Events not advertised')
    _,ip,_,_,_=target(*config);tokens=source_tokens(config,services)
    def create(node):ET.SubElement(node,tag(EVENTS,'InitialTerminationTime')).text='PT60S'
    root=request(endpoint,config,EVENTS,'CreatePullPointSubscription',EVENTS+'/EventPortType/CreatePullPointSubscriptionRequest',create)
    address,refs=subscription(root,ip);states={};class_states={};previous=None;last_emit=0
    try:
        renew=time.monotonic()+lease_seconds(root)*.5
        def pull(node):
            ET.SubElement(node,tag(EVENTS,'Timeout')).text='PT1S'
            ET.SubElement(node,tag(EVENTS,'MessageLimit')).text='64'
        def renew_body(node):ET.SubElement(node,tag(WSNT,'TerminationTime')).text='PT60S'
        while not stop.is_set() and workers.writes_permitted():
            if time.monotonic()>=renew:
                root=request(address,config,WSNT,'Renew',WSNT_ACTION+'RenewRequest',renew_body,refs);renew=time.monotonic()+lease_seconds(root)*.5
            root=request(address,config,EVENTS,'PullMessages',EVENTS+'/PullPointSubscription/PullMessagesRequest',pull,refs)
            if root.find('.//'+tag(EVENTS,'PullMessagesResponse')) is None:raise ValueError('invalid PullMessages response')
            def report():
                nonlocal previous,last_emit
                combined={kind:any(k==kind and active for k,active in states.values()) for kind,_ in states.values()}
                now=time.monotonic()
                if combined!=previous or now-last_emit>=8:
                    emit(combined,'onvif-events');previous=combined;last_emit=now
            for key,kind,active in notifications(root,tokens,class_states):
                if len(states)>=1024 and key not in states:raise ValueError('ONVIF rule limit')
                states[key]=(kind,active)
                report()
            report()
            stop.wait(.25)
    finally:
        try:request(address,config,WSNT,'Unsubscribe',WSNT_ACTION+'UnsubscribeRequest',refs=refs)
        except (OSError,ValueError,ET.ParseError,http.client.HTTPException):pass
