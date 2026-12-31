import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer, IncomingMessage, ServerResponse } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { APIKeyAuth } from '../api/auth';
import { HttpMethod } from '../api/types';
import { Dataset } from '../datasets/dataset';
import { DatasetTable } from '../datasets/types';
import { KnowledgeBase } from '../kb/client';
import { Prompt } from '../prompt/client';
import { PromptTemplate, UserMessage } from '../prompt/types';
import { DatasetError, DatasetNotFoundError, SDKException, ServerError } from '../utils/errors';
import { Routes } from '../utils/routes';

const credentials = { fiApiKey: 'test-key', fiSecretKey: 'test-secret' };

type Reply = (req: IncomingMessage, body: Buffer, res: ServerResponse) => unknown;

async function withApi(reply: Reply, run: (baseUrl: string) => Promise<void>) {
    let handlerError: unknown;
    const server = createServer(async (req, res) => {
        try {
            const chunks: Buffer[] = [];
            for await (const chunk of req) chunks.push(Buffer.from(chunk));
            const result = await reply(req, Buffer.concat(chunks), res);
            res.setHeader('Content-Type', 'application/json');
            res.end(JSON.stringify(result));
        } catch (error) {
            handlerError = error;
            res.writeHead(500).end();
        }
    });
    await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
    try {
        await run(`http://127.0.0.1:${(server.address() as AddressInfo).port}`);
        if (handlerError) throw handlerError;
    } finally {
        await new Promise<void>(resolve => {
            server.close(() => resolve());
            server.closeAllConnections();
        });
    }
}

describe('Dataset.deleteDataset', () => {
    test.each([
        { names: ['qa-archive'], expectedDeletes: [] },
        { names: ['QA'], expectedDeletes: [] },
        { names: ['qa-archive', 'qa'], expectedDeletes: [['id-1']] },
    ])('deletes only an exact name among $names', async ({ names, expectedDeletes }) => {
        const deletes: string[][] = [];
        await withApi((req, body) => {
            if (req.method === 'DELETE') {
                expect(req.url).toBe(`/${Routes.dataset_delete}`);
                deletes.push(JSON.parse(body.toString()).dataset_ids);
                return {};
            }
            expect(req.url).toBe(`/${Routes.dataset_names}?search_text=qa`);
            return { result: { datasets: names.map((name, i) => ({ dataset_id: `id-${i}`, name })) } };
        }, async fiBaseUrl => {
            const deletion = Dataset.deleteDataset('qa', { ...credentials, fiBaseUrl, retryAttempts: 1 });
            if (expectedDeletes.length) await deletion;
            else await expect(deletion).rejects.toBeInstanceOf(DatasetNotFoundError);
            expect(deletes).toEqual(expectedDeletes);
        });
    });
});

describe('Dataset.download', () => {
    const markers = Array.from({ length: 501 }, (_, i) => `row-${i}`);
    const datasetConfig = { id: 'table-id', name: 'example' };

    test.each(['memory', 'csv', 'page failure'])('downloads complete pages: %s', async mode => {
        const requests: number[] = [];
        await withApi((req, _body, res) => {
            const params = new URL(req.url!, 'http://localhost').searchParams;
            const page = Number(params.get('current_page_index'));
            expect(params.get('page_size')).toBe('500');
            requests.push(page);
            if (page === 1 && mode === 'page failure') {
                res.statusCode = 500;
                return { message: 'page unavailable' };
            }
            const values = page === 0 ? markers.slice(0, 500) : markers.slice(500);
            return { result: {
                column_config: [{ id: 'text', name: 'marker', data_type: 'text' }],
                table: values.map(value => ({ row_id: value, text: { cell_value: value } })),
                metadata: { has_more: page === 0, next_page_index: page === 0 ? 1 : null },
            } };
        }, async fiBaseUrl => {
            const ds = new Dataset({ ...credentials, fiBaseUrl, datasetConfig, retryAttempts: 1 });
            const dir = mkdtempSync(join(tmpdir(), 'dataset-download-'));
            const file = join(dir, 'rows.csv');
            try {
                if (mode === 'memory') {
                    const table = await ds.download(undefined, true) as DatasetTable;
                    expect(table.rows.map(row => row.cells[0].value)).toEqual(markers);
                } else if (mode === 'csv') {
                    await ds.download(file);
                    expect(readFileSync(file, 'utf8').split('\n')).toEqual(['marker', ...markers]);
                } else {
                    writeFileSync(file, 'original');
                    await expect(ds.download(file)).rejects.toBeInstanceOf(ServerError);
                    expect(readFileSync(file, 'utf8')).toBe('original');
                }
                expect(requests).toEqual([0, 1]);
            } finally {
                await ds.close();
                rmSync(dir, { recursive: true, force: true });
            }
        });
    });

    test.each(['json', 'jsonl'] as const)('writes requested %s format with structured values', async format => {
        await withApi(req => {
            const page = Number(new URL(req.url!, 'http://localhost').searchParams.get('current_page_index'));
            return { result: {
                column_config: [{ id: 'payload', name: 'payload', data_type: 'json' }],
                table: page === 0 ? [{ row_id: 'row-1', payload: { cell_value: { x: [1] } } }] : [],
                metadata: { has_more: false },
            } };
        }, async fiBaseUrl => {
            const ds = new Dataset({ ...credentials, fiBaseUrl, datasetConfig, retryAttempts: 1 });
            const dir = mkdtempSync(join(tmpdir(), 'dataset-download-format-'));
            const file = join(dir, `rows.${format}`);
            try {
                await ds.download(file, false, format);
                const parsed = format === 'json'
                    ? JSON.parse(readFileSync(file, 'utf8'))
                    : readFileSync(file, 'utf8').trim().split('\n').map(line => JSON.parse(line));
                expect(parsed).toEqual([{ payload: { x: [1] } }]);
            } finally {
                await ds.close();
                rmSync(dir, { recursive: true, force: true });
            }
        });
    });

    const largeMarkers = Array.from({ length: 2500 }, (_, i) => `large-row-${i}`);

    test.each([
        { mode: 'memory' as const, metaStyle: 'has_more' as const },
        { mode: 'csv' as const, metaStyle: 'has_more' as const },
        { mode: 'memory' as const, metaStyle: 'total_pages' as const },
        { mode: 'csv' as const, metaStyle: 'has_more_only' as const },
    ])('downloads 2,500 rows (>1,000) across 5 pages ($mode, $metaStyle)', async ({ mode, metaStyle }) => {
        const requests: number[] = [];
        await withApi(req => {
            const params = new URL(req.url!, 'http://localhost').searchParams;
            const page = Number(params.get('current_page_index'));
            const pageSize = Number(params.get('page_size'));
            expect(pageSize).toBe(500);
            requests.push(page);
            const start = page * pageSize;
            const values = largeMarkers.slice(start, start + pageSize);
            const totalPages = Math.ceil(largeMarkers.length / pageSize);
            const hasMore = page + 1 < totalPages;
            const metadata = metaStyle === 'total_pages'
                ? { total_pages: totalPages }
                : metaStyle === 'has_more_only'
                    ? { has_more: hasMore }
                    : { has_more: hasMore, next_page_index: hasMore ? page + 1 : null, total_pages: totalPages };
            return {
                result: {
                    column_config: [{ id: 'text', name: 'marker', data_type: 'text' }],
                    table: values.map(value => ({ row_id: value, text: { cell_value: value } })),
                    metadata,
                },
            };
        }, async fiBaseUrl => {
            const ds = new Dataset({ ...credentials, fiBaseUrl, datasetConfig, retryAttempts: 1 });
            const dir = mkdtempSync(join(tmpdir(), 'dataset-download-large-'));
            const file = join(dir, 'rows.csv');
            try {
                if (mode === 'memory') {
                    const table = await ds.download(undefined, true) as DatasetTable;
                    expect(table.rows).toHaveLength(2500);
                    expect(table.rows.map(row => row.cells[0].value)).toEqual(largeMarkers);
                } else {
                    await ds.download(file);
                    const lines = readFileSync(file, 'utf8').split('\n');
                    expect(lines).toHaveLength(2501);
                    expect(lines).toEqual(['marker', ...largeMarkers]);
                }
                expect(requests).toEqual([0, 1, 2, 3, 4]);
            } finally {
                await ds.close();
                rmSync(dir, { recursive: true, force: true });
            }
        });
    });

    test('retries transient page failure during >1,000-row download and recovers all 2,500 rows', async () => {
        const attempts = new Map<number, number>();
        await withApi((req, _body, res) => {
            const params = new URL(req.url!, 'http://localhost').searchParams;
            const page = Number(params.get('current_page_index'));
            const pageSize = Number(params.get('page_size'));
            const count = (attempts.get(page) ?? 0) + 1;
            attempts.set(page, count);
            if (page === 2 && count === 1) {
                res.statusCode = 503;
                return { message: 'temporary unavailable' };
            }
            const values = largeMarkers.slice(page * pageSize, (page + 1) * pageSize);
            const hasMore = (page + 1) * pageSize < largeMarkers.length;
            return {
                result: {
                    column_config: [{ id: 'text', name: 'marker', data_type: 'text' }],
                    table: values.map(value => ({ row_id: value, text: { cell_value: value } })),
                    metadata: { has_more: hasMore, next_page_index: hasMore ? page + 1 : null },
                },
            };
        }, async fiBaseUrl => {
            const ds = new Dataset({ ...credentials, fiBaseUrl, datasetConfig, retryAttempts: 2, retryDelay: 1 });
            try {
                const table = await ds.download(undefined, true) as DatasetTable;
                expect(table.rows).toHaveLength(2500);
                expect(table.rows.map(row => row.cells[0].value)).toEqual(largeMarkers);
                expect(attempts.get(2)).toBe(2);
            } finally {
                await ds.close();
            }
        });
    });

    test('fails cleanly when a subsequent empty page still reports has_more', async () => {
        await withApi(req => {
            const page = Number(new URL(req.url!, 'http://localhost').searchParams.get('current_page_index'));
            const values = page === 0 ? ['row-0'] : [];
            return {
                result: {
                    column_config: [{ id: 'text', name: 'marker', data_type: 'text' }],
                    table: values.map(value => ({ row_id: value, text: { cell_value: value } })),
                    metadata: { has_more: true, next_page_index: page + 1 },
                },
            };
        }, async fiBaseUrl => {
            const ds = new Dataset({ ...credentials, fiBaseUrl, datasetConfig, retryAttempts: 1 });
            try {
                await expect(ds.download(undefined, true)).rejects.toBeInstanceOf(DatasetError);
            } finally {
                await ds.close();
            }
        });
    });
});

test('createNewVersion sends one draft after a committed write returns 504', async () => {
    const versions = [{ template_version: 'v1', is_draft: false }];
    await withApi((req, _body, res) => {
        if (req.method === 'GET') return { results: versions };
        expect(req.method).toBe('POST');
        expect(req.url).toBe(`/${Routes.add_new_draft.replace('{template_id}', 'prompt-id')}`);
        versions.push({ template_version: `v${versions.length + 1}`, is_draft: true });
        if (versions.length === 2) {
            res.statusCode = 504;
            return { message: 'gateway timeout' };
        }
        return { result: versions.slice(-1) };
    }, async fiBaseUrl => {
        const template = new PromptTemplate({ id: 'prompt-id', version: 'v1', messages: [new UserMessage('Hello')] });
        const prompt = new Prompt(template, { ...credentials, fiBaseUrl, retryDelay: 1 });
        try {
            await expect(prompt.createNewVersion()).rejects.toBeInstanceOf(ServerError);
            expect(versions).toHaveLength(2);
        } finally {
            await prompt.close();
        }
    });
});

test.each([
    [undefined, 60_000, 300_000],
    [5_000, 60_000, 300_000],
    [400_000, 400_000, 400_000],
    [Infinity, 2 ** 31 - 1, 2 ** 31 - 1],
])('with a timeout of %s, prompt writes wait %s ms and uploads %s ms', async (timeout, write, upload) => {
    const limits: Array<number | undefined> = [];
    const watch = (client: APIKeyAuth, answer: unknown) => {
        (client as any).request = async (config: { timeout?: number }) => {
            limits.push(config.timeout);
            return answer;
        };
        return client as any;
    };
    const folder = mkdtempSync(join(tmpdir(), 'kb-timeout-'));
    try {
        const file = join(folder, 'notes.txt');
        writeFileSync(file, 'text');
        const template = () => new PromptTemplate({ id: 'prompt-id', version: 'v1', messages: [new UserMessage('Hello')] });
        const options = { ...credentials, fiBaseUrl: 'http://127.0.0.1:9', timeout };
        const history = { results: [{ template_version: 'v1', is_draft: true }] };
        await watch(new Prompt(template(), options), history).saveCurrentDraft();
        await watch(new Prompt(template(), options), {}).commitCurrentVersion();
        await watch(new Prompt(template(), options), history).listTemplateVersions();
        await watch(new Prompt(template(), options), {})._createNewDraft();
        await watch(new Prompt(template(), options), {}).delete();
        expect(limits.splice(0)).toEqual([write, write, write, write, write, write]);

        const library = { id: 'kb-id', name: 'library', kb_id: 'kb-id', kb_name: 'library', file_ids: ['file-id'], files: ['file-id'] };
        const kb = () => watch(new KnowledgeBase(undefined, options), { ...library, result: { ...library, table_data: [library] } });
        // The upload is the last request of a call.
        await kb().createKb('library', [file]).catch(() => undefined);
        expect(limits.splice(0).filter(limit => limit !== undefined)).toEqual([upload]);
        await kb().updateKb({ kbName: 'library', newName: 'books' }).catch(() => undefined);
        expect(limits.splice(0).filter(limit => limit !== undefined)).toEqual([upload]);
    } finally {
        rmSync(folder, { recursive: true });
    }
});

test.each([undefined, 2])('PATCH retries only with a per-request attempt count (%s)', async attempts => {
    let calls = 0;
    await withApi((_req, _body, res) => {
        res.statusCode = ++calls === 1 ? 504 : 200;
        return {};
    }, async fiBaseUrl => {
        const client = new APIKeyAuth({ ...credentials, fiBaseUrl, retryAttempts: 3, retryDelay: 1 });
        try {
            const patch = client.request({ method: HttpMethod.PATCH, url: '/items', retry_attempts: attempts });
            if (attempts) await patch;
            else await expect(patch).rejects.toBeInstanceOf(ServerError);
            expect(calls).toBe(attempts ?? 1);
        } finally {
            await client.close();
        }
    });
});

/** The answer to the lookup of the name "library". */
const LIBRARY = { result: { table_data: [{ id: 'kb-id', name: 'library' }] } };

describe('KnowledgeBase.updateKb', () => {
    test.each(['cached IDs', 'count only'])('accepts new IDs when an earlier file disappears (%s)', async source => {
        const pages: number[] = [];
        await withApi((req, body) => {
            if (req.method === 'GET') return LIBRARY;
            if (req.method === 'POST') {
                expect(req.url).toBe(`/${Routes.knowledge_base_files}`);
                const { kb_id, page_number } = JSON.parse(body.toString());
                expect(kb_id).toBe('kb-id');
                pages.push(page_number);
                return { result: { table_data: [{ id: ['removed', 'kept'][page_number] }], total_rows: 2 } };
            }
            expect(req.method).toBe('PATCH');
            expect(req.url).toBe(`/${Routes.knowledge_base}`);
            expect(pages).toEqual(source === 'cached IDs' ? [] : [0, 1]);
            return { result: { id: 'kb-id', name: 'library', files: ['kept', 'new'] } };
        }, async fiBaseUrl => {
            const kb = new KnowledgeBase(undefined, { ...credentials, fiBaseUrl });
            const dir = mkdtempSync(join(tmpdir(), 'kb-update-'));
            try {
                kb.kb = { name: 'library', id: 'kb-id', files_uploaded: 2 };
                if (source === 'cached IDs') kb.kb.files = ['kept', 'removed'];
                const file = join(dir, 'new.txt');
                writeFileSync(file, 'replacement');
                await kb.updateKb({ kbName: 'library', filePaths: [file] });
                expect(kb.kb.files).toEqual(['kept', 'new']);
                expect(kb.kb.files_uploaded).toBe(2);
            } finally {
                await kb.close();
                rmSync(dir, { recursive: true, force: true });
            }
        });
    });

    // A deleted file stays in the answer to an upload until the server has removed it; the listing leaves it out at once.
    async function withDeletingFile(run: (kb: KnowledgeBase, file: string, stored: Map<string, string>) => Promise<void>, options: { losesUploads?: boolean; listing?: number } = {}) {
        const stored = new Map([['id-a', 'Completed'], ['id-b', 'Completed']]);
        await withApi((req, _body, res) => {
            if (req.method === 'GET') return LIBRARY;
            if (req.method === 'DELETE') {
                stored.set('id-a', 'Deleting');
                return { status: true, result: 'Deleting selected files' };
            }
            if (req.method === 'POST') {
                res.statusCode = options.listing ?? 200;
                const listed = [...stored].filter(([, status]) => status !== 'Deleting').map(([id]) => ({ id }));
                return { result: { table_data: listed, total_rows: listed.length } };
            }
            if (!options.losesUploads) stored.set(`id-${stored.size}`, 'Processing');
            return { result: { id: 'kb-id', name: 'library', files: [...stored.keys()] } };
        }, async fiBaseUrl => {
            const kb = new KnowledgeBase(undefined, { ...credentials, fiBaseUrl });
            const dir = mkdtempSync(join(tmpdir(), 'kb-delete-'));
            try {
                kb.kb = { name: 'library', id: 'kb-id', files: ['id-a', 'id-b'] };
                const file = join(dir, 'new.txt');
                writeFileSync(file, 'new');
                await run(kb, file, stored);
            } finally {
                await kb.close();
                rmSync(dir, { recursive: true, force: true });
            }
        });
    }

    test('a file can be added right after another one was deleted, and kb.files stays the list of the files', async () => {
        await withDeletingFile(async (kb, file) => {
            await kb.deleteFilesFromKb({ kbName: 'library', fileNames: ['a.txt'] });
            expect(kb.kb).toMatchObject({ files: ['id-b'], files_uploaded: 1 });
            await kb.updateKb({ kbName: 'library', filePaths: [file] });
            expect(kb.kb).toMatchObject({ files: ['id-b', 'id-2'], files_uploaded: 2 });
        });
    });

    test('a file can be added while another client deletes one', async () => {
        await withDeletingFile(async (kb, file, stored) => {
            stored.set('id-a', 'Deleting');
            delete kb.kb!.files;
            await kb.updateKb({ kbName: 'library', filePaths: [file] });
            expect(kb.kb).toMatchObject({ files: ['id-b', 'id-2'], files_uploaded: 2 });
        });
    });

    test('files can be added after another program added some', async () => {
        await withDeletingFile(async (kb, file, stored) => {
            stored.set('id-other-1', 'Completed').set('id-other-2', 'Completed');
            await kb.updateKb({ kbName: 'library', filePaths: [file] });
            expect(kb.kb).toMatchObject({ files: ['id-a', 'id-b', 'id-other-1', 'id-other-2', 'id-4'], files_uploaded: 5 });
            await kb.updateKb({ kbName: 'library', filePaths: [file] });
            expect(kb.kb!.files_uploaded).toBe(6);
        });
    });

    test('files can be added after another program added some, also when the files cannot be listed', async () => {
        const warn = jest.spyOn(console, 'warn').mockImplementation(() => undefined);
        try {
            await withDeletingFile(async (kb, file, stored) => {
                stored.set('id-other', 'Completed');
                await kb.updateKb({ kbName: 'library', filePaths: [file] });
                expect(kb.kb!.files).toEqual(['id-a', 'id-b', 'id-other', 'id-3']);
                expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^\[futureagi\] The files were added, but kb\.files may still have deleted files: /));
            }, { listing: 400 });
        } finally {
            warn.mockRestore();
        }
    });

    test('a rename right after a delete does not bring the deleted file back into kb.files', async () => {
        await withDeletingFile(async kb => {
            await kb.deleteFilesFromKb({ kbName: 'library', fileNames: ['a.txt'] });
            await kb.updateKb({ kbName: 'library', newName: 'archive' });
            expect(kb.kb).toMatchObject({ files: ['id-b'], files_uploaded: 1 });
        }, { losesUploads: true });
    });

    test.each([false, true])('an upload that the server does not confirm is still an error (right after a delete: %s)', async afterDelete => {
        await withDeletingFile(async (kb, file) => {
            if (afterDelete) await kb.deleteFilesFromKb({ kbName: 'library', fileNames: ['a.txt'] });
            await expect(kb.updateKb({ kbName: 'library', filePaths: [file] })).rejects.toThrow('expected 1 file IDs, received 0');
        }, { losesUploads: true });
    });

    test('a delete succeeds when the files cannot be listed afterwards', async () => {
        const warn = jest.spyOn(console, 'warn').mockImplementation(() => undefined);
        try {
            await withDeletingFile(async (kb, file) => {
                await kb.deleteFilesFromKb({ kbName: 'library', fileNames: ['a.txt'] });
                expect(kb.kb!.files).toEqual(['id-a', 'id-b']);
                expect(warn).toHaveBeenCalledWith(expect.stringMatching(/^\[futureagi\] The files were deleted, but kb\.files still has them: /));
                await kb.updateKb({ kbName: 'library', filePaths: [file] });
            }, { listing: 400 });
        } finally {
            warn.mockRestore();
        }
    });

    test.each([
        { names: ['qa-archive', 'qa'], error: undefined },
        { names: ['qa-archive', 'QA'], error: /not found/ },
        { names: ['qa', 'qa'], error: /Multiple Knowledge Bases/ },
    ])('requires one exact name among $names before sending a PATCH', async ({ names, error }) => {
        const patched: string[] = [];
        await withApi((req, body) => {
            if (req.method === 'GET') {
                expect(req.url).toBe(`/${Routes.knowledge_base_list}?search=qa`);
                return { result: { table_data: names.map((name, i) => ({ id: `id-${i}`, name })) } };
            }
            expect(req.method).toBe('PATCH');
            const { kb_id, name } = JSON.parse(body.toString());
            patched.push(kb_id);
            return { result: { id: kb_id, name } };
        }, async fiBaseUrl => {
            const kb = new KnowledgeBase(undefined, { ...credentials, fiBaseUrl });
            try {
                const update = kb.updateKb({ kbName: 'qa', newName: 'library' });
                if (error) await expect(update).rejects.toThrow(error);
                else await update;
                expect(patched).toEqual(error ? [] : ['id-1']);
            } finally {
                await kb.close();
            }
        });
    });
});

describe('KnowledgeBase that holds an open Knowledge Base', () => {
    type Sent = { method?: string; url?: string; body: any };
    /** A client whose open Knowledge Base is "library" (old-id), and a server with the given rows. */
    async function withOpenKb(rows: { id: string; name: string }[], run: (kb: KnowledgeBase, sent: Sent[]) => Promise<void>) {
        const sent: Sent[] = [];
        await withApi((req, body) => {
            sent.push({ method: req.method, url: req.url, body: body.length ? JSON.parse(body.toString()) : undefined });
            if (req.method !== 'GET') return { status: true, result: {} };
            const search = new URL(req.url!, 'http://localhost').searchParams.get('search') ?? '';
            return { result: { table_data: rows.filter(row => row.name.includes(search)) } };
        }, async fiBaseUrl => {
            const kb = new KnowledgeBase(undefined, { ...credentials, fiBaseUrl });
            kb.kb = { name: 'library', id: 'old-id', files: ['file-a'] };
            try {
                await run(kb, sent);
            } finally {
                await kb.close();
            }
        });
    }

    test.each([
        [undefined], [null], [{}], [{ kbIds: undefined }], [{ kbNames: undefined }], [{ kbIds: null }], [{ kb_ids: ['other-id'] }],
        [{ kbIds: [] }], [{ kbIds: '' }], [{ kbIds: ' ' }], [{ kbIds: [''] }], [{ kbIds: [undefined] }], [{ kbIds: ['other-id', ''] }],
        [{ kbNames: [] }], [{ kbNames: '' }], [{ kbNames: [''] }], [{ kbNames: ['other', ' '] }], [{ kbIds: [], kbNames: [] }],
    ])('deleteKb(%j) names no Knowledge Base and sends nothing', async target => {
        await withOpenKb([{ id: 'other-id', name: 'other' }], async (kb, sent) => {
            await expect(kb.deleteKb(target as any)).rejects.toThrow(/No Knowledge Base was given to delete.*Nothing was deleted/);
            expect(sent).toEqual([]);
            expect(kb.kb?.id).toBe('old-id');
        });
    });

    test('deleteKb() without an argument deletes the open one', async () => {
        await withOpenKb([], async (kb, sent) => {
            await kb.deleteKb();
            expect(sent.map(({ method, body }) => [method, body])).toEqual([['DELETE', { kb_ids: ['old-id'] }]]);
            expect(kb.kb).toBeUndefined();
        });
    });

    test.each([
        [{ kbNames: 'other', kbIds: [] }], [{ kbNames: '', kbIds: 'other-id' }], [{ kbNames: undefined, kbIds: ['other-id'] }],
    ])('deleteKb(%j) deletes only the one that is named', async target => {
        await withOpenKb([{ id: 'other-id', name: 'other' }], async (kb, sent) => {
            await kb.deleteKb(target);
            expect(sent.filter(({ method }) => method === 'DELETE').map(({ body }) => body)).toEqual([{ kb_ids: ['other-id'] }]);
            expect(kb.kb?.id).toBe('old-id');
        });
    });

    const operations: [string, (kb: KnowledgeBase) => Promise<unknown>][] = [
        ['updateKb', kb => kb.updateKb({ kbName: 'library', newName: 'archive' })],
        ['deleteFilesFromKb', kb => kb.deleteFilesFromKb({ kbName: 'library', fileNames: ['a.txt'] })],
    ];

    test.each(operations)('%s asks the server who has the name now', async (_name, operation) => {
        await withOpenKb([{ id: 'new-id', name: 'library' }, { id: 'old-id', name: 'library-old' }], async (kb, sent) => {
            await operation(kb);
            expect(sent.filter(({ method }) => method === 'PATCH' || method === 'DELETE').map(({ body }) => body.kb_id)).toEqual(['new-id']);
            expect(kb.kb?.id).toBe('new-id');
        });
    });

    test.each(operations)('%s changes nothing when the name is gone or belongs to two', async (_name, operation) => {
        for (const rows of [[], [{ id: 'old-id', name: 'library' }, { id: 'new-id', name: 'library' }]]) {
            await withOpenKb(rows, async (kb, sent) => {
                await expect(operation(kb)).rejects.toBeInstanceOf(SDKException);
                expect(sent.map(({ method }) => method)).toEqual(['GET']);
            });
        }
    });

    test.each([
        [new Set(['other-id'])], [{ id: 'other-id' }], [{}], [7], [0], [false], [[7]], [[{ id: 'other-id' }]],
    ])('deleteKb({ kbIds: %p }) is refused before a request', async kbIds => {
        await withOpenKb([{ id: 'other-id', name: 'other' }], async (kb, sent) => {
            await expect(kb.deleteKb({ kbIds } as any)).rejects.toThrow('kb_ids must be a string or a list of strings.');
            expect(sent).toEqual([]);
        });
    });

    const rowsOfTwo = [{ id: 'old-id', name: 'library' }, { id: 'other-id', name: 'other' }];
    const failing: [string, (kb: KnowledgeBase) => Promise<unknown>][] = [
        ['createKb', kb => kb.createKb('temporary', ['/does/not/exist.txt'])],
        ['createKb with the name of the open one', kb => kb.createKb('library', ['/does/not/exist.txt'])],
        ['updateKb', kb => kb.updateKb({ kbName: 'other', filePaths: ['/does/not/exist.txt'] })],
        ['updateKb, no such name', kb => kb.updateKb({ kbName: 'gone', newName: 'new' })],
        ['deleteFilesFromKb', kb => kb.deleteFilesFromKb({ kbName: 'other', fileNames: [] })],
        ['deleteFilesFromKb, no such name', kb => kb.deleteFilesFromKb({ kbName: 'gone', fileNames: ['a.txt'] })],
    ];

    test.each(failing)('deleteKb() stops after a failed %s for another one, until a call succeeds', async (_name, fail) => {
        await withOpenKb(rowsOfTwo, async (kb, sent) => {
            await expect(fail(kb)).rejects.toBeInstanceOf(SDKException);
            const isOpen = kb.kb;
            expect(isOpen?.id).toBeDefined();
            sent.length = 0;
            for (let i = 0; i < 2; i++) {
                await expect(kb.deleteKb()).rejects.toThrow(/Nothing was deleted.*Give the ID or the exact name.*open or create/);
            }
            expect(sent).toEqual([]);
            expect(kb.kb).toBe(isOpen);

            await kb.updateKb({ kbName: 'library', newName: 'library' });
            await kb.deleteKb();
            expect(sent[sent.length - 1]).toMatchObject({ method: 'DELETE', body: { kb_ids: ['old-id'] } });
        });
    });

    test('a failed call for the open one, or a delete by ID, does not stop deleteKb()', async () => {
        await withOpenKb(rowsOfTwo, async (kb, sent) => {
            await expect(kb.updateKb({ kbName: 'library', filePaths: ['/does/not/exist.txt'] })).rejects.toBeInstanceOf(SDKException);
            await expect(kb.deleteFilesFromKb({ kbName: 'library', fileNames: [] })).rejects.toBeInstanceOf(SDKException);
            await kb.deleteKb();
            expect(sent[sent.length - 1]!.body).toEqual({ kb_ids: ['old-id'] });
        });
        await withOpenKb(rowsOfTwo, async (kb, sent) => {
            await expect(kb.createKb('temporary', ['/does/not/exist.txt'])).rejects.toBeInstanceOf(SDKException);
            await kb.deleteKb({ kbIds: 'other-id' });
            expect(sent[sent.length - 1]!.body).toEqual({ kb_ids: ['other-id'] });
        });
    });

    test('a name that belongs to two says how to go on by ID', async () => {
        await withOpenKb([{ id: 'id-1', name: 'race' }, { id: 'id-2', name: 'race' }], async kb => {
            await expect(kb.updateKb({ kbName: 'race', newName: 'new' })).rejects.toThrow(
                /Nothing was changed.*id-1, id-2.*deleteKb\(\{ kbIds \}\).*files\.delete\(\{ kb_id/
            );
        });
    });

    test('a name is looked up among all matches, also when there are many', async () => {
        const rows = Array.from({ length: 250 }, (_, i) => ({ id: `id-${i}`, name: `docs-${i}` }));
        await withOpenKb(rows, async (kb, sent) => {
            await kb.deleteKb({ kbNames: 'docs-249' });
            expect(sent[sent.length - 1]!.body).toEqual({ kb_ids: ['id-249'] });
        });
        await withOpenKb([{ id: 'first', name: 'docs' }, ...rows, { id: 'last', name: 'docs' }], async (kb, sent) => {
            await expect(kb.deleteKb({ kbNames: 'docs' })).rejects.toThrow(/Multiple Knowledge Bases/);
            expect(sent.map(({ method }) => method)).toEqual(['GET']);
        });
    });
});

test('deleteKb sends no DELETE if a requested name is ambiguous', async () => {
    const methods: (string | undefined)[] = [];
    await withApi(req => {
        methods.push(req.method);
        const name = new URL(req.url!, 'http://localhost').searchParams.get('search');
        const ids = name === 'qa' ? ['first', 'second'] : ['other'];
        return { result: { table_data: ids.map(id => ({ id, name })) } };
    }, async fiBaseUrl => {
        const kb = new KnowledgeBase(undefined, { ...credentials, fiBaseUrl });
        try {
            await expect(kb.deleteKb({ kbNames: ['library', 'qa'] })).rejects.toThrow(/Multiple Knowledge Bases/);
            expect(methods).toEqual(['GET', 'GET']);
        } finally {
            await kb.close();
        }
    });
});

describe.each(['create', 'update'])('KnowledgeBase %s', operation => {
    test.each([true, false])('sends named file bytes and checks the returned IDs (complete=%s)', async complete => {
        const contents = ['first line\nsecond line', 'second file: café'];
        const names = ['first.txt', 'second.txt'];
        const ids = ['file-a', 'file-b'];
        await withApi(async (req, body) => {
            if (operation === 'update' && req.method === 'GET') return LIBRARY;
            expect(req.method).toBe(operation === 'create' ? 'POST' : 'PATCH');
            const form = await new Response(new Uint8Array(body), {
                headers: { 'Content-Type': req.headers['content-type']! },
            }).formData();
            expect(form.get('name')).toBe('library');
            if (operation === 'update') expect(form.get('kb_id')).toBe('kb-id');
            const files = await Promise.all(form.getAll('file').map(async file => {
                if (typeof file === 'string') throw new Error('Expected a file part');
                return { name: file.name, bytes: Buffer.from(await file.arrayBuffer()) };
            }));
            expect(files).toEqual(names.map((name, i) => ({ name, bytes: Buffer.from(contents[i]) })));
            const uploaded = complete ? ids : ids.slice(0, 1);
            return { result: operation === 'create'
                ? { kb_name: 'library', kb_id: 'kb-id', file_ids: uploaded }
                : { name: 'library', id: 'kb-id', files: ['existing', ...uploaded] } };
        }, async fiBaseUrl => {
            const kb = new KnowledgeBase(undefined, { ...credentials, fiBaseUrl });
            const dir = mkdtempSync(join(tmpdir(), 'kb-upload-'));
            try {
                const paths = names.map((name, i) => {
                    const file = join(dir, name);
                    writeFileSync(file, contents[i]);
                    return file;
                });
                if (operation === 'update') kb.kb = { name: 'library', id: 'kb-id', files: ['existing'] };
                const upload = operation === 'create' ? kb.createKb('library', paths) : kb.updateKb({ kbName: 'library', filePaths: paths });
                if (complete) expect((await upload).kb?.files).toEqual(operation === 'create' ? ids : ['existing', ...ids]);
                else await expect(upload).rejects.toBeInstanceOf(SDKException);
            } finally {
                await kb.close();
                rmSync(dir, { recursive: true, force: true });
            }
        });
    });
});
