// What a caller sees when the server refuses a call or cannot be reached: the error class, the server's reason, the
// number of requests sent, and no credential in anything that can be logged.
import http from "node:http";
import { inspect } from "node:util";
import {
  Annotation,
  AnnotationQueue,
  Dataset,
  InvalidAuthError,
  KnowledgeBase,
  Prompt,
  PromptTemplate,
  ProviderAPIKeyClient,
  SDKException,
} from "../index";
import { HttpClient } from "../api/auth";
import { HttpMethod, ModelProvider } from "../api/types";

const API_KEY = "fi_api_key_sentinel_9911";
const SECRET_KEY = "fi_secret_key_sentinel_8822";
const PROVIDER_KEY = "provider_key_sentinel_7733";
const NOTHING_LISTENS = "http://127.0.0.1:1";

interface Answer {
  status: number;
  body: unknown;
  type?: string;
  location?: string;
}

async function withServer<T>(
  answer: (req: http.IncomingMessage) => Answer,
  run: (options: { fiApiKey: string; fiSecretKey: string; fiBaseUrl: string; retryDelay: number }, sent: string[]) => Promise<T>,
): Promise<T> {
  const sent: string[] = [];
  const server = http.createServer((req, res) => {
    sent.push(`${req.method} ${req.url}`);
    const { status, body, type = "application/json", location } = answer(req);
    res.writeHead(status, { "content-type": type, ...(location ? { location } : {}) });
    res.end(typeof body === "string" ? body : JSON.stringify(body));
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as { port: number };
  try {
    return await run(
      { fiApiKey: API_KEY, fiSecretKey: SECRET_KEY, fiBaseUrl: `http://127.0.0.1:${port}`, retryDelay: 1 },
      sent,
    );
  } finally {
    server.closeAllConnections();
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
}

const failure = (call: Promise<unknown>): Promise<any> =>
  call.then(
    () => {
      throw new Error("the call did not fail");
    },
    (error) => error,
  );

const CALLS: Array<[string, (options: any) => Promise<unknown>]> = [
  ["dataset", (o) => Dataset.getDatasetConfig("d", o)],
  ["prompt list", (o) => Prompt.listTemplates(o)],
  ["prompt by name", (o) => Prompt.getTemplateByName("p", { ...o, version: "v1" })],
  ["knowledge base", (o) => new KnowledgeBase(undefined, o).listKbs()],
  ["queue", (o) => new AnnotationQueue(o).list()],
  ["annotation labels", (o) => new Annotation(o).getLabels()],
  ["provider keys", (o) => ProviderAPIKeyClient.listApiKeys(o)],
];

describe.each(CALLS)("%s", (_name, call) => {
  test.each([400, 402, 403, 409, 422])("a %i is an SDKException with the server's reason, sent once", async (status) => {
    await withServer(
      () => ({ status, body: { status: false, message: "Your plan has no seats left.", result: "Your plan has no seats left." } }),
      async (options, sent) => {
        const error = await failure(call(options));
        expect(error).toBeInstanceOf(SDKException);
        expect(error.message).toContain("Your plan has no seats left.");
        expect(sent).toHaveLength(1);
      },
    );
  });

  test("a web page at the base URL is an error that names the address", async () => {
    await withServer(
      () => ({ status: 200, body: "<!doctype html><title>App</title>", type: "text/html; charset=utf-8" }),
      async (options, sent) => {
        const error = await failure(call(options));
        expect(error).toBeInstanceOf(SDKException);
        expect(error.message).toContain(`${options.fiBaseUrl} answered with a web page`);
        expect(sent).toHaveLength(1);
      },
    );
  });

  test("a base URL that redirects to a login page is an error that names both addresses", async () => {
    const page = () => ({ status: 200, body: "<!doctype html><title>Login</title>", type: "text/html" });
    await withServer(page, async (login) => {
      await withServer(
        () => ({ status: 302, body: "", location: `${login.fiBaseUrl}/login` }),
        async (options) => {
          const error = await failure(call({ ...options, allowInsecureHttp: true }));
          expect(error).toBeInstanceOf(SDKException);
          expect(error.message).toContain(`${options.fiBaseUrl} answered with a web page (after a redirect to ${login.fiBaseUrl})`);
        },
      );
    });
  });

  test("a 502 page of a proxy is not the message", async () => {
    await withServer(
      () => ({ status: 502, body: "<html><h1>Bad gateway page</h1></html>", type: "text/html" }),
      async (options) => {
        const error = await failure(call({ ...options, retryAttempts: 1 }));
        expect(error).toBeInstanceOf(SDKException);
        expect(error.message).not.toContain("<h1>");
      },
    );
  });
});

describe.each(CALLS)("%s", (_name, call) => {
  test("a 400 page of a proxy is not the message", async () => {
    await withServer(
      () => ({ status: 400, body: "<html><h1>Bad request page</h1></html>", type: "text/html" }),
      async (options) => {
        const error = await failure(call(options));
        expect(error).toBeInstanceOf(SDKException);
        expect(error.message).not.toContain("<h1>");
      },
    );
  });
});

test("a reason in the 'error' field is the message", async () => {
  await withServer(
    () => ({ status: 400, body: { error: "Column not found" } }),
    async (options) => {
      expect((await failure(Dataset.getDatasetConfig("d", options))).message).toBe("Column not found");
    },
  );
});

test("JSON and an empty body with the content type of a web page are answers", async () => {
  await withServer(
    () => ({ status: 200, body: { result: { datasets: [{ dataset_id: "id", name: "d" }] } }, type: "text/html" }),
    async (options) => {
      expect((await Dataset.getDatasetConfig("d", options)).id).toBe("id");
    },
  );
  await withServer(
    () => ({ status: 200, body: "", type: "text/html" }),
    async (options) => {
      const client = new HttpClient({ baseUrl: options.fiBaseUrl });
      expect(await client.request({ method: HttpMethod.DELETE, url: `${options.fiBaseUrl}/x` })).toMatchObject({ status: 200 });
    },
  );
});

test("a plain HttpClient still reads a web page", async () => {
  const page = "<!doctype html><title>Docs</title>";
  await withServer(
    () => ({ status: 200, body: page, type: "text/html" }),
    async (options) => {
      const client = new HttpClient({ baseUrl: options.fiBaseUrl });
      expect(await client.request({ method: HttpMethod.GET, url: `${options.fiBaseUrl}/docs` })).toMatchObject({ data: page });
    },
  );
});

test.each([402, 403])("a %i while an evaluation is looked up carries the server's reason", async (status) => {
  await withServer(
    () => ({ status, body: { message: "Your plan has no evaluations." } }),
    async (options) => {
      const dataset = new Dataset({ ...options, datasetConfig: { id: "id", name: "d" } });
      const evaluation = { name: "e", evalTemplate: "t", model: "m", requiredKeysToColumnNames: { output: "a" } };
      expect((await failure(dataset.addEvaluation(evaluation))).message).toContain("Your plan has no evaluations.");
    },
  );
});

test("a credential in a header of the caller's own is not in the error", async () => {
  const headers = { "X-Gateway-Token": "gateway_token_sentinel_3311" };
  const options = { fiApiKey: API_KEY, fiSecretKey: SECRET_KEY, fiBaseUrl: NOTHING_LISTENS, defaultHeaders: headers };
  const error = await failure(new Annotation(options).getLabels());
  expect(error.cause ?? error).toHaveProperty("config");
  expect(inspect(error, { depth: null })).not.toContain("sentinel");
});

test.each([400, 403])("a %i does not repeat the credentials that the server echoes", async (status) => {
  const body = { message: `no access for ${API_KEY} / ${SECRET_KEY}, Bearer tok_sentinel_5544` };
  await withServer(
    () => ({ status, body }),
    async (options) => {
      for (const [, call] of CALLS) {
        const error = await failure(call(options));
        expect(error.message).toContain("no access for");
        expect(inspect(error, { depth: null })).not.toContain("sentinel");
      }
    },
  );
});

const ADVICE = "Invalid FI Client Authentication, please check your API key and secret key.";
const WITH_ADVICE = ["prompt list", "prompt by name", "knowledge base", "queue", "annotation labels"];

test.each(CALLS)("a 401 of %s says why the key is refused", async (name, call) => {
  await withServer(
    () => ({ status: 401, body: { status: false, message: "API key has expired" } }),
    async (options, sent) => {
      const error = await failure(call(options));
      expect(error).toBeInstanceOf(SDKException);
      expect(error.message).toContain("API key has expired");
      expect(sent).toHaveLength(1);
      if (WITH_ADVICE.includes(name)) {
        expect(error).toBeInstanceOf(InvalidAuthError);
        expect(error.message).toBe(`API key has expired. ${ADVICE}`);
        expect(error.getMessage()).toBe(error.message);
      }
    },
  );
});

test.each([401, 403])("a %i without a reason keeps the general advice", async (status) => {
  for (const body of ["", {}, "<html><h1>No</h1></html>"]) {
    await withServer(
      () => ({ status, body, ...(typeof body === "string" ? { type: "text/html" } : {}) }),
      async (options) => expect((await failure(Prompt.listTemplates(options))).message).toBe(ADVICE),
    );
  }
});

test("a fallback chain that is refused says why", async () => {
  await withServer(
    () => ({ status: 403, body: { message: "Access denied to this workspace." } }),
    async (options) => {
      const error = await failure(Prompt.getTemplateByName("p", { ...options, version: "v1", fallbackChain: [{ label: "staging" }] }));
      expect(error).toBeInstanceOf(InvalidAuthError);
      expect(error.message).toContain("The last refusal was: Access denied to this workspace. Verify");
    },
  );
});

test.each([400, 401, 403, 500])("a CSV export that ends with a %i has the reason, not the JSON text", async (status) => {
  await withServer(
    () => ({ status, body: { status: false, message: "The queue is empty" } }),
    async (options) => {
      const error = await failure(new AnnotationQueue({ ...options, retryAttempts: 1 }).export("q", { format: "csv" }));
      expect(error.message).toContain("The queue is empty");
      expect(error.message).not.toContain("{");
    },
  );
});

describe("the reason of the server", () => {
  const reasonFor = async (message: string, defaultHeaders: Record<string, string> = {}) =>
    withServer(
      () => ({ status: 403, body: { message } }),
      async (options) => (await failure(Prompt.listTemplates({ ...options, defaultHeaders }))).message as string,
    );

  test.each([
    ["This route expects a bearer token issued by the workspace", {}],
    ["Access denied to this workspace", { "X-Auth-Mode": "workspace" }],
    ["The session type is read-only access", { "X-Session-Type": "read-only access" }],
    ["Tokens of this kind are standard", { "X-Token-Kind": "standard" }],
  ])("keeps its ordinary words: %s", async (message, headers) => {
    expect(await reasonFor(message, headers)).toBe(message);
  });

  test.each([
    ["X-Password", "swordfish"],
    ["X-Auth", "opensesame"],
    ["X-Session-Id", "abcdefghij"],
    ["X-Auth-Mode", "k3yk3yk3y"],
    ["X-Secret-Key", "correct-horse-battery"],
    ["Cookie", "theme=dark; sid=s3ssions3ssion"],
    ["Authorization", "Bearer lettersonlytoken"],
    ["Authorization", "Basic dXNlcjpwYXNzd29yZA=="],
  ])("has no credential of the header %s, whole or in parts", async (name, value) => {
    const parts = [value, ...value.split(/[\s;,=]+/)].filter((part) => part.length >= 8);
    const text = await reasonFor(`no access for ${parts.join(" or ")} here`, { [name]: value });
    expect(text).toContain("no access for");
    for (const part of parts) expect(text).not.toContain(part);
  });

  test("has no token after Bearer that this request did not carry", async () => {
    const text = await reasonFor("Bearer tok_5544 and bearer eyJhbGciOiJIUzIabcdefg and Bearer abcdefghijklmnopqrst");
    expect(text).toBe("Bearer [REDACTED] and bearer [REDACTED] and Bearer [REDACTED]");
  });
});

test("creating a prompt asks for its name once on each route before the create", async () => {
  await withServer(
    (req) =>
      req.method === "POST"
        ? { status: 200, body: { result: { id: "t1", name: "new", template_version: "v1" } } }
        : { status: 400, body: { result: "No PromptTemplate matches the given query." } },
    async (options, sent) => {
      await new Prompt(new PromptTemplate({ name: "new", messages: [] }), options).open();
      expect(sent.map((line) => line.split(" ")[0])).toEqual(["GET", "GET", "POST"]);
    },
  );
});

test.each([429, 503])("a %i on a GET is still sent again", async (status) => {
  await withServer(
    () => ({ status, body: { message: "later" } }),
    async (options, sent) => {
      await failure(Prompt.listTemplates({ ...options, retryAttempts: 3 }));
      expect(sent).toHaveLength(3);
    },
  );
});

test("an error of a server that cannot be reached holds no key and no body at any depth", async () => {
  const options = { fiApiKey: API_KEY, fiSecretKey: SECRET_KEY, fiBaseUrl: NOTHING_LISTENS };
  const errors = [
    await failure(ProviderAPIKeyClient.setApiKey({ provider: ModelProvider.OPENAI, key: PROVIDER_KEY }, options)),
    await failure(Prompt.listTemplates({ ...options, retryAttempts: 1 })),
    await failure(Dataset.getDatasetConfig("d", { ...options, retryAttempts: 1 })),
  ];
  for (const error of errors) {
    expect(error.code).toBe("ECONNREFUSED");
    expect(inspect(error, { depth: null })).not.toContain("sentinel");
    expect(JSON.stringify(error)).not.toContain("sentinel");
  }
});

test("getMessage() of a dataset error is the reason, as message is", async () => {
  await withServer(
    () => ({ status: 400, body: { message: "Column name must be unique in dataset" } }),
    async (options) => {
      const error = await failure(Dataset.getDatasetConfig("d", options));
      expect(error.getMessage()).toBe("Column name must be unique in dataset");
    },
  );
});
