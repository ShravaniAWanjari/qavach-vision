import { useState } from 'react';
import { Link, useSearchParams } from 'react-router';
import { AckDialog, RaiseDialog } from '../components/AlertDialogs';
import { Icon } from '../components/Icon';
import { QavachReportsDrawer } from '../components/QavachReports';
import { AREAS } from '../data/seed';
import type { Alert, AlertState, Camera, Condition, Priority, Rule } from '../data/types';
import { DAY, isOpenAlert, LEVELS, MIN } from '../lib/ops';
import { hm, useNow } from '../lib/time';
import { unavailableSince, useAlerts, useCameras, usePolicies, useRules } from '../state/store';
import './overview.css';
import './sentinel-overview.css';

// Sentinel Overview. Two tabs over the same alerts, cameras and rules the rest of the console uses, so the numbers move as
// the detection service raises new alerts:
//   · Action Centre: what needs doing now. Open, escalated and overdue alerts, the top open alerts by criticality, handled
//     alerts still waiting for their QHSE (Qavach) record, cameras that are down and gaps in coverage.
//   · Insights: the chosen period. Volume, review and false-alarm rates, daily detections, and the rules, cameras and root
//     causes behind the alerts.

type View = 'actions' | 'insights';
type Dialog = { kind: 'review' | 'record'; alert: Alert };

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const dayMonth = (ts: number) => `${new Date(ts).getDate()} ${MONTHS[new Date(ts).getMonth()]}`;
const stamp = (ts: number) => `${dayMonth(ts)}, ${hm(ts)}`;
const handled = (s: AlertState) => s === 'acknowledged' || s === 'resolved' || s === 'false-alarm';
const share = (n: number, of: number) => (of ? `${((100 * n) / of).toFixed(1)}%` : '–');
/** 14 h 20 min, 35 min. */
function span(ms: number) {
  const m = Math.max(0, Math.round(ms / MIN));
  return m >= 60 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${m} min`;
}

/** The root cause (UIN) a QHSE record of this rule is coded with: what the condition says went wrong. None for a condition
 *  with no clear single cause (a person down, someone running); such a record needs one picked before it is created. */
const UIN_OF: Partial<Record<Condition, string>> = {
  enters: 'Unauthorized Entry into Restricted/Hazard Area',
  outside: 'Unauthorized Entry into Restricted/Hazard Area',
  crosses: 'Unauthorized Entry into Restricted/Hazard Area',
  near: 'Unauthorized Entry into Restricted/Hazard Area',
  tailgate: 'Unauthorized Entry into Restricted/Hazard Area',
  'no-ppe': 'Failure to Follow Safe Work Procedure',
  crowd: 'Failure to Follow Safe Work Procedure',
  gathering: 'Failure to Follow Safe Work Procedure',
  phone: 'Failure to Follow Safe Work Procedure',
  abandoned: 'Failure to Follow Safe Work Procedure',
  speeding: 'Failure to Follow Designated Traffic Route',
  wrongway: 'Failure to Follow Designated Traffic Route',
  stopped: 'Failure to Follow Designated Traffic Route',
  collision: 'Improper Equipment Operation',
  nearmiss: 'Improper Equipment Operation',
  spill: 'Damaged Equipment',
  smoke: 'Unknown (99)',
};
const uinOf = (rule: Rule | undefined) => {
  if (!rule) return undefined;
  if (rule.condition === 'dwells') return rule.subject === 'vehicle' ? 'Failure to Follow Designated Traffic Route' : 'Unauthorized Entry into Restricted/Hazard Area';
  return UIN_OF[rule.condition];
};

const PERIODS = [
  { days: 7, label: 'Last 7 Days' },
  { days: 30, label: 'Last 30 Days' },
  { days: 90, label: 'Last 90 Days' },
];

export function Overview() {
  const allCams = useCameras();
  const allAlerts = useAlerts();
  const rules = useRules();
  const policies = usePolicies();
  const clock = useNow(30000);
  const [refreshed, setRefreshed] = useState(0);
  const now = Math.max(clock, refreshed);
  const [params, setParams] = useSearchParams();
  const view: View = params.get('view') === 'insights' ? 'insights' : 'actions';
  const setView = (v: View) => setParams(v === 'insights' ? { view: 'insights' } : {}, { replace: true });
  const [area, setArea] = useState('all');
  const [days, setDays] = useState(30);
  const [dialog, setDialog] = useState<Dialog>();
  const [reports, setReports] = useState(false);

  // Everything is narrowed to the chosen area through the cameras.
  const cams = area === 'all' ? allCams : allCams.filter((c) => c.areaId === area);
  const camById = new Map(allCams.map((c) => [c.id, c]));
  const inArea = new Set(cams.map((c) => c.id));
  const alerts = allAlerts.filter((a) => inArea.has(a.cameraId));
  const ruleById = new Map(rules.map((r) => [r.id, r]));
  const targetOf = (p: Priority) => (policies.find((x) => x.priority === p)?.reviewWithinSec ?? 900) * 1000;

  // ── Action Centre ──
  const open = alerts.filter(isOpenAlert);
  const escalated = open.filter((a) => a.state === 'escalated');
  const overdueBy = (a: Alert) => now - a.at - targetOf(a.priority);
  const overdue = open.filter((a) => overdueBy(a) > 0);
  const fresh = alerts.filter((a) => a.at >= now - DAY);
  // Handled alerts whose rule asks for a QHSE record and that have none yet, highest criticality and newest first.
  const pending = alerts
    .filter((a) => handled(a.state) && a.state !== 'false-alarm' && !a.qavach && (ruleById.get(a.ruleId)?.qavach ?? 'none') !== 'none')
    .sort((a, b) => a.priority.localeCompare(b.priority) || b.at - a.at);
  const noUin = pending.filter((a) => !uinOf(ruleById.get(a.ruleId)));
  const down = cams.filter((c) => c.status !== 'online').sort((a, b) => (a.status === b.status ? unavailableSince(a) - unavailableSince(b) : a.status === 'offline' ? -1 : 1));
  const offline = down.filter((c) => c.status === 'offline').length;
  const degraded = down.length - offline;
  // The top open alerts: highest criticality first, newest first inside a level.
  const watch = [...open].sort((a, b) => a.priority.localeCompare(b.priority) || b.at - a.at).slice(0, 6);
  const statusOf = (a: Alert) => (a.state === 'escalated' ? 'escalated' : overdueBy(a) > 0 ? 'overdue' : 'new');
  const zoned = cams.filter((c) => c.zones.length > 0).length;
  const liveRules = rules.filter((r) => r.mode === 'live');
  const unwatched = cams.filter((c) => !liveRules.some((r) => r.cameraIds.includes(c.id)));
  const testRules = rules.filter((r) => r.mode === 'test' && (area === 'all' || r.cameraIds.some((id) => inArea.has(id))));

  // ── Insights: the period ──
  const start = now - days * DAY;
  const inPeriod = alerts.filter((a) => a.at >= start && a.at <= now);
  const reviewed = inPeriod.filter((a) => handled(a.state));
  const falseAlarms = reviewed.filter((a) => a.state === 'false-alarm');
  const confirmed = reviewed.length - falseAlarms.length;
  const linked = inPeriod.filter((a) => a.qavach);
  const p1 = inPeriod.filter((a) => a.priority === 'P1');
  // One bar per day, oldest first, starting at midnight `days - 1` days ago so the last bar is today.
  const today = new Date(now);
  today.setHours(0, 0, 0, 0);
  const first = today.getTime() - (days - 1) * DAY;
  const daily = Array.from({ length: days }, (_, i) => ({ at: first + i * DAY, n: 0 }));
  for (const a of inPeriod) {
    const i = Math.floor((a.at - first) / DAY);
    if (i >= 0 && i < days) daily[i].n++;
  }
  const weekOf = (from: number) => daily.slice(from, from + 7).reduce((s, d) => s + d.n, 0);
  const firstWeek = weekOf(0);
  const lastWeek = weekOf(Math.max(0, days - 7));
  const weekChange = firstWeek ? Math.round((100 * (lastWeek - firstWeek)) / firstWeek) : null;
  const weekText = weekChange === null ? 'No earlier week to compare' : weekChange === 0 ? 'Weekly volume unchanged' : `Weekly volume ${weekChange < 0 ? 'down' : 'up'} ${Math.abs(weekChange)}%`;
  const byLevel = LEVELS.map((p) => ({ p, n: inPeriod.filter((a) => a.priority === p).length }));
  const top = (keyOf: (a: Alert) => string | undefined, list = inPeriod) => {
    const counts = new Map<string, number>();
    for (const a of list) {
      const k = keyOf(a);
      if (k) counts.set(k, (counts.get(k) ?? 0) + 1);
    }
    return [...counts].sort((x, y) => y[1] - x[1]).slice(0, 6);
  };
  const topRules = top((a) => a.ruleId);
  const topCams = top((a) => a.cameraId);
  const topCauses = top((a) => uinOf(ruleById.get(a.ruleId)), linked);

  const camLine = (c: Camera | undefined, id: string) => (c ? `${c.id} · ${c.name}` : id);

  return (
    <div className="page page--wide so">
      <div className="so-bar">
        <div className="so-tabs" role="tablist" aria-label="Overview">
          <button type="button" role="tab" aria-selected={view === 'actions'} onClick={() => setView('actions')}>
            Action Centre <span className="so-tabs__n">{open.length} Open</span>
          </button>
          <button type="button" role="tab" aria-selected={view === 'insights'} onClick={() => setView('insights')}>
            Insights
          </button>
        </div>
        <span className="spacer" />
        <label className="so-pick">
          <span className="sr-only">Area</span>
          <select value={area} onChange={(e) => setArea(e.target.value)}>
            <option value="all">Area: All Areas</option>
            {AREAS.map((a) => (
              <option key={a.id} value={a.id}>
                Area: {a.name}
              </option>
            ))}
          </select>
        </label>
        {view === 'insights' && (
          <label className="so-pick">
            <span className="sr-only">Period</span>
            <select value={days} onChange={(e) => setDays(Number(e.target.value))}>
              {PERIODS.map((p) => (
                <option key={p.days} value={p.days}>
                  {p.label}
                </option>
              ))}
            </select>
          </label>
        )}
        <span className="so-updated">Updated {hm(now)}</span>
        <button type="button" className="so-refresh" aria-label="Refresh" title="Refresh" onClick={() => setRefreshed(Date.now())}>
          <Icon name="refresh" size={18} />
        </button>
      </div>

      {view === 'actions' ? (
        <>
          <div className="so-kpis so-kpis--6">
            <Kpi label="Open Alerts" n={open.length} to="/alerts?tab=open" foot={LEVELS.map((p) => `${open.filter((a) => a.priority === p).length} ${p}`).join(' · ')} />
            <Kpi label="Escalated Alerts" n={escalated.length} to="/alerts?tab=open" foot="Awaiting manager action" />
            <Kpi label="Overdue for Review" n={overdue.length} to="/alerts?tab=open" foot={overdue.length ? `Longest overdue ${span(Math.max(...overdue.map(overdueBy)))}` : 'Everything is inside its target'} />
            <Kpi label="New Alerts" n={fresh.length} to="/alerts" foot="Last 24 hours" />
            <Kpi label="Pending Qavach Record" n={pending.length} onClick={() => setReports(true)} foot={`${noUin.length} without UIN`} />
            <Kpi label="Cameras Online" n={`${cams.length - down.length} / ${cams.length}`} to="/cameras" foot={`${offline} offline · ${degraded} degraded`} />
          </div>

          <div className="so-row so-row--watch">
            <section className="so-card">
              <div className="so-card__head">
                <h2>
                  Watch Board <span>· Top 6 Open Alerts by Priority</span>
                </h2>
                <Link to="/alerts?tab=open" className="so-link">
                  View All Alerts
                </Link>
              </div>
              {watch.length === 0 && <p className="so-empty">No open alerts.</p>}
              <ul className="so-list">
                {watch.map((a) => {
                  const s = statusOf(a);
                  return (
                    <li key={a.id} className="so-item">
                      <Prio p={a.priority} />
                      <Link to={`/alerts/${a.id}`} className="so-item__text">
                        <strong>{a.title}</strong>
                        <span>{camLine(camById.get(a.cameraId), a.cameraId)}</span>
                      </Link>
                      <span className={`so-status so-status--${s}`}>{s === 'escalated' ? 'Escalated' : s === 'overdue' ? 'Overdue' : 'New'}</span>
                      <span className="so-item__time">{stamp(a.at)}</span>
                      <button type="button" className="so-btn" onClick={() => setDialog({ kind: 'review', alert: a })}>
                        Review
                      </button>
                    </li>
                  );
                })}
              </ul>
            </section>

            <section className="so-card">
              <div className="so-card__head">
                <h2>Pending Qavach Record</h2>
                <button type="button" className="so-link" onClick={() => setReports(true)}>
                  View All ({pending.length})
                </button>
              </div>
              {pending.length === 0 && <p className="so-empty">Every handled alert has its record.</p>}
              <ul className="so-list">
                {pending.slice(0, 6).map((a) => {
                  const rule = ruleById.get(a.ruleId);
                  const uin = uinOf(rule);
                  return (
                    <li key={a.id} className="so-item so-item--record">
                      <Prio p={a.priority} />
                      <Link to={`/alerts/${a.id}`} className="so-item__text">
                        <strong>{a.title}</strong>
                        <span>
                          {rule?.qavach && rule.qavach !== 'none' ? rule.qavach : 'Observation'} · {a.cameraId} · {stamp(a.at)}
                        </span>
                        {uin ? <em className="so-uin">UIN: {uin}</em> : <em className="so-uin so-uin--missing">UIN: Not set – select before creating</em>}
                      </Link>
                      <button type="button" className="so-btn" onClick={() => setDialog({ kind: 'record', alert: a })}>
                        Create Record
                      </button>
                    </li>
                  );
                })}
              </ul>
            </section>
          </div>

          <div className="so-row so-row--health">
            <section className="so-card">
              <div className="so-card__head">
                <h2>Camera Health</h2>
                <Link to="/cameras" className="so-link">
                  Cameras
                </Link>
              </div>
              <p className="so-sub">
                {cams.length - down.length} of {cams.length} cameras online · {degraded} degraded
              </p>
              {down.length === 0 ? (
                <p className="so-empty">Every camera is online.</p>
              ) : (
                <table className="so-table">
                  <thead>
                    <tr>
                      <th>Camera</th>
                      <th>Status</th>
                      <th>Since</th>
                    </tr>
                  </thead>
                  <tbody>
                    {down.slice(0, 5).map((c) => (
                      <tr key={c.id}>
                        <td>
                          <Link to={`/configuration/cameras/${c.id}`}>{camLine(c, c.id)}</Link>
                        </td>
                        <td className={`so-cam--${c.status}`}>{c.status === 'offline' ? 'Offline' : 'Degraded'}</td>
                        <td>{stamp(unavailableSince(c))}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
              {down.length > 5 && (
                <Link to="/cameras" className="so-link so-more">
                  {down.length - 5} more
                </Link>
              )}
            </section>

            <section className="so-card">
              <div className="so-card__head">
                <h2>
                  Coverage Gaps <span>· Current Camera and Rule Setup</span>
                </h2>
              </div>
              <div className="so-gaps">
                <Link to="/cameras?coverage=no-zones" className="so-gap">
                  <b>{cams.length - zoned}</b>
                  <strong>Cameras Without Zones</strong>
                  <span>
                    {zoned} of {cams.length} cameras have zones drawn.
                  </span>
                </Link>
                <Link to="/cameras?coverage=no-rules" className="so-gap">
                  <b>{unwatched.length}</b>
                  <strong>Cameras Without an Active Rule</strong>
                  <span>{unwatched.length ? `${unwatched.length} of ${cams.length} cameras raise no alerts.` : 'Every camera has an enabled rule.'}</span>
                </Link>
                <Link to="/rules?tab=test" className="so-gap">
                  <b>{testRules.length}</b>
                  <strong>Rules in Test Mode</strong>
                  <span>
                    {testRules.length
                      ? `${testRules[0].name} (${testRules[0].id}) · in test since ${dayMonth(testRules[0].updatedAt)}${testRules.length > 1 ? ` · and ${testRules.length - 1} more` : ''}.`
                      : 'Every rule is live.'}
                  </span>
                </Link>
              </div>
            </section>
          </div>
        </>
      ) : (
        <>
          <div className="so-kpis so-kpis--5">
            <Kpi label="Alerts Raised" n={inPeriod.length} to="/alerts" foot={weekText} />
            <Kpi label="Reviewed" n={reviewed.length} to="/alerts" foot={`${share(reviewed.length, inPeriod.length)} of alerts raised`} />
            <Kpi label="False Alarm Rate" n={share(falseAlarms.length, reviewed.length)} to="/alerts" foot={`${falseAlarms.length} of ${reviewed.length} reviewed`} />
            <Kpi label="Linked to Qavach" n={linked.length} onClick={() => setReports(true)} foot={`${share(linked.length, confirmed)} of confirmed alerts · UIN-coded`} />
            <Kpi label="P1 Alerts" n={p1.length} to="/alerts" foot={`${share(p1.length, inPeriod.length)} of alerts raised`} />
          </div>

          <div className="so-row so-row--chart">
            <section className="so-card">
              <div className="so-card__head">
                <h2>Daily Detections</h2>
                <span className="so-note">Alerts per Day · {PERIODS.find((p) => p.days === days)?.label}</span>
              </div>
              <DailyChart days={daily} />
              <p className="so-foot">
                {weekChange === null ? 'Not enough days yet to compare weeks.' : `${weekText} since ${dayMonth(first)} (${firstWeek} → ${lastWeek} alerts per week).`}
              </p>
            </section>

            <section className="so-card">
              <div className="so-card__head">
                <h2>Alerts by Priority</h2>
              </div>
              <div className="so-stack" aria-hidden="true">
                {byLevel.map(({ p, n }) => (n ? <i key={p} className={`so-stack--${p}`} style={{ flexGrow: n }} /> : null))}
              </div>
              <ul className="so-levels">
                {byLevel.map(({ p, n }) => (
                  <li key={p}>
                    <Prio p={p} />
                    <Link to="/alerts" className="so-num">
                      {n}
                    </Link>
                    <span className="spacer" />
                    <span className="so-pct">{share(n, inPeriod.length)}</span>
                  </li>
                ))}
              </ul>
            </section>
          </div>

          <div className="so-row so-row--three">
            <Ranking
              title="Top Rules"
              link={{ to: '/rules', label: 'Rules' }}
              rows={topRules.map(([id, n]) => ({ key: id, label: ruleById.get(id)?.name ?? id, tag: id, n, to: `/configuration/rules/${id}` }))}
            />
            <Ranking
              title="Top Cameras"
              link={{ to: '/cameras', label: 'Cameras' }}
              rows={topCams.map(([id, n]) => ({ key: id, label: camById.get(id)?.name ?? id, tag: id, n, to: `/alerts?camera=${encodeURIComponent(id)}` }))}
            />
            <Ranking title="Top Root Causes (UIN)" link={{ onClick: () => setReports(true), label: 'Qavach RCA' }} rows={topCauses.map(([uin, n]) => ({ key: uin, label: uin, n }))} />
          </div>
        </>
      )}

      {dialog?.kind === 'review' && <AckDialog alert={dialog.alert} via="console" onClose={() => setDialog(undefined)} />}
      {dialog?.kind === 'record' && <RaiseDialog alert={dialog.alert} onClose={() => setDialog(undefined)} />}
      {reports && <QavachReportsDrawer onClose={() => setReports(false)} />}
    </div>
  );
}

function Prio({ p }: { p: Priority }) {
  return <span className={`so-prio so-prio--${p}`}>{p}</span>;
}

/** A KPI card: its label, the number as a link, and one line under it. */
function Kpi({ label, n, foot, to, onClick }: { label: string; n: number | string; foot: string; to?: string; onClick?: () => void }) {
  return (
    <div className="so-kpi">
      <span className="so-kpi__label">{label}</span>
      {to ? (
        <Link to={to} className="so-kpi__n">
          {n}
        </Link>
      ) : (
        <button type="button" className="so-kpi__n" onClick={onClick}>
          {n}
        </button>
      )}
      <span className="so-kpi__foot">{foot}</span>
    </div>
  );
}

/** Alerts per day, each bar with its count on top; a date under every fifth bar and the last. */
function DailyChart({ days }: { days: { at: number; n: number }[] }) {
  const max = Math.max(1, ...days.map((d) => d.n));
  return (
    <div className="so-chart" role="img" aria-label={`Alerts per day: ${days.map((d) => `${dayMonth(d.at)} ${d.n}`).join(', ')}`}>
      <div className="so-chart__bars">
        {days.map((d) => (
          <div key={d.at} className="so-chart__col" title={`${dayMonth(d.at)} · ${d.n} alert${d.n === 1 ? '' : 's'}`}>
            <span className="so-chart__n">{d.n || ''}</span>
            <i style={{ height: `${(d.n / max) * 100}%` }} />
          </div>
        ))}
      </div>
      <div className="so-chart__axis">
        {days.map((d, i) => {
          const show = i === 0 || i === days.length - 1 || (i % 5 === 0 && days.length - 1 - i >= 3);
          const [day, month] = dayMonth(d.at).split(' ');
          return (
            <span key={d.at} className="so-chart__tick">
              {!show ? '' : i === 0 ? `${day} ${month}` : (
                <>
                  {day}
                  <br />
                  {month}
                </>
              )}
            </span>
          );
        })}
      </div>
    </div>
  );
}

type RankRow = { key: string; label: string; tag?: string; n: number; to?: string };
function Ranking({ title, link, rows }: { title: string; link: { to?: string; onClick?: () => void; label: string }; rows: RankRow[] }) {
  const max = Math.max(1, ...rows.map((r) => r.n));
  return (
    <section className="so-card">
      <div className="so-card__head">
        <h2>{title}</h2>
        {link.to ? (
          <Link to={link.to} className="so-link">
            {link.label}
          </Link>
        ) : (
          <button type="button" className="so-link" onClick={link.onClick}>
            {link.label}
          </button>
        )}
      </div>
      {rows.length === 0 && <p className="so-empty">Nothing in this period.</p>}
      <ul className="so-rank">
        {rows.map((r) => (
          <li key={r.key}>
            <span className="so-rank__label">
              <strong>{r.label}</strong>
              {r.tag && <span> {r.tag}</span>}
            </span>
            <span className="so-rank__track">
              <i style={{ width: `${(r.n / max) * 100}%` }} />
            </span>
            {r.to ? (
              <Link to={r.to} className="so-num">
                {r.n}
              </Link>
            ) : (
              <span className="so-num">{r.n}</span>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
