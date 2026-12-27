import { useCallback, useEffect, useState } from 'react';
import { Panel } from './Panel';

interface TwoXRow {
  key: string;
  symbol: string;
  side: string;
  strike: number;
  shape: string;
  grade: string;
  status: 'signal' | 'open' | 'closed';
  signalAt: string;
  basePremium: number;
  launchLevel: number;
  observedPremium: number;
  fillPremium: number;
  fillGapPct: number;
  late: boolean;
  solo: boolean;
  stopPremium: number;
  indexPtsTo2x?: number | null;
  indexPctTo2x?: number | null;
  last?: number | null;
  peakMultiple?: number | null;
  exit?: { reason: string; at: string; premium: number } | null;
  resultPct?: number;
  hit1_5x?: boolean;
  hit2x?: boolean;
  hit3x?: boolean;
  pnlSizedInr?: number;
  lots?: number;
}

interface BookStats {
  closed: number;
  wins: number;
  hit1_5x: number;
  hit2x: number;
  hit3x: number;
  pnlSizedInr: number;
  avgResultPct: number;
}

interface TwoXView {
  date: string | null;
  rule?: Record<string, string | number>;
  twoXRows: TwoXRow[];
  recentRows: TwoXRow[];
  status: {
    strikesWatched: number;
    signals: number;
    byShape: Record<string, number>;
    open: unknown[];
    summary: {
      signals: number;
      twoXSignals: number;
      lateFills: number;
      twoX: { oneAtATime: BookStats; oneAtATimeCall: BookStats; oneAtATimePut: BookStats; everySignal: BookStats };
    };
  } | null;
}

const SHAPE_LABEL: Record<string, string> = {
  breakout: 'Day-high breakout',
  dip: 'Dip in uptrend',
  v: 'V (fall + rip)',
  flat_vertical: 'Flat → vertical',
  fast: 'Fast lift',
  day_low: 'Day-low turn',
  other: 'Other',
};

function hhmm(iso?: string): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '—';
  return d.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'Asia/Kolkata' });
}

function inr(v?: number): string {
  if (v === undefined || v === null || Number.isNaN(v)) return '—';
  const sign = v > 0 ? '+' : v < 0 ? '−' : '';
  return `${sign}₹${Math.abs(Math.round(v)).toLocaleString('en-IN')}`;
}

function tone(v?: number): string {
  if (!v) return 'text-gray-300';
  return v > 0 ? 'text-nexus-green' : 'text-nexus-red';
}

function outcome(r: TwoXRow): { text: string; cls: string } {
  if (r.status !== 'closed') {
    const m = r.peakMultiple ?? 0;
    return { text: `open · peak ${m.toFixed(2)}×`, cls: 'text-nexus-accent' };
  }
  const res = r.resultPct ?? 0;
  const tag = r.hit3x ? ' · 3×' : r.hit2x ? ' · 2×' : r.hit1_5x ? ' · 1.5×' : '';
  const why = r.exit?.reason === 'profit_lock' ? 'locked' : r.exit?.reason === 'stop' ? 'stop' : 'flat';
  return { text: `${res > 0 ? '+' : ''}${res.toFixed(0)}% ${why}${tag}`, cls: tone(res) };
}

function BookLine({ label, b }: { label: string; b?: BookStats }) {
  if (!b) return null;
  return (
    <div className="flex items-center justify-between text-[11px] font-mono">
      <span className="text-nexus-muted">{label}</span>
      <span className="text-gray-300">
        {b.closed} done · {b.wins} won · 1.5× {b.hit1_5x} · 2× {b.hit2x}
        <span className={`ml-2 font-bold ${tone(b.pnlSizedInr)}`}>{inr(b.pnlSizedInr)}</span>
      </span>
    </div>
  );
}

function RowLine({ r }: { r: TwoXRow }) {
  const o = outcome(r);
  return (
    <tr className="border-t border-nexus-border/60">
      <td className="py-1 pr-2 font-mono text-gray-400">{hhmm(r.signalAt)}</td>
      <td className={`py-1 pr-2 font-mono ${r.side === 'CALL' ? 'text-nexus-green' : 'text-nexus-red'}`}>
        {r.symbol} {r.strike} {r.side === 'CALL' ? 'CE' : 'PE'}
      </td>
      <td className="py-1 pr-2 text-gray-300">{SHAPE_LABEL[r.shape] ?? r.shape}</td>
      <td className="py-1 pr-2 font-mono text-gray-300">
        {r.fillPremium.toFixed(1)}
        {r.late ? <span className="ml-1 text-nexus-yellow" title="Price was more than 5% past the trigger">late</span> : null}
      </td>
      <td className="py-1 pr-2 font-mono text-gray-400">{r.stopPremium.toFixed(1)}</td>
      <td className="py-1 pr-2 font-mono text-gray-400">{r.indexPtsTo2x != null ? `${Math.round(r.indexPtsTo2x)} pts` : '—'}</td>
      <td className={`py-1 font-mono ${o.cls}`}>{o.text}</td>
    </tr>
  );
}

export function TwoXSignalPanel({ pollMs = 15000 }: { pollMs?: number }) {
  const [data, setData] = useState<TwoXView | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [showAll, setShowAll] = useState(false);

  const load = useCallback(async () => {
    try {
      const res = await fetch('/api/ai/twox-signal');
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setData((await res.json()) as TwoXView);
      setErr(null);
    } catch (e) {
      setErr(e instanceof Error ? e.message : 'failed');
    }
  }, []);

  useEffect(() => {
    void load();
    const id = setInterval(load, pollMs);
    return () => clearInterval(id);
  }, [load, pollMs]);

  const st = data?.status;
  const sum = st?.summary;
  const rows = showAll ? data?.recentRows ?? [] : data?.twoXRows ?? [];

  return (
    <Panel title="2× Signal — premium launch tracker" badge="NO ORDERS" badgeColor="bg-nexus-yellow">
      <div className="space-y-3 text-xs">
        <p className="text-nexus-muted leading-relaxed">
          Fires when a premium the budget can buy jumps 15% off its 15-min low. Graded{' '}
          <b className="text-white">2×</b> only when the jump breaks the premium&apos;s own day high — the one shape
          that made money on 37 past days — and is marked late when the price is over 5% past the trigger (late
          fills lost). Paper exit: stop 25%, keep 40% of the gain from +15%, your ratchet from +50%.
        </p>
        {err ? <div className="text-nexus-red">Could not load: {err}</div> : null}
        {!st ? (
          <div className="text-nexus-muted">Waiting for today&apos;s tape (starts 10:00 IST after 15 min of prices).</div>
        ) : (
          <>
            <div className="grid grid-cols-3 gap-2">
              <div className="rounded-md border border-nexus-border bg-black/20 p-2">
                <div className="text-[10px] uppercase text-nexus-muted">Launches</div>
                <div className="text-lg font-mono font-bold text-white">{st.signals}</div>
              </div>
              <div className="rounded-md border border-nexus-border bg-black/20 p-2">
                <div className="text-[10px] uppercase text-nexus-muted">2× signals</div>
                <div className="text-lg font-mono font-bold text-nexus-accent">{sum?.twoXSignals ?? 0}</div>
              </div>
              <div className="rounded-md border border-nexus-border bg-black/20 p-2">
                <div className="text-[10px] uppercase text-nexus-muted">Late fills</div>
                <div className="text-lg font-mono font-bold text-nexus-yellow">{sum?.lateFills ?? 0}</div>
              </div>
            </div>
            <div className="space-y-1">
              <BookLine label="Paper book (one trade at a time)" b={sum?.twoX.oneAtATime} />
              <BookLine label="· of which CALL" b={sum?.twoX.oneAtATimeCall} />
              <BookLine label="· of which PUT" b={sum?.twoX.oneAtATimePut} />
            </div>
            <div className="flex flex-wrap gap-1">
              {Object.entries(st.byShape).map(([k, v]) => (
                <span key={k} className="rounded border border-nexus-border px-1.5 py-0.5 text-[10px] text-gray-300">
                  {SHAPE_LABEL[k] ?? k}: {v}
                </span>
              ))}
            </div>
          </>
        )}
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => setShowAll(false)}
            className={`rounded px-2 py-0.5 text-[10px] border ${!showAll ? 'border-nexus-accent text-nexus-accent' : 'border-nexus-border text-nexus-muted'}`}
          >
            2× only
          </button>
          <button
            type="button"
            onClick={() => setShowAll(true)}
            className={`rounded px-2 py-0.5 text-[10px] border ${showAll ? 'border-nexus-accent text-nexus-accent' : 'border-nexus-border text-nexus-muted'}`}
          >
            All shapes
          </button>
        </div>
        {rows.length ? (
          <div className="overflow-x-auto">
            <table className="w-full text-[11px]">
              <thead>
                <tr className="text-left text-[10px] uppercase text-nexus-muted">
                  <th className="pr-2 font-normal">Time</th>
                  <th className="pr-2 font-normal">Contract</th>
                  <th className="pr-2 font-normal">Shape</th>
                  <th className="pr-2 font-normal">Buy</th>
                  <th className="pr-2 font-normal">Stop</th>
                  <th className="pr-2 font-normal">Index to 2×</th>
                  <th className="font-normal">Outcome</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => (
                  <RowLine key={`${r.key}-${r.signalAt}`} r={r} />
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="text-nexus-muted">No {showAll ? 'launches' : '2× signals'} yet today.</div>
        )}
      </div>
    </Panel>
  );
}
