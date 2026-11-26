"""Optional pre-open BAR shortlist; market-entry gates are owned by existing code."""
import json
import math
from datetime import timedelta

from dreview.core import CAP

from .data import dt
from .ranking import clip, float_points


def price_and_time(envelope, now):
    trade = envelope.get('data', {}).get('latestTrade') or {}
    price = trade.get('p')
    if type(price) not in (int, float) or not math.isfinite(price) or not 1 <= price <= 50:
        return None
    try:
        timestamp = dt(trade['t'])
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    if not 0 <= (now - timestamp).total_seconds() <= 60:
        return None
    return price, timestamp


def rank(snapshots, history, floats, news, wall, counts):
    read_at = wall()
    counts['price_and_time'] = counts['valid_history'] = 0
    scores = {}
    for symbol, envelope in snapshots.items():
        trade = price_and_time(envelope, read_at)
        features = history.get(symbol)
        if not trade:
            continue
        counts['price_and_time'] += 1
        if not features:
            continue
        high, low, close = (features.get(key) for key in ('high', 'low', 'close'))
        if not all(type(x) in (int, float) and math.isfinite(x) and x > 0
                   for x in (high, low, close)) or low > high:
            continue
        counts['valid_history'] += 1
        price, timestamp = trade
        proximity = 20 * (1 - clip(abs(price / high - 1) / .05))
        compression = 10 * (1 - clip((high - low) / close / .20))
        scores[symbol] = (proximity + compression + float_points(floats.value(symbol)), timestamp)
    top = sorted(scores, key=lambda symbol: (-scores[symbol][0], symbol))[:750]
    if top:
        news.refresh(top)
        if getattr(news, 'error', None):
            raise RuntimeError('PREOPEN_SEED_NEWS_UNAVAILABLE')
    top = set(top)
    end = wall()
    return {
        symbol: round(score + (5 if symbol in top and positive_news(news.read(symbol)) else 0), 12)
        for symbol, (score, timestamp) in scores.items()
        if 0 <= (end - timestamp).total_seconds() <= 60
    }


def positive_news(row):
    return bool(row.get('positive') and row.get('bonus', 0) > 0)


MIN_SEED = 30
MAX_SEED = 100


def recent_bars(rows, edge):
    return len({dt(row['t']) for row in rows
                if edge - timedelta(minutes=10) <= dt(row['t']) < edge
                and dt(row['t']).second == dt(row['t']).microsecond == 0})


class PreopenSeed:
    def __init__(self, market, wall):
        self.wall = wall
        self.open = dt(market['open'])
        self.start = self.open - timedelta(minutes=2)
        self.cutoff = self.open - timedelta(seconds=30)
        self.release = self.open + timedelta(minutes=3)
        self.at = None
        self.scope = frozenset()
        self.priority = ()
        self.ack = None
        self.first = None
        self.done = False

    def report(self, status, stage='PREOPEN_SEED', **fields):
        try:
            print(json.dumps({'stage': stage, 'at': self.wall().isoformat(),
                              'status': status, **fields}), flush=True)
        except Exception:
            pass

    def hold(self):
        if self.at is None or self.done:
            return False
        if self.wall() < self.release:
            return True
        self.done = True
        self.report('RELEASED')
        return False

    def fit_pins(self, target, pins):
        # Pins are canonical. Sacrifice optional slots only when hard CAP is hit.
        excess = len(target) - CAP
        if excess > 0:
            optional = list(reversed(self.priority))
            optional.extend(sorted(target - set(pins) - self.scope, reverse=True))
            for symbol in optional:
                if excess and symbol in target and symbol not in pins:
                    target.remove(symbol)
                    excess -= 1
        return target

    def note_ack(self, runtime):
        if self.at is not None and not self.done and self.ack is None and self.scope <= runtime.c.bar:
            self.ack = self.wall()
            self.report('ACK', bar_count=len(runtime.c.bar))

    def note_bar(self, runtime, msg, received):
        if self.ack is None or self.done or self.first is not None or msg.get('T') != 'b':
            return
        s = msg.get('S')
        if s in self.scope and runtime.proof.live_count(s, received):
            self.first = received
            self.report('FIRST_WITNESS', received_at=received.isoformat())

    def note_recovery(self, ok, report):
        if self.at is None or self.done:
            return
        counts = {}
        for reason in report.get('quarantine', {}).values():
            counts[reason] = counts.get(reason, 0) + 1
        self.report('TRUSTED' if ok else 'RECOVERY_PENDING', reason=report.get('reason'),
                    quarantined=sum(counts.values()), quarantine_reasons=counts)

    def collect(self, runtime, bundle, features, floats, news, counts):
        def fresh_window():
            if self.wall() >= self.cutoff or runtime.stop.is_set():
                raise TimeoutError('PREOPEN_SEED_DEADLINE')
        labels = sorted(set(bundle['eligible']))
        counts['eligible'] = len(labels)
        snapshots = {}
        for offset in range(0, len(labels), 100):
            fresh_window()
            snapshots.update(runtime.a.rest.snapshot_envelopes(labels[offset:offset+100], self.wall))
        fresh_window()
        counts['snapshots'] = len(snapshots)
        scores = rank(snapshots, features, floats, news, self.wall, counts)
        counts['fresh_after_news'] = len(scores)
        edge = self.wall().replace(second=0, microsecond=0)
        qualified = []
        for offset in range(0, len(scores), 100):
            fresh_window()
            batch = sorted(scores)[offset:offset+100]
            bars = runtime.a.rest.bars_multi(batch, edge-timedelta(minutes=10), edge, '1Min')
            qualified.extend(s for s in batch if recent_bars(bars[s], edge) >= 5)
        fresh_window()
        counts['five_bars'] = len(qualified)
        now = self.wall()
        qualified = [s for s in qualified if price_and_time(snapshots[s], now)]
        counts['candidates'] = len(qualified)
        return sorted(qualified, key=lambda s: (-scores[s], s))

    def attempt(self, runtime, bundle, features, floats, news, selector):
        counts = {}
        try:
            with runtime.heavy_window.operation('scan_rest'):
                ordered = self.collect(runtime, bundle, features, floats, news, counts)
        except Exception as error:
            self.report('FETCH_FAILED', error_type=type(error).__name__, **counts)
            return
        bridge = runtime.a.bridge
        with bridge.p._decision_lock:
            needs = bridge.needs(recovery_symbols=runtime.a.barrier.persisted_R)
        if (self.wall() >= self.cutoff or runtime.stop.is_set() or runtime.c.inflight
                or runtime.c.failed or not runtime.auth or runtime.planner.pending is not None):
            self.report('WINDOW_OR_CONTROL_UNAVAILABLE', **counts)
            return
        pins = set(needs.pins)
        optional = [s for s in ordered if s not in pins][:min(MAX_SEED, max(0, CAP-len(pins)))]
        if len(optional) < MIN_SEED:
            self.report('INSUFFICIENT_SEED', size=len(optional), **counts)
            return
        self.at = self.wall()
        self.priority = tuple(optional)
        self.scope = frozenset(optional)
        self.report('PROPOSED', size=len(optional), pin_count=len(pins), **counts)
        runtime.planner.propose(needs, set(self.scope) | pins)
        selector.current = set(runtime.c.desired_bar)

    async def send_when_open(self, stop, send, pause):
        while not stop.is_set():
            delay = (self.open - self.wall()).total_seconds()
            if delay <= 0:
                return await send()
            await pause(stop, min(delay, 30))
