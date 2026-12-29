/**
 * Zero-dependency CSV export helpers (bundle-split from heavy PDF/Excel/Recharts exporters).
 *
 * Intentionally imports NO third-party libraries (no jspdf, xlsx, recharts, or file-saver)
 * so pages that only need CSV export do not pull heavyweight bundles into the client chunk.
 */

export interface CsvExportableData {
  title: string;
  data: Record<string, unknown>[];
  columns?: string[];
  metadata?: {
    generatedAt: string;
    filters?: Record<string, unknown>;
    summary?: Record<string, unknown>;
  };
}

const PLAIN_NUMERIC_RE = /^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$/;
const FORMULA_TRIGGER_RE =
  /^(?:[=+\-@\t\r\n\uFF1D\uFF0B\uFF0D\uFF20]|\s+[=+\-@\uFF1D\uFF0B\uFF0D\uFF20])/;

/**
 * Escape a single CSV cell with OWASP CSV/Formula Injection protection.
 * Preserves plain finite numeric values (numbers or plain signed decimal/scientific
 * numeric strings) without a leading `'`, while neutralizing formula-trigger strings
 * starting with =, +, -, @ (or full-width ＝, ＋, －, ＠), CR, LF, TAB, or leading
 * whitespace followed by any of those triggers by prefixing `'`, then wraps in
 * RFC-4180 double quotes with doubled interior quotes.
 */
export function escapeCsvCell(value: unknown): string {
  if (value === null || value === undefined) {
    return '""';
  }
  if (typeof value === 'number' && Number.isFinite(value)) {
    return `"${String(value)}"`;
  }
  let s = String(value);
  if (!PLAIN_NUMERIC_RE.test(s) && FORMULA_TRIGGER_RE.test(s)) {
    s = `'${s}`;
  }
  return `"${s.replace(/"/g, '""')}"`;
}

/**
 * Serialize an array of row objects into an RFC-4180 CSV string with
 * formula-injection escaping on every header and data cell.
 */
export function rowsToCsv(
  data: readonly Record<string, unknown>[],
  columns?: readonly string[]
): string {
  if (!data.length) return '';
  const headers = columns && columns.length > 0 ? [...columns] : Object.keys(data[0]);
  return [
    headers.map(escapeCsvCell).join(','),
    ...data.map((row) => headers.map((header) => escapeCsvCell(row[header])).join(',')),
  ].join('\r\n');
}

/**
 * Trigger a browser download for a UTF-8 CSV string using pure DOM APIs.
 */
export function downloadCsv(csvContent: string, filename: string): void {
  if (typeof window === 'undefined' || typeof document === 'undefined') return;
  const normalizedName = filename.toLowerCase().endsWith('.csv') ? filename : `${filename}.csv`;
  const csvBlob = new Blob([csvContent], { type: 'text/csv;charset=utf-8;' });
  const url = URL.createObjectURL(csvBlob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = normalizedName;
  anchor.style.display = 'none';
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

/**
 * Drop-in zero-dependency CSVExporter compatible with legacy `@/lib/export` callers.
 */
export class CSVExporter {
  static exportToCSV(data: readonly Record<string, unknown>[], filename: string): void {
    if (!data.length) return;
    const csvContent = rowsToCsv(data);
    downloadCsv(csvContent, filename);
  }

  static exportMultipleSheets(data: CsvExportableData[], filename: string): void {
    data.forEach((sheetData, index) => {
      const sheetFilename = `${filename}_${index + 1}_${sheetData.title.replace(/\s+/g, '_')}`;
      this.exportToCSV(sheetData.data, sheetFilename);
    });
  }
}
