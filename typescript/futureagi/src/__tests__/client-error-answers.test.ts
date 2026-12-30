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
import { ModelProvider } from "../api/types";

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

test("a 403 does not repeat the credentials that the server echoes", async () => {
  const body = { message: `no access for ${API_KEY} / ${SECRET_KEY}, Bearer tok_sentinel_5544` };
  await withServer(
    () => ({ status: 403, body }),
    async (options) => {
      for (const [, call] of CALLS) {
        const error = await failure(call(options));
        expect(error.message).toContain("no access for");
        expect(inspect(error, { depth: null })).not.toContain("sentinel");
      }
    },
  );
});

test("a 401 keeps its fixed text about the keys", async () => {
  await withServer(
    () => ({ status: 401, body: { message: "some other text" } }),
    async (options) => {
      const error = await failure(Prompt.listTemplates(options));
      expect(error).toBeInstanceOf(InvalidAuthError);
      expect(error.message).toContain("check your API key");
    },
  );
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
