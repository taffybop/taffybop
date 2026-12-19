"""Recreate a reviewed TaffyBop build context from an offline Git clone.

Supply a commit and source-set digest from an independent review. The local
origin tracking ref is evidence of a prior fetch, not proof of the server's
current state. No checkout code, Git filters, credential helpers or hooks run.
The original release review must cover the pattern screen and credential check.
"""

from __future__ import annotations

import argparse
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


ORIGIN = "https://github.com/taffybop/taffybop.git"
MANIFEST = "release-manifest.json"
METADATA = {
    "AGENTS.md", "README.md", MANIFEST,
    "deployment/cloud-run/git_release.py", "deployment/cloud-run/web-access.json",
}
REQUIRED = {
    ".dockerignore", "app/product/cloud_run_launcher.py", "frontend/package-lock.json",
    "deployment/product/requirements.lock", "deployment/cloud-run/Dockerfile",
    "deployment/cloud-run/Dockerfile.dockerignore",
}
MAX_FILE = 16 * 1024**2
MAX_TOTAL = 128 * 1024**2


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def git(repo, *args, data=None):
    # Use only local plumbing. No inherited Git dir, index, configuration,
    # tracing, replacement objects, optional writes or lazy network fetches.
    env = {
        "PATH": os.environ["PATH"], "LC_ALL": "C", "GIT_ALLOW_PROTOCOL": "",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0",
    }
    result = subprocess.run(
        ["git", "--no-replace-objects", "-c", "core.fsmonitor=",
         "-c", "core.hooksPath=" + os.devnull, *args],
        cwd=repo, env=env, input=data or b"", capture_output=True, timeout=60,
    )
    require(result.returncode == 0, "Git verification failed at " + args[0])
    return result.stdout


def verify_refs(repo, branch, commit):
    db = repo / ".git"
    require(db.is_dir() and not db.is_symlink() and not (db / "commondir").exists()
            and not (db / "info/grafts").exists() and not (db / "objects/info/alternates").exists()
            and not any((db / "objects/pack").glob("*.promisor")), "Expected a standalone clone")
    require(not git(repo, "for-each-ref", "--format=%(refname)", "refs/replace/"),
            "Replacement refs are not allowed")
    expected = (ORIGIN + "\n").encode()
    require(git(repo, "config", "--get-all", "remote.origin.url") == expected
            and git(repo, "remote", "get-url", "--all", "origin") == expected,
            "Expected the exact TaffyBop origin")
    require(git(repo, "symbolic-ref", "HEAD") == ("refs/heads/" + branch + "\n").encode(),
            "Wrong checked-out release branch")
    for ref in ("HEAD", "refs/remotes/origin/" + branch):
        require(git(repo, "rev-parse", "--verify", ref + "^{commit}") == (commit + "\n").encode(),
                "Commit differs from HEAD or the local origin tracking ref")


def inventory(repo, commit):
    tree = {}
    total = 0
    for row in git(repo, "ls-tree", "-rlz", "--full-tree", commit).split(b"\0")[:-1]:
        meta, name = row.split(b"\t", 1)
        mode, kind, oid, size = meta.split()
        key = name.decode("ascii")
        require(mode in (b"100644", b"100755") and kind == b"blob"
                and re.fullmatch(rb"[0-9a-f]{40}", oid), "Unexpected Git object or file mode")
        require(key in METADATA or key == ".dockerignore"
                or re.fullmatch(r"(?:app|frontend|deployment)(?:/[A-Za-z0-9_-][A-Za-z0-9_.-]*)+", key),
                "Unapproved path in release tree")
        total += int(size)
        require(int(size) <= MAX_FILE and total <= MAX_TOTAL and len(tree) < 4096,
                "Oversized Git release")
        tree[key] = mode, oid, int(size)
    require(len(tree) == len({key.casefold() for key in tree}) and MANIFEST in tree
            and REQUIRED <= tree.keys(), "Missing or ambiguous release files")
    return tree


def blobs(repo, tree):
    # Batch by object ID with no worktree conversions, archive substitutions,
    # export-ignore rules or submodule traversal.
    request = b"".join(oid + b"\n" for _, oid, _ in tree.values())
    stream = BytesIO(git(repo, "cat-file", "--batch", data=request))
    result = {}
    for key, (_, oid, size) in tree.items():
        require(stream.readline().split() == [oid, b"blob", str(size).encode()], "Wrong blob header")
        result[key] = stream.read(size)
        require(len(result[key]) == size and stream.read(1) == b"\n", "Incomplete Git blob")
    require(not stream.read(1), "Unexpected extra Git data")
    return result


def clean(repo, tree, contents):
    expected = {mode + b" " + oid + b" 0\t" + key.encode() for key, (mode, oid, _) in tree.items()}
    require(set(git(repo, "ls-files", "--stage", "-z").split(b"\0")[:-1]) == expected,
            "Index differs from the reviewed tree")
    require(all(row.startswith(b"H ") for row in git(repo, "ls-files", "-v", "-z").split(b"\0")[:-1]),
            "Skipped or hidden index entries")
    # Compare raw bytes, including metadata. Ignore no untracked files, even
    # when a local excludes file or stale index cache would hide them.
    pending = [repo]
    seen = set()
    while pending:
        for path in pending.pop().iterdir():
            if path == repo / ".git":
                continue
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
                continue
            key = path.relative_to(repo).as_posix()
            require(key in tree and stat.S_ISREG(info.st_mode) and info.st_size == tree[key][2]
                    and bool(info.st_mode & stat.S_IXUSR) == (tree[key][0] == b"100755")
                    and path.read_bytes() == contents[key], "Untracked or modified checkout entry")
            seen.add(key)
    require(seen == tree.keys(), "Incomplete checkout")


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "Duplicate manifest key")
    return obj


def reviewed(contents, pin):
    manifest = json.loads(contents[MANIFEST], object_pairs_hook=unique)
    files = {key: sha256(value).hexdigest() for key, value in contents.items() if key not in METADATA}
    require(set(manifest) == {"files", "source_set_sha256", "secret_pattern_screen_passed",
                              "known_secret_comparison_required"}
            and manifest["files"] == files and manifest["secret_pattern_screen_passed"] is True
            and manifest["known_secret_comparison_required"] is True
            and manifest["source_set_sha256"] == pin == sha256(json.dumps(files, sort_keys=True).encode()).hexdigest(),
            "Build inventory, review flags or independent source digest mismatch")
    require(contents[".dockerignore"] == contents["deployment/cloud-run/Dockerfile.dockerignore"],
            "Docker context rules differ")
    return files


def freeze(path, data):
    with path.open("xb") as output:
        output.write(data)
        output.flush()
        os.fchmod(output.fileno(), 0o400)
        os.fsync(output.fileno())
    require(path.read_bytes() == data, "Snapshot read-back failed")


def export(repo, branch, commit, source_sha256, destination):
    require(re.fullmatch(r"codex/cloud-run-release-[A-Za-z0-9_-]+", branch)
            and re.fullmatch(r"[0-9a-f]{40}", commit)
            and re.fullmatch(r"[0-9a-f]{64}", source_sha256), "Invalid release branch or pins")
    repo = repo.resolve(strict=True)
    require(destination.name not in ("", ".", ".."), "Choose a new destination")
    destination = destination.parent.resolve(strict=True) / destination.name
    marker = destination.with_name(destination.name + ".manifest.json")
    require(repo != destination and repo not in destination.parents
            and all(not p.exists() and not p.is_symlink() for p in (destination, marker)),
            "Choose a new context outside the clone with a new adjacent manifest")
    verify_refs(repo, branch, commit)
    tree = inventory(repo, commit)
    contents = blobs(repo, tree)
    files = reviewed(contents, source_sha256)
    clean(repo, tree, contents)
    verify_refs(repo, branch, commit)

    # Never overwrite an existing context. Only the last completion marker
    # makes this snapshot eligible for use by the independent image verifier.
    destination.mkdir(mode=0o700)
    for key in files:
        target = destination / key
        target.parent.mkdir(parents=True, exist_ok=True)
        freeze(target, contents[key])
    for path in destination.rglob("*"):
        if path.is_dir():
            path.chmod(0o500)
    destination.chmod(0o500)
    freeze(marker, contents[MANIFEST])
    return {"branch": branch, "commit": commit, "source_set_sha256": source_sha256,
            "source_files": len(files), "offline": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--source-sha256", required=True)
    parser.add_argument("--destination", required=True, type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(export(**vars(args)), sort_keys=True))
    except ValueError as exc:
        print("Release rejected:", exc, file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError, TypeError, KeyError):
        print("Release rejected. Check the clone, Git objects and destination.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
