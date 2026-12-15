import http from "node:http";
import { Annotation } from "../annotations/annotation";
import { KnowledgeBase } from "../kb/client";
import { Prompt } from "../prompt/client";
import { ModelConfig, PromptTemplate } from "../prompt/types";
import { InvalidAuthError } from "../utils/errors";

const API_KEY_SENTINEL = "fi_api_key_sentinel_9911";
const SECRET_KEY_SENTINEL = "fi_secret_key_sentinel_8822";
const BEARER_SENTINEL = "tok_sentinel_7733";
const FORBIDDEN_KEY_SUBSTRINGS = [
  API_KEY_SENTINEL,
  SECRET_KEY_SENTINEL,
  BEARER_SENTINEL,
  "sentinel_9911",
  "sentinel_8822",
  "sentinel_7733",
];

async function withStatusServer<T>(status: number, fn: (baseUrl: string) => Promise<T>): Promise<T> {
  const server = http.createServer((_req, res) => {
    res.writeHead(status, { "content-type": "application/json" });
    res.end(
      JSON.stringify({
        detail: `Invalid credentials ${API_KEY_SENTINEL} / ${SECRET_KEY_SENTINEL}`,
        message: `Rejected Authorization Bearer ${BEARER_SENTINEL}`,
        error: `apiKey=${API_KEY_SENTINEL}, secretKey=${SECRET_KEY_SENTINEL}`,
        result: `Bad key: ${API_KEY_SENTINEL}`,
      }),
    );
  });
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", () => resolve()));
  const addr = server.address();
  const port = typeof addr === "object" && addr ? addr.port : 0;
  try {
    return await fn(`http://127.0.0.1:${port}`);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
}

function assertZeroKeyBytes(error: unknown): void {
  expect(error).toBeInstanceOf(InvalidAuthError);
  const err = error as InvalidAuthError;
  for (const surface of [err.message, err.getMessage(), err.toString(), String(err)]) {
    for (const secret of FORBIDDEN_KEY_SUBSTRINGS) {
      expect(surface).not.toContain(secret);
    }
  }
}

function authOpts(baseUrl: string) {
  return {
    fiApiKey: API_KEY_SENTINEL,
    fiSecretKey: SECRET_KEY_SENTINEL,
    fiBaseUrl: baseUrl,
    allowInsecureHttp: true,
    timeout: 2000,
  };
}

function makePrompt(baseUrl: string) {
  return new Prompt(
    new PromptTemplate({
      id: "tmpl-1",
      name: "my-template",
      version: "v1",
      messages: [{ role: "user", content: "hi" }],
      model_configuration: new ModelConfig({ model_name: "gpt-4o-mini" }),
      variable_names: {},
    }),
    authOpts(baseUrl),
  );
}

const SIXTEEN_AUTH_CASES: Array<[string, number, (baseUrl: string) => Promise<unknown>]> = [
  ["01-annotation-get-labels-401", 401, (url) => new Annotation(authOpts(url)).getLabels()],
  ["02-annotation-get-labels-403", 403, (url) => new Annotation(authOpts(url)).getLabels()],
  ["03-annotation-list-projects-401", 401, (url) => new Annotation(authOpts(url)).listProjects()],
  ["04-annotation-list-projects-403", 403, (url) => new Annotation(authOpts(url)).listProjects()],
  [
    "05-annotation-log-401",
    401,
    (url) => new Annotation(authOpts(url)).logAnnotations([{ "context.span_id": "sp-1", "annotation.notes": "hi" }]),
  ],
  [
    "06-annotation-log-403",
    403,
    (url) => new Annotation(authOpts(url)).logAnnotations([{ "context.span_id": "sp-1", "annotation.notes": "hi" }]),
  ],
  ["07-kb-list-401", 401, (url) => new KnowledgeBase(undefined, authOpts(url)).listKbs()],
  ["08-kb-list-403", 403, (url) => new KnowledgeBase(undefined, authOpts(url)).listKbs()],
  [
    "09-kb-delete-name-401",
    401,
    (url) => new KnowledgeBase(undefined, authOpts(url)).deleteKb({ kbNames: "my-kb" }),
  ],
  [
    "10-kb-update-name-403",
    403,
    (url) => new KnowledgeBase(undefined, authOpts(url)).updateKb({ kbName: "my-kb", newName: "next-kb" }),
  ],
  [
    "11-kb-delete-files-401",
    401,
    (url) => new KnowledgeBase(undefined, authOpts(url)).deleteFilesFromKb({ kbName: "my-kb", fileNames: ["a.txt"] }),
  ],
  [
    "12-kb-init-lookup-403",
    403,
    async (url) => {
      const kb = new KnowledgeBase("my-kb", authOpts(url));
      await new Promise((r) => setTimeout(r, 80));
      const initError = (kb as any)._initError;
      if (initError) throw initError;
      return kb.listKbs();
    },
  ],
  ["13-prompt-get-by-name-401", 401, (url) => Prompt.getTemplateByName("my-template", authOpts(url))],
  ["14-prompt-get-by-name-403", 403, (url) => Prompt.getTemplateByName("my-template", authOpts(url))],
  ["15-prompt-save-draft-401", 401, (url) => makePrompt(url).saveCurrentDraft()],
  ["16-prompt-commit-403", 403, (url) => makePrompt(url).commitCurrentVersion("msg")],
];

describe("OME-96 HTTP 401/403 -> InvalidAuthError parity & 16-case 0-key-byte check", () => {
  test.each(SIXTEEN_AUTH_CASES)(
    "%s throws InvalidAuthError with 0 key bytes",
    async (_name, status, invoke) => {
      await withStatusServer(status, async (baseUrl) => {
        let caught: unknown;
        try {
          await invoke(baseUrl);
        } catch (error) {
          caught = error;
        }
        assertZeroKeyBytes(caught);
      });
    },
  );
});
