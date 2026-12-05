import asyncio,json,time,uuid,threading,os
from r9core.chain import EvidenceRecordTooLarge,ChainFailure
from r9core.lifecycle import FirstFailure,wait_first,close_tasks
from datetime import datetime,timezone,timedelta
from types import SimpleNamespace
from . import http as requests
from dreview.core import Root,SPEC_SHA
from r4a.runtime import compose
from r4a.guards import cgroup_sample
from r4b.adapter import EvidenceAdapter
from r4b.cases import CaseBarrier
from r4b.runtime import EvidenceRuntime
from dintegration.stream_proof import StreamProof
from dintegration.clock import ClockProof
from dintegration.measure import Measurements
from dintegration.rest import MarketREST
from dintegration.transport import SocketTransport
from restart_budget import SessionPolicy
from production_halt_status import ProductionStatusTracker
from .diagnostics import reason
from .data import dt,digest,prepare_history,SessionVolumes
from .preparation import save,load,carried
from .classifier import Classifier
from .connectors import FloatReader
from .news_batch import BatchNews
from .ranking import base_score,Selection
from .wave import ScanDiagnostics
from .sender import Sender
from .scan_health import SCAN_VALIDITY_SECONDS,gate_for,BlockedTrades,blocked_context_valid

class DirectEvidence(EvidenceAdapter):
 def close_eligibility(self,reason):
  gate=getattr(self,'scan_gate',None)
  if gate is not None and (reason!='RECOVERY_PENDING' or self.transport_trusted):gate.invalidate('TRUST_LOST')
  return super().close_eligibility(reason)
 def revoke(self,reason):
  gate=getattr(self,'scan_gate',None)
  if gate is not None:gate.invalidate('TRUST_LOST')
  return super().revoke(reason)
 def recover(self,now):
  ok=super().recover(now)
  seed=getattr(self,'preopen_seed',None)
  if seed is not None:seed.note_recovery(ok,self.report)
  bad=self.report.get('quarantine',{});counts={}
  for why in bad.values():counts[why]=counts.get(why,0)+1
  sample=[{'symbol':s,'reason':bad[s],'live_bars':self.proof.live_count(s,now),'live_bars_stored':self.proof.stored_count(s)} for s in sorted(bad)[:5]]
  print(json.dumps({'quarantine_reason_counts':counts,'quarantine_sample':sample,'stage':'TRANSPORT_TRUSTED' if ok else 'RECOVERY_PENDING','at':self.wall().isoformat(),'reason':self.report.get('reason'),'good_symbols':len(self.report.get('good',{})),'quarantined_symbols':len(bad),'TRADE_completeness':'UNKNOWN'}),flush=True)
  return ok
class DirectRuntime(EvidenceRuntime):
 def received(self,msg,received):
  super().received(msg,received)
  seed=getattr(self,'preopen_seed',None)
  if seed is not None:seed.note_bar(self,msg,received)
 def acknowledged(self):
  super().acknowledged()
  seed=getattr(self,'preopen_seed',None)
  if seed is not None:seed.note_ack(self)
  print(json.dumps({'stage':'SUBSCRIPTION_ACK','at':self.wall().isoformat(),'connection':self.c.connection,'revision':self.c.revision,'BAR_confirmed':len(self.c.bar),'TRADE_confirmed':len(self.c.trade),'statuses_ACK_proven':True}),flush=True)
 def checkpoint(self,why):
  super().checkpoint(why)
  if why=='CONTROL_INTENT' and self.c.inflight:
   f=self.c.inflight
   print(json.dumps({'stage':'SUBSCRIPTION_INTENT','at':self.wall().isoformat(),'action':f['action'],'bars':f['bars'],'trades':f['trades'],'statuses_unsubscribe_requested':False}),flush=True)

def policy_for(bundle):
 day=bundle['session']
 return SessionPolicy(day,day+'T00:00:00Z',day+'T23:59:59Z',day,digest({'symbols':bundle['symbols'],'assets':bundle['assets'],'discovery_spec_sha256':SPEC_SHA}),len(bundle['symbols']))

async def fixed_connect(uri):
 from websockets.asyncio.client import connect
 import logging
 if uri!=SocketTransport.URL:raise ValueError('WS_HOST_FORBIDDEN')
 class NoRedirect(connect):
  def process_redirect(self,exc):return exc
 logger=logging.getLogger('IPR_WS_REDACTED');logger.handlers=[logging.NullHandler()];logger.propagate=False;logger.setLevel(logging.CRITICAL)
 return await NoRedirect(uri,proxy=None,logger=logger)

def _build(bundle,api,redis,env,boot,clock,measure):
 import runtime_provenance
 runtime_provenance.RUNTIME_MODE='ALERTS_ONLY';runtime_provenance.SHADOW_MODE=False;runtime_provenance.RELEASE_ID='IPR_DIRECT_R9_CORE'
 policy=policy_for(bundle);root=Root(bundle['session'],frozenset(bundle['symbols']),policy.frozen_manifest_sha256,True)
 cls=Classifier(bundle['assets']);rest=MarketREST(api.get,root,measure);prepared={'ready':False,'history':None,'scan_ok':False}
 def authorize():
  if not policy.time_allows(datetime.now(timezone.utc).timestamp()):raise ValueError('SESSION_CLOSED')
 def final_filter(s,m,now):
  # New entry price admission only; the original monitor still receives allow=False.
  if not prepared['ready'] or s not in bundle['eligible']:return False
  try:valid=cls.eligible(s) and 1<=float(m['p'])<=50 and 0<=(now-dt(m['t'])).total_seconds()<=60
  except Exception:return False
  if not valid:return False
  from ipr.price_policy import price_policy_allows_entry
  if not price_policy_allows_entry(m):return False # R10.3 flag=False: always passes, SHADOW only.
  gate=prepared.get('_scan_gate')
  allowed=gate.expire() if gate is not None else prepared['scan_ok']
  if not allowed:
   try:
    if blocked_context_valid(prepared.get('_runtime'),s):prepared['_blocked_trades'].record(s,m,now)
   except Exception:pass # Observation must not change the existing False decision.
   return False
  return True
 class Status:
  def __init__(self):self.original=ProductionStatusTracker()
  def on_status(self,m):return self.original.ingest(m)
 market=bundle['market'];schedule={'session':bundle['session'],'open_utc':market['open'],'close_utc':market['close']} if market else None
 base=compose(redis=redis,root=root,worker=uuid.uuid4().hex,boot_id=boot,policy=policy,session_policy=schedule,rest=rest,recovery_factory=lambda b:Status(),clock_check=clock.check,filter_check=final_filter,root_check=lambda:True,measure=measure,socket_open=SocketTransport(authorize,lambda:(env['APCA_API_KEY_ID'],env['APCA_API_SECRET_KEY']),connect=fixed_connect).open,authorize=authorize,sample=cgroup_sample,lease_before_budget=True)
 proof=StreamProof();barrier=CaseBarrier(base.a.bridge,proof)
 a=DirectEvidence(base.c,base.a.bridge,rest,base.a.recovery,base.a.clock_check,base.a.filter_check,base.a.root_check,base.state,measure,proof=proof,barrier=barrier,wall=base.wall)
 r=DirectRuntime(a,base.state,base.leader,base.socket_open,authorize,policy,clock=base.clock,wall=base.wall,sample=base.sample)
 r.store.load_archive();a.bridge.p._entry_uncertain.update(r.store.pending_U);barrier.persisted_R.update(r.store.pending_R)
 if base.state.seq==0:
  u,rec=carried(redis,bundle['session']);a.checkpoint.append_epoch({'kind':'DIRECT_CARRIED_CASES','case_schema':2,'add_U':sorted(u),'add_R':sorted(rec)})
  a.bridge.p._entry_uncertain.update(u);barrier.persisted_R.update(rec)
 from functools import partial
 from .wave import HeavyWindow,WaveDiagnostics
 from r4a.ingress_observed import ObservedIngress
 from r4a.decision_metrics import MeasuredDecisionLock
 a.bridge.p._decision_lock=MeasuredDecisionLock(a.bridge.p._decision_lock)
 from r4b.recovery_io import install
 install(a)
 r.heavy_window=HeavyWindow(r.wall,lambda:r.stop.is_set())
 r.wave=WaveDiagnostics(a,measure,r.heavy_window)
 r.ingress_factory=partial(ObservedIngress,diagnostics=r.wave)
 api.before_request=r.heavy_window.before_request
 api.request_allowed=r.heavy_window.request_allowed
 api.request_operation=lambda:getattr(r.heavy_window.local,'name',None)
 r.api=api
 from .observability import OBS
 OBS.clock=clock
 r.boot_number=base.boot_number
 return r,prepared,clock,measure

def build(bundle,api,redis,env,boot):
 measure=Measurements();clock=ClockProof(redis.time,loop_lag=measure.current_loop_lag)
 try:
  if not clock.refresh():raise ValueError('CLOCK_UNPROVEN')
  clock.start()
  return _build(bundle,api,redis,env,boot,clock,measure)
 except BaseException:clock.close();raise

async def pause(stop,seconds):
 try:await asyncio.wait_for(stop.wait(),timeout=max(0.,seconds))
 except asyncio.TimeoutError:pass

async def run(bundle,api,redis,env,boot,started_monotonic=None):
 started=time.monotonic() if started_monotonic is None else started_monotonic
 r,state,clock,measure=await asyncio.to_thread(build,bundle,api,redis,env,boot);p=r.a.bridge.p
 redis_recovery=getattr(r,'redis_read_recovery',None)
 if redis_recovery is not None and hasattr(redis,'invoke'):
  redis_recovery.loop=asyncio.get_running_loop()
  redis._read_recovery=redis_recovery
 gate=gate_for(state,time.monotonic,r.wall,started);r.a.scan_gate=gate
 state['_runtime']=r;state['_blocked_trades']=BlockedTrades(bundle['eligible'])
 diag=None
 try:
  from .review_flags import IPR_RECOVERY_DIAG_ENABLED
  if IPR_RECOVERY_DIAG_ENABLED:
   from .recovery_diag import install as install_recovery_diag
   diag=install_recovery_diag(r,api)
   if diag is not None:
    from functools import partial
    r.ingress_factory=partial(r.ingress_factory,ingress_diagnostics=diag.ingress_snapshot)
    p._decision_lock.raw.observe_waiters=True
 except Exception:pass
 shadow=None
 try:
  from .entry_shadow import install_shadow
  shadow=install_shadow(r,state,api,boot)
 except BaseException:pass # Diagnostics cannot prevent application startup.
 from .observability import PauseObserver
 observer=PauseObserver(getattr(p,'contention_probe',None),lambda row:print(json.dumps(row),flush=True));observer.start()
 r.failure=getattr(r,'failure',None) or FirstFailure()
 sender=Sender(r,redis,env);floats=FloatReader(env,requests.get);news=BatchNews(env,requests.post);selection=Selection();scan_diagnostics=ScanDiagnostics()
 print(json.dumps({'stage':'GUARD_BOOT_CLAIMED','boot':r.boot_number,'max_boots':4,'mode':'TELEGRAM_ALERTS_ONLY'}),flush=True)
 from .review_flags import PREOPEN_SEED_ENABLED
 seed=None
 if PREOPEN_SEED_ENABLED and bundle['market']:
  from .preopen_seed import PreopenSeed
  seed=PreopenSeed(bundle['market'],r.wall);r.preopen_seed=seed;r.a.preopen_seed=seed
 async def prepare_seed():
  while not r.stop.is_set() and r.wall()<seed.cutoff:
   delay=(seed.start-r.wall()).total_seconds()
   if delay<=0 and state['ready'] and r.auth and not r.c.failed and not r.c.inflight:
    await (getattr(r,'worker',asyncio.to_thread))(seed.attempt,r,bundle,state['history']['features'],floats,BatchNews(env,requests.post),selection)
    break
   await pause(r.stop,min(30,max(.25,delay)))
  if seed.at is None and r.wall()>=seed.cutoff:seed.report('WINDOW_CLOSED')
  if seed.at is not None:
   await pause(r.stop,max(0,(seed.release-r.wall()).total_seconds()))
   if not r.stop.is_set():seed.hold()
  await r.stop.wait()
 async def prepare():
  from r9core.chain import EvidenceRecordTooLarge,ChainFailure
  def work():
   floats.refresh();news.count()
   count=sum(floats.value(s)['status']=='VALID' for s in bundle['eligible'])
   summary_key='sources_reported:'+bundle['session']
   # NX suppresses repeated session summaries across child restarts.
   if redis.set('ipr_direct:v1:'+summary_key,'1',nx=True):print(json.dumps({'stage':'IPR_SESSION_SOURCES','session':bundle['session'],'float_valid':count,'float_unknown':len(bundle['eligible'])-count,'float_load_reason':floats.reason,'news_records':news.present,'news_read_reason':news.error}),flush=True)
   if not bundle['new_entries_prepared']:raise ValueError('ROOT_PREPARATION_FAILED')
   h=load(redis,'history:'+bundle['session'])
   if not h:
    previous=load(redis,'rolling_history')
    h=prepare_history(api,bundle['eligible'],bundle['calendar'],bundle['session'],r.wall(),lambda row:print(json.dumps(row),flush=True),previous=previous);save(redis,'rolling_history',h['daily_aggregates']);h['symbols_hash']=digest(bundle['eligible']);save(redis,'history:'+bundle['session'],h)
   if h.get('session')!=bundle['session'] or h.get('symbols_hash')!=digest(bundle['eligible']):raise ValueError('HISTORY_CACHE_SCOPE_MISMATCH')
   state['history']=h;state['ready']=True
   print(json.dumps({'stage':'PREP_READY','symbols_with_history':len(h['features']),'symbols_without_history':len(bundle['eligible'])-len(h['features'])}),flush=True)
  while not r.stop.is_set() and not state['ready']:
   try:await (getattr(r,'worker',asyncio.to_thread))(work)
   except ChainFailure:raise
   except Exception as e:
    state['ready']=False;gate.invalidate('PREP_FAILED');print(json.dumps({'stage':'PREP_FAILED_NEW_ENTRIES_DISABLED','reason':reason(e)}),flush=True);await pause(r.stop,300.)
  await r.stop.wait()
 async def scan():
  from r9core.chain import EvidenceRecordTooLarge,ChainFailure
  from ipr.scan_health import gate_for,ScanExclusions,RTHVolumeStale
  from ipr.scan_timing import safe_timings
  timings=safe_timings(clock=time.monotonic,wall=r.wall);r.scan_timings=timings
  scan_gate=gate_for(state,time.monotonic,r.wall)
  redis_recovery=getattr(r,'redis_read_recovery',None)
  volumes=None
  while not r.stop.is_set():
   start=time.monotonic();market=bundle['market'];now=r.wall()
   if state['ready'] and (redis_recovery is None or redis_recovery.scan_allowed()) and market and dt(market['open'])<=now<dt(market['close']):
    exclusions=ScanExclusions();generation=scan_gate.generation
    timings.begin(start,now)
    try:
     def work():
      nonlocal volumes
      with timings.phase('volume_fetch'):
       if volumes is None:volumes=SessionVolumes('/tmp/ipr_rth_'+bundle['session']+'.sqlite',bundle['calendar'],bundle['session'])
       totals=volumes.update(api,bundle['eligible'],r.wall())
      with timings.phase('snapshot_fetch'):
       snaps=r.a.rest.snapshot_envelopes(bundle['eligible'],r.wall);at=r.wall();scores={}
      with timings.phase('base_evaluation'):
       for missing in set(bundle['eligible'])-set(snaps):exclusions.add('SNAPSHOT_MISSING',missing)
       for s,e in snaps.items():
        row=base_score(s,e['data'],state['history']['features'].get(s),totals.get(s),at,dt(market['open']),floats,exclusions)
        if row:scores[s]=row
       exclusions.scoring_complete=True
      with timings.phase('ranking'):
       top=sorted(scores,key=lambda s:(-scores[s]['score95'],s))[:750]
      with timings.phase('news_fetch'):news.refresh(top)
      with timings.phase('news_evaluation'):
       for s,row in scores.items():
        n=news.read(s) if s in top else {};pts=5 if n.get('positive') and n.get('bonus',0)>0 else 0
        row['score']=round(row['score95']+pts,12);row['parts']['news']=pts
      # Source price freshness is rechecked AFTER possibly slow HMGET requests.
      with timings.phase('freshness'):
       end=r.wall()
       if scan_diagnostics.watermark(end,volumes.watermark)>120:raise RTHVolumeStale('RTH_VOLUME_STALE')
       for s,v in scores.items():
        if not 0<=(end-dt(v['snapshot_ts'])).total_seconds()<=60:exclusions.add('SNAPSHOT_AGE_GT60',s)
       scores={s:v for s,v in scores.items() if 0<=(end-dt(v['snapshot_ts'])).total_seconds()<=60}
       exclusions.snapshot_check_complete=True
      with timings.phase('needs'):
       bridge=r.a.bridge
       if hasattr(bridge,'local_needs'):
        connection=r.c.connection
        token=bridge.leadership.require_current()
        with p._decision_lock:
         if r.c.connection!=connection:raise ValueError('SCAN_CONNECTION_CHANGED')
         needs=bridge.local_needs(token,recovery_symbols=r.a.barrier.persisted_R)
       else:
        with p._decision_lock:needs=bridge.needs(recovery_symbols=r.a.barrier.persisted_R)
      with timings.phase('selection'):
       seed_policy=getattr(r,'preopen_seed',None)
       if seed_policy is not None and seed_policy.hold():
        target=sorted(r.c.desired_bar)
       else:
        blocked=bool(r.c.desired_bar) and (bool(r.c.inflight) or r.recovery_running or bool(r.a.recovering) or not r.a.transport_trusted)
        previous=set(getattr(selection,'current',set()));selection_now=time.monotonic()
        last=getattr(selection,'last',None);due=last is None or selection_now-last>=120 or bool(getattr(selection,'pending',set()))
        target=selection.update(scores,needs.pins,selection_now,blocked=blocked,utc_minute=end.replace(second=0,microsecond=0).isoformat())
        exclusions.selection(previous,scores,needs.pins,target,blocked,due)
        r.planner.propose(needs,set(target))
      with timings.phase('persistence'):
       save(redis,'scan:'+bundle['session'],{'at':end.isoformat(),'selected':target,'root_symbols':len(bundle['eligible']),'scores':{s:scores[s] for s in target if s in scores},'rth_watermark':volumes.watermark.isoformat(),'linear_approximation':True})
      with timings.phase('reporting'):
       scan_gate.success(generation,allowed=not r.stop.is_set());state['scan_at']=r.wall()
       exclusions.report(end,'SUCCESS')
       print(json.dumps({'stage':'IPR_SCAN','at':end.isoformat(),'ranked':len(scores),'BAR_desired':len(target),'news_candidates':len(top),'api_requests':api.requests,'duration_seconds':time.monotonic()-start,'scan_attempt':timings.started,'started_at':now.isoformat(),'scan_timing':timings.attempt_snapshot()}),flush=True)
     def scan_work():
      # Observe activity only: scan_rest is NOT a gated operation.
      with timings.requests(api):
       with r.heavy_window.operation('scan_rest'):return work()
     await (getattr(r,'worker',asyncio.to_thread))(scan_work)
     if redis_recovery is not None and state['scan_ok'] and generation==scan_gate.generation:
      redis_recovery.scan_succeeded()
     scan_diagnostics.finish(True,time.monotonic()-start)
     timings.finish(True,time.monotonic()-start,None,r.wall())
    except ChainFailure as e:
     timings.finish(False,time.monotonic()-start,reason(e),r.wall())
     r.revoke('EVIDENCE_RECORD_TOO_LARGE');raise
    except Exception as e:
     scan_diagnostics.finish(False,time.monotonic()-start)
     timings.finish(False,time.monotonic()-start,reason(e),r.wall())
     scan_gate.failure(e);exclusions.report(r.wall(),'FAILED')
     print(json.dumps({'stage':'SCAN_FAILED_NEW_ENTRIES_DISABLED','reason':reason(e),'scan_ok':state['scan_ok'],'previous_success_preserved':type(e) is RTHVolumeStale and state['scan_ok'],'duration_seconds':time.monotonic()-start,'at':r.wall().isoformat(),'started_at':now.isoformat(),'scan_attempt':timings.started,'scan_timing':timings.attempt_snapshot()}),flush=True)
   await pause(r.stop,max(1.,60-(time.monotonic()-start)))
 async def native():
  from dintegration.native_timing import native_guard,native_phase
  from ipr.native_resilience import resilience_for
  resilience=resilience_for(r,api,bundle)
  while not r.stop.is_set():
   market=bundle['market'];now=r.wall()
   if resilience is not None:resilience.tick(bool(market and dt(market['open'])<=now<dt(market['close'])))
   native_phase(r,'CHECK')
   if native_guard(r,'ready',state['ready'],now) and native_guard(r,'scan_ok',state['scan_ok'],now) and market and native_guard(r,'rth',dt(market['open'])<=now<dt(market['close']),now) and native_guard(r,'trusted',r.a.transport_trusted,now):
    with r.a.control_lock:syms=[s for s in r.c.bar if s not in r.a.recovering and all(r.c.proofs.get(s,{}).get(k) for k in ('history','continuity','reconciled'))]
    if syms:
     def native_work():
      with api.operation('native'):return resilience.work(syms,now,True) if resilience is not None else r.a.bridge.native_cycle(syms,now,True)
     native_phase(r,'QUEUED')
     await (getattr(r,'worker',asyncio.to_thread))(native_work)
    else:native_phase(r,'NO_PROVEN_SYMBOLS')
   native_phase(r,'PAUSE')
   await pause(r.stop,5.)
 async def upkeep():
  while not r.stop.is_set():
   await (getattr(r,'worker',asyncio.to_thread))(p.expire_entry_opportunities,r.wall());r.notify_cases_changed()
   from ipr.review_flags import DISPLAY_CENT_RULE_ENABLED
   if DISPLAY_CENT_RULE_ENABLED:
    coordinator=getattr(r.a,'_recovery_io',None)
    if coordinator is not None:
     await (getattr(r,'worker',asyncio.to_thread))(coordinator.expire_managed_positions,r.wall())
    elif r.a.transport_trusted:
     await (getattr(r,'worker',asyncio.to_thread))(p.expire_managed_positions,r.wall())
   from ipr.review_flags import MINIMUM_STOP_WIDTH_FILTER_ENABLED
   if MINIMUM_STOP_WIDTH_FILTER_ENABLED:
    await (getattr(r,'worker',asyncio.to_thread))(p.expire_filtered_positions,r.wall())
   gate.expire() # SCAN_VALIDITY_SECONDS=150; per-scan freshness stays 60 seconds.
   await pause(r.stop,1.)
 from ipr.review_flags import SIP_METADATA_DIAGNOSTICS_ENABLED
 from ipr.price_policy import MetadataReporter
 metadata_reporter=MetadataReporter(p,lambda row:print(json.dumps(row),flush=True)) if SIP_METADATA_DIAGNOSTICS_ENABLED else None
 async def metrics():
  from ipr.telemetry_safe import call as observe
  from ipr.review_flags import SIP_METADATA_DIAGNOSTICS_ENABLED
  while not r.stop.is_set():
   if SIP_METADATA_DIAGNOSTICS_ENABLED:metadata_reporter.tick(r.wall(),asyncio.get_running_loop().time())
   print(json.dumps({'stage':'IPR_METRICS','at':r.wall().isoformat(),'resource':measure.sample(),'ws_ingress':r.ingress.snapshot() if r.ingress else None,'trusted':r.a.transport_trusted,'prep_ready':state['ready'],'scan_ok':state['scan_ok'],'turnover':selection.metrics(),'heavy_window':r.heavy_window.metrics(),'scan':scan_diagnostics.snapshot(),'scan_gate':state['_scan_gate'].snapshot() if '_scan_gate' in state else None,'scan_gate_blocked':state['_blocked_trades'].snapshot() if '_blocked_trades' in state else None,'rest_lock':getattr(getattr(r,'api',None),'lock_metrics',lambda:{})(),'scan_timing':getattr(getattr(r,'scan_timings',None),'snapshot',lambda:None)(),'sip_metadata_counts':dict(getattr(p,'_sip_metadata_counts',{})) if SIP_METADATA_DIAGNOSTICS_ENABLED else {},'entry_price_shadow':observe(getattr(r,'price_shadow',None),'safe','snapshot'),'evidence_chain':getattr(getattr(r,'state',None),'metrics',lambda:None)(),'invalidation_repeats':dict(getattr(r.a,'invalidation_counts',{}))}),flush=True)
   await pause(r.stop,60.)
 import signal
 loop=asyncio.get_running_loop()
 r.exit_reason='WORKER_TASK_COMPLETED_WITHOUT_EXCEPTION'
 def signal_stop(sig):r.exit_reason='SIGNAL_'+sig.name;r.stop.set()
 for sig in (signal.SIGTERM,signal.SIGINT):loop.add_signal_handler(sig,signal_stop,sig)
 async def after_init(fn):
  gate=getattr(r,'initialized',None)
  if gate is not None:await gate.wait()
  if redis_recovery is not None:return await redis_recovery.supervise(fn)
  return await fn()
 tasks=[asyncio.create_task(r.run()),asyncio.create_task(metrics()),asyncio.create_task(measure.loop_lag(r.stop))]
 native_observer=getattr(r.a.bridge,'native_timing',None)
 if native_observer is not None:
  from dintegration.native_timing import observe_boundaries
  tasks.append(asyncio.create_task(observe_boundaries(native_observer,r,pause)))
 async def seed_sender():
  return await seed.send_when_open(r.stop,sender.run,pause)
 tasks.extend(asyncio.create_task(after_init(f)) for f in (prepare,scan,native,upkeep,sender.run if seed is None else seed_sender))
 if seed is not None:tasks.append(asyncio.create_task(after_init(prepare_seed)))
 from .review_flags import NATIVE_FAILURE_NONFATAL_ENABLED
 if NATIVE_FAILURE_NONFATAL_ENABLED:
  from .native_resilience import watch_native_health
  tasks.append(asyncio.create_task(after_init(lambda:watch_native_health(r,api,bundle,pause)),name='native_health'))
 try:
  await wait_first(tasks,r.failure)
 finally:
  gate.invalidate('GUARD_STOP');r.revoke('DIRECT_STOPPING');r.stop.set()
  for t in tasks:t.cancel()
  try:await close_tasks(tasks,r.failure,60.)
  finally:
   if redis_recovery is not None and getattr(redis,'_read_recovery',None) is redis_recovery:
    del redis._read_recovery
   if metadata_reporter is not None:metadata_reporter.report(r.wall(),r.exit_reason)
   if shadow is not None:
    try:shadow.close()
    except BaseException:pass
   observer.close();getattr(clock,'close',lambda:None)()
   if diag is not None:
    try:diag.close()
    except Exception:pass
   if native_observer is not None:
    try:native_observer.close()
    except BaseException:pass

 return r.exit_reason
