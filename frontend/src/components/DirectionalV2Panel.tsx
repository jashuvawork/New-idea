import { useCallback, useEffect, useState } from 'react';
import { Panel } from './Panel';

interface DirectionView {
  state: string;
  since: number;
  d: Record<string, number | null>;
}

interface Book {
  dayPnl: number;
  trades: number;
  wins: number;
}

interface OpenTrade {
  key: string;
  side: string;
  setup: string;
  fill: number;
  lots: number;
  halfDone: boolean;
}

interface ClosedTrade {
  ts: string;
  key: string;
  side: string;
  setup: string;
  fill: number;
  lots: number;
  exits: { reason: string; price: number }[];
  pnlInr: number;
  resultPct: number;
  mfePct: number;
  holdMin: number;
}

interface SignalLine {
  ts: string;
  key: string;
  side: string;
  setup: string;
  signalPrice: number;
  baseQuality: number;
  confidence: number;
  directionState: string;
  arbiter: string;
}

interface DirectionalStatus {
  enabled: boolean;
  running: boolean;
  shadowOnly: boolean;
  direction?: Record<string, DirectionView>;
  open?: Record<string, OpenTrade>;
  books?: Record<string, Book>;
  counts?: Record<string, number>;
  closed?: ClosedTrade[];
  recentSignals?: SignalLine[];
}

const STATE_LABEL: Record<string, [string, string]> = {
  strong_bullish: ['Strong up', 'text-nexus-green'],
  developing_bullish: ['Turning up', 'text-nexus-green'],
  bullish_exhaustion: ['Up move tiring', 'text-nexus-yellow'],
  neutral: ['No clear direction', 'text-nexus-muted'],
  bearish_exhaustion: ['Down move tiring', 'text-nexus-yellow'],
  developing_bearish: ['Turning down', 'text-nexus-red'],
  strong_bearish: ['Strong down', 'text-nexus-red'],
};

const SETUP_LABEL: Record<string, string> = {
  breakout: 'Base breakout',
  continuation: 'Next leg',
  reversal: 'Reversal',
  failed_breakout: 'Other side failed',
};

const EXIT_LABEL: Record<string, string> = {
  stop: 'stop',
  half_target: 'half +75%',
  runner_target: 'rest 2×',
  runner_stop_at_entry: 'rest at entry',
  flat_15_15: '15:15',
};

const inr = (v: number) => `${v >= 0 ? '+' : '−'}₹${Math.abs(Math.round(v)).toLocaleString('en-IN')}`;
const tone = (v: number) => (v > 0 ? 'text-nexus-green' : v < 0 ? 'text-nexus-red' : 'text-gray-300');
const hm = (iso: string) => iso.slice(11, 19);
const contract = (key: string) => {
  const [sym, side, strike] = key.split(':');
  return `${sym} ${strike} ${side === 'CALL' ? 'CE' : 'PE'}`;
};
const sigma = (v: number | null | undefined) => (v == null ? '—' : `${v >= 0 ? '+' : ''}${v.toFixed(1)}`);

export function DirectionalV2Panel({ pollMs = 15000 }: { pollMs?: number }) {
  const [data, setData] = useState<DirectionalStatus | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      const res = await fetch('/api/ai/directional-v2');
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setData((await res.json()) as DirectionalStatus);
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

  const rejects = Object.entries(data?.counts ?? {})
    .filter(([k]) => k.startsWith('rejected:') || k.startsWith('entry_rejected:'))
    .sort((a, b) => b[1] - a[1])
    .slice(0, 6);

  return (
    <Panel title="Directional V2 — separate CE and PE detectors" badge="PAPER ONLY" badgeColor="bg-nexus-yellow">
      <div className="space-y-3 text-xs">
        <p className="text-nexus-muted leading-relaxed">
          Reads each index&apos;s direction every 10 s from the index itself plus call and put premiums around the
          money (last 1, 3 and 15 minutes, measured against that index&apos;s own normal movement). A{' '}
          <b className="text-white">CE detector</b> and a <b className="text-white">PE detector</b> run separately: each
          looks for a premium breaking up out of a tight base (base size adapts to the strike), and only takes it when
          the index agrees (or, for a reversal, is turning its way). Paper buy on the next price after the signal, one
          trade at a time per side, sized like live; 25% stop, half sold at +75%, the rest at 2× (its stop moves to the
          buy price), all out at 15:15. Never sends orders.
        </p>
        {err ? <div className="text-nexus-red">Could not load: {err}</div> : null}
        {!data?.running ? (
          <div className="text-nexus-muted">{data ? 'Waiting for the first market data of the day.' : 'Loading…'}</div>
        ) : (
          <>
            <div className="grid grid-cols-2 gap-2">
              {Object.entries(data.direction ?? {}).map(([sym, d]) => {
                const [label, cls] = STATE_LABEL[d.state] ?? [d.state, 'text-gray-300'];
                return (
                  <div key={sym} className="rounded-md border border-nexus-border bg-black/20 p-2">
                    <div className="text-[10px] uppercase text-nexus-muted">{sym} direction</div>
                    <div className={`text-sm font-bold ${cls}`}>{label}</div>
                    <div className="text-[10px] font-mono text-nexus-muted" title="Direction pressure in sigma units (+ = up)">
                      1 min {sigma(d.d['60'])} · 3 min {sigma(d.d['180'])} · 15 min {sigma(d.d['900'])}
                    </div>
                  </div>
                );
              })}
            </div>
            <div className="grid grid-cols-2 gap-2">
              {(['CALL', 'PUT'] as const).map((side) => {
                const b = data.books?.[side];
                const o = data.open?.[side];
                return (
                  <div key={side} className="rounded-md border border-nexus-border bg-black/20 p-2 font-mono text-[11px]">
                    <div className="text-[10px] uppercase text-nexus-muted">{side === 'CALL' ? 'CE' : 'PE'} paper book</div>
                    <div className="text-gray-300">
                      {b?.trades ?? 0} trades · {b?.wins ?? 0} won ·{' '}
                      <span className={`font-bold ${tone(b?.dayPnl ?? 0)}`}>{inr(b?.dayPnl ?? 0)}</span>
                    </div>
                    {o ? (
                      <div className="text-nexus-accent">
                        Open: {contract(o.key)} @ {o.fill.toFixed(2)} × {o.lots} lots{o.halfDone ? ' (half sold)' : ''}
                      </div>
                    ) : (
                      <div className="text-nexus-muted">No open trade</div>
                    )}
                  </div>
                );
              })}
            </div>
            {data.closed?.length ? (
              <div className="overflow-x-auto">
                <div className="text-[10px] uppercase text-nexus-muted">Today&apos;s paper trades</div>
                <table className="w-full text-[11px] font-mono">
                  <thead>
                    <tr className="text-left text-[10px] uppercase text-nexus-muted">
                      <th className="pr-2 font-normal">Closed</th>
                      <th className="pr-2 font-normal">Contract</th>
                      <th className="pr-2 font-normal">Setup</th>
                      <th className="pr-2 font-normal">Buy</th>
                      <th className="pr-2 font-normal">Exits</th>
                      <th className="pr-2 font-normal">Best</th>
                      <th className="font-normal">P&amp;L</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.closed.map((c) => (
                      <tr key={`${c.key}-${c.ts}`} className="border-t border-nexus-border/60">
                        <td className="py-1 pr-2 text-gray-400">{hm(c.ts)}</td>
                        <td className="py-1 pr-2 text-gray-300">{contract(c.key)}</td>
                        <td className="py-1 pr-2 text-gray-400">{SETUP_LABEL[c.setup] ?? c.setup}</td>
                        <td className="py-1 pr-2 text-gray-300">
                          {c.fill.toFixed(2)} × {c.lots}
                        </td>
                        <td className="py-1 pr-2 text-gray-400">
                          {c.exits.map((x) => `${EXIT_LABEL[x.reason] ?? x.reason} ${x.price.toFixed(1)}`).join(', ')}
                        </td>
                        <td className="py-1 pr-2 text-gray-400">+{c.mfePct.toFixed(0)}%</td>
                        <td className={`py-1 font-bold ${tone(c.pnlInr)}`}>{inr(c.pnlInr)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="text-nexus-muted">No paper trades yet today.</div>
            )}
            {data.recentSignals?.length ? (
              <div className="overflow-x-auto">
                <div className="text-[10px] uppercase text-nexus-muted">Latest signals</div>
                <table className="w-full text-[11px] font-mono">
                  <thead>
                    <tr className="text-left text-[10px] uppercase text-nexus-muted">
                      <th className="pr-2 font-normal">Time</th>
                      <th className="pr-2 font-normal">Contract</th>
                      <th className="pr-2 font-normal">Setup</th>
                      <th className="pr-2 font-normal">Price</th>
                      <th className="pr-2 font-normal" title="Base quality 0-100">Base</th>
                      <th className="pr-2 font-normal" title="Combined score 0-100">Score</th>
                      <th className="pr-2 font-normal">Index</th>
                      <th className="font-normal">Picked</th>
                    </tr>
                  </thead>
                  <tbody>
                    {[...data.recentSignals].reverse().map((s) => (
                      <tr key={`${s.key}-${s.ts}`} className="border-t border-nexus-border/60">
                        <td className="py-1 pr-2 text-gray-400">{hm(s.ts)}</td>
                        <td className="py-1 pr-2 text-gray-300">{contract(s.key)}</td>
                        <td className="py-1 pr-2 text-gray-400">{SETUP_LABEL[s.setup] ?? s.setup}</td>
                        <td className="py-1 pr-2 text-gray-300">{s.signalPrice.toFixed(2)}</td>
                        <td className="py-1 pr-2 text-gray-400">{s.baseQuality.toFixed(0)}</td>
                        <td className="py-1 pr-2 text-gray-400">{s.confidence.toFixed(0)}</td>
                        <td className={`py-1 pr-2 ${(STATE_LABEL[s.directionState] ?? ['', 'text-gray-400'])[1]}`}>
                          {(STATE_LABEL[s.directionState] ?? [s.directionState])[0]}
                        </td>
                        <td className="py-1 text-gray-400">{s.arbiter === 'not_chosen' ? 'no' : 'yes'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : null}
            {rejects.length ? (
              <div className="flex flex-wrap gap-1">
                {rejects.map(([k, v]) => (
                  <span key={k} className="rounded border border-nexus-border px-1.5 py-0.5 text-[10px] text-gray-300">
                    {k.replace('entry_rejected:', 'not bought: ').replace('rejected:', 'skipped: ').replace(/_/g, ' ')}: {v}
                  </span>
                ))}
              </div>
            ) : null}
          </>
        )}
      </div>
    </Panel>
  );
}
