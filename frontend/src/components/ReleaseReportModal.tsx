import { useEffect, useRef, useState } from 'react';
import type { ReleaseCheckReport, ReleaseCheckSection } from '../types';

interface ReleaseReportModalProps {
  reports: ReleaseCheckReport[];
  onClose: () => void;
}

// Backend timestamps are naive UTC.
function parseUtc(value: string | null): Date | null {
  if (!value) return null;
  return new Date(/[zZ]|[+-]\d\d:\d\d$/.test(value) ? value : `${value}Z`);
}

function formatDateTime(value: string | null): string {
  const d = parseUtc(value);
  return d ? d.toLocaleString(undefined, { weekday: 'short', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '—';
}

function formatDuration(start: string | null, end: string | null): string | null {
  const s = parseUtc(start);
  const e = parseUtc(end);
  if (!s || !e) return null;
  const minutes = Math.round((e.getTime() - s.getTime()) / 60000);
  if (minutes < 1) return 'under a minute';
  if (minutes < 60) return `${minutes} min`;
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}

export function reportTotals(report: ReleaseCheckReport) {
  const sections = [report.upcoming, report.fetch_missing].filter(Boolean) as ReleaseCheckSection[];
  return {
    added: sections.reduce((n, s) => n + s.added.length, 0),
    failed: sections.reduce((n, s) => n + s.failures.length, 0),
  };
}

export const REPORT_STATUS_LABEL: Record<string, string> = {
  running: 'Running',
  completed: 'Completed',
  error: 'Failed',
  cancelled: 'Cancelled',
  interrupted: 'Interrupted by restart',
  scanning: 'Running',
};

function Section({ title, addedLabel, section }: { title: string; addedLabel: string; section: ReleaseCheckSection }) {
  const duration = formatDuration(section.started_at, section.completed_at);
  return (
    <div className="report-section">
      <div className="report-section-header">
        <h3>{title}</h3>
        <span className={`report-status report-status--${section.status}`}>
          {REPORT_STATUS_LABEL[section.status] ?? section.status}
        </span>
      </div>
      <div className="report-numbers">
        <div><strong>{section.added.length}</strong><span>{addedLabel}</span></div>
        <div><strong>{section.artists_checked}/{section.total_artists}</strong><span>artists checked</span></div>
        <div className={section.failures.length ? 'report-numbers--bad' : ''}>
          <strong>{section.failures.length}</strong><span>artists failed</span>
        </div>
      </div>
      {duration && <p className="report-meta">Took {duration}</p>}
      {section.error && <p className="report-error">Error: {section.error}</p>}

      {section.added.length > 0 && (
        <ul className="report-list">
          {section.added.map((a, i) => (
            <li key={i}>
              <span className="report-list-main"><strong>{a.artist}</strong> — {a.title}</span>
              {a.release_date && <span className="report-list-side">{a.release_date}</span>}
            </li>
          ))}
        </ul>
      )}

      {section.failures.length > 0 && (
        <details className="report-failures">
          <summary>Show {section.failures.length} failed artist{section.failures.length > 1 ? 's' : ''}</summary>
          <ul className="report-list">
            {section.failures.map((f, i) => (
              <li key={i}>
                <span className="report-list-main"><strong>{f.artist}</strong></span>
                <span className="report-list-side report-list-error">{f.error}</span>
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

export default function ReleaseReportModal({ reports, onClose }: ReleaseReportModalProps) {
  const [selectedId, setSelectedId] = useState<number | null>(reports[0]?.id ?? null);
  const report = reports.find(r => r.id === selectedId) ?? reports[0];

  const onCloseRef = useRef(onClose);
  useEffect(() => { onCloseRef.current = onClose; }, [onClose]);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onCloseRef.current(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, []);

  return (
    <div className="modal active report-modal">
      <div className="modal-backdrop" onClick={onClose} />
      <div className="modal-content report-modal-content">
        <button className="modal-close" onClick={onClose} title="Close">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
            <path d="M18 6L6 18M6 6l12 12"/>
          </svg>
        </button>

        <div className="report-header">
          <h2>Release check report</h2>
          {reports.length > 1 && (
            <select
              className="sort-select"
              value={report?.id ?? ''}
              onChange={e => setSelectedId(Number(e.target.value))}
            >
              {reports.map(r => (
                <option key={r.id} value={r.id}>
                  {formatDateTime(r.started_at)} · {r.trigger}
                </option>
              ))}
            </select>
          )}
        </div>

        {!report ? (
          <p className="report-meta report-body">No release check has run yet. The first one runs tonight.</p>
        ) : (
          <div className="report-body">
            <p className="report-meta">
              {report.trigger === 'nightly' ? 'Nightly run' : 'Manual run'} started {formatDateTime(report.started_at)}
              {' · '}
              <span className={`report-status report-status--${report.status}`}>
                {REPORT_STATUS_LABEL[report.status] ?? report.status}
              </span>
            </p>
            {report.upcoming && (
              <Section title="Upcoming releases" addedLabel="added to wishlist" section={report.upcoming} />
            )}
            {report.fetch_missing && (
              <Section title="Missing albums" addedLabel="missing albums found" section={report.fetch_missing} />
            )}
            {!report.upcoming && !report.fetch_missing && (
              <p className="report-meta">This run hasn't produced results yet.</p>
            )}
          </div>
        )}
      </div>
    </div>
  );
}
