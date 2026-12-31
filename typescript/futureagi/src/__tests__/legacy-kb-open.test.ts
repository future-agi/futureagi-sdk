import { spawnSync } from 'child_process';
import { Dataset } from '../datasets/dataset';
import { KnowledgeBase } from '../kb/client';
import { KnowledgeBaseOptions } from '../kb/types';
import { DatasetError, InvalidAuthError, SDKException } from '../utils/errors';

const auth = { fiApiKey: 'synthetic-api-key', fiSecretKey: 'synthetic-secret-key', fiBaseUrl: 'https://sdk.invalid' };
type ReadyKnowledgeBase = KnowledgeBase & { ready: Promise<void> };
const open = (name: string) => (KnowledgeBase as typeof KnowledgeBase & {
    open(name: string, options?: KnowledgeBaseOptions): Promise<KnowledgeBase>;
}).open(name, auth);

describe('awaitable knowledge-base initialization', () => {
    afterEach(() => jest.restoreAllMocks());

    it('does not emit an unhandled rejection when a named constructor lookup fails', () => {
        const child = spawnSync(process.execPath, ['--unhandled-rejections=strict', '-e', `
            const fs = require('fs');
            const ts = require('typescript');
            require.extensions['.ts'] = (mod, filename) => {
                const source = ts.transpileModule(fs.readFileSync(filename, 'utf8'), {
                    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, esModuleInterop: true }
                }).outputText;
                mod._compile(source, filename);
            };
            const { KnowledgeBase } = require(process.argv[1]);
            KnowledgeBase.prototype.request = async () => ({ result: { table_data: [] } });
            const kb = new KnowledgeBase('missing', ${JSON.stringify(auth)});
            setImmediate(async () => { await kb.close(); process.stdout.write('constructor survived'); });
        `, require.resolve('../kb/client')], { encoding: 'utf8', timeout: 15000 });
        expect(child.error).toBeUndefined();
        expect({ status: child.status, stderr: child.stderr }).toEqual({ status: 0, stderr: '' });
        expect(child.stdout).toBe('constructor survived');
    });

    it('exposes readiness and assigns the resolved knowledge base before it completes', async () => {
        let resolve!: (value: unknown) => void;
        jest.spyOn(KnowledgeBase.prototype, 'request').mockImplementation(() => new Promise(done => { resolve = done; }));
        const kb = new KnowledgeBase('docs', auth) as ReadyKnowledgeBase;
        try {
            expect(kb.ready).toBeInstanceOf(Promise);
            expect(kb.kb).toBeUndefined();
        } finally {
            resolve({ result: { table_data: [{ id: 'docs-id', name: 'docs', files: [] }] } });
            await kb.ready;
            await kb.close();
        }
        expect(kb.kb).toMatchObject({ id: 'docs-id', name: 'docs' });
    });

    it('opens a ready instance with one lookup', async () => {
        const request = jest.spyOn(KnowledgeBase.prototype, 'request').mockResolvedValue({ result: { table_data: [{ id: 'docs-id', name: 'docs' }] } });
        const kb = await open('docs');
        try {
            expect(kb.kb).toMatchObject({ id: 'docs-id', name: 'docs' });
            expect(request).toHaveBeenCalledTimes(1);
        } finally { await kb.close(); }
    });

    it.each([new InvalidAuthError(), new SDKException('lookup unavailable')])('preserves the original lookup failure (%s)', async failure => {
        jest.spyOn(KnowledgeBase.prototype, 'request').mockRejectedValue(failure);
        await expect(open('docs')).rejects.toBe(failure);
    });

    it('getStatus reads the indexing status of the open knowledge base each time', async () => {
        const request = jest.spyOn(KnowledgeBase.prototype, 'request')
            .mockResolvedValueOnce({ result: { table_data: [{ id: 'docs-id', name: 'docs' }] } })
            .mockResolvedValueOnce({ status: 'Processing', table_data: [], total_rows: 0 })
            .mockResolvedValueOnce({ status: 'Completed', table_data: [], total_rows: 0 })
            .mockResolvedValueOnce({ table_data: [], total_rows: 0 });
        const kb = await open('docs');
        try {
            expect([await kb.getStatus(), await kb.getStatus()]).toEqual(['Processing', 'Completed']);
            expect(kb.kb?.status).toBe('Completed');
            expect(request.mock.calls[1][0].json).toMatchObject({ kb_id: 'docs-id' });
            expect(await kb.getStatus()).toBe('Unknown');
        } finally { await kb.close(); }
        await expect(new KnowledgeBase(undefined, auth).getStatus()).rejects.toBeInstanceOf(SDKException);
    });

    it('returns a missing-name failure through the factory promise', async () => {
        jest.spyOn(KnowledgeBase.prototype, 'request').mockResolvedValue({ result: { table_data: [] } });
        await expect(open('missing')).rejects.toThrow(/not found/i);
    });

    it('waits for named initialization before deleting the cached knowledge base', async () => {
        let resolve!: (value: unknown) => void;
        const request = jest.spyOn(KnowledgeBase.prototype, 'request')
            .mockImplementationOnce(() => new Promise(done => { resolve = done; }))
            .mockResolvedValue({});
        const kb = new KnowledgeBase('docs', auth);
        const deletion = kb.deleteKb();
        resolve({ result: { table_data: [{ id: 'docs-id', name: 'docs' }] } });
        try {
            await expect(deletion).resolves.toBe(kb);
            expect(request).toHaveBeenLastCalledWith(expect.objectContaining({ json: { kb_ids: ['docs-id'] } }), expect.anything());
        } finally { await kb.close(); }
    });

    it('allows createKb after named construction when the KB does not exist yet', async () => {
        const request = jest.spyOn(KnowledgeBase.prototype, 'request')
            .mockResolvedValueOnce({ result: { table_data: [] } })
            .mockResolvedValueOnce({ kb_id: 'new-kb-id', kb_name: 'new-kb', file_ids: [] })
            .mockResolvedValueOnce({ status: 'Processing' })
            .mockResolvedValueOnce({});
        const kb = new KnowledgeBase('new-kb', auth);
        try {
            await expect(kb.createKb('new-kb')).resolves.toBe(kb);
            expect(kb.kb).toMatchObject({ id: 'new-kb-id', name: 'new-kb' });
            expect((kb as any)._initError).toBeUndefined();
            expect(request).toHaveBeenCalledTimes(2);
            expect(await kb.getStatus()).toBe('Processing');
            await expect(kb.deleteKb()).resolves.toBe(kb);
        } finally { await kb.close(); }
    });

    it('rejects dataset download when metadata reports query_complete: false', async () => {
        const ds = new Dataset({
            ...auth,
            datasetConfig: { id: 'ds-1', name: 'sample', model_type: 'GenerativeLLM' as any },
        });
        jest.spyOn(ds as any, 'request').mockResolvedValue({
            id: 'ds-1',
            columns: [],
            rows: [{ id: 'r1', order: 0, cells: [] }],
            metadata: { has_more: false, total_pages: 1, query_complete: false },
        });
        try {
            await expect(ds.download(undefined, true)).rejects.toThrow(DatasetError);
        } finally {
            await ds.close();
        }
    });
});
