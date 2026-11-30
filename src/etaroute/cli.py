"""The `etaroute` command: reads fleet.json, history.jsonl, load.json and status readings, calls the engine, runs jobs."""
import argparse
import datetime as dt
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import engine

STATUS_TIMEOUT_S = 10


class ConfigError(Exception):
    pass


def load_fleet(path):
    """Parse and check fleet.json once; inside, the engine trusts its shape."""
    path = Path(path)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise ConfigError(f'{path}: {e}')
    machines = data.get('machines') if isinstance(data, dict) else None
    if not isinstance(machines, dict) or not machines:
        raise ConfigError(f'{path}: "machines" must be a non-empty object')
    for name, m in machines.items():
        where = f'{path}: machine {name}'
        if not isinstance(m, dict):
            raise ConfigError(f'{where}: must be an object')
        if type(m.get('cpus')) is not int or m['cpus'] < 1:
            raise ConfigError(f'{where}: "cpus" must be a positive integer')
        if m.get('os') not in ('linux', 'darwin', 'windows'):
            raise ConfigError(f'{where}: "os" must be linux, darwin or windows')
        if not m.get('local') and not isinstance(m.get('ssh'), str):
            raise ConfigError(f'{where}: needs "ssh": "<target>" or "local": true')
        for key in ('setup_s', 'vram_gb', 'gpu_speedup'):
            if key in m and not engine._number(m[key]):
                raise ConfigError(f'{where}: "{key}" must be a number >= 0')
        if not isinstance(m.get('exclude_when', {}), dict):
            raise ConfigError(f'{where}: "exclude_when" must be an object')
    local = [h for h, m in machines.items() if m.get('local')]
    if len(local) > 1:
        raise ConfigError(f'{path}: only one machine can be "local" (this computer), found {", ".join(local)}')
    prefer = data.get('prefer', [])
    if not isinstance(prefer, list) or set(prefer) - set(machines):
        raise ConfigError(f'{path}: "prefer" must list machine names')
    base = path.parent
    return {'machines': machines, 'local': local[0] if local else None, 'prefer': prefer,
            'history': base / data.get('history', 'history.jsonl'), 'load': base / data.get('load', 'load.json'), 'base': base}


def load_history(path):
    """Rows of history.jsonl as the engine reads them, and the count of lines skipped as unreadable."""
    rows, skipped = [], 0
    try:
        lines = Path(path).read_text().splitlines()
    except FileNotFoundError:
        return rows, 0
    for line in lines:
        if not line.strip():
            continue
        try:
            r = json.loads(line)
            row = {'machine': str(r['machine']), 'job_key': str(r['job_key']), 'seconds': float(r['seconds']),
                   'rc': int(r['rc']), 'ended_at': engine.parse_time(r['ended_at']), 'slowdown': float(r.get('slowdown', 1))}
            if row['ended_at'] is None or row['seconds'] < 0 or row['slowdown'] <= 0:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            skipped += 1
            continue
        rows.append(row)
    return rows, skipped


def load_samples(path):
    try:
        data = json.loads(Path(path).read_text())
    except FileNotFoundError:
        return {}
    except ValueError as e:
        raise ConfigError(f'{path}: {e}')
    return data if isinstance(data, dict) else {}


def read_status(fleet):
    """Each machine with an exclude_when rule: its status_file or status_cmd output, a JSON object, or {'error': why}."""
    out = {}
    for name, m in fleet['machines'].items():
        if not m.get('exclude_when'):
            continue
        try:
            if m.get('status_cmd'):
                done = subprocess.run(m['status_cmd'], shell=True, capture_output=True, text=True, timeout=STATUS_TIMEOUT_S)
                if done.returncode:
                    raise OSError(f'status_cmd exited {done.returncode}')
                text = done.stdout
            elif m.get('status_file'):
                text = (fleet['base'] / m['status_file']).read_text()
            else:
                raise OSError('no status_file or status_cmd')
            reading = json.loads(text)
            out[name] = reading if isinstance(reading, dict) else {'error': 'status is not a JSON object'}
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            out[name] = {'error': str(e)}
    return out


def now():
    """ETAROUTE_NOW pins the clock (reproducible examples and tests); otherwise the current time."""
    pinned = os.environ.get('ETAROUTE_NOW')
    at = engine.parse_time(pinned) if pinned else dt.datetime.now(dt.timezone.utc)
    if at is None:
        raise ConfigError(f'ETAROUTE_NOW={pinned!r} is not an ISO 8601 time')
    return at


def context(args):
    fleet = load_fleet(args.fleet)
    history, skipped = load_history(args.history or fleet['history'])
    if skipped:
        print(f'etaroute: skipped {skipped} unreadable line(s) in the history', file=sys.stderr)
    job = engine.make_job(args.job, [n for n in (args.needs or '').split(',') if n], args.est_s, args.kind, args.gpu, args.vram_gb)
    inputs = {'load': load_samples(args.load or fleet['load']), 'status': read_status(fleet), 'now': now()}
    return fleet, history, job, inputs


def remote_command(target, command):
    """The argv that runs `command` on `target` over ssh: one POSIX-quoted string, since ssh hands it to a shell."""
    return ['ssh', '-o', 'BatchMode=yes', '--', target, shlex.join(command)]


def record(path, row):
    with open(path, 'a') as f:
        f.write(json.dumps(row) + '\n')


def cmd_place(args):
    fleet, history, job, inputs = context(args)
    decision = engine.place(fleet, history, job, **inputs)
    print(json.dumps(decision, indent=2))
    return 0 if decision['winner'] else 3


def cmd_shards(args):
    fleet, history, job, inputs = context(args)
    tests = [t.strip() for t in Path(args.tests_file).read_text().splitlines() if t.strip() and not t.startswith('#')]
    durations = load_samples(args.durations) if args.durations else None
    plan = engine.plan_shards(fleet, history, job, tests, durations, max_shards=args.max_shards, **inputs)
    print(json.dumps(plan, indent=2))
    return 0 if plan['shards'] else 3


def cmd_run(args):
    if not args.command:
        raise ConfigError('run: give the command after --, e.g. etaroute run --job unit -- make test')
    fleet, history, job, inputs = context(args)
    decision = engine.place(fleet, history, job, **inputs)
    if args.on:
        if args.on not in fleet['machines']:
            raise ConfigError(f'--on {args.on}: no such machine')
        decision.update(winner=args.on, by='on', why=f'--on {args.on}')
    machine = decision['winner']
    if machine is None:
        print(json.dumps(decision, indent=2))
        return 3
    m = fleet['machines'][machine]
    argv = list(args.command) if m.get('local') else remote_command(m['ssh'], args.command)
    if args.dry_run:
        print(json.dumps({'decision': decision, 'command': argv}, indent=2))
        return 0
    print(f"etaroute: {job['key']} -> {machine} ({decision['why']})", file=sys.stderr)
    slowdown = (decision['machines'][machine].get('slowdown') or 1) if 'excluded' not in decision['machines'][machine] else 1
    start = time.monotonic()
    try:
        rc = subprocess.run(argv, timeout=args.timeout).returncode
    except subprocess.TimeoutExpired:
        rc = 124
    except FileNotFoundError as e:
        print(f'etaroute: {e}', file=sys.stderr)
        rc = 127
    seconds = round(time.monotonic() - start, 2)
    record(args.history or fleet['history'], {'machine': machine, 'job_key': job['key'], 'seconds': seconds, 'rc': rc,
           'ended_at': dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'), 'slowdown': slowdown})
    print(f"etaroute: {job['key']} on {machine}: rc {rc} in {seconds} s (recorded)", file=sys.stderr)
    return rc


def table(rows):
    widths = [max(len(str(r[i])) for r in rows) for i in range(len(rows[0]))]
    return '\n'.join('  '.join(str(c).ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows)


def explain(doc):
    """A readable table of a `place`, `run --dry-run` or `shards` output."""
    doc = doc.get('decision', doc)
    if 'shards' in doc:
        lines = [f"job {doc['job']}: {len(doc['shards'])} shard(s), makespan {doc['makespan_s']} s"
                 + (f", durations measured on {doc['durations_on']}" if doc.get('durations_on') else '')]
        rows = [('machine', 'tests', 'predicted_s', 'speed', 'setup_s')]
        rows += [(h, len(s['tests']), s['predicted_s'], doc['speed'][h], doc['fixed_s'][h]) for h, s in doc['shards'].items()]
        rows += [(h, '-', 'dropped', doc['speed'][h], doc['fixed_s'][h]) for h in doc.get('dropped', [])]
        return '\n'.join(lines + [table(rows)] + excluded_lines(doc['excluded']))
    excluded = {h: m['excluded'] for h, m in doc['machines'].items() if 'excluded' in m}
    if doc['winner'] is None:
        return '\n'.join([f"job {doc['job']}: {doc['why']}"] + excluded_lines(excluded))
    lines = [f"job {doc['job']} -> {doc['winner']} ({doc['by']}): {doc['why']}"]
    rows = [('machine', 'total_s', 'run_s', 'setup_s', 'slowdown', 'source', 'note')]
    for h in doc['ranking']:
        p = doc['machines'][h]
        note = [f"{p['runs']} runs" if p['source'] == 'measured' else f"from {p['from']} {p['basis']}"]
        note += [f"gpu x{p['gpu_factor']}"] if 'gpu_factor' in p else []
        note += [f"drops {p['drops']} +{p['drop_s']} s"] if 'drops' in p else []
        note += [p['load_note']] if p['load_note'] != 'sampled' else [f"load {p['load']}"]
        rows.append((h, p['total_s'], p['run_s'], p['setup_s'], p['slowdown'], p['source'], ', '.join(note)))
    return '\n'.join(lines + [table(rows), f"tie band {doc['tie_band_s']} s"] + excluded_lines(excluded))


def excluded_lines(excluded):
    return [f"excluded {h}: {'; '.join(r)}" for h, r in excluded.items()]


def cmd_explain(args):
    text = sys.stdin.read() if args.file in (None, '-') else Path(args.file).read_text()
    print(explain(json.loads(text)))
    return 0


def parser():
    files = argparse.ArgumentParser(add_help=False)
    files.add_argument('--fleet', default='fleet.json', help='fleet config (default: ./fleet.json)')
    files.add_argument('--history', help='run history JSONL (default: the fleet\'s "history", history.jsonl beside it)')
    files.add_argument('--load', help='load samples JSON (default: the fleet\'s "load", load.json beside it)')
    job = argparse.ArgumentParser(add_help=False, parents=[files])
    job.add_argument('--job', required=True, help='job key: runs with the same key are timed together')
    job.add_argument('--needs', help='comma list: linux, darwin/mac, windows, posix, gpu, or any machine tag')
    job.add_argument('--est-s', type=float, help='estimated seconds on the local machine, used until something is measured')
    job.add_argument('--kind', help=f"job kind; {', '.join(engine.GPU_KINDS)} are GPU-helped")
    job.add_argument('--gpu', choices=('helps', 'needs', 'no'), help='override the kind: GPU-helped, GPU-only, or CPU work')
    job.add_argument('--vram-gb', type=float, help='GPU memory the job needs')
    p = argparse.ArgumentParser(prog='etaroute', description='Place CI jobs and test shards on the machine that finishes soonest.')
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('place', parents=[job], help='print the placement decision as JSON').set_defaults(func=cmd_place)
    s = sub.add_parser('shards', parents=[job], help='split a test list into machine-weighted shards')
    s.add_argument('--tests-file', required=True, help='one test id per line')
    s.add_argument('--durations', help='JSON {test id: seconds on the local machine}')
    s.add_argument('--max-shards', type=int, help='use at most this many machines')
    s.set_defaults(func=cmd_shards)
    r = sub.add_parser('run', parents=[job], help='place, run the command there and record its time')
    r.add_argument('--on', help='run on this machine instead of the placed one (still recorded)')
    r.add_argument('--timeout', type=float, help='seconds before the run is stopped and recorded as rc 124')
    r.add_argument('--dry-run', action='store_true', help='print the decision and the command, run nothing')
    r.add_argument('command', nargs=argparse.REMAINDER, help='-- then the command')
    r.set_defaults(func=cmd_run)
    e = sub.add_parser('explain', help='print a decision or shard plan (file or stdin) as a table')
    e.add_argument('file', nargs='?', help='JSON from place, run --dry-run or shards (default: stdin)')
    e.set_defaults(func=cmd_explain)
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    if getattr(args, 'command', None) and args.command[0] == '--':
        args.command = args.command[1:]
    try:
        return args.func(args)
    except (ConfigError, OSError, ValueError) as e:   # a bad file or argument: one line, not a traceback
        print(f'etaroute: {e}', file=sys.stderr)
        return 2
