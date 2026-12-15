"""CLI regression tests for namespace attribution and competing creates."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from uuid import uuid4
import importlib.util
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
RUN_LABEL = "virtbench.portworx.com/run-id"

# Stand in for unrelated workload operations and record the namespace requests.
KUBECTL = """
import json, os, subprocess, sys
from pathlib import Path

root = Path(__file__).parent
args = sys.argv[1:]
if args == ['cluster-info'] or args[:2] == ['get', 'pod'] or args[:1] == ['exec']:
    print('Running')
    sys.exit(0)
if args[:2] == ['get', 'namespace'] or args[:3] == ['create', '-f', '-']:
    live = os.environ.get('LIVE_KUBECTL')
    if args[0] == 'get':
        if live:
            os.execv(live, ['kubectl', *args])
        path = root / args[2]
        if path.exists():
            print(json.dumps({'metadata': {'labels': json.loads(path.read_text())}}))
        sys.exit(0)
    namespace = json.load(sys.stdin)
    assert namespace['kind'] == 'Namespace'
    if live:
        sys.exit(subprocess.run([live, *args], input=json.dumps(namespace), text=True).returncode)
    path = root / namespace['metadata']['name']
    if os.environ.get('LOSE_RACE') == path.name:
        path.write_text(json.dumps({'owner': 'winner'}))
    if path.exists():
        print('Error from server (AlreadyExists)', file=sys.stderr)
        sys.exit(1)
    path.write_text(json.dumps(namespace['metadata'].get('labels', {})))
    print(json.dumps({'metadata': {'uid': path.name + '-uid'}}))
    sys.exit(0)
if args[:2] == ['delete', '--raw']:
    path = root / args[2].rsplit('/', 1)[-1]
    assert json.load(sys.stdin)['preconditions']['uid'] == path.name + '-uid'
    path.unlink()
    with (root / 'rolled-back').open('a') as stream:
        print(path.name, file=stream)
    sys.exit(0)
with (root / 'workload-requests').open('a') as stream:
    print(args, file=stream)
sys.exit(1)
"""


class NamespaceRunIdTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        kubectl = self.root / "kubectl"
        kubectl.write_text(f"#!{sys.executable}\n{KUBECTL}")
        kubectl.chmod(0o755)
        self.requests = self.root / "workload-requests"

    def run_workload(self, workload, run_id, prefix, end=1, race=False, live=False, cleanup=True, ssh_ns=None):
        options = ["--skip-vm-creation", "--num-disks", "1"]
        if workload == "disk-ops":
            options = ["--storage-class", "test", "--create-vms", "--skip-validation",
                       "--vm-template", str(ROOT / "examples/vm-templates/rhel9-vm-datasource.yaml")]
        if ssh_ns:
            options.remove("--skip-validation")
            options.extend(["--ssh-pod-ns", ssh_ns])
        if race:
            options = [arg for arg in options if arg != "--skip-vm-creation"]
            if cleanup:
                options.append("--cleanup")
            if workload == "datasource-clone":
                options.append("--yes")
        env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"],
                   LOSE_RACE=f"{prefix}-{end}" if race else "", LIVE_KUBECTL=shutil.which("kubectl") if live else "")
        return subprocess.run(
            [sys.executable, "-m", "virtbench.cli", "--uuid", run_id, "--log-file",
             str(self.root / "benchmark.log"), workload, "--start", "1", "--end", str(end),
             "--namespace-prefix", prefix, *options],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=45,
        )

    def test_disk_ops_shared_namespace_creation_and_reuse(self):
        from utils import common

        path = ROOT / "disk-ops-benchmark/measure-disk-ops.py"
        spec = importlib.util.spec_from_file_location("disk_ops_helper_test", path)
        disk_ops = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(disk_ops)
        missing = (0, "", "")
        existing = (0, json.dumps({"metadata": {"labels": {"owner": "infra"}}}), "")
        conflict = (1, "", "Error from server (AlreadyExists)")
        for case, responses, ready in (
            ("new", [missing, (0, "created", "")], True),
            ("existing", [existing], True),
            ("race", [missing, conflict, existing], True),
            ("race winner gone", [missing, conflict, missing], False),
            ("denied", [missing, (1, "", "Forbidden")], False),
        ):
            with self.subTest(case=case), patch.dict(os.environ, VIRTBENCH_RUN_ID="run-a"), \
                    patch.object(disk_ops, "run_cmd", side_effect=[(1, "", ""), (1, "", ""), (0, "", "")]), \
                    patch.object(common, "run_kubectl_command", side_effect=responses) as kubectl, \
                    patch.object(disk_ops.subprocess, "run", return_value=Mock(returncode=0)) as pod:
                self.assertEqual(disk_ops.ensure_ssh_pod("ssh", "shared-ssh", Mock()), (ready, ready))
                self.assertEqual(pod.call_count, int(ready))
                self.assertEqual(kubectl.call_count, len(responses))
                for i, call in enumerate(kubectl.call_args_list):
                    if i == 1:
                        self.assertEqual(call.args[0], ["create", "namespace", "shared-ssh"])
                        self.assertIsNone(call.kwargs.get("input_text"))
                    else:
                        self.assertEqual(call.args[0][:3], ["get", "namespace", "shared-ssh"])

    def test_disk_ops_reuses_overlapping_ssh_namespace(self):
        shared = self.root / "bench-1"
        shared.write_text(json.dumps({"owner": "infra"}))
        result = self.run_workload("disk-ops", "current", "bench", end=3, race=True, ssh_ns="bench-1")
        self.assertIn("AlreadyExists", result.stdout + result.stderr)
        self.assertEqual(json.loads(shared.read_text()), {"owner": "infra"})
        self.assertEqual((self.root / "rolled-back").read_text().splitlines(), ["bench-2"])

    def test_disk_ops_preserves_partial_setup_without_cleanup(self):
        result = self.run_workload("disk-ops", "current", "bench", end=2, race=True, cleanup=False)
        self.assertIn("AlreadyExists", result.stdout + result.stderr)
        self.assertEqual(json.loads((self.root / "bench-1").read_text()), {RUN_LABEL: "current"})
        self.assertFalse((self.root / "rolled-back").exists())
        self.assertFalse(self.requests.exists())

    def test_validation_and_environment_are_scoped_to_cli(self):
        from click.testing import CliRunner
        from virtbench.cli import cli

        runner = CliRunner()
        for invalid in ("", "-bad", "bad.", "a/b", "a" * 64, "é"):
            result = runner.invoke(cli, ["--uuid", invalid, "version"])
            self.assertEqual(result.exit_code, 2, result.output)
        observed = []
        with patch.dict(os.environ, {"VIRTBENCH_RUN_ID": "stale"}), patch.object(
            cli.commands["version"], "callback", lambda: observed.append(os.getenv("VIRTBENCH_RUN_ID"))
        ):
            for args in ([], ["--uuid", "run-a"], ["--uuid", "a" * 63]):
                self.assertEqual(runner.invoke(cli, [*args, "version"]).exit_code, 0)
                self.assertEqual(os.environ["VIRTBENCH_RUN_ID"], "stale")
        self.assertEqual(observed, [None, "run-a", "a" * 63])

    def test_initial_create_and_existing_namespace_on_rerun(self):
        for workload in ("datasource-clone", "disk-ops"):
            with self.subTest(workload=workload):
                first, second = str(uuid4()), str(uuid4())
                for run_id, end in ((first, 1), (second, 2)):
                    result = self.run_workload(workload, run_id, workload, end=end)
                    for index, expected in enumerate((first, second)[:end], start=1):
                        path = self.root / f"{workload}-{index}"
                        self.assertTrue(path.exists(), result.stdout + result.stderr)
                        self.assertEqual(json.loads(path.read_text()), {RUN_LABEL: expected})
                    self.assertNotIn("AlreadyExists", result.stdout + result.stderr)

    def test_lost_create_race_stops_before_deployment(self):
        for workload in ("datasource-clone", "disk-ops"):
            with self.subTest(workload=workload):
                result = self.run_workload(workload, str(uuid4()), workload, race=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("AlreadyExists", result.stdout + result.stderr)
                self.assertFalse(self.requests.exists())
                self.assertEqual(json.loads((self.root / f"{workload}-1").read_text()), {"owner": "winner"})

    def test_disk_ops_rolls_back_only_successful_creates(self):
        (self.root / "bench-1").write_text(json.dumps({RUN_LABEL: "previous"}))
        result = self.run_workload("disk-ops", "current", "bench", end=3, race=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("existing run ID: previous", result.stdout + result.stderr)
        self.assertEqual((self.root / "rolled-back").read_text().splitlines(), ["bench-2"])
        self.assertEqual(json.loads((self.root / "bench-1").read_text()), {RUN_LABEL: "previous"})
        self.assertEqual(json.loads((self.root / "bench-3").read_text()), {"owner": "winner"})
        self.assertFalse(self.requests.exists())

    def test_namespace_lookup_errors_are_retried_without_creating(self):
        from utils import common

        logger = Mock()
        with patch.object(common, "run_kubectl_command", side_effect=[
            subprocess.TimeoutExpired("kubectl", 30), (1, "", "Forbidden"), (1, "", "Forbidden")
        ]) as kubectl, patch.object(common.time, "sleep"):
            self.assertFalse(common.create_namespace("bench", logger, run_id="run-a"))

        self.assertEqual([call.args[0][0] for call in kubectl.call_args_list], ["get"] * 3)
        self.assertIn("timed out", str(logger.warning.call_args_list[0].args[-1]))
        self.assertEqual(str(logger.error.call_args.args[-1]), "Forbidden")

    def test_waits_for_terminating_namespace_before_creating(self):
        from utils import common

        terminating = json.dumps({"metadata": {}, "status": {"phase": "Terminating"}})
        with patch.object(common, "run_kubectl_command", side_effect=[
            (0, terminating, ""), (0, "", ""), (0, "", "")
        ]) as kubectl, patch.object(common.time, "sleep"), patch.dict(
            os.environ, VIRTBENCH_NAMESPACE_WAIT_TIMEOUT="5"
        ):
            self.assertTrue(common.create_namespace("bench", run_id="run-a"))
        self.assertEqual([call.args[0][0] for call in kubectl.call_args_list], ["get", "get", "create"])
        self.assertLessEqual(kubectl.call_args_list[1].kwargs["timeout"], 5)

        with patch.object(common, "run_kubectl_command", return_value=(0, terminating, "")) as kubectl, \
                patch.dict(os.environ, VIRTBENCH_NAMESPACE_WAIT_TIMEOUT="0"):
            self.assertFalse(common.create_namespace("bench", run_id="run-a"))
        kubectl.assert_called_once()

    @unittest.skipUnless(os.getenv("VIRTBENCH_WATCH_TEST_KUBECONFIG"), "requires an explicit test kubeconfig")
    def test_first_added_event_has_caller_uuid(self):
        from unittest.mock import patch
        with patch.dict(os.environ, KUBECONFIG=os.environ["VIRTBENCH_WATCH_TEST_KUBECONFIG"]):
            for workload in ("datasource-clone", "disk-ops"):
                with self.subTest(workload=workload):
                    run_id = str(uuid4())
                    prefix = "virtbench-watch-" + run_id
                    name = prefix + "-1"
                    selector = "fieldSelector=metadata.name%3D" + name
                    url = "/api/v1/namespaces?" + selector
                    listing = json.loads(subprocess.check_output(["kubectl", "get", "--raw", url], timeout=15))
                    self.assertFalse(listing["items"])
                    version = listing["metadata"]["resourceVersion"]
                    try:
                        result = self.run_workload(workload, run_id, prefix, live=True)
                        watch = url + f"&watch=true&resourceVersion={version}&timeoutSeconds=3"
                        output = subprocess.check_output(["kubectl", "get", "--raw", watch], timeout=15)
                        self.assertTrue(output.strip(), result.stdout + result.stderr)
                        event = json.loads(output.splitlines()[0])
                        self.assertEqual(event["type"], "ADDED")
                        self.assertEqual(event["object"]["metadata"]["labels"][RUN_LABEL], run_id)
                    finally:
                        subprocess.run(["kubectl", "delete", "namespace", name, "--ignore-not-found",
                                        "--wait=false"], check=True, timeout=15)
