import type { Context, Span, TracerProvider } from "@opentelemetry/api";
import type { Selector, SnapshotIdentity } from "../context/types";
import { activeContext, allowlisted, Attributes, carrierSource, CARRIER_KEY, mode, provider, recording, safe, SCOPE_KEY, setAttributes } from "./otel";
import { agentIdentity, fillIdentity, inheritedSource, writeContextName } from "./agent-name";
import { closure, errorType, identityAttrs, linkedSkill, selectorAttrs, SnapshotLike, validIdentity } from "./identity";
import { checkedFilesRead, FILES_READ_PREFIX, filesReadAttrs, manifestVerified, ORDINAL, versionPaths } from "./files-read";
import type { FilesReadAttributes } from "./files-read";
import { deliveryState, ScopeState } from "./registry";
import { logFirstLoad, recordLastLoad } from "./status";

export interface ReadTicket {
  readonly parent: Context;
  readonly current: Span;
  readonly provider?: TracerProvider;
  readonly started: number;
}
interface DeliveryTicket extends ReadTicket {
  readonly state: ScopeState;
  readonly mode: "on" | "load_only";
}
// version is undefined when the manifest does not hash to its identity digest.
interface FilesReadInput { readonly version: readonly string[] | undefined; readonly reads: readonly string[] }
export function beginRead(enabled = true): ReadTicket | undefined {
  if (!enabled || mode() === "off") return undefined;
  return safe(() => {
    logFirstLoad();
    const parent = activeContext();
    const current = recording(parent);
    if (!parent || !current) return undefined;
    return { parent, current, provider: provider().value, started: Date.now() };
  });
}
// Capture parent/time before I/O, not the mode or a writable attribution state.
// Completion selects which evidence store can be mutated; off never records.
function atCompletion(ticket: ReadTicket): DeliveryTicket | undefined {
  const activeMode = mode();
  if (activeMode === "off") return undefined;
  const { current, parent } = ticket;
  const traceId = current.spanContext().traceId;
  const explicit = parent.getValue(SCOPE_KEY) as ScopeState | undefined;
  const state = deliveryState(traceId, activeMode, explicit);
  if (!explicit && Object.keys(state.attrs).length === 0) {
    const source = carrierSource(parent.getValue(CARRIER_KEY));
    state.attrs = allowlisted(source);
    state.agentSource = inheritedSource(source);
  }
  // Framework identity belongs to the active span. scopeAttrs overlays it on
  // this evidence only; it must not become a later sibling's standing name.
  return { ...ticket, state, mode: activeMode };
}
function scopeAttrs(ticket: DeliveryTicket): Attributes {
  const attrs = Object.fromEntries(Object.entries(ticket.state.attrs).filter(([key]) => /^(fi\.context\.(id|version_id|digest|name|version|requested_label|requested_version|binding_id|session_id)|gen_ai\.agent\.(name|id))$/.test(key)));
  const {name, id, automatic} = agentIdentity(ticket.current);
  if (name !== undefined && !automatic) attrs['gen_ai.agent.name'] = name;
  if (id !== undefined) attrs['gen_ai.agent.id'] = id;
  return allowlisted(attrs);
}
function emit(ticket: DeliveryTicket, name: string, attrs: Attributes, failed = false, filesRead: FilesReadAttributes = {}): boolean {
  if (!ticket.provider) return false;
  const files = checkedFilesRead({ ...attrs, ...filesRead });
  if (!files) return false; // Malformed files_read: no span, so nothing is recorded as reported.
  const extra = Object.entries(files);
  const plain = Object.entries(attrs).filter(([key]) => !key.startsWith(FILES_READ_PREFIX)).slice(0, 64 - extra.length);
  const span = ticket.provider.getTracer(name === "context.load" ? "futureagi.context" : "futureagi.skills")
    .startSpan(name, { kind: 0, startTime: ticket.started }, ticket.parent);
  const recorded = span.isRecording();
  try {
    if (recorded) {
      setAttributes(span, Object.fromEntries(plain));
      for (const [key, value] of extra) span.setAttribute(key, typeof value === "number" ? value : [...(value as readonly number[])]);
      if (failed) span.setStatus({ code: 2 }); // ERROR; never record exception messages/content.
    }
  } finally { span.end(); }
  return recorded;
}
function enrich(ticket: DeliveryTicket, resetSkills = false): void {
  // An explicit scope may have been entered inside an ancestor span shared by
  // parallel agents. Never mutate that ancestor; its future children read the
  // scope carrier. Current-span enrichment is the automatic-mode contract.
  if (ticket.parent.getValue(SCOPE_KEY)) return;
  if (ticket.mode === "on" && mode() === "on") {
    const explicit = (ticket.current as Span & { attributes?: Attributes }).attributes;
    // OTel has setters, not a delete operation. On an already enriched span
    // replace its previous context's list with a truthful empty list/count.
    if (resetSkills && explicit?.["fi.skills.count"] !== undefined) {
      setAttributes(ticket.current, { "fi.skills.version_ids": [], "fi.skills.ids": [], "fi.skills.refs": [],
        "fi.skills.count": 0, ...(explicit["fi.skills.truncated"] === undefined ? {} : { "fi.skills.truncated": false }) });
    }
    const {nameWritable, idWritable} = agentIdentity(ticket.current);
    const { ["gen_ai.agent.name"]: name, ["gen_ai.agent.id"]: id, ...rest } = ticket.state.attrs;
    setAttributes(ticket.current, Object.fromEntries(Object.entries(rest).filter(([key]) =>
      !key.startsWith("gen_ai.agent.") || explicit?.[key] === undefined)));
    if (idWritable && id !== undefined) fillIdentity(ticket.current, "gen_ai.agent.id", id);
    if (nameWritable && name !== undefined) {
      if (ticket.state.agentSource === "context" && typeof name === "string") writeContextName(ticket.current, name);
      else fillIdentity(ticket.current, "gen_ai.agent.name", name);
    }
  }
}
function loadContext(ticket: DeliveryTicket, snapshot: SnapshotLike, enrichCurrent = true): void {
  const attrs = identityAttrs(snapshot.identity, snapshot.manifest.requested);
  const version = snapshot.identity.versionId;
  if (!attrs["fi.context.version_id"]) return;
  const changed = ticket.state.attrs["fi.context.version_id"] !== version;
  ticket.state.selectContext(attrs, snapshot.identity.name);
  const links = closure(snapshot);
  // Do not assert an empty closure when lazy manifest metadata does not supply it.
  const linked: Attributes = links ? { "fi.context.linked_skill_version_ids": links.map(link => link.identity.versionId) } : {};
  if (!ticket.state.history.contexts.has(version) && emit(ticket, "context.load", { ...scopeAttrs(ticket), ...attrs, ...linked })) ticket.state.history.contexts.add(version);
  if (enrichCurrent) enrich(ticket, changed);
}
function loadSkill(ticket: DeliveryTicket, id: SnapshotIdentity, selector: Selector, via: string, evidence: string, root: boolean, extra: Attributes = {}, files?: FilesReadInput): void {
  if (!validIdentity(id)) return;
  const attrs: Attributes = { ...identityAttrs(id, selector), ...scopeAttrs(ticket),
    "fi.skill.load.via": via, "fi.skill.load.evidence": evidence,
    "fi.skill.load.cached": false, "fi.skill.load.root_file": root, ...extra };
  const history = ticket.state.history;
  const key = `${id.versionId}:${evidence}`;
  if (files === undefined) {
    if (!history.loads.has(key) && emit(ticket, "skill.load", attrs)) { history.loads.add(key); recordLastLoad(id.name, id.version, evidence); }
  } else if (files.version !== undefined) {
    const recorded = history.filesRead.get(key) ?? BigInt(0);
    const built = filesReadAttrs(files.version, files.reads, recorded);
    const checked = built ? checkedFilesRead({ ...built.attrs }) : undefined;
    if (built && checked && emit(ticket, "skill.load", attrs, false, built.attrs)) {
      // The recorded bits come from the checked ordinals, never from the builder's own mask.
      let bits = BigInt(0);
      for (const ordinal of checked[ORDINAL] ?? []) bits |= BigInt(1) << BigInt(ordinal);
      history.filesRead.set(key, recorded | bits);
      recordLastLoad(id.name, id.version, evidence);
    }
  }
  if (ticket.mode === "on") ticket.state.addSkill(attrs);
  enrich(ticket);
}
function filesInput(snapshot: SnapshotLike, mount: string, path?: string): FilesReadInput {
  if (!manifestVerified(snapshot.manifest)) return { version: undefined, reads: [] };
  const version = versionPaths(snapshot.manifest.files, mount);
  return { version, reads: path === undefined ? version : [path.slice(mount.length)] };
}
export function enterContext(snapshot: SnapshotLike): void {
  const read = beginRead();
  const delivery = read && atCompletion(read);
  if (delivery) loadContext(delivery, snapshot, false);
}
export function finishRead(read: ReadTicket | undefined, snapshot: SnapshotLike, path?: string): void {
  if (!read) return;
  safe(() => {
    const ticket = atCompletion(read);
    if (!ticket) return;
    if (snapshot.identity.kind === "skill") {
      loadSkill(ticket, snapshot.identity, snapshot.manifest.requested, path === undefined ? "sdk.read_all" : "sdk.read_file", "delivered", path === undefined || path === "SKILL.md", {
        "fi.skill.files": snapshot.manifest.files.length,
        "fi.skill.bytes": snapshot.manifest.files.reduce((total, file) => total + file.sizeBytes, 0),
      }, filesInput(snapshot, "", path));
    } else if (path === undefined || path === "AGENTS.md") loadContext(ticket, snapshot);
    else {
      const link = linkedSkill(snapshot, path);
      if (link) {
        loadContext(ticket, snapshot);
        loadSkill(ticket, link.identity, link.requested, "context.read", "delivered", path === `${link.mount}SKILL.md`, { "fi.skill.via_context.version_id": snapshot.identity.versionId }, filesInput(snapshot, link.mount, path));
      }
    }
  });
}
export function failRead(read: ReadTicket | undefined, snapshot: SnapshotLike, error: unknown, path?: string): void {
  if (!read) return;
  safe(() => {
    const ticket = atCompletion(read);
    if (!ticket) return;
    const link = path ? linkedSkill(snapshot, path) : undefined;
    // A context selector is not a child's selector. Until the consumption
    // interface supplies verified closure metadata, omit an unattributable
    // child failure rather than falsely matching a skill named like its context.
    if (snapshot.identity.kind === "agent_context" && path?.startsWith("skills/") && !link) return;
    const name = link?.identity.name ?? snapshot.identity.name;
    const selector = link?.requested ?? snapshot.manifest.requested;
    const type = errorType(error);
    const key = JSON.stringify([name, selector, type]);
    if (ticket.state.history.failures.has(key)) return;
    const via = snapshot.identity.kind === "agent_context" ? "context.read" : path === undefined ? "sdk.read_all" : "sdk.read_file";
    if (emit(ticket, "skill.load", { ...scopeAttrs(ticket), "fi.skill.name": name, ...selectorAttrs(selector), "fi.skill.load.via": via, "error.type": type }, true)) ticket.state.history.failures.add(key);
  });
}
export function declareIdentity(id: SnapshotIdentity, selector: Selector, via: "explicit" | "lock", cached: boolean): void {
  const read = beginRead();
  if (read) safe(() => {
    const ticket = atCompletion(read);
    if (ticket) loadSkill(ticket, id, selector, via, "declared", true, { "fi.skill.load.cached": cached });
  });
}
