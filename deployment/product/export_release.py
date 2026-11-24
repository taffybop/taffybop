"""Export a reviewable source snapshot; never push, provision or copy runtime data."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re


FRONTEND_ROOT_FILES = {
    "package.json", "package-lock.json", "tsconfig.json", "vite.static.config.ts",
    "postcss.config.mjs", "eslint.config.mjs", "next.config.ts", "vite.config.ts",
}
PUBLIC_FILES = {
    "pdf.worker.min.mjs", "icon.svg", "og-knowledge.svg", "og.png",
    "taffybop-logo.png", "og-taffybop.png", "og-v2.png",
    "samples/customer-support-handbook.pdf",
}
DEPLOY_FILES = {
    "Dockerfile", "Dockerfile.dockerignore", "requirements.lock", "requirements.in",
    "nginx.conf.template", "container_smoke.py", "backup_deletions.py",
    "render-staging.proposal.yaml", "export_release.py", "HOSTED-STAGING.md", "README.md",
}
CODE_SUFFIXES = {".py", ".sql", ".tsx", ".ts", ".mts", ".mjs", ".css", ".html"}
SECRET_MARKERS = re.compile(
    rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|"
    rb"(?:postgres(?:ql)?://)[^\s'\"]+:[^\s'\"]+@|"
    rb"(?:AKIA|ASIA)[A-Z0-9]{16}|sk-proj-[A-Za-z0-9_-]{20,}"
)
SECRET_ASSIGNMENT = re.compile(
    rb'''(?im)\b([a-z0-9_-]*(?:api[_-]?key|client[_-]?secret|session[_-]?secret|secret[_-]?access[_-]?key|password|passwd|secret))["']?\s*[:=]\s*["']([^"'\r\n]{8,})["']'''
)
PLACEHOLDER_VALUE = re.compile(
    rb"(?i)^(?:synthetic[-_].*|example[-_].*|replace[-_].*|your[-_].*|\$\{[A-Z0-9_]+\}|<[^<>]+>)$"
)


def possible_secret(body: bytes) -> bool:
    # A lightweight pattern screen, not proof that source is secret-free.
    # The release operator must also compare against known private values.
    return bool(SECRET_MARKERS.search(body)) or any(
        not PLACEHOLDER_VALUE.fullmatch(match.group(2))
        for match in SECRET_ASSIGNMENT.finditer(body)
    )


def selected(relative: Path) -> bool:
    parts = relative.parts
    if any(p.startswith(".") or p in {"node_modules", "__pycache__", "dist", "dist-static"}
           for p in parts):
        return False
    if parts[0] == "app":
        return relative.suffix in {".py", ".sql"}
    if parts[0] == "frontend":
        if len(parts) == 2:
            return parts[1] in FRONTEND_ROOT_FILES
        if parts[1] == "public":
            return Path(*parts[2:]).as_posix() in PUBLIC_FILES
        return parts[1] in {"app", "lib", "static", "tools", "worker"} and relative.suffix in CODE_SUFFIXES
    return len(parts) == 3 and parts[:2] == ("deployment", "product") and parts[2] in DEPLOY_FILES


def export(root: Path, destination: Path) -> dict:
    root = root.resolve(strict=True)
    destination = destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise ValueError("Use a new empty release destination; existing files are never replaced")
    files = []
    for directory in (root / "app", root / "frontend", root / "deployment/product"):
        if (directory.is_symlink() or not directory.is_dir()
                or directory.resolve() != directory or not directory.resolve().is_relative_to(root)):
            raise ValueError("Release source roots must be ordinary in-tree directories")
        # Walk only known roots; prune generated/private trees before descending.
        for base, directories, names in os.walk(directory, followlinks=False):
            directories[:] = [d for d in directories if not d.startswith(".")
                              and d not in {"node_modules", "__pycache__", "dist", "dist-static"}
                              and not (Path(base) / d).is_symlink()]
            for name in names:
                path = Path(base) / name
                relative = path.relative_to(root)
                if selected(relative):
                    if path.is_symlink() or not path.is_file():
                        raise ValueError("Selected source must be a regular file")
                    body = path.read_bytes()
                    if possible_secret(body):
                        raise ValueError(f"Review possible credential material in {relative}")
                    files.append((relative, body))
    required = {"app/product/hosted_staging.py", "frontend/package-lock.json",
                "deployment/product/Dockerfile", "deployment/product/Dockerfile.dockerignore",
                "deployment/product/nginx.conf.template"}
    if not required.issubset({p.as_posix() for p, _ in files}):
        raise ValueError("Release source is incomplete")
    manifest = {p.as_posix(): {"sha256": sha256(b).hexdigest(), "bytes": len(b)}
                for p, b in sorted(files)}
    result = {"version": 1, "files": manifest, "source_allowlist_applied": True,
              "secret_pattern_screen_passed": True, "known_secret_comparison_required": True,
              "source_set_sha256": sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()}
    destination.parent.mkdir(parents=True, exist_ok=True)
    # mkdir is exclusive even if a different process creates the destination
    # after the preflight check. Never rename over an existing empty directory.
    destination.mkdir(mode=0o700)
    for relative, body in files:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with target.open("xb") as output:
            output.write(body)
    # Dedicated build context: do not depend on the dirty checkout's Git index.
    with (destination / ".dockerignore").open("xb") as output:
        output.write((destination / "deployment/product/Dockerfile.dockerignore").read_bytes())
    # Completion marker is last. On interruption leave the incomplete snapshot
    # for inspection, without deleting files another process might have added.
    with (destination / "release-manifest.json").open("x") as output:
        output.write(json.dumps(result, indent=2) + "\n")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--destination", required=True, type=Path)
    args = parser.parse_args()
    result = export(Path(__file__).resolve().parents[2], args.destination)
    print(json.dumps({"source_files": len(result["files"]),
                      "source_set_sha256": result["source_set_sha256"],
                      "destination": str(args.destination)}))
