import { Client } from "../platform/client";
import * as operations from "../platform/_operations";
import { APIError, FutureAGIError, RedirectNotFollowedError, isRecord } from "../platform/errors";
import type { Operation, RequestArgs, RequestOptions } from "../platform/transport";
import { flattenHeaders } from "../utils/plain-http";
import { SnapshotClient } from "../context/client";
import { ConsumptionSource } from "../context/source";
import type {
  ResolutionLease,
  SnapshotIdentity,
  SnapshotSource,
} from "../context/types";
import {
  DEFAULT_PROTECTED_ON_NEW_SKILL,
  LABEL_NOTE_MAX,
  PUBLISH_OPTIONS,
  PUSH_OPTIONS,
  SET_LABELS_OPTIONS,
  PartialLabelUpdateError,
  ProtectedLabelError,
  SkillMismatchError,
  SkillNotFoundError,
  StaleReleaseRevisionError,
  checkDigest,
  checkEvidence,
  checkFrontmatterName,
  checkLabels,
  checkName,
  checkNote,
  checkOptions,
  checkRevision,
  checkVersion,
  classify,
  envelopeResult,
  isNamed,
  labelRevision,
  listPage,
  pushBody,
  pushedVersion,
  skillState,
} from "./write";
import type {
  PushParams,
  SkillFile,
  SkillLabels,
  SkillPublication,
  SkillState,
  SkillVersion,
} from "./write";

const LIST_PAGE_SIZE = 100;

/**
 * The operation with no unwrapping, so the `{status, result}` envelope is checked here before its result is read. A
 * body that is not JSON (NaN or Infinity included, which `JSON.parse` refuses) throws an APIError in the transport.
 */
function rawBody(op: Operation): Operation {
  return { ...op, unwrap: null, autoUnwrap: false };
}

const LIST_RAW = rawBody(operations.OP_SKILLS_LIST);
const PUBLISH_RAW = rawBody(operations.OP_SKILLS_PUBLISH);
const SET_LABEL_RAW = rawBody(operations.OP_SKILLS_SET_LABEL);

/**
 * The write pre-read: never redirected (a 3xx throws as an APIError, or as RedirectNotFollowedError when the runtime
 * hides it); the client's retries apply to this GET. The scope is checked before the GET is first sent, not again
 * before each retry of it.
 */
function readOptions(): RequestOptions {
  return { followRedirects: false };
}

/**
 * A write: sent once (never retried) and never redirected (a 3xx throws as an APIError, or as
 * RedirectNotFollowedError when the runtime hides it; either is a known failure).
 */
function writeOptions(): RequestOptions {
  return { maxRetries: 0, followRedirects: false };
}

const DEFAULT_IDEMPOTENCY_KEY =
  "A default Idempotency-Key header cannot be used with skill writes, which are sent once.";

const SCOPE_CHANGED =
  "The client's base URL, credentials or workspace changed during this skill call; " +
  "it stopped before sending its next request.";

/** The errors `callInScope` threw itself: their request was never sent. */
const SCOPE_STOPS = new WeakSet<FutureAGIError>();

/**
 * Whether a failed label request is known not to have been applied: a 3xx or 4xx answer from the server (a redirect
 * the runtime hides included), or this SDK's own stop on a changed scope, which throws before the request is sent.
 * Anything else (no response, an unreadable 2xx, a 5xx, a response that fails its checks) may have been applied.
 */
function outcomeKnown(error: unknown): boolean {
  if (error instanceof RedirectNotFollowedError) return true;
  if (error instanceof FutureAGIError && SCOPE_STOPS.has(error)) return true;
  return error instanceof APIError && error.status >= 300 && error.status < 500;
}

/** The headers that say whom a request acts as, then the workspace header (lower-case names). */
const SCOPE_HEADERS = ["authorization", "x-api-key", "x-secret-key", "x-workspace-id"] as const;

/**
 * Where a high-level write sends its requests and as whom: the client's base URL and, for each of SCOPE_HEADERS, its
 * value in the merged request headers (default headers included) or undefined when absent. Read once when the call
 * starts.
 */
interface WriteScope {
  readonly baseUrl: string;
  readonly headers: readonly (string | undefined)[];
}

function writeScope(platform: Client): WriteScope {
  const merged = platform.transport.headers(); // one entry per header name, whatever its letter case
  const byName = new Map<string, string>();
  for (const [name, value] of Object.entries(merged)) byName.set(name.toLowerCase(), value);
  return {
    baseUrl: platform.transport.config.baseUrl,
    headers: Object.freeze(SCOPE_HEADERS.map((name) => byName.get(name))),
  };
}

function sameScope(a: WriteScope, b: WriteScope): boolean {
  return a.baseUrl === b.baseUrl && a.headers.every((value, i) => value === b.headers[i]);
}

/**
 * One request of a high-level write. The client's scope is compared with the one the call started with right before
 * the request is built, in the same synchronous step: a changed base URL, credential or workspace throws
 * FutureAGIError and nothing is sent. The message names no header or value. The check runs once per request, before
 * its first attempt: writes are sent once, while a retry of the pre-read GET is not checked again.
 */
function callInScope(
  platform: Client,
  scope: WriteScope,
  op: Operation,
  args: RequestArgs,
  options: RequestOptions,
): Promise<unknown> {
  if (!sameScope(scope, writeScope(platform))) {
    const stop = new FutureAGIError(SCOPE_CHANGED);
    SCOPE_STOPS.add(stop);
    throw stop;
  }
  return platform.transport.call<unknown>(op, args, options);
}

/** Isolated leaf consumption. A custom source retains responsibility for authorization. */
export class SkillsClient extends SnapshotClient {
  private readonly consumption?: ConsumptionSource;
  private readonly platform?: Client;
  constructor(source: Client | SnapshotSource, options: { tracing?: boolean } = {}) {
    const consumption =
      source instanceof Client
        ? new ConsumptionSource(source, "skill", options)
        : undefined;
    super(consumption ?? (source as SnapshotSource), "skill", options);
    this.consumption = consumption;
    this.platform = source instanceof Client ? source : undefined;
  }
  checkAccess(
    identity: SnapshotIdentity,
    lease: ResolutionLease,
  ): Promise<void> {
    if (!this.consumption)
      throw new TypeError(
        "A custom SnapshotSource must supply its own live authorizer",
      );
    return this.consumption.checkAccess(identity, lease);
  }

  /**
   * Push a version without moving any label. The skill is the one named in the SKILL.md frontmatter. A push by name
   * is unconditional: it always creates the next version and is not compared against the skill's current head
   * version. `evidenceRunId` is sent with the push. Not retried automatically, and a redirect is never followed (it
   * throws as an APIError, or as RedirectNotFollowedError when the runtime hides it). Requires a platform `Client`
   * with API key auth and no default Idempotency-Key header (else TypeError).
   *
   * @throws {RangeError} for an invalid argument, before any request (the Python SDK raises ValueError). An explicit
   * null `note` or `acknowledgeWarnings` is invalid: omit it for the default. `params` accepts only the keys declared
   * here: any other key (a transport option such as `extraBody` or `maxRetries` included) throws RangeError.
   * @throws {ResponseValidationError} when the push answer names a skill that is not a valid skill name (the name is
   * not quoted).
   */
  async createVersion(
    files: SkillFile[],
    params: PushParams = {},
  ): Promise<SkillVersion> {
    const options = checkOptions(params, PUSH_OPTIONS);
    const platform = this.writer();
    const body = pushBody(files, options, { sendEvidence: true });
    const raw = await platform.transport.call<unknown>(PUBLISH_RAW, { body }, writeOptions());
    return pushedVersion(envelopeResult(raw, "push"));
  }

  /**
   * Move labels of the skill named `name` to `version`. Each move is checked against the skill's release revision
   * and the label's current version. Labels already at `version` are reported as unchanged, protected or not.
   * Labels the skill protects are never moved here: protected labels move only through a reviewed release request,
   * and a protected label in the request refuses the whole call before any label changes. Not retried
   * automatically, and a redirect is never followed (it throws as an APIError, or as RedirectNotFollowedError when
   * the runtime hides it). A client with a default Idempotency-Key header cannot write (TypeError). Before each
   * request is first sent, the call checks that the client still has the base URL, credentials and workspace (or its
   * absence, whether set directly or through default headers) it had when the call started: if one changed, that
   * request is not sent and FutureAGIError is thrown (after a label has moved, as the cause of
   * PartialLabelUpdateError with `outcomeUnknown` false). Each write is sent once, so each is checked; a retry of
   * the pre-read GET is not checked again, but the write after it is.
   *
   * @throws {RangeError} for an invalid argument, before any request (the Python SDK raises ValueError). An explicit
   * null `note` is invalid: omit it for the default. `params` accepts only the keys declared here: any other key
   * throws RangeError.
   */
  async setLabels(
    name: string,
    params: {
      version: number;
      labels: string[];
      expectedReleaseRevision?: number;
      expectedDigest?: string;
      note?: string;
      evidenceRunId?: string;
    },
  ): Promise<SkillLabels> {
    const options = checkOptions(params, SET_LABELS_OPTIONS);
    const platform = this.writer();
    checkName(name);
    const version = checkVersion(options.version);
    const labels = checkLabels(options.labels);
    const expectedRevision = checkRevision(options.expectedReleaseRevision);
    const expectedDigest = checkDigest(options.expectedDigest);
    const note = checkNote(options.note, LABEL_NOTE_MAX, "note");
    const evidenceRunId = checkEvidence(options.evidenceRunId);
    const scope = writeScope(platform);
    const state = await this.findSkill(platform, scope, name);
    if (!state) throw new SkillNotFoundError(name, 0);
    if (expectedRevision !== undefined && expectedRevision !== state.releaseRevision)
      throw new StaleReleaseRevisionError(expectedRevision, state.releaseRevision);
    return this.moveLabels(platform, scope, state, version, labels, {
      expectedDigest,
      note,
      evidenceRunId,
    });
  }

  /**
   * Push a version of the skill named `name`, then move `labels` to it. The SKILL.md frontmatter must name the
   * same skill. Labels are never sent with the push. A push by name is unconditional: it is not compared against
   * the skill's current head version. `evidenceRunId` is sent only with the label requests, not with the push.
   *
   * Labels the skill protects are never moved here: protected labels move only through a reviewed release request.
   * They are refused before the push, so nothing is written: on an existing skill, any requested label the skill
   * protects; on a skill that does not exist yet, any requested label a new skill protects by default (push with
   * `createVersion` first, then request the release). Unlike `setLabels`, a protected label is never reported as
   * unchanged here, even when it already points at the latest version or the push returns an existing version
   * (identical files): publish moves no protected label. If the pushed skill still protects a requested label, the
   * call throws ProtectedLabelError after the push; its `version` is the version the push created (it exists without
   * labels, and tags sent with the push were applied), or null when the push was unchanged and created nothing. A
   * push that names a skill that is not a valid skill name throws ResponseValidationError (the name is not quoted);
   * a different valid name throws SkillMismatchError. Not retried automatically, and a redirect is never followed
   * (it throws as an APIError, or as RedirectNotFollowedError when the runtime hides it). A client with a default
   * Idempotency-Key header cannot write (TypeError). Before each request is first sent, the call checks that the
   * client still has the base URL, credentials and workspace (or its absence, whether set directly or through
   * default headers) it had when the call started: if one changed, that request is not sent and FutureAGIError is
   * thrown (after a label has moved, as the cause of PartialLabelUpdateError with `outcomeUnknown` false). Each
   * write is sent once, so each is checked; a retry of the pre-read GET is not checked again, but the push after it
   * is.
   *
   * @throws {RangeError} for an invalid argument, before any request (the Python SDK raises ValueError). An explicit
   * null `note`, `labelNote` or `acknowledgeWarnings` is invalid: omit it for the default. `params` accepts only the
   * keys declared here: any other key (a transport option such as `extraBody` or `maxRetries` included) throws
   * RangeError.
   * @throws {ResponseValidationError} when the push answer names a skill that is not a valid skill name (the name is
   * not quoted), before any label moves.
   */
  async publish(
    name: string,
    files: SkillFile[],
    params: PushParams & {
      labels: string[];
      expectedReleaseRevision?: number;
      labelNote?: string;
    },
  ): Promise<SkillPublication> {
    const options = checkOptions(params, PUBLISH_OPTIONS);
    const platform = this.writer();
    checkName(name);
    if (Array.isArray(options.labels) && options.labels.length === 0)
      throw new RangeError("labels is empty: use create_version / createVersion for an unlabelled push");
    const labels = checkLabels(options.labels);
    const expectedRevision = checkRevision(options.expectedReleaseRevision);
    const labelNote = checkNote(options.labelNote, LABEL_NOTE_MAX, "labelNote");
    const evidenceRunId = checkEvidence(options.evidenceRunId);
    const body = pushBody(files, options, { expectedReleaseRevision: expectedRevision, sendEvidence: false });
    checkFrontmatterName(body.files, name);

    const scope = writeScope(platform);
    const before = await this.findSkill(platform, scope, name);
    if (before) {
      if (expectedRevision !== undefined && expectedRevision !== before.releaseRevision)
        throw new StaleReleaseRevisionError(expectedRevision, before.releaseRevision);
      const refused = labels.filter((label) => before.protectedLabels.has(label));
      if (refused.length) throw new ProtectedLabelError(before.skillId, refused, before.releaseRevision, null);
    } else {
      const refused = labels.filter((label) => DEFAULT_PROTECTED_ON_NEW_SKILL.has(label));
      if (refused.length) throw new ProtectedLabelError(null, refused, null, null);
    }

    const raw = envelopeResult(
      await callInScope(platform, scope, PUBLISH_RAW, { body }, writeOptions()),
      "push",
    );
    const version = pushedVersion(raw);
    const after = skillState(isRecord(raw) ? raw.skill : undefined);
    if (after.name !== name || (before !== null && after.skillId !== before.skillId))
      throw new SkillMismatchError(name, after.skillId, after.name, version.number, version.unchanged);
    // Backstop: protection is checked before "already there", so a protected label is refused even when it already
    // points at the version an unchanged push returned.
    const stillProtected = labels.filter((label) => after.protectedLabels.has(label));
    if (stillProtected.length)
      throw new ProtectedLabelError(
        after.skillId,
        stillProtected,
        after.releaseRevision,
        version.unchanged ? null : version.number,
      );
    const moved = await this.moveLabels(platform, scope, after, version.number, labels, {
      expectedDigest: version.digest,
      note: labelNote,
      evidenceRunId,
    });
    return Object.freeze({ version, labels: moved });
  }

  private writer(): Client {
    if (!this.platform)
      throw new TypeError("A custom SnapshotSource cannot write; pass a platform Client");
    if (this.platform.transport.config.auth?.type === "context")
      throw new TypeError("Skill writes need API-key authentication; a ContextAuth client cannot write");
    // Writes are sent once and carry no Idempotency-Key; a client default (any letter case) would go with each one.
    const defaults = flattenHeaders([this.platform.transport.config.defaultHeaders]);
    if (Object.keys(defaults).some((header) => header.trim().toLowerCase() === "idempotency-key"))
      throw new TypeError(DEFAULT_IDEMPOTENCY_KEY);
    return this.platform;
  }

  /**
   * The one skill named exactly `name`, or null. Every page is read, so a second exact match is never missed. A page
   * or item of the wrong shape throws ResponseValidationError rather than reading as "no skill".
   */
  private async findSkill(platform: Client, scope: WriteScope, name: string): Promise<SkillState | null> {
    const matches: unknown[] = [];
    for (let page = 1; ; page++) {
      const raw = await callInScope(
        platform,
        scope,
        LIST_RAW,
        { query: { search: name, sort: "name", page_size: LIST_PAGE_SIZE, page } },
        readOptions(),
      );
      const { items, last } = listPage(envelopeResult(raw, "skill list"), page);
      for (const item of items) if (isNamed(item, name)) matches.push(item);
      if (last) break;
    }
    if (matches.length > 1) throw new SkillNotFoundError(name, matches.length);
    return matches.length ? skillState(matches[0]) : null;
  }

  private async moveLabels(
    platform: Client,
    scope: WriteScope,
    state: SkillState,
    version: number,
    labels: readonly string[],
    options: {
      expectedDigest?: string;
      note: string;
      evidenceRunId?: string;
    },
  ): Promise<SkillLabels> {
    const { unchanged, protectedLabels, direct } = classify(state, version, labels);
    if (protectedLabels.length)
      throw new ProtectedLabelError(state.skillId, protectedLabels, state.releaseRevision, null);
    let revision = state.releaseRevision;
    const applied: string[] = [];
    for (const label of direct) {
      const body: Record<string, unknown> = {
        version,
        expected_release_revision: revision,
        expected_version: state.labels.get(label) ?? null, // null: the label must not exist yet
      };
      if (options.expectedDigest !== undefined) body.expected_digest = options.expectedDigest;
      if (options.note) body.note = options.note;
      if (options.evidenceRunId !== undefined) body.evidence_run_id = options.evidenceRunId;
      try {
        const raw = await callInScope(
          platform,
          scope,
          SET_LABEL_RAW,
          { path: { skill_id: state.skillId, label }, body },
          writeOptions(),
        );
        // A failure envelope throws here: on a later label it is an unknown outcome and no further label is tried.
        revision = labelRevision(envelopeResult(raw, "label write"), label, version);
      } catch (error) {
        if (!applied.length) throw error;
        throw new PartialLabelUpdateError(
          state.skillId,
          version,
          applied,
          label,
          revision,
          !outcomeKnown(error),
          error,
        );
      }
      applied.push(label);
    }
    return Object.freeze({
      skillId: state.skillId,
      version,
      applied: Object.freeze(applied),
      unchanged: Object.freeze(unchanged),
      releaseRevision: revision,
    });
  }
}
