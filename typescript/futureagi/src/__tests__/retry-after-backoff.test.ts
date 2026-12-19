import { AxiosError } from 'axios';
import { APIKeyAuth, computeRetryDelayMs } from '../api/auth';
import { HttpMethod } from '../api/types';

describe('computeRetryDelayMs and 429 Retry-After backoff', () => {
    test('honors numeric Retry-After header in seconds', () => {
        expect(computeRetryDelayMs(0, 1000, '2')).toBe(2000);
        expect(computeRetryDelayMs(1, 500, '0')).toBe(0);
        expect(computeRetryDelayMs(0, 1000, '120', 60_000)).toBe(60_000);
    });

    test('honors HTTP-date Retry-After header and caps at maxRetryAfterMs', () => {
        const futureDate = new Date(Date.now() + 5_000).toUTCString();
        const delay = computeRetryDelayMs(0, 1000, futureDate, 60_000);
        expect(delay).toBeGreaterThanOrEqual(2_500);
        expect(delay).toBeLessThanOrEqual(6_000);

        const farFuture = new Date(Date.now() + 300_000).toUTCString();
        expect(computeRetryDelayMs(0, 1000, farFuture, 60_000)).toBe(60_000);
    });

    test('falls back to exponential backoff with bounded jitter when Retry-After is absent or invalid', () => {
        expect(computeRetryDelayMs(0, 1000, undefined, 60_000, () => 0)).toBe(750);
        expect(computeRetryDelayMs(0, 1000, undefined, 60_000, () => 1)).toBe(1250);
        expect(computeRetryDelayMs(2, 1000, 'not-a-date', 60_000, () => 0.5)).toBe(4000);
    });

    test('retries 429 with Retry-After delay and stops at retry_attempts cap', async () => {
        const auth = new APIKeyAuth({
            fiApiKey: 'test-key',
            fiSecretKey: 'test-secret',
            fiBaseUrl: 'https://api.example.invalid',
            retryAttempts: 3,
            retryDelay: 100,
        });

        const sleepSpy = jest.spyOn(auth as any, '_sleep').mockResolvedValue(undefined);
        const make429 = () =>
            new AxiosError(
                'Too Many Requests',
                'ERR_BAD_REQUEST',
                undefined,
                undefined,
                {
                    status: 429,
                    statusText: 'Too Many Requests',
                    headers: { 'retry-after': '2' },
                    config: {} as any,
                    data: { detail: 'rate limited' },
                } as any
            );

        const reqSpy = jest
            .spyOn((auth as any)._axiosInstance, 'request')
            .mockRejectedValueOnce(make429())
            .mockRejectedValueOnce(make429())
            .mockRejectedValueOnce(make429());

        await expect(
            auth.request({
                method: HttpMethod.GET,
                url: 'https://api.example.invalid/v1/items',
                retry_attempts: 3,
            })
        ).rejects.toThrow();

        expect(reqSpy).toHaveBeenCalledTimes(3);
        expect(sleepSpy).toHaveBeenCalledTimes(2);
        expect(sleepSpy).toHaveBeenNthCalledWith(1, 2000);
        expect(sleepSpy).toHaveBeenNthCalledWith(2, 2000);
    });
});
