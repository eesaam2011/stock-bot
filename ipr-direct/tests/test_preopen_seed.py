import asyncio
import contextlib
import io
import threading
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import Mock

from dreview.core import Needs
from ipr import review_flags
from ipr.preopen_seed import PreopenSeed
from r4b.replan import UnionPlanner

NOW = datetime(2026, 11, 23, 14, 28, tzinfo=timezone.utc)


def fixture(n):
    symbols = ['S%03d' % v for v in range(n)]
    clock = [NOW]
    seed = PreopenSeed({'open': NOW + timedelta(minutes=2)}, lambda: clock[0])
    ctl = NS(inflight=None, failed=False, desired_bar=set(), desired_trade=set(), root=NS(symbols=set(symbols)|{'PIN','NEXT'},check=lambda:None), needs=None)
    rest=NS(snapshot_envelopes=Mock(side_effect=lambda group, wall:{
        s: {'data': {'latestTrade': {'p': 10, 't': NOW.isoformat()}}} for s in group}),
        bars_multi=Mock(side_effect=lambda syms,start,end,tf:{
            s: [{'t': (NOW-timedelta(minutes=i)).isoformat()} for i in range(1,6)] for s in syms}))
    runtime = NS(auth=True,c=ctl,a=NS(rest=rest,control_lock=threading.RLock(),
        barrier=NS(persisted_R=set()),bridge=NS(p=NS(_decision_lock=threading.RLock()),needs=lambda **_:Needs(1,bar=frozenset({'PIN'})))),
        stop=NS(is_set=lambda:False),state=NS(append_epoch=Mock()), checkpoint=Mock(),
        revoke=Mock(),heavy_window=NS(operation=lambda _:contextlib.nullcontext()),preopen_seed=seed)
    def set_desired(target, needs):
        ctl.desired_bar=set(target)
        ctl.desired_trade=set(needs.trades)
        ctl.needs=needs
    runtime.set_desired=set_desired
    runtime.planner=UnionPlanner(runtime)
    selector=NS(current=set(),last=None)
    floats=NS(value=lambda s:{'status':'UNKNOWN'})
    news=NS(refresh=Mock(),read=lambda s:{})
    features={s:dict(high=10.,low=9.,close=10.) for s in symbols}
    def attempt():
        seed.attempt(runtime,{'eligible':symbols},features,floats,news,selector)
    return seed,runtime,selector,clock,attempt


class SeedTests(unittest.TestCase):
    def test_review_branch_enabled(self):
        self.assertIs(review_flags.PREOPEN_SEED_ENABLED, False)

    def test_minimum_maximum_and_pins(self):
        for n,expected in [(29,0),(30,30),(100,100),(150,100),(170,100)]:
            with self.subTest(n=n):
                seed,r,sel,clock,attempt=fixture(n)
                with contextlib.redirect_stdout(io.StringIO()) as out:attempt()
                self.assertEqual(len(seed.scope),expected)
                self.assertIsNone(sel.last)
                self.assertEqual(seed.hold(),bool(expected))
                if expected:
                    self.assertEqual(len(r.c.desired_bar),expected+1)
                    self.assertIn('PIN',r.c.desired_bar)
                else:
                    self.assertIn('INSUFFICIENT_SEED',out.getvalue())
                    r.state.append_epoch.assert_not_called()

    def test_failure_and_cutoff_leave_selection_untouched(self):
        for late in (False,True):
            seed,r,sel,clock,attempt=fixture(40)
            if late:
                clock[0]=seed.cutoff
            else:
                r.a.rest.bars_multi.side_effect=ConnectionError()
            with contextlib.redirect_stdout(io.StringIO()) as out:attempt()
            self.assertIn('FETCH_FAILED',out.getvalue())
            self.assertFalse(seed.hold())
            self.assertEqual(sel.current,set())
            self.assertIsNone(sel.last)
            r.state.append_epoch.assert_not_called()
            if late:r.a.rest.snapshot_envelopes.assert_not_called()

    def test_first_trial_cap_is_100_excluding_pins(self):
        seed, runtime, _, _, attempt = fixture(101)
        with contextlib.redirect_stdout(io.StringIO()):
            attempt()
        self.assertEqual(len(seed.scope), 100)
        self.assertEqual(runtime.c.desired_bar, set(seed.scope) | {'PIN'})

    def test_november_24_calendar_offsets(self):
        market_open = datetime(2026, 11, 24, 14, 30, tzinfo=timezone.utc)
        seed = PreopenSeed({'open': market_open}, lambda: market_open)
        self.assertEqual(seed.start, market_open.replace(hour=14, minute=28))
        self.assertEqual(seed.cutoff, market_open.replace(minute=29, second=30))
        self.assertEqual(seed.release, market_open.replace(minute=33))

    def test_mid_batch_snapshot_failure_cannot_propose(self):
        seed, runtime, selector, _, attempt = fixture(150)
        fetch = runtime.a.rest.snapshot_envelopes
        fetch.side_effect = [fetch([], None), ConnectionError('fixture')]
        fetch.reset_mock()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            attempt()
        self.assertEqual(fetch.call_count, 2)
        self.assertIn('FETCH_FAILED', output.getvalue())
        self.assertFalse(seed.hold())
        self.assertEqual(runtime.c.desired_bar, set())
        self.assertIsNone(selector.last)
        runtime.state.append_epoch.assert_not_called()

    def test_proposed_seed_without_ack_stays_held_at_cutoff(self):
        seed, runtime, _, clock, attempt = fixture(30)
        with contextlib.redirect_stdout(io.StringIO()):
            attempt()
        proposed = runtime.c.desired_bar.copy()
        clock[0] = seed.cutoff
        self.assertIsNone(seed.ack)
        self.assertIsNone(seed.first)
        self.assertTrue(seed.hold())
        self.assertEqual(runtime.c.desired_bar, proposed)
        clock[0] = seed.release
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(seed.hold())

    def test_pin_during_hold_and_release(self):
        seed,r,sel,clock,attempt=fixture(30)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            attempt()
            r.planner.propose(Needs(2,bar=frozenset({'NEXT','PIN'})))
            self.assertEqual(len(r.c.desired_bar),32)
            self.assertTrue(seed.hold())
            clock[0]=seed.release
            self.assertFalse(seed.hold())
        self.assertIn('PREOPEN_SEED_PIN_ADMITTED',out.getvalue())
        self.assertIn('RELEASED',out.getvalue())
        r.revoke.assert_not_called()

    def test_sender_defers_all_telegram_before_open(self):
        seed,r,sel,clock,attempt=fixture(30)
        called=[]
        async def sender():
            called.append(clock[0])
        async def pause(stop,delay):
            self.assertFalse(called)
            clock[0]+=timedelta(seconds=delay)
        asyncio.run(seed.send_when_open(r.stop,sender,pause))
        self.assertEqual(called,[seed.open])

    def test_signal_admission_rejects_premarket_and_crossing(self):
        from reference_app.signal_admission import SignalAdmission
        market=NOW+timedelta(minutes=2)
        gate=SignalAdmission('2026-11-23',{'open_utc':market,'close_utc':market+timedelta(hours=6)})
        self.assertEqual(gate.window_reason(NOW),'OUTSIDE_MARKET_HOURS')
        self.assertEqual(gate.reason(market,market,1),'BAR_OUTSIDE_MARKET_HOURS')
        self.assertEqual(gate.reason(market+timedelta(minutes=1),market+timedelta(minutes=1),5),'BAR_SPANS_MARKET_OPEN')
