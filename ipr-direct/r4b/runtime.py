from dintegration.timing import timed
# COMPLETE: R4-B REV1 review scope; live deployment and R4-C are not authorized.
"""Opt-in R4-B assembly. No executable production CLI or sender; R4-C untouched."""
import asyncio,threading
from r4a.runtime import Runtime
from r4a.clocked import ClockedControl
from .store import ProofStore
from .replan import UnionPlanner
class LockedControl:
 def __init__(self,base,lock,ack):self.base=base;self.lock=lock;self.notify_ack=ack
 def plan(self):
  with self.lock:return self.base.plan()
 def tick(self):
  with self.lock:return self.base.tick()
 def ack(self,*args):
  with self.lock:
   ok=self.base.ack(*args)
  if ok:self.notify_ack()
  return ok
class EvidenceRuntime(Runtime):
 INCREMENTAL_SPACING=1.0
 INCREMENTAL_BATCH=100
 RETRY_SPACING=1.0 # engineering coalescing, NOT a safety timeout; T120 is unchanged.
 def __init__(self,adapter,*a,**kw):
  args=list(a)
  if args:args[0]=adapter.checkpoint
  else:kw["state"]=adapter.checkpoint
  super().__init__(adapter,*args,**kw)
  from ipr.redis_read_recovery import RedisReadRecovery
  self.redis_read_recovery=RedisReadRecovery(self)
  adapter.incremental_clock=self.clock
  self.proof=adapter.proof;self.store=ProofStore(self.state,self.proof);adapter.store=self.store
  self.wake=asyncio.Event();self.attempts=0;self.last_attempt=None;self.recovery_running=False;self.last_incremental=None;self.incremental_cursor=None;self.incremental_attempts=0
  self.control=LockedControl(ClockedControl(self.c,self.clock),adapter.control_lock,self.acknowledged)
  self.observe_stream=self.received
  self.planner=UnionPlanner(self);self.case_event=asyncio.Event();self.loop=None
  self.a.status_changed=self.notify_status_changed
  self.a.prepare_needs=self.prepare_needs;self.a.needs_changed=self.notify_cases_changed
  original_native=self.a.bridge.native_cycle
  def native_with_notification(*args,**kw):
   try:return original_native(*args,**kw)
   finally:self.notify_cases_changed()
  self.a.bridge.native_cycle=native_with_notification
 def acknowledged(self):
  if self.loop is not None and getattr(self,'_loop_thread',threading.get_ident())!=threading.get_ident():
   self.loop.call_soon_threadsafe(self.acknowledged);return
  self.proof.set_scope(self.c.bar)
  self.a.recovering.intersection_update(self.c.bar|self.c.desired_bar)
  self.case_event.set()
  if self.planner.pending is None and self.c.bar==self.c.desired_bar and self.c.trade==self.c.desired_trade:self.wake.set()
 @timed('prepare_needs')
 def prepare_needs(self):
  # Called after the original controller reconnect reset; an old pending request
  # cannot receive an ACK on the new socket. Canonical cases remain authoritative.
  self.planner.pending=None
  needs=self.a.bridge.needs(recovery_symbols=self.a.barrier.persisted_R)
  return self.planner.propose(needs)
 def notify_status_changed(self):
  if self.loop is not None:self.loop.call_soon_threadsafe(self.wake.set)
  else:self.wake.set()
 def notify_cases_changed(self):
  if self.loop is not None:self.loop.call_soon_threadsafe(self.case_event.set)
  else:self.case_event.set()
 async def case_loop(self):
  while not self.stop.is_set():
   await self.case_event.wait();self.case_event.clear()
   def read_needs():
    bridge=self.a.bridge
    if not hasattr(bridge,'local_needs'): # Injected adapter contract.
     with bridge.p._decision_lock:
      return bridge.needs(recovery_symbols=self.a.barrier.persisted_R)
    connection=self.c.connection
    token=bridge.leadership.require_current()
    with self.a.bridge.p._decision_lock:
     if self.c.connection!=connection:return None
     return bridge.local_needs(token,recovery_symbols=self.a.barrier.persisted_R)
   from ipr.redis_read_recovery import EpochPaused,read_failure
   try:needs=await self.worker(read_needs)
   except Exception as exc:
    if read_failure(exc) is None and not isinstance(exc,EpochPaused):raise
    await self.redis_read_recovery.handle(exc)
    continue
   if needs is None:continue
   def replan():
    self.planner.after_ack()
    result=self.planner.propose(needs)
    self.a.bridge.release_unused_history(self.c,self.a.recovering,self.a.barrier.persisted_R)
    return result
   result=await self.worker(replan)
   if result['status']=='APPLIED' and not self.a.transport_trusted and self.auth and not self.c.inflight and self.c.bar==self.c.desired_bar and self.c.trade==self.c.desired_trade:self.wake.set()
 def received(self,msg,received):
  if msg.get('T') in {'c','x','u','error'}:self.revoke('SOURCE_REVISION_OR_ERROR')
  changed=self.proof.observe(msg,received)
  if msg.get('T') in {'c','x','u'}:
   if not isinstance(msg.get('S'),str):raise ValueError('CORRECTION_SYMBOL_MISSING')
   self.a.barrier.persisted_R.add(msg.get('S'));self.store.save('CORRECTION_NO_INVERSE',self.a.barrier.persisted_R,msg)
  if msg.get('T')=='b' and msg.get('S') in self.proof.invalid:
   from r4a.guards import SafetyStop
   self.revoke('INVALID_OR_CONFLICTING_BAR');self.a.barrier.persisted_R.add(msg['S'])
   self.store.save('INVALID_OR_CONFLICTING_BAR',self.a.barrier.persisted_R,msg)
   raise SafetyStop('INVALID_OR_CONFLICTING_BAR')
  if changed and (not self.a.transport_trusted or msg.get('S') in self.a.recovering):self.wake.set()
 async def observe_stream_async(self,msg,received):
  kind=msg.get('T')
  if kind in {'c','x','u'}:
   self.revoke('SOURCE_REVISION_OR_ERROR')
   await self._socket_journal().run(self._save_correction,msg,received)
   return
  changed=self.proof.observe(msg,received)
  if kind=='b' and msg.get('S') in self.proof.invalid:
   from r4a.guards import SafetyStop
   self.revoke('INVALID_OR_CONFLICTING_BAR')
   self.a.barrier.persisted_R.add(msg['S'])
   await self._socket_journal().run(self.store.save,'INVALID_OR_CONFLICTING_BAR',
                                    set(self.a.barrier.persisted_R),msg)
   raise SafetyStop('INVALID_OR_CONFLICTING_BAR')
  if changed and (not self.a.transport_trusted or msg.get('S') in self.a.recovering):self.wake.set()
  seed=getattr(self,'preopen_seed',None)
  if seed is not None:seed.note_bar(self,msg,received)
 def _save_correction(self,msg,received):
  if not isinstance(msg.get('S'),str):raise ValueError('CORRECTION_SYMBOL_MISSING')
  self.proof.observe(msg,received)
  self.a.barrier.persisted_R.add(msg['S'])
  return self.store.save('CORRECTION_NO_INVERSE',set(self.a.barrier.persisted_R),msg)
 def _socket_journal(self):
  from ipr.journal_worker import JournalWorker
  if not hasattr(self,'_journal_worker'):self._journal_worker=JournalWorker(self)
  return self._journal_worker
 def set_desired(self,bar,needs):
  self.check_session();self.leader.require_current()
  with self.a.control_lock:
   healthy=self.a.transport_trusted and not self.c.failed and not (needs.U or needs.R) and not ((set(bar)-self.c.bar)&set(needs.trades))
   incoming=set(bar)-self.c.bar
   if not healthy:self.revoke('SUBSCRIPTION_CHANGE_REQUIRES_RECOVERY')
   self.c.set_desired(bar,needs)
   for symbol in set(needs.trades)-self.c.trade:
    if symbol in self.c.proofs:self.c.proofs[symbol]={**self.c.proofs[symbol],'first_trade':False}
   keep=set(bar)
   self.a.quarantine={s:v for s,v in self.a.quarantine.items() if s in keep}
   self.a.report={**self.a.report,'good':{s:v for s,v in self.a.report.get('good',{}).items() if s in keep},'quarantine':dict(self.a.quarantine)}
   self.a.symbol_admitted_at={s:v for s,v in self.a.symbol_admitted_at.items() if s in keep}
   self.a.rejection_until={s:v for s,v in self.a.rejection_until.items() if s in keep}
   if healthy:
    self.a.recovering.intersection_update(set(bar));self.a.recovering.update(incoming)
    for symbol in incoming:self.a.symbol_admitted_at.pop(symbol,None)
  # Redis persistence is never performed holding control/decision RLock.
  try:self.checkpoint('DESIRED_UPDATED')
  except Exception:
   self.revoke('DESIRED_PERSIST_FAILED');raise
 async def recovery_loop(self):
  while not self.stop.is_set():
   await self.wake.wait();self.wake.clear()
   if not self.auth or self.c.failed or self.c.inflight:continue
   if self.a.transport_trusted:
    # Coalesce deferred symbols only; ordinary BAR/status wake never revokes trust.
    if not (self.a.recovering & self.proof.witnessed(self.wall())):continue
    if self.last_incremental is not None:
     await asyncio.sleep(max(0,self.INCREMENTAL_SPACING-(self.clock()-self.last_incremental)))
    if not self.auth or self.c.failed or self.c.inflight:continue
    if not self.a.transport_trusted:
     self.wake.set();continue # real invalidation returns to the original full path
    self.check_session();now=self.wall()
    with self.a.control_lock:
     witnessed=self.a.recovering & self.c.bar & self.proof.witnessed(now)
     pending=sorted(s for s in witnessed if self.a.rejection_until.get(s,0)<=self.clock())
    if not pending and witnessed:
     await asyncio.sleep(max(self.INCREMENTAL_SPACING,min(self.a.rejection_until.get(s,0) for s in witnessed)-self.clock()))
     self.wake.set();continue
    if not pending:continue
    # Rotation prevents a persistently bad first symbol starving the rest.
    if self.incremental_cursor is not None:
     pending=[s for s in pending if s>self.incremental_cursor]+[s for s in pending if s<=self.incremental_cursor]
    batch=pending[:self.INCREMENTAL_BATCH];self.incremental_cursor=batch[-1]
    self.last_incremental=self.clock();self.incremental_attempts+=1
    def incremental_work():
     gate=getattr(self,'heavy_window',None)
     if gate is None:return self.a.admit_incremental(batch,now)
     with gate.operation('incremental'):
      return self.a.admit_incremental(batch,self.wall()) # evidence as-of actual attempt, after gate wait
    await self.worker(incremental_work)
    if self.a.recovering & self.proof.witnessed(self.wall()):self.wake.set()
    continue
   if self.last_attempt is not None:
    await asyncio.sleep(max(0,self.RETRY_SPACING-(self.clock()-self.last_attempt)))
   # Recheck AFTER await; a healthy transport must never enter full recovery.
   if not self.auth or self.c.failed or self.c.inflight:continue
   if self.a.transport_trusted:continue
   self.check_session();now=self.wall()
   if not self.proof.witnessed(now):continue
   self.attempts+=1;self.last_attempt=self.clock();self.recovery_running=True
   try:
    ok=await self.worker(self.a.recover,now)
    if ok:self.last_incremental=self.clock()
   finally:self.recovery_running=False;self.notify_cases_changed()
 async def connection(self):
  try:return await super().connection()
  finally:
   self.proof.invalidate();self.wake.clear()
   recovery=getattr(self,'redis_read_recovery',None)
   if recovery is not None and recovery.active and not self.stop.is_set():
    await recovery.ready.wait()
   if recovery is None or not (self.stop.is_set() and not recovery.ready.is_set()):
    await self._socket_journal().run(self.store.save,'CONNECTION_ENDED_UNTRUSTED',
                                     set(self.a.barrier.persisted_R))
 async def connections(self):
  self.loop=asyncio.get_running_loop();self._loop_thread=threading.get_ident()
  tasks=[asyncio.create_task(self.redis_read_recovery.supervise(fn)) for fn in
         (super().connections,self.recovery_loop,self.case_loop)]
  try:
   done,_=await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
   for t in done:t.result()
  finally:
   for t in tasks:t.cancel()
   await asyncio.gather(*tasks,return_exceptions=True)
   if hasattr(self,'_journal_worker'):self._journal_worker.close()

def attach_B(runtime):
 """Require an EvidenceAdapter, not an unrestricted legacy boolean verifier."""
 from .adapter import EvidenceAdapter
 if not isinstance(runtime.a,EvidenceAdapter):raise TypeError('EVIDENCE_ADAPTER_REQUIRED')
 return EvidenceRuntime(runtime.a,runtime.state,runtime.leader,runtime.socket_open,runtime.authorize,runtime.policy,
    clock=runtime.clock,wall=runtime.wall,sample=runtime.sample)
