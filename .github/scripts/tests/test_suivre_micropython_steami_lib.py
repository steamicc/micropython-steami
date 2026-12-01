"""Tests of the bot that follows micropython-steami-lib releases.

gh and git are replaced by a fake world (FakeWorld) that answers each command
the bot runs and records what it changes. Only the commit message check uses
the real tools/verifygitlog.py of this repository.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
REPO_ROOT = SCRIPTS.parents[1]
sys.path.insert(0, str(SCRIPTS))

import suivre_micropython_steami_lib as bot  # noqa: E402

FORK = "steamicc/micropython-steami"
LIB = "steamicc/micropython-steami-lib"
DEFAULT = "stm32-steami-rev1d-final"
ROBOT_EMAIL = "robot@example.org"
HUMAN_EMAIL = "human@example.org"
TOKEN = "token-value-never-in-argv"
LIB_TOKEN = "lib-issues-token-never-in-argv"
GITHUB_EMAIL = "noreply@github.com"
BRANCH = "suivre/micropython-steami-lib-v0-48-0"
TAG = "v0.48.0"
TAG_OBJECT = "a" * 40
TAG_COMMIT = "b" * 40
PINNED = "c" * 40
OLD_HEAD = "d" * 40
NEW_PR = 42
ISSUE_TITLE = "Fork firmware does not build with v0.48.0"

ENV = {
    "ROBOT_GIT_NAME": "STeaMi robot",
    "ROBOT_GIT_EMAIL": ROBOT_EMAIL,
    "GH_TOKEN": TOKEN,
    "LIB_ISSUES_TOKEN": LIB_TOKEN,
    "RUN_URL": "https://github.com/steamicc/micropython-steami/actions/runs/1",
}


class Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def api_path(args):
    """First argument of `gh api` that is neither an option nor its value."""
    skip = False
    for arg in args:
        if skip:
            skip = False
        elif arg in ("--jq", "-X", "--method", "-H"):
            skip = True
        elif not arg.startswith("-"):
            return arg
    raise AssertionError("no path in gh api {}".format(args))


def option(args, name):
    return args[args.index(name) + 1]


def committer(commit):
    """(author email, committer name, committer email) of a fake commit.

    A commit is given as (author email, committer email), the committer name
    being "GitHub" for the e-mail of GitHub, or with the committer name.
    """
    if len(commit) == 3:
        return commit
    author, email = commit
    return author, "GitHub" if email == GITHUB_EMAIL else "Someone", email


def robot_pr(number, branch=BRANCH, state="OPEN", author="app/semantic-release-updater"):
    return {
        "number": number,
        "state": state,
        "author": {"login": author},
        "isCrossRepository": False,
        "headRefName": branch,
        "headRefOid": OLD_HEAD,
        "files": [{"path": "lib/micropython-steami-lib"}],
    }


class FakeWorld:
    """State of GitHub and of the checkout, as seen through gh and git."""

    def __init__(self):
        self.tag = TAG
        self.annotated = True
        self.pinned = PINNED
        self.compare_status = "ahead"
        self.open_prs = []  # gh pr list --base <default> --state open
        self.branch_prs = []  # gh pr list --head <branch> --state all
        self.remote_branches = {}  # branch -> head SHA
        # head SHA -> [(sha, author email, [committer name,] committer email)]
        self.branch_commits = {}
        self.behind = {}  # head SHA -> commits of the default branch it lacks
        # PR number -> [(author email, [committer name,] committer email)]
        self.pr_commits = {}
        self.guard_rc = 0
        self.verify_rc = 0
        self.pr_head = {}  # PR number -> head SHA after the guard
        self.auto_merge = {}  # PR number -> auto-merge enabled
        self.disable_auto_rc = 0
        self.compare_rc = 0
        self.push_rc = 0
        self.create_rc = 0
        self.check_runs = {}  # SHA -> [(id, name, status, conclusion)]
        self.pr_comments = {}  # PR number -> [body]
        self.lib_issues = []  # [(number, title)] of open issues
        # Recorded effects.
        self.calls = []
        self.envs = []  # environment given to each call (None: inherited)
        self.commits = []
        self.pushes = []
        self.created_prs = []
        self.closed_prs = []
        self.disabled_auto_merge = []  # PR numbers
        self.deleted_branches = []
        self.created_issues = []
        self.issue_comments = []
        self.update_index = []
        self.checkouts = []

    # Runner interface used by the bot.
    def run(self, args, input=None, env=None, capture=True):
        args = list(args)
        self.calls.append(args)
        self.envs.append(env)
        if args[:2] == ["gh", "api"]:
            return self.gh_api(args[2:])
        if args[:2] == ["gh", "pr"]:
            return self.gh_pr(args[2], args[3:])
        if args[:2] == ["gh", "issue"]:
            return self.gh_issue(args[2], args[3:])
        if args[0] == "git":
            rest = args[1:]
            while rest and rest[0] == "-c":
                rest = rest[2:]
            return self.git(rest[0], rest[1:], args, input)
        if args[:2] == ["bash", bot.GUARD]:
            return Result(self.guard_rc)
        if len(args) > 1 and args[1] == "tools/verifygitlog.py":
            return Result(self.verify_rc, "ok\n" if self.verify_rc == 0 else "error\n")
        raise AssertionError("unexpected command: {}".format(args))

    def gh_api(self, args):
        path = api_path(args)
        if path == "repos/{}/releases/latest".format(LIB):
            return Result(0, json.dumps({"tag_name": self.tag}))
        if path.startswith("repos/{}/compare/".format(LIB)):
            assert option(args, "--jq") == ".status"
            if self.compare_rc:
                return Result(self.compare_rc, "", "gh: Not Found (HTTP 404)")
            return Result(0, self.compare_status + "\n")
        if path.startswith("repos/{}/pulls/".format(FORK)) and path.endswith("/commits"):
            number = int(path.split("/")[4])
            commits = [committer(c) for c in self.pr_commits.get(number, [])]
            lines = ["\t".join(c) for c in commits]
            return Result(0, "".join(line + "\n" for line in lines))
        if path.startswith("repos/{}/git/refs/heads/".format(FORK)):
            assert option(args, "-X") == "DELETE"
            self.deleted_branches.append(path[len("repos/{}/git/refs/heads/".format(FORK)) :])
            return Result(0)
        if path.startswith("repos/{}/issues/".format(FORK)) and path.endswith("/comments"):
            number = int(path.split("/")[4])
            return Result(0, "".join(b + "\n" for b in self.pr_comments.get(number, [])))
        if path.startswith("repos/{}/commits/".format(FORK)) and "/check-runs" in path:
            sha = path.split("/")[4]
            runs = self.check_runs.get(sha, [])
            return Result(0, "".join("{}\t{}\t{}\t{}\n".format(*run) for run in runs))
        if path.startswith("repos/{}/issues?".format(LIB)):
            return Result(0, "".join("{}\t{}\n".format(n, t) for n, t in self.lib_issues))
        raise AssertionError("unexpected gh api: {}".format(args))

    def gh_pr(self, verb, args):
        assert option(args, "-R") == FORK
        if verb == "list":
            if "--head" in args:
                assert option(args, "--state") == "all"
                return Result(0, json.dumps(self.branch_prs))
            assert option(args, "--base") == DEFAULT
            assert option(args, "--state") == "open"
            return Result(0, json.dumps(self.open_prs))
        if verb == "create":
            if self.create_rc:
                return Result(self.create_rc, "", "GraphQL: something went wrong")
            self.created_prs.append(
                {
                    "base": option(args, "--base"),
                    "head": option(args, "--head"),
                    "title": option(args, "--title"),
                    "body": option(args, "--body"),
                }
            )
            return Result(0, "https://github.com/{}/pull/{}\n".format(FORK, NEW_PR))
        if verb == "comment":
            self.pr_comments.setdefault(int(args[0]), []).append(option(args, "--body"))
            return Result(0)
        if verb == "close":
            self.closed_prs.append((int(args[0]), option(args, "--comment")))
            return Result(0)
        if verb == "merge":
            # Only `gh pr merge <N> --disable-auto`: the bot never merges.
            assert args[1:] == ["-R", FORK, "--disable-auto"]
            if self.disable_auto_rc:
                return Result(self.disable_auto_rc, "", "GraphQL: Resource not accessible")
            number = int(args[0])
            self.disabled_auto_merge.append(number)
            self.auto_merge[number] = False
            return Result(0)
        if verb == "view":
            number = int(args[0])
            head = self.pr_head.get(number, OLD_HEAD)
            auto = {"mergeMethod": "SQUASH"} if self.auto_merge.get(number) else None
            assert "autoMergeRequest" in option(args, "--json")
            return Result(
                0, json.dumps({"state": "OPEN", "headRefOid": head, "autoMergeRequest": auto})
            )
        raise AssertionError("unexpected gh pr {} {}".format(verb, args))

    def gh_issue(self, verb, args):
        assert option(args, "-R") == LIB
        if verb == "create":
            self.created_issues.append((option(args, "--title"), option(args, "--body")))
            return Result(0, "https://github.com/{}/issues/600\n".format(LIB))
        if verb == "comment":
            self.issue_comments.append((int(args[0]), option(args, "--body")))
            return Result(0)
        raise AssertionError("unexpected gh issue {} {}".format(verb, args))

    def git(self, verb, args, full, input):
        if verb == "ls-remote":
            if args[0] == "https://github.com/{}".format(LIB):
                assert args[1:] == ["refs/tags/" + self.tag, "refs/tags/" + self.tag + "^{}"]
                if self.annotated:
                    out = "{}\trefs/tags/{}\n{}\trefs/tags/{}^{{}}\n".format(
                        TAG_OBJECT, self.tag, TAG_COMMIT, self.tag
                    )
                else:
                    out = "{}\trefs/tags/{}\n".format(TAG_COMMIT, self.tag)
                return Result(0, out)
            assert args[0] == "origin"
            branch = args[1][len("refs/heads/") :]
            head = self.remote_branches.get(branch)
            return Result(0, "{}\trefs/heads/{}\n".format(head, branch) if head else "")
        if verb == "ls-tree":
            assert args == ["origin/" + DEFAULT, "lib/micropython-steami-lib"]
            return Result(0, "160000 commit {}\tlib/micropython-steami-lib\n".format(self.pinned))
        if verb == "fetch":
            return Result(0)
        if verb == "log":
            head = args[-1].split("..")[1]
            commits = [(c[0],) + committer(c[1:]) for c in self.branch_commits.get(head, [])]
            lines = ["\t".join(c) for c in commits]
            return Result(0, "".join(line + "\n" for line in lines))
        if verb == "rev-list":
            head = args[-1].split("..")[0]
            return Result(0, "{}\n".format(self.behind.get(head, 0)))
        if verb == "checkout":
            self.checkouts.append(args)
            return Result(0)
        if verb == "update-index":
            self.update_index.append(args)
            return Result(0)
        if verb == "commit":
            self.commits.append({"args": full, "message": input})
            return Result(0)
        if verb == "push":
            if self.push_rc:
                return Result(self.push_rc, "", "! [rejected] (stale info)")
            self.pushes.append(full)
            return Result(0)
        raise AssertionError("unexpected git {} {}".format(verb, args))


@pytest.fixture
def world():
    return FakeWorld()


def run_bot(world, **env):
    environment = dict(ENV)
    environment.update(env)
    environment = {k: v for k, v in environment.items() if v is not None}
    return bot.main(runner=world, env=environment)


def writes(world):
    return (
        world.commits
        + world.pushes
        + world.created_prs
        + world.closed_prs
        + world.disabled_auto_merge
        + world.created_issues
        + world.issue_comments
    )


def guard_calls(world):
    return [c for c in world.calls if c[:2] == ["bash", bot.GUARD]]


# Comparison of the pinned commit with the latest release.


@pytest.mark.parametrize("status", ["identical", "behind"])
def test_nothing_to_do_when_pinned_is_not_behind(world, capsys, status):
    world.compare_status = status
    assert run_bot(world) == 0
    out = capsys.readouterr().out
    assert "::notice::" in out
    assert writes(world) == []
    assert guard_calls(world) == []


def test_diverged_warns_and_stops(world, capsys):
    world.compare_status = "diverged"
    assert run_bot(world) == 0
    assert "::warning::" in capsys.readouterr().out
    assert writes(world) == []
    assert guard_calls(world) == []


def test_unreadable_comparison_is_an_error(world, capsys):
    # A pinned commit unknown to the library: the compare API answers 404.
    world.compare_rc = 1
    assert run_bot(world) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "404" in out
    assert writes(world) == [] and world.pr_comments == {}
    assert guard_calls(world) == []


def test_unexpected_comparison_status_is_an_error(world, capsys):
    world.compare_status = "something-new"
    assert run_bot(world) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "something-new" in out
    assert writes(world) == [] and world.pr_comments == {}
    assert guard_calls(world) == []


def test_ahead_without_pr_creates_branch_commit_pr_and_runs_guard(world, capsys):
    assert run_bot(world) == 0
    # Branch from the default branch, gitlink moved without cloning the submodule.
    assert world.checkouts and world.checkouts[0][-2:] == [BRANCH, "origin/" + DEFAULT]
    assert world.update_index == [
        ["--cacheinfo", "160000,{},lib/micropython-steami-lib".format(TAG_COMMIT)]
    ]
    # Commit signed off with the bot identity, checked before the push.
    commit = world.commits[0]["args"]
    assert "user.name=STeaMi robot" in commit and "user.email=" + ROBOT_EMAIL in commit
    assert "-s" in commit
    calls = [" ".join(c) for c in world.calls]
    verify = next(i for i, c in enumerate(calls) if "tools/verifygitlog.py -v HEAD^..HEAD" in c)
    push = next(i for i, c in enumerate(calls) if c.startswith("git") and " push " in c)
    assert verify < push
    assert not any(a.startswith("--force-with-lease") for a in world.pushes[0])
    assert world.pushes[0][-1] == "HEAD:refs/heads/" + BRANCH
    # Pull request: title = commit subject.
    assert world.created_prs == [
        {
            "base": DEFAULT,
            "head": BRANCH,
            "title": "lib/micropython-steami-lib: Update submodule to v0.48.0.",
            "body": world.created_prs[0]["body"],
        }
    ]
    body = world.created_prs[0]["body"]
    assert "garder-ouverte" in body and "draft" in body and "build_steami32" in body
    assert guard_calls(world) == [
        [
            "bash",
            bot.GUARD,
            FORK,
            str(NEW_PR),
            "semantic-release-updater",
            "code-formatting",
            "codespell",
            "ruff",
            "commit-formatting",
            "build_steami32",
        ]
    ]
    assert "::error::" not in capsys.readouterr().out


def test_pr_body_says_to_disable_auto_merge_before_working_on_the_branch(world):
    assert run_bot(world) == 0
    body = " ".join(world.created_prs[0]["body"].split())
    assert (
        "To work on this branch, first disable auto-merge (or convert the pull request "
        "to draft); the bot only disables it on its next run." in body
    )
    # The bot does not disable auto-merge when the commit is pushed, only on
    # its next run: the body must not promise more.
    assert "stops the bot: it disables auto-merge" not in body
    assert "auto-merge stays enabled until the next run of the bot" in body


# The required checks given to the guard are the names of real jobs.

WORKFLOWS = REPO_ROOT / ".github" / "workflows"
JOB_KEY_RE = re.compile(r"^  ([A-Za-z0-9_-]+):\s*(#.*)?$")
JOB_NAME_RE = re.compile(r"^    name:\s*(.+?)\s*$")
JOB_MATRIX_RE = re.compile(r"^      matrix:")


def workflow_jobs():
    """(file, check name, has a matrix) of each job of .github/workflows.

    The check name of a job is its `name:`, else its key. Parsed with the
    standard library (the workflows indent by two spaces, a job key sits at
    two spaces under the top-level `jobs:`).
    """
    jobs = []
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        in_jobs = False
        current = None
        for line in path.read_text(encoding="utf-8").splitlines():
            if line[:1] not in ("", " ", "#"):
                in_jobs = line.rstrip() == "jobs:"
                current = None
                continue
            if not in_jobs:
                continue
            key = JOB_KEY_RE.match(line)
            if key:
                current = {"file": path.name, "key": key.group(1), "name": None, "matrix": False}
                jobs.append(current)
            elif current is not None:
                name = JOB_NAME_RE.match(line)
                if name and current["name"] is None:
                    current["name"] = name.group(1).strip("'\"")
                elif JOB_MATRIX_RE.match(line):
                    current["matrix"] = True
    return [(j["file"], j["name"] or j["key"], j["matrix"]) for j in jobs]


def test_workflow_jobs_parser_reads_keys_and_names():
    jobs = workflow_jobs()
    assert ("suivre-micropython-steami-lib.yml", "new micropython-steami-lib release?", False) in (
        jobs
    )
    assert ("steami.yml", "build_steami32", False) in jobs
    assert ("ports_stm32.yml", "build_stm32", True) in jobs


def test_required_checks_given_to_the_guard_are_unique_job_names(world):
    assert run_bot(world) == 0
    call = guard_calls(world)[0]
    assert call[:5] == ["bash", bot.GUARD, FORK, str(NEW_PR), "semantic-release-updater"]
    checks = call[5:]
    assert tuple(checks) == bot.REQUIRED_CHECKS
    jobs = workflow_jobs()
    for check in checks:
        matching = [(f, m) for f, name, m in jobs if name == check]
        # A required context must be produced by exactly one job, without a
        # matrix (a matrix job reports "key (values)", not its key).
        assert len(matching) == 1, (check, matching)
        assert matching[0][1] is False, check


def test_annotated_tag_uses_the_peeled_commit(world):
    world.annotated = True
    assert run_bot(world) == 0
    compare = next(c for c in world.calls if "compare" in " ".join(c))
    assert api_path(compare[2:]).endswith("/compare/{}...{}".format(PINNED, TAG_COMMIT))
    assert TAG_COMMIT in world.update_index[0][1]
    assert TAG_OBJECT not in " ".join(" ".join(c) for c in world.calls[3:])


def test_lightweight_tag_uses_the_tag_commit(world):
    world.annotated = False
    assert run_bot(world) == 0
    assert TAG_COMMIT in world.update_index[0][1]


@pytest.mark.parametrize("tag", ["0.48.0", "v0.48", "v0.48.0-rc1", "latest"])
def test_invalid_tag_is_an_error(world, capsys, tag):
    world.tag = tag
    assert run_bot(world) == 1
    assert "::error::" in capsys.readouterr().out
    assert not any("compare" in " ".join(c) for c in world.calls)
    assert writes(world) == []


# Pull requests already there.


def test_human_pr_touching_the_submodule_stops(world, capsys):
    human = robot_pr(7, branch="human/bump", author="someone")
    world.open_prs = [human]
    assert run_bot(world) == 0
    out = capsys.readouterr().out
    assert "::warning::" in out and "#7" in out
    assert writes(world) == []
    assert guard_calls(world) == []


def test_merged_pr_for_the_version_stops(world, capsys):
    world.branch_prs = [robot_pr(30, state="MERGED")]
    assert run_bot(world) == 0
    assert "::notice::" in capsys.readouterr().out
    assert writes(world) == []
    assert guard_calls(world) == []


def test_pr_closed_without_merge_is_a_human_refusal(world, capsys):
    world.branch_prs = [robot_pr(30, state="CLOSED")]
    assert run_bot(world) == 0
    out = capsys.readouterr().out
    assert "::notice::" in out and "refus" in out
    assert writes(world) == []
    assert guard_calls(world) == []


def test_open_pr_of_another_author_stops(world, capsys):
    world.branch_prs = [robot_pr(30, author="someone")]
    world.remote_branches[BRANCH] = OLD_HEAD
    assert run_bot(world) == 0
    assert "::warning::" in capsys.readouterr().out
    assert writes(world) == []
    assert guard_calls(world) == []


def robot_branch(world, behind=0, human=False, commits=None):
    pr = robot_pr(30)
    world.branch_prs = [pr]
    world.open_prs = [pr]
    world.remote_branches[BRANCH] = OLD_HEAD
    world.branch_commits[OLD_HEAD] = commits or [("e" * 40, ROBOT_EMAIL, ROBOT_EMAIL)]
    if human:
        world.branch_commits[OLD_HEAD].append(("f" * 40, HUMAN_EMAIL, HUMAN_EMAIL))
    world.behind[OLD_HEAD] = behind


def test_open_robot_pr_up_to_date_only_runs_the_guard(world):
    robot_branch(world, behind=0)
    assert run_bot(world) == 0
    assert writes(world) == []
    assert world.checkouts == []
    assert [c[3] for c in guard_calls(world)] == ["30"]


def test_open_robot_pr_behind_is_rebuilt_with_a_lease(world):
    robot_branch(world, behind=3)
    assert run_bot(world) == 0
    assert world.checkouts[0][-2:] == [BRANCH, "origin/" + DEFAULT]
    assert len(world.commits) == 1
    assert "--force-with-lease=refs/heads/{}:{}".format(BRANCH, OLD_HEAD) in world.pushes[0]
    assert world.created_prs == []
    assert any("rebuilt" in body for body in world.pr_comments[30])
    assert [c[3] for c in guard_calls(world)] == ["30"]


def test_open_robot_pr_behind_with_a_human_commit_is_left_alone(world, capsys):
    robot_branch(world, behind=3, human=True)
    assert run_bot(world) == 0
    assert "::warning::" in capsys.readouterr().out
    assert writes(world) == []
    assert guard_calls(world) == []


def test_open_robot_pr_up_to_date_with_a_human_commit_skips_the_guard(world, capsys):
    # The guard only checks the author of the pull request (the App): it would
    # enable auto-merge on a human commit nobody reviewed.
    robot_branch(world, behind=0, human=True)
    assert run_bot(world) == 0
    out = capsys.readouterr().out
    assert "::warning::" in out and "#30" in out
    assert writes(world) == []
    assert guard_calls(world) == []


def test_robot_pr_rebased_by_github_is_rebuilt(world):
    # After `gh pr update-branch --rebase` (guard), GitHub is the committer:
    # tools/verifygitlog.py rejects its e-mail, so the branch is rebuilt even
    # though it is up to date.
    robot_branch(world, behind=0, commits=[("e" * 40, ROBOT_EMAIL, "GitHub", GITHUB_EMAIL)])
    assert run_bot(world) == 0
    assert len(world.commits) == 1
    assert "--force-with-lease=refs/heads/{}:{}".format(BRANCH, OLD_HEAD) in world.pushes[0]
    assert any("rebuilt" in body for body in world.pr_comments[30])
    assert [c[3] for c in guard_calls(world)] == ["30"]


@pytest.mark.parametrize(
    "commit",
    [
        # Human commit rebased by GitHub.
        ("f" * 40, HUMAN_EMAIL, "GitHub", GITHUB_EMAIL),
        # The e-mail of GitHub under another name.
        ("f" * 40, ROBOT_EMAIL, "Someone", GITHUB_EMAIL),
    ],
)
def test_commit_committed_by_github_for_someone_else_is_not_the_bot(world, capsys, commit):
    robot_branch(world, behind=0, commits=[("e" * 40, ROBOT_EMAIL, ROBOT_EMAIL), commit])
    assert run_bot(world) == 0
    assert "::warning::" in capsys.readouterr().out
    assert writes(world) == []
    assert guard_calls(world) == []


# Auto-merge enabled (by the guard of an earlier run) on a pull request of the
# bot that now holds a commit made by someone else: disabled, never left armed.

AUTO_MERGE_DISABLED = "<!-- suivre-micropython-steami-lib:auto-merge-disabled:{} -->"
NOT_THE_BOT = [
    ("f" * 40, HUMAN_EMAIL, HUMAN_EMAIL),
    # Human commit rebased by GitHub.
    ("f" * 40, HUMAN_EMAIL, "GitHub", GITHUB_EMAIL),
    # The e-mail of GitHub under another name.
    ("f" * 40, ROBOT_EMAIL, "Someone", GITHUB_EMAIL),
]


def disable_calls(world):
    return [c for c in world.calls if c[:3] == ["gh", "pr", "merge"]]


@pytest.mark.parametrize("behind", [0, 3])
@pytest.mark.parametrize("commit", NOT_THE_BOT)
def test_auto_merge_on_a_pr_with_a_commit_of_someone_else_is_disabled(
    world, capsys, commit, behind
):
    robot_branch(world, behind=behind, commits=[("e" * 40, ROBOT_EMAIL, ROBOT_EMAIL), commit])
    world.auto_merge[30] = True
    assert run_bot(world) == 0
    out = capsys.readouterr().out
    assert disable_calls(world) == [["gh", "pr", "merge", "30", "-R", FORK, "--disable-auto"]]
    assert world.auto_merge[30] is False
    assert "::warning::" in out and "#30" in out and "auto-merge disabled by the bot" in out
    assert "not enabled by the bot" not in out and "::error::" not in out
    comments = world.pr_comments[30]
    assert len(comments) == 1
    assert comments[0].startswith(AUTO_MERGE_DISABLED.format(OLD_HEAD) + "\n")
    assert "disabled" in comments[0] and "by hand" in comments[0]
    assert "someone else" in comments[0] and "review" in comments[0].lower()
    # Nothing else: no rebuild, no guard, no new pull request.
    assert world.commits == world.pushes == world.created_prs == []
    assert guard_calls(world) == []


def test_auto_merge_disabled_is_commented_once_per_head_sha(world):
    robot_branch(world, human=True)
    world.auto_merge[30] = True
    assert run_bot(world) == 0
    # Enabled again (by hand, or by a guard of another workflow): disabled again,
    # without a second comment on the same head.
    world.auto_merge[30] = True
    assert run_bot(world) == 0
    assert world.disabled_auto_merge == [30, 30]
    assert len(world.pr_comments[30]) == 1
    # A new commit of someone else: a new head, a new comment.
    new_head = "9" * 40
    world.remote_branches[BRANCH] = new_head
    world.branch_commits[new_head] = world.branch_commits[OLD_HEAD] + [
        ("8" * 40, HUMAN_EMAIL, HUMAN_EMAIL)
    ]
    world.pr_head[30] = new_head
    world.auto_merge[30] = True
    assert run_bot(world) == 0
    assert world.disabled_auto_merge == [30, 30, 30]
    comments = world.pr_comments[30]
    assert len(comments) == 2 and comments[1].startswith(AUTO_MERGE_DISABLED.format(new_head))
    assert guard_calls(world) == []


@pytest.mark.parametrize("commit", NOT_THE_BOT)
def test_auto_merge_not_enabled_on_a_pr_with_a_commit_of_someone_else(world, capsys, commit):
    robot_branch(world, commits=[("e" * 40, ROBOT_EMAIL, ROBOT_EMAIL), commit])
    assert run_bot(world) == 0
    out = capsys.readouterr().out
    assert "::warning::" in out and "auto-merge not enabled by the bot" in out
    assert disable_calls(world) == []
    assert world.pr_comments == {}
    assert guard_calls(world) == []


def test_failure_to_disable_auto_merge_is_an_error(world, capsys):
    robot_branch(world, human=True)
    world.auto_merge[30] = True
    world.disable_auto_rc = 1
    assert run_bot(world) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "#30" in out and "auto-merge" in out
    assert len(disable_calls(world)) == 1
    assert world.auto_merge[30] is True
    # Nothing says it was disabled.
    assert world.pr_comments == {}
    assert "auto-merge disabled by the bot" not in out
    assert guard_calls(world) == []


def test_refused_push_with_lease_is_an_error(world, capsys):
    # Someone pushed to the branch since it was read: the lease refuses the push.
    robot_branch(world, behind=3)
    world.push_rc = 1
    assert run_bot(world) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "push" in out
    assert world.pushes == [] and world.pr_comments == {}
    assert guard_calls(world) == []


def test_branch_without_pr_made_by_the_bot_gets_its_pr(world):
    world.remote_branches[BRANCH] = OLD_HEAD
    world.branch_commits[OLD_HEAD] = [("e" * 40, ROBOT_EMAIL, ROBOT_EMAIL)]
    assert run_bot(world) == 0
    assert world.pushes == []
    assert [p["head"] for p in world.created_prs] == [BRANCH]
    assert [c[3] for c in guard_calls(world)] == [str(NEW_PR)]


def test_branch_without_pr_behind_is_rebuilt_then_gets_its_pr(world):
    world.remote_branches[BRANCH] = OLD_HEAD
    world.branch_commits[OLD_HEAD] = [("e" * 40, ROBOT_EMAIL, ROBOT_EMAIL)]
    world.behind[OLD_HEAD] = 2
    assert run_bot(world) == 0
    assert "--force-with-lease=refs/heads/{}:{}".format(BRANCH, OLD_HEAD) in world.pushes[0]
    assert [p["head"] for p in world.created_prs] == [BRANCH]


def test_branch_without_pr_with_a_human_commit_stops(world, capsys):
    world.remote_branches[BRANCH] = OLD_HEAD
    world.branch_commits[OLD_HEAD] = [("e" * 40, HUMAN_EMAIL, HUMAN_EMAIL)]
    assert run_bot(world) == 0
    assert "::warning::" in capsys.readouterr().out
    assert writes(world) == []
    assert guard_calls(world) == []


def test_failed_pr_creation_is_an_error(world, capsys):
    world.create_rc = 1
    assert run_bot(world) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "pr create" in out
    assert world.created_prs == []
    assert guard_calls(world) == []


def test_empty_branch_without_pr_is_rebuilt_then_gets_its_pr(world):
    # Branch at a commit of the default branch: no commit of its own to lose.
    world.remote_branches[BRANCH] = OLD_HEAD
    world.branch_commits[OLD_HEAD] = []
    assert run_bot(world) == 0
    assert "--force-with-lease=refs/heads/{}:{}".format(BRANCH, OLD_HEAD) in world.pushes[0]
    assert [p["head"] for p in world.created_prs] == [BRANCH]


def test_superseded_robot_prs_are_closed(world):
    old = robot_pr(20, branch="suivre/micropython-steami-lib-v0-47-1")
    kept = robot_pr(21, branch="suivre/micropython-steami-lib-v0-47-2")
    newer = robot_pr(22, branch="suivre/micropython-steami-lib-v0-49-0")
    human = robot_pr(23, branch="suivre/micropython-steami-lib-v0-40-0", author="someone")
    human["files"] = []
    world.open_prs = [old, kept, newer, human]
    world.pr_commits[20] = [(ROBOT_EMAIL, ROBOT_EMAIL), (ROBOT_EMAIL, GITHUB_EMAIL)]
    world.pr_commits[21] = [(ROBOT_EMAIL, ROBOT_EMAIL), (HUMAN_EMAIL, HUMAN_EMAIL)]
    assert run_bot(world) == 0
    superseded = "Superseded by #{}.".format(NEW_PR)
    assert sorted(world.closed_prs) == [(20, superseded), (21, superseded)]
    assert world.deleted_branches == ["suivre/micropython-steami-lib-v0-47-1"]


# Failures: comment on the pull request, issue in micropython-steami-lib when
# the firmware does not build.

BUILD_RED = [(1, "build_steami32", "completed", "failure")]


def lib_calls(world):
    """Calls that reach micropython-steami-lib issues, with their environment."""
    return [
        (call, env)
        for call, env in zip(world.calls, world.envs)
        if call[:2] == ["gh", "issue"]
        or (
            call[:2] == ["gh", "api"]
            and api_path(call[2:]).startswith("repos/{}/issues".format(LIB))
        )
    ]


def test_build_failure_comments_and_opens_an_issue(world, capsys):
    # The guard fails (check still red after its rerun) with build_steami32 red.
    world.guard_rc = 1
    world.auto_merge[NEW_PR] = True
    world.check_runs[OLD_HEAD] = BUILD_RED
    assert run_bot(world) == 1
    out = capsys.readouterr().out
    assert "::error::" in out
    assert [t for t, _ in world.created_issues] == [ISSUE_TITLE]
    issue_body = world.created_issues[0][1]
    assert "https://github.com/{}/pull/{}".format(FORK, NEW_PR) in issue_body
    assert ENV["RUN_URL"] in issue_body and "flash" in issue_body
    # No size written in the code: it changes with every release.
    assert "KB" not in issue_body and "v0.47.0" not in issue_body
    comments = world.pr_comments[NEW_PR]
    assert len(comments) == 1
    assert "<!-- suivre-micropython-steami-lib:failure:{} -->".format(OLD_HEAD) in comments[0]
    assert ENV["RUN_URL"] in comments[0]
    assert "https://github.com/{}/issues/600".format(LIB) in comments[0]


@pytest.mark.parametrize(
    "checks",
    [
        [],  # guard failure alone: unreadable API, refused rebase...
        [(1, "ruff", "completed", "failure"), (2, "build_steami32", "completed", "success")],
        [(1, "commit-formatting", "completed", "failure")],  # tools/verifygitlog.py
    ],
)
def test_other_failure_comments_without_an_issue(world, capsys, checks):
    world.guard_rc = 1
    world.check_runs[OLD_HEAD] = checks
    assert run_bot(world) == 1
    assert "::error::" in capsys.readouterr().out
    assert world.created_issues == [] and world.issue_comments == []
    assert lib_calls(world) == []
    comments = world.pr_comments[NEW_PR]
    assert len(comments) == 1
    assert "<!-- suivre-micropython-steami-lib:failure:{} -->".format(OLD_HEAD) in comments[0]
    assert ENV["RUN_URL"] in comments[0]
    assert LIB not in comments[0]


def test_issue_calls_use_the_library_token(world):
    world.guard_rc = 1
    world.check_runs[OLD_HEAD] = BUILD_RED
    world.lib_issues = [(590, "Something else")]
    assert run_bot(world) == 1
    calls = lib_calls(world)
    assert [c[:3] for c, _ in calls] == [
        ["gh", "api", "repos/{}/issues?state=open&per_page=100".format(LIB)],
        ["gh", "issue", "create"],
    ]
    assert all(env is not None and env["GH_TOKEN"] == LIB_TOKEN for _, env in calls)
    # Nothing else gets the token of the library, not even under its own name
    # (the bot removes it from its environment, inherited by the commands).
    others = [env for call, env in zip(world.calls, world.envs) if (call, env) not in calls]
    assert all(env is None or LIB_TOKEN not in env.values() for env in others)
    assert all("LIB_ISSUES_TOKEN" not in env for _, env in calls)


def test_library_token_is_removed_from_the_environment(world):
    environment = dict(ENV)
    bot.main(runner=world, env=environment)
    assert "LIB_ISSUES_TOKEN" not in environment


def test_missing_library_token_is_an_error(world, capsys):
    assert run_bot(world, LIB_ISSUES_TOKEN=None) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "LIB_ISSUES_TOKEN" in out
    assert world.calls == []


def test_open_issue_with_the_same_title_gets_a_comment(world):
    world.guard_rc = 1
    world.check_runs[OLD_HEAD] = BUILD_RED
    world.lib_issues = [(590, "Something else"), (591, ISSUE_TITLE)]
    assert run_bot(world) == 1
    assert world.created_issues == []
    assert [n for n, _ in world.issue_comments] == [591]


FAILURE = "<!-- suivre-micropython-steami-lib:failure:{} -->".format(OLD_HEAD)
BUILD_FAILURE = "<!-- suivre-micropython-steami-lib:failure:build:{} -->".format(OLD_HEAD)


@pytest.mark.parametrize(
    "checks, previous",
    [
        ([], FAILURE),  # another failure, already reported
        (BUILD_RED, FAILURE + "\n" + BUILD_FAILURE),  # build failure, already reported
        ([], FAILURE + "\n" + BUILD_FAILURE),  # build reported, then another failure
    ],
)
def test_failure_is_reported_once_per_head_sha(world, capsys, checks, previous):
    world.guard_rc = 1
    world.check_runs[OLD_HEAD] = checks
    world.pr_comments[NEW_PR] = [previous + "\nold report"]
    assert run_bot(world) == 1
    assert "::error::" in capsys.readouterr().out
    assert len(world.pr_comments[NEW_PR]) == 1
    assert world.created_issues == [] and world.issue_comments == []
    assert lib_calls(world) == []


def test_build_failure_after_another_failure_on_the_same_head_opens_the_issue(world):
    # Runs on the open, up to date pull request 30 of the bot (head OLD_HEAD).
    robot_branch(world)
    # First run: the guard fails for another cause (unreadable API...).
    world.guard_rc = 1
    assert run_bot(world) == 1
    assert world.created_issues == []
    comments = world.pr_comments[30]
    assert len(comments) == 1 and FAILURE in comments[0] and BUILD_FAILURE not in comments[0]
    # Second run on the same head: build_steami32 is now red.
    world.check_runs[OLD_HEAD] = BUILD_RED
    assert run_bot(world) == 1
    assert [t for t, _ in world.created_issues] == [ISSUE_TITLE]
    assert len(comments) == 2 and BUILD_FAILURE in comments[1]
    # Third run, still red: nothing new.
    assert run_bot(world) == 1
    assert len(world.created_issues) == 1 and world.issue_comments == []
    assert len(comments) == 2
    assert world.commits == world.pushes == world.created_prs == []


def test_new_head_sha_is_reported_again(world):
    world.guard_rc = 1
    world.pr_head[NEW_PR] = "9" * 40
    world.pr_comments[NEW_PR] = [
        "<!-- suivre-micropython-steami-lib:failure:{} -->".format(OLD_HEAD)
    ]
    assert run_bot(world) == 1
    assert len(world.pr_comments[NEW_PR]) == 2
    assert "9" * 40 in world.pr_comments[NEW_PR][1]


@pytest.mark.parametrize("conclusion", ["failure", "timed_out"])
def test_failed_required_check_without_auto_merge_is_reported(world, conclusion):
    # Auto-merge not enabled (guard refusal, draft, label): the guard never
    # reruns the check, so a red required check is final.
    world.check_runs[OLD_HEAD] = [
        (1, "build_steami32", "completed", conclusion),
        (2, "ruff", "completed", "success"),
        (3, "not-required", "completed", "failure"),
    ]
    assert run_bot(world) == 1
    assert "build_steami32" in world.pr_comments[NEW_PR][0]
    assert "not-required" not in world.pr_comments[NEW_PR][0]
    assert [t for t, _ in world.created_issues] == [ISSUE_TITLE]


def test_cancelled_check_is_not_a_failure(world):
    world.check_runs[OLD_HEAD] = [(1, "build_steami32", "completed", "cancelled")]
    assert run_bot(world) == 0
    assert NEW_PR not in world.pr_comments


def test_rerun_check_in_progress_is_not_a_failure(world):
    world.check_runs[OLD_HEAD] = [
        (1, "build_steami32", "completed", "failure"),
        (5, "build_steami32", "queued", ""),
    ]
    assert run_bot(world) == 0
    assert NEW_PR not in world.pr_comments


def test_first_failed_build_run_is_left_to_the_rerun_of_the_guard(world, capsys):
    # Run started by the end of a failed (first attempt) build on the branch of
    # the bot: the guard reruns the red check once and exits 0. The old failure
    # may still be read right after the rerun: nothing is reported yet.
    robot_branch(world, behind=0)
    world.auto_merge[30] = True
    world.check_runs[OLD_HEAD] = BUILD_RED
    assert run_bot(world) == 0
    assert "::error::" not in capsys.readouterr().out
    assert world.pr_comments == {}
    assert world.created_issues == [] and world.issue_comments == []
    assert [c[3] for c in guard_calls(world)] == ["30"]


def test_build_still_red_after_the_rerun_is_reported(world):
    # The guard fails once the rerun is red too.
    robot_branch(world, behind=0)
    world.auto_merge[30] = True
    world.check_runs[OLD_HEAD] = [
        (1, "build_steami32", "completed", "failure"),
        (9, "build_steami32", "completed", "failure"),
    ]
    world.guard_rc = 1
    assert run_bot(world) == 1
    assert len(world.pr_comments[30]) == 1
    assert [t for t, _ in world.created_issues] == [ISSUE_TITLE]


# Identity of the bot and commit message.


@pytest.mark.parametrize(
    "name, email",
    [
        (None, ROBOT_EMAIL),
        ("", ROBOT_EMAIL),
        ("STeaMi robot", None),
        ("STeaMi robot", ""),
        ("STeaMi robot", "123+bot[bot]@users.noreply.github.com"),
        ("STeaMi robot", "noreply@github.com"),
    ],
)
def test_missing_or_noreply_identity_is_an_error(world, capsys, name, email):
    assert run_bot(world, ROBOT_GIT_NAME=name, ROBOT_GIT_EMAIL=email) == 1
    assert "::error::" in capsys.readouterr().out
    assert world.calls == []


def test_verifygitlog_failure_blocks_the_push(world, capsys):
    world.verify_rc = 1
    assert run_bot(world) == 1
    assert "::error::" in capsys.readouterr().out
    assert world.pushes == [] and world.created_prs == []


def test_token_never_appears_on_a_command_line(world):
    world.remote_branches[BRANCH] = OLD_HEAD
    world.branch_commits[OLD_HEAD] = [("e" * 40, ROBOT_EMAIL, ROBOT_EMAIL)]
    world.behind[OLD_HEAD] = 1
    world.guard_rc = 1
    world.check_runs[OLD_HEAD] = BUILD_RED
    run_bot(world)
    assert world.pushes and world.created_issues
    assert not any(t in arg for call in world.calls for arg in call for t in (TOKEN, LIB_TOKEN))


def test_commit_message_shape(world):
    assert run_bot(world) == 0
    message = world.commits[0]["message"]
    assert message == (
        "lib/micropython-steami-lib: Update submodule to v0.48.0.\n"
        "\n"
        "Release: https://github.com/steamicc/micropython-steami-lib/releases/tag/v0.48.0\n"
        "\n"
        "Signed-off-by: STeaMi robot <robot@example.org>\n"
    )


@pytest.mark.parametrize("version", ["v0.48.0", "v0.100.100", "v12.345.6789"])
def test_commit_message_passes_verifygitlog(tmp_path, version):
    message = bot.commit_message(version, "STeaMi robot", ROBOT_EMAIL)
    path = tmp_path / "message"
    path.write_text(message)
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "tools" / "verifygitlog.py"), "--check-file", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
    )
    assert result.returncode == 0, result.stdout
    assert result.stdout.strip() == "ok"


# The workflow of the bot, read as text (no YAML parser in the standard library).

WORKFLOW = REPO_ROOT / ".github" / "workflows" / "suivre-micropython-steami-lib.yml"
APP_TOKEN_ACTION = "actions/create-github-app-token@"


def workflow_steps():
    """Steps of the only job, as {key: value} with the `with:` and `env:` keys flattened."""
    text = WORKFLOW.read_text()
    body = text[text.index("\n    steps:\n") :]
    steps = []
    for chunk in body.split("\n      - ")[1:]:
        step = {}
        for line in ("  " + chunk).splitlines():
            key, sep, value = line.strip().partition(":")
            if sep and not line.strip().startswith("#") and value.strip():
                step.setdefault(key, value.strip())
        steps.append(step)
    return steps


def test_workflow_run_only_for_a_bot_branch_of_this_repository():
    text = WORKFLOW.read_text()
    assert '    workflows: ["stm32 port (STeaMi board)"]\n    types: [completed]\n' in text
    steami = (REPO_ROOT / ".github" / "workflows" / "steami.yml").read_text()
    assert "name: stm32 port (STeaMi board)" in steami.splitlines()
    condition = text[text.index("    if: >-\n") + len("    if: >-\n") : text.index("    runs-on:")]
    assert " ".join(condition.split()) == (
        "github.repository == 'steamicc/micropython-steami' "
        "&& (github.event_name != 'workflow_run' "
        "|| (startsWith(github.event.workflow_run.head_branch, '{}') "
        "&& github.event.workflow_run.head_repository.full_name == github.repository))"
    ).format(bot.BRANCH_PREFIX)


def test_one_app_token_per_repository():
    steps = workflow_steps()
    tokens = {s["id"]: s for s in steps if s.get("uses", "").startswith(APP_TOKEN_ACTION)}
    assert sorted(tokens) == ["app", "app-lib"]
    # Same pinned action for both.
    assert tokens["app"]["uses"] == tokens["app-lib"]["uses"]
    assert all(t["owner"] == "steamicc" for t in tokens.values())

    def permissions(step):
        return {k: v for k, v in step.items() if k.startswith("permission-")}

    assert tokens["app"]["repositories"] == "micropython-steami"
    assert permissions(tokens["app"]) == {
        "permission-contents": "write",
        "permission-pull-requests": "write",
        "permission-workflows": "write",
        "permission-actions": "write",
    }
    # The App bypasses the rulesets of the library: issues only there.
    assert tokens["app-lib"]["repositories"] == "micropython-steami-lib"
    assert permissions(tokens["app-lib"]) == {"permission-issues": "write"}

    script = next(s for s in steps if s.get("run", "").endswith(".py"))
    assert script["GH_TOKEN"] == "${{ steps.app.outputs.token }}"
    assert script["LIB_ISSUES_TOKEN"] == "${{ steps.app-lib.outputs.token }}"
    # The library token goes to the script only.
    text = WORKFLOW.read_text()
    assert text.count("steps.app-lib.outputs.token") == 1
