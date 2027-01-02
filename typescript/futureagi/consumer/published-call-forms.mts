// Calls that compiled against 0.4.0 and must go on to compile (scripts/check-consumer.sh). Nothing here runs.

import { Client } from "@future-agi/sdk";
import { type EvalsTasksCreateParams, type RequestOptions, type SimulationJobsGetParams, type UsageOverviewParams, Projects, SimulationJobsResource, Transport } from "@future-agi/sdk/platform";

declare const c: Client;
declare const transport: Transport;

// The request options in the place where they were, written out and in a variable.
const options: RequestOptions = { headers: { "X-Team": "blue" }, timeout: 5000 };
await c.models.list({ headers: { "X-Team": "blue" }, extraQuery: { limit: 50 } });
await c.models.list(options);
await c.projects.get("p1", options);
await c.simulation.environments.get("e1", options);
await c.simulation.jobs.get("j1", options);
await c.models.list({ limit: 50 }, options);
// @ts-expect-error Neither a parameter nor a request option.
await c.projects.get("p1", { unknown: true });

const overview: UsageOverviewParams = { period: "2026-12", workspace_id: "w1" };
await c.usage.overview(overview);
const task: EvalsTasksCreateParams = {
  project: "p1", name: "n", sampling_rate: 100, run_type: "historical", evals: ["e1"], start_time: "2026-01-01T00:00:00Z", end_time: null,
};
await c.evals.tasks.create(task);

// An own class in the place of one of the client's.
class OwnProjects extends Projects {
  get(id: string, own?: RequestOptions) {
    return super.get(id, own);
  }
}
class OwnJobs extends SimulationJobsResource {
  get(id: string, params?: SimulationJobsGetParams, own?: RequestOptions) {
    return super.get(id, params, own);
  }
}
new Client({ resources: { projects: OwnProjects } });
c.simulation.jobs = new OwnJobs(transport);
