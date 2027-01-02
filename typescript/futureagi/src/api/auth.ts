import axios, { AxiosInstance, AxiosResponse, AxiosRequestConfig, AxiosError, AxiosAdapter, AxiosHeaders, CanceledError, InternalAxiosRequestConfig } from 'axios';
import FormDataNode from 'form-data';
import { PassThrough, pipeline, Readable } from 'node:stream';
import http from 'node:http';
import https from 'node:https';
import net from 'node:net';
import tls from 'node:tls';
import { randomUUID } from 'node:crypto';
import { BoundedExecutor } from '../utils/executor';
import { 
    MissingAuthError, 
    DatasetNotFoundError, 
    InvalidAuthError,
    RateLimitError,
    SDKException,
    ServerError,
    ServiceUnavailableError
} from '../utils/errors';
import { 
    AUTH_ENVVAR_NAME, 
    DEFAULT_SETTINGS, 
    get_base_url 
} from '../utils/constants';
import { refuseBlankBaseUrl } from '../utils/blank-base-url';
import { RequestConfig, HttpMethod, ModelProvider } from './types';
import { PACKAGE_USER_AGENT } from './user-agent';
import { carriesKey, isCredentialHeader, directHttpAgent, flattenHeaders, hasUserinfo, insecureHttpAllowed, insecureHttpCause, insecureHttpError, isLoopback, isTunnelRefusal, ownProxyAuthorization, plainHttpRoute, proxyFor, tlsSettingsOf, tunnelAgent } from '../utils/plain-http';

// The plain-http rule (see utils/plain-http) for the axios sender. A request is judged when it is sent: by the adapter
// (after every interceptor and transformRequest has run) and again by the agent when the Node request is created, so a
// key added by an interceptor or a transform is seen, and so is one added by an adapter wrapper that hands the request
// to the client's adapter or to axios's http adapter. A keyed plain-http request that is sent goes through axios's
// http adapter with the SDK's own agent and no proxy, in a request the SDK creates with `http.ClientRequest`. A keyed
// https request for which a proxy applies (the axios `proxy` option, or the proxy variables of the environment as axios
// reads them) is sent through that proxy only inside a CONNECT tunnel, with TLS to its host inside the tunnel: the
// axios http adapter (also in place of the axios fetch adapter) sends it with a tunnel agent of the SDK and no axios
// proxy. A proxy that the caller's own adapter sets later gets the request inside a CONNECT tunnel of axios. A keyed https
// request that would otherwise reach a proxy in absolute form (a key added after this judgement) is refused when Node
// creates it.
//
// Redirects are followed here, one hop at a time, whatever the adapter: each hop is judged again. A hop to the origin
// of the first request keeps its headers. A hop to any other origin (another host or port, or https to http) is sent
// without the key headers and axios `auth`; when it is plain http and the request carried a key, it is refused unless
// its host is loopback and the opt-in is set.

const JUDGED = Symbol('futureagi.plainHttp');
const HOP = Symbol('futureagi.redirectHop');

type Tagged = { [JUDGED]?: true };

/** What the hops of one request share: the origin of the first request and whether it carried a key, the redirects
 * left, and the caller's `validateStatus`, `transport`, `httpAgent`, `httpsAgent` and `proxy` (the direct and tunnel
 * routes replace those, and the other requests get a judging `transport` that wraps the caller's, for one hop only). */
interface HopState {
    origin: string;
    keyed: boolean;
    remaining: number;
    follow: boolean;
    validateStatus: InternalAxiosRequestConfig['validateStatus'];
    transport: unknown;
    httpAgent: unknown;
    httpsAgent: unknown;
    proxy: InternalAxiosRequestConfig['proxy'];
    /** The Proxy-Authorization the caller set on the first request (for the CONNECT of hops within its origin). */
    proxyAuthorization?: string;
}

type HopConfig = InternalAxiosRequestConfig & { [HOP]?: HopState };

const REDIRECT_STATUSES = new Set([300, 301, 302, 303, 307, 308]);
const DROPPED_ON_OTHER_ORIGIN = ['X-Api-Key', 'X-Secret-Key', 'Authorization', 'Proxy-Authorization', 'Cookie'];

/** The URL of the request as axios sends it (a protocol-relative url is read against the base). */
function requestUrl(config: InternalAxiosRequestConfig): string {
    let uri = axios.getUri(config);
    try {
        uri = new URL(uri, config.baseURL).href;
    } catch {
        /* judged as written */
    }
    return uri;
}

function originOf(url: string): string {
    try {
        return new URL(url).origin.toLowerCase();
    } catch {
        return url;
    }
}

/** The headers of the request that was sent: a Node `ClientRequest` or a fetch `Request`. */
function sentHeaders(request: unknown): Record<string, unknown> {
    const sent = request as { getHeaders?: () => Record<string, unknown>; headers?: unknown } | null | undefined;
    if (sent && typeof sent.getHeaders === 'function') {
        return sent.getHeaders();
    }
    return sent ? flattenHeaders([sent.headers]) : {};
}

/** Whether sent headers carry a key, leaving out a Proxy-Authorization equal to `ownProxyAuth`, the value axios builds
 * from the chosen proxy's own user name and password: that one is addressed to the proxy, not a key of the request. */
function carriesKeyFor(headers: Record<string, unknown>, ownProxyAuth: string | undefined): boolean {
    if (ownProxyAuth === undefined) {
        return carriesKey(headers);
    }
    const rest: Record<string, unknown> = {};
    for (const [name, value] of Object.entries(headers)) {
        const text = Array.isArray(value) ? value.join(',') : String(value ?? '');
        if (!(name.trim().toLowerCase() === 'proxy-authorization' && text === ownProxyAuth)) {
            rest[name] = value;
        }
    }
    return carriesKey(rest);
}

/** The Proxy-Authorization value axios builds for a request to `url` from its proxy's own auth, or `undefined`. */
function ownProxyAuthFor(url: string, configProxy: unknown): string | undefined {
    try {
        return ownProxyAuthorization(proxyFor(url, configProxy));
    } catch {
        return undefined;
    }
}

/** The most of a streamed body kept for a 307 or 308 hop when `maxBodyLength` is not set. */
const BODY_COPY_LIMIT = 10 * 1024 * 1024;

/** Streamed bodies that were sent on without a full copy: a 307 or 308 hop cannot send them again. */
const partialBodies = new WeakSet<object>();

/** Streamed bodies whose reading has started: a later attempt cannot send them again. */
const readSources = new WeakSet<object>();

/** Errors of a request that failed after a redirect hop: an earlier hop reached a server, so it may have been acted on. */
const failedAfterRedirect = new WeakSet<object>();

type StreamLike = {
    pipe?: unknown; on?: unknown; once?: unknown; removeListener?: unknown; resume?: () => void; pause?: () => void; destroy?: (error?: Error) => void;
    getHeaders?: () => Record<string, string>; readableEnded?: boolean; readableDidRead?: boolean; destroyed?: boolean; errored?: unknown;
    _released?: boolean;
};

/** Whether `data` is a Node stream (a `form-data` object included). */
function isStream(data: unknown): data is StreamLike {
    return !!data && typeof (data as StreamLike).pipe === 'function' && typeof (data as StreamLike).on === 'function';
}

/** Whether a stream body has been read (in full or in part), ended, destroyed or failed: it cannot be sent again. */
function bodyConsumed(data: unknown): boolean {
    if (!isStream(data)) {
        return false;
    }
    return !!(data.readableEnded || data.readableDidRead || data.destroyed || data.errored || data._released === true || partialBodies.has(data as object) || readSources.has(data as object));
}

// The values of an upload are told apart by their shape. The classes are not compared: jsdom has its own Blob and File
// and no ReadableStream, and a polyfill has its own classes too.

/** Whether `value` is a Blob or a File of any class. */
function isBlob(value: any): value is Blob & { name?: string } {
    return typeof value?.slice === 'function' && typeof value.size === 'number' && typeof value.type === 'string';
}

/** A web stream of any class as a Node stream (`Readable.fromWeb` takes only Node's own class). */
function nodeStream(source: any): Readable {
    const reader = source.getReader();
    return new Readable({
        read() {
            reader.read().then(
                ({ done, value }: any) => this.push(done ? null : typeof value === 'string' ? value : uploadValue(value)),
            ).catch((error: Error) => this.destroy(error));
        },
        destroy(error, callback) {
            reader.cancel(error).then(() => callback(error), () => callback(error));
        },
    });
}

/** The content of a Blob. The Blob of an older jsdom can be read only with a FileReader. */
async function blobBytes(blob: Blob): Promise<Buffer> {
    if (typeof blob.arrayBuffer === 'function') {
        return uploadValue(await blob.arrayBuffer());
    }
    return new Promise((resolve, reject) => {
        const reader = new (globalThis as any).FileReader();
        reader.onload = () => resolve(uploadValue(reader.result));
        reader.onerror = () => reject(reader.error);
        reader.readAsArrayBuffer(blob);
    });
}

async function streamBytes(stream: any): Promise<Buffer> {
    const chunks: Buffer[] = [];
    for await (const chunk of stream) {
        chunks.push(Buffer.from(chunk));
    }
    return Buffer.concat(chunks);
}

/** A value of an upload with all kinds of bytes as a Buffer and all kinds of streams as a Node stream. */
function uploadValue(value: any): any {
    if (typeof value?.getReader === 'function') {
        return nodeStream(value);
    }
    const kind = (object: unknown) => Object.prototype.toString.call(object).slice(8, -1);
    if (['ArrayBuffer', 'SharedArrayBuffer'].includes(kind(value))) {
        return uploadValue(new Uint8Array(value));
    }
    if (!ArrayBuffer.isView(value)) {
        return value;
    }
    const bytes = Buffer.from(value.buffer, value.byteOffset, value.byteLength);
    // Shared memory is copied: Node 18 can end the process when it is handed on.
    return kind(value.buffer) === 'SharedArrayBuffer' ? Buffer.from(bytes) : bytes;
}

/** The parts of a form: one for each field. A list of files is one part for each file, under the same name. */
function uploadParts(fields: Array<[string, any]>): Array<[string, any]> {
    return fields.flatMap(([key, value]) => {
        const items: any[] = (Array.isArray(value) ? value : [value]).map(uploadValue);
        const list = Array.isArray(value) && !items.some((item) => isStream(item) || Buffer.isBuffer(item) || isBlob(item));
        return list ? [[key, value]] : items.map((item): [string, any] => [key, item]);
    });
}

/** The line breaks of a form, as FormData sends them. */
const formText = (value: unknown): string => String(value).replace(/\r?\n|\r/g, '\r\n');

/** The platform's own FormData with these parts, or `undefined` when it cannot hold one of them. */
function platformForm(parts: Array<[string, any]>): FormData | undefined {
    const form = new FormData();
    for (const [key, value] of parts) {
        // Bytes would need a Blob, and outside Node a form sends a file name with that (empty or "blob").
        if (Buffer.isBuffer(value)) {
            return undefined;
        }
        form.append(key, value);
    }
    // A Blob of a class that is not the platform's is held as the text "[object Blob]".
    const held = Array.from((form as any).values());
    return parts.some(([, value], index) => isBlob(value) && typeof held[index] === 'string') ? undefined : form;
}

/** `body` that a logger writes as its size, not as its content: the error of a failed request holds it in its config. */
function loggedAsSize<T extends object>(body: T, size?: number): T {
    const value = () => `[request body${size === undefined ? '' : `, ${size} bytes`}]`;
    return Object.defineProperties(body, { toJSON: { value }, [Symbol.for('nodejs.util.inspect.custom')]: { value } });
}

/** A form in memory, in the format of the platform's FormData. */
async function encodedForm(parts: Array<[string, any]>): Promise<{ body: Buffer; headers: Record<string, string> }> {
    const boundary = `----futureagi-${randomUUID()}`;
    const quoted = (text: unknown) => `"${String(text).replace(/\n/g, '%0A').replace(/\r/g, '%0D').replace(/"/g, '%22')}"`;
    const chunks: Buffer[] = [];
    for (const [key, value] of parts) {
        const file = isBlob(value) ? `; filename=${quoted(value.name ?? 'blob')}` : '';
        const bytes = isBlob(value) ? await blobBytes(value) : isStream(value) ? await streamBytes(value) : Buffer.isBuffer(value) ? value : undefined;
        const type = bytes ? `\r\nContent-Type: ${String((isBlob(value) && value.type) ||'application/octet-stream').replace(/[\r\n]/g, '')}` : '';
        chunks.push(
            Buffer.from(`--${boundary}\r\nContent-Disposition: form-data; name=${quoted(key)}${file}${type}\r\n\r\n`),
            bytes ?? Buffer.from(formText(value)),
            Buffer.from('\r\n'),
        );
    }
    const body = Buffer.concat([...chunks, Buffer.from(`--${boundary}--\r\n`)]);
    return { body: loggedAsSize(body, body.length), headers: { 'Content-Type': `multipart/form-data; boundary=${boundary}` } };
}

/**
 * The multipart body of an upload, with its headers. A form without a stream can be sent again on a retry and after a
 * redirect: it is the platform's own FormData, or a Buffer when that cannot hold the values. A stream can be read only
 * once: a form with one is built with `form-data`. In a bundle for a worker or a browser `form-data` is the platform's
 * FormData, which cannot hold a stream: the stream is read into memory there.
 */
async function multipartBody(fields: Array<[string, any]>): Promise<{ body: unknown; headers: Record<string, string> }> {
    const parts = uploadParts(fields);
    const streams = parts.some(([, value]) => isStream(value));
    if (!streams || typeof FormDataNode.prototype.getHeaders !== 'function') {
        const body = streams ? undefined : platformForm(parts);
        return body ? { body, headers: { 'Content-Type': 'multipart/form-data' } } : encodedForm(parts);
    }
    const form = loggedAsSize(new FormDataNode());
    for (const [key, value] of parts) {
        if (isStream(value) || Buffer.isBuffer(value)) {
            form.append(key, value);
        } else if (isBlob(value)) {
            form.append(key, typeof value.stream === 'function' ? nodeStream(value.stream()) : await blobBytes(value), {
                filename: value.name ?? 'blob',
                contentType: value.type || 'application/octet-stream',
                knownLength: value.size,
            });
        } else {
            form.append(key, formText(value));
        }
    }
    return { body: form, headers: form.getHeaders() };
}

/** The error axios gives for a canceled request (its CanceledError takes the message and then the config). */
function canceled(config: InternalAxiosRequestConfig): Error {
    return new (CanceledError as unknown as new (message: string | undefined, config: unknown) => Error)(undefined, config);
}

/** The error axios gives for a body over `maxBodyLength` when it follows redirects (its follow-redirects code). */
function bodyTooLong(config: InternalAxiosRequestConfig): AxiosError {
    return new AxiosError('Request body larger than maxBodyLength limit', 'ERR_FR_MAX_BODY_LENGTH_EXCEEDED', config);
}

/**
 * A request body that is a Node stream (a `form-data` object included), read so that a 307 or 308 hop can send it
 * again; the `form-data` headers (its boundary) are set on the request first. Other bodies are returned as they are.
 * The copy holds at most `maxBodyLength` bytes, or 10 MB when that is not set: a body over a given `maxBodyLength` is
 * refused with code ERR_FR_MAX_BODY_LENGTH_EXCEEDED; a longer body without one is sent as a stream with no copy. A
 * stream that was already read is refused at once. Reading is bounded by the request's `timeout`, `signal` and
 * `cancelToken`; when one of them ends it, the source stream is destroyed.
 */
async function replayableBody(config: InternalAxiosRequestConfig): Promise<unknown> {
    const data = config.data;
    if (!isStream(data)) {
        return data;
    }
    if (typeof data.getHeaders === 'function') {
        config.headers.set(data.getHeaders());
    }
    if (bodyConsumed(data)) {
        throw new AxiosError('The request body stream was already read, so it cannot be sent.', AxiosError.ERR_BAD_REQUEST, config);
    }
    const explicit = typeof config.maxBodyLength === 'number' && config.maxBodyLength > -1;
    const limit = explicit ? (config.maxBodyLength as number) : BODY_COPY_LIMIT;
    const stream = data as unknown as NodeJS.ReadableStream & StreamLike;
    const chunks: Buffer[] = [];
    let size = 0;
    return new Promise<unknown>((resolve, reject) => {
        let timer: ReturnType<typeof setTimeout> | undefined;
        const signal = config.signal as AbortSignal | undefined;
        const token = config.cancelToken as { reason?: unknown; subscribe?(listener: (reason: unknown) => void): void; unsubscribe?(listener: (reason: unknown) => void): void } | undefined;
        const onData = (chunk: Buffer | string) => {
            const piece = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
            chunks.push(piece);
            size += piece.length;
            if (size <= limit) {
                return;
            }
            if (explicit) {
                lose(bodyTooLong(config));
                return;
            }
            // Over the copy limit: the rest of the body is passed on as it arrives, with no copy.
            cleanup();
            stream.pause?.();
            const rest = loggedAsSize(new PassThrough());
            for (const held of chunks) {
                rest.write(held);
            }
            chunks.length = 0;
            partialBodies.add(rest);
            // A source that fails or closes before its end ends the rest with that error, so the request settles.
            pipeline(stream as unknown as NodeJS.ReadableStream, rest, () => undefined);
            resolve(rest);
        };
        const onEnd = () => {
            cleanup();
            resolve(loggedAsSize(Buffer.concat(chunks), size));
        };
        const onError = (error: unknown) => {
            cleanup();
            reject(error);
        };
        const onClose = () => lose(new AxiosError('The request body stream closed before its end.', AxiosError.ERR_BAD_REQUEST, config));
        const onAbort = () => lose(canceled(config));
        const onCancel = (reason: unknown) => lose(reason || canceled(config));
        function cleanup() {
            if (timer !== undefined) {
                clearTimeout(timer);
            }
            stream.removeListener('data', onData);
            stream.removeListener('end', onEnd);
            stream.removeListener('error', onError);
            stream.removeListener('close', onClose);
            signal?.removeEventListener?.('abort', onAbort);
            token?.unsubscribe?.(onCancel);
        }
        function lose(error: unknown) {
            cleanup();
            stream.on('error', () => undefined);
            stream.destroy?.();
            reject(error);
        }
        if (signal?.aborted) {
            onAbort();
            return;
        }
        if (token?.reason) {
            onCancel(token.reason);
            return;
        }
        readSources.add(stream as object);
        stream.on('data', onData);
        stream.on('end', onEnd);
        stream.on('error', onError);
        stream.on('close', onClose);
        signal?.addEventListener?.('abort', onAbort, { once: true });
        token?.subscribe?.(onCancel);
        if (config.timeout) {
            const clarify = (config.transitional as { clarifyTimeoutError?: boolean } | undefined)?.clarifyTimeoutError;
            timer = setTimeout(
                () => lose(new AxiosError(config.timeoutErrorMessage || `timeout of ${config.timeout}ms exceeded`, clarify ? AxiosError.ETIMEDOUT : AxiosError.ECONNABORTED, config)),
                config.timeout,
            );
        }
        stream.resume?.();
    });
}

/** Let go of the body of a redirect response that is not passed on. */
function discardBody(data: unknown): void {
    const body = data as { destroy?: () => void; cancel?: () => Promise<void> } | null | undefined;
    if (body && typeof body.destroy === 'function') {
        body.destroy();
    } else if (body && typeof body.cancel === 'function') {
        body.cancel().catch(() => undefined);
    }
}

/** A request target in absolute form (`scheme://host/path`), as axios writes it for a request to a proxy. */
const ABSOLUTE_FORM = /^[a-z][a-z0-9+.-]*:\/\//i;

/** A transport for the axios http adapter that creates the request with `http.ClientRequest` and `agent`, so a
 * process-wide wrapper of `http.request` or `https.request` does not pick its agent, and refuses it when its agent is
 * not `agent` or when it is addressed to a proxy. */
function agentTransport(agent: http.Agent, how: string, timeout?: number): { request(options: http.RequestOptions, callback: (response: http.IncomingMessage) => void): http.ClientRequest } {
    return {
        request(options, callback) {
            // A request in absolute form is addressed to a proxy: one that an adapter function set after the request was judged.
            // For an https address axios sets a tunnel agent for such a proxy; `agent` takes its place.
            if (ABSOLUTE_FORM.test(String(options.path ?? ''))) {
                throw insecureHttpError(`The request to ${originOf(String(options.path))} cannot be sent ${how}: it is addressed to a proxy set after the client read the request.`);
            }
            // `timeout` also bounds the wait for a connection (a proxy tunnel included), before axios's own timer starts.
            const request = new http.ClientRequest({ ...options, agent, ...(timeout ? { timeout } : {}) }, callback);
            if ((request as unknown as { agent?: unknown }).agent !== agent) {
                request.on('error', () => undefined); // the refusal below is the outcome; a late socket error is not
                request.destroy();
                throw insecureHttpError(`The request to ${options.hostname || options.host} cannot be sent ${how}: the HTTP agent was replaced.`);
            }
            return request;
        },
    };
}

/** The config of the next hop of a redirect, or the refusal. */
function nextHop(config: HopConfig, state: HopState, response: AxiosResponse, keyed: boolean, allowInsecureHttp: unknown): HopConfig {
    const from = requestUrl(config);
    const target = new URL(String(response.headers.location), from);
    const headers = new AxiosHeaders(config.headers);
    let method = (config.method || 'get').toLowerCase();
    let data = config.data;
    if ((response.status === 303 && method !== 'head') || ((response.status === 301 || response.status === 302) && method === 'post')) {
        method = 'get';
        data = undefined;
        headers.delete('Content-Type');
        headers.delete('Content-Length');
    }
    const otherOrigin = originOf(target.href) !== state.origin;
    const carried = otherOrigin && (state.keyed || keyed || carriesKeyFor(sentHeaders(response.request), ownProxyAuthFor(from, state.proxy)) || config.auth != null || hasUserinfo(from));
    // The body of a request that carried a key may hold one too (a provider key, for example): a hop to another origin
    // that keeps the body (a 307 or 308, a 300, or a 301 or 302 of a method other than POST) is not followed.
    if (carried && data !== undefined && data !== null && data !== '') {
        throw insecureHttpError(`The redirect to ${target.host} was not followed: it would send the body of a request that carries credentials to another origin.`);
    }
    if (data !== undefined && isStream(data)) {
        throw bodyTooLong(config); // a streamed body over the copy limit cannot be sent again
    }
    let auth = config.auth;
    if (otherOrigin) {
        if (carried && target.protocol === 'http:' && !(isLoopback(target) && insecureHttpAllowed(allowInsecureHttp))) {
            throw insecureHttpError(`The redirect to ${target.host} was not followed: it leaves ${state.origin} for plain http with credentials.`);
        }
        for (const name of DROPPED_ON_OTHER_ORIGIN) {
            headers.delete(name);
        }
        for (const name of Object.keys(headers.toJSON())) {
            if (isCredentialHeader(name)) {
                headers.delete(name);
            }
        }
        auth = undefined;
    }
    return {
        ...config,
        url: target.href,
        baseURL: undefined,
        params: undefined,
        method,
        data,
        auth,
        headers,
        transport: state.transport,
        httpAgent: state.httpAgent,
        httpsAgent: state.httpsAgent,
        proxy: state.proxy,
        [HOP]: { ...state, keyed: state.keyed || keyed, remaining: state.remaining - 1 },
    };
}

/** A response the redirect loop hands back, settled the way the caller's `validateStatus` asks. */
function settled(response: AxiosResponse, state: HopState): AxiosResponse {
    const status = response.status;
    if (!status || !state.validateStatus || state.validateStatus(status)) {
        return response;
    }
    throw new AxiosError(
        'Request failed with status code ' + status,
        [AxiosError.ERR_BAD_REQUEST, AxiosError.ERR_BAD_RESPONSE][Math.floor(status / 100) - 4],
        response.config,
        response.request,
        response,
    );
}

/** `inner` judged when it is called: refused, sent directly through the http adapter, or handed to `inner`; and a
 * redirect followed hop by hop as described above. */
function judgedAdapter(inner: InternalAxiosRequestConfig['adapter'], allowInsecureHttp: unknown): AxiosAdapter {
    if (typeof inner === 'function' && (inner as Tagged)[JUDGED]) {
        return inner;
    }
    const adapter: AxiosAdapter & Tagged = async (config: HopConfig) => {
        // Headers in `fetchOptions` replace the request headers in the axios fetch adapter: they are read as request
        // headers here (a name in both takes the `fetchOptions` value), so every credential in them is judged.
        const fetchHeaders = (config.fetchOptions as { headers?: unknown } | undefined)?.headers;
        if (fetchHeaders !== undefined && fetchHeaders !== null) {
            config.headers = AxiosHeaders.from(config.headers);
            config.headers.set(flattenHeaders([fetchHeaders]), true);
            const { headers: _folded, ...fetchOptions } = config.fetchOptions as Record<string, unknown>;
            config.fetchOptions = fetchOptions;
        }
        const url = requestUrl(config);
        const keyed = carriesKey(flattenHeaders([config.headers], config.method || 'get')) || config.auth != null || hasUserinfo(url);
        const route = plainHttpRoute(url, keyed, allowInsecureHttp);
        const callerRedirect = (config.fetchOptions as { redirect?: unknown } | undefined)?.redirect;
        const first = config[HOP] === undefined;
        const state: HopState = config[HOP] || {
            origin: originOf(url),
            keyed,
            remaining: config.maxRedirects ?? 21,
            follow: config.maxRedirects !== 0 && callerRedirect !== 'manual' && callerRedirect !== 'error',
            validateStatus: config.validateStatus,
            transport: (config as { transport?: unknown }).transport,
            httpAgent: config.httpAgent,
            httpsAgent: config.httpsAgent,
            proxy: config.proxy,
        };
        if (first && state.follow && !['get', 'head'].includes((config.method || 'get').toLowerCase())) {
            config.data = await replayableBody(config);
        }
        // The redirect is answered here, not by follow-redirects or by fetch.
        config.maxRedirects = 0;
        config.beforeRedirect = undefined;
        if (callerRedirect !== 'error') {
            config.fetchOptions = { ...config.fetchOptions, redirect: 'manual' };
        }
        config.validateStatus = (status: number) => REDIRECT_STATUSES.has(status) || !state.validateStatus || state.validateStatus(status);
        let send: AxiosAdapter;
        // A keyed https request for which a proxy applies (as the axios http adapter chooses it) goes to that proxy only
        // as CONNECT, with TLS to its host inside the tunnel. (A keyed plain-http request that is sent goes directly.)
        // axios sends a request with `socketPath` to that socket, with no proxy.
        // Every hop of a request that started keyed goes the same way, also once its key headers are dropped.
        const proxy = (keyed || state.keyed) && route !== 'direct' && /^https:/i.test(url) && !config.socketPath ? proxyFor(url, state.proxy) : null;
        if (proxy !== null) {
            // A Proxy-Authorization the caller set is for the proxy: it goes on the CONNECT (when the proxy has no user
            // name and password of its own), and not inside the tunnel to the host.
            config.headers = AxiosHeaders.from(config.headers);
            const callerProxyAuth =
                Object.entries(flattenHeaders([config.headers])).find(([name]) => name.trim().toLowerCase() === 'proxy-authorization')?.[1] ??
                (originOf(url) === state.origin ? state.proxyAuthorization : undefined);
            config.headers.delete('Proxy-Authorization');
            if (first) {
                state.proxyAuthorization = callerProxyAuth;
            }
            if (proxy.auth === undefined && callerProxyAuth !== undefined && callerProxyAuth.trim() !== '') {
                proxy.authorization = callerProxyAuth;
            }
            const settings = tlsSettingsOf(state.httpsAgent);
            const agent = tunnelAgent({ http, https, net, tls }, proxy, true, settings, settings ? (state.httpsAgent as object) : undefined);
            config.proxy = false;
            config.httpAgent = agent;
            config.httpsAgent = agent;
            (config as { transport?: unknown }).transport = agentTransport(agent, 'through the proxy tunnel', config.timeout);
            // The axios fetch adapter does not take an agent: the request goes through the http adapter instead.
            const chosen = axios.getAdapter(inner || axios.defaults.adapter);
            send = chosen === axios.getAdapter('fetch') ? axios.getAdapter('http') : chosen;
        } else if (route === 'direct') {
            // No proxy is on this route: a Proxy-Authorization the caller or an interceptor set does not go to the host.
            config.headers = AxiosHeaders.from(config.headers);
            config.headers.delete('Proxy-Authorization');
            const agent = directHttpAgent(http);
            config.proxy = false;
            config.httpAgent = agent;
            (config as { transport?: unknown }).transport = agentTransport(agent, 'directly over plain http');
            send = axios.getAdapter('http');
        } else {
            // A key or a proxy added after this point (by an adapter function of the caller's) is read again when the
            // request is created, on the agent that sends it, so a keyed request (or a hop of one) that would reach a
            // proxy chosen there outside a tunnel is refused. The agents stay as the caller set them: axios reads them and
            // `transport` after the adapter function has run, so an agent that the function sets is the one that sends
            // the request, and it is the one judged.
            (config as { transport?: unknown }).transport = judgedTransport((config as { transport?: unknown }).transport, allowInsecureHttp, keyed || state.keyed);
            send = axios.getAdapter(inner || axios.defaults.adapter);
        }
        const response = await send(config);
        if (!state.follow || !REDIRECT_STATUSES.has(response.status) || !response.headers?.location) {
            return settled(response, state);
        }
        if (state.remaining <= 0) {
            throw new AxiosError('Maximum number of redirects exceeded', 'ERR_FR_TOO_MANY_REDIRECTS', config, response.request, response);
        }
        discardBody(response.data);
        try {
            return await adapter(nextHop(config, state, response, keyed, allowInsecureHttp));
        } catch (error) {
            // This hop reached a server: whatever fails after it, the request may have been acted on.
            if (error !== null && (typeof error === 'object' || typeof error === 'function')) {
                failedAfterRedirect.add(error as object);
            }
            throw error;
        }
    };
    adapter[JUDGED] = true;
    return adapter;
}

type AgentInternals = http.Agent & Tagged & { addRequest(request: http.ClientRequest, options: Record<string, unknown>): void };
type RequestInternals = http.ClientRequest & { _header?: string | null; onSocket(socket: unknown, error?: Error): void };
type Transport = { request(options: http.RequestOptions, callback?: (response: http.IncomingMessage) => void): http.ClientRequest };

/** The `transport` of the caller's that a judging transport wraps (`undefined`: none). */
const callerTransports = new WeakMap<object, Transport | undefined>();

/** A transport for the axios http adapter that creates each request with the agent axios chose for it, read by
 * `judgedAgent` for that request only: the caller's `httpsAgent` for a request that goes over TLS (to its host or to an
 * https proxy) and `httpAgent` for the others, as the config holds them when axios reads them, else the global agent of
 * that protocol (a fresh agent of it for `agent: false`). The request is created by `callerTransport` when it is given,
 * else by `https` or `http` as axios chooses them. `chainKeyed`: see `judgedAgent`. */
function judgedTransport(callerTransport: unknown, allowInsecureHttp: unknown, chainKeyed: boolean): Transport {
    const own = (callerTransport !== null && typeof callerTransport === 'object' && callerTransports.has(callerTransport)
        ? callerTransports.get(callerTransport)
        : callerTransport) as Transport | undefined;
    const transport: Transport = {
        request(options, callback) {
            const secure = /https:?/.test(String(options.protocol ?? ''));
            const protocolModule = secure ? https : http;
            const given = options.agent as http.Agent | false | null | undefined;
            const chosen = given === undefined || given === null ? protocolModule.globalAgent : given === false ? new protocolModule.Agent() : given;
            const agent = typeof (chosen as Partial<AgentInternals>).addRequest === 'function' ? judgedAgent(chosen, allowInsecureHttp, secure, chainKeyed) : chosen;
            return (own ?? protocolModule).request({ ...options, agent }, callback);
        },
    };
    callerTransports.set(transport, own);
    return transport;
}

/** `inner` with the request judged when Node creates it: its headers then hold every key, including the Authorization
 * made from axios `auth` or a user name in the URL. A keyed plain-http request is refused (no connection is made) or
 * handed to the direct agent; a keyed request for an https address that would reach a proxy outside a tunnel (in
 * absolute form) is refused; any other request goes to `inner` as it is. `secure`: `inner` makes TLS connections.
 * Other functions read through the wrapper run with `inner` as `this`, so methods with private fields keep working.
 * A Proxy-Authorization on a request in absolute form is addressed to the proxy it goes to, and is not read as a key.
 * `chainKeyed`: the request is a hop of a keyed request, so in absolute form it counts as keyed. */
function judgedAgent(inner: http.Agent, allowInsecureHttp: unknown, secure = false, chainKeyed = false): http.Agent {
    if ((inner as AgentInternals)[JUDGED]) {
        return inner;
    }
    return new Proxy(inner as AgentInternals, {
        get(target, name) {
            if (name === JUDGED) {
                return true;
            }
            if (name === 'addRequest') {
                return (request: RequestInternals, options: Record<string, unknown>) => {
                    const absolute = ABSOLUTE_FORM.test(request.path);
                    const headers = request.getHeaders();
                    const judged = absolute ? Object.fromEntries(Object.entries(headers).filter(([name]) => name.trim().toLowerCase() !== 'proxy-authorization')) : headers;
                    if (!carriesKey(judged) && !(absolute && chainKeyed)) {
                        return target.addRequest(request, options);
                    }
                    if (absolute && !/^http:/i.test(request.path)) {
                        return request.onSocket(null, insecureHttpError(`The request to ${originOf(request.path)} was not sent: it carries credentials and would reach a proxy outside a CONNECT tunnel.`));
                    }
                    if (!absolute && secure) {
                        return target.addRequest(request, options);
                    }
                    const host = String(options.host || options.hostname || 'localhost');
                    const url = absolute ? request.path : `http://${host.includes(':') && !host.startsWith('[') ? `[${host}]` : host}:${options.port || 80}${request.path}`;
                    let route: string;
                    try {
                        route = plainHttpRoute(url, true, allowInsecureHttp);
                    } catch (error) {
                        return request.onSocket(null, error as Error);
                    }
                    if (route !== 'direct') {
                        return target.addRequest(request, options);
                    }
                    if (request._header) {
                        return request.onSocket(null, insecureHttpError(`The request to ${new URL(url).host} cannot be sent directly over plain http.`));
                    }
                    const destination = new URL(url);
                    const hostname = destination.hostname.replace(/^\[|\]$/g, '');
                    request.path = destination.pathname + destination.search;
                    request.removeHeader('proxy-authorization');
                    return (directHttpAgent(http) as AgentInternals).addRequest(request, { ...options, host: hostname, hostname, port: Number(destination.port) || 80, path: request.path });
                };
            }
            const value: unknown = Reflect.get(target, name, target);
            return typeof value === 'function' && name !== 'constructor' ? value.bind(target) : value;
        },
    });
}

/** Error codes of a request that is refused rather than failed: sending it again gives the same answer. */
const NOT_RETRIED = new Set([
    AxiosError.ERR_BAD_REQUEST, AxiosError.ERR_BAD_OPTION, AxiosError.ERR_BAD_OPTION_VALUE, AxiosError.ERR_CANCELED, AxiosError.ERR_INVALID_URL,
    'ERR_FR_MAX_BODY_LENGTH_EXCEEDED', 'ERR_FR_TOO_MANY_REDIRECTS', 'ERR_TLS_CERT_ALTNAME_INVALID', 'DEPTH_ZERO_SELF_SIGNED_CERT',
    'SELF_SIGNED_CERT_IN_CHAIN', 'UNABLE_TO_VERIFY_LEAF_SIGNATURE', 'UNABLE_TO_GET_ISSUER_CERT', 'UNABLE_TO_GET_ISSUER_CERT_LOCALLY',
    'CERT_HAS_EXPIRED', 'CERT_NOT_YET_VALID', 'CERT_REVOKED', 'CERT_UNTRUSTED', 'CERT_REJECTED', 'CERT_SIGNATURE_FAILURE',
    'HOSTNAME_MISMATCH', 'ERR_SSL_WRONG_VERSION_NUMBER',
]);

/** Whether an error without an HTTP response is a refusal (see `NOT_RETRIED`, and a proxy's refusal of a tunnel). */
function notRetried(error: AxiosError): boolean {
    return (error.code !== undefined && NOT_RETRIED.has(error.code)) || isTunnelRefusal(error);
}

/** Methods that `HttpClient.request` may send again after any failure: sending one twice has the effect of sending it once. */
const IDEMPOTENT_METHODS = new Set(['GET', 'HEAD', 'OPTIONS', 'PUT', 'DELETE']);

/** Error codes of a connection that failed before any byte of the request was written: the name lookup failed, or the
 * host refused the connection. A timeout is not one of them: axios has one timer for the connection and the answer. */
const NEVER_SENT = new Set(['ECONNREFUSED', 'ENOTFOUND', 'EAI_AGAIN']);

/** Whether a failed request provably never reached a server: an axios error with no response, with a code of
 * `NEVER_SENT`, on the first hop (not after a redirect). Any other failure may have been received and acted on. */
function provablyUnsent(error: unknown): boolean {
    return (
        error instanceof AxiosError &&
        !error.response &&
        !failedAfterRedirect.has(error) &&
        error.code !== undefined &&
        NEVER_SENT.has(error.code)
    );
}

/** The number of attempts: `value` when it is a number (0 or less is one attempt), else `fallback`. */
function attemptsOf(value: unknown, fallback: number): number {
    return typeof value === 'number' && Number.isFinite(value) ? Math.max(1, Math.floor(value)) : fallback;
}

/** Whether the server refused the request itself, so the same request gets the same answer: a 4xx but for the ones
 * that ask to come back later. */
function isRefusal(status: number): boolean {
    return status >= 400 && status < 500 && status !== 408 && status !== 425 && status !== 429;
}

/** Whether a successful answer is an HTML page: the base URL is that of a website, for example of the app. An answer
 * that only has the content type of one, as a gateway may give JSON or an empty body, is not. */
function isWebPage(response: AxiosResponse): boolean {
    return (
        response.status >= 200 &&
        response.status < 300 &&
        typeof response.data === 'string' &&
        response.data.trimStart().startsWith('<') &&
        /^\s*text\/html/i.test(String(getHeaderCaseInsensitive(response.headers, 'content-type') ?? ''))
    );
}

/**
 * @internal
 * The reason the server gives in an error response, without the credentials the request carried; '' when it gives none
 * (an HTML page, as a proxy answers with, is not a reason). `fields` are the parts of the body to look in, in order.
 */
export function responseReason(
    response: AxiosResponse | undefined,
    fields: readonly string[] = ['message', 'detail', 'error', 'result'],
): string {
    let data: any = response?.data;
    if (typeof data === 'string' && /^\s*[{[]/.test(data)) {
        try {
            data = JSON.parse(data); // a request for text, such as a CSV export, gets its error as text too
        } catch {
            /* not JSON: the text itself */
        }
    }
    let reason = '';
    if (typeof data === 'string') {
        reason = data.trimStart().startsWith('<') ? '' : data.trim();
    } else if (data) {
        const stated = fields.map(field => data[field]).find(Boolean) || (Object.keys(data).length ? data : '');
        try {
            reason = typeof stated === 'string' ? stated : JSON.stringify(stated) ?? '';
        } catch {
            /* a body that cannot be written as text */
        }
    }
    for (const secret of sentSecrets(flattenHeaders([response?.config?.headers]))) {
        reason = reason.split(secret).join('[REDACTED]');
    }
    // What follows "Bearer" is a token when it has a digit or is long, else a word of the sentence.
    return reason.replace(/\b(Bearer\s+)(?=\S*\d|\S{16})\S+/gi, '$1[REDACTED]');
}

const PLAIN_WORDS = /^[a-z]{1,12}(?:[-_ ][a-z]{1,12})*$/i;
/** The header is the credential itself, and does not only tell something about one, as X-Auth-Mode does. */
const IS_CREDENTIAL = /(?:key|secret|token|passw\w*|credentials?|auth\w*|session|cookie|id)$/i;

/** The credentials in these request headers and their parts, such as the token of "Bearer <token>", longest first. */
function sentSecrets(headers: Record<string, string>): string[] {
    const secrets = new Set<string>();
    for (const [name, value] of Object.entries(headers)) {
        if (!isCredentialHeader(name)) continue;
        if (IS_CREDENTIAL.test(name.trim()) || !PLAIN_WORDS.test(value.trim())) secrets.add(value.trim());
        for (const part of value.split(/[\s;,=]+/)) {
            if (!PLAIN_WORDS.test(part)) secrets.add(part);
        }
    }
    return [...secrets].filter(secret => secret.length >= 8).sort((a, b) => b.length - a.length);
}

/**
 * @internal
 * The error of a 401 or 403 with the server's reason. A 401 is about the keys, for example an expired one, so the
 * general advice to check them follows the reason.
 */
export function authError(response: AxiosResponse): InvalidAuthError {
    const reason = responseReason(response);
    if (response.status !== 401 || !reason) return new InvalidAuthError(reason);
    return new InvalidAuthError(`${reason.replace(/[.\s]+$/, '')}. ${new InvalidAuthError().message}`);
}

/**
 * Generic response handler for parsing and validating HTTP responses
 */
export abstract class ResponseHandler<T = any, U = any> {
    /**
     * Parse the response into the expected type
     */
    static parse<T, U>(response: AxiosResponse, handlerClass: typeof ResponseHandler): T | U {
        if (!response || response.status < 200 || response.status >= 300) {
            handlerClass._handleError(response);
        }
        return handlerClass._parseSuccess(response);
    }

    /**
     * Parse successful response - to be implemented by subclasses
     */
    public static _parseSuccess(response: AxiosResponse): any {
        throw new Error("Method '_parseSuccess' must be implemented by subclass.");
    }

    /**
     * Handle error responses - to be implemented by subclasses
     */
    public static _handleError(response: AxiosResponse): never {
        const status = response?.status || 500;
        let message = responseReason(response);

        if (!message) {
            const url = response?.config?.url ? ` – ${response.config.url}` : '';
            message = (response?.statusText && response.statusText.trim().length > 0)
                ? response.statusText
                : `HTTP ${status}${url}`;
        }

        switch (status) {
            case 401:
            case 403:
                throw authError(response);
            case 404:
                throw new DatasetNotFoundError(message);
            case 429:
                throw new RateLimitError(message);
            case 503:
                throw new ServiceUnavailableError(message);
            case 500:
            case 502:
            case 504:
                throw new ServerError(message);
            default:
                throw new SDKException(`HTTP ${status}: ${message}`);
        }
    }
}

/**
 * Configuration options for HttpClient
 */
export interface HttpClientConfig {
    baseUrl?: string;
    defaultHeaders?: Record<string, string>;
    timeout?: number;
    maxQueue?: number;
    maxWorkers?: number;
    retryAttempts?: number;
    retryDelay?: number;
    /** Send keyed requests over plain http to hosts that are not loopback (also FI_ALLOW_INSECURE_HTTP=1). */
    allowInsecureHttp?: boolean;
    /** Default User-Agent header when defaultHeaders does not already set one. */
    userAgent?: string;
}

/**
 * Base HTTP client with improved request handling, connection pooling, and async execution
 */
const MAX_RETRY_AFTER_MS = 60_000;

/**
 * @internal
 * Compute retry delay in milliseconds.
 * Honors a valid Retry-After header (seconds or HTTP-date, capped at maxRetryAfterMs)
 * when present; otherwise uses exponential backoff with bounded jitter ([0.75x, 1.25x]).
 */
export function computeRetryDelayMs(
    attempt: number,
    baseDelayMs: number,
    retryAfterHeader?: unknown,
    maxRetryAfterMs: number = MAX_RETRY_AFTER_MS,
    randomFn: () => number = Math.random
): number {
    if (retryAfterHeader !== undefined && retryAfterHeader !== null) {
        const raw = Array.isArray(retryAfterHeader) ? retryAfterHeader[0] : retryAfterHeader;
        const text = String(raw).trim();
        if (text.length > 0) {
            if (/^\d+(\.\d+)?$/.test(text)) {
                const seconds = Number(text);
                if (Number.isFinite(seconds) && seconds >= 0) {
                    return Math.min(Math.round(seconds * 1000), maxRetryAfterMs);
                }
            } else {
                const parsedMs = Date.parse(text);
                if (!Number.isNaN(parsedMs)) {
                    const deltaMs = Math.max(0, parsedMs - Date.now());
                    return Math.min(deltaMs, maxRetryAfterMs);
                }
            }
        }
    }
    const expMs = baseDelayMs * Math.pow(2, attempt);
    const jitterFactor = 0.75 + 0.5 * randomFn();
    return Math.max(0, Math.round(expMs * jitterFactor));
}

function getHeaderCaseInsensitive(headers: unknown, name: string): unknown {
    if (!headers || typeof headers !== 'object') {
        return undefined;
    }
    if (typeof (headers as { get?: unknown }).get === 'function') {
        const value = (headers as { get: (headerName: string) => unknown }).get(name);
        if (value !== undefined && value !== null) {
            return value;
        }
    }
    const target = name.toLowerCase();
    for (const [key, value] of Object.entries(headers as Record<string, unknown>)) {
        if (key.toLowerCase() === target) {
            return value;
        }
    }
    return undefined;
}

export class HttpClient {
    protected readonly _baseUrl: string;
    protected readonly _axiosInstance: AxiosInstance;
    protected readonly _executor: BoundedExecutor;
    protected readonly _defaultTimeout: number;
    protected readonly _defaultRetryAttempts: number;
    protected readonly _defaultRetryDelay: number;

    constructor(config: HttpClientConfig = {}) {
        this._baseUrl = (config.baseUrl || get_base_url()).replace(/\/$/, '');
        this._defaultTimeout = config.timeout || DEFAULT_SETTINGS.TIMEOUT;
        this._defaultRetryAttempts = attemptsOf(config.retryAttempts, 3);
        this._defaultRetryDelay = config.retryDelay || 1000;

        const callerHeaders = config.defaultHeaders ?? {};
        const hasUserAgent = Object.keys(callerHeaders).some(
            (key) => key.toLowerCase() === 'user-agent'
        );

        // Create axios instance with default configuration
        this._axiosInstance = axios.create({
            baseURL: this._baseUrl,
            timeout: this._defaultTimeout,
            headers: {
                'Content-Type': 'application/json',
                ...(hasUserAgent ? {} : { 'User-Agent': config.userAgent || PACKAGE_USER_AGENT }),
                ...callerHeaders,
            },
            // Enable connection pooling
            maxRedirects: 5,
            validateStatus: () => true, // Handle all status codes manually
        });

        // Create bounded executor for managing concurrent requests
        this._executor = new BoundedExecutor(
            config.maxQueue || DEFAULT_SETTINGS.MAX_QUEUE,
            config.maxWorkers || DEFAULT_SETTINGS.MAX_WORKERS
        );

        this._setupInterceptors(config.allowInsecureHttp);
    }

    /**
     * Setup request and response interceptors
     */
    private _setupInterceptors(allowInsecureHttp?: boolean): void {
        this._axiosInstance.defaults.adapter = judgedAdapter(this._axiosInstance.defaults.adapter, allowInsecureHttp);
        // Request interceptor for logging and debugging
        this._axiosInstance.interceptors.request.use(
            (config) => {
                // An adapter given for this request is judged as well; the last transform covers one set after this point.
                config.adapter = judgedAdapter(config.adapter, allowInsecureHttp);
                const transforms = config.transformRequest === undefined ? [] : Array.isArray(config.transformRequest) ? config.transformRequest : [config.transformRequest];
                config.transformRequest = [
                    ...transforms,
                    function judgedAtSend(this: InternalAxiosRequestConfig, data: unknown) {
                        this.adapter = judgedAdapter(this.adapter, allowInsecureHttp);
                        return data;
                    },
                ];
                // Add request timestamp for performance monitoring
                (config as any).startTime = Date.now();
                return config;
            },
            (error) => Promise.reject(error)
        );

        // Response interceptor for logging and performance monitoring
        this._axiosInstance.interceptors.response.use(
            (response) => {
                const duration = Date.now() - ((response.config as any).startTime || 0);
                // Could add logging here for production monitoring
                return response;
            },
            (error) => Promise.reject(error)
        );
    }

    /**
     * Make an HTTP request with retries and response handling
     */
    async request<T = any>(
        config: RequestConfig, 
        responseHandler?: typeof ResponseHandler
    ): Promise<T | AxiosResponse> {
        if (!config.url?.includes('://')) refuseBlankBaseUrl(this._baseUrl); // a whole address needs no base URL
        const requestConfig: AxiosRequestConfig = {
            method: config.method,
            url: config.url,
            headers: config.headers,
            params: config.params,
            data: config.json || config.data,
            timeout: config.timeout || this._defaultTimeout,
            ...(config.responseType ? { responseType: config.responseType } : {}),
        };

        // Handle file uploads
        if (config.files && Object.keys(config.files).length > 0) {
            const multipart = await multipartBody([...Object.entries(config.files), ...Object.entries(config.data || {})]);
            requestConfig.data = multipart.body;
            requestConfig.headers = {
                ...requestConfig.headers,
                ...multipart.headers,
            };
        }

        const explicitRetryOptIn = config.retry_attempts !== undefined && config.retry_attempts > 1;
        // retry_attempts is the number of attempts: 0 (or less) is one attempt, and an unset value takes the client's.
        const retryAttempts = attemptsOf(config.retry_attempts, this._defaultRetryAttempts);
        const retryDelay = config.retry_delay || this._defaultRetryDelay;
        // A request whose method is not GET, HEAD, OPTIONS, PUT or DELETE (POST, PATCH) may start work that the server
        // finishes, and bills, after the client gave up on it: it is sent again only when it provably never reached a
        // server (see `provablyUnsent`). Idempotent methods are retried as before.
        const idempotent = IDEMPOTENT_METHODS.has(String(requestConfig.method || 'GET').toUpperCase());

        // Execute request with bounded concurrency
        return this._executor.submit(async () => {
            for (let attempt = 0; attempt < retryAttempts; attempt++) {
                let response: AxiosResponse;
                let lastResponse: AxiosResponse | undefined;
                try {
                    response = await this._axiosInstance.request(requestConfig);
                    lastResponse = response;

                    if ((idempotent || explicitRetryOptIn) && !isRefusal(response.status) && !isWebPage(response)) {
                        return this._settleResponse<T>(response, responseHandler);
                    }
                } catch (error) {
                    // Don't retry certain errors
                    const refusal = insecureHttpCause(error); // also when an HTTP library wrapped it
                    if (refusal) {
                        throw refusal;
                    }
                    if (error instanceof DatasetNotFoundError || 
                        error instanceof InvalidAuthError ||
                        (error instanceof AxiosError && error.response?.status === 401)) {
                        sanitizeAxiosError(error);
                        throw error;
                    }

                    // A request that got no HTTP response keeps its own error and code; a refusal is not sent again.
                    const unanswered = error instanceof AxiosError && !error.response;
                    if (error instanceof AxiosError && (unanswered || error.code === 'ERR_FR_TOO_MANY_REDIRECTS') && notRetried(error)) {
                        sanitizeAxiosError(error);
                        throw error;
                    }

                    // Last attempt, a streamed body that was read and cannot be sent again, or a request that is not
                    // idempotent and may have reached a server - throw the error
                    if (attempt === retryAttempts - 1 || bodyConsumed(requestConfig.data) || (!idempotent && !explicitRetryOptIn && !provablyUnsent(error))) {
                        if (error instanceof AxiosError && error.response) {
                            ResponseHandler._handleError(error.response);
                        }
                        sanitizeAxiosError(error);
                        throw error;
                    }

                    // Wait before retry: honor Retry-After on resolved or rejected 429/503, else exponential backoff with jitter
                    const retryResponse =
                        lastResponse ?? (error instanceof AxiosError ? error.response : undefined);
                    const retryAfter =
                        retryResponse &&
                        (retryResponse.status === 429 || retryResponse.status === 503)
                            ? getHeaderCaseInsensitive(retryResponse.headers, 'retry-after')
                            : undefined;
                    await this._sleep(computeRetryDelayMs(attempt, retryDelay, retryAfter));
                    continue;
                }

                // The answer is final (any answer to a request that is not idempotent is): an error of its handling is
                // thrown at once.
                return this._settleResponse<T>(response, responseHandler);
            }

            throw new Error('Unexpected end of retry loop');
        });
    }

    /**
     * The value of a response: parsed by `responseHandler` when one is given, else the response itself, or the error for
     * a status of 400 or more.
     */
    private _settleResponse<T>(response: AxiosResponse, responseHandler?: typeof ResponseHandler): T | AxiosResponse {
        // A plain HttpClient may read web pages; the clients with API keys talk to the API only.
        if (isWebPage(response) && (responseHandler || this instanceof APIKeyAuth)) {
            const base = originOf(this._baseUrl);
            const answered = originOf(requestUrl(response.config));
            throw new SDKException(
                `${base} answered with a web page${answered === base ? '' : ` (after a redirect to ${answered})`}, ` +
                    'not with the API. Check the base URL (fiBaseUrl or FI_BASE_URL).'
            );
        }
        if (responseHandler) {
            return ResponseHandler.parse<T, any>(response, responseHandler);
        }

        // Handle errors if no custom handler
        if (response.status >= 400) {
            ResponseHandler._handleError(response);
        }

        return response;
    }

    /**
     * Helper method for sleep/delay
     */
    private async _sleep(ms: number): Promise<void> {
        return new Promise(resolve => setTimeout(resolve, ms));
    }

    /**
     * Close the client and cleanup resources
     */
    async close(): Promise<void> {
        await this._executor.shutdown(true);
    }

    /**
     * Get the base URL
     */
    get baseUrl(): string {
        return this._baseUrl;
    }

    /**
     * Get the default timeout
     */
    get defaultTimeout(): number {
        return this._defaultTimeout;
    }

    /**
     * The time limit of a call that can take long: `least`, or the limit of this client when that is longer.
     */
    protected _timeoutOfAtLeast(least: number): number {
        // A timer holds no more than 31 bits.
        return Math.min(Math.max(least, Number(this._defaultTimeout) || 0), 2 ** 31 - 1);
    }
}

/**
 * Configuration for API Key authentication
 */
export interface APIKeyAuthConfig extends HttpClientConfig {
    fiApiKey?: string;
    fiSecretKey?: string;
    fiBaseUrl?: string;
}

/**
 * HTTP client with API key authentication
 */
export class APIKeyAuth extends HttpClient {
    protected _fiApiKey?: string;
    protected _fiSecretKey?: string;

    constructor(config: APIKeyAuthConfig = {}) {
        const fiApiKey = config.fiApiKey ?? process.env[AUTH_ENVVAR_NAME.API_KEY];
        const fiSecretKey = config.fiSecretKey ?? process.env[AUTH_ENVVAR_NAME.SECRET_KEY];

        if (!fiApiKey || !fiSecretKey) {
            throw new MissingAuthError(fiApiKey, fiSecretKey);
        }

        super({
            ...config,
            baseUrl: config.fiBaseUrl || config.baseUrl,
            defaultHeaders: {
                'X-Api-Key': fiApiKey,
                'X-Secret-Key': fiSecretKey,
                ...config.defaultHeaders,
            },
        });

        // Set class-level credentials
        this._fiApiKey = fiApiKey;
        this._fiSecretKey = fiSecretKey;
    }

    /**
     * Get the current API key
     */
    get fiApiKey(): string | undefined {
        return this._fiApiKey;
    }

    /**
     * Get the current secret key
     */
    get fiSecretKey(): string | undefined {
        return this._fiSecretKey;
    }

    /**
     * Get authentication headers
     */
    get headers(): Record<string, string> {
        return {
            'X-Api-Key': this._fiApiKey!,
            'X-Secret-Key': this._fiSecretKey!,
        };
    }

    toJSON(): Record<string, unknown> {
        return {
            baseUrl: this._baseUrl,
            hasApiKey: Boolean(this._fiApiKey),
            hasSecretKey: Boolean(this._fiSecretKey),
            timeout: this._defaultTimeout,
            retryAttempts: this._defaultRetryAttempts,
            retryDelay: this._defaultRetryDelay,
        };
    }

    [Symbol.for('nodejs.util.inspect.custom')](): string {
        return (
            `${this.constructor.name}(baseUrl=${JSON.stringify(this._baseUrl)}, apiKey=[REDACTED], secretKey=[REDACTED], ` +
            `timeout=${this._defaultTimeout}, retryAttempts=${this._defaultRetryAttempts}, retryDelay=${this._defaultRetryDelay})`
        );
    }
}

function redactHeadersInPlace(headers: unknown): void {
    if (!headers || typeof headers !== 'object') {
        return;
    }
    if (headers instanceof AxiosHeaders) {
        for (const key of Object.keys(headers.toJSON())) {
            if (isCredentialHeader(key)) {
                headers.set(key, '[REDACTED]');
            }
        }
        return;
    }
    const record = headers as Record<string, unknown>;
    for (const key of Object.keys(record)) {
        if (isCredentialHeader(key)) {
            record[key] = '[REDACTED]';
        }
    }
}

/** A copy of a request config that is safe to log: no credential, no body, and no agent (its sockets hold sent headers). */
function redactedConfig(config: InternalAxiosRequestConfig): InternalAxiosRequestConfig {
    const { httpAgent: _http, httpsAgent: _https, [HOP]: _hop, ...rest } = config as HopConfig;
    const redacted = { ...rest } as InternalAxiosRequestConfig;
    if (config.headers) {
        const headers = config.headers instanceof AxiosHeaders
            ? new AxiosHeaders(config.headers.toJSON() as any)
            : { ...(config.headers as Record<string, unknown>) };
        redactHeadersInPlace(headers);
        redacted.headers = headers as any;
    }
    const auth = { username: '[REDACTED]', password: '[REDACTED]' };
    if (config.auth) {
        redacted.auth = auth;
    }
    if (config.proxy && config.proxy.auth) {
        redacted.proxy = { ...config.proxy, auth };
    }
    if (config.data !== undefined) {
        redacted.data = '[REDACTED]';
    }
    return redacted;
}

/**
 * Redact credentials and the request body on an AxiosError in-place before rethrowing so
 * console.error, util.inspect, JSON.stringify, and telemetry never leak keys.
 */
export function sanitizeAxiosError(error: unknown): void {
    if (!(error instanceof AxiosError)) {
        return;
    }
    if (error.config) {
        error.config = redactedConfig(error.config);
    }
    if (error.response?.config) {
        error.response.config = redactedConfig(error.response.config);
    }
    for (const holder of [error, error.response]) {
        if (holder && typeof holder === 'object' && 'request' in holder && (holder as any).request !== undefined) {
            try {
                Object.defineProperty(holder, 'request', {
                    value: (holder as any).request,
                    enumerable: false,
                    configurable: true,
                    writable: true,
                });
            } catch {
                // ignore if non-configurable
            }
        }
    }
}

/**
 * Factory function to create authenticated HTTP client
 */
export function createAuthenticatedClient(config?: APIKeyAuthConfig): APIKeyAuth {
    return new APIKeyAuth(config);
}

export default {
    ResponseHandler,
    HttpClient,
    APIKeyAuth,
    createAuthenticatedClient,
};
