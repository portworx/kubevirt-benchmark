"""Offline regression tests for global --log-level propagation to benchmark scripts.

The root virtbench CLI accepts debug/info/warn/error while the underlying
benchmark scripts accept DEBUG/INFO/WARNING/ERROR. These tests verify that the
global level reaches every workload by default (warn -> WARNING) and that an
explicit subcommand --log-level takes precedence over the global one.

No cluster is required: each wrapper forwards its work to a subprocess, which
is mocked here so the forwarded command line can be inspected.
"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

try:
    from click.testing import CliRunner
    from virtbench.cli import cli
    from virtbench.common import SCRIPT_LOG_LEVELS, normalize_log_level
except ModuleNotFoundError as error:
    raise unittest.SkipTest(f'CLI dependency unavailable: {error.name}')

# Root CLI level -> script-level name expected on the forwarded command line
LEVEL_MAP = [('debug', 'DEBUG'), ('info', 'INFO'),
             ('warn', 'WARNING'), ('error', 'ERROR')]

# (module to patch, root-CLI args) for every workload that forwards --log-level
WARN_AFFECTED_COMMANDS = [
    ('datasource_clone', ['datasource-clone', '--start', '1', '--end', '1']),
    ('failure_recovery', ['failure-recovery', '--node', 'worker-1']),
    ('migration', ['migration']),
    ('validate', ['validate-cluster']),
    ('fio', ['fio', '--action', 'status', '--start', '1', '--end', '1']),
    ('disk_ops', ['disk-ops', '--start', '1', '--end', '1', '--storage-class', 'fake']),
    ('elbencho', ['elbencho', '--namespace-prefix', 'ns', '--start', '1',
                  '--end', '1', '--vm-name', 'vm', '--action', 'status']),
    ('chaos', ['chaos-benchmark', '--cleanup-only', '--concurrency', '1']),
    ('chaos', ['chaos-benchmark', '--storage-class', 'fake', '--concurrency', '1']),
]

# vm-ops subcommands that forward --log-level (rebalance-vms script has no such option)
WARN_VM_OPS = [
    ['vm-ops', 'drain-nodes', '--nodes', 'worker-1'],
    ['vm-ops', 'vm-snapshot', '--namespace-prefix', 'ns', '--start', '1',
     '--end', '1', '--vm-name', 'vm'],
    ['vm-ops', 'run-blkdiscard', '--namespace-prefix', 'ns', '--start', '1',
     '--end', '1', '--vm-name', 'vm'],
    ['vm-ops', 'power-toggle-vms', '--action', 'on', '--namespace-prefix', 'ns',
     '--start', '1', '--end', '1', '--vm-name', 'vm'],
]

# Commands with their own --log-level option: it must override the global level
SUBCOMMAND_LEVEL_COMMANDS = [
    ('fio', ['fio', '--action', 'status', '--start', '1', '--end', '1']),
    ('disk_ops', ['disk-ops', '--start', '1', '--end', '1', '--storage-class', 'fake']),
    ('elbencho', ['elbencho', '--namespace-prefix', 'ns', '--start', '1',
                  '--end', '1', '--vm-name', 'vm', '--action', 'status']),
    ('chaos', ['chaos-benchmark', '--cleanup-only', '--concurrency', '1']),
]


def forwarded_command(root_args, module):
    """
    Run the root CLI and return the command forwarded to the benchmark script.

    The repo root is injected so the invocation works from any cwd, and the
    wrapper's subprocess.run() is replaced with a recorder.
    """
    captured = {}

    def record_run(cmd, cwd=None):
        captured['cmd'] = list(cmd)
        return SimpleNamespace(returncode=0)

    with patch('virtbench.cli.find_repo_root', return_value=ROOT):
        with patch(f'virtbench.commands.{module}.subprocess.run', side_effect=record_run):
            result = CliRunner().invoke(cli, root_args)
    assert result.exit_code == 0, f'{result.output}\nexception: {result.exception!r}'
    return captured['cmd']


def forwarded_log_level(root_args, module):
    """Return the --log-level value a wrapper forwarded to its script."""
    cmd = forwarded_command(root_args, module)
    return cmd[cmd.index('--log-level') + 1]


class NormalizeLogLevelTests(unittest.TestCase):
    def test_maps_cli_level_names_to_script_level_names(self):
        cases = {
            'debug': 'DEBUG', 'DEBUG': 'DEBUG', 'Debug': 'DEBUG',
            'info': 'INFO', 'INFO': 'INFO',
            'warn': 'WARNING', 'WARN': 'WARNING', 'warning': 'WARNING',
            'error': 'ERROR', 'ERROR': 'ERROR',
        }
        for level, expected in cases.items():
            with self.subTest(level=level):
                self.assertEqual(normalize_log_level(level), expected)

    def test_rejects_levels_the_scripts_do_not_accept(self):
        for level in ('fatal', 'verbose', ''):
            with self.subTest(level=level):
                with self.assertRaises(ValueError):
                    normalize_log_level(level)

    def test_script_levels_round_trip(self):
        for level in SCRIPT_LOG_LEVELS:
            with self.subTest(level=level):
                self.assertEqual(normalize_log_level(level), level)


class GlobalLevelTests(unittest.TestCase):
    """The global --log-level must control every workload by default."""

    def test_all_four_levels_reach_the_datasource_clone_script(self):
        for cli_level, script_level in LEVEL_MAP:
            with self.subTest(level=cli_level):
                level = forwarded_log_level(
                    ['--log-level', cli_level, 'datasource-clone',
                     '--start', '1', '--end', '1'],
                    'datasource_clone')
                self.assertEqual(level, script_level)

    def test_all_four_levels_reach_the_fio_script(self):
        for cli_level, script_level in LEVEL_MAP:
            with self.subTest(level=cli_level):
                level = forwarded_log_level(
                    ['--log-level', cli_level, 'fio', '--action', 'status',
                     '--start', '1', '--end', '1'],
                    'fio')
                self.assertEqual(level, script_level)

    def test_warn_maps_to_warning_for_every_affected_workload(self):
        for module, args in WARN_AFFECTED_COMMANDS:
            with self.subTest(command=args[0]):
                self.assertEqual(
                    forwarded_log_level(['--log-level', 'warn'] + args, module),
                    'WARNING')

    def test_warn_maps_to_warning_for_every_forwarding_vm_ops_operation(self):
        for args in WARN_VM_OPS:
            with self.subTest(operation=args[1]):
                self.assertEqual(
                    forwarded_log_level(['--log-level', 'warn'] + args, 'vm_ops'),
                    'WARNING')

    def test_rebalance_vms_does_not_forward_log_level(self):
        # rebalance-vms.py has no --log-level option; forwarding one would exit 2
        cmd = forwarded_command(
            ['--log-level', 'warn', 'vm-ops', 'rebalance-vms', '--dry-run'], 'vm_ops')
        self.assertNotIn('--log-level', cmd)

    def test_default_global_level_is_info(self):
        for module, args in [
            ('datasource_clone', ['datasource-clone', '--start', '1', '--end', '1']),
            ('fio', ['fio', '--action', 'status', '--start', '1', '--end', '1']),
        ]:
            with self.subTest(command=args[0]):
                self.assertEqual(forwarded_log_level(args, module), 'INFO')

    def test_root_level_is_case_insensitive(self):
        self.assertEqual(
            forwarded_log_level(['--log-level', 'WARN', 'validate-cluster'], 'validate'),
            'WARNING')


class SubcommandLevelPrecedenceTests(unittest.TestCase):
    """An explicit subcommand --log-level overrides the global level."""

    def test_subcommand_level_overrides_the_global_level(self):
        for module, args in SUBCOMMAND_LEVEL_COMMANDS:
            with self.subTest(command=args[0]):
                level = forwarded_log_level(
                    ['--log-level', 'debug'] + args + ['--log-level', 'WARNING'],
                    module)
                self.assertEqual(level, 'WARNING')

    def test_global_debug_is_used_when_no_subcommand_level_is_given(self):
        for module, args in SUBCOMMAND_LEVEL_COMMANDS:
            with self.subTest(command=args[0]):
                level = forwarded_log_level(['--log-level', 'debug'] + args, module)
                self.assertEqual(level, 'DEBUG')


if __name__ == '__main__':
    unittest.main()
