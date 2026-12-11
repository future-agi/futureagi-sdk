import { Client } from "../client";
import type { EvalGroup, EvalGroupMember, EvalsGroupsGetResult } from "../models";

const detail = {
  eval_group: { id: "g1", name: "qa-review", is_sample: false },
  members: [{
    eval_template_id: "t1", name: "toxicity", description: null, added_on: "2026-12-02T00:00:00Z",
    added_by: "Default Future Agi", tags: ["safety"], required_keys: ["output"], optional_keys: [], models: ["turing_large"],
  }],
  required_keys: ["output"],
  models: [],
  function_params_requirements: {},
};

function client(strictResponses: boolean): Client {
  return new Client({ apiKey: "fixture", secretKey: "fixture", strictResponses,
    fetch: async () => new Response(JSON.stringify({status: true, result: detail}), {
      status: 200, headers: {"content-type": "application/json"},
    }),
  });
}

test.each([false, true])("an eval group detail exposes the nested group and its members (strict %s)", async (strict) => {
  const result: EvalsGroupsGetResult = await client(strict).evals.groups.get("g1");
  const group: EvalGroup | null | undefined = result.eval_group;
  expect(group?.name).toBe("qa-review");
  expect(group?.id).toBe("g1");
  const member: EvalGroupMember | null | undefined = result.members?.[0];
  const memberName: string | null | undefined = member?.name;
  const tags: Array<string | null> | null | undefined = member?.tags;
  expect(memberName).toBe("toxicity");
  expect(member?.eval_template_id).toBe("t1");
  expect(tags).toEqual(["safety"]);
});
