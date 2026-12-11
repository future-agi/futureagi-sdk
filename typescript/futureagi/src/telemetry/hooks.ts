import type { AttributeValue, Context, Span, TracerProvider } from "@opentelemetry/api";
import type { Selector, SnapshotIdentity } from "../context/types";
import { activeContext, allowlisted, Attributes, carrierSource, CARRIER_KEY, mode, provider, recording, safe, SCOPE_KEY, setAttributes } from "./otel";
import { agentIdentity, fillIdentity, inheritedSource, writeContextName } from "./agent-name";
import { closure, errorType, identityAttrs, linkedSkill, selectorAttrs, SnapshotLike, validIdentity } from "./identity";
import { checkedFilesRead, codepointOrder, FILES_READ_PREFIX, filesReadAttrs, manifestVerified, ORDINAL, UNMANAGED, versionPaths } from "./files-read";
import type { FilesReadAttributes } from "./files-read";
import { deliveryState, fileHistory, ScopeState } from "./registry";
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
const VERSION = "fi.skill.version_id";
// The complete selected view is written by emit. A load span starts under this
// carrier so that an on-start processor backfills nothing from the trace registry.
const EMPTY_CARRIER = Object.freeze({ v: 1, attrs: Object.freeze({}), reset_skills: false });
/** Write priority under a span attribute limit: version identity, then file evidence. */
function rank(key: string): number {
  if (key === VERSION) return 0;
  if (key.startsWith(FILES_READ_PREFIX)) return 1;
  return key.startsWith("fi.skill.") ? 2 : 3;
}
/** The written ordinals the span kept together with the written version identity.
 * A span without readable attributes is trusted. A span whose provider limits the
 * attribute count may have dropped them; those ordinals stay unreported. */
function retainedOrdinals(span: Span, written: Readonly<Record<string, unknown>>): readonly number[] {
  const ordinals = (written[ORDINAL] ?? []) as readonly number[];
  const stored = (span as Span & { attributes?: unknown }).attributes;
  if (ordinals.length === 0 || !stored || typeof stored !== "object") return ordinals;
  const readable = stored as Readonly<Record<string, unknown>>;
  const value = readable[ORDINAL];
  if (readable[VERSION] !== written[VERSION] || !Array.isArray(value) || value.length !== ordinals.length
    || !value.every((item, i) => item === ordinals[i])) return [];
  return ordinals;
}
/** True when the span kept the written unmanaged_count together with the version identity.
 * A span without readable attributes is trusted. A span whose provider limits the
 * attribute count may have dropped it; those paths stay uncounted. */
function unmanagedRecorded(span: Span, written: Readonly<Record<string, unknown>>): boolean {
  const count = written[UNMANAGED];
  const stored = (span as Span & { attributes?: unknown }).attributes;
  if (count === undefined) return false;
  if (!stored || typeof stored !== "object") return true;
  const readable = stored as Readonly<Record<string, unknown>>;
  return readable[VERSION] === written[VERSION] && readable[UNMANAGED] === count;
}
/** Emit one load span; true when it was recording. When `retained` is given, the
 * ordinals the span actually kept are appended to it. When `counted` is given, true
 * is appended if the span kept unmanaged_count. */
function emit(ticket: DeliveryTicket, name: string, attrs: Attributes, failed = false, filesRead: FilesReadAttributes = {}, retained?: number[], counted?: boolean[]): boolean {
  if (!ticket.provider) return false;
  const files = checkedFilesRead({ ...attrs, ...filesRead });
  if (!files) return false; // Malformed files_read: no span, so nothing is recorded as reported.
  const entries: [string, unknown][] = [...Object.entries(attrs).filter(([key]) => !key.startsWith(FILES_READ_PREFIX)), ...Object.entries(files)];
  // On a skill.load with file evidence, the version identity and that evidence have
  // priority over optional attributes at the cap; the OTel JS SDK drops new keys once
  // its attribute limit is reached. Every other load keeps its insertion order.
  if (name === "skill.load" && Object.keys(files).length > 0) entries.sort(([a], [b]) => rank(a) - rank(b) || codepointOrder(a, b));
  const bounded = Object.fromEntries(entries.slice(0, 64));
  const span = ticket.provider.getTracer(name === "context.load" ? "futureagi.context" : "futureagi.skills")
    .startSpan(name, { kind: 0, startTime: ticket.started }, ticket.parent.setValue(CARRIER_KEY, EMPTY_CARRIER));
  const recorded = span.isRecording();
  try {
    if (recorded) {
      for (const [key, value] of Object.entries(bounded)) span.setAttribute(key, (Array.isArray(value) ? [...value] : value) as AttributeValue);
      if (retained) retained.push(...retainedOrdinals(span, bounded));
      if (counted && unmanagedRecorded(span, bounded)) counted.push(true);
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
  } else {
    // A manifest that does not hash to its identity digest does not tie this file
    // to the version: record no load, and neither add the version to the skill
    // list nor enrich the trace with it. (Callers also return before this.)
    if (files.version === undefined) return;
    const { filesRead, filesUnmanaged } = fileHistory(history);
    const recorded = filesRead.get(key) ?? BigInt(0);
    const seen = filesUnmanaged.get(key) ?? new Set<string>();
    const built = filesReadAttrs(files.version, files.reads, recorded, seen);
    const checked = built ? checkedFilesRead({ ...built.attrs }) : undefined;
    // A repeated read with nothing new still updates the skill list below.
    const retained: number[] = [];
    const counted: boolean[] = [];
    if (built && checked && emit(ticket, "skill.load", attrs, false, built.attrs, retained, counted)) {
      // The recorded bits come from the checked ordinals the span kept, never from the builder's own mask.
      let bits = BigInt(0);
      for (const ordinal of checked[ORDINAL] ?? []) if (retained.includes(ordinal)) bits |= BigInt(1) << BigInt(ordinal);
      if (bits !== BigInt(0)) filesRead.set(key, recorded | bits);
      // Mark unmanaged paths seen only when the span kept unmanaged_count.
      if (built.newUnmanaged.size > 0 && counted.length > 0) filesUnmanaged.set(key, new Set([...seen, ...built.newUnmanaged]));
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
      const files = filesInput(snapshot, "", path);
      // Unverified manifest: no load and no propagation (see loadSkill).
      if (files.version === undefined) return;
      loadSkill(ticket, snapshot.identity, snapshot.manifest.requested, path === undefined ? "sdk.read_all" : "sdk.read_file", "delivered", path === undefined || path === "SKILL.md", {
        "fi.skill.files": snapshot.manifest.files.length,
        "fi.skill.bytes": snapshot.manifest.files.reduce((total, file) => total + file.sizeBytes, 0),
      }, files);
    } else if (path === undefined || path === "AGENTS.md") loadContext(ticket, snapshot);
    else {
      const link = linkedSkill(snapshot, path);
      if (link) {
        const files = filesInput(snapshot, link.mount, path);
        // Checked before loadContext, which would otherwise enrich the trace first.
        if (files.version === undefined) return;
        loadContext(ticket, snapshot);
        loadSkill(ticket, link.identity, link.requested, "context.read", "delivered", path === `${link.mount}SKILL.md`, { "fi.skill.via_context.version_id": snapshot.identity.versionId }, files);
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
