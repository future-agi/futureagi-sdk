// What a user's project sees: compiled against the *packed* package (scripts/check-consumer.sh),
// not against this repository's sources. An internal build can pass while a public call does not
// type-check; this file holds the calls that must. Nothing here runs: `declare const c`.
//
// Each block names the review finding it guards (nik13, PR #35, 2026-11-03).

import { Client } from "@future-agi/sdk";
import type { Auth, JsonValue, RequestOptions, WaitOptions } from "@future-agi/sdk/platform";
import { APIConnectionError, WaitTimeoutError, openQuestion } from "@future-agi/sdk/platform";
import type { DashboardDetail, EvalGroupMember, EvalsGroupsGetResult, KnowledgeBaseItem, PromptsRunResult } from "@future-agi/sdk/platform/models";

declare const c: Client;

// JSON-value inputs take a string, a boolean or a number as much as an object.
await c.prompts.run("p1", { version: "v1", is_run: "prompt" });
await c.prompts.run("p1", { version: "v1", is_run: false });
await c.scores.create({ source_type: "dataset_row", source_id: "r1", label_id: "l1", value: 0.7 });
const anyJson: JsonValue = { nested: [1, "two", null, { three: true }] };
await c.prompts.run("p1", { version: "v1", placeholders: anyJson });

// A PATCH is a partial update: a description-only dashboard update compiles.
await c.dashboards.update("d1", { description: "description only" });

// A create answers with the detail, so the returned identifier feeds the next call.
const receipt: PromptsRunResult = await c.prompts.run("p1", { version: "v1" });
const templateId: string | null | undefined = receipt.template_id;
const dashboard: DashboardDetail = await c.dashboards.create({ name: "review" });
await c.dashboards.get(dashboard.id!);
const kb: KnowledgeBaseItem = await c.knowledgeBases.create({ name: "k", chunk_size: 256 });
await c.knowledgeBases.get(kb.id!);
await c.knowledgeBases.delete(kb.id!);

// Every kind of bytes the client uploads is a valid file argument.
const bytes = new Uint8Array([104, 105]);
await c.fileKnowledgeBases.create({ name: "k", file: ["./a.txt", bytes, bytes.buffer, new DataView(bytes.buffer), new Uint16Array(1)] });
await c.fileKnowledgeBases.create({ name: "k", file: [{ name: "a", data: bytes.buffer }, { name: "b", data: [104, 105] }, { name: "c", data: "text" }] });
// @ts-expect-error A URL is not a file argument.
await c.fileKnowledgeBases.create({ name: "k", file: [new URL("file:///a.txt")] });

// An eval group detail nests the group under eval_group, beside its members.
const groupDetail: EvalsGroupsGetResult = await c.evals.groups.get("g1");
const groupName: string | null | undefined = groupDetail.eval_group?.name;
const groupMember: EvalGroupMember | null | undefined = groupDetail.members?.[0];
const memberName: string | null | undefined = groupMember?.name;
export { groupName, memberName };

// A type name that was published stays: code written against 0.4.0 names the result of models.list and its rows, in both
// directions (what the call returns, and what a stub of it returns).
import type { models } from "@future-agi/sdk/platform";
import type { ModelHubPaginatedResponse } from "@future-agi/sdk/platform/models";
type OwnModelRow = { model_name: string; tier: number };
const modelPage: models.ModelHubPaginatedResponse = await c.models.list();
const ownModelRows = modelPage.results as OwnModelRow[];
const modelFixture: ModelHubPaginatedResponse = { count: 1, results: [{ model_name: "m", tier: 1 }] };
const modelStub: Pick<Client["models"], "list"> = { list: async (): Promise<ModelHubPaginatedResponse> => modelFixture };
export { modelStub, ownModelRows };

// The simulation wait helpers and their exported types.
const waitFast: WaitOptions = { pollIntervalMs: 10, timeoutMs: 1000 };
const built = await c.simulation.waitForJob("j1", waitFast);
const question: Record<string, unknown> | null = openQuestion(built);
const run: { job: Record<string, unknown>; executionStatus: string | null } = await c.simulation.waitForRun("j1", { testExecutionId: "te1" });
const timedOut: Error = new WaitTimeoutError("job j1", 1000);
await c.simulation.jobs.uploadSources({ files: [{ name: "a.py", data: "a" }], paths: ["a.py"] });
export { question, run, timedOut };

// The escape hatches keep their types.
await c.request("GET", "/x/", { unwrap: null });
for await (const prompt of c.prompts.list({}, { extraQuery: { team: "x" } })) {
  prompt.name;
}

// Exclusive auth and continuation options survive package export/declaration generation.
const contextAuth: Auth = { type: "context", credential: "synthetic-context" };
const context = new Client({ auth: contextAuth, workspaceId: "workspace-1" });
const options: RequestOptions = { resolutionId: "lease", idempotencyKey: "operation" };
await context.request("GET", "/fixture/download/", { decode: "bytes" }, options);
new Client({ auth: { type: "api_key", apiKey: "key", secretKey: "secret" } });
// @ts-expect-error Mixed authentication must be rejected for package consumers.
new Client({ auth: contextAuth, apiKey: "broad", secretKey: "broad" });
// @ts-expect-error A Context credential cannot include paired keys.
const mixed: Auth = { type: "context", credential: "synthetic", apiKey: "broad", secretKey: "broad" };

// Public snapshot subpaths must carry usable declarations in the packed package.
import { ContextClient, type VerifiedSnapshot, type SnapshotSource } from "@future-agi/sdk/context";
import { SkillsClient } from "@future-agi/sdk/skills";
import { ContextClient as RootContextClient, SkillsClient as RootSkillsClient } from "@future-agi/sdk";
const snapshots = new ContextClient(context);
const snapshot = await snapshots.resolve("team-policy", { label: "production" });
const verified: VerifiedSnapshot = await snapshot.readAll();
const text: string = await snapshot.readFile("AGENTS.md");
const sourceText: string | undefined = verified.files["AGENTS.md"];
declare const leafSource: SnapshotSource;
const leaf = await new SkillsClient(leafSource).resolve("refund", { version: 2 });
await leaf.readFile("SKILL.md");
new RootContextClient(context);
new RootSkillsClient(leafSource);
const onlineSkills = new SkillsClient(context);
const onlineLeaf = await onlineSkills.resolve("refund", { version: 2 });
await onlineSkills.checkAccess(onlineLeaf.identity, onlineLeaf.manifest.lease);
await snapshots.checkAccess(snapshot.identity, snapshot.manifest.lease);
await context.contexts.readFile("resource-id", 7, {path: "AGENTS.md", resolution_id: "lease"});
await context.skillConsumption.manifest("resource-id", 7, {resolution_id: "lease", file_offset: 25});
await c.contextCredentials.issue({purpose: "consume", grants: [{kind: "skill", resource_id: "resource-id", labels: ["production"], version_ids: []}], binding_ids: [], expires_at: "2026-12-01T00:00:00Z", idempotency_key: "operation-id"});
// @ts-expect-error A selector is exclusive, not both label and version.
await snapshots.resolve("team-policy", { label: "production", version: 2 });

// The `cause` of a connection error has the type that any Error has: it can be set, and declared in a subclass.
export class OwnConnectionError extends APIConnectionError { cause?: Error; }
export const setCause = (error: APIConnectionError) => { error.cause = new Error("x"); };

export { templateId, mixed, text, sourceText };
