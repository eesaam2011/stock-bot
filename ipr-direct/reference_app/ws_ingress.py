"""Bounded, non-awaiting WS admission. No Redis or decision lock on reader.
CPython threads still share the GIL: this does NOT promise a real-time bound.
Queue age is measured from decoded callback receipt, not wire/server send time.
"""
import asyncio,re,sys,threading,time
from contextlib import nullcontext
from contention_probe import TLS
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
from itertools import chain
from ingress_delay_stats import MinuteDelayStats

class IngressBacklogError(RuntimeError):pass

class ReadWitness:
 def __init__(self,deadline):
  self.lock=threading.Lock();self.reading=False;self.expired=False
  self.timeout=None;self.late_success=None;self.deadline=deadline
 def begin(self):
  with self.lock:self.reading=True
 def reject_if_expired(self):
  with self.lock:
   if self.late_success is not None:raise self.late_success
   if self.expired:raise IngressBacklogError('INGRESS_BACKLOG_TIMEOUT')
 def end(self):
  with self.lock:self.reading=False
 def expire_if_reading(self):
  with self.lock:
   if not self.reading and self.timeout is None:return False
   self.expired=True;return True
 def succeed(self):
  with self.lock:
   self.reading=False
   if self.expired or time.monotonic()>self.deadline:
    self.expired=True
    from ipr.redis_read_recovery import RedisReadExpired
    self.late_success=RedisReadExpired('REDIS_READ_SUCCEEDED_AFTER_INGRESS_DEADLINE')
    raise self.late_success
 def record_timeout(self,error):
  with self.lock:self.timeout=error;self.reading=False

class BoundedWSIngress:
 def __init__(self,pipeline,recovery,allowed,*,capacity=8192,max_age_seconds=5.0,on_gap=None,logger=print,ingress_diagnostics=None):
  if capacity<1 or max_age_seconds<=0:raise ValueError('INVALID_INGRESS_BOUNDS')
  self.p=pipeline;self.rec=recovery;self.allowed=allowed
  self.capacity=capacity;self.max_age=max_age_seconds;self.logger=logger;self.on_gap=on_gap
  self.received=Counter();self.processed=Counter();self.ignored=Counter();self.dropped=Counter()
  self.high_water=0;self.max_delay=0.;self.max_complete_delay=0.;self.max_reader_callback=0.;self.failure_count=0
  self.q=None;self.task=None;self.watch=None;self.failure=None;self.accepting=False;self.inflight=None
  self.executor=None;self._logged=False
  self._ingress_diagnostics=ingress_diagnostics
  self._worker_item=None;self._waiting_batch=None;self._last_age_diagnostic=None
  self._read_witness=None;self._age_pending=False
  self.delay_stats=MinuteDelayStats();self._start_delay=0.;self._batch_waiting=0;self.batch_size=32;self._element_started=None
 async def begin(self):
  if self.task is not None:raise RuntimeError('INGRESS_NOT_DRAINED')
  self.q=asyncio.Queue(maxsize=self.capacity);self.failure=asyncio.get_running_loop().create_future()
  self.accepting=True;self._logged=False;self._last_age_diagnostic=None;self.executor=ThreadPoolExecutor(max_workers=1,thread_name_prefix='ws-decision')
  self._age_pending=False;self._read_witness=None
  self.task=asyncio.create_task(self._consume());self.watch=asyncio.create_task(self._watch_age())
 def submit(self,kind,msg,received_at):
  begin=time.monotonic();self.received[kind]+=1
  if not self.accepting:
   self.dropped[kind]+=1
   if self._age_pending and self.failure is not None and not self.failure.done():return
   if self.failure and self.failure.done():raise self.failure.result()
   raise IngressBacklogError('INGRESS_NOT_ACCEPTING')
  # Membership only, no iteration, Redis, conversion, decision lock or per-tick thread.
  # Cache insert/remove is the linearization point under supported CPython GIL.
  symbol=msg.get('S')
  if kind=='TRADE' and symbol not in self.p._entry_opportunities and symbol not in self.p._active_by_symbol:
   self.ignored[kind]+=1
  elif kind not in {'BAR','TRADE','STATUS'} or (kind in {'BAR','TRADE'} and not symbol):
   self.ignored[kind]+=1
  else:
   try:
    if self.q.qsize()+self._batch_waiting>=self.capacity:raise asyncio.QueueFull
    self.q.put_nowait((kind,msg,received_at,begin))
   except asyncio.QueueFull:
    self.dropped[kind]+=1;self._fail(IngressBacklogError('INGRESS_QUEUE_FULL'))
    raise self.failure.result()
   self.high_water=max(self.high_water,self.q.qsize())
  self.max_reader_callback=max(self.max_reader_callback,time.monotonic()-begin)
 def _fail(self,exc):
  self.accepting=False
  if self.failure and not self.failure.done():
   self.failure_count+=1
   # Pure in-memory DISCONNECT transition now, before socket close handshake.
   if self.on_gap is not None:self.on_gap()
   self.failure.set_result(exc)
   if self._ingress_diagnostics is not None and not (
      isinstance(exc,IngressBacklogError) and exc.args==('INGRESS_QUEUE_TOO_OLD',)):
    self._observe_ingress('FAILURE',exc)
   if not self._logged:
    self._logged=True
    try:self.logger({'stage':'WS_INGRESS_FAIL_CLOSED','reason':str(exc) if isinstance(exc,IngressBacklogError) else type(exc).__name__,'error_type':type(exc).__name__,'utc':datetime.now(timezone.utc).isoformat()},flush=True)
    except Exception:pass
 def _work(self,item):
  # Establish a per-item read witness before entering the decision lock.
  # The original enqueue time remains the age origin.
  if not self.accepting or time.monotonic()-item[3]>self.max_age:
   return self._work_locked(item)
  with getattr(self.p,'ingress_read',nullcontext)():
   return self._work_locked(item)
 def _work_locked(self,item):
  kind,msg,received_at,at=item
  # The worker may wait here; the WS reader never does. Recheck permission AFTER lock.
  with (self.p._decision_lock.operation("ingress_"+kind) if hasattr(self.p._decision_lock,"operation") else nullcontext()), self.p._decision_lock:
   delay=time.monotonic()-at;self._start_delay=delay;self.max_delay=max(self.max_delay,delay)
   if not self.accepting:return False
   if delay>self.max_age:
    error=IngressBacklogError('INGRESS_QUEUE_TOO_OLD')
    if self._ingress_diagnostics is not None:self._observe_ingress('FAILURE',error,age_item=item)
    raise error
   allow=self.allowed();sym=msg.get('S')
   if kind=='BAR':self.p.on_bar(sym,msg,received_at,allow)
   elif kind=='TRADE':self.p.on_trade(sym,msg,received_at,allow)
   elif kind=='STATUS':self.rec.on_status(msg);self.p.on_status(msg)
   self.rec.on_stream_message(kind,msg)
   return True
 def _record_bar_delay(self,item,status,start_delay,complete_delay):
  if item[0]!='BAR':return
  try:self.delay_stats.record(item[3],start_delay,complete_delay,self.max_age,status)
  except Exception:self.delay_stats.record_errors+=1
 def _work_batch(self,batch):
  records=[]
  for i,item in enumerate(batch):
   self.inflight=item;self._batch_waiting=len(batch)-i-1;self._start_delay=0.
   if not self.accepting:break
   t0=time.monotonic();self._element_started=t0;TLS.ingress=True
   if self._ingress_diagnostics is not None:
    self._waiting_batch=(batch,i+1)
    self._worker_item=(threading.get_ident(),item,t0)
   from ipr.redis_read_recovery import active_read
   self._read_witness=ReadWitness(item[3]+self.max_age)
   scope=active_read.set(self._read_witness)
   try:
    ok=self._work(item);error=self._read_witness.timeout or self._read_witness.late_success
    if error is not None:ok=False
   except Exception as exc:ok=False;error=exc
   finally:
    active_read.reset(scope)
    self._worker_item=None
    TLS.ingress=False
    probe=getattr(self.p,"contention_probe",None)
    if probe:
     probe.record("element",item[0],time.monotonic()-t0)
     if time.monotonic()-t0>1.:probe.request("ELEMENT_OVER_1_SECOND",item[3])
    self._element_started=None
   records.append((item,ok,error,self._start_delay,time.monotonic()-item[3]))
   if error is not None:break
  return records
 async def _consume(self):
  try:
   while self.accepting:
    first=await self.q.get();batch=[first]
    while len(batch)<self.batch_size and not self.q.empty():batch.append(self.q.get_nowait())
    self.inflight=first;self._batch_waiting=len(batch)-1
    if self._ingress_diagnostics is not None:self._waiting_batch=(batch,0)
    try:
     runtime=getattr(self.p,'runtime',None)
     if runtime is None:
      records=await asyncio.get_running_loop().run_in_executor(self.executor,self._work_batch,batch)
     else:
      from ipr.redis_read_recovery import tracked_worker,EpochPaused
      try:records=await tracked_worker(runtime,self._work_batch,batch,executor=self.executor)
      except EpochPaused:records=[]
     for item,ok,error,start_delay,complete_delay in records:
      if ok:
       self.processed[item[0]]+=1;self.max_complete_delay=max(self.max_complete_delay,complete_delay)
      else:self.dropped[item[0]]+=1
      self._record_bar_delay(item,'OK'if ok else'FAILED_OR_DROPPED',start_delay,complete_delay)
      if error is not None:
       from confluence_diagnostics import raise_if_leadership_lost
       try:raise_if_leadership_lost(error)
       except Exception:self.p._confluence_lease_lost=True
       self._fail(error)
     for item in batch[len(records):]:self.dropped[item[0]]+=1
     if self._age_pending and not self.failure.done():
      self._fail(IngressBacklogError('INGRESS_BACKLOG_TIMEOUT'))
    finally:
     self._read_witness=None
     self._waiting_batch=None
     self._batch_waiting=0;self.inflight=None
     for item in batch:self.q.task_done()
  except asyncio.CancelledError:raise
 async def _watch_age(self):
  while self.accepting:
   await asyncio.sleep(.25)
   # Private asyncio queue belongs to this loop; bounded peek, no copy/walk.
   probe=getattr(self.p,"contention_probe",None)
   if probe and self._element_started and time.monotonic()-self._element_started>1.0:
    probe.request("ELEMENT_OVER_1_SECOND",self.inflight[3] if self.inflight else self._element_started)
   oldest=self.inflight or (self.q._queue[0] if self.q.qsize() else None)
   if oldest and time.monotonic()-oldest[3]>2.0:
    probe=getattr(self.p,"contention_probe",None)
    if probe:probe.request("QUEUE_AGE_OVER_2_SECONDS",oldest[3])
   if oldest and time.monotonic()-oldest[3]>self.max_age:
    witness=self._read_witness
    if witness is not None and witness.expire_if_reading():
     # Close at the existing age limit. Only defer classifying the error.
     self.accepting=False;self._age_pending=True
     if self.on_gap is not None:self.on_gap()
     try:await asyncio.wait_for(asyncio.shield(self.failure),timeout=11.)
     except asyncio.TimeoutError:self._fail(IngressBacklogError('INGRESS_BACKLOG_TIMEOUT'))
    else:self._fail(IngressBacklogError('INGRESS_BACKLOG_TIMEOUT'))
   elif self._ingress_diagnostics is not None and oldest and time.monotonic()-oldest[3]>2.0:
    self._observe_ingress('QUEUE_AGE_OVER_2_SECONDS',age_item=oldest)
 def _observe_ingress(self,trigger,error=None,*,age_item=None):
  try:
   now=time.monotonic()
   if trigger=='QUEUE_AGE_OVER_2_SECONDS':
    previous=self._last_age_diagnostic
    if previous and (previous[0]==age_item[3] or now-previous[1]<5.):return
    self._last_age_diagnostic=(age_item[3],now)
   worker=self._worker_item
   pending=self._waiting_batch
   # Under supported CPython, deque.copy() takes a bounded snapshot without
   # walking a live iterator or invoking asyncio methods from the worker.
   queued=self.q._queue.copy() if self.q is not None else ()
   batch_tail=pending[0][pending[1]:] if pending else ()
   counts=Counter(item[0] for item in queued)
   counts.update(item[0] for item in batch_tail)
   oldest=min((item[3] for item in chain(queued,batch_tail)),default=None)
   thread_id,item,started=worker if worker else (None,None,None)
   symbol=item[1].get('S') if item else None
   if type(symbol) is not str or not re.fullmatch(r'[A-Z0-9.\-]{1,16}',symbol):symbol=None
   lock_snapshot=getattr(self.p._decision_lock,'ingress_lock_snapshot',None)
   owner,waiters=lock_snapshot(now) if lock_snapshot else (None,None)
   owner_id=owner['thread_id'] if owner else None
   frames=sys._current_frames()
   stacks={}
   for role,tid in (('worker',thread_id),('owner',owner_id)):
    if tid is None or (role=='owner' and tid==thread_id):continue
    frame=frames.get(tid);stack=[]
    while frame is not None and len(stack)<12:
     code=frame.f_code
     stack.append((code.co_filename.rsplit('/',1)[-1][:80],frame.f_lineno,code.co_name[:48]))
     frame=frame.f_back
    stacks[role]=(tid,stack)
   observed=age_item or (worker[1] if worker else self.inflight)
   self._ingress_diagnostics(
    dict(trigger=trigger,reason=str(error) if isinstance(error,IngressBacklogError) and str(error) in
         {'INGRESS_BACKLOG_TIMEOUT','INGRESS_QUEUE_TOO_OLD','INGRESS_QUEUE_FULL'} else None,
         capture_monotonic=now,queue_length=sum(counts.values()),
         queue_by_kind={kind:counts[kind] for kind in ('BAR','TRADE','STATUS')},
         oldest_queued_age_seconds=max(0.,now-oldest) if oldest is not None else None,
         trigger_item_age_seconds=max(0.,now-observed[3]) if observed else None,
         worker={'thread_id':thread_id,'kind':item[0],'symbol':symbol,
                 'processing_seconds':now-started} if worker else None,
         decision_lock_owner=owner,decision_lock_waiters=waiters,
         scope='best-effort sampled fields; waiting excludes current worker; waiters max 16'),
    stacks)
  except Exception:
   pass
 async def wait_failure(self):
  return await asyncio.shield(self.failure)
 async def end(self):
  self.accepting=False
  if self.watch:self.watch.cancel();await asyncio.gather(self.watch,return_exceptions=True)
  # No new job can start. An in-flight thread isn't forcibly killed; await it before reconnect.
  if self.task:
   if self.inflight is None:self.task.cancel()
   await asyncio.gather(self.task,return_exceptions=True);self.task=None
  if self.q:
   while not self.q.empty():
    item=self.q.get_nowait();self.dropped[item[0]]+=1;self.q.task_done()
  if self.executor:self.executor.shutdown(wait=False,cancel_futures=True);self.executor=None
 def snapshot(self):
  return {'bar_delay_distribution':self.delay_stats.snapshot(),'max_age_seconds':self.max_age,'received':dict(self.received),'processed':dict(self.processed),'ignored_no_interest_or_control':dict(self.ignored),'dropped':dict(self.dropped),'queue_length':(self.q.qsize() if self.q else 0)+self._batch_waiting,'worker_batch_size':self.batch_size,'queue_capacity':self.capacity,'queue_high_water':self.high_water,'inflight':1 if self.inflight else 0,'max_receive_to_processing_seconds':self.max_delay,'max_receive_to_processing_start_seconds':self.max_delay,'max_receive_to_processing_complete_seconds':self.max_complete_delay,'max_reader_callback_seconds':self.max_reader_callback,'fail_closed_count':self.failure_count,'scope':'decoded callback receive, cumulative per process; per-field observational snapshot; NOT wire latency or a hard realtime guarantee'}
