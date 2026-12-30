import { beforeEach, describe, expect, it, vi } from 'vitest';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const saveAsMock = vi.fn();

vi.mock('file-saver', () => ({
    saveAs: (...args: unknown[]) => saveAsMock(...args),
}));

import { ExcelExporter, ExportService, type ExportableData } from '../lib/export';

const XLSX_MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';

async function readBlobBytes(blob: Blob): Promise<Uint8Array> {
    if (typeof blob.arrayBuffer === 'function') {
        return new Uint8Array(await blob.arrayBuffer());
    }
    return new Promise((resolveBytes, rejectBytes) => {
        const reader = new FileReader();
        reader.onload = () => resolveBytes(new Uint8Array(reader.result as ArrayBuffer));
        reader.onerror = () => rejectBytes(reader.error);
        reader.readAsArrayBuffer(blob);
    });
}

describe('ExcelExporter (exceljs migration)', () => {
    beforeEach(() => {
        saveAsMock.mockReset();
    });

    it('exports multi-sheet workbooks with metadata as a valid OOXML PKZIP blob', async () => {
        const sheets: ExportableData[] = [
            {
                title: 'Portfolio Holdings Report With Long Title',
                columns: ['ticker', 'quantity', 'value'],
                data: [
                    { ticker: 'INFY', quantity: 10, value: 15000 },
                    { ticker: 'TCS', quantity: 5, value: 19500 },
                ],
                metadata: {
                    generatedAt: '2026-12-30T00:00:00.000Z',
                    filters: { sector: 'IT' },
                    summary: { totalValue: 34500 },
                },
            },
        ];

        await ExcelExporter.exportToExcel(sheets, 'portfolio_report');

        expect(saveAsMock).toHaveBeenCalledTimes(1);
        const [blob, filename] = saveAsMock.mock.calls[0] as [Blob, string];
        expect(filename).toBe('portfolio_report.xlsx');
        expect(blob).toBeInstanceOf(Blob);
        expect(blob.type).toBe(XLSX_MIME);

        const bytes = await readBlobBytes(blob);
        expect(bytes.byteLength).toBeGreaterThan(100);
        // OOXML (.xlsx) files are PKZIP archives starting with 'PK' (0x50 0x4B)
        expect(bytes[0]).toBe(0x50);
        expect(bytes[1]).toBe(0x4b);
    });

    it('exports a single sheet as a valid OOXML PKZIP blob', async () => {
        const rows = [
            { symbol: 'RELIANCE', weight: 0.25 },
            { symbol: 'HDFCBANK', weight: 0.18 },
        ];

        await ExcelExporter.exportSingleSheet(rows, 'weights', 'Weights');

        expect(saveAsMock).toHaveBeenCalledTimes(1);
        const [blob, filename] = saveAsMock.mock.calls[0] as [Blob, string];
        expect(filename).toBe('weights.xlsx');
        expect(blob).toBeInstanceOf(Blob);
        expect(blob.type).toBe(XLSX_MIME);

        const bytes = await readBlobBytes(blob);
        expect(bytes.byteLength).toBeGreaterThan(100);
        expect(bytes[0]).toBe(0x50);
        expect(bytes[1]).toBe(0x4b);
    });

    it('delegates ExportService.exportExcel to ExcelExporter.exportToExcel', async () => {
        await ExportService.exportExcel(
            [{ title: 'Summary', data: [{ metric: 'Sharpe', value: 1.42 }] }],
            'summary'
        );

        expect(saveAsMock).toHaveBeenCalledTimes(1);
        const [blob, filename] = saveAsMock.mock.calls[0] as [Blob, string];
        expect(filename).toBe('summary.xlsx');
        expect(blob).toBeInstanceOf(Blob);
        const bytes = await readBlobBytes(blob);
        expect(bytes[0]).toBe(0x50);
        expect(bytes[1]).toBe(0x4b);
    });

    it('has zero vulnerable xlsx package imports in frontend/src/lib/export.ts', () => {
        const sourcePath = resolve(__dirname, '../lib/export.ts');
        const source = readFileSync(sourcePath, 'utf-8');
        expect(source).not.toMatch(/from\s+['"]xlsx['"]/);
        expect(source).not.toMatch(/import\s*\(\s*['"]xlsx['"]\s*\)/);
        expect(source).not.toMatch(/require\s*\(\s*['"]xlsx['"]\s*\)/);
        expect(source).not.toMatch(/\bXLSX\./);
        expect(source).toMatch(/await\s+import\s*\(\s*['"]exceljs['"]\s*\)/);
    });
});
