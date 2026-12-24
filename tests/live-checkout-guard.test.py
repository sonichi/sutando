#!/usr/bin/env python3
"""hooks/shell-trap-guard.py `live_checkout_git`: an agent's `git merge`, `commit`, `rebase`, `checkout`, `switch`
and `reset --hard` are refused when the repository they act on is the running service's own checkout (the
configured --repo) on its main branch; a worktree, another branch, reads and `pull --ff-only` are not.

The directory a call runs in follows the command's own `cd`s, `git -C`, `--git-dir` and `--work-tree`, and a
`cd` that fails before the call counts as the call running where it started when `;` follows and as no call
when `&&` does. The fixtures are real repositories in a temporary directory.

Run:  python3 tests/live-checkout-guard.test.py
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOOK = REPO / "hooks" / "shell-trap-guard.py"
_spec = importlib.util.spec_from_file_location("shell_trap_guard_live", HOOK)
stg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(stg)

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=GIT_ENV)


class Live(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(os.path.realpath(td.name))
        self.live = self.root / "live"
        self.live.mkdir()
        git("init", "-q", "-b", "main", cwd=self.live)
        (self.live / "a.txt").write_text("a\n")
        git("add", "a.txt", cwd=self.live)
        git("commit", "-q", "-m", "one", cwd=self.live)
        self.tree = self.root / "tree"
        git("worktree", "add", "-q", "-b", "work", str(self.tree), cwd=self.live)
        (self.live / "sub").mkdir()
        self.other = self.root / "other"
        self.other.mkdir()
        self.argv = ["--repo", str(self.live)]

    def hits(self, cmd, cwd=None, argv=None):
        return [r for r, _, _ in stg.analyze(cmd, {"live_checkout_git"}, self.argv if argv is None else argv,
                                              cwd=str(cwd or self.live))]

    def refused(self, cmd, cwd=None):
        self.assertEqual(self.hits(cmd, cwd), ["live_checkout_git"], cmd)

    def allowed(self, cmd, cwd=None):
        self.assertEqual(self.hits(cmd, cwd), [], cmd)

    def test_the_changing_commands_are_refused_in_the_live_checkout_on_main(self):
        for cmd in ("git merge origin/main", "git commit -m x", "git commit --amend", "git rebase main", "git reset --hard HEAD~1",
                    "git checkout -b x", "git checkout -- a.txt", "git switch -c x", "GIT_X=1 git merge x",
                    "git -c user.name=a commit -m x", "command git merge x", "git --no-pager merge x"):
            with self.subTest(cmd=cmd):
                self.refused(cmd)

    def test_reads_pull_ff_only_and_other_resets_are_allowed(self):
        for cmd in ("git status", "git log -3", "git diff", "git fetch origin", "git pull --ff-only", "git reset --soft HEAD~1",
                    "git reset HEAD a.txt", "git worktree add /x/y -b b origin/main", "git branch", "git rev-parse HEAD"):
            with self.subTest(cmd=cmd):
                self.allowed(cmd)

    def test_the_message_says_to_use_a_worktree(self):
        [(_, _, msg)] = stg.analyze("git merge x", {"live_checkout_git"}, self.argv, cwd=str(self.live))
        self.assertIn("worktree add", msg)
        self.assertIn("git pull --ff-only", msg)
        self.assertIn("running service's own checkout", msg)

    def test_a_worktree_another_branch_and_another_repository_are_allowed(self):
        self.allowed("git merge x", cwd=self.tree)
        self.allowed(f"git -C {self.tree} merge x")
        self.allowed(f"git -C {self.tree} commit -m x")
        self.allowed("git merge x", cwd=self.other)
        self.refused(f"git -C {self.live} merge x", cwd=self.other)
        self.refused(f"git -C {self.live}/sub merge x", cwd=self.other)
        self.refused("git -C sub merge x")
        self.allowed(f"git --work-tree={self.tree} --git-dir={self.tree}/.git merge x")
        self.refused(f"git --git-dir={self.live}/.git --work-tree={self.live} merge x", cwd=self.other)
        git("checkout", "-q", "-b", "feature", cwd=self.live)
        self.allowed("git merge x")  # the live checkout, but not on main: the rule is about main

    def test_the_commands_own_cd_decides_where_the_call_runs(self):
        self.allowed(f"cd {self.tree} && git merge x")
        self.refused(f"cd {self.live} && git merge x", cwd=self.other)
        self.refused(f"cd {self.other} && cd {self.live} && git commit -m x")
        self.allowed(f"cd {self.live} && cd {self.tree} && git merge x")
        self.allowed(f"(cd {self.tree}; git merge x)")
        self.refused(f"(cd {self.tree}); git merge x")
        self.allowed(f"cd {self.tree}; git merge x")

    def test_a_cd_that_fails_before_the_call(self):
        missing = self.root / "missing"
        # && : the call does not run at all
        self.allowed(f"cd {missing} && git merge x")
        # ; and || : it runs where the cd started, here the live checkout
        self.refused(f"cd {missing}; git merge x")
        self.refused(f"cd {missing} || git merge x")
        self.refused(f"cd {missing}\ngit merge x")
        # the incident's shape: a worktree that was never made, then a bare call after a `;`
        self.refused(f"git worktree add {missing} -b b origin/main && cd {missing} && git status; git merge x")
        # the legitimate shape: the worktree is made in the same command, the call follows `&&`
        self.allowed(f"git worktree add {missing} -b b origin/main && cd {missing} && git merge x")
        # a target that cannot be read counts as missing
        self.allowed("cd $W && git merge x")
        self.refused("cd $W; git merge x")
        self.refused("cd - ; git merge x")

    def test_a_cd_that_is_itself_conditional_may_be_skipped_so_the_place_before_it_counts(self):
        p = self.tree  # an existing directory: `git worktree add` on it fails, and `cd` after && is then skipped
        self.refused(f"git worktree add {p} -b b origin/main && cd {p}; git merge x")
        self.refused(f"true || cd {p}; git merge x")
        self.refused(f"test -d {p} && cd {p}; git merge x")
        self.refused(f"if test -d {p}; then cd {p}; fi; git merge x")
        self.refused(f"cd {self.root / 'missing'} && cd {p}; git merge x", cwd=self.live)
        self.allowed(f"cd {self.other} && cd {p}; git merge x", cwd=self.live)  # the first cd works: never in live
        self.allowed(f"cd {p}; git merge x")  # a cd that always runs and works
        self.allowed(f"cd {p} && git merge x")
        self.allowed(f"true && cd {p} && git merge x")  # skipped together with the call
        self.allowed(f"git worktree add {p} -b b origin/main && cd {p} && git merge x")

    def test_pull_is_allowed_only_when_it_can_only_fast_forward(self):
        for cmd in ("git pull", "git pull origin main", "git pull --rebase", "git pull --no-ff", "git pull --ff", "git pull --squash",
                    "git pull --rebase --ff-only", "git -c pull.rebase=true pull"):
            with self.subTest(cmd=cmd):
                self.refused(cmd)
        for cmd in ("git pull --ff-only", "git pull --ff-only origin main", "git -C . pull --ff-only", "git -c pull.ff=only pull"):
            with self.subTest(cmd=cmd):
                self.allowed(cmd)
        git("config", "pull.ff", "only", cwd=self.live)  # the repository's own setting makes a plain pull fast-forward only
        self.allowed("git pull")
        self.allowed("git pull origin main")
        self.refused("git pull --rebase")
        self.refused("git pull --no-ff")
        self.allowed("git pull", cwd=self.tree)

    def test_cherry_pick_revert_and_am_are_refused_and_restore_and_clean_are_not(self):
        for cmd in ("git cherry-pick abc", "git revert HEAD", "git am x.patch"):
            with self.subTest(cmd=cmd):
                self.refused(cmd)
        for cmd in ("git restore a.txt", "git clean -n", "git stash list"):  # left out on purpose
            with self.subTest(cmd=cmd):
                self.allowed(cmd)

    def test_nothing_is_decided_without_a_configured_repo_or_with_a_repo_that_is_not_one(self):
        self.assertEqual(self.hits("git merge x", argv=[]), [])
        self.assertEqual(self.hits("git merge x", argv=["--repo", str(self.other)]), [])
        self.assertEqual(self.hits("git merge x", argv=["--repo", str(self.root / "none")]), [])

    def test_the_hook_exits_2_with_the_message_and_stays_silent_for_a_worktree(self):
        for cmd, cwd, code in (("git merge x", self.live, 2), ("git merge x", self.tree, 0),
                               (f"cd {self.root / 'missing'}; git commit -m x", self.live, 2)):
            with self.subTest(cmd=cmd):
                done = subprocess.run([sys.executable, str(HOOK), *self.argv], capture_output=True, text=True,
                                      input=json.dumps({"tool_name": "Bash", "cwd": str(cwd), "tool_input": {"command": cmd}}),
                                      env={**os.environ, "SHELL_TRAP_GUARD_LOG": str(self.root / "hits.jsonl"),
                                           "SHELL_TRAP_GUARD_RULES": "live_checkout_git"})
                self.assertEqual(done.returncode, code, done.stderr)
                if code:
                    self.assertIn("live checkout".replace("live checkout", "running service's own checkout"), done.stderr)

    def test_a_git_that_cannot_run_or_a_broken_module_is_never_a_refusal(self):
        from unittest import mock
        with mock.patch("subprocess.run", side_effect=OSError("no git")):
            self.allowed("git merge x")
        with mock.patch.object(stg, "_live_checkout", None):
            self.allowed("git merge x")

    def test_separate_argument_forms_a_bare_git_and_assignment_only_words(self):
        self.allowed(f"git --git-dir {self.tree}/.git --work-tree {self.tree} merge x")
        self.refused(f"git --git-dir {self.live}/.git --work-tree {self.live} merge x", cwd=self.other)
        self.refused(f"git --git-dir {self.live}/.git merge x", cwd=self.other)
        self.allowed("git")
        self.allowed("git --no-pager")
        self.allowed("X=1; git status")
        self.refused("X=1\ngit merge x")

    def test_an_error_while_looking_is_never_a_refusal(self):
        """Intended: the guard fails open. A command it cannot analyse passes; it never blocks on a guess."""
        from unittest import mock
        sys.path.insert(0, str(REPO / "hooks"))
        import _live_checkout as live
        with mock.patch.object(live, "git_calls", side_effect=RuntimeError("boom")):
            self.allowed("git merge x")

    def test_a_guard_whose_live_module_is_missing_still_runs_and_allows(self):
        """Intended: without the module the rule is off and every other rule keeps working."""
        import shutil
        d = self.root / "hook"
        d.mkdir()
        for name in ("shell-trap-guard.py", "_shell_scan.py"):
            shutil.copy(REPO / "hooks" / name, d / name)
        done = subprocess.run([sys.executable, str(d / "shell-trap-guard.py"), *self.argv], capture_output=True, text=True,
                              input=json.dumps({"tool_name": "Bash", "cwd": str(self.live), "tool_input": {"command": "git merge x"}}),
                              env={**os.environ, "SHELL_TRAP_GUARD_LOG": str(self.root / "hits.jsonl"),
                                   "SHELL_TRAP_GUARD_RULES": "live_checkout_git"})
        self.assertEqual((done.returncode, done.stderr), (0, ""))

    def test_the_host_rule_set_has_the_rule_only_with_a_configured_repo(self):
        self.assertIn("live_checkout_git", stg.host_rules(self.argv, need_timeout=False))
        self.assertNotIn("live_checkout_git", stg.host_rules([], need_timeout=False))


if __name__ == "__main__":
    unittest.main()
