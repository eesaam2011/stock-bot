import json
from datetime import datetime,timedelta,timezone
from itertools import groupby
from trade_monitor import TradeState,MarketEvent,apply_event,MonitorEvent
from state_store import key_trade,key_outbox,canonical_json,base_record,validate_record
from event_ids import trade_event_id
from redis_lua_production import ProductionRedisLua
UTC=timezone.utc
TERMINAL={"CLOSED_STOP","CLOSED_T2","CLOSED_POST_T1_BREAKEVEN_EXIT","MONITORING_EXPIRED","RECOVERY_PATH_AMBIGUOUS"}
EVENT_MAP={"T1":"T1","T2":"T2","STOP":"STOP","POST_T1_EXIT":"POST_T1_EXIT","MONITORING_EXPIRED":"FINAL","RECOVERY_PATH_AMBIGUOUS":"FINAL"}

class ActiveTradeRecoveryError(RuntimeError):pass

def parse_ts(v):
    if isinstance(v,datetime):return v
    return datetime.fromisoformat(str(v).replace("Z","+00:00"))

class ActiveTradeChronologicalReconciler:
    def __init__(self,rest,redis_client,worker_id,now_fn=None):
        self.rest=rest;self.r=redis_client;self.worker_id=worker_id
        self.lua=ProductionRedisLua(redis_client);self.now_fn=now_fn or (lambda:datetime.now(UTC))

    def _state(self,t):
        from ipr.display_levels import monitoring_prices
        pre=t.get("pre_halt_state")
        return TradeState(t["state"],*monitoring_prices(t),parse_ts(t["monitoring_deadline"]),pre)

    def _events(self,t,start,end):
        from ipr.price_policy import missing_metadata_stop_allowed,trade_price_allowed,trigger_metadata
        trades=self.rest.trades(t["symbol"],start,end)
        bars=self.rest.native_1m_gap(t["symbol"],start,end)
        ev=[];seq=0
        for x in trades:
            ts=x.get("t");price=x.get("p")
            if ts is None or price is None:continue
            ev.append(MarketEvent("TRADE",parse_ts(ts),seq,float(price),trade_price_allowed(x),trigger_metadata(x),missing_metadata_stop_allowed(x)));seq+=1
        for b in bars:
            ts=b.get("t");close=b.get("c")
            if ts is None or close is None:continue
            # Native 1Min timestamp is bar start; close becomes decision-available at bar end.
            ev.append(MarketEvent("BAR_CLOSE",parse_ts(ts)+timedelta(minutes=1),seq,float(close),True));seq+=1
        return sorted(ev,key=lambda e:(e.event_ts,e.sequence))

    def _group_ambiguous(self,state,group):
        # Historical recovery cannot prove ordering for equal timestamps. If the first
        # eligible event could yield different terminal outcomes, fail closed.
        outcomes=set()
        for e in group:
            ns,_=apply_event(state,e);outcomes.add(ns.state if ns.state in TERMINAL else "NONTERMINAL")
        terminals={x for x in outcomes if x!="NONTERMINAL"}
        return len(terminals)>1

    def _commit(self,expected,new_state,event_name,event_ts,breach_price=None,market_event=None):
        generation=int(self.r.get(self.lua.generation_key) or 0)
        new=dict(expected);new["state"]=new_state;new["updated_at"]=event_ts.isoformat();new["leader_generation"]=generation;new["worker_instance_id"]=self.worker_id
        et=EVENT_MAP[event_name];eid=trade_event_id(et,expected["trade_id"])
        out=base_record("outbox",expected["session"],expected["symbol"],"PENDING",event_ts.isoformat())
        payload={"trade_id":expected["trade_id"],"event":event_name,"event_ts":event_ts.isoformat(),"recovered":True}
        if market_event is not None and market_event.kind == "TRADE":
            payload.update(market_trade_time_utc=event_ts.astimezone(UTC).isoformat(),
                           market_trade_price=market_event.price,
                           trigger_metadata=market_event.metadata)
        if breach_price is not None:payload["first_observed_breach_price"]=breach_price
        out.update(event_id=eid,event_type=et,payload=payload,attempt_count=0,leader_generation=generation)
        validate_record(new);validate_record(out)
        self.lua.atomic_trade_event(self.worker_id,key_trade(expected["trade_id"]),canonical_json(expected),canonical_json(new),key_outbox(eid),canonical_json(out))
        return new

    def _reconcile_managed(self, trade, start, now):
        from ipr.managed_position import expire, observe_trade, position_from_record
        from ipr.managed_trade_event import commit

        current = trade
        position = position_from_record(trade, deadline=parse_ts(trade["monitoring_deadline"]))
        for event in self._events(trade, start, min(now, position.deadline)):
            if event.kind != "TRADE" or not start <= event.event_ts < position.deadline:
                continue
            if position.last_at is not None and event.event_ts <= position.last_at:
                continue
            position, alerts = observe_trade(position, event.event_ts, event.price,
                                             eligible=event.eligible, stop_only=event.stop_only)
            if alerts:
                generation = int(self.r.get(self.lua.generation_key) or 0)
                current = commit(self.lua, self.r, self.worker_id, generation,
                                 current, position, alerts, event.event_ts, event.price, recovered=True, metadata=event.metadata)
                if position.closed:
                    break
        position, alerts = expire(position, now)
        if alerts:
            generation = int(self.r.get(self.lua.generation_key) or 0)
            current = commit(self.lua, self.r, self.worker_id, generation,
                             current, position, alerts, now, None, recovered=True)
        return {"ambiguous": False, "state": current["state"], "trade": current}

    def reconcile(self,trade):
        if trade["state"]=="HALTED_ACTIVE":return {"ambiguous":True,"reason":"HALTED_ACTIVE_REQUIRES_STATUS_RECONCILIATION"}
        start=parse_ts(trade.get("updated_at") or trade.get("entry_alert_sent_at"))
        now=self.now_fn()
        from ipr.managed_trade_event import enabled
        if enabled(trade):
            if trade["state"] in TERMINAL:
                return {"ambiguous": False, "state": trade["state"], "trade": trade}
            return self._reconcile_managed(trade, start, now)
        events=self._events(trade,start,now);state=self._state(trade);current=dict(trade)
        for _,g in groupby(events,key=lambda e:e.event_ts):
            group=list(g)
            if self._group_ambiguous(state,group):
                return {"ambiguous":True,"reason":"RECOVERY_PATH_AMBIGUOUS","event_ts":group[0].event_ts.isoformat()}
            for e in group:
                ns,evt=apply_event(state,e)
                if evt!=MonitorEvent.NONE:
                    if evt in {MonitorEvent.HALT,MonitorEvent.RESUME}:return {"ambiguous":True,"reason":"STATUS_EVENT_REQUIRES_STATUS_STREAM"}
                    current=self._commit(current,ns.state,evt.value,e.event_ts,e.price if evt==MonitorEvent.STOP else None,e)
                    state=ns
                    if state.state in TERMINAL:return {"ambiguous":False,"state":state.state,"trade":current}
                else:state=ns
        if now>state.monitoring_deadline and state.state not in TERMINAL:
            expiry_ts=state.monitoring_deadline+timedelta(microseconds=1)
            ns,evt=apply_event(state,MarketEvent("TIMEOUT",expiry_ts,10**12,None,True))
            current=self._commit(current,ns.state,evt.value,expiry_ts);state=ns
        return {"ambiguous":False,"state":state.state,"trade":current}
