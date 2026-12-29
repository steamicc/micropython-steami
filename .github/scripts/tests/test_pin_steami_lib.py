"""Tests of pin_steami_lib.sh and of .github/epinglages.json.

The script runs with the real git in a small repository, but gh and
`git ls-remote` are replaced by fake commands.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / ".github/scripts/pin_steami_lib.sh"
CONFIG = json.loads((ROOT / ".github/epinglages.json").read_text())
SUBMODULE = "lib/micropython-steami-lib"
PINNED, TAG_OBJECT, LATEST = "a" * 40, "b" * 40, "c" * 40

FAKE_GH = """#!/bin/bash
case "$*" in
*releases/latest*) echo "$LATEST_TAG" ;;
*compare*) [ "$STATUS" ] || { echo "gh: $ERROR" >&2; exit 1; }; echo "$STATUS" ;;
"pr list"*) echo "$PRS" ;;
*) exit 9 ;;
esac
"""
FAKE_GIT = """#!/bin/bash
[ "$1" = ls-remote ] || exec {git} "$@"
printf '%s\\trefs/tags/%s\\n' {pinned} "$PINNED_TAG" {tag} v0.10.0 {latest} 'v0.10.0^{{}}'
"""


@pytest.fixture
def run(tmp_path):
    git = shutil.which("git")
    commands = tmp_path / "bin"
    commands.mkdir()
    fakes = {
        "gh": FAKE_GH,
        "git": FAKE_GIT.format(git=git, pinned=PINNED, tag=TAG_OBJECT, latest=LATEST),
    }
    for name, text in fakes.items():
        (commands / name).write_text(text)
        (commands / name).chmod(0o755)
    repo = tmp_path / "repo"
    (repo / SUBMODULE).mkdir(parents=True)

    def call(*args):
        return subprocess.check_output([git, *args], cwd=str(repo), universal_newlines=True)

    call("init", "--quiet")
    call("update-index", "--add", "--cacheinfo", "160000,{},{}".format(PINNED, SUBMODULE))
    call("-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "--quiet", "-m", "t")

    def script(command, **env):
        env = {
            "LATEST_TAG": "v0.10.0",
            "PINNED_TAG": "v0.9.0",
            "STATUS": "ahead",
            "PRS": "[]",
            "EPINGLAGE_VERSION": "v0.10.0",
            "EPINGLAGE_NOTE": str(tmp_path / "note"),
            **env,
        }
        env = {**os.environ, "PATH": "{}:{}".format(commands, os.environ["PATH"]), **env}
        result = subprocess.run(
            ["bash", str(SCRIPT), command],
            cwd=str(repo),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        # The action stages everything after the script.
        call("add", "-A")
        return result, call("ls-files", "-s", SUBMODULE).split()[1]

    return script


def versions(result):
    assert result.returncode == 0, result.stderr
    read = json.loads(result.stdout)
    return read["ancienne"], read["nouvelle"]


@pytest.mark.parametrize("status", ["ahead", "diverged"])
def test_check_proposes_the_latest_release(run, status):
    assert versions(run("check", STATUS=status)[0]) == ("v0.9.0", "v0.10.0")


@pytest.mark.parametrize("status", ["behind", "identical"])
def test_check_never_steps_back(run, status):
    assert versions(run("check", STATUS=status)[0]) == ("v0.9.0", "v0.9.0")


def test_check_names_an_untagged_commit_by_its_sha(run):
    result = run("check", PINNED_TAG="", STATUS="", ERROR="Not Found (HTTP 404)")[0]
    assert versions(result) == (PINNED[:12], "v0.10.0")


@pytest.mark.parametrize(
    "env",
    [
        {"STATUS": "", "ERROR": "Server Error (HTTP 502)"},
        {"STATUS": "something-new"},
        {"LATEST_TAG": "nightly"},
    ],
)
def test_check_fails_when_the_state_cannot_be_read(run, env):
    result = run("check", **env)[0]
    assert result.returncode != 0 and result.stdout == ""


def test_apply_moves_the_submodule_to_the_commit_of_the_tag(run, tmp_path):
    result, commit = run("apply")
    assert result.returncode == 0, result.stderr
    assert commit == LATEST
    assert "compare/{}...v0.10.0".format(PINNED) in (tmp_path / "note").read_text()


@pytest.mark.parametrize(
    "env, message",
    [
        ({"STATUS": "diverged"}, "by hand"),
        ({"STATUS": "", "ERROR": "Not Found (HTTP 404)"}, "unknown"),
        ({"EPINGLAGE_VERSION": "v0.11.0"}, "not found"),
        (
            {
                "PRS": json.dumps(
                    [{"number": 7, "headRefName": "x", "files": [{"path": SUBMODULE}]}]
                )
            },
            "#7",
        ),
    ],
)
def test_apply_leaves_doubtful_cases_to_humans(run, env, message):
    result, commit = run("apply", **env)
    assert result.returncode != 0 and message in result.stderr
    assert commit == PINNED


def test_apply_ignores_its_own_pull_request(run):
    own = [{"number": 7, "headRefName": "chore/epinglages", "files": [{"path": SUBMODULE}]}]
    assert run("apply", PRS=json.dumps(own))[1] == LATEST


def test_commit_message_passes_verifygitlog(tmp_path):
    title = CONFIG["titre"].replace("{resume}", "steami-lib v0.100.100")
    assert len(title + " (#1000)") <= 72
    author = "{nom} <{courriel}>".format(**CONFIG["identite"])
    assert CONFIG["signature"] and "noreply" not in author
    message = tmp_path / "message"
    message.write_text(
        "{}\n\n- steami-lib: v0.99.0 -> v0.100.100\n\nSigned-off-by: {}\n".format(title, author)
    )
    command = [sys.executable, str(ROOT / "tools/verifygitlog.py"), "--check-file", str(message)]
    assert subprocess.call(command) == 0


def test_each_check_is_a_job_run_on_pull_requests():
    for check, name in CONFIG["checks"].items():
        workflow = (ROOT / ".github/workflows" / name).read_text()
        assert re.search(r"^  {}:$".format(re.escape(check)), workflow, re.MULTILINE), check
        assert "pull_request" in workflow
