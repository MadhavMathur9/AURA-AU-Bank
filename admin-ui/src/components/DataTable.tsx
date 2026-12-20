import type { ReactNode } from 'react';
import type { Row } from '../api';

export interface Column {
  key: string;
  label: string;
  render?: (row: Row) => ReactNode;
}

const ISO = /^\d{4}-\d{2}-\d{2}T/;

export function fmt(v: unknown): ReactNode {
  if (v == null || v === '') return '—';
  if (typeof v === 'boolean') return v ? 'Yes' : 'No';
  if (typeof v === 'number') return Number.isInteger(v) ? v : v.toFixed(3);
  if (typeof v === 'string') return ISO.test(v) ? new Date(v).toLocaleString() : v;
  return <code>{JSON.stringify(v)}</code>;
}

export function DataTable({ caption, columns, rows, empty = 'No rows.' }: { caption: string; columns: Column[]; rows: Row[]; empty?: string }) {
  if (!rows.length) return <p className="muted">{empty}</p>;
  return (
    <div className="table-wrap" role="region" aria-label={caption} tabIndex={0}>
      <table>
        <caption>{caption}</caption>
        <thead>
          <tr>
            {columns.map((c) => (
              <th key={c.key} scope="col">
                {c.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={String(r.alert_id ?? r.gap_id ?? r.run_id ?? r.version_id ?? i)}>
              {columns.map((c) => (
                <td key={c.key}>{c.render ? c.render(r) : fmt(r[c.key])}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** Columns from the first row's keys (backend rows may evolve). */
export const autoColumns = (rows: Row[], skip: string[] = []): Column[] =>
  Object.keys(rows[0] ?? {})
    .filter((k) => !skip.includes(k))
    .map((k) => ({ key: k, label: k.replace(/_/g, ' ') }));
