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

test("a project is found by its exact name among longer ones", async () => {
  const { annotation, sent } = client(["support-old", "support"]);
  await annotation.logAnnotations([record({ "annotation.ok.thumbs": true })], { projectName: "support" });
  expect(sent().find((config) => config.url.includes("get-annotation-labels")).params).toEqual({
    project_id: "id of support",
  });
});

test("a project that does not exist is refused although a longer name contains it", async () => {
  const { annotation, posted } = client(["support-old"]);
  await expect(
    annotation.logAnnotations([record({ "annotation.ok.thumbs": true })], { projectName: "support" }),
  ).rejects.toThrow("Project 'support' not found");
  expect(posted()).toBeUndefined();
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
  ["annotation.ok.thumbs", false, { annotation_label_id: "l-thumbs", value_bool: false }],
  ["annotation.team.note.text", "x", { annotation_label_id: "l-text", value: "x" }],
  ["annotation.topic.label", ["a", "b"], { annotation_label_id: "l-cat", value_str_list: ["a", "b"] }],
  ["annotation.score.score", "2.5", { annotation_label_id: "l-num", value_float: 2.5 }],
])("%s of %p is sent as %p", async (column, value, expected) => {
  const { annotation, posted } = client();
  await annotation.logAnnotations([record({ [column]: value })]);
  expect(posted()).toEqual([{ observation_span_id: SPAN, annotations: [expected], notes: [] }]);
});

test.each([
  ["a record without a span id", { "annotation.ok.thumbs": true }, "Record 1 has no 'context.span_id'"],
  ["a column without a type", record({ "annotation.ok": true }), "'annotation.ok' is not annotation.{name}.{type}"],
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
