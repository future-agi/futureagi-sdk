import { Prompt } from "../prompt/client";
import { PromptTemplate } from "../prompt/types";

const AUTH_OPTS = {
  fiApiKey: "test-key",
  fiSecretKey: "test-secret",
  fiBaseUrl: "https://api.example.test",
};

describe("Prompt.compile content normalization", () => {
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

    const before = localPrompt.compile({ country: "Japan" });
    const after = fetchedPrompt.compile({ country: "Japan" });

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

    expect(prompt.compile({ persona: "reviewer", subject: "this diagram" })).toEqual([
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

    expect(prompt.compile({ name: "Ada" })).toEqual([
      {
        role: "user",
        content: [
          { type: "text", text: "Hello Ada", cache_control: { type: "ephemeral" } },
        ],
      },
    ]);
  });
});
