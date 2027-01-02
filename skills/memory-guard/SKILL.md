---
name: memory-guard
description: Check the container's memory limit and headroom, and run a heavy local command (a test suite, a build, a bundle) so that it is stopped before the container hits its limit. Use before running tests, builds or several parallel jobs on a cloud Sutando or any host with a container memory limit; on a Mac it reports no limit and runs the command unchanged.
---

# Memory guard

On a cloud Sutando the whole container shares one memory limit (3 GiB today). When the
container goes over it, the kernel stops everything at once: this session, its subagents,
its crons and the task watcher. A test run that alone needs about 3 GB is enough.

Before heavy work, check the headroom:

```bash
python3 skills/memory-guard/scripts/memory_guard.py status
```

Run the heavy command through the guard:

```bash
python3 skills/memory-guard/scripts/memory_guard.py run -- npm test
```

The guard stops the command's whole process group when the container's memory reaches
85% of the limit (`--max-fraction`, or `MEMORY_GUARD_MAX_FRACTION`), prints one
`memory-guard: stopped ...` line and exits 3. Otherwise it returns the command's own exit
status. With no limit it only runs the command.

When the guard stops a run: run fewer workers or one suite at a time, or leave that suite
to CI, and say which you did in the reply. Do not raise the fraction to get it through.
Several guarded runs at once share one limit, so start heavy runs one at a time.

Details: [`docs/memory-guard.md`](../../docs/memory-guard.md).
