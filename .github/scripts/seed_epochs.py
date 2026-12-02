"""Seed the state the SDK live suite's test_epochs_live needs, inside the Standalone app container.

e2e.yml runs this in paired mode only, after signup and before the Python live suite:

    docker compose cp <product>/e2e/lib/harness_environment_seed.py app:/tmp/harness_environment_seed.py
    docker compose exec -T -w /app/backend -e SEED_WORKSPACE_ID=... -e SEED_SUFFIX=... app python - < seed_epochs.py

The seeder (harness_environment_seed.py) comes from the same product commit as the image; its
sha256 is recorded in the pairing record. Everything here uses that commit's own services and
models, the way the product's E2E seeds (e2e/lib/environment-seed.ts, simulate-seed.ts) and unit
tests do, and only for state no public call can create on a stack without a simulation runner,
sandbox or GitHub App:

- a finished run of an environment with graded receipts (a run only a runner finishes);
- a FAILED Epoch (only a failed engine start or the sweep fails one);
- an Epoch candidate (only the sandboxed improvement engine adds one);
- an ended outside attempt (submitting one starts a short Epoch; only the engine ends it);
- a DRAFTED evidence case (only the builder's sandbox turn drafts one);
- a finished run with 15 connected calls and a failing one (no API creates calls).

Every section seeds its own environment, in the API key's organization and workspace, so no
section's Epoch or draft blocks another. A section that raises is reported as {"error": ...}
under its name and the others still run; the live suite then fails that section's operations
with the error. The last stdout line is the JSON the suite reads (FI_E2E_EPOCH_SEED).
"""

import inspect
import io
import json
import os
import sys
import traceback

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")  # the container sets tfc.settings.e2e
import django  # noqa: E402

django.setup()
sys.path.insert(0, "/tmp")  # harness_environment_seed.py, copied in by e2e.yml

from accounts.models.workspace import Workspace  # noqa: E402
from django.utils import timezone  # noqa: E402
from harness_environment_seed import seed_environment  # noqa: E402

WORKSPACE = Workspace.objects.select_related("organization").get(id=os.environ["SEED_WORKSPACE_ID"])
ORGANIZATION = WORKSPACE.organization
SUFFIX = os.environ["SEED_SUFFIX"]
SUB_GOAL = "looked_up"  # every seeded scenario's only sub-goal (harness_environment_seed._scenario)


def _environment(tag, *, refunds, lookups):
    """A completed, backfilled, certified environment: `refunds` refund-* then `lookups` status-* cases."""
    from simulate.models import HostedHarnessJob

    seeded = seed_environment(ORGANIZATION, WORKSPACE, suffix=f"{SUFFIX}-{tag}", refunds=refunds, lookups=lookups)
    return HostedHarnessJob.no_workspace_objects.get(id=seeded["environmentId"]), seeded


def _finished_run(environment, seeded, tag, *, failing, archive_source=False):
    """One run of every case, as the run view creates it (create_selected_harness_run), then
    finished as the runner's ingestion leaves it: the run job and its TestExecution completed,
    each call completed with a receipt whose only sub-goal fails for `failing` keys and passes
    for the rest (hosted_harness_ingestion.sub_goal_result reads `verdict`)."""
    from simulate.models import HostedHarnessExecution, HostedHarnessJob
    from simulate.models.test_execution import CallExecution, TestExecution
    from simulate.services.hosted_harness import create_selected_harness_run

    run, _ = create_selected_harness_run(
        environment, scenario_keys=seeded["scenarioKeys"], trials=1, idempotency_key=f"sdk-epoch-run-{SUFFIX}-{tag}"
    )
    update = {"state": HostedHarnessJob.State.COMPLETED, "current_stage": "completed", "terminal_at": timezone.now()}
    if archive_source:
        # The agent's files as an uploaded folder (what jobs.upload_sources stores), so reading
        # the run's source never clones the seed's placeholder GitHub repository.
        from simulate.services.hosted_harness_gateway import store_source_archive

        stored = store_source_archive(
            ORGANIZATION, [io.BytesIO(b"PROMPT = ''\n"), io.BytesIO(b"be kind\n")],
            ["agent.py", "prompts/system.md"], f"sdk-epoch-{SUFFIX}-{tag}",
        )
        update["payload"] = {**run.payload, "source": {"kind": "archive", "archive_artifact_id": stored["source_id"]}}
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(**update)
    TestExecution.objects.filter(id=run.test_execution_id).update(
        status=TestExecution.ExecutionStatus.COMPLETED, completed_at=timezone.now()
    )
    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=run).select_related("source_scenario", "call_execution")
    )
    if len(executions) != len(seeded["scenarioKeys"]) or any(e.call_execution is None for e in executions):
        raise RuntimeError(f"run {run.id} has {len(executions)} executions for {len(seeded['scenarioKeys'])} cases")
    for execution in executions:
        key = execution.source_scenario.scenario_key
        failed = key in failing
        call = execution.call_execution
        call.status = CallExecution.CallStatus.COMPLETED
        call.call_metadata = {
            **(call.call_metadata or {}),
            "hosted_harness_receipt": {
                "scenario_key": key,
                "status": "failed" if failed else "passed",
                "sub_goals": [{"name": SUB_GOAL, "verdict": "fail" if failed else "pass",
                               "reason": "the order was never looked up" if failed else ""}],
            },
        }
        call.save(update_fields=["status", "call_metadata"])
    run.refresh_from_db()
    return run


def _fix_request(target_keys, protected_keys):
    from simulate.pydantic_schemas.agent_fix import FixRequest, Surface

    return FixRequest(
        target_scenario_keys=target_keys, protected_scenario_keys=protected_keys, failing_sub_goals=[SUB_GOAL],
        surfaces=[Surface.PROMPT], budget_usd=1.0, max_minutes=30,
    ).model_dump(mode="json")


def seed_launch():
    """launch_options, launch, get, stop: 12 failing cases (AGENT_FIX_MIN_FAILING_CASES) and 1 passing."""
    environment, seeded = _environment("launch", refunds=12, lookups=1)
    run = _finished_run(environment, seeded, "launch", failing=set(seeded["refundKeys"]))
    return {"environmentId": str(environment.id), "sourceRunId": str(run.test_execution_id),
            "agentVersionId": seeded["agentVersionId"],
            "failingKeys": seeded["refundKeys"], "passingKeys": seeded["lookupKeys"]}


def seed_retry():
    """retry: a FAILED Epoch on its own environment, ended the way a failed engine start ends one
    (agent_fix_runs._start_workflow -> close_fix_run(FAILED, fix_dispatch_failed)); nothing else
    on this stack fails an Epoch before the sweep, hours later."""
    from simulate.models import AgentFixRun

    environment, seeded = _environment("retry", refunds=12, lookups=1)
    run = _finished_run(environment, seeded, "retry", failing=set(seeded["refundKeys"]))
    now = timezone.now()
    failed = AgentFixRun.no_workspace_objects.create(
        organization_id=environment.organization_id, workspace_id=environment.workspace_id,
        environment=environment, source_run=run, base_agent_version_id=environment.agent_version_id,
        state=AgentFixRun.State.FAILED, request=_fix_request(seeded["refundKeys"], seeded["lookupKeys"]),
        failure={"code": "fix_dispatch_failed", "message": "the epoch could not be scheduled; try again"},
        finished_at=now,
    )
    return {"environmentId": str(environment.id), "sourceRunId": str(run.test_execution_id),
            "agentVersionId": seeded["agentVersionId"], "epochId": str(failed.id)}


def seed_outside():
    """coding_agent_brief, attempt_verdict: a finished run with one failing case, and one outside
    attempt that ended no_improvement, as submit_outside_attempt records it once the engine's
    static check refuses the submitted tree (its request from outside_attempt_request)."""
    from simulate.models import AgentFixRun
    from simulate.selectors.agent_fix_outside import outside_attempt_request

    environment, seeded = _environment("outside", refunds=1, lookups=1)
    run = _finished_run(environment, seeded, "outside", failing=set(seeded["refundKeys"]), archive_source=True)
    # Newer products take the reader whose cases the attempt may see; None reads every case.
    extra = {"reader": None} if "reader" in inspect.signature(outside_attempt_request).parameters else {}
    request = outside_attempt_request(run, None, number=1, summary="sdk seeded attempt", locked_paths=None,
                                      budget_credits=None, **extra)
    now = timezone.now()
    attempt = AgentFixRun.no_workspace_objects.create(
        organization_id=environment.organization_id, workspace_id=environment.workspace_id,
        environment=environment, source_run=run, base_agent_version_id=run.agent_version_id or environment.agent_version_id,
        state=AgentFixRun.State.NO_IMPROVEMENT, step="", request=request.model_dump(mode="json"),
        report={"ending": "no_improvement", "summary": "static check refused: sdk seed"},
        started_at=now, finished_at=now,
    )
    return {"environmentId": str(environment.id), "environmentName": environment.name,
            "sourceRunId": str(run.test_execution_id), "attemptId": str(attempt.id),
            "failingKeys": seeded["refundKeys"], "passingKeys": seeded["lookupKeys"],
            "files": ["agent.py", "prompts/system.md"], "attemptSummary": "static check refused: sdk seed"}


PATCH = (b"diff --git a/agent.py b/agent.py\nindex fe9af93..3ee06e1 100644\n--- a/agent.py\n+++ b/agent.py\n"
         b"@@ -1 +1 @@\n-PROMPT = ''\n+PROMPT = 'refund first'\n")


def seed_candidate():
    """candidates.patch, make_default: an ended (READY) Epoch with a WINNER candidate, made the
    way agent_fix_engine.add_candidate makes one after the engine's upload, without the base
    source fetch (the seed's source is a placeholder GitHub repository). The base runtime is an
    uploaded archive, as the product's make-default tests set it: a GitHub base ships by pull
    request instead (fix_github_use_pull_request)."""
    from simulate.models import (
        AgentFixCandidate,
        AgentFixRun,
        AgentVersion,
        HarnessAgentVersionRuntime,
    )
    from simulate.services import agent_fix_engine
    from simulate.services.agent_fix_agents import VersionedSourceAgent
    from simulate.services.agent_fix_engine import _put, fix_object_key
    from simulate.services.agent_fix_runs import close_fix_run

    environment, seeded = _environment("candidate", refunds=1, lookups=1)
    base = AgentVersion._base_manager.get(id=environment.agent_version_id)
    HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version_id=base.id).update(source_kind="archive")
    fix_run = AgentFixRun.no_workspace_objects.create(
        organization_id=environment.organization_id, workspace_id=environment.workspace_id,
        environment=environment, source_run=None, base_agent_version=base,
        state=AgentFixRun.State.RUNNING, started_at=timezone.now(),
        request=_fix_request(seeded["refundKeys"], seeded["lookupKeys"]),
    )
    kind = VersionedSourceAgent()
    prepared = kind.prepare_candidate(fix_run, {"agent.py": b"PROMPT = 'refund first'\n"}, 1)
    version = kind.candidate_version(fix_run, prepared, 1)
    check = kind.check(version)  # the candidate version's synchronous preflight
    if check != "passed":
        report = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version_id=version.id).preflight_report
        raise RuntimeError(f"candidate preflight {check}: {json.dumps(report, default=str)[:2000]}")
    # The key add_candidate writes. A product that verifies candidate patches (verified_candidate_patch)
    # binds the key to the patch digest with agent_fix_engine._patch_key, and reads a bare
    # "candidate-1.patch" as a legacy key it rebuilds from stored source archives, which this seed has
    # none of (409). The private helper is called on purpose, so the seed writes exactly the key the
    # product reads. If a product verifies patches but the helper has gone (renamed), stop here rather
    # than fall back to the bare key and fail later with a confusing 409. Only a product with neither
    # (no verifier, so it reads the named key as stored) gets the bare key.
    patch_key = getattr(agent_fix_engine, "_patch_key", None)
    verifies = hasattr(agent_fix_engine, "verified_candidate_patch")
    if patch_key is not None:
        key = patch_key(fix_run, 1, PATCH)
    elif verifies:
        raise RuntimeError(
            "agent_fix_engine verifies candidate patches but has no _patch_key: update seed_epochs.py "
            "to the product's digest-bound patch key"
        )
    else:
        key = fix_object_key(ORGANIZATION.id, fix_run.id, "candidate-1.patch")
    _put(key, PATCH, "text/x-diff")
    candidate = AgentFixCandidate.no_workspace_objects.create(
        fix_run=fix_run, attempt=1, agent_version=version, patch_object_key=key,
        changed_files=[["agent.py", 1, 1]], summary="attempt 1", outcome=AgentFixCandidate.Outcome.WINNER,
    )
    close_fix_run(fix_run.id, AgentFixRun.State.READY)  # no check runs, so no workflow call
    return {"environmentId": str(environment.id), "epochId": str(fix_run.id), "candidateId": str(candidate.id),
            "candidateAgentVersionId": str(version.id), "baseAgentVersionId": str(base.id),
            "patch": PATCH.decode()}


def seed_evidence():
    """evidence_imports.draft, add_cases: a transcript import of two pending cases (the service
    the create view calls), then case B DRAFTED with a stored proposal, exactly as
    evidence_drafts._settle leaves a case once the builder's turn lands."""
    from accounts.models.user import User
    from simulate.models import EvidenceImportCase
    from simulate.services.evidence_drafts import scenario_key_for
    from simulate.services.evidence_import import (
        TranscriptInput,
        create_transcript_import,
    )
    from simulate.services.harness_versioning import archives, drafts

    environment, _ = _environment("evidence", refunds=1, lookups=1)
    user = User.objects.filter(organization=ORGANIZATION).order_by("created_at").first()
    texts = [f"User: refund order A-{n} ({SUFFIX})\nAgent: Done twice." for n in (1, 2)]
    evidence_import = create_transcript_import(
        environment=environment, production=True, user=user,
        transcripts=[TranscriptInput(f"case-{n}.txt", "text", text) for n, text in enumerate(texts, 1)],
    )
    pending, drafted = EvidenceImportCase.objects.filter(evidence_import=evidence_import).order_by("created_at", "id")
    environment.refresh_from_db()
    key = scenario_key_for(drafted)
    document = {
        "name": key, "scenario_key": key, "persona": {"name": f"caller of {key}"},
        "instruction": "caller asks for a refund already issued; the agent must look the order up first",
        "solution": [{"tool": "lookup_order", "arguments": {}}], "sub_goals": [SUB_GOAL], "max_turns": 6,
    }
    proposal = archives.pack_archive({
        f"scenarios/{key}/scenario.json": json.dumps(document, indent=2).encode(),
        f"scenarios/{key}/ready.py": b"def ready(world):\n    return True\n",
    })
    object_key = archives.suite_key(environment.organization_id, environment.id, proposal)
    archives.put_archive(object_key, proposal)
    basis = drafts.fresh_draft(environment, "environment") or environment.environment_version
    drafted.status = EvidenceImportCase.Status.DRAFTED
    drafted.reason = ""
    drafted.scenario_key = key
    drafted.scenario_name = key
    drafted.proposal_object_key = object_key
    drafted.environment_hash = basis.hash
    drafted.new_sub_goals = []
    drafted.save(update_fields=["status", "reason", "scenario_key", "scenario_name", "proposal_object_key",
                                "environment_hash", "new_sub_goals", "updated_at"])
    return {"environmentId": str(environment.id), "importId": str(evidence_import.id),
            "pendingCaseId": str(pending.id), "draftedCaseId": str(drafted.id), "draftedScenarioKey": key}


def seed_debug_failures():
    """executions.insights.start: a finished run of the environment's RunTest with 14 completed
    and 1 failed voice call of 30 s each, the product's own eligible shape
    (simulate/tests/test_debug_analysis_refusals.py ELIGIBLE)."""
    from simulate.models import RunTest, Scenarios
    from simulate.models.test_execution import CallExecution, TestExecution

    environment, _ = _environment("debug", refunds=1, lookups=1)
    run_test = RunTest.objects.get(id=environment.run_test_id)
    scenario = Scenarios.objects.create(name=f"sdk-debug-failures-{SUFFIX}", source="test",
                                        organization=ORGANIZATION, workspace=WORKSPACE)
    now = timezone.now()
    execution = TestExecution.objects.create(
        run_test=run_test, status=TestExecution.ExecutionStatus.COMPLETED, completed_at=now,
        total_scenarios=1, total_calls=15, completed_calls=14, failed_calls=1,
        agent_definition_id=run_test.agent_definition_id,
    )
    calls = [CallExecution.CallStatus.COMPLETED] * 14 + [CallExecution.CallStatus.FAILED]
    ids = [
        str(CallExecution.objects.create(
            test_execution=execution, scenario=scenario, simulation_call_type=CallExecution.SimulationCallType.VOICE,
            status=status, duration_seconds=30, started_at=now, completed_at=now,
            error_message="seeded failure" if status == CallExecution.CallStatus.FAILED else None,
        ).id)
        for status in calls
    ]
    return {"testExecutionId": str(execution.id), "callExecutionIds": ids, "failedCallExecutionId": ids[-1]}


SECTIONS = {
    "launch": seed_launch,
    "retry": seed_retry,
    "outside": seed_outside,
    "candidate": seed_candidate,
    "evidence": seed_evidence,
    "debug_failures": seed_debug_failures,
}


def main():
    result = {"organizationId": str(ORGANIZATION.id), "workspaceId": str(WORKSPACE.id)}
    for name, seed in SECTIONS.items():
        try:
            result[name] = seed()
        except Exception as exc:  # reported per section; the suite fails that section's operations
            traceback.print_exc(file=sys.stderr)
            result[name] = {"error": f"{type(exc).__name__}: {exc}"[:2000]}
    sys.stdout.write(json.dumps(result) + "\n")


main()
