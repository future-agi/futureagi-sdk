/** What `request({ files, data })` of the HTTP client puts on the wire, for every kind of value it takes. */
import fs from 'node:fs';
import http from 'node:http';
import net, { type AddressInfo } from 'node:net';
import os from 'node:os';
import path from 'node:path';
import { Readable } from 'node:stream';
import { inspect } from 'node:util';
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

const megabyte = 1024 * 1024;

test.each<[string, (dir: string) => Record<string, unknown>]>([
    ['bytes', () => ({ bytes: Buffer.alloc(megabyte, 'content') })],
    ['bytes and a File', () => ({ bytes: Buffer.alloc(megabyte, 'content'), file: file() })],
    ['a web stream', () => ({ web: new Blob([Buffer.alloc(megabyte, 'content')]).stream() })],
    ['a file stream over the copy limit', (dir) => {
        fs.writeFileSync(path.join(dir, 'large.txt'), Buffer.alloc(12 * megabyte, 'content'));
        return { stream: fs.createReadStream(path.join(dir, 'large.txt')) };
    }],
    ['bytes and a stream that hangs', () => ({
        bytes: Buffer.alloc(megabyte, 'content'),
        stream: Readable.from((async function* () {
            yield Buffer.from('content');
            await new Promise((resolve) => setTimeout(resolve, 5000).unref());
        })()),
    })],
])('the error of a failed upload of %s has no content of it, whatever writes it', async (_name, files) => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'fi-files-'));
    // Reads nothing and never answers.
    const silent = net.createServer((socket) => socket.on('error', () => undefined));
    await new Promise<void>((resolve) => silent.listen(0, '127.0.0.1', resolve));
    try {
        client = new HttpClient({ baseUrl: `http://127.0.0.1:${(silent.address() as AddressInfo).port}`, timeout: 200 });
        const error: any = await client.request({ method: HttpMethod.POST, url: '/up', files: files(dir) }).then(
            () => undefined,
            (reason) => reason,
        );
        expect(error.code).toBe('ECONNABORTED');
        const inspected = inspect(error, { depth: 12, maxStringLength: Infinity });
        const written = [JSON.stringify(error), JSON.stringify(error.config.data), inspected];
        const bytes = Buffer.from('content');
        for (const text of written) {
            expect(text.length).toBeLessThan(100_000);
            for (const form of ['content'.repeat(2), [...bytes].join(','), bytes.toString('hex').replace(/..(?=.)/g, '$& ')]) {
                expect(text).not.toContain(form);
            }
        }
        // The size, or nothing at all where the client leaves every body out of its errors.
        expect(written[1]).toMatch(/^"\[(request body(, \d+ bytes)?|REDACTED)\]"$/);
    } finally {
        silent.close();
        fs.rmSync(dir, { recursive: true, force: true });
    }
});

/** A File as in jsdom: not a class of the platform, and in older versions only a FileReader reads it. */
class DomFile {
    readonly type = 'text/plain';
    readonly size: number;
    constructor(readonly text: string, readonly name: string) {
        this.size = text.length;
    }
    slice() {
        return this;
    }
}

class DomFileReader {
    result?: ArrayBuffer;
    onload?: () => void;
    readAsArrayBuffer(blob: DomFile) {
        this.result = new TextEncoder().encode(blob.text).buffer as ArrayBuffer;
        setImmediate(() => this.onload?.());
    }
}

test('uploads work where ReadableStream is missing and File is another class, as in a jsdom test', async () => {
    const globals = globalThis as any;
    const { ReadableStream: platformStream, FileReader: platformReader } = globals;
    delete globals.ReadableStream;
    globals.FileReader = DomFileReader;
    try {
        const files = {
            text: 'text',
            file: new FileClass(['1'], 'a.txt'),
            dom: new DomFile('2', 'b.txt'),
            list: [new DomFile('3', 'c.txt')],
            buffer: Buffer.from('4'),
        };
        const parts =
            part('name="text"', undefined, 'text') +
            part('name="file"; filename="a.txt"', 'application/octet-stream', '1') +
            part('name="dom"; filename="b.txt"', 'text/plain', '2') +
            part('name="list"; filename="c.txt"', 'text/plain', '3') +
            part('name="buffer"', 'application/octet-stream', '4');
        expect(await sent(files)).toBe(parts);
        bodies = [];
        // The stream of a polyfill is not one of the platform's class either.
        const chunks: unknown[] = ['5', new Uint8Array([54])];
        const read = async () => ({ done: chunks.length === 0, value: chunks.shift() });
        const web = { getReader: () => ({ read, cancel: async () => undefined }) };
        expect(await sent({ ...files, web })).toBe(parts + part('name="web"', 'application/octet-stream', '56'));
        bodies = [];
        expect(await sent({ text: 'text' })).toBe(part('name="text"', undefined, 'text'));
        bodies = [];
        expect(await sent({ dom: new DomFile('2', 'b.txt') })).toBe(part('name="dom"; filename="b.txt"', 'text/plain', '2'));
    } finally {
        globals.ReadableStream = platformStream;
        globals.FileReader = platformReader;
    }
});

test('a stream is sent with its content in a bundle for a worker, where form-data is the FormData of the platform', async () => {
    jest.resetModules();
    jest.doMock('form-data', () => FormData);
    try {
        const { HttpClient: BundledClient } = require('../api/auth');
        client = new BundledClient({ baseUrl: `http://127.0.0.1:${(server.address() as AddressInfo).port}`, timeout: 5000 });
        const files = { web: new Blob(['streamed']).stream(), file: new FileClass(['1'], 'a.txt') };
        expect(await sent(files, { on: true })).toBe(
            part('name="web"', 'application/octet-stream', 'streamed') +
                part('name="file"; filename="a.txt"', 'application/octet-stream', '1') +
                part('name="on"', undefined, 'true'),
        );
    } finally {
        jest.dontMock('form-data');
    }
});

test('a web stream that fails ends the upload with its error', async () => {
    const web = { getReader: () => ({ read: () => Promise.reject(new Error('source failed')), cancel: async () => undefined }) };
    await expect(client.request({ method: HttpMethod.POST, url: '/up', files: { web } })).rejects.toThrow('source failed');
    expect(bodies).toEqual([]);
});
