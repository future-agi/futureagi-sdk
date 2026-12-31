import { Prompt } from "../prompt/client";
import { PromptTemplate } from "../prompt/types";

const AUTH_OPTS = {
  fiApiKey: "test-key",
  fiSecretKey: "test-secret",
  fiBaseUrl: "https://api.example.test",
};

describe("Prompt.compile variables", () => {
  const compile = (content: string, variables: Record<string, string>) =>
    new Prompt({ name: "p", messages: [{ role: "user", content }] } as PromptTemplate, AUTH_OPTS).compile(variables)[0].content;

  it.each(["first name", "user-id", "prénom", "user.name", "日本"])("fills {{%s}}, with or without spaces around it", (name) => {
    expect(compile(`{{${name}}}/{{ ${name} }}`, { [name]: "$& v" })).toBe("$& v/$& v");
  });

  it("keeps a variable without a value, a plain name without the spaces around it", () => {
    expect(compile("{{ a }} {{b}} {{constructor}} {{ a.b }} {{ first name }}", { b: "" })).toBe("{{a}}  {{constructor}} {{ a.b }} {{ first name }}");
  });
});

describe("Prompt.compile", () => {
  it("keeps every message and its text parts, also those in a placeholder", () => {
    const text = (value: string) => [{ type: "text", text: value }];
    const messages = [
      { role: "system", content: text("") },
      { type: "placeholder", name: "history" },
      { role: "user", content: [...text("Hi {{n}}"), ...text(", {{ missing }}")] },
      { role: "user", content: "Bye {{n}}" },
      { role: "assistant", content: [] },
      { role: "assistant", content: null },
    ];
    const history = [{ role: "system", content: "" }, { role: "user", content: text("I am {{n}}") }];
    const prompt = new Prompt({ name: "p", messages } as unknown as PromptTemplate, AUTH_OPTS);
    expect(prompt.compile({ n: "Ann", history } as never)).toEqual([
      { role: "system", content: text("") },
      { role: "system", content: "" },
      { role: "user", content: text("I am Ann") },
      { role: "user", content: [...text("Hi Ann"), ...text(", {{missing}}")] },
      { role: "user", content: "Bye Ann" },
      { role: "assistant", content: [] },
      { role: "assistant", content: "" },
    ]);
    expect(prompt.compile({ n: "Ann", history } as never, { plainText: true })).toEqual([
      { role: "user", content: "I am Ann" },
      { role: "user", content: "Hi Ann, {{missing}}" },
      { role: "user", content: "Bye Ann" },
      { role: "assistant", content: "" },
      { role: "assistant", content: "" },
    ]);
  });
});

describe("Prompt.compile with plainText", () => {
  it("matches pre-fetch and post-fetch compiled messages without empty system message", () => {
    const userText = "V1: What\x27s the capital of {{country}}? Answer with one word.";

    const localPrompt = new Prompt(
      {
        name: "capital-prompt",
        messages: [{ role: "user", content: userText }],
      } as PromptTemplate,
      AUTH_OPTS,
    );

    const fetchedPrompt = new Prompt(
      {
        name: "capital-prompt",
        version: "v1",
        messages: [
          { role: "system", content: [{ type: "text", text: "" }] },
          { role: "user", content: [{ type: "text", text: userText }] },
        ],
      } as PromptTemplate,
      AUTH_OPTS,
    );

    const before = localPrompt.compile({ country: "Japan" }, { plainText: true });
    const after = fetchedPrompt.compile({ country: "Japan" }, { plainText: true });

    expect(before).toEqual([
      { role: "user", content: "V1: What\x27s the capital of Japan? Answer with one word." },
    ]);
    expect(after).toEqual(before);
  });

  it("preserves non-empty system messages and multimodal parts", () => {
    const originalParts = [
      { type: "text", text: "Describe {{subject}}." },
      { type: "image_url", image_url: { url: "https://example.com/a.png" } },
    ];
    const prompt = new Prompt(
      {
        name: "multimodal-prompt",
        messages: [
          { role: "system", content: [{ type: "text", text: "Act as {{persona}}." }] },
          { role: "user", content: originalParts },
        ],
      } as PromptTemplate,
      AUTH_OPTS,
    );

    expect(prompt.compile({ persona: "reviewer", subject: "this diagram" }, { plainText: true })).toEqual([
      { role: "system", content: "Act as reviewer." },
      {
        role: "user",
        content: [
          { type: "text", text: "Describe this diagram." },
          { type: "image_url", image_url: { url: "https://example.com/a.png" } },
        ],
      },
    ]);
    expect(originalParts[0].text).toBe("Describe {{subject}}.");
  });

  it("preserves text blocks with extra provider metadata", () => {
    const prompt = new Prompt(
      {
        name: "cached-prompt",
        messages: [
          { role: "system", content: [{ type: "text", text: "   " }] },
          {
            role: "user",
            content: [
              { type: "text", text: "Hello {{name}}", cache_control: { type: "ephemeral" } },
            ],
          },
        ],
      } as PromptTemplate,
      AUTH_OPTS,
    );

    expect(prompt.compile({ name: "Ada" }, { plainText: true })).toEqual([
      {
        role: "user",
        content: [
          { type: "text", text: "Hello Ada", cache_control: { type: "ephemeral" } },
        ],
      },
    ]);
  });
});
