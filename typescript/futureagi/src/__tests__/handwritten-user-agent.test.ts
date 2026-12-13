import http from 'node:http';
import type { AddressInfo } from 'node:net';

import { Annotation } from '../annotations/annotation';
import { APIKeyManager, ProviderAPIKeyClient } from '../api/apikeys';
import { APIKeyAuth, HttpClient } from '../api/auth';
import { HttpMethod, ModelProvider, RequestConfig } from '../api/types';
import { Dataset } from '../datasets/dataset';
import { KnowledgeBase } from '../kb/client';
import { Client as PlatformClient } from '../platform/client';
import type { FetchLike } from '../platform/transport';
import { Prompt } from '../prompt/client';
import {
    assignLabelToTemplateVersion,
    getTemplateLabels,
    removeLabelFromTemplateVersion,
    setDefaultVersion,
} from '../prompt/labels';
import { AnnotationQueue } from '../queues/client';
import { SDK_VERSION } from '../telemetry/version';

const EXPECTED_HANDWRITTEN_UA = `futureagi-typescript-handwritten/${SDK_VERSION}`;
const EXPECTED_PLATFORM_UA = `futureagi-typescript/${SDK_VERSION}`;

interface RecorderServer {
    baseUrl: string;
    userAgents: Array<string | undefined>;
    close: () => Promise<void>;
}

async function startRecorder(body: unknown = { status: true, result: {}, results: [] }): Promise<RecorderServer> {
    const userAgents: Array<string | undefined> = [];
    const payload = JSON.stringify(body);
    const server = http.createServer((req, res) => {
        req.resume();
        req.on('end', () => {
            const raw = req.headers['user-agent'];
            userAgents.push(Array.isArray(raw) ? raw.join(', ') : raw);
            res.writeHead(200, { 'Content-Type': 'application/json' });
            res.end(payload);
        });
    });

    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', () => resolve()));
    const { port } = server.address() as AddressInfo;

    return {
        baseUrl: `http://127.0.0.1:${port}`,
        userAgents,
        close: () => new Promise<void>((resolve, reject) => server.close((err) => (err ? reject(err) : resolve()))),
    };
}

async function ping(client: HttpClient, baseUrl: string, headers?: Record<string, string>): Promise<void> {
    await client.request({
        method: HttpMethod.GET,
        url: `${baseUrl}/ping`,
        headers,
    } as RequestConfig);
}

describe('hand-written TypeScript SDK User-Agent', () => {
    afterEach(() => {
        APIKeyManager.resetInstance();
    });

    test('hand-written client classes send futureagi-typescript-handwritten/<version>', async () => {
        const server = await startRecorder();
        const clients: HttpClient[] = [
            new Dataset({ fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl }),
            new Prompt(undefined, { fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl }),
            new KnowledgeBase(undefined, { fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl }),
            new AnnotationQueue({ fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl }),
            new Annotation({ fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl }),
            new ProviderAPIKeyClient({ provider: ModelProvider.OPENAI, key: 'pk' }, 'k', 's', server.baseUrl),
        ];
        try {
            for (const client of clients) {
                await ping(client, server.baseUrl);
            }
            expect(server.userAgents).toEqual(clients.map(() => EXPECTED_HANDWRITTEN_UA));
        } finally {
            await Promise.all(clients.map((c) => c.close()));
            await server.close();
        }
    });

    test('static prompt and label helpers and ProviderAPIKeyClient static helpers send handwritten UA', async () => {
        const server = await startRecorder({ status: true, results: [] });
        try {
            await Prompt.listTemplates({ fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl });
            await setDefaultVersion('tmpl', 'v1', { fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl });
            await getTemplateLabels({ template_name: 'tmpl', fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl });
            await ProviderAPIKeyClient.listApiKeys({ fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl });
            expect(server.userAgents).toEqual([
                EXPECTED_HANDWRITTEN_UA,
                EXPECTED_HANDWRITTEN_UA,
                EXPECTED_HANDWRITTEN_UA,
                EXPECTED_HANDWRITTEN_UA,
            ]);
        } finally {
            await server.close();
        }
    });

    test.each([
        [{ 'User-Agent': 'custom-caller/2.0' }, 'custom-caller/2.0'],
        [{ 'user-agent': 'custom-lower/3.0' }, 'custom-lower/3.0'],
    ])('caller defaultHeaders win over handwritten UA (%j)', async (defaultHeaders, expected) => {
        const server = await startRecorder();
        const dataset = new Dataset({
            fiApiKey: 'k',
            fiSecretKey: 's',
            fiBaseUrl: server.baseUrl,
            defaultHeaders,
        });
        try {
            await ping(dataset, server.baseUrl);
            expect(server.userAgents).toEqual([expected]);
        } finally {
            await dataset.close();
            await server.close();
        }
    });

    test('per-request User-Agent header overrides handwritten UA', async () => {
        const server = await startRecorder();
        const prompt = new Prompt(undefined, { fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl });
        try {
            await ping(prompt, server.baseUrl, { 'user-agent': 'per-request/1.0' });
            expect(server.userAgents).toEqual(['per-request/1.0']);
        } finally {
            await prompt.close();
            await server.close();
        }
    });

    test('bare HttpClient and APIKeyAuth never send the handwritten token', async () => {
        class CustomSubclass extends APIKeyAuth {}

        const server = await startRecorder();
        const bareHttp = new HttpClient({ baseUrl: server.baseUrl });
        const bareAuth = new APIKeyAuth({ fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl });
        const custom = new CustomSubclass({ fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl });
        try {
            await ping(bareHttp, server.baseUrl);
            await ping(bareAuth, server.baseUrl);
            await ping(custom, server.baseUrl);
            expect(server.userAgents).toHaveLength(3);
            for (const ua of server.userAgents) {
                expect(ua ?? '').not.toContain('futureagi-typescript-handwritten');
                expect(ua ?? '').not.toBe('@future-agi/sdk');
            }
        } finally {
            await Promise.all([bareHttp.close(), bareAuth.close(), custom.close()]);
            await server.close();
        }
    });

    test('generated platform Client keeps sending futureagi-typescript/<version>', async () => {
        const seen: string[] = [];
        const fetchMock: FetchLike = async (_url, init) => {
            const headers = init.headers as Record<string, string>;
            seen.push(headers['User-Agent']);
            return new Response(JSON.stringify({ status: true, result: {} }), {
                status: 200,
                headers: { 'content-type': 'application/json' },
            });
        };

        const client = new PlatformClient({
            apiKey: 'k',
            secretKey: 's',
            baseUrl: 'https://api.test',
            fetch: fetchMock,
            maxRetries: 0,
        });
        await client.request('GET', '/accounts/clients/');
        expect(seen).toEqual([EXPECTED_PLATFORM_UA]);
    });

    test('explicit userAgent: undefined keeps handwritten UA and APIKeyManager sends handwritten UA', async () => {
        const server = await startRecorder({ status: true, results: [] });
        const prevKey = process.env.FI_API_KEY;
        const prevSecret = process.env.FI_SECRET_KEY;
        const prevBase = process.env.FI_BASE_URL;
        process.env.FI_API_KEY = 'k';
        process.env.FI_SECRET_KEY = 's';
        process.env.FI_BASE_URL = server.baseUrl;
        const dataset = new Dataset({
            fiApiKey: 'k',
            fiSecretKey: 's',
            fiBaseUrl: server.baseUrl,
            userAgent: undefined,
        });
        try {
            await ping(dataset, server.baseUrl);
            const mgr = APIKeyManager.getInstance();
            await ping(mgr, server.baseUrl);
            expect(server.userAgents).toEqual([EXPECTED_HANDWRITTEN_UA, EXPECTED_HANDWRITTEN_UA]);
        } finally {
            await dataset.close();
            APIKeyManager.resetInstance();
            if (prevKey === undefined) delete process.env.FI_API_KEY; else process.env.FI_API_KEY = prevKey;
            if (prevSecret === undefined) delete process.env.FI_SECRET_KEY; else process.env.FI_SECRET_KEY = prevSecret;
            if (prevBase === undefined) delete process.env.FI_BASE_URL; else process.env.FI_BASE_URL = prevBase;
            await server.close();
        }
    });

    test('prompt get/delete and label assign/remove helpers send handwritten UA', async () => {
        const payload = {
            status: true,
            id: 'tmpl-1',
            name: 'tmpl',
            result: {
                id: 'tmpl-1',
                name: 'tmpl',
                version: 'v1',
                prompt_config: [{ messages: [], configuration: { model_name: 'gpt-4o-mini' } }],
            },
            results: [{ id: 'tmpl-1', name: 'tmpl', template_version: 'v1', is_draft: false }],
        };
        const server = await startRecorder(payload);
        try {
            await Prompt.getTemplateByName('tmpl', { version: 'v1', fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl });
            await Prompt.deleteTemplateByName('tmpl', { fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl });
            await assignLabelToTemplateVersion('tmpl', 'v1', 'tmpl', { fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl });
            await removeLabelFromTemplateVersion('tmpl', 'v1', 'tmpl', { fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: server.baseUrl });
            expect(server.userAgents.length).toBeGreaterThanOrEqual(8);
            expect(server.userAgents.every((ua) => ua === EXPECTED_HANDWRITTEN_UA)).toBe(true);
        } finally {
            await server.close();
        }
    });
});
