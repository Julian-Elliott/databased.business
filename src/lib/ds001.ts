// What scripts/check_ds001.py found on the last release. The datasheet prints it; nothing here is typed by hand.
import report from '../../public/data/ds001/report.json';
import { size, tablesIn } from './sql';

export interface Claim { id: string; title: string; status: 'holds' | 'fails'; text: string; note: string; sql: string; rows: Record<string, string | number>[] }
export interface Check { id: string; label: string; status: 'pass' | 'known' | 'fail'; text: string; sql?: string }
export interface Table { rows: number; bytes: number; files: { path: string; bytes: number }[] }
export interface Gap { from: string; to: string; half_hours: number; asked: string }

export const DATA = '/data/ds001/';
export const run = report.run;
export const dataTo = report.data_to;
export const daily = report.daily as { d: string; v: number }[];
export const claims = report.claims as Claim[];
export const checks = report.checks as Check[];
export const tables = report.tables as Record<string, Table>;
export const gaps = report.gaps as Record<string, Gap[]>;

/** How much a query downloads, so nobody loads 25 MB on a phone by surprise. */
export const cost = (sql: string) => size(tablesIn(sql, Object.keys(tables)).reduce((n, t) => n + tables[t].bytes, 0));

const format = (options: Intl.DateTimeFormatOptions) => (iso: string) =>
  new Date(iso.length === 10 ? `${iso}T00:00Z` : iso).toLocaleString('en-GB', { timeZone: 'UTC', ...options });
export const day = format({ day: 'numeric', month: 'short', year: 'numeric' });
export const moment = (iso: string) => `${day(iso)}, ${format({ hour: '2-digit', minute: '2-digit' })(iso)} UTC`;
