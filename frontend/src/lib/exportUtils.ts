/**
 * Client-side data export and printable tear-sheet utilities.
 * - CSV export with OWASP formula-injection protection (via escapeCsvCell)
 * - SpreadsheetML 2003 XML (.xls) export without extra npm dependencies
 * - Institutional printable PDF tear-sheet via print window
 */

import { escapeCsvCell } from '@/lib/utils';

export interface ExportColumn<T extends Record<string, unknown> = Record<string, unknown>> {
  key: keyof T | string;
  label: string;
  format?: (value: unknown, row: T) => string | number | null | undefined;
}

export interface TearSheetMetric {
  label: string;
  value: string;
  tone?: 'positive' | 'negative' | 'neutral';
}

export interface TearSheetTable {
  headers: string[];
  rows: Array<Array<string | number | null | undefined>>;
  rightAlignColumns?: number[];
}

export interface TearSheetSection {
  heading: string;
  subtitle?: string;
  metrics?: TearSheetMetric[];
  table?: TearSheetTable;
  notes?: string[];
}

export interface TearSheetOptions {
  subtitle?: string;
  asOf?: string;
  footerNote?: string;
}

function ensureExtension(filename: string, ext: string): string {
  const cleaned = filename.trim() || `export${ext}`;
  return cleaned.toLowerCase().endsWith(ext.toLowerCase()) ? cleaned : `${cleaned}${ext}`;
}

function triggerBlobDownload(blob: Blob, filename: string): void {
  if (typeof window === 'undefined' || typeof document === 'undefined') return;
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  anchor.style.display = 'none';
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function resolveColumns<T extends Record<string, unknown>>(
  rows: readonly T[],
  columns?: ExportColumn<T>[]
): ExportColumn<T>[] {
  if (columns && columns.length > 0) return columns;
  if (rows.length === 0) return [];
  const seen = new Set<string>();
  const inferred: ExportColumn<T>[] = [];
  for (const row of rows) {
    for (const key of Object.keys(row)) {
      if (!seen.has(key)) {
        seen.add(key);
        inferred.push({ key, label: key });
      }
    }
  }
  return inferred;
}

function getCellValue<T extends Record<string, unknown>>(
  row: T,
  col: ExportColumn<T>
): unknown {
  const raw = row[col.key as keyof T];
  return col.format ? col.format(raw, row) : raw;
}

/**
 * Export tabular rows to a UTF-8 CSV file with BOM for Excel compatibility
 * and OWASP formula-injection escaping on every cell.
 */
export function exportToCsv<T extends Record<string, unknown>>(
  filename: string,
  rows: readonly T[],
  columns?: ExportColumn<T>[]
): string {
  const resolvedCols = resolveColumns(rows, columns);
  const headerLine = resolvedCols.map((col) => escapeCsvCell(col.label)).join(',');
  const dataLines = rows.map((row) =>
    resolvedCols.map((col) => escapeCsvCell(getCellValue(row, col))).join(',')
  );
  const csv = [headerLine, ...dataLines].join('\r\n');

  const blob = new Blob(['\uFEFF', csv], { type: 'text/csv;charset=utf-8;' });
  triggerBlobDownload(blob, ensureExtension(filename, '.csv'));
  return csv;
}

function escapeXml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&apos;');
}

function sanitizeSheetName(sheetName: string): string {
  const cleaned = sheetName.replace(/[:\\/?*[\]]/g, ' ').trim();
  return (cleaned || 'Sheet1').slice(0, 31);
}

/**
 * Export tabular rows to an Excel-compatible SpreadsheetML 2003 XML (.xls) file
 * without requiring external binary spreadsheet dependencies.
 */
export function exportExcelXml<T extends Record<string, unknown>>(
  filename: string,
  sheetName: string,
  rows: readonly T[],
  columns?: ExportColumn<T>[]
): string {
  const resolvedCols = resolveColumns(rows, columns);
  const safeSheet = escapeXml(sanitizeSheetName(sheetName));

  const headerCells = resolvedCols
    .map(
      (col) =>
        `<Cell ss:StyleID="Header"><Data ss:Type="String">${escapeXml(String(col.label))}</Data></Cell>`
    )
    .join('');

  const bodyRows = rows
    .map((row) => {
      const cells = resolvedCols
        .map((col) => {
          const val = getCellValue(row, col);
          if (typeof val === 'number' && Number.isFinite(val)) {
            return `<Cell ss:StyleID="Num"><Data ss:Type="Number">${val}</Data></Cell>`;
          }
          let text = val === null || val === undefined ? '' : String(val);
          if (/^[=+\-@\r\t]/.test(text)) {
            text = `'${text}`;
          }
          return `<Cell ss:StyleID="Text"><Data ss:Type="String">${escapeXml(text)}</Data></Cell>`;
        })
        .join('');
      return `<Row>${cells}</Row>`;
    })
    .join('\n      ');

  const xml = `<?xml version="1.0" encoding="UTF-8"?>
<?mso-application progid="Excel.Sheet"?>
<Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet"
  xmlns:o="urn:schemas-microsoft-com:office:office"
  xmlns:x="urn:schemas-microsoft-com:office:excel"
  xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet">
  <Styles>
    <Style ss:ID="Default" ss:Name="Normal">
      <Font ss:FontName="Calibri" ss:Size="10" ss:Color="#0F172A"/>
    </Style>
    <Style ss:ID="Header">
      <Font ss:FontName="Calibri" ss:Size="10" ss:Bold="1" ss:Color="#FFFFFF"/>
      <Interior ss:Color="#0F172A" ss:Pattern="Solid"/>
    </Style>
    <Style ss:ID="Num">
      <Font ss:FontName="Consolas" ss:Size="10" ss:Color="#0F172A"/>
      <Alignment ss:Horizontal="Right"/>
    </Style>
    <Style ss:ID="Text">
      <Font ss:FontName="Calibri" ss:Size="10" ss:Color="#0F172A"/>
    </Style>
  </Styles>
  <Worksheet ss:Name="${safeSheet}">
    <Table>
      <Row>${headerCells}</Row>
      ${bodyRows}
    </Table>
  </Worksheet>
</Workbook>`;

  const blob = new Blob([xml], { type: 'application/vnd.ms-excel;charset=utf-8;' });
  triggerBlobDownload(blob, ensureExtension(filename, '.xls'));
  return xml;
}

function escapeHtml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

/**
 * Render an institutional printable PDF tear-sheet in a clean print window.
 */
export function printTearSheet(
  title: string,
  sections: readonly TearSheetSection[],
  options: TearSheetOptions = {}
): void {
  if (typeof window === 'undefined' || typeof document === 'undefined') return;

  const generatedAt = options.asOf || new Date().toLocaleString('en-IN');
  const sectionsHtml = sections
    .map((sec) => {
      const metricsHtml =
        sec.metrics && sec.metrics.length > 0
          ? `<div class="metrics-grid">${sec.metrics
              .map((m) => {
                const toneClass =
                  m.tone === 'positive'
                    ? 'tone-pos'
                    : m.tone === 'negative'
                    ? 'tone-neg'
                    : '';
                return `<div class="metric-box">
                  <div class="metric-label">${escapeHtml(m.label)}</div>
                  <div class="metric-val ${toneClass}">${escapeHtml(m.value)}</div>
                </div>`;
              })
              .join('')}</div>`
          : '';

      const tableHtml = sec.table
        ? `<table>
            <thead>
              <tr>${sec.table.headers
                .map((h, idx) => {
                  const align = sec.table?.rightAlignColumns?.includes(idx) ? ' class="num"' : '';
                  return `<th${align}>${escapeHtml(h)}</th>`;
                })
                .join('')}</tr>
            </thead>
            <tbody>
              ${sec.table.rows
                .map(
                  (r) =>
                    `<tr>${r
                      .map((cell, idx) => {
                        const align = sec.table?.rightAlignColumns?.includes(idx)
                          ? ' class="num"'
                          : '';
                        const text =
                          cell === null || cell === undefined || cell === ''
                            ? 'N/A'
                            : String(cell);
                        return `<td${align}>${escapeHtml(text)}</td>`;
                      })
                      .join('')}</tr>`
                )
                .join('')}
            </tbody>
          </table>`
        : '';

      const notesHtml =
        sec.notes && sec.notes.length > 0
          ? `<ul class="notes">${sec.notes
              .map((n) => `<li>${escapeHtml(n)}</li>`)
              .join('')}</ul>`
          : '';

      return `<section class="sheet-section">
        <div class="section-head">
          <h2>${escapeHtml(sec.heading)}</h2>
          ${sec.subtitle ? `<p class="section-sub">${escapeHtml(sec.subtitle)}</p>` : ''}
        </div>
        ${metricsHtml}
        ${tableHtml}
        ${notesHtml}
      </section>`;
    })
    .join('\n');

  const html = `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <title>${escapeHtml(title)}</title>
  <style>
    @page { size: A4; margin: 14mm; }
    * { box-sizing: border-box; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      color: #0f172a;
      background: #ffffff;
      margin: 0;
      padding: 0;
      font-size: 11px;
      line-height: 1.45;
    }
    .doc-header {
      border-bottom: 2px solid #0f172a;
      padding-bottom: 10px;
      margin-bottom: 16px;
      display: flex;
      justify-content: space-between;
      align-items: flex-end;
      gap: 16px;
    }
    .brand {
      font-size: 9px;
      font-weight: 700;
      letter-spacing: 0.14em;
      text-transform: uppercase;
      color: #475569;
      margin-bottom: 4px;
    }
    h1 {
      font-size: 18px;
      font-weight: 700;
      margin: 0;
      color: #0f172a;
    }
    .subtitle {
      font-size: 11px;
      color: #475569;
      margin: 3px 0 0;
    }
    .meta {
      text-align: right;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 10px;
      color: #475569;
      white-space: nowrap;
    }
    .sheet-section {
      margin-bottom: 18px;
      page-break-inside: avoid;
    }
    .section-head {
      border-bottom: 1px solid #cbd5e1;
      padding-bottom: 4px;
      margin-bottom: 10px;
    }
    h2 {
      font-size: 12px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      margin: 0;
      color: #0f172a;
    }
    .section-sub {
      font-size: 10px;
      color: #64748b;
      margin: 2px 0 0;
    }
    .metrics-grid {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 8px;
      margin-bottom: 10px;
    }
    .metric-box {
      border: 1px solid #e2e8f0;
      border-radius: 4px;
      padding: 8px 10px;
      background: #f8fafc;
    }
    .metric-label {
      font-size: 9px;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: #64748b;
      margin-bottom: 3px;
    }
    .metric-val {
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 13px;
      font-weight: 700;
      color: #0f172a;
    }
    .tone-pos { color: #047857; }
    .tone-neg { color: #be123c; }
    table {
      width: 100%;
      border-collapse: collapse;
      margin-top: 6px;
      font-size: 10px;
    }
    th, td {
      border-bottom: 1px solid #e2e8f0;
      padding: 5px 6px;
      text-align: left;
    }
    th {
      background: #f1f5f9;
      font-weight: 700;
      color: #334155;
      text-transform: uppercase;
      font-size: 9px;
      letter-spacing: 0.04em;
    }
    .num {
      text-align: right;
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-variant-numeric: tabular-nums;
    }
    .notes {
      margin: 8px 0 0;
      padding-left: 16px;
      color: #475569;
      font-size: 10px;
    }
    .doc-footer {
      margin-top: 20px;
      padding-top: 8px;
      border-top: 1px solid #cbd5e1;
      font-size: 9px;
      color: #64748b;
      display: flex;
      justify-content: space-between;
    }
  </style>
</head>
<body>
  <header class="doc-header">
    <div>
      <div class="brand">FinEngine Institutional Tear-Sheet</div>
      <h1>${escapeHtml(title)}</h1>
      ${options.subtitle ? `<p class="subtitle">${escapeHtml(options.subtitle)}</p>` : ''}
    </div>
    <div class="meta">As of: ${escapeHtml(generatedAt)}</div>
  </header>
  <main>${sectionsHtml}</main>
  <footer class="doc-footer">
    <span>${escapeHtml(options.footerNote || 'Generated locally by FinEngine Terminal')}</span>
    <span>Confidential — For Analytical Use Only</span>
  </footer>
</body>
</html>`;

  const printWin = window.open('', '_blank', 'width=960,height=720');
  if (printWin) {
    printWin.document.open();
    printWin.document.write(html);
    printWin.document.close();
    printWin.focus();
    setTimeout(() => {
      printWin.print();
    }, 200);
    return;
  }

  // Fallback when pop-ups are blocked: print via hidden iframe
  const iframe = document.createElement('iframe');
  iframe.style.position = 'fixed';
  iframe.style.right = '0';
  iframe.style.bottom = '0';
  iframe.style.width = '0';
  iframe.style.height = '0';
  iframe.style.border = '0';
  document.body.appendChild(iframe);
  const doc = iframe.contentDocument || iframe.contentWindow?.document;
  if (doc) {
    doc.open();
    doc.write(html);
    doc.close();
    setTimeout(() => {
      iframe.contentWindow?.focus();
      iframe.contentWindow?.print();
      setTimeout(() => {
        document.body.removeChild(iframe);
      }, 1000);
    }, 200);
  }
}
