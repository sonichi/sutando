# Memory guard

The optional `memory-guard` skill keeps one heavy command from taking a container's whole
memory limit, and with it the agent.

## Why

A cloud Sutando runs in one container with a cgroup v2 memory limit (3 GiB today). On
Kubernetes 1.28 and later with cgroup v2, the kubelet sets `memory.oom.group` to 1 for each
container, so when the container goes over its limit the kernel stops every process in it,
not only the largest one. The container restarts, and the core session, its subagents,
session crons, the task watcher and anything under `/home/node` or `/tmp` go with it. A
web client's component test suite that peaks near 3 GB is enough (issue #7004).

The guard is the agent's side of the fix: it lets the agent see the limit before heavy work,
and it stops the heavy command first. It does not change the limit, which is the platform's
setting.

## Commands

```bash
python3 skills/memory-guard/scripts/memory_guard.py status          # one line
python3 skills/memory-guard/scripts/memory_guard.py status --json   # for scripts
python3 skills/memory-guard/scripts/memory_guard.py run -- <command> [args...]
```

`status` reads `/sys/fs/cgroup` and prints the limit (`memory.max`), the working set and the
headroom, and says when going over the limit restarts the whole container
(`memory.oom.group` is 1). The JSON form adds `memory.peak` and the `oom_kill` count from
`memory.events`; both start again from zero when the container restarts, so they cannot show
an earlier restart's cause.

`run` starts the command in its own process group and checks the container's working set
every 0.25 s. The working set is `memory.current` minus `inactive_file` and `active_file` from
`memory.stat`: the kernel reclaims both before it kills for the container's limit, so file cache
does not count. (The kubelet subtracts only `inactive_file`, for evicting pods when the node is
short of memory.) When it
reaches the threshold, the guard sends the group SIGTERM, then SIGKILL to anything in the
group still alive after 5 s (a worker that outlives its launcher included), prints one line
on stderr and exits 3. The line names only the program and how many arguments it had, never
the arguments, which can carry a token or a signed URL:

```
memory-guard: stopped npm (1 argument): container memory 2611 MiB reached 85% of the 3072 MiB limit. ...
```

Otherwise `run` returns the command's own exit status, or 128 plus the signal number when a
signal killed it, as a shell reports it. SIGTERM, SIGINT or SIGHUP sent to the guard is passed
to the group the same way (SIGKILL after 5 s) and the guard exits 128 plus the signal number,
with or without a limit, so a cancelled run leaves no orphans. A signal the caller already
ignores (`nohup`, a script's background job) stays ignored, by the guard and the command.
Under a limit, workers that
outlive the command's own process stay guarded: `run` returns only once the whole group has
exited. If `memory.current` or `memory.stat` cannot be read during a run, the guard says so once on
stderr and
keeps running the command unguarded until it can. A command that cannot start exits 127 (not
found) or 126 (not executable), with one stderr line.

## Threshold

`MEMORY_GUARD_MAX_FRACTION` (default `0.85`, bounded to 0.1–0.98), read CLI `--max-fraction` >
env > the host's `.env` > `skills/memory-guard/manifest.json`. A bad `--max-fraction` is refused;
a bad stored value gets one warning line and the default. At 85% of 3 GiB the guard
stops at about 2.6 GiB and leaves about 460 MiB for the core session. The threshold is
for the whole container, not the command alone, so the session's own use counts toward it.

## Where there is no limit

The guard reads cgroup v2 only. On a Mac, under cgroup v1, in a cgroup namespace that hides
the container's own cgroup, or where `memory.max` is `max`, `status` says it found no cgroup v2
memory limit and `run` only runs the command and returns its status. Wrapping a command is
safe on every host, but it guards nothing there.

## Limits of the guard

- It checks every 0.25 s. A process that allocates more than the remaining headroom in less
  than that can still reach the limit.
- Several guarded runs at once share one limit, and each one stops only its own command.
  Start heavy runs one at a time.
- A process that leaves the command's process group (for example with `setsid`) is outside
  the guard and is not stopped.
- Between SIGTERM and SIGKILL (5 s) a process that ignores SIGTERM can keep allocating.
- Exit 3 is also what a command's own `exit 3` returns; the `memory-guard: stopped` line on
  stderr is what tells them apart.
- It cannot read why an earlier container restarted. The platform's record of the last
  termination (for example `OOMKilled`) is outside the container.
