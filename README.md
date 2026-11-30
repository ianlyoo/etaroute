# etaroute

etaroute picks which of your machines should run a CI job, a test shard or a heavy job: the one predicted to finish it soonest. It bases the prediction on run times it has measured on each machine.

It is meant for a handful of mixed machines (a desktop, a Linux box or VPS, a Windows GPU tower, a laptop), not a cluster. It can also split a test suite into shards sized to each machine's speed.

Every decision is a JSON document. For each machine it gives the predicted seconds and how they were worked out, or the reasons the machine was left out. The rules are fixed arithmetic, so the same inputs always give the same decision. Python 3.9+, standard library only.

## The problem

Self-hosted CI runners (GitHub Actions, Buildkite, GitLab) are matched to jobs by labels or tags. A job asks for `linux` and `gpu`, and whichever matching runner is free takes it. That matches capabilities, but it does not ask which machine will finish first:

- A 4-core VPS that happens to be idle takes a job that a busy 16-core desktop would still finish sooner.
- A machine that keeps losing jobs to timeouts or dropped connections keeps getting them.
- A laptop running on battery is treated like a plugged-in desktop.
- A suite split into equal shards waits on the slowest machine.

etaroute predicts each machine's finish time from measured history, current load and known fixed costs. It charges flaky machines for the reruns they are expected to cause. It keeps a machine out of the pool while a status check says so (on battery, for example). It sizes each machine's shard by its speed.

## Terms used below

- **measured**: the prediction comes from this machine's own recent runs of the job (3 or more).
- **prior**: a starting guess for a machine that has not run the job enough times yet, scaled from a machine that has.
- **recent-weighted average**: the average of a machine's run times, with each newer run counting more than the older ones (an exponentially weighted moving average, EWMA).
- **slowdown**: how much the machine's current load is expected to stretch a CPU-bound job (1 = no effect).
- **drop**: a run that was lost (timed out, or the ssh connection broke), as opposed to one that failed.
- **tie band**: machines whose predictions are this close to the best one count as equal, and a fixed preference order picks among them.
- **makespan**: for a shard plan, the time until the last shard finishes.

## Install

```sh
git clone https://github.com/ianlyoo/etaroute && cd etaroute
python3 -m venv .venv
. .venv/bin/activate
pip install .
etaroute --help
```

The virtual environment keeps the install out of your system Python; many systems refuse a global `pip install` (PEP 668). On Windows, activate it with `.venv\Scripts\activate`. Nothing else is needed. `python3 -m etaroute` works the same as `etaroute`. To run the tests: `python3 -m unittest discover -s tests`.

## First task (under 5 minutes)

`examples/` holds a made-up fleet of four machines, with a week of run history and load samples:

- `studio`: the machine marked `"local": true`. It stands for whatever computer you run the demo on (the example calls it a desktop Mac, but any OS works).
- `tower`: a Windows box with a GPU.
- `vps`: a Linux server.
- `laptop`: a Mac laptop.

Only `studio` runs anything in this demo. The other three exist only in the config, so nothing is contacted over the network. Work on a copy so the history file you change is not the one in the repository. `ETAROUTE_NOW` pins the clock to the time of the sample data so that your output matches the output below; leave it unset in real use.

```sh
cp -r examples demo && cd demo
export ETAROUTE_NOW=2026-03-02T09:00:00Z
```

**1. A GPU-helped job goes to the tower.** `embed-docs` has only ever run on `studio` (3 runs, ~400 s). Job kinds such as `embed` and `train` run faster on a GPU, so the tower's prediction is studio's time scaled by CPU count and multiplied by a GPU speedup factor.

```sh
etaroute place --job embed-docs --kind embed | etaroute explain
```

```
job embed-docs -> tower (score): tower finishes first: 55.6 s, next laptop 213.5 s
machine  total_s  run_s  setup_s  slowdown  source    note
tower    55.6     40.6   15.0     1         prior     from studio x0.50 (cpus 8/16), gpu x0.2, no fresh sample
laptop   213.5    203.5  10.0     1         prior     from studio x0.50 (1 shared job(s)), load 2.1
vps      268.2    258.2  10.0     1         prior     from studio x0.64 (1 shared job(s)), no fresh sample (30 min old)
studio   608.9    608.9  0.0      1.5       measured  3 runs, load 12.0
tie band 30 s
```

Each row is one machine: `total_s` = `setup_s` + `run_s`, and `run_s` already includes the `slowdown`. `source` says whether the time is measured or a prior, and the note says what it was scaled from. The load samples for `tower` and `vps` are missing or older than 10 minutes, so those two get no load adjustment. Without `| etaroute explain` you get the full JSON decision: every number above, plus the inputs that were used.

**2. A CPU job goes to the fastest machine that can take it.** `unit-tests` needs a POSIX system, which rules out the tower. The laptop has the best measured time.

```sh
etaroute place --job unit-tests --needs posix | etaroute explain
```

```
job unit-tests -> laptop (score): laptop finishes first: 161.7 s, next vps 202.4 s
machine  total_s  run_s  setup_s  slowdown  source    note
laptop   161.7    151.7  10.0     1         measured  5 runs, load 2.1
vps      202.4    192.4  10.0     1         measured  4 runs, no fresh sample (30 min old)
studio   453.9    453.9  0.0      1.5       measured  5 runs, load 12.0
tie band 30 s
excluded tower: needs posix (os is windows)
```

**3. The same suite as shards.** Twelve test files with durations measured on `studio`. Each machine gets a share that matches its speed, and its setup cost counts once:

```sh
etaroute shards --job unit-tests --needs posix --tests-file tests.txt --durations durations.json | etaroute explain
```

```
job unit-tests: 3 shard(s), makespan 87.2 s, durations measured on studio
machine  tests  predicted_s  speed  setup_s
laptop   6      87.2         1.995  10.0
vps      4      85.5         1.573  10.0
studio   2      81.5         0.667  0.0
excluded tower: needs posix (os is windows)
```

**4. Unplug the laptop.** The laptop's `exclude_when` rule reads `laptop-status.json`, so once it says the laptop is on battery, the job moves to the VPS:

```sh
echo '{"on_battery": true}' > laptop-status.json
etaroute place --job unit-tests --needs posix | etaroute explain
```

```
job unit-tests -> vps (score): vps finishes first: 202.4 s, next studio 453.9 s
machine  total_s  run_s  setup_s  slowdown  source    note
vps      202.4    192.4  10.0     1         measured  4 runs, no fresh sample (30 min old)
studio   453.9    453.9  0.0      1.5       measured  5 runs, load 12.0
tie band 30 s
excluded tower: needs posix (os is windows)
excluded laptop: on_battery is true (exclude_when)
```

**5. Run something and record it.** No machine has run a job called `hello` yet, so it runs on the local machine, and that first run gives etaroute a measurement. `run` executes the command (local machines run it directly, remote ones over `ssh`) and appends the run's seconds and exit code to `history.jsonl`:

```sh
etaroute run --job hello -- python3 -c "print('hello from this machine')"
tail -n 1 history.jsonl
```

```
etaroute: hello -> studio (no history: the first run measures it here)
hello from this machine
etaroute: hello on studio: rc 0 in 0.02 s (recorded)
{"machine": "studio", "job_key": "hello", "seconds": 0.02, "rc": 0, "ended_at": "...", "slowdown": 1.5}
```

(Your seconds and `ended_at` will differ.) `etaroute run --dry-run ...` prints the decision and the exact command (for a remote machine, the `ssh` command line) without running anything.

**6. The same from Python.** The file loaders the command line uses are part of the package, so a script can make the same decision. It reads the same files, so the laptop is still on battery:

```sh
python3 - <<'EOF'
import datetime as dt
import etaroute

fleet = etaroute.load_fleet("fleet.json")
history, skipped = etaroute.load_history(fleet["history"])
decision = etaroute.place(
    fleet, history, etaroute.make_job("unit-tests", needs=["posix"]),
    load=etaroute.load_samples(fleet["load"]),
    status=etaroute.read_status(fleet),
    now=dt.datetime(2026, 3, 2, 9, 0, tzinfo=dt.timezone.utc),  # in real use: dt.datetime.now(dt.timezone.utc)
)
print(decision["winner"], "-", decision["why"])
EOF
```

```
vps - vps finishes first: 202.4 s, next studio 453.9 s
```

`now` must be a timezone-aware `datetime`. `load` and `status` are optional. Leave out `load` and no machine gets a load adjustment. Leave out `status` and every machine with an `exclude_when` rule is left out as "status unknown".

## Files

**`fleet.json`**: the machines. Paths in it are relative to the file.

```json
{
  "prefer": ["vps", "tower", "laptop", "studio"],
  "history": "history.jsonl",
  "load": "load.json",
  "machines": {
    "studio": {"cpus": 8, "os": "darwin", "local": true, "tags": ["docker"]},
    "tower":  {"cpus": 16, "os": "windows", "ssh": "tower.example.com", "setup_s": 15,
               "gpu": true, "vram_gb": 16, "gpu_speedup": 0.2, "tags": ["docker", "cuda"]},
    "vps":    {"cpus": 8, "os": "linux", "ssh": "vps.example.com", "setup_s": 10, "tags": ["docker"]},
    "laptop": {"cpus": 10, "os": "darwin", "ssh": "laptop.example.com", "setup_s": 10,
               "exclude_when": {"on_battery": true}, "status_file": "laptop-status.json"}
  }
}
```

| key | meaning |
|---|---|
| `cpus`, `os` | required; `os` is `linux`, `darwin` or `windows` |
| `local: true` | this computer: commands run as local processes, no setup cost. At most one machine. |
| `ssh` | the target for `ssh <target>` on every other machine: a host name, `user@host`, or an alias from `~/.ssh/config` (key-based login; `BatchMode=yes` is used, so etaroute never stops at a password prompt) |
| `setup_s` | fixed seconds before a job starts there (connecting, syncing the checkout); default 20 for remote machines |
| `gpu`, `vram_gb`, `gpu_speedup` | a GPU, its memory, and how much faster GPU-helped jobs run there before any are measured (default 0.2 = 5x) |
| `tags` | anything else a job can ask for with `--needs` (`docker`, `cuda`, `arm64`, ...) |
| `exclude_when` + `status_file` or `status_cmd` | leave the machine out while its status JSON matches, e.g. `{"on_battery": true}`. `status_cmd` is a shell command that prints a JSON object, run with a 10 s timeout. If the status cannot be read (the command exits non-zero, times out, or prints something that is not a JSON object), the machine is left out and the decision says why. |
| `prefer` | tie-break order after the local machine |

A `status_cmd` that checks a remote Mac laptop's power source:

```json
"status_cmd": "out=$(ssh -o BatchMode=yes laptop.example.com pmset -g batt) || exit 1; case \"$out\" in *'Battery Power'*) echo '{\"on_battery\": true}';; *) echo '{\"on_battery\": false}';; esac"
```

It captures the ssh output first and exits 1 if ssh fails, so a laptop that is asleep or offline is left out instead of being reported as plugged in.

**`history.jsonl`**: one JSON line per finished run: `machine`, `job_key`, `seconds`, `rc`, `ended_at` (ISO 8601) and an optional `slowdown` (the load slowdown the run was placed under; measured times are divided by it). `etaroute run` appends to it. You can also write it from your own runner. Lines that cannot be read are skipped, with a count on stderr.

**`load.json`** (optional): `{"<machine>": {"load": <1-minute load average>, "sampled_at": "<ISO 8601>"}}`. Sample it any way you like, for example every minute from cron: `ssh vps cut -d' ' -f1 /proc/loadavg` on Linux, `sysctl -n vm.loadavg | awk '{print $2}'` on macOS.

**Job flags** (for `place`, `shards`, `run`): `--job KEY` (runs with the same key are timed together), `--needs a,b` (`linux`, `darwin`/`mac`, `windows`, `posix` = anything but Windows, `gpu`, or a tag), `--est-s N` (estimated seconds on the local machine, used until something is measured), `--kind` (`train`, `embed`, `infer`, `ocr`, `transcribe`, `media` are GPU-helped), `--gpu helps|needs|no` (override the kind), `--vram-gb N`.

## How a decision is made

For each machine:

1. **Exclusion.** Each unmet need (OS, `posix`, `gpu`, VRAM, tag) and each matching `exclude_when` adds a named reason. A machine with any reason is left out, and its reasons are listed in the decision.
2. **Run seconds.**
   - With **3 or more successful runs** of this job key on the machine (**measured**): their recent-weighted average. Going from oldest to newest, each run moves the average 30 % of the way to its own time (an EWMA with alpha 0.3). Run times drift as the code changes, so recent runs count most.
   - With **fewer than 3**, a prior. A machine with only one or two runs uses the prior too, because a first build or a cold cache is too noisy to trust on its own. The prior starts from the job's reference machine (the one with the most measured runs). Its time is scaled by how the two machines compare on *other* jobs both have run (the median ratio), because a VPS vCPU and a desktop core are not equal. Without such a job, the CPU-count ratio is used. The prior is never less than **half** the reference machine's time, because CPU-count guesses for unmeasured machines turned out over-optimistic.
   - With no run of this job key on any machine: `--est-s`, scaled by CPU count from the local machine. With neither an estimate nor any history, the job runs on the local machine (`by: no-history`), so its first run measures it. Only when that is not possible (there is no local machine, the local machine cannot take the job, or a GPU-helped job has a GPU machine elsewhere) is a default of **600 s** used in place of `--est-s`. It is the same figure on every machine before scaling, so it ranks machines by CPU count, setup cost and load rather than predicting a real time.
   - **GPU-helped jobs** on a GPU machine that has not run them yet are multiplied by `gpu_speedup` (default 0.2).
   - Failed runs (`rc` other than 0) do not count as timings. A crash after two seconds says little about how long the job takes.
3. **Load.** A CPU-bound job slows down by `max(1, load / cpus)`, the **slowdown**. The factor stops at **2x** until the load passes **8 per CPU**, then grows with the excess. A 1-minute load average counts I/O waits and short spikes, and loaded machines were measured at about 2x slower, not load/cpus slower. A machine with no load sample, or only one older than **10 minutes**, has **no fresh sample**: it gets no load adjustment (slowdown 1) and is ranked on its measured run times and drop record alone.
4. **Setup.** `setup_s` is added once (0 for the local machine).
5. **Drops.** Over the machine's last **10** runs of this job key within **7 days**, the share that ended with exit code **124** (timeout) or **255** (ssh lost the connection) is the drop rate. The machine is charged `drop rate x (its run seconds + the best other machine's total)`, which is the expected cost of a rerun. A failing test suite (rc 1) is not a drop. Old drops leave the window, and so do drops followed by 10 clean runs, so a flaky machine that is left unpicked climbs back on its own.
6. **Winner.** Lowest total. Machines within **max(30 s, 10 % of the best)** of it (the **tie band**) are treated as a tie, because a few seconds of prediction are noise. In a tie the local machine wins (no transfer), then the `prefer` order. `by` says which rule decided: `score`, `tie`, `only`, `no-history`, or `on` (`run --on`).

**Shards** use the same predictions. Each machine's speed is the reference machine's unloaded time divided by that machine's predicted time for the whole job (load and drops included). The reference is the local machine, which is also where `durations.json` is assumed to have been measured. Tests go largest first, each into the machine that would finish it soonest (setup + work / speed). The plan's **makespan** is when its last shard is predicted to finish. A machine whose setup cost makes the plan slower than leaving it out is dropped, as are the slowest extra machines past `--max-shards`. A test with no known duration costs the median known duration, or 1 s when no durations file is given. The `{test id: seconds}` format is the same as pytest-split's `.test_durations`.

All the constants are at the top of `src/etaroute/engine.py`, each with the reason behind it.

## Using it from CI

Run one self-hosted runner (or any scheduler) on a machine that can `ssh` to the others. Keep the fleet directory outside the CI workspace, so the history persists between builds. A wrapper script:

```sh
#!/bin/sh
# ci/fleet-run.sh <job-key> <needs> <command...>: run the command at this commit on the best machine
set -eu
job=$1; needs=$2; shift 2
rev=$(git rev-parse HEAD)
exec etaroute run --fleet "$HOME/fleet/fleet.json" --job "$job" --needs "$needs" --timeout 3600 -- \
  sh -c "cd ~/src/app && git fetch -q origin && git checkout -q --detach $rev && $*"
```

```yaml
# .github/workflows/test.yml
jobs:
  test:
    runs-on: [self-hosted, dispatcher]
    steps:
      - uses: actions/checkout@v4
      - run: ci/fleet-run.sh unit-tests posix "make test"
```

`etaroute run` exits with the command's exit code, so the CI step fails when the job fails. For shards, plan once and start one run per machine with `--on`:

```sh
etaroute shards --job unit-tests --needs posix --tests-file tests.txt --durations .test_durations > plan.json
pids=""
for m in $(python3 -c 'import json; print(" ".join(json.load(open("plan.json"))["shards"]))'); do
  tests=$(python3 -c "import json; print(' '.join(json.load(open('plan.json'))['shards']['$m']['tests']))")
  etaroute run --job unit-tests-shard --on "$m" -- pytest -q $tests & pids="$pids $!"
done
rc=0; for p in $pids; do wait "$p" || rc=1; done; exit "$rc"
```

To call it from Python instead, see step 6 of the first task. `etaroute.plan_shards(fleet, history, job, tests, durations, now=...)` returns the same shard plan as `etaroute shards`.

## Limits

- It places one job at a time and has no queue. It does not know about jobs already running elsewhere except through the load samples, so two jobs placed at the same moment can pick the same machine.
- It does not copy code or artifacts. The command you give is what runs (see the wrapper above). `setup_s` is a configured figure, not a measured one.
- Remote commands are joined with POSIX shell quoting. On a Windows machine, make OpenSSH's default shell a POSIX shell (Git Bash, WSL), or keep the commands simple.
- Run times are per job key and per machine. A job whose size varies a lot under one key will be predicted from its recent average.
- `history.jsonl` grows without limit, and every run is a single appended line. Trim old lines whenever you like; only the recent runs matter.
- Load samples and status readings come from you. Without load samples, machines are ranked on measured run times alone. A machine with an `exclude_when` rule but no readable status is left out.

## License

MIT. See [LICENSE](LICENSE).
