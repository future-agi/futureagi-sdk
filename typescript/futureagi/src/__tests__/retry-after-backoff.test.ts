import { AxiosError, AxiosHeaders, AxiosResponse } from 'axios';
import { HttpClient, computeRetryDelayMs } from '../api/auth';
import { HttpMethod } from '../api/types';
import * as apiBarrel from '../api';
import * as sdkBarrel from '../index';

describe('computeRetryDelayMs', () => {
    it('honors numeric Retry-After header in seconds', () => {
        expect(computeRetryDelayMs(0, 1000, '3', 60_000, () => 0.5)).toBe(3000);
        expect(computeRetryDelayMs(0, 1000, '0.5', 60_000, () => 0.5)).toBe(500);
    });

    it('caps numeric Retry-After at maxRetryAfterMs', () => {
        expect(computeRetryDelayMs(0, 1000, '120', 60_000, () => 0.5)).toBe(60_000);
    });

    it('honors HTTP-date Retry-After header', () => {
        const future = new Date(Date.now() + 4000).toUTCString();
        const delay = computeRetryDelayMs(0, 1000, future, 60_000, () => 0.5);
        expect(delay).toBeGreaterThanOrEqual(2500);
        expect(delay).toBeLessThanOrEqual(4500);
    });

    it('falls back to exponential backoff with bounded jitter when Retry-After is absent or invalid', () => {
        expect(computeRetryDelayMs(0, 1000, undefined, 60_000, () => 0)).toBe(750);
        expect(computeRetryDelayMs(0, 1000, undefined, 60_000, () => 1)).toBe(1250);
        expect(computeRetryDelayMs(2, 1000, 'not-a-date', 60_000, () => 0.5)).toBe(4000);
    });

    it('is internal and not re-exported from public SDK barrels', () => {
        expect('computeRetryDelayMs' in apiBarrel).toBe(false);
        expect('computeRetryDelayMs' in sdkBarrel).toBe(false);
    });
});

describe('HttpClient Retry-After handling', () => {
    it('honors Retry-After header on resolved 429 response (validateStatus: () => true)', async () => {
        const client = new HttpClient({
            baseUrl: 'https://example.test',
            retryAttempts: 2,
            retryDelay: 100,
        });

        const sleepSpy = jest.spyOn(client as any, '_sleep').mockResolvedValue(undefined);
        const axiosRequestSpy = jest
            .spyOn((client as any)._axiosInstance, 'request')
            .mockResolvedValueOnce({
                status: 429,
                statusText: 'Too Many Requests',
                headers: { 'retry-after': '2' },
                config: { headers: new AxiosHeaders() } as any,
                data: { message: 'rate limited' },
            } as AxiosResponse)
            .mockResolvedValueOnce({
                status: 200,
                statusText: 'OK',
                headers: {},
                config: { headers: new AxiosHeaders() } as any,
                data: { ok: true },
            } as AxiosResponse);

        const res = await client.request({ method: HttpMethod.GET, url: '/v1/test' });
        expect((res as AxiosResponse).status).toBe(200);
        expect(axiosRequestSpy).toHaveBeenCalledTimes(2);
        expect(sleepSpy).toHaveBeenCalledTimes(1);
        expect(sleepSpy).toHaveBeenCalledWith(2000);

        await client.close();
    });

    it('honors mixed-case Retry-After header on resolved 503 response', async () => {
        const client = new HttpClient({
            baseUrl: 'https://example.test',
            retryAttempts: 2,
            retryDelay: 100,
        });

        const sleepSpy = jest.spyOn(client as any, '_sleep').mockResolvedValue(undefined);
        const axiosRequestSpy = jest
            .spyOn((client as any)._axiosInstance, 'request')
            .mockResolvedValueOnce({
                status: 503,
                statusText: 'Service Unavailable',
                headers: { 'Retry-After': '3' },
                config: { headers: new AxiosHeaders() } as any,
                data: { message: 'temporarily unavailable' },
            } as AxiosResponse)
            .mockResolvedValueOnce({
                status: 200,
                statusText: 'OK',
                headers: {},
                config: { headers: new AxiosHeaders() } as any,
                data: { ok: true },
            } as AxiosResponse);

        const res = await client.request({ method: HttpMethod.GET, url: '/v1/test' });
        expect((res as AxiosResponse).status).toBe(200);
        expect(axiosRequestSpy).toHaveBeenCalledTimes(2);
        expect(sleepSpy).toHaveBeenCalledTimes(1);
        expect(sleepSpy).toHaveBeenCalledWith(3000);

        await client.close();
    });

    it('honors Retry-After header on rejected AxiosError 429 response', async () => {
        const client = new HttpClient({
            baseUrl: 'https://example.test',
            retryAttempts: 2,
            retryDelay: 100,
        });

        const sleepSpy = jest.spyOn(client as any, '_sleep').mockResolvedValue(undefined);
        const axiosRequestSpy = jest
            .spyOn((client as any)._axiosInstance, 'request')
            .mockRejectedValueOnce(
                new AxiosError('Too Many Requests', 'ERR_BAD_RESPONSE', undefined, undefined, {
                    status: 429,
                    statusText: 'Too Many Requests',
                    headers: { 'retry-after': '2' },
                    config: { headers: new AxiosHeaders() } as any,
                    data: {},
                })
            )
            .mockResolvedValueOnce({
                status: 200,
                statusText: 'OK',
                headers: {},
                config: { headers: new AxiosHeaders() } as any,
                data: { ok: true },
            } as AxiosResponse);

        const res = await client.request({ method: HttpMethod.GET, url: '/v1/test' });
        expect((res as AxiosResponse).status).toBe(200);
        expect(axiosRequestSpy).toHaveBeenCalledTimes(2);
        expect(sleepSpy).toHaveBeenCalledTimes(1);
        expect(sleepSpy).toHaveBeenCalledWith(2000);

        await client.close();
    });

    it('does not retry POST without an Idempotency-Key on resolved 429', async () => {
        const client = new HttpClient({
            baseUrl: 'https://example.test',
            retryAttempts: 3,
            retryDelay: 100,
        });

        const sleepSpy = jest.spyOn(client as any, '_sleep').mockResolvedValue(undefined);
        const axiosRequestSpy = jest
            .spyOn((client as any)._axiosInstance, 'request')
            .mockResolvedValueOnce({
                status: 429,
                statusText: 'Too Many Requests',
                headers: { 'retry-after': '2' },
                config: { headers: new AxiosHeaders() } as any,
                data: { message: 'rate limited' },
            } as AxiosResponse);

        await expect(
            client.request({ method: HttpMethod.POST, url: '/v1/items', json: { name: 'a' } })
        ).rejects.toThrow();
        expect(axiosRequestSpy).toHaveBeenCalledTimes(1);
        expect(sleepSpy).not.toHaveBeenCalled();

        await client.close();
    });

    it('does not retry POST even with an Idempotency-Key header unless retry_attempts > 1 is explicitly set', async () => {
        const client = new HttpClient({
            baseUrl: 'https://example.test',
            retryAttempts: 3,
            retryDelay: 100,
        });

        const sleepSpy = jest.spyOn(client as any, '_sleep').mockResolvedValue(undefined);
        const axiosRequestSpy = jest
            .spyOn((client as any)._axiosInstance, 'request')
            .mockResolvedValueOnce({
                status: 503,
                statusText: 'Service Unavailable',
                headers: { 'retry-after': '2' },
                config: { headers: new AxiosHeaders() } as any,
                data: { message: 'temporarily unavailable' },
            } as AxiosResponse);

        await expect(
            client.request({
                method: HttpMethod.POST,
                url: '/v1/items',
                headers: { 'Idempotency-Key': 'idem-123' },
                json: { name: 'a' },
            })
        ).rejects.toThrow();
        expect(axiosRequestSpy).toHaveBeenCalledTimes(1);
        expect(sleepSpy).not.toHaveBeenCalled();

        await client.close();
    });

    it('retries POST with explicit retry_attempts > 1 and honors Retry-After on resolved 429', async () => {
        const client = new HttpClient({
            baseUrl: 'https://example.test',
            retryAttempts: 2,
            retryDelay: 100,
        });

        const sleepSpy = jest.spyOn(client as any, '_sleep').mockResolvedValue(undefined);
        const axiosRequestSpy = jest
            .spyOn((client as any)._axiosInstance, 'request')
            .mockResolvedValueOnce({
                status: 429,
                statusText: 'Too Many Requests',
                headers: { 'retry-after': '2' },
                config: { headers: new AxiosHeaders() } as any,
                data: { message: 'rate limited' },
            } as AxiosResponse)
            .mockResolvedValueOnce({
                status: 201,
                statusText: 'Created',
                headers: {},
                config: { headers: new AxiosHeaders() } as any,
                data: { id: 'item-1' },
            } as AxiosResponse);

        const res = await client.request({
            method: HttpMethod.POST,
            url: '/v1/items',
            retry_attempts: 2,
            json: { name: 'a' },
        });
        expect((res as AxiosResponse).status).toBe(201);
        expect(axiosRequestSpy).toHaveBeenCalledTimes(2);
        expect(sleepSpy).toHaveBeenCalledTimes(1);
        expect(sleepSpy).toHaveBeenCalledWith(2000);

        await client.close();
    });
});
