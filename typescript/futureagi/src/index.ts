export * from './api';
export * from './datasets';
export * from './kb';
export * from './prompt';
export * from './annotations';
export * from './queues';
export * from './utils';
// The generated platform client (`new Client()`), with its errors and models under `platform`.
export { Auth, Client, ClientConfig, RequestOptions } from './platform';
export * as platform from './platform';
// Snapshot clients reuse platform auth; leaf consumption requires a bound source adapter.
export { ContextClient } from './context';
export {
  SkillsClient,
  PartialLabelUpdateError,
  ProtectedLabelError,
  SkillMismatchError,
  SkillNotFoundError,
  StaleReleaseRevisionError,
} from './skills';
export type { SkillFile, SkillLabels, SkillPublication, SkillVersion } from './skills';
export * as telemetry from './telemetry';
export { withAgentScope, declareSkill, FutureAGISkillsSpanProcessor } from './telemetry';
