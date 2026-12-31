// Every entry point must type-check from a CommonJS project too: `require` needs declarations of the CommonJS build.
import { Client } from "@future-agi/sdk";
import { ContextClient } from "@future-agi/sdk/context";
import { JestExperimentReporter } from "@future-agi/sdk/experiments/reporter";
import { runExperiment } from "@future-agi/sdk/experiments";
import { NotFoundError } from "@future-agi/sdk/platform";
import type { DashboardDetail } from "@future-agi/sdk/platform/models";
import { Sandboxes } from "@future-agi/sdk/sandbox";
import { SkillsClient } from "@future-agi/sdk/skills";
import { configure } from "@future-agi/sdk/telemetry";

export const values = [Client, ContextClient, JestExperimentReporter, runExperiment, NotFoundError, Sandboxes, SkillsClient, configure];
export type Dashboard = DashboardDetail;
