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
if args == ['cluster-info'] or args[:2] == ['get', 'pod']:
    print('Running')
    sys.exit(0)
if args[:2] == ['get', 'namespace'] or args[:3] == ['create', '-f', '-']:
    live = os.environ.get('LIVE_KUBECTL')
    if args[0] == 'get':
        if live:
            os.execv(live, ['kubectl', *args])
        sys.exit(0 if (root / args[2]).exists() else 1)
    namespace = json.load(sys.stdin)
    assert namespace['kind'] == 'Namespace'
    if live:
        sys.exit(subprocess.run([live, *args], input=json.dumps(namespace), text=True).returncode)
    path = root / namespace['metadata']['name']
    if os.environ.get('LOSE_RACE'):
        path.write_text(json.dumps({'owner': 'winner'}))
    if path.exists():
        print('Error from server (AlreadyExists)', file=sys.stderr)
        sys.exit(1)
    path.write_text(json.dumps(namespace['metadata'].get('labels', {})))
    print(json.dumps({'metadata': {'uid': 'test-uid'}}))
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

    def run_workload(self, workload, run_id, prefix, end=1, race=False, live=False):
        options = ["--skip-vm-creation", "--num-disks", "1"]
        if workload == "disk-ops":
            options = ["--storage-class", "test", "--create-vms", "--skip-validation",
                       "--vm-template", str(ROOT / "examples/vm-templates/rhel9-vm-datasource.yaml")]
        if race:
            options = [arg for arg in options if arg != "--skip-vm-creation"]
            options.append("--cleanup")
            if workload == "datasource-clone":
                options.append("--yes")
        env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"],
                   LOSE_RACE="yes" if race else "", LIVE_KUBECTL=shutil.which("kubectl") if live else "")
        return subprocess.run(
            [sys.executable, "-m", "virtbench.cli", "--uuid", run_id, "--log-file",
             str(self.root / "benchmark.log"), workload, "--start", "1", "--end", str(end),
             "--namespace-prefix", prefix, *options],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=45,
        )

    def test_disk_ops_helper_namespace_excludes_run_id(self):
        path = ROOT / "disk-ops-benchmark/measure-disk-ops.py"
        spec = importlib.util.spec_from_file_location("disk_ops_helper_test", path)
        disk_ops = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(disk_ops)
        with patch.dict(os.environ, {"VIRTBENCH_RUN_ID": "run-a"}), \
                patch.object(disk_ops, "run_cmd", side_effect=[(1, "", ""), (1, "", ""), (0, "", ""), (0, "", "")]) as run, \
                patch.object(disk_ops.subprocess, "run", return_value=Mock(returncode=0)):
            self.assertEqual(disk_ops.ensure_ssh_pod("ssh", "shared-ssh", Mock()), (True, True))

        self.assertEqual(
            run.call_args_list[2].args[0],
            "kubectl create namespace shared-ssh --dry-run=client -o yaml | kubectl apply -f -",
        )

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

    def test_lost_create_race_preserves_workload_behavior(self):
        for workload in ("datasource-clone", "disk-ops"):
            with self.subTest(workload=workload):
                result = self.run_workload(workload, str(uuid4()), workload, race=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("AlreadyExists", result.stdout + result.stderr)
                if workload == "disk-ops":
                    self.assertIn("'apply'", self.requests.read_text())
                else:
                    self.assertFalse(self.requests.exists())
                self.assertEqual(json.loads((self.root / f"{workload}-1").read_text()), {"owner": "winner"})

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
