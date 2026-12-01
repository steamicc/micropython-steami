#!/usr/bin/env python3
"""Pin lib/micropython-steami-lib on the latest micropython-steami-lib release.

Run by .github/workflows/suivre-micropython-steami-lib.yml with the token of
the steamicc GitHub App in GH_TOKEN. Steps:

1. read the latest release of steamicc/micropython-steami-lib and the commit
   of its tag (the peeled commit of an annotated tag);
2. compare it with the commit pinned on the default branch: only a release
   ahead of the pinned commit is followed (never a step back);
3. stop if a human pull request already changes the submodule, or if the
   pull request of this version was merged or closed (a human refusal);
4. otherwise create (or rebuild, or reuse) the branch
   suivre/micropython-steami-lib-vX-Y-Z with one commit that moves the
   gitlink, checked by tools/verifygitlog.py before the push, and open its
   pull request; a branch with commits not made by the bot is left to humans,
   and the auto-merge of its pull request is disabled if it is enabled;
5. close the pull requests of older versions opened by the bot;
6. run the common auto-merge guard (.github/scripts/garde-fusion-auto.sh);
7. on a failure (guard, or red required check that the guard will not
   rerun), comment on the pull request once per head commit and, when
   build_steami32 is red (the firmware does not build), open or update an
   issue in steamicc/micropython-steami-lib, then fail the run.

The commits are made with git, never through the API, under the identity
given by ROBOT_GIT_NAME and ROBOT_GIT_EMAIL: tools/verifygitlog.py (the
`commit-formatting` check) rejects any author or committer e-mail that
contains "noreply", so the identity of the App cannot be used. For the same
reason a branch behind the default branch is rebuilt here, and so is a branch
the guard rebased (`gh pr update-branch --rebase` makes GitHub the committer).

Two tokens of the App: GH_TOKEN for this repository, LIB_ISSUES_TOKEN
(issues only) for the failure issue in micropython-steami-lib.

Python 3.8+, standard library only. gh and git are called through a runner
object that the tests replace.
"""

import json
import os
import re
import subprocess
import sys

FORK_REPO = "steamicc/micropython-steami"
FORK_PUSH_URL = "https://github.com/" + FORK_REPO + ".git"
DEFAULT_BRANCH = "stm32-steami-rev1d-final"
LIB_REPO = "steamicc/micropython-steami-lib"
LIB_URL = "https://github.com/" + LIB_REPO
SUBMODULE_PATH = "lib/micropython-steami-lib"
BRANCH_PREFIX = "suivre/micropython-steami-lib-v"
APP_SLUG = "semantic-release-updater"
ROBOT_LOGINS = ("app/" + APP_SLUG, APP_SLUG + "[bot]")
REQUIRED_CHECKS = (
    "code-formatting",
    "codespell",
    "ruff",
    "commit-formatting",
    "build_steami32",
)
GUARD = ".github/scripts/garde-fusion-auto.sh"
KEEP_OPEN_LABEL = "garder-ouverte"
BUILD_CHECK = "build_steami32"
FAILED_CONCLUSIONS = ("failure", "timed_out")
# Committer of the commits that GitHub rebases (gh pr update-branch --rebase).
GITHUB_COMMITTER = ("GitHub", "noreply@github.com")
LIB_TOKEN_VAR = "LIB_ISSUES_TOKEN"
FAILURE_MARKER = "<!-- suivre-micropython-steami-lib:failure:{sha} -->"
# Distinct from FAILURE_MARKER: a red build_steami32 after another failure on
# the same head must still reach the library.
BUILD_FAILURE_MARKER = "<!-- suivre-micropython-steami-lib:failure:build:{sha} -->"
AUTO_MERGE_DISABLED_MARKER = "<!-- suivre-micropython-steami-lib:auto-merge-disabled:{sha} -->"
ISSUE_TITLE = "Fork firmware does not build with {tag}"

TAG_RE = re.compile(r"^v([0-9]+)\.([0-9]+)\.([0-9]+)$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
BRANCH_RE = re.compile("^" + re.escape(BRANCH_PREFIX) + r"([0-9]+)-([0-9]+)-([0-9]+)$")

# Credentials for the push, read by git from the environment: the token never
# appears on a command line nor in the remote URL.
CREDENTIAL_HELPER = (
    'credential.helper=!f() { echo "username=x-access-token"; echo "password=$GH_TOKEN"; }; f'
)


class BotError(Exception):
    """A problem that turns the run red."""


class Result:
    def __init__(self, returncode, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class Runner:
    """Runs commands for real. The tests replace it with a fake gh and git."""

    def run(self, args, input=None, env=None, capture=True):
        pipe = subprocess.PIPE if capture else None
        sys.stdout.flush()
        proc = subprocess.run(
            args,
            input=input,
            env=env,
            stdout=pipe,
            stderr=pipe,
            universal_newlines=True,
        )
        return Result(proc.returncode, proc.stdout or "", proc.stderr or "")


def log(message):
    print(message, flush=True)


def notice(message):
    log("::notice::" + message)


def warning(message):
    log("::warning::" + message)


def commit_subject(tag):
    return "{}: Update submodule to {}.".format(SUBMODULE_PATH, tag)


def commit_message(tag, name, email):
    """Commit message in the MicroPython style checked by tools/verifygitlog.py.

    The Signed-off-by line is written here, in its own paragraph: "Release:"
    looks like a trailer to git, so `git commit -s` alone would glue the
    sign-off to it. `-s` then sees its own sign-off and adds nothing.
    """
    return "{}\n\nRelease: {}/releases/tag/{}\n\nSigned-off-by: {} <{}>\n".format(
        commit_subject(tag), LIB_URL, tag, name, email
    )


def is_robot(pr):
    return (pr.get("author") or {}).get("login") in ROBOT_LOGINS


def is_github(name, email):
    return (name, email.lower()) == GITHUB_COMMITTER


def version_of(text, regex):
    match = regex.match(text)
    return tuple(int(part) for part in match.groups()) if match else None


class Bot:
    def __init__(self, runner, env):
        self.runner = runner
        self.env = env
        self.name = (env.get("ROBOT_GIT_NAME") or "").strip()
        self.email = (env.get("ROBOT_GIT_EMAIL") or "").strip()
        # Taken out of the environment, which every command inherits: only the
        # issue calls get it (as their GH_TOKEN).
        self.lib_token = env.pop(LIB_TOKEN_VAR, None) or ""
        self.tag = None
        self.version = None
        self.tag_sha = None
        self.pinned = None
        self.branch = None

    # Commands.

    def call(self, args, input=None, check=True, capture=True, env=None):
        result = self.runner.run(list(args), input=input, env=env, capture=capture)
        if check and result.returncode != 0:
            raise BotError(
                "`{}` failed (exit code {}). {}".format(
                    " ".join(args[:3]), result.returncode, result.stderr.strip()
                ).strip()
            )
        return result

    def gh_json(self, *args):
        stdout = self.call(("gh",) + args).stdout
        try:
            return json.loads(stdout)
        except ValueError:
            raise BotError("unexpected answer from `gh {} {}`.".format(args[0], args[1]))

    def tsv(self, *args, env=None):
        stdout = self.call(args, env=env).stdout
        return [line.split("\t") for line in stdout.splitlines() if line.strip()]

    # 0. Identity of the commits.

    def check_identity(self):
        missing = [
            var
            for var, value in (("ROBOT_GIT_NAME", self.name), ("ROBOT_GIT_EMAIL", self.email))
            if not value
        ]
        if missing:
            raise BotError(
                "organization variable(s) {} missing or empty: the bot commits under this "
                "identity (Settings > Secrets and variables > Actions > Variables).".format(
                    " and ".join(missing)
                )
            )
        if "noreply" in self.email.lower() or "@" not in self.email:
            raise BotError(
                "ROBOT_GIT_EMAIL ({}) must be an e-mail address without 'noreply': "
                "tools/verifygitlog.py (the `commit-formatting` check) rejects it.".format(
                    self.email
                )
            )
        for var, value in (
            ("GH_TOKEN", self.env.get("GH_TOKEN")),
            (LIB_TOKEN_VAR, self.lib_token),
        ):
            if not value:
                raise BotError(
                    "{} is empty: the bot needs the tokens of the GitHub App.".format(var)
                )

    # 1-4. Latest release against the pinned commit.

    def read_release(self):
        release = self.gh_json("api", "repos/{}/releases/latest".format(LIB_REPO))
        tag = release.get("tag_name") if isinstance(release, dict) else None
        if not isinstance(tag, str) or not TAG_RE.match(tag):
            raise BotError(
                "latest release tag of {} is {!r}, expected vX.Y.Z.".format(LIB_REPO, tag)
            )
        self.tag = tag
        self.version = version_of(tag, TAG_RE)
        self.branch = BRANCH_PREFIX + "-".join(str(n) for n in self.version)

        refs = {}
        for fields in self.tsv(
            "git", "ls-remote", LIB_URL, "refs/tags/" + tag, "refs/tags/" + tag + "^{}"
        ):
            if len(fields) == 2:
                refs[fields[1]] = fields[0]
        sha = refs.get("refs/tags/" + tag + "^{}") or refs.get("refs/tags/" + tag)
        if not sha or not SHA_RE.match(sha):
            raise BotError("commit of tag {} not found in {}.".format(tag, LIB_URL))
        self.tag_sha = sha

    def read_pinned(self):
        lines = self.tsv("git", "ls-tree", "origin/" + DEFAULT_BRANCH, SUBMODULE_PATH)
        meta = lines[0][0].split() if lines and len(lines[0]) == 2 else []
        if len(meta) != 3 or meta[1] != "commit" or not SHA_RE.match(meta[2]):
            raise BotError(
                "{} is not a submodule on {}: nothing to update.".format(
                    SUBMODULE_PATH, DEFAULT_BRANCH
                )
            )
        self.pinned = meta[2]

    def compare(self):
        status = self.call(
            (
                "gh",
                "api",
                "repos/{}/compare/{}...{}".format(LIB_REPO, self.pinned, self.tag_sha),
                "--jq",
                ".status",
            )
        ).stdout.strip()
        return status

    # 5-6. Pull requests and branch of this version.

    def open_prs(self):
        prs = self.gh_json(
            "pr",
            "list",
            "-R",
            FORK_REPO,
            "--base",
            DEFAULT_BRANCH,
            "--state",
            "open",
            "--limit",
            "100",
            "--json",
            "number,author,headRefName,isCrossRepository,files",
        )
        return prs if isinstance(prs, list) else []

    def branch_prs(self):
        prs = self.gh_json(
            "pr",
            "list",
            "-R",
            FORK_REPO,
            "--head",
            self.branch,
            "--state",
            "all",
            "--limit",
            "100",
            "--json",
            "number,state,author,isCrossRepository",
        )
        # --head matches the branch name only: keep the pull requests of this repository.
        return [pr for pr in prs if pr.get("isCrossRepository") is False]

    def remote_head(self):
        for fields in self.tsv("git", "ls-remote", "origin", "refs/heads/" + self.branch):
            if len(fields) == 2 and fields[1] == "refs/heads/" + self.branch:
                return fields[0]
        return None

    def robot_only(self, commits):
        """True when every (author e-mail, committer name, committer e-mail) is the bot's.

        A commit of the bot rebased by GitHub (the guard) still counts: author
        the bot, committer GitHub.
        """
        email = self.email.lower()
        return all(
            author.lower() == email and (committer.lower() == email or is_github(name, committer))
            for author, name, committer in commits
        )

    def branch_state(self, head):
        """(only commits of the bot, number of own commits, commits of the default it lacks,
        some commits rebased by GitHub)."""
        self.call(
            (
                "git",
                "fetch",
                "--quiet",
                "--no-tags",
                "origin",
                "+refs/heads/{0}:refs/remotes/origin/{0}".format(self.branch),
            )
        )
        commits = self.tsv(
            "git",
            "log",
            "--format=%H%x09%ae%x09%cn%x09%ce",
            "origin/{}..{}".format(DEFAULT_BRANCH, head),
        )
        if any(len(c) != 4 for c in commits):
            raise BotError("unexpected git log output for {}.".format(self.branch))
        robot_only = self.robot_only([c[1:] for c in commits])
        rebased = any(is_github(c[2], c[3]) for c in commits)
        behind = self.call(
            ("git", "rev-list", "--count", "{}..origin/{}".format(head, DEFAULT_BRANCH))
        ).stdout.strip()
        if not behind.isdigit():
            raise BotError("cannot count the commits {} lacks.".format(self.branch))
        return robot_only, len(commits), int(behind), rebased

    def build_branch(self, lease=None):
        """One commit on the default branch that moves the gitlink, checked, then pushed."""
        self.call(
            (
                "git",
                "checkout",
                "--quiet",
                "--no-track",
                "-B",
                self.branch,
                "origin/" + DEFAULT_BRANCH,
            )
        )
        self.call(
            (
                "git",
                "update-index",
                "--cacheinfo",
                "160000,{},{}".format(self.tag_sha, SUBMODULE_PATH),
            )
        )
        self.call(
            (
                "git",
                "-c",
                "user.name=" + self.name,
                "-c",
                "user.email=" + self.email,
                "commit",
                "--quiet",
                "-s",
                "-F",
                "-",
            ),
            input=commit_message(self.tag, self.name, self.email),
        )
        verify = self.call(
            (sys.executable, "tools/verifygitlog.py", "-v", "HEAD^..HEAD"),
            check=False,
            capture=False,
        )
        if verify.returncode != 0:
            raise BotError(
                "tools/verifygitlog.py rejects the commit of {}: nothing pushed.".format(
                    self.branch
                )
            )
        push = ["git", "-c", "credential.helper=", "-c", CREDENTIAL_HELPER, "push"]
        if lease:
            push.append("--force-with-lease=refs/heads/{}:{}".format(self.branch, lease))
        push += [FORK_PUSH_URL, "HEAD:refs/heads/" + self.branch]
        env = dict(self.env)
        env["GIT_TERMINAL_PROMPT"] = "0"
        result = self.call(push, env=env, check=False)
        if result.returncode != 0:
            raise BotError(
                "git push of {} refused (exit code {}){}. {}".format(
                    self.branch,
                    result.returncode,
                    ": the branch changed since it was read" if lease else "",
                    result.stderr.strip(),
                ).strip()
            )
        log("Pushed {} (submodule at {}).".format(self.branch, self.tag))

    def comment_bodies(self, number):
        return self.call(
            (
                "gh",
                "api",
                "repos/{}/issues/{}/comments".format(FORK_REPO, number),
                "--paginate",
                "--jq",
                ".[].body",
            )
        ).stdout

    def disable_auto_merge(self, number, head):
        """Disable the auto-merge of a pull request with commits not made by the bot.

        The guard of an earlier run may have enabled it before someone else
        pushed to the branch: left armed, it would merge a commit nobody
        reviewed. Said on the pull request once per head commit. True when
        auto-merge was enabled (and is now disabled).
        """
        view = self.gh_json(
            "pr", "view", str(number), "-R", FORK_REPO, "--json", "autoMergeRequest"
        )
        if not isinstance(view, dict) or view.get("autoMergeRequest") is None:
            return False
        result = self.call(
            ("gh", "pr", "merge", str(number), "-R", FORK_REPO, "--disable-auto"), check=False
        )
        if result.returncode != 0:
            raise BotError(
                "PR #{} ({}) has commits not made by the bot but auto-merge could not be "
                "disabled (exit code {}): disable it by hand, then review and merge the pull "
                "request by hand. {}".format(
                    number, self.branch, result.returncode, result.stderr.strip()
                ).strip()
            )
        marker = AUTO_MERGE_DISABLED_MARKER.format(sha=head)
        if marker in self.comment_bodies(number):
            log("Auto-merge disabled again on PR #{} (head {}).".format(number, head[:12]))
            return True
        self.call(
            (
                "gh",
                "pr",
                "comment",
                str(number),
                "-R",
                FORK_REPO,
                "--body",
                "{}\nAuto-merge was disabled by the bot: a commit made by someone else is on "
                "this branch (head {}), and the bot does not merge commits it did not make. "
                "Review this pull request and merge it by hand.\n\n"
                "While such a commit is on the branch, the bot disables auto-merge again on "
                "each run.".format(marker, head[:12]),
            )
        )
        return True

    def refresh_branch(self, head, pr):
        """Rebuild a branch of bot commits that is behind, empty or rebased by GitHub.

        False: the branch has commits not made by the bot, it is left to humans
        and the guard is not run (it only checks the author of the pull
        request, it would enable auto-merge on a commit nobody reviewed). An
        auto-merge already enabled on its pull request is disabled.
        """
        robot_only, own, behind, rebased = self.branch_state(head)
        if not robot_only:
            if pr is None:
                warning(
                    "branch {} exists without a pull request and has commits not made by "
                    "the bot: left to humans.".format(self.branch)
                )
            else:
                disabled = self.disable_auto_merge(pr, head)
                warning(
                    "PR #{} ({}) has commits not made by the bot: not rewritten and "
                    "auto-merge {} by the bot, review and merge it by hand{}.".format(
                        pr,
                        self.branch,
                        "disabled" if disabled else "not enabled",
                        " (it is {} commit(s) behind {})".format(behind, DEFAULT_BRANCH)
                        if behind
                        else "",
                    )
                )
            return False
        if behind == 0 and own and not rebased:
            return True
        if rebased:
            reason = (
                "it was rebased by GitHub, whose committer e-mail tools/verifygitlog.py rejects"
            )
        else:
            reason = "it was {} commit(s) behind".format(behind)
        log("{} rebuilt from {}: {}.".format(self.branch, DEFAULT_BRANCH, reason))
        self.build_branch(lease=head)
        if pr is not None:
            self.call(
                (
                    "gh",
                    "pr",
                    "comment",
                    str(pr),
                    "-R",
                    FORK_REPO,
                    "--body",
                    "Branch rebuilt from `{}` by the bot: {}. Same change and same commit "
                    "message (submodule at {}).".format(DEFAULT_BRANCH, reason, self.tag),
                )
            )
        return True

    def pull_request(self):
        """Number of the pull request to guard, or None when there is nothing to do."""
        prs = self.branch_prs()
        by_state = {}
        for pr in prs:
            by_state.setdefault(pr.get("state"), []).append(pr)
        if by_state.get("MERGED"):
            notice(
                "PR #{} ({}) was already merged: nothing to do.".format(
                    by_state["MERGED"][0]["number"], self.tag
                )
            )
            return None
        if by_state.get("CLOSED"):
            notice(
                "PR #{} ({}) was closed without merging: human refusal of this version, "
                "nothing to do.".format(by_state["CLOSED"][0]["number"], self.tag)
            )
            return None
        head = self.remote_head()
        if by_state.get("OPEN"):
            pr = by_state["OPEN"][0]
            number = pr["number"]
            if not is_robot(pr):
                warning(
                    "PR #{} ({}) was opened by {}, not by the bot: left to humans.".format(
                        number, self.branch, (pr.get("author") or {}).get("login")
                    )
                )
                return None
            if head is None:
                raise BotError("branch {} of PR #{} not found.".format(self.branch, number))
            log("PR #{} is already open for {}.".format(number, self.tag))
            return number if self.refresh_branch(head, number) else None
        if head is None:
            self.build_branch()
        else:
            log("Branch {} exists without a pull request.".format(self.branch))
            if not self.refresh_branch(head, None):
                return None
        return self.open_pull_request()

    def open_pull_request(self):
        body = (
            "micropython-steami-lib has a new release: [{tag}]({lib}/releases/tag/{tag}). "
            "This pull request pins the `{path}` submodule on it "
            "([changes since the pinned commit]({lib}/compare/{pinned}...{tag})).\n\n"
            "It was opened by the `suivre-micropython-steami-lib` bot "
            "(`.github/workflows/suivre-micropython-steami-lib.yml`), which runs after each "
            "micropython-steami-lib release and once a day.\n\n"
            "Auto-merge (squash) is enabled behind the required checks ({checks}). To "
            "prevent it, convert this pull request to a draft or add the `{label}` label: "
            "disabling auto-merge alone is not enough, the bot enables it again on its "
            "next run. A commit pushed here by someone else stops the bot, but "
            "auto-merge stays enabled until the next run of the bot, which disables it; "
            "the pull request must then be reviewed and merged by hand. To work on this "
            "branch, first disable auto-merge (or convert the pull request to draft); the "
            "bot only disables it on its next run.\n\n"
            "`build_steami32` builds the STEAM32_WB55RG firmware with this release frozen "
            "in: it fails if the firmware no longer fits in the flash. On a failure the bot "
            "comments here, and opens an issue in {lib_repo} when `build_steami32` is red."
        ).format(
            tag=self.tag,
            lib=LIB_URL,
            lib_repo=LIB_REPO,
            path=SUBMODULE_PATH,
            pinned=self.pinned,
            checks=", ".join("`{}`".format(c) for c in REQUIRED_CHECKS),
            label=KEEP_OPEN_LABEL,
        )
        url = self.call(
            (
                "gh",
                "pr",
                "create",
                "-R",
                FORK_REPO,
                "--base",
                DEFAULT_BRANCH,
                "--head",
                self.branch,
                "--title",
                commit_subject(self.tag),
                "--body",
                body,
            )
        ).stdout.strip()
        match = re.search(r"/pull/([0-9]+)$", url)
        if not match:
            raise BotError("number of the new pull request not found in {!r}.".format(url))
        log("Opened {}".format(url))
        return int(match.group(1))

    # 8. Pull requests of older versions.

    def close_superseded(self, open_prs, number):
        for pr in open_prs:
            branch = pr.get("headRefName") or ""
            version = version_of(branch, BRANCH_RE)
            if (
                pr.get("isCrossRepository") is not False
                or not is_robot(pr)
                or version is None
                or version >= self.version
            ):
                continue
            old = pr["number"]
            commits = self.tsv(
                "gh",
                "api",
                "repos/{}/pulls/{}/commits".format(FORK_REPO, old),
                "--paginate",
                "--jq",
                ".[] | [.commit.author.email, .commit.committer.name, .commit.committer.email]"
                " | @tsv",
            )
            robot_only = (
                bool(commits) and all(len(c) == 3 for c in commits) and self.robot_only(commits)
            )
            self.call(
                (
                    "gh",
                    "pr",
                    "close",
                    str(old),
                    "-R",
                    FORK_REPO,
                    "--comment",
                    "Superseded by #{}.".format(number),
                )
            )
            if robot_only:
                self.call(
                    (
                        "gh",
                        "api",
                        "-X",
                        "DELETE",
                        "repos/{}/git/refs/heads/{}".format(FORK_REPO, branch),
                    )
                )
                log("Closed PR #{} ({}), branch deleted.".format(old, branch))
            else:
                warning(
                    "closed PR #{} ({}): branch kept, it has commits not made by the bot.".format(
                        old, branch
                    )
                )

    # 9-10. Guard and failures.

    def failed_checks(self, sha):
        runs = self.tsv(
            "gh",
            "api",
            "repos/{}/commits/{}/check-runs?per_page=100".format(FORK_REPO, sha),
            "--paginate",
            "--jq",
            '.check_runs[] | [.id, .name, .status, (.conclusion // "")] | @tsv',
        )
        latest = {}
        for fields in runs:
            if len(fields) < 3 or not fields[0].isdigit():
                continue
            run_id, name, status = int(fields[0]), fields[1], fields[2]
            conclusion = fields[3] if len(fields) > 3 else ""
            if name in REQUIRED_CHECKS and (name not in latest or run_id > latest[name][0]):
                latest[name] = (run_id, status, conclusion)
        return [
            name
            for name in REQUIRED_CHECKS
            if name in latest
            and latest[name][1] == "completed"
            and latest[name][2] in FAILED_CONCLUSIONS
        ]

    def guard(self, number):
        result = self.call(
            ("bash", GUARD, FORK_REPO, str(number), APP_SLUG) + REQUIRED_CHECKS,
            check=False,
            capture=False,
        )
        reasons = []
        if result.returncode != 0:
            reasons.append("the auto-merge guard failed (exit code {})".format(result.returncode))
        view = self.gh_json(
            "pr",
            "view",
            str(number),
            "-R",
            FORK_REPO,
            "--json",
            "state,headRefOid,autoMergeRequest",
        )
        head = view.get("headRefOid") or ""
        if not SHA_RE.match(head):
            raise BotError("head commit of PR #{} not found.".format(number))
        failed = []
        if view.get("state") == "OPEN":
            failed = self.failed_checks(head)
            # With auto-merge enabled, the guard handles a red required check
            # itself: one rerun, or a rebase, then exit code 1 if it stays red.
            # Right after its rerun the old failure may still be read here.
            if failed and view.get("autoMergeRequest") is None:
                reasons.append(
                    "required check(s) failed on {}: {}".format(
                        head[:12], ", ".join("`{}`".format(name) for name in failed)
                    )
                )
        if not reasons:
            return 0
        summary = "; ".join(reasons)
        self.report_failure(number, head, summary, BUILD_CHECK in failed)
        raise BotError("PR #{} ({}): {}.".format(number, self.tag, summary))

    def report_failure(self, number, head, summary, build_failed):
        """Comment on the pull request once per head commit and kind of failure.

        The issue in the library is opened (or commented) only when
        build_steami32 is red on the head: the other failures (API, rebase,
        ruff, tools/verifygitlog.py...) are not caused by the release. A head
        already reported for another failure is reported again, with the issue,
        when its build turns red; a head reported for its build is not
        reported again for another failure.
        """
        marker = FAILURE_MARKER.format(sha=head)
        build_marker = BUILD_FAILURE_MARKER.format(sha=head)
        comments = self.comment_bodies(number)
        if build_failed and build_marker in comments:
            log("Build failure on {} already reported on PR #{}.".format(head[:12], number))
            return
        if not build_failed and marker in comments:
            log("Failure on {} already reported on PR #{}.".format(head[:12], number))
            return
        run_url = self.env.get("RUN_URL") or "(run URL unknown)"
        pr_url = "https://github.com/{}/pull/{}".format(FORK_REPO, number)
        if build_failed:
            issue_url = self.report_issue(pr_url, run_url, summary)
            details = (
                "- Bot run: {}\n- Reported in {}\n\n"
                "The pull request stays open. Fix the cause (for a firmware that no "
                "longer fits in the flash, in micropython-steami-lib), or close it to "
                "refuse this version.".format(run_url, issue_url)
            )
        else:
            details = (
                "- Bot run: {}\n\n"
                "The pull request stays open. Fix the cause, or close it to refuse this "
                "version.".format(run_url)
            )
        self.call(
            (
                "gh",
                "pr",
                "comment",
                str(number),
                "-R",
                FORK_REPO,
                "--body",
                "{}\nThe bot could not get this pull request merged: {}.\n\n{}".format(
                    marker + ("\n" + build_marker if build_failed else ""), summary, details
                ),
            )
        )

    def report_issue(self, pr_url, run_url, summary):
        title = ISSUE_TITLE.format(tag=self.tag)
        body = (
            "The STEAM32_WB55RG firmware of the steamicc/micropython-steami fork fails with "
            "micropython-steami-lib {tag}: {summary}.\n\n"
            "- Fork pull request: {pr}\n- Bot run: {run}\n\n"
            "`build_steami32` builds the firmware with this release frozen in and is red "
            "on the fork pull request: see its log. When the firmware no longer fits in "
            "the flash, reduce the size of the frozen modules, then publish a new "
            "release.\n\n"
            "Reported by the `suivre-micropython-steami-lib` bot of steamicc/micropython-steami."
        ).format(tag=self.tag, summary=summary, pr=pr_url, run=run_url)
        # Token of the library, issues only: never used for anything else.
        env = dict(self.env)
        env["GH_TOKEN"] = self.lib_token
        issues = self.tsv(
            "gh",
            "api",
            "repos/{}/issues?state=open&per_page=100".format(LIB_REPO),
            "--paginate",
            "--jq",
            ".[] | select(.pull_request == null) | [.number, .title] | @tsv",
            env=env,
        )
        for fields in issues:
            if len(fields) == 2 and fields[1] == title and fields[0].isdigit():
                self.call(
                    ("gh", "issue", "comment", fields[0], "-R", LIB_REPO, "--body", body),
                    env=env,
                )
                return "{}/issues/{}".format(LIB_URL, fields[0])
        url = self.call(
            ("gh", "issue", "create", "-R", LIB_REPO, "--title", title, "--body", body),
            env=env,
        ).stdout.strip()
        return url or LIB_URL + "/issues"

    # Whole run.

    def run(self):
        self.check_identity()
        self.read_release()
        self.read_pinned()
        status = self.compare()
        log(
            "Latest release {} ({}), pinned commit {}: {}.".format(
                self.tag, self.tag_sha[:12], self.pinned[:12], status
            )
        )
        if status in ("identical", "behind"):
            notice(
                "{} already pins {} or a later commit: nothing to do.".format(
                    SUBMODULE_PATH, self.tag
                )
            )
            return 0
        if status == "diverged":
            warning(
                "the pinned commit {} and {} have diverged: not updated automatically, "
                "pin the submodule by hand.".format(self.pinned[:12], self.tag)
            )
            return 0
        if status != "ahead":
            raise BotError("unexpected comparison status {!r}.".format(status))

        open_prs = self.open_prs()
        for pr in open_prs:
            files = [f.get("path") for f in pr.get("files") or []]
            if not is_robot(pr) and SUBMODULE_PATH in files:
                warning(
                    "PR #{} by {} already changes {}: left to humans.".format(
                        pr.get("number"), (pr.get("author") or {}).get("login"), SUBMODULE_PATH
                    )
                )
                return 0

        number = self.pull_request()
        if number is None:
            return 0
        self.close_superseded(open_prs, number)
        return self.guard(number)


def main(runner=None, env=None):
    bot = Bot(runner or Runner(), os.environ if env is None else env)
    try:
        return bot.run()
    except BotError as error:
        log("::error::" + str(error))
        return 1


if __name__ == "__main__":
    sys.exit(main())
