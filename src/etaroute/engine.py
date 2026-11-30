"""Placement engine: pure functions over a parsed fleet, run history, load samples and status readings.

A job goes to the machine predicted to finish it soonest; a test suite splits into shards weighted by each machine's
predicted speed. Every decision is a JSON-serialisable dict that gives each machine's predicted seconds or the reasons
it was excluded. Nothing here reads files, runs commands or looks at the clock: the caller passes `now`.
"""
import datetime as dt
import json
import math
import statistics

ALPHA = 0.3                # EWMA weight of the newest run: run times drift with the code, so recent runs count most
MIN_RUNS = 3               # fewer measured runs than this on a machine and it gets a prior instead: one or two runs
                           # (a cold cache, a first build) were too noisy to trust on their own
PRIOR_FLOOR = 0.5          # a prior is never under half the measured machine's seconds: CPU-count guesses for
                           # unmeasured machines came out over-optimistic (many slow cores are not many fast ones)
RUN_PRIOR_S = 600          # a job with no estimate and no measured run anywhere, when the local machine cannot take
                           # its first run: the same figure everywhere, so it ranks machines by speed ratio and setup
REMOTE_SETUP_S = 20        # fixed cost before a job starts on a remote machine (ssh, checkout sync) unless configured
STALE_LOAD_S = 600         # a load sample older than 10 minutes says nothing about now: no load adjustment then
LOAD_CAP = 2               # a CPU-bound job's slowdown from load is at most 2x until the machine is swamped ...
SATURATED_PER_CPU = 8      # ... past this load per CPU, then it grows with the excess: a 1-minute load average counts
                           # I/O waits and short spikes, and loaded machines measured at most ~2x slower, not load/cpus
DROP_RUNS = 10             # drop rate over a machine's last 10 runs of the job: one drop weighs a tenth ...
DROP_DAYS = 7              # ... within the last week, so a flaky machine left unpicked climbs back on its own
DROP_RCS = (124, 255)      # exit codes that mean the run was lost, not that it failed: timeout(1) and ssh's own error
TIE_BAND_S, TIE_BAND_SHARE = 30, 0.1   # machines within max(30 s, 10 % of the best) tie: then the local machine, then
                                       # the configured preference order wins, since a few seconds of prediction are noise
GPU_SPEEDUP_PRIOR = 0.2    # a GPU-helped job's predicted seconds on an unmeasured GPU machine: ~5x faster
GPU_KINDS = ('train', 'embed', 'infer', 'ocr', 'transcribe', 'media')   # job kinds a GPU helps unless --gpu says no
OS_NAMES = {'linux': 'linux', 'darwin': 'darwin', 'mac': 'darwin', 'macos': 'darwin', 'windows': 'windows'}
NO_HISTORY = 'no history: the first run measures it here'


def ewma(values):
    """Oldest first; each newer value moves the average by ALPHA. None for no values."""
    out = None
    for v in values:
        out = v if out is None else ALPHA * v + (1 - ALPHA) * out
    return out


def parse_time(value):
    """An ISO 8601 string as an aware datetime (no offset: UTC), else None."""
    try:
        at = dt.datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=dt.timezone.utc)


def _number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def gpu_mode(kind, gpu=None, needs=()):
    """'needs' (GPU machines only), 'helps' (faster on a GPU) or 'no'."""
    if 'gpu' in needs:
        return 'needs'
    return gpu or ('helps' if kind in GPU_KINDS else 'no')


def needs_reasons(machine, needs, vram_gb=None):
    """Why `machine` cannot run a job with these needs: OS names, posix, gpu, VRAM, and any other word as a tag."""
    out, system, tags = [], machine['os'], set(machine.get('tags') or ())
    for need in needs:
        if need in OS_NAMES:
            if system != OS_NAMES[need]:
                out.append(f'needs {OS_NAMES[need]} (os is {system})')
        elif need == 'posix':
            if system == 'windows':
                out.append('needs posix (os is windows)')
        elif need == 'gpu':
            if not machine.get('gpu'):
                out.append('needs gpu')
        elif need not in tags:
            out.append(f'needs tag {need}')
    vram = machine.get('vram_gb')
    if vram_gb is not None and machine.get('gpu') and _number(vram) and vram < vram_gb:
        out.append(f'needs {vram_gb:g} GB VRAM (has {vram:g})')
    return out


def availability_reasons(machine, status):
    """`exclude_when` {key: value} against the machine's status reading ({...} or {'error': why})."""
    rule = machine.get('exclude_when')
    if not rule:
        return []
    if status is None or 'error' in status:
        return [f"status unknown: {(status or {}).get('error', 'no reading')}"]
    return [f'{key} is {json.dumps(value)} (exclude_when)' for key, value in rule.items() if status.get(key) == value]


def load_factor(load, cpus):
    """A CPU-bound job's slowdown: max(1, load/cpus), at most LOAD_CAP until load/cpus passes SATURATED_PER_CPU,
    then LOAD_CAP plus the excess, so a swamped machine still looks slow."""
    raw = max(1, load / cpus)
    return min(raw, LOAD_CAP + max(0, raw - SATURATED_PER_CPU))


def current_load(sample, now):
    """(load, note): the sampled 1-minute load if fresh, else None: no load adjustment (slowdown 1)."""
    at = parse_time((sample or {}).get('sampled_at')) if sample else None
    if not sample or not _number(sample.get('load')) or at is None:
        return None, 'no fresh sample'
    age = (now - at).total_seconds()
    if age > STALE_LOAD_S:
        old = f'{round(age / 60)} min' if age < 7200 else f'{round(age / 3600)} h' if age < 172800 else f'{round(age / 86400)} days'
        return None, f'no fresh sample ({old} old)'
    return float(sample['load']), 'sampled'


def runs_of(history, key):
    """{machine: [unloaded seconds, oldest first]} of `key`'s successful runs (rc 0: a crash or a lost run says little
    about how long the job takes). A run's seconds are
    divided by the slowdown it was placed under, so a run on a busy machine does not make the machine look slow."""
    out = {}
    for row in sorted(history, key=lambda r: r['ended_at']):
        if row['job_key'] == key and row['rc'] == 0:
            out.setdefault(row['machine'], []).append(row['seconds'] / row.get('slowdown', 1))
    return out


def drops(history, machine, key, now):
    """(drops, runs) over `machine`'s last DROP_RUNS runs of `key` within DROP_DAYS. A failing test (rc 1) is no drop."""
    since = now - dt.timedelta(days=DROP_DAYS)
    rows = sorted((r for r in history if r['machine'] == machine and r['job_key'] == key and r['ended_at'] >= since),
                  key=lambda r: r['ended_at'], reverse=True)[:DROP_RUNS]
    return sum(r['rc'] in DROP_RCS for r in rows), len(rows)


def speed_ratio(host, base, history, key, machines):
    """(seconds on `host` per second on `base`, basis). Learned: the median EWMA ratio over other jobs measured on both,
    because a VPS vCPU and a desktop core differ; only without a shared job, the CPU-count ratio."""
    if host == base:
        return 1.0, 'same machine'
    ratios = []
    for other in sorted({r['job_key'] for r in history} - {key}):
        runs = runs_of(history, other)
        if runs.get(host) and runs.get(base):
            ratios.append(ewma(runs[host]) / ewma(runs[base]))
    if ratios:
        return statistics.median(ratios), f'{len(ratios)} shared job(s)'
    return machines[base]['cpus'] / machines[host]['cpus'], f"cpus {machines[base]['cpus']}/{machines[host]['cpus']}"


def _predict(name, fleet, history, job, load, now, runs, reference):
    machines, m = fleet['machines'], fleet['machines'][name]
    helped = job['gpu'] in ('helps', 'needs')
    gpu = lambda h: (machines[h].get('gpu_speedup', GPU_SPEEDUP_PRIOR) if helped and machines[h].get('gpu') else 1)
    values, row = runs.get(name, []), {}
    if len(values) >= MIN_RUNS:
        run_s, row = ewma(values), {'source': 'measured'}
    else:
        base = reference or fleet.get('local') or max(machines, key=lambda h: (machines[h]['cpus'], h))
        ratio, basis = speed_ratio(name, base, history, job['key'], machines)
        factor = gpu(name) / gpu(base)
        if reference:
            run_s = ewma(runs[reference]) * max(PRIOR_FLOOR, ratio) * factor
            row = {'source': 'prior', 'from': reference}
        else:
            run_s = (job['est_s'] if job['est_s'] is not None else RUN_PRIOR_S) * ratio * factor
            row = {'source': 'estimate' if job['est_s'] is not None else 'default', 'from': base}
        row.update(basis=f'x{ratio:.2f} ({basis})', **({'gpu_factor': round(factor, 3)} if factor != 1 else {}))
    cur, note = current_load((load or {}).get(name), now)
    slowdown = 1 if cur is None else load_factor(cur, m['cpus'])
    setup_s = 0 if m.get('local') else m.get('setup_s', REMOTE_SETUP_S)
    run_s *= slowdown
    return {'total_s': round(setup_s + run_s, 1), 'run_s': round(run_s, 1), 'setup_s': float(setup_s), 'runs': len(values),
            'slowdown': round(slowdown, 3), 'load': None if cur is None else round(cur, 2), 'load_note': note, **row}


def predict_all(fleet, history, job, load, now, eligible):
    """Every machine's prediction (excluded ones too: a shard plan scales test durations from any machine), a drop
    cost priced against a rerun on the best other `eligible` machine, and the job's reference: the machine with the most
    measured runs, then the fastest."""
    runs = runs_of(history, job['key'])
    reference = min(runs, key=lambda h: (-len(runs[h]), ewma(runs[h]), h), default=None)
    out = {h: _predict(h, fleet, history, job, load, now, runs, reference) for h in fleet['machines']}
    clean = {h: p['total_s'] for h, p in out.items()}
    for h, p in out.items():
        n, total = drops(history, h, job['key'], now)
        if n:
            rerun = min((clean[o] for o in eligible if o != h), default=p['run_s'])
            p['drop_s'] = round(n / total * (p['run_s'] + rerun), 1)
            p.update(drops=f'{n}/{total}', total_s=round(p['total_s'] + p['drop_s'], 1))
    return out, reference


def make_job(key, needs=(), est_s=None, kind=None, gpu=None, vram_gb=None):
    needs = tuple(needs)
    return {'key': key, 'needs': needs, 'est_s': est_s, 'kind': kind, 'gpu': gpu_mode(kind, gpu, needs), 'vram_gb': vram_gb}


def place(fleet, history, job, *, load=None, status=None, now):
    """The decision for `job` (make_job): winner, by, why, each machine's prediction or exclusion, and the inputs."""
    return _place(fleet, history, job, load, status, now)[0]


def _place(fleet, history, job, load, status, now):
    machines, local, prefer = fleet['machines'], fleet.get('local'), fleet.get('prefer') or []
    excluded = {h: r for h in machines if (r := needs_reasons(machines[h], job['needs'], job['vram_gb'])
                                           + availability_reasons(machines[h], (status or {}).get(h)))}
    predicted, reference = predict_all(fleet, history, job, load, now, [h for h in machines if h not in excluded])
    candidates = sorted((h for h in machines if h not in excluded), key=lambda h: (predicted[h]['total_s'], h))
    total = {h: predicted[h]['total_s'] for h in candidates}
    gpu_elsewhere = job['gpu'] == 'helps' and any(machines[h].get('gpu') for h in candidates) and \
        not (local and machines[local].get('gpu'))
    band = round(max(TIE_BAND_S, TIE_BAND_SHARE * total[candidates[0]]), 1) if candidates else None
    if not candidates:
        winner, by, why = None, None, 'no machine can take this job'
    elif reference is None and job['est_s'] is None and local in candidates and not gpu_elsewhere:
        winner, by, why = local, 'no-history', NO_HISTORY
    else:
        best = total[candidates[0]]
        contenders = [h for h in candidates if total[h] - best <= band]
        rank = lambda h: (h != local, prefer.index(h) if h in prefer else len(prefer), total[h], h)
        winner = min(contenders, key=rank)
        others = [h for h in candidates if h != winner]
        by = 'only' if len(candidates) == 1 else 'score' if winner == candidates[0] else 'tie'
        why = {'only': f'only {winner} can take it: {total[winner]} s',
               'score': f'{winner} finishes first: {total[winner]} s' + (f', next {others[0]} {total[others[0]]} s' if others else ''),
               'tie': f"{winner} wins the tie ({'local machine' if winner == local else 'preference order'}): "
                      f'{total[winner]} s, within {band} s of the best {best} s'}[by]
    decision = {'job': job['key'], 'winner': winner, 'by': by, 'why': why,
            'ranking': candidates, 'tie_band_s': band, 'reference': reference,
            'machines': {h: {'excluded': excluded[h]} if h in excluded else predicted[h] for h in machines},
            'inputs': {'needs': list(job['needs']), 'est_s': job['est_s'], 'kind': job['kind'], 'gpu': job['gpu'],
                       'vram_gb': job['vram_gb'], 'local': local, 'prefer': prefer, 'now': now.isoformat(),
                       'history_runs': len(history), 'status': status or {}}}
    return decision, predicted


def _lpt(cost, speed, fixed, use):
    """Longest first, each test into the machine that would finish it soonest (fixed + work / speed)."""
    work, shards = dict.fromkeys(use, 0.0), {h: [] for h in use}
    for test in sorted(cost, key=lambda t: (-cost[t], t)):
        h = min(sorted(use), key=lambda h: (fixed[h] + (work[h] + cost[test]) / speed[h], h))
        work[h] += cost[test]
        shards[h].append(test)
    finish = {h: fixed[h] + work[h] / speed[h] for h in use if shards[h]}
    return {'shards': shards, 'work': work, 'finish': finish, 'makespan': max(finish.values(), default=0.0)}


def plan_shards(fleet, history, job, tests, durations=None, *, max_shards=None, load=None, status=None, now):
    """Split `tests` over the machines that can run `job`. `durations` are seconds measured on `durations_on` (the local
    machine, else the job's reference); a test without one costs the median known duration, or 1 s with none known.
    Each machine's speed is that machine's predicted job seconds over its own; its setup_s is paid once per shard. A
    machine whose fixed cost makes the plan slower than leaving it out is dropped, as are the extra ones past max_shards."""
    decision, predicted = _place(fleet, history, job, load, status, now)
    excluded = {h: m['excluded'] for h, m in decision['machines'].items() if 'excluded' in m}
    if not decision['ranking']:
        return {'job': job['key'], 'shards': {}, 'makespan_s': None, 'excluded': excluded, 'why': decision['why']}
    on = fleet.get('local') or decision['reference'] or decision['ranking'][0]
    work_s = {h: p['total_s'] - p['setup_s'] for h, p in predicted.items()}
    unloaded_on = predicted[on]['run_s'] / predicted[on]['slowdown']   # durations files are timed on an idle machine
    speed = {h: unloaded_on / work_s[h] for h in decision['ranking']}
    fixed = {h: predicted[h]['setup_s'] for h in decision['ranking']}
    known = [float(v) for v in (durations or {}).values() if _number(v)]
    fill = statistics.median(known) if known else 1.0
    cost = {t: float(durations[t]) if _number((durations or {}).get(t)) else fill for t in dict.fromkeys(tests)}
    use, limit = set(decision['ranking']), max_shards or len(decision['ranking'])
    plan = _lpt(cost, speed, fixed, use)
    while len(use) > 1:
        makespan, worst = min((_lpt(cost, speed, fixed, use - {h})['makespan'], h) for h in use)
        if makespan >= plan['makespan'] and len(plan['finish']) <= limit:
            break
        use.discard(worst)
        plan = _lpt(cost, speed, fixed, use)
    shards = {h: {'tests': sorted(plan['shards'][h]), 'predicted_s': round(plan['finish'][h], 1),
                  'work_s': round(plan['work'][h], 1)} for h in sorted(plan['finish'], key=lambda h: (-plan['finish'][h], h))}
    return {'job': job['key'], 'shards': shards, 'makespan_s': round(plan['makespan'], 1), 'durations_on': on,
            'speed': {h: round(s, 3) for h, s in speed.items()}, 'fixed_s': fixed,
            'dropped': sorted(set(decision['ranking']) - set(shards)), 'excluded': excluded, 'tests': len(cost),
            'unknown_durations': sorted(t for t in cost if not _number((durations or {}).get(t))) if durations else 'all (1 s each)'}
