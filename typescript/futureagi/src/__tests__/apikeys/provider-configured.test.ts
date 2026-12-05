// isProviderConfigured reports "not configured" only for the API's own 404 answer. Any other error reaches the
// caller, including one whose text merely contains "404" (a host name, a port or a refusal message).
import { APIKeyManager } from "../../api/apikeys";
import { ModelProvider } from "../../api/types";

const ENV = ["FI_API_KEY", "FI_SECRET_KEY"] as const;
let saved: Record<string, string | undefined>;

beforeEach(() => {
  saved = Object.fromEntries(ENV.map((name) => [name, process.env[name]]));
  process.env.FI_API_KEY = "synthetic-api-key";
  process.env.FI_SECRET_KEY = "synthetic-secret-key";
  APIKeyManager.resetInstance();
});

afterEach(() => {
  for (const name of ENV) {
    if (saved[name] === undefined) delete process.env[name];
    else process.env[name] = saved[name];
  }
  jest.restoreAllMocks();
  APIKeyManager.resetInstance();
});

function managerFailingWith(error: Error): APIKeyManager {
  const manager = APIKeyManager.getInstance();
  jest.spyOn(manager, "getProviderApiKey").mockRejectedValue(error);
  return manager;
}

test("the API's 404 answer means the provider is not configured", async () => {
  const manager = managerFailingWith(new Error("API Key Error [404]: No API key for openai"));
  await expect(manager.isProviderConfigured(ModelProvider.OPENAI)).resolves.toBe(false);
});

test.each([
  ["a refusal naming a host:port that contains 404", "Requests that carry credentials are not sent over plain http to keys.example:40404."],
  ["a connection error to a port that contains 404", "connect ECONNREFUSED 127.0.0.1:34041"],
  ["another API status whose text mentions 404", "API Key Error [500]: upstream 404 while reading keys"],
])("%s reaches the caller", async (_name, message) => {
  const error = new Error(message);
  const manager = managerFailingWith(error);
  await expect(manager.isProviderConfigured(ModelProvider.OPENAI)).rejects.toBe(error);
});

test("validateRequiredProviders still names a provider the API reports as not configured", async () => {
  const manager = managerFailingWith(new Error("API Key Error [404]: No API key for openai"));
  await expect(manager.validateRequiredProviders([ModelProvider.OPENAI])).rejects.toThrow("Missing required provider API keys: openai");
});
