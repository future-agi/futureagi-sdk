// How Annotation.logAnnotations reads flat records: the project, the labels, the values, and what it refuses.
import { Annotation, SDKException, type AnnotationRecord } from "../index";

const SPAN = "00f067aa0ba902b7";
const LABELS = [
  { id: "l-thumbs", name: "ok", type: "thumbs_up_down" },
  { id: "l-text", name: "team.note", type: "text" },
  { id: "l-cat", name: "topic", type: "categorical" },
  { id: "l-num", name: "score", type: "numeric" },
];

function client(projects: string[] = []) {
  const annotation = new Annotation({ fiApiKey: "k", fiSecretKey: "s", fiBaseUrl: "http://127.0.0.1:9" });
  const request = jest.spyOn(annotation, "request").mockImplementation(async (config: any) => {
    if (config.method === "POST") return { data: { result: { succeeded_count: 1 } } } as any;
    if (config.url.includes("list_projects")) {
      return { data: { result: { table: projects.map((name) => ({ id: `id of ${name}`, name })) } } } as any;
    }
    return { data: { result: LABELS } } as any;
  });
  const sent = () => request.mock.calls.map(([config]) => config as any);
  const posted = () => sent().find((config) => config.method === "POST")?.data.records;
  return { annotation, sent, posted };
}

const record = (columns: Record<string, unknown>) => ({ "context.span_id": SPAN, ...columns }) as AnnotationRecord;

let warn: jest.SpyInstance;
beforeEach(() => {
  warn = jest.spyOn(console, "warn").mockImplementation(() => {});
});
afterEach(() => warn.mockRestore());

test.each([
  ["the exact name", ["support-old", "Support", "support"], "support"],
  ["the name in another case", ["support-old", "Support"], "Support"],
  ["the only name that contains it", ["Support Bot"], "Support Bot"],
])("a project is found by %s", async (_how, projects, expected) => {
  const { annotation, sent } = client(projects);
  await annotation.logAnnotations([record({ "annotation.ok.thumbs": true })], { projectName: "support" });
  expect(sent().find((config) => config.url.includes("get-annotation-labels")).params).toEqual({
    project_id: `id of ${expected}`,
  });
  expect(warn).toHaveBeenCalledTimes(expected === "Support Bot" ? 1 : 0);
});

test.each([
  ["no project",[], "Project 'support' not found"],
  ["several projects", ["support-old", "support-new"], "Multiple projects found for 'support'"],
  ["several projects in other cases", ["Support", "SUPPORT"], "Multiple projects found for 'support'"],
])("a name that fits %s is refused", async (_which, projects, message) => {
  const { annotation, posted } = client(projects);
  await expect(
    annotation.logAnnotations([record({ "annotation.ok.thumbs": true })], { projectName: "support" }),
  ).rejects.toThrow(message);
  expect(posted()).toBeUndefined();
});

test("records without a span id are left out with a warning, and the others are sent", async () => {
  const { annotation, posted } = client();
  const good = record({ "annotation.ok.thumbs": true });
  const blank = { "context.span_id": "", "annotation.ok.thumbs": true } as AnnotationRecord;
  await annotation.logAnnotations([good, blank, { "annotation.ok.thumbs": true } as any, good]);
  expect(posted()).toHaveLength(2);
  expect(warn.mock.calls).toEqual([[expect.stringContaining("2 of 4 annotation records have no 'context.span_id'")]]);
  expect(warn.mock.calls[0][0]).toContain("first: record 2");
});

test("a column that names no label is left out with a warning, and the others are sent", async () => {
  const { annotation, posted } = client();
  const row = record({ "annotation.ok": true, "annotation.my.own.text": "x", "annotation.ok.thumbs": true });
  await annotation.logAnnotations([row, row]);
  expect(posted().map((sent: any) => sent.annotations)).toEqual(
    Array(2).fill([{ annotation_label_id: "l-thumbs", value_bool: true }]),
  );
  expect(warn.mock.calls).toEqual([[expect.stringContaining("annotation.ok, annotation.my.own.text")]]);
});

test("a blank thumbs, score or rating cell is no value", async () => {
  const { annotation, posted } = client();
  await annotation.logAnnotations([
    record({ "annotation.ok.thumbs": "", "annotation.score.score": " ", "annotation.team.note.text": "x" }),
    record({ "annotation.ok.thumbs": " " }),
  ]);
  expect(posted()).toEqual([
    { observation_span_id: SPAN, annotations: [{ annotation_label_id: "l-text", value: "x" }], notes: [] },
  ]);
});

test("labels are read once for all records and columns", async () => {
  const { annotation, sent } = client(["p"]);
  const row = record({ "annotation.ok.thumbs": true, "annotation.score.score": 1 });
  await annotation.logAnnotations([row, row, row], { projectName: "p" });
  expect(sent()).toHaveLength(3); // the project, the labels, the annotations
});

test.each([
  ["annotation.ok.thumbs", "false", { annotation_label_id: "l-thumbs", value_bool: false }],
  ["annotation.ok.thumbs", "up", { annotation_label_id: "l-thumbs", value_bool: true }],
  ["annotation.ok.thumbs", " True ", { annotation_label_id: "l-thumbs", value_bool: true }],
  ["annotation.ok.thumbs", "no", { annotation_label_id: "l-thumbs", value_bool: false }],
  ["annotation.ok.thumbs", false, { annotation_label_id: "l-thumbs", value_bool: false }],
  ["annotation.ok.thumbs", 2, { annotation_label_id: "l-thumbs", value_bool: true }],
  ["annotation.team.note.text", "x", { annotation_label_id: "l-text", value: "x" }],
  ["annotation.topic.label", ["a", "b"], { annotation_label_id: "l-cat", value_str_list: ["a", "b"] }],
  ["annotation.score.score", "2.5", { annotation_label_id: "l-num", value_float: 2.5 }],
])("%s of %p is sent as %p", async (column, value, expected) => {
  const { annotation, posted } = client();
  await annotation.logAnnotations([record({ [column]: value })]);
  expect(posted()).toEqual([{ observation_span_id: SPAN, annotations: [expected], notes: [] }]);
});

test.each([
  ["an unknown label", record({ "annotation.nope.text": "x" }), "No annotation label found for name 'nope'"],
  ["an unknown type", record({ "annotation.ok.stars": 1 }), "'annotation.ok.stars' is not"],
  ["thumbs of another value", record({ "annotation.ok.thumbs": "maybe" }), "must be true or false"],
  ["a score that is no number", record({ "annotation.score.score": "high" }), "must be a number"],
])("%s is refused and nothing is sent", async (_name, bad, message) => {
  const { annotation, posted } = client();
  const error = await annotation.logAnnotations([bad as AnnotationRecord]).then(
    () => undefined,
    (e) => e,
  );
  expect(error).toBeInstanceOf(SDKException);
  expect(error.message).toContain(message);
  expect(posted()).toBeUndefined();
});
