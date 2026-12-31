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
  entryTypes?: string[];
  indexFromOpenPct?: number | null;
  ranFromLowPct?: number | null;
  targets?: Record<string, TargetState>;
  peakAfterSignal?: number | null;
  books?: Record<string, string[]>;
  skipReasons?: string[];
  typeSkips?: Record<string, string[]>;
  premiumPctOfIndex?: number | null;
  indexMove5mPct?: number | null;
  otmPct?: number | null;
}

const SKIP_LABEL: Record<string, string> = {
  index_against_5m: 'index against us (last 5 min)',
  far_otm: 'more than 2% out of the money',
  expensive: 'option costs 0.3%+ of the index (breakout trail and 2× books)',
};

interface TargetState {
  done: boolean;
  reason?: string;
  resultPct?: number;
  pnlSizedInr?: number;
}

interface TargetBook {
  closed: number;
  wins: number;
  hitTarget: number;
  pnlSizedInr: number;
  avgResultPct: number;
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

interface ScoreCell {
  n: number;
  hit20Pct?: number | null;
  hit50Pct?: number | null;
  hit100Pct?: number | null;
  avgMaxGainPct?: number | null;
}

function pct(v?: number | null): string {
  return v === null || v === undefined ? '—' : `${v.toFixed(0)}%`;
}

function PredictScore({ score }: { score?: Record<string, { up: ScoreCell; no: ScoreCell }> }) {
  const sides = Object.keys(score ?? {});
  if (!score || !sides.length) return null;
  return (
    <div className="space-y-1">
      <div className="text-[10px] uppercase text-nexus-muted" title="Each predict-book call is followed from its check price until 15:15">
        Prediction score today — did the option move after the call?
      </div>
      <table className="w-full text-[11px] font-mono">
        <thead>
          <tr className="text-nexus-muted">
            <th className="text-left font-normal">Call</th>
            <th className="text-right font-normal">n</th>
            <th className="text-right font-normal">+20%</th>
            <th className="text-right font-normal">+50%</th>
            <th className="text-right font-normal">2×</th>
            <th className="text-right font-normal">avg best</th>
          </tr>
        </thead>
        <tbody>
          {sides.flatMap((side) =>
            (['up', 'no'] as const).map((call) => {
              const c = score[side][call];
              return (
                <tr key={`${side}-${call}`}>
                  <td className={call === 'up' ? 'text-nexus-green' : 'text-nexus-muted'}>
                    {side} {call === 'up' ? 'UP' : 'NO'}
                  </td>
                  <td className="text-right">{c.n}</td>
                  <td className="text-right">{pct(c.hit20Pct)}</td>
                  <td className="text-right">{pct(c.hit50Pct)}</td>
                  <td className="text-right">{pct(c.hit100Pct)}</td>
                  <td className="text-right">{pct(c.avgMaxGainPct)}</td>
                </tr>
              );
            }),
          )}
        </tbody>
      </table>
    </div>
  );
}

interface TwoXView {
  date: string | null;
  rule?: Record<string, string | number>;
  twoXRows: TwoXRow[];
  bookRows?: TwoXRow[];
  breakoutRows?: TwoXRow[];
  withDayRows?: TwoXRow[];
  openRows?: TwoXRow[];
  recentRows: TwoXRow[];
  status: {
    strikesWatched: number;
    signals: number;
    byShape: Record<string, number>;
    byEntryType?: Record<string, number>;
    open: unknown[];
    account?: { maxTradesDay: number; buysToday: number };
    summary: {
      signals: number;
      twoXSignals: number;
      lateFills: number;
      twoX: {
        oneAtATime: BookStats;
        oneAtATimeCall: BookStats;
        oneAtATimePut: BookStats;
        everySignal: BookStats;
        followed?: number;
        reached2xAfterSignal?: number;
      };
      books?: Record<string, Record<string, BookStats | TargetBook>>;
      account?: Record<string, BookStats | TargetBook>;
      predictScore?: Record<string, { up: ScoreCell; no: ScoreCell }>;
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
  open: 'Open setup',
  turn: 'Index turn',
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

const ENTRY_LABEL: Record<string, string> = {
  account: 'ALL PAPER TRADES TODAY (CE + PE predict and index-turn books together)',
  breakout: 'Breakout',
  with_day: 'With day',
  gap_fade: 'Gap fade 09:15',
  range_break: 'Open range break',
  early: 'Early 09:30–10:00',
  best: 'Best pick (one at a time)',
  best_paused: 'Best pick, side paused on live (paper)',
  predict_ce: 'Predict CE: 2X now; else option led the index, +8% in 60s and index joined',
  predict_pe: 'Predict PE: 2X now; else near the money, put +8% within 10 min while the index is not yet sliding',
  turn_ce: 'Index turn CE: index up 0.2% from its last-hour low, buy at once',
  turn_pe: 'Index turn PE: index down 0.2% from its last-hour high, buy at once',
};

function targetCell(t?: TargetState): { text: string; cls: string } {
  if (!t) return { text: '—', cls: 'text-nexus-muted' };
  if (!t.done) return { text: 'open', cls: 'text-nexus-accent' };
  const res = t.resultPct ?? 0;
  const why = t.reason === 'target' ? 'hit' : t.reason === 'stop' ? 'stop' : 'flat';
  return { text: `${res > 0 ? '+' : ''}${res.toFixed(0)}% ${why}`, cls: tone(res) };
}

const BASE_PLANS: [string, string][] = [
  ['trail', 'Trail exit'],
  ['50', 'Sell at +50%'],
  ['100', 'Sell at 2×'],
];

/** Fixed plans plus the ones the server reports: h<N> = half at +N %, rest at 2×; p<N> = hold, then
 *  sell all N % under the highest price once doubled; s<N> = stop climbs from 2× in steps of N %. */
function plansFor(books: Record<string, Record<string, BookStats | TargetBook>>): [string, string][] {
  const extra = new Set<string>();
  Object.values(books).forEach((b) => Object.keys(b ?? {}).forEach((k) => /^[hps]\d+$/.test(k) && extra.add(k)));
  const label = (k: string) =>
    k[0] === 'h'
      ? `Half at +${k.slice(1)}%, rest 2×`
      : k[0] === 's'
        ? `Steps: 2×, then every +${k.slice(1)}%`
        : `Hold to 2×, then ${k.slice(1)}% below high`;
  return [...BASE_PLANS, ...[...extra].sort().map((k): [string, string] => [k, label(k)])];
}

function BookGrid({ books }: { books?: Record<string, Record<string, BookStats | TargetBook>> }) {
  if (!books) return null;
  const PLANS = plansFor(books);
  return (
    <table className="w-full text-[11px] font-mono">
      <thead>
        <tr className="text-left text-[10px] uppercase text-nexus-muted">
          <th className="pr-2 font-normal">Paper book</th>
          {PLANS.map(([k, label]) => (
            <th key={k} className="pr-2 font-normal">
              {label}
            </th>
          ))}
        </tr>
      </thead>
      <tbody>
        {Object.entries(ENTRY_LABEL).map(([et, label]) => (
          <tr key={et} className="border-t border-nexus-border/60">
            <td className="py-1 pr-2 text-nexus-muted">{label}</td>
            {PLANS.map(([k]) => {
              const b = books[et]?.[k];
              return (
                <td key={k} className="py-1 pr-2 text-gray-300">
                  {b ? (
                    <>
                      {b.closed} done · {b.wins} won{' '}
                      <span className={`font-bold ${tone(b.pnlSizedInr)}`}>{inr(b.pnlSizedInr)}</span>
                    </>
                  ) : (
                    '—'
                  )}
                </td>
              );
            })}
          </tr>
        ))}
      </tbody>
    </table>
  );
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
  const t50 = targetCell(r.targets?.['50']);
  const t100 = targetCell(r.targets?.['100']);
  return (
    <tr className="border-t border-nexus-border/60">
      <td className="py-1 pr-2 font-mono text-gray-400">{hhmm(r.signalAt)}</td>
      <td className={`py-1 pr-2 font-mono ${r.side === 'CALL' ? 'text-nexus-green' : 'text-nexus-red'}`}>
        {r.symbol} {r.strike} {r.side === 'CALL' ? 'CE' : 'PE'}
      </td>
      <td className="py-1 pr-2 text-gray-300">
        {(r.entryTypes ?? []).map((et) => (
          <span key={et} className="mr-1 rounded border border-nexus-accent/60 px-1 text-[10px] text-nexus-accent">
            {ENTRY_LABEL[et] ?? et}
          </span>
        ))}
        <span className="text-nexus-muted">{SHAPE_LABEL[r.shape] ?? r.shape}</span>
        {r.books && Object.keys(r.books).length ? (
          <span
            className="ml-1 rounded bg-nexus-yellow/20 px-1 text-[10px] text-nexus-yellow"
            title={Object.entries(r.books)
              .map(([et, plans]) => `${ENTRY_LABEL[et] ?? et}: ${plans.join(', ')}`)
              .join(' · ')}
          >
            paper trade
          </span>
        ) : null}
        {(() => {
          const reasons = [...(r.skipReasons ?? [])];
          Object.values(r.typeSkips ?? {}).forEach((xs) =>
            xs.forEach((x) => {
              if (!reasons.includes(x)) reasons.push(x);
            }),
          );
          return reasons.length ? (
            <span
              className="ml-1 rounded bg-nexus-red/20 px-1 text-[10px] text-nexus-red"
              title={`Paper books skipped it: ${reasons.map((x) => SKIP_LABEL[x] ?? x).join(', ')}`}
            >
              skipped
            </span>
          ) : null;
        })()}
      </td>
      <td className="py-1 pr-2 font-mono text-gray-300">
        {r.fillPremium.toFixed(1)}
        {r.late ? <span className="ml-1 text-nexus-yellow" title="Price was more than 5% past the trigger">late</span> : null}
      </td>
      <td className="py-1 pr-2 font-mono text-gray-400">
        {r.ranFromLowPct != null ? `+${Math.round(r.ranFromLowPct)}%` : '—'}
      </td>
      <td className="py-1 pr-2 font-mono text-gray-400">{r.stopPremium.toFixed(1)}</td>
      <td className="py-1 pr-2 font-mono text-gray-400">{r.indexPtsTo2x != null ? `${Math.round(r.indexPtsTo2x)} pts` : '—'}</td>
      <td className={`py-1 pr-2 font-mono ${o.cls}`}>{o.text}</td>
      <td className={`py-1 pr-2 font-mono ${t50.cls}`}>{t50.text}</td>
      <td className={`py-1 font-mono ${t100.cls}`}>{t100.text}</td>
    </tr>
  );
}

export function TwoXSignalPanel({ pollMs = 15000 }: { pollMs?: number }) {
  const [data, setData] = useState<TwoXView | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [view, setView] = useState<'book' | 'breakout' | 'with_day' | 'open' | 'all'>('book');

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
  const rows =
    view === 'book'
      ? data?.bookRows ?? []
      : view === 'breakout'
        ? data?.breakoutRows ?? []
        : view === 'with_day'
          ? data?.withDayRows ?? []
          : view === 'open'
            ? data?.openRows ?? []
            : data?.recentRows ?? [];
  const VIEWS: [typeof view, string][] = [
    ['book', 'Paper trades'],
    ['breakout', 'Breakout'],
    ['with_day', 'With day'],
    ['open', 'Open 09:15–10:00'],
    ['all', 'All launches'],
  ];
  const emptyText: Record<typeof view, string> = {
    book: 'No paper trades yet today.',
    breakout: 'No breakout 2× signals yet today.',
    with_day: 'No with-day 2× signals yet today.',
    open: 'No open-window setups yet today (gap fade 09:15:30, range break 09:20–10:00).',
    all: 'No launches yet today.',
  };

  return (
    <Panel title="2× Signal — premium launch tracker" badge="NO ORDERS" badgeColor="bg-nexus-yellow">
      <div className="space-y-3 text-xs">
        <p className="text-nexus-muted leading-relaxed">
          Fires when a premium the budget can buy jumps 15% off its 15-min low (10:00–15:00). A{' '}
          <b className="text-white">2×</b> entry is either a <b className="text-white">breakout</b> through the
          premium&apos;s own day high, or a launch <b className="text-white">with the day</b> (index already 0.8%+
          our way since the open). Joining a move already running is fine; a buy more than 5% past the trigger is
          marked late (late fills lost). Each entry type has its own paper books — trail exit, sell at +50%, sell at
          2× — each one trade at a time with the same 25% stop, and each stops for the day at the daily loss stop.
          Each paper trade is sized like live: as many lots as 85% of the day&apos;s capital buys. The books skip a
          signal when the index moved against it in the last 5 minutes, or the strike is more than 2% out of the
          money; the breakout trail and 2× books also skip an option costing 0.3% of the index or more (it needs a
          bigger index move than a normal day gives to double) (marked <span className="text-nexus-red">skipped</span>;
          still followed to 15:15). Open window, own
          books: <b className="text-white">gap fade</b> at 09:15:30 (index opened 0.2%+ away from yesterday&apos;s close:
          ATM option against the gap) and <b className="text-white">open range break</b> 09:20–10:00 (first move past the
          09:15–09:20 high/low: 1 strike OTM that way). <b className="text-white">Best pick</b>: one trade at a time
          across NIFTY and SENSEX — a 10:00+ on-time 2× signal with no skip, on a side the bot may trade, priced
          inside its band (NIFTY ₹30–80, SENSEX ₹100–300); when several fire together, the one nearest the money. A
          strike whose price was frozen or missing for a minute cannot launch on its first new price.{' '}
          <b className="text-white">Few trades</b> (since Jan 1): at most 2 paper buys a day, one at a time, calls and
          puts together. Only the predict and index-turn books buy; the others only record. Index turns and puts are
          bought only when the index is in the last 20% of its range since 09:20 — near the day&apos;s high for a call,
          near the day&apos;s low for a put.
        </p>
        {err ? <div className="text-nexus-red">Could not load: {err}</div> : null}
        {!st ? (
          <div className="text-nexus-muted">Waiting for today&apos;s tape (starts 10:00 IST after 15 min of prices).</div>
        ) : (
          <>
            <div className="grid grid-cols-4 gap-2">
              <div className="rounded-md border border-nexus-border bg-black/20 p-2">
                <div className="text-[10px] uppercase text-nexus-muted">Launches</div>
                <div className="text-lg font-mono font-bold text-white">{st.signals}</div>
              </div>
              <div className="rounded-md border border-nexus-border bg-black/20 p-2">
                <div className="text-[10px] uppercase text-nexus-muted">Breakout 2×</div>
                <div className="text-lg font-mono font-bold text-nexus-accent">{st.byEntryType?.breakout ?? 0}</div>
              </div>
              <div className="rounded-md border border-nexus-border bg-black/20 p-2">
                <div className="text-[10px] uppercase text-nexus-muted" title="Counted on every strike, so one index move can show many">
                  With day 2× (all strikes)
                </div>
                <div className="text-lg font-mono font-bold text-nexus-accent">{st.byEntryType?.with_day ?? 0}</div>
              </div>
              <div className="rounded-md border border-nexus-border bg-black/20 p-2">
                <div className="text-[10px] uppercase text-nexus-muted">Late fills</div>
                <div className="text-lg font-mono font-bold text-nexus-yellow">{sum?.lateFills ?? 0}</div>
              </div>
            </div>
            <div className="space-y-1">
              {st.account?.maxTradesDay ? (
                <div className="text-[11px] font-mono text-white">
                  Paper buys today: {st.account.buysToday} of {st.account.maxTradesDay} · one at a time
                </div>
              ) : null}
              <BookGrid books={sum?.books ? { ...(sum.account ? { account: sum.account } : {}), ...sum.books } : undefined} />
              <PredictScore score={sum?.predictScore} />
              <BookLine label="Breakout · trail exit · CALL" b={sum?.twoX.oneAtATimeCall} />
              <BookLine label="Breakout · trail exit · PUT" b={sum?.twoX.oneAtATimePut} />
              {sum?.twoX.followed ? (
                <div className="text-[11px] font-mono text-nexus-muted">
                  2× entries followed to 15:15: {sum.twoX.followed} · went on to double: {sum.twoX.reached2xAfterSignal ?? 0}
                </div>
              ) : null}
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
          {VIEWS.map(([k, label]) => (
            <button
              key={k}
              type="button"
              onClick={() => setView(k)}
              className={`rounded px-2 py-0.5 text-[10px] border ${view === k ? 'border-nexus-accent text-nexus-accent' : 'border-nexus-border text-nexus-muted'}`}
            >
              {label}
            </button>
          ))}
        </div>
        {rows.length ? (
          <div className="overflow-x-auto">
            <table className="w-full text-[11px]">
              <thead>
                <tr className="text-left text-[10px] uppercase text-nexus-muted">
                  <th className="pr-2 font-normal">Time</th>
                  <th className="pr-2 font-normal">Contract</th>
                  <th className="pr-2 font-normal">Type / shape</th>
                  <th className="pr-2 font-normal">Buy</th>
                  <th className="pr-2 font-normal" title="How far the premium was already up from its day low">Ran</th>
                  <th className="pr-2 font-normal">Stop</th>
                  <th className="pr-2 font-normal">Index to 2×</th>
                  <th className="pr-2 font-normal">Trail exit</th>
                  <th className="pr-2 font-normal">+50%</th>
                  <th className="font-normal">2×</th>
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
          <div className="text-nexus-muted">{emptyText[view]}</div>
        )}
      </div>
    </Panel>
  );
}
