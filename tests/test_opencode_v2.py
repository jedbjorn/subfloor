import sys,unittest,threading
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'.super-coder/scripts'))
from conversation_adapters.opencode_v2 import V2Transport,provider_projection
from conversation_adapters.opencode import _OpenCodeProjection,OpenCodeAdapter,_http_transport,connected_models
from conversation_adapters.base import AdapterError,checked_version_compatibility,load_manifest

# Required fields from installed v2.6.3 OpenAPI Session.Info and Inbox models.
def session_info(directory='/tmp', **extra):
 return {'id':'ses_real','projectID':'prj_fixture','cost':0,
  'tokens':{'input':0,'output':0,'reasoning':0,'cache':{'read':0,'write':0}},
  'time':{'created':1,'updated':2,'busy':1,'idle':2},
  'location':{'directory':directory},**extra}
def inbox(kind='user',session='ses_real'):
 return {'id':'msg_queued_'+kind,'sessionID':session,'time':{'created':3},
  'type':kind,'delivery':'steer','payload':{'text':'hello'} if kind=='user' else {}}

class Fake:
 def __init__(self):self.calls=[];self.dispatched=threading.Event()
 def request(self,method,path,**kw):
  self.calls.append((method,path,kw))
  if path.endswith('/prompt'):
   self.dispatched.set();return {'data':inbox()}
  if path.endswith('/compact'):return {'data':inbox('compaction')}
  if path=='/api/session':return {'data':session_info((kw.get('body') or {}).get('location',{}).get('directory','/tmp'))}
  if method=='GET' and path=='/api/session/ses_real':return {'data':session_info()}
  if path.endswith('/interrupt'):return {'interrupted':False}
  if path=='/api/info':return {'version':'2.6.3'}
  return {'data':{}}
 def stream(self,path,**kw):self.calls.append(('STREAM',path,kw));return iter([])

class V2Tests(unittest.TestCase):
 def test_queued_items_do_not_become_sessions(self):
  import tempfile
  from conversation_adapters.base import ConversationContext,NativeTurn
  class Native(Fake):
   def request(self,method,path,**kw):
    if method=='GET' and path.startswith('/api/session/'):
     self.calls.append((method,path,kw))
     if path!='/api/session/ses_real':raise AdapterError('HARNESS_SESSION_LOST','not a session')
     return {'data':session_info(str(worktree))}
    return super().request(method,path,**kw)
   def stream(self,path,**kw):
    def events():
     assert self.dispatched.wait(2)
     yield {'type':'session.execution.started','data':{'sessionID':'ses_real'}}
     yield {'type':'session.execution.succeeded','data':{'sessionID':'ses_real'}}
    return events()
  with tempfile.TemporaryDirectory() as d:
   worktree=Path(d);context=ConversationContext(worktree=worktree,provider='p',model='m')
   for endpoint,body in [('message',{'parts':[{'text':'hello'}]}),('summarize',{'providerID':'p','modelID':'m'})]:
    with self.subTest(endpoint=endpoint):
     native=Native();transport=V2Transport(native);adapter=OpenCodeAdapter(transport=transport)
     transport.request('POST','/session',query={'directory':d},body={})
     queued=transport.request('POST','/session/ses_real/'+endpoint,body=body)
     self.assertTrue(queued['id'].startswith('msg_'))
     self.assertEqual(list(transport.sessions),['ses_real'])
     self.assertEqual(transport.request('GET','/session/status',query={'directory':d}),{'ses_real':{'type':'idle'}})
     self.assertEqual(adapter.inspect('ses_real',context).state,'idle')
     lost=NativeTurn(harness='opencode',session_ref='ses_real',run_ref='r',worktree=worktree)
     self.assertEqual(adapter.reconcile(lost,context).outcome,'unknown')
     native.dispatched.clear()
     with patch.object(adapter,'_prepare_shell_environment'),patch.object(adapter,'_prepare_live_route'):
      turn=adapter.resume('ses_real',context,'again');self.assertEqual(list(adapter.stream(turn))[-1].type,'run.completed')
     self.assertEqual(adapter.reconcile(turn,context).outcome,'succeeded')
     self.assertEqual(adapter.inspect('ses_real',context).state,'idle')
     self.assertEqual(list(transport.sessions),['ses_real'])
     self.assertFalse(any('/msg_' in path for _,path,_ in native.calls))

 def test_session_and_inbox_ownership(self):
  class Wrong(Fake):
   def request(self,method,path,**kw):
    result=super().request(method,path,**kw)
    if path.endswith(('/prompt','/compact')):result['data']['sessionID']='ses_other'
    elif path.startswith('/api/session'):result={'data':session_info(id='ses_other')}
    return result
  for path,method,body in [('/session/ses_real','GET',None),('/session','POST',{'id':'ses_real'}),('/session/ses_real/message','POST',{'parts':[{'text':'hi'}]}),('/session/ses_real/summarize','POST',{'providerID':'p','modelID':'m'})]:
   t=V2Transport(Wrong())
   with self.subTest(path=path),self.assertRaises(AdapterError) as error:t.request(method,path,body=body)
   self.assertEqual(error.exception.code,'HARNESS_SESSION_LOST');self.assertEqual(t.sessions,{})
  t=V2Transport(Fake())
  with self.assertRaises(AdapterError):t.request('GET','/session/ses_real',query={'directory':'/elsewhere'})
  self.assertEqual(t.sessions,{})

 def test_model_projection(self):
  x=provider_projection({'data':[{'enabled':True,'providerID':'exact','id':'nested/model','variants':[{'id':'custom'}]},{'enabled':False}]})
  row=connected_models(x)[0]
  self.assertEqual(row['id'],'exact/nested/model');self.assertEqual(row['native_option_ids'],['custom'])
 def test_bad_variants(self):
  for variants in [None,{},[{'id':'x'},{'id':'x'}],[{}]]:
   with self.assertRaises(AdapterError):provider_projection({'data':[{'enabled':True,'providerID':'p','id':'m','variants':variants}]})
 def test_routes(self):
  f=Fake();t=V2Transport(f)
  self.assertEqual(t.request('POST','/session',query={'directory':'/tmp'},body={'permission':[{'permission':'*','pattern':'*','action':'allow'}]})['id'],'ses_real')
  self.assertEqual(f.calls[-1][2]['body']['location'],{'directory':'/tmp'})
  self.assertEqual(f.calls[-1][2]['body']['permissions'],[{'action':'*','resource':'*','effect':'allow'}])
  t.request('POST','/session/ses_real/message',body={'parts':[{'text':'hello'}],'model':{'providerID':'p','modelID':'m'},'variant':'exact'})
  self.assertEqual(f.calls[-2],('POST','/api/session/ses_real/model',{'body':{'model':{'providerID':'p','id':'m','variant':'exact'}}}))
  self.assertEqual(f.calls[-1],('POST','/api/session/ses_real/prompt',{'body':{'text':'hello'}}))
  self.assertFalse(t.request('POST','/session/ses_real/abort'))
  t.request('POST','/session/ses_real/summarize',body={'providerID':'new','modelID':'selected','variant':'high'})
  self.assertEqual(f.calls[-2],('POST','/api/session/ses_real/model',{'body':{'model':{'providerID':'new','id':'selected','variant':'high'}}}))
  self.assertEqual(f.calls[-1],('POST','/api/session/ses_real/compact',{'body':{}}))
  t.stream('/event');self.assertEqual(f.calls[-1][1],'/api/event')
 def test_stream(self):
  p=_OpenCodeProjection()
  def event(kind,**data):return {'type':kind,'data':{'sessionID':'ses_real',**data}}
  for kind,want in [('session.execution.started','run.started'),('session.execution.succeeded','run.completed'),('session.execution.failed','run.failed'),('session.execution.interrupted','run.interrupted')]:
   self.assertEqual(p.normalize(event(kind))[0].type,want)
  self.assertEqual(p.normalize(event('session.text.delta',delta='hi'))[0].payload['text'],'hi')
  self.assertEqual(p.normalize(event('session.tool.called',id='t'))[0].type,'tool.started')
  self.assertEqual(p.normalize(event('session.tool.failed',id='t'))[0].type,'tool.completed')
  self.assertEqual(p.normalize(event('session.compaction.delta',delta='hidden')),[])
  p.last_context_tokens=13000
  events=p.normalize(event('session.compaction.ended',reason='manual',text='private',tokens={'input':450,'output':40,'reasoning':3,'cache':{'read':20,'write':0}}))
  self.assertEqual(events[0].payload,{'trigger':'manual','tokens_before':13000})
  self.assertEqual(events[1].type,'usage')
  self.assertEqual(events[1].payload,{'tokens':{'input':450,'output':40,'reasoning':3,'cache':{'read':20,'write':0}},'scope':'request'})
  self.assertEqual(p.last_context_tokens,13000)
  self.assertNotIn('private',str(events))
  self.assertEqual(OpenCodeAdapter._session_of(event('session.text.delta',delta='hi')),'ses_real')
 def test_ranges(self):
  c=load_manifest('opencode')['conversation']
  self.assertEqual(checked_version_compatibility(harness='opencode',compatibility=c,version='1.18.9').compatibility,'verified')
  self.assertEqual(checked_version_compatibility(harness='opencode',compatibility=c,version='2.6.3').maximum_version_exclusive,'2.7.0')
  for version in ['opencode v2.0.0','opencode v2.7.0','opencode v3.0.0']:
   with patch('conversation_adapters.opencode.harness_versions.probe',return_value=version):
    with self.assertRaises(AdapterError):_http_transport('http://127.0.0.1:1')
 def test_browser_lifecycle_and_recovery(self):
  import tempfile
  from conversation_adapters.base import ConversationContext,NativeTurn
  class Native(Fake):
   def request(self,method,path,**kw):
    if method=='GET' and path=='/api/session/ses_real':
     self.calls.append((method,path,kw))
     return {'data':session_info(str(worktree),model={'providerID':'p','id':'m'})}
    return super().request(method,path,**kw)
   def stream(self,path,**kw):
    self.calls.append(('STREAM',path,kw))
    def events():
     assert self.dispatched.wait(2), 'stream must follow prompt dispatch'
     yield from [{'type':'session.text.delta','data':{'sessionID':'other','delta':'wrong'}},
      {'type':'session.execution.started','data':{'sessionID':'ses_real'}},
      {'type':'session.text.delta','data':{'sessionID':'ses_real','delta':'hello'}},
      {'type':'session.execution.succeeded','data':{'sessionID':'ses_real'}}]
    return events()
  with tempfile.TemporaryDirectory() as d:
   worktree=Path(d);native=Native();adapter=OpenCodeAdapter(transport=V2Transport(native))
   context=ConversationContext(worktree=worktree,provider='p',model='m')
   with patch.object(adapter,'_prepare_shell_environment'),patch.object(adapter,'_prepare_live_route'):
    turn=adapter.start(context,'hi');events=list(adapter.stream(turn))
    self.assertEqual([e.payload['text'] for e in events if e.type=='assistant.delta'],['hello'])
    self.assertEqual(events[-1].type,'run.completed')
    self.assertEqual(adapter.reconcile(turn,context).outcome,'succeeded')
    native.dispatched.clear()
    resumed=adapter.resume('ses_real',context,'again');self.assertEqual(resumed.session_ref,'ses_real')
    list(adapter.stream(resumed))
    self.assertEqual(adapter.inspect('ses_real',context).state,'idle')
    unknown=NativeTurn(harness='opencode',session_ref='ses_real',run_ref='r',worktree=worktree)
    self.assertEqual(adapter.reconcile(unknown,context).outcome,'unknown')
 def test_submission_failure_propagates(self):
  class Failing(Fake):
   def request(self,*a,**kw):raise AdapterError('HARNESS_UNAVAILABLE','fixture failure')
  with self.assertRaises(AdapterError):V2Transport(Failing()).request('POST','/session/ses_real/message',body={'parts':[{'text':'hi'}]})

 def test_interactive_exact_variant(self):
  import route_bindings,route_transport
  binding,definition=route_bindings.live_native_v3_binding('opencode','p/m','m','exact')
  with patch('route_transport.harness_versions.probe',return_value='opencode v2.6.3'):
   projected=route_transport.project(binding,definition,interface='interactive')
  self.assertEqual(projected.model,'p/m')
  self.assertEqual(projected.argument_tail,('--model','p/m#exact'))

 def test_adapter_compaction_interrupt_and_failure(self):
  import tempfile
  from conversation_adapters.base import ConversationContext
  class Stream:
   def __init__(self,native):self.native=native;self.closed=threading.Event()
   def close(self):self.closed.set()
   def __iter__(self):
    n=self.native
    assert n.dispatched.wait(2), 'native event preceded dispatch'
    def event(kind,**data):return {'type':kind,'data':{'sessionID':'ses_real',**data}}
    yield event('session.execution.started')
    if n.mode=='timeout':
     self.closed.wait(2)
     return
    if n.mode in ('compact','compact-failed','compact-interrupted','compact-timeout'):
     yield event('session.compaction.delta',delta='private summary')
     yield event('session.compaction.ended',reason='manual',text='private summary',tokens={'input':450,'output':40,'reasoning':0,'cache':{'read':20,'write':0}})
     if n.mode=='compact-timeout':
      self.closed.wait(2)
      return
     yield event({'compact':'session.execution.succeeded','compact-failed':'session.execution.failed','compact-interrupted':'session.execution.interrupted'}[n.mode])
    elif n.mode in ('missing-marker','foreign-marker','late-marker'):
     if n.mode=='foreign-marker':yield event('session.compaction.ended',sessionID='OTHER',reason='manual',text='foreign')
     yield event('session.execution.succeeded')
     if n.mode=='late-marker':yield event('session.compaction.ended',reason='manual',text='late')
    elif n.mode=='compact-failure':yield event('session.execution.failed')
    elif n.mode=='compact-interruption':yield event('session.execution.interrupted')
    elif n.mode=='interrupt':
     yield event('session.text.delta',delta='running')
     assert n.interrupted.wait(2), 'terminal preceded live interrupt request'
     yield event('session.execution.interrupted')
    else:yield event('session.execution.failed',error={'message':'fixture execution failed'})
  class Native(Fake):
   def __init__(self,mode):super().__init__();self.mode=mode;self.interrupted=threading.Event()
   def request(self,method,path,**kw):
    if path=='/api/session/ses_real' and method=='GET':return {'data':session_info(str(worktree))}
    if path.endswith('/compact'):self.calls.append((method,path,kw));self.dispatched.set();return {'data':inbox('compaction')}
    if path.endswith('/interrupt'):self.calls.append((method,path,kw));self.interrupted.set();return {'interrupted':True}
    return super().request(method,path,**kw)
   def stream(self,path,**kw):return Stream(self)
  with tempfile.TemporaryDirectory() as d:
   worktree=Path(d);context=ConversationContext(worktree=worktree,provider='p',model='m',context_tokens=13000)
   for mode in ('compact','timeout','interrupt','failed','missing-marker','foreign-marker','late-marker','compact-failure','compact-interruption','compact-failed','compact-interrupted','compact-timeout'):
    with self.subTest(mode=mode):
     native=Native(mode);adapter=OpenCodeAdapter(transport=V2Transport(native))
     with patch.object(adapter,'_prepare_shell_environment'),patch.object(adapter,'_prepare_live_route'),patch('conversation_adapters.opencode.COMPACT_SETTLE_SECONDS',0.03),patch('conversation_adapters.opencode.COMPACT_REQUEST_SECONDS',0.1):
      turn=adapter.compact('ses_real',context) if mode not in ('interrupt','failed') else adapter.start(context,'hi')
      events=[]
      if mode in ('timeout','missing-marker','foreign-marker','late-marker','compact-timeout'):
       with self.assertRaises(AdapterError) as error:events.extend(adapter.stream(turn))
       self.assertEqual(error.exception.code,'HARNESS_COMPACT_INCOMPLETE' if mode in ('missing-marker','foreign-marker','late-marker') else 'HARNESS_COMPACT_TIMEOUT')
       self.assertTrue(native.interrupted.is_set())
      else:
       for event in adapter.stream(turn):
        events.append(event)
        if mode=='interrupt' and event.type=='assistant.delta':
         self.assertFalse(turn.metadata['dispatch_pending'])
         adapter.interrupt(turn)
         self.assertTrue(turn.metadata['interrupt_acknowledged'])
       self.assertEqual(events[-1].type,{'compact':'run.completed','interrupt':'run.interrupted','failed':'run.failed','compact-failure':'run.failed','compact-interruption':'run.interrupted','compact-failed':'run.failed','compact-interrupted':'run.interrupted'}[mode])
       if mode=='compact':
        self.assertEqual([e.payload for e in events if e.type=='context.compacted'],[{'trigger':'manual','tokens_before':13000}])
        self.assertEqual([e.payload for e in events if e.type=='usage'],[{'tokens':{'input':450,'output':40,'reasoning':0,'cache':{'read':20,'write':0}},'scope':'request'}])
        self.assertFalse(any(e.type=='assistant.delta' for e in events))
      self.assertNotIn('workers',turn.metadata)
      self.assertTrue(native.dispatched.is_set())

 def test_compaction_selection_fallback_and_failure(self):
  f=Fake();t=V2Transport(f)
  t.sessions['ses_real']={'model':{'providerID':'old','id':'stored','variant':'exact'}}
  for body,want in [({'providerID':'old','modelID':'stored'}, {'providerID':'old','id':'stored','variant':'exact'}),
                    ({'providerID':'new','modelID':'selected'}, {'providerID':'new','id':'selected'}),
                    ({'providerID':'old','modelID':'stored','variant':None}, {'providerID':'old','id':'stored'})]:
   t.request('POST','/session/ses_real/summarize',body=body)
   self.assertEqual(f.calls[-2],('POST','/api/session/ses_real/model',{'body':{'model':want}}))
   self.assertEqual(f.calls[-1][1],'/api/session/ses_real/compact')
  class Failing(Fake):
   def request(self,*a,**kw):
    self.calls.append(a)
    raise AdapterError('HARNESS_UNAVAILABLE','selection failed')
  f=Failing()
  with self.assertRaises(AdapterError):V2Transport(f).request('POST','/session/ses_real/summarize',body={'providerID':'p','modelID':'m'})
  self.assertEqual(len(f.calls),1)
  self.assertEqual(f.calls[0][1],'/api/session/ses_real/model')

 def test_adapter_compaction_model_priority(self):
  import tempfile,route_bindings
  from conversation_adapters.base import ConversationContext
  class Native(Fake):
   def request(self,method,path,**kw):
    if method=='GET' and path=='/api/session/ses_real':
     self.calls.append((method,path,kw))
     return {'data':session_info(str(worktree),model={'providerID':'old','id':'stored','variant':'retained'})}
    return super().request(method,path,**kw)
  with tempfile.TemporaryDirectory() as d:
   worktree=Path(d)
   binding,_=route_bindings.live_native_v3_binding('opencode','new/selected','selected','high')
   for context,want in [(ConversationContext(worktree=worktree,route_binding=binding),{'providerID':'new','id':'selected','variant':'high'}),
                        (ConversationContext(worktree=worktree),{'providerID':'old','id':'stored','variant':'retained'})]:
    native=Native();adapter=OpenCodeAdapter(transport=V2Transport(native))
    with patch.object(adapter,'_prepare_shell_environment'),patch.object(adapter,'_prepare_live_route'):
     turn=adapter.compact('ses_real',context)
     adapter._summarize('ses_real',context,turn.metadata['summarize_model'])
    self.assertEqual(native.calls[-2],('POST','/api/session/ses_real/model',{'body':{'model':want}}))
    self.assertEqual(native.calls[-1][1],'/api/session/ses_real/compact')

 def test_compaction_usage_sanitized_and_optional(self):
  p=_OpenCodeProjection();p.last_context_tokens=0
  for tokens in (None,{}, {'input':True,'output':-1,'reasoning':float('nan'),'cache':{'read':'secret','write':1.5}}):
   events=p.normalize({'type':'session.compaction.ended','data':{'sessionID':'ses_real','reason':'auto','text':'hidden','tokens':tokens}})
   self.assertEqual(len(events),1)
   self.assertEqual(events[0].payload,{'trigger':'auto','tokens_before':0})
  self.assertEqual(p.last_context_tokens,0)

 def test_regular_step_cache_accounting(self):
  p=_OpenCodeProjection()
  def step(tokens):return p.normalize({'type':'session.step.ended','data':{'sessionID':'ses_real','assistantMessageID':'m','tokens':tokens}})
  tokens={'input':346,'output':13,'reasoning':0,'cache':{'read':44,'write':0}}
  first=step(tokens)
  self.assertEqual(first[0].payload['tokens'],tokens)
  self.assertEqual(first[0].payload['context_tokens'],390)
  self.assertEqual(step(tokens),[])
  tokens['cache']['read']=99
  self.assertEqual(step(tokens)[0].payload['context_tokens'],445)
  self.assertEqual(step(tokens),[])
  self.assertEqual(step({'cache':{'read':0,'write':0}})[0].payload['tokens'],{'cache':{'read':0,'write':0}})
  self.assertEqual(step({'input':True,'output':-1,'reasoning':float('inf'),'cache':{'read':1.5,'write':'secret'},'other':999}),[])
  self.assertEqual(step({'input':0,'output':0})[0].payload['tokens'],{'input':0,'output':0})

 def test_stream_form_permission_ownership(self):
  import tempfile
  from conversation_adapters.base import ConversationContext
  class Native(Fake):
   def stream(self,path,**kw):
    def events():
     assert self.dispatched.wait(2)
     for sid in ('OTHER',None,'ses_real'):
      yield {'type':'form.created','data':{'form':{'id':'f','sessionID':sid,'questions':['secret' if sid!='ses_real' else 'question']}}}
      yield {'type':'permission.asked','data':{'sessionID':sid,'id':'p','action':'read','resources':['secret' if sid!='ses_real' else 'file']}}
      for kind in ('form.replied','form.cancelled','permission.replied'):
       raw={'type':kind,'data':{'sessionID':sid,'id':'f'}}
       self_owner=OpenCodeAdapter._session_of(raw)
       assert self_owner==sid
       yield raw
     yield {'type':'session.execution.succeeded','data':{'sessionID':'OTHER'}}
     yield {'type':'session.execution.started','data':{'sessionID':'ses_real'}}
     yield {'type':'session.execution.started','data':{'sessionID':'ses_real'}}
     yield {'type':'session.execution.succeeded','data':{'sessionID':'ses_real'}}
    return events()
  with tempfile.TemporaryDirectory() as d:
   adapter=OpenCodeAdapter(transport=V2Transport(Native()))
   with patch.object(adapter,'_prepare_shell_environment'),patch.object(adapter,'_prepare_live_route'):
    events=list(adapter.stream(adapter.start(ConversationContext(worktree=Path(d)),'hi')))
   self.assertEqual(len([e for e in events if e.type=='input.requested']),1)
   self.assertEqual(len([e for e in events if e.type=='permission.requested']),1)
   self.assertNotIn('secret',str(events))
   self.assertEqual(events[-1].type,'run.completed')
