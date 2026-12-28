"""Building, drilling and rolling back a compiled workflow: regressions
first seen against a live local Capitol."""

import contextlib
import io
import unittest
from unittest.mock import patch

from conch.capitol.admin import default_agent_model
from conch.capitol.client import empty_outputs_note
from conch.capitol.compiler.drill import run_fixtures
from conch.capitol.compiler.graph import (
    build_workflow_payload,
    deliverable_roles,
    validate_stages,
)
from conch.capitol.compiler.materialize import (
    materialize_compilation,
    rollback_compilation,
)
from conch.capitol.compiler.session import build_discovery
from conch.capitol.errors import CapitolError, CapitolProtocolError
from conch.capitol.procedures import (
    _workflow_version,
    workflow_payload_digest,
)
from conch.kernel.model import CompilationStatus
from tests.compiler_fixtures import (
    LOCAL_CONFIG,
    WORKFLOW_IDENTITY,
    FakeAdmin,
    FakeProcedureClient,
    enable_compiler as setUpModule,  # noqa: F401
    fake_catalog,
)
from tests.test_compiler_materialize import MaterializeCase

EXTRA_VERSION_FIELDS = {
    "created_by": None, "editors": [], "node_count": 2,
    "procedure_status": None, "restored_from_save_number": None,
    "restored_from_version_id": None, "restored_from_version_number": None,
    "save_number": 1, "source": "api", "upgrade": None,
}


def _quiet(_line):
    pass


def _params(payload, index):
    struct = payload["nodes"][index]["data"]["struct"]
    return {p["field_id"]: p["value"] for p in struct["params"]}


class TestWorkflowVersion(unittest.TestCase):
    def row(self, **changes):
        payload = {"id": "w"}
        return dict({
            "schema_version": "capitol.workflow_version.v1", "id": "v",
            "workflow_id": "w", "version_number": 1,
            "version_type": "manual_save", "payload": payload,
            "payload_digest": workflow_payload_digest(payload),
            "is_latest": True, "created_by_id": "u", "created_at": "t",
        }, **changes)

    def test_descriptive_fields_are_ignored(self):
        clean = _workflow_version(self.row(**EXTRA_VERSION_FIELDS))
        self.assertEqual(clean, self.row())

    def test_real_drift_still_fails_closed(self):
        missing = self.row()
        del missing["payload_digest"]
        for bad in (missing, self.row(schema_version="v2"),
                    self.row(payload_digest="sha256:0"), []):
            with self.assertRaises(CapitolProtocolError):
                _workflow_version(bad)


class TestBuildAndRollback(MaterializeCase):
    def rollback(self, cid, admin):
        return rollback_compilation(self.store, self.config, cid,
                                    admin=admin, log=_quiet)

    def test_failed_proof_is_recorded_and_revertible(self):
        cid = self.compile_and_approve()
        admin = FakeAdmin()
        client = FakeProcedureClient(admin)
        with patch.object(client, "get_workflow_version",
                          side_effect=CapitolProtocolError("drift")):
            with self.assertRaisesRegex(CapitolError, "after 1 step"):
                materialize_compilation(
                    self.store, self.config, cid, admin=admin,
                    procedure_client=client, catalog=self.catalog,
                    packs_dir=self.packs_dir, log=_quiet,
                )
        self.assertEqual(self.rollback(cid, admin)["reverted"],
                         [f"workflow:{WORKFLOW_IDENTITY}"])
        self.assertEqual(admin.effects[-1], "delete_workflow")

    def test_rollback_recovers_steps_only_the_ledger_has(self):
        cid = self.compile_and_approve()
        mission = self.store.create_mission({"goal": "a", "budgets": {}})

        def ledger(compilation, workflow, status="committed"):
            action = self.store.record_action(
                mission, "provision", "capitol-admin:persist_workflow:"
                f"compile:{compilation}:workflow:x:{workflow}")
            self.store.resolve_action(action["action_id"], status, {
                "result": {"workflow_id": workflow, "rollback_ref": {
                    "kind": "delete_workflow", "workflow_id": workflow}}})

        ledger(cid, "mine")
        ledger(cid, "never-created", "failed")
        ledger("cmp-other", "someone-elses")
        admin = FakeAdmin()
        with patch.object(admin, "delete_workflow",
                          wraps=admin.delete_workflow) as delete:
            self.rollback(cid, admin)
        self.assertEqual([c.args[0] for c in delete.call_args_list],
                         ["mine"])
        self.assertEqual(self.store.get_compilation(cid)["status"],
                         CompilationStatus.ROLLED_BACK)

    def test_workflows_built_by_1_6_0_still_reconcile(self):
        cid = self.compile_and_approve()
        admin = FakeAdmin()

        def old_builder(*args, **kwargs):
            return build_workflow_payload(
                *args, **dict(kwargs, catalog_defaults=True))

        with patch("conch.capitol.compiler.materialize."
                   "build_workflow_payload", old_builder):
            self.materialize(cid, admin)
        before = list(admin.effects)
        self.materialize(cid, admin)
        self.assertEqual(admin.effects, before)


class TestCompiledParams(unittest.TestCase):
    def build(self, stages, **kwargs):
        stages = validate_stages("s", stages)
        return stages, build_workflow_payload(fake_catalog(), {
            "identity": "x", "name": "x", "workflow_id": "w",
            "stages": stages}, **kwargs)

    STAGES = [
        {"kind": "text_input", "role": "in"},
        {"kind": "agent", "role": "think", "system_prompt": "Do it."},
        {"kind": "markdown_output", "role": "out"},
    ]

    def test_result_is_primary(self):
        _stages, payload = self.build(self.STAGES)
        self.assertIs(_params(payload, 2)["primary_output"], True)
        self.assertIsNone(_params(payload, 1)["primary_output"])

    def test_agent_is_the_result_without_a_document(self):
        stages = validate_stages("s", self.STAGES[:2] + [
            {"kind": "notify", "role": "tell"}])
        self.assertEqual(deliverable_roles(stages), {"think"})


class TestDrillLooksOnlyAtResults(unittest.TestCase):
    def run_drill(self, result):
        class Driver:
            def trigger(self, *_args):
                return {"run_id": "r"}

            def wait_terminal(self, *_args, **_kwargs):
                return {
                    "status": "success",
                    "payload": {"nodes": ["MARKER"]},
                    "node_results": [
                        {"node_instance_id": "in",
                         "output_data": {"value": "MARKER"}},
                        {"node_instance_id": "out",
                         "output_data": {"value": result}},
                    ],
                }

        return run_fixtures([{
            "workflow_id": "w", "override_key": "in.text_input",
            "input": "MARKER", "expect": {"output_contains": ["MARKER"]},
        }], LOCAL_CONFIG, driver=Driver(), log=_quiet)

    def test_marker_only_in_the_input_fails(self):
        with self.assertRaisesRegex(CapitolError, "marker"):
            self.run_drill("something else")

    def test_marker_in_the_result_passes(self):
        self.assertEqual(self.run_drill("a MARKER b")["runs"][0]["markers"],
                         ["MARKER"])


class TestAgentModel(unittest.TestCase):
    def catalog(self, options, default):
        return {"agent_node": {"params": [
            {"field_id": "model", "options": options, "default": default}]}}

    def test_uses_a_model_the_stack_serves(self):
        self.assertEqual(
            default_agent_model(self.catalog(["auto", "qwen3:4b"],
                                             "qwen3:4b")),
            ("openai-compatible", "qwen3:4b"))

    def test_keeps_the_usual_default_otherwise(self):
        usual = ("anthropic", "claude-opus-4-7")
        self.assertEqual(default_agent_model({}), usual)
        self.assertEqual(default_agent_model(
            self.catalog(["claude-opus-4-7", "x"], "x")), usual)


class TestRejectedToken(unittest.TestCase):
    def test_only_a_refusal_is_shown_to_the_user(self):
        for status, shown in ((401, True), (403, True), (503, False)):
            error = CapitolError("no", http_status=status)
            out = io.StringIO()
            with patch("conch.capitol.credentials.resolve_admin_token",
                       return_value=("t", "env")), patch(
                    "conch.capitol.together_funding._http_json",
                    return_value=[]), patch(
                    "conch.capitol.together_funding.fetch_node_catalog",
                    side_effect=error), contextlib.redirect_stdout(out):
                discovery = build_discovery(LOCAL_CONFIG)
            self.assertEqual("refused your Capitol admin token"
                             in out.getvalue(), shown)
            self.assertEqual(discovery["node_catalog"], [])


class TestEmptyOutputs(unittest.TestCase):
    def test_empty_outputs_are_explained_only_on_success(self):
        self.assertIn("primary output", empty_outputs_note(
            {"status": "success", "outputs": {}}))
        for output in ({"status": "failed", "outputs": {}},
                       {"status": "success", "outputs": {"a": 1}}, None):
            self.assertEqual(empty_outputs_note(output), "")


if __name__ == "__main__":
    unittest.main()
