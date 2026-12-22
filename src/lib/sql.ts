/** The tables a query names, ignoring anything in quotes or comments. */
export function tablesIn(sql: string, names: string[]): string[] {
  const code = sql.replace(/--.*$/gm, ' ').replace(/\/\*[\s\S]*?\*\//g, ' ').replace(/'(?:[^']|'')*'/g, ' ');
  return names.filter((n) => new RegExp(`\\b${n}\\b`, 'i').test(code));
}

export function size(bytes: number): string {
  if (bytes < 1e6) return `${Math.round(bytes / 1e3)} KB`;
  return `${(bytes / 1e6).toFixed(bytes < 1e7 ? 1 : 0)} MB`;
}
