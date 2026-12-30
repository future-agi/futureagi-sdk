/** What `request({ files, data })` of the HTTP client puts on the wire, for every kind of value it takes. */
import fs from 'node:fs';
import http from 'node:http';
import type { AddressInfo } from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { HttpClient } from '../api/auth';
import { HttpMethod } from '../api/types';

const FileClass = (globalThis as any).File ?? require('node:buffer').File;

let server: http.Server;
let client: HttpClient;
let bodies: string[];
let lengths: Array<string | undefined>;
let answers: Array<{ status: number; headers?: Record<string, string> }>;

beforeEach(async () => {
    bodies = [];
    lengths = [];
    answers = [];
    server = http.createServer((request, response) => {
        const chunks: Buffer[] = [];
        request.on('data', (chunk) => chunks.push(chunk));
        request.on('end', () => {
            lengths.push(request.headers['content-length']);
            const boundary = String(request.headers['content-type']).split('boundary=')[1];
            bodies.push(Buffer.concat(chunks).toString('utf8').split(boundary).join('B').replace(/\r\n/g, '\n'));
            const { status, headers } = answers.shift() ?? { status: 200 };
            response.writeHead(status, { 'content-type': 'application/json', ...headers });
            response.end('{}');
        });
    });
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
    client = new HttpClient({ baseUrl: `http://127.0.0.1:${(server.address() as AddressInfo).port}`, timeout: 5000 });
});

afterEach(async () => {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
});

const part = (disposition: string, type: string | undefined, content: string) =>
    `--B\nContent-Disposition: form-data; ${disposition}\n${type ? `Content-Type: ${type}\n` : ''}\n${content}\n`;

async function sent(files: Record<string, unknown>, data?: Record<string, unknown>): Promise<string> {
    await client.request({ method: HttpMethod.POST, url: '/up', files, data });
    expect(bodies).toHaveLength(1);
    return bodies[0]!.replace(/--B--\n+$/, '');
}

test('a File keeps its name and type, a Blob is named blob', async () => {
    expect(
        await sent({ rows: new FileClass(['a,b\n'], 'rows.csv', { type: 'text/csv' }), raw: new Blob(['x']) }),
    ).toBe(
        part('name="rows"; filename="rows.csv"', 'text/csv', 'a,b\n') +
            part('name="raw"; filename="blob"', 'application/octet-stream', 'x'),
    );
});

test('fields next to a file are sent as text, whatever their type', async () => {
    expect(await sent({ file: 'text' }, { name: 'n', count: 2, on: true, none: null, list: ['x', 'y'] })).toBe(
        part('name="file"', undefined, 'text') +
            part('name="name"', undefined, 'n') +
            part('name="count"', undefined, '2') +
            part('name="on"', undefined, 'true') +
            part('name="none"', undefined, 'null') +
            part('name="list"', undefined, 'x,y'),
    );
});

test('a file stream and bytes are sent with their content, also next to a File and a boolean', async () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'fi-files-'));
    try {
        const file = path.join(dir, 'notes.txt');
        fs.writeFileSync(file, 'streamed');
        expect(
            await sent(
                {
                    stream: fs.createReadStream(file),
                    buffer: Buffer.from('bytes'),
                    view: new Uint8Array([65, 66, 67]).subarray(1),
                    file: new FileClass(['in memory'], 'a "b"\n.txt', { type: 'text/plain' }),
                    empty: new Blob([]),
                },
                { on: true },
            ),
        ).toBe(
            part('name="stream"; filename="notes.txt"', 'text/plain', 'streamed') +
                part('name="buffer"', 'application/octet-stream', 'bytes') +
                part('name="view"', 'application/octet-stream', 'BC') +
                part('name="file"; filename="a %22b%22%0A.txt"', 'text/plain', 'in memory') +
                part('name="empty"; filename="blob"', 'application/octet-stream', '') +
                part('name="on"', undefined, 'true'),
        );
    } finally {
        fs.rmSync(dir, { recursive: true, force: true });
    }
});

test('an ArrayBuffer, a web stream and lists of files are sent with their content, one part for each file', async () => {
    const shared = new Uint8Array(new SharedArrayBuffer(3), 1);
    shared.set([67, 68]);
    const lists = {
        buffer: new Uint8Array([65, 66]).buffer,
        shared,
        files: [new FileClass(['1'], 'a.txt'), new Blob(['2']), Buffer.from('3')],
    };
    const listed =
        part('name="buffer"', 'application/octet-stream', 'AB') +
        part('name="shared"', 'application/octet-stream', 'CD') +
        part('name="files"; filename="a.txt"', 'application/octet-stream', '1') +
        part('name="files"; filename="blob"', 'application/octet-stream', '2') +
        part('name="files"', 'application/octet-stream', '3');
    expect(await sent(lists)).toBe(listed);
    bodies = [];
    expect(await sent({ ...lists, web: new Blob(['streamed']).stream() }, { text: 'one\ntwo' })).toBe(
        listed + part('name="web"', 'application/octet-stream', 'streamed') + part('name="text"', undefined, 'one\ntwo'),
    );
});

const file = () => new FileClass(['again'], 'a.txt');
const filePart = part('name="file"; filename="a.txt"', 'application/octet-stream', 'again');
const bytesPart = part('name="bytes"', 'application/octet-stream', 'again');

test.each([
    ['a File', () => ({ file: file() }), filePart],
    ['a Buffer', () => ({ bytes: Buffer.from('again') }), bytesPart],
    ['a Buffer and a File', () => ({ bytes: Buffer.from('again'), file: file() }), bytesPart + filePart],
])('%s is sent whole again on a retry and after a redirect', async (_name, files, form) => {
    for (const method of [HttpMethod.POST, HttpMethod.PUT]) {
        bodies = [];
        answers = [{ status: 503 }, { status: 307, headers: { location: '/moved' } }, { status: 200 }];
        await client.request({ method, url: '/up', files: files(), retry_attempts: 2, retry_delay: 1 });
        expect(bodies).toHaveLength(3);
        expect(new Set(bodies.map((body) => body.trimEnd()))).toEqual(new Set([`${form}--B--`]));
    }
});

test('a large Buffer is sent with its length, also after a redirect', async () => {
    answers = [{ status: 307, headers: { location: '/moved' } }, { status: 200 }];
    const large = Buffer.alloc(11 * 1024 * 1024, 'x');
    await client.request({ method: HttpMethod.POST, url: '/up', files: { bytes: large } });
    expect(bodies.map((body) => body.length > large.length)).toEqual([true, true]);
    expect(lengths.every((length) => Number(length) > large.length)).toBe(true);
});
