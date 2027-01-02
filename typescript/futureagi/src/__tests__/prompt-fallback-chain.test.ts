import http from 'node:http';
import { Prompt, type PromptFallbackSelector } from '../prompt';
import { InvalidAuthError, TemplateNotFound } from '../utils/errors';

interface RecordedReq {
  pathname: string;
  params: Record<string, string>;
}

function templateEnvelope(name: string, version: string, tag: string) {
  return {
    status: true,
    result: {
      id: `tpl-${name}-${version}`,
      name,
      version,
      messages: [{ role: 'user', content: `hello from ${version} (${tag})` }],
      model_configuration: { model_name: 'gpt-4o-mini' },
    },
  };
}

async function withStubServer(
  responder: (pathname: string, params: Record<string, string>) => { status: number; body: Record<string, unknown> },
  fn: (baseUrl: string, calls: RecordedReq[]) => Promise<void>,
) {
  const calls: RecordedReq[] = [];
  const server = http.createServer((req, res) => {
    const u = new URL(req.url ?? '/', 'http://127.0.0.1');
    const params: Record<string, string> = {};
    u.searchParams.forEach((v, k) => {
      params[k] = v;
    });
    calls.push({ pathname: u.pathname, params });
    const out = responder(u.pathname, params);
    res.writeHead(out.status, { 'content-type': 'application/json' });
    res.end(JSON.stringify(out.body));
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const addr = server.address();
  const port = typeof addr === 'object' && addr ? addr.port : 0;
  try {
    await fn(`http://127.0.0.1:${port}`, calls);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
}

describe('TypeScript prompt fallback selectors and chains', () => {
  test('evaluates ordered fallbackChain with environment -> label -> version precedence', async () => {
    await withStubServer(
      (_pathname, params) => {
        if (params.label === 'canary') return { status: 404, body: { detail: 'missing' } };
        if (params.label === 'staging') return { status: 403, body: { detail: 'forbidden' } };
        if (params.version === 'v2') {
          return { status: 200, body: templateEnvelope(params.name!, 'v2', 'pinned') };
        }
        return { status: 404, body: { detail: 'missing' } };
      },
      async (baseUrl, calls) => {
        const chain: PromptFallbackSelector[] = [
          { environment: 'staging' },
          { version: 'v2' },
          { default: true },
        ];
        const tpl = await Prompt.getTemplateByName('checkout-prompt', {
          environment: 'canary',
          fallbackChain: chain,
          fiApiKey: 'k',
          fiSecretKey: 's',
          fiBaseUrl: baseUrl,
          allowInsecureHttp: true, retryAttempts: 1, retryDelay: 0,
        });
        expect(tpl.version).toBe('v2');
        expect(calls.map((c) => c.params)).toEqual([
          { name: 'checkout-prompt', label: 'canary' },
          { name: 'checkout-prompt', label: 'staging' },
          { name: 'checkout-prompt', version: 'v2' },
        ]);
      },
    );
  });

  test('exhausted chain fails with actionable TemplateNotFound or InvalidAuthError', async () => {
    await withStubServer(
      () => ({ status: 404, body: { detail: 'not found' } }),
      async (baseUrl) => {
        await expect(
          Prompt.getTemplateByName('missing-tpl', {
            label: 'canary',
            fallbackChain: [{ version: 'v1' }],
            fiApiKey: 'k',
            fiSecretKey: 's',
            fiBaseUrl: baseUrl,
            allowInsecureHttp: true, retryAttempts: 1, retryDelay: 0,
          }),
        ).rejects.toThrow(/label=canary: not found.*version=v1: not found/);

        const localFallback = { name: 'missing-tpl', messages: [{ role: 'user', content: 'local' }] } as any;
        const resolved = await Prompt.getTemplateByName('missing-tpl', {
          label: 'canary',
          fallbackSelector: { label: 'staging' },
          fallback: localFallback,
          fiApiKey: 'k',
          fiSecretKey: 's',
          fiBaseUrl: baseUrl,
          allowInsecureHttp: true, retryAttempts: 1, retryDelay: 0,
        });
        expect(resolved).toBe(localFallback);
      },
    );

    await withStubServer(
      (_pathname, params) => {
        if (params.label === 'restricted') return { status: 403, body: { detail: 'denied' } };
        return { status: 404, body: { detail: 'missing' } };
      },
      async (baseUrl) => {
        await expect(
          Prompt.getTemplateByName('auth-tpl', {
            label: 'restricted',
            fallbackChain: [{ label: 'staging' }],
            fallback: { name: 'auth-tpl', messages: [] } as any,
            fiApiKey: 'k',
            fiSecretKey: 's',
            fiBaseUrl: baseUrl,
            allowInsecureHttp: true, retryAttempts: 1, retryDelay: 0,
          }),
        ).rejects.toBeInstanceOf(InvalidAuthError);
      },
    );
  });

  test('Prompt.open accepts caller-defined fallbackChain and retains default backward-compatible path', async () => {
    await withStubServer(
      (pathname, params) => {
        if (params.label === 'staging') {
          return { status: 200, body: templateEnvelope(params.name!, 'v3', 'staging') };
        }
        if (pathname.endsWith('/get-template-by-name/')) {
          return { status: 200, body: templateEnvelope(params.name!, 'v1', 'default') };
        }
        return { status: 404, body: { detail: 'missing' } };
      },
      async (baseUrl, calls) => {
        const client = new Prompt(
          { name: 'open-tpl', messages: [{ role: 'user', content: 'hi' }] } as any,
          { fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: baseUrl, allowInsecureHttp: true, retryAttempts: 1, retryDelay: 0 },
        );
        try {
          await client.open({ fallbackChain: [{ label: 'staging' }] });
          expect(client.template?.version).toBe('v3');
          expect(calls.map((c) => c.params)).toEqual([
            { name: 'open-tpl', label: 'production' },
            { name: 'open-tpl', label: 'staging' },
          ]);
        } finally {
          await client.close();
        }

        calls.length = 0;
        const defaultTpl = await Prompt.getTemplateByName('open-tpl', {
          allowDefaultFallback: true,
          fiApiKey: 'k',
          fiSecretKey: 's',
          fiBaseUrl: baseUrl,
          allowInsecureHttp: true, retryAttempts: 1, retryDelay: 0,
        });
        expect(defaultTpl.version).toBe('v1');
      },
    );
  });

  test('one selector on its own is a chain of one', async () => {
    await withStubServer(
      (_pathname, params) =>
        params.label === 'staging'
          ? { status: 200, body: templateEnvelope(params.name!, 'v3', 'staging') }
          : { status: 404, body: { detail: 'missing' } },
      async (baseUrl, calls) => {
        const auth = { fiApiKey: 'k', fiSecretKey: 's', fiBaseUrl: baseUrl, allowInsecureHttp: true, retryAttempts: 1, retryDelay: 0 };
        const fallbackChain = { label: 'staging' } as any;
        expect((await Prompt.getTemplateByName('one-tpl', { fallbackChain, ...auth })).version).toBe('v3');
        calls.length = 0;
        const client = new Prompt({ name: 'one-tpl', messages: [{ role: 'user', content: 'hi' }] } as any, auth);
        await expect(client.open({ label: 'canary', fallbackChain: { label: 'none' } as any })).rejects.toThrow(TemplateNotFound);
        // Then the create call: the default version is not looked up after a custom chain.
        expect(calls.map((c) => c.params.label)).toEqual(['canary', 'none', undefined]);
        expect(calls[2].pathname).not.toContain('get-template-by-name');
        await client.close();
      },
    );
  });

  test('rejects empty fallback selector', async () => {
    await expect(
      Prompt.getTemplateByName('bad-sel', {
        fallbackSelector: {},
        fiApiKey: 'k',
        fiSecretKey: 's',
        fiBaseUrl: 'http://127.0.0.1:9',
        allowInsecureHttp: true, retryAttempts: 1, retryDelay: 0,
      }),
    ).rejects.toThrow(/at least one of version, label, environment, or default/i);
  });

  test('missing candidate without fallbackChain still raises TemplateNotFound', async () => {
    await withStubServer(
      () => ({ status: 404, body: { detail: 'missing' } }),
      async (baseUrl) => {
        await expect(
          Prompt.getTemplateByName('no-chain', {
            fiApiKey: 'k',
            fiSecretKey: 's',
            fiBaseUrl: baseUrl,
            allowInsecureHttp: true, retryAttempts: 1, retryDelay: 0,
          }),
        ).rejects.toBeInstanceOf(TemplateNotFound);
      },
    );
  });
});
