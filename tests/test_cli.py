import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from etaroute import cli

EXAMPLES = Path(__file__).resolve().parent.parent / 'examples'
NOW = '2026-03-02T09:00:00+00:00'


class Cli(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        for f in EXAMPLES.iterdir():
            shutil.copy(f, self.dir)
        self.fleet = str(self.dir / 'fleet.json')
        patch = mock.patch.dict(os.environ, {'ETAROUTE_NOW': NOW})
        patch.start()
        self.addCleanup(patch.stop)

    def call(self, *argv, stdin=''):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(sys, 'stdin', io.StringIO(stdin)):
            rc = cli.main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def place(self, *argv):
        rc, out, _ = self.call('place', '--fleet', self.fleet, *argv)
        return rc, json.loads(out)

    def test_example_gpu_job_goes_to_the_tower(self):
        rc, d = self.place('--job', 'embed-docs', '--kind', 'embed')
        self.assertEqual((rc, d['winner'], d['machines']['tower']['source']), (0, 'tower', 'prior'))

    def test_example_cpu_job_moves_to_the_vps_when_the_laptop_is_on_battery(self):
        self.assertEqual(self.place('--job', 'unit-tests', '--needs', 'posix')[1]['winner'], 'laptop')
        (self.dir / 'laptop-status.json').write_text('{"on_battery": true}')
        d = self.place('--job', 'unit-tests', '--needs', 'posix')[1]
        self.assertEqual(d['winner'], 'vps')
        self.assertEqual(d['machines']['laptop'], {'excluded': ['on_battery is true (exclude_when)']})

    def test_shards_and_explain(self):
        rc, out, _ = self.call('shards', '--fleet', self.fleet, '--job', 'unit-tests', '--needs', 'posix',
                               '--tests-file', str(self.dir / 'tests.txt'), '--durations', str(self.dir / 'durations.json'))
        plan = json.loads(out)
        self.assertEqual(sorted(t for s in plan['shards'].values() for t in s['tests']),
                         sorted((self.dir / 'tests.txt').read_text().split()))
        rc, text, _ = self.call('explain', stdin=out)
        self.assertIn('excluded tower: needs posix (os is windows)', text)

    def test_run_records_time_and_exit_code(self):
        rc, _, err = self.call('run', '--fleet', self.fleet, '--job', 'hello', '--', sys.executable, '-c', 'raise SystemExit(3)')
        self.assertEqual(rc, 3)
        self.assertIn('hello -> studio (no history', err)
        row = json.loads((self.dir / 'history.jsonl').read_text().splitlines()[-1])
        self.assertEqual((row['machine'], row['job_key'], row['rc']), ('studio', 'hello', 3))

    def test_timeout_is_recorded_as_a_drop_code(self):
        rc, _, _ = self.call('run', '--fleet', self.fleet, '--job', 'slow', '--timeout', '0.5', '--',
                             sys.executable, '-c', 'import time; time.sleep(30)')
        self.assertEqual(rc, 124)
        self.assertEqual(json.loads((self.dir / 'history.jsonl').read_text().splitlines()[-1])['rc'], 124)

    def test_dry_run_prints_the_ssh_command_and_runs_nothing(self):
        before = (self.dir / 'history.jsonl').read_text()
        rc, out, _ = self.call('run', '--fleet', self.fleet, '--job', 'unit-tests', '--needs', 'posix', '--dry-run',
                               '--', 'pytest', '-q', 'tests/a b.py')
        self.assertEqual(json.loads(out)['command'],
                         ['ssh', '-o', 'BatchMode=yes', '--', 'laptop.example.com', "pytest -q 'tests/a b.py'"])
        self.assertEqual((self.dir / 'history.jsonl').read_text(), before)

    def test_unreadable_history_lines_are_skipped_and_reported(self):
        with open(self.dir / 'history.jsonl', 'a') as f:
            f.write('not json\n{"machine": "vps"}\n')
        rc, out, err = self.call('place', '--fleet', self.fleet, '--job', 'unit-tests')
        self.assertEqual(rc, 0)
        self.assertIn('skipped 2 unreadable line(s)', err)

    def test_status_command_failure_excludes_the_machine(self):
        fleet = json.loads(Path(self.fleet).read_text())
        fleet['machines']['laptop'].update(status_cmd='exit 255')
        Path(self.fleet).write_text(json.dumps(fleet))
        d = self.place('--job', 'unit-tests')[1]
        self.assertEqual(d['machines']['laptop'], {'excluded': ['status unknown: status_cmd exited 255']})

    def test_readme_status_cmd_excludes_an_unreachable_laptop(self):
        """The README's copy-paste status_cmd, with its ssh call swapped for a stand-in that prints or fails."""
        readme = (EXAMPLES.parent / 'README.md').read_text()
        cmd = json.loads('{' + next(l for l in readme.splitlines() if l.startswith('"status_cmd"')) + '}')['status_cmd']
        ssh = 'ssh -o BatchMode=yes laptop.example.com pmset -g batt'
        self.assertIn(ssh, cmd)
        fleet = json.loads(Path(self.fleet).read_text())
        for stand_in, want in (("echo \"Now drawing from 'AC Power'\"", None),
                               ("echo \"Now drawing from 'Battery Power'\"", ['on_battery is true (exclude_when)']),
                               ('sh -c "exit 255"', ['status unknown: status_cmd exited 1'])):
            fleet['machines']['laptop'].update(status_cmd=cmd.replace(ssh, stand_in))
            Path(self.fleet).write_text(json.dumps(fleet))
            d = self.place('--job', 'unit-tests')[1]
            self.assertEqual(d['machines']['laptop'].get('excluded'), want, stand_in)

    def test_python_api_from_files(self):
        import datetime as dt
        import etaroute
        fleet = etaroute.load_fleet(self.fleet)
        history, skipped = etaroute.load_history(fleet['history'])
        d = etaroute.place(fleet, history, etaroute.make_job('unit-tests', needs=['posix']),
                            load=etaroute.load_samples(fleet['load']), status=etaroute.read_status(fleet),
                            now=dt.datetime(2026, 3, 2, 9, 0, tzinfo=dt.timezone.utc))
        self.assertEqual((skipped, d['winner'], d['machines']), (0, 'laptop', self.place('--job', 'unit-tests', '--needs', 'posix')[1]['machines']))

    def test_bad_config_is_one_line_and_exit_2(self):
        Path(self.fleet).write_text('{"machines": {"x": {"cpus": 4, "os": "linux"}}}')
        rc, _, err = self.call('place', '--fleet', self.fleet, '--job', 'j')
        self.assertEqual(rc, 2)
        self.assertIn('needs "ssh": "<target>" or "local": true', err)


if __name__ == '__main__':
    unittest.main()
