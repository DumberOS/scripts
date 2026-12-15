#!/usr/bin/env python3

from __future__ import annotations

import argparse
import re
import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Project:
    path: str
    name: str
    remote: str
    revision: str
    dest_branch: str | None


@dataclass(frozen=True)
class UpstreamSpec:
    url: str
    fetch_ref: str


THIRD_PARTY = {
    "device/phh/treble": UpstreamSpec(
        "https://github.com/TrebleDroid/device_phh_treble.git", "android-14.0",
    ),
    "vendor/hardware_overlay": UpstreamSpec(
        "https://github.com/TrebleDroid/vendor_hardware_overlay.git", "pie",
    ),
    "vendor/gapps": UpstreamSpec(
        "https://gitlab.com/MindTheGapps/vendor_gapps.git", "upsilon",
    ),
    "vendor/partner_gms": UpstreamSpec(
        "https://github.com/lineageos4microg/android_vendor_partner_gms", "master",
    ),
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Merge DumberOS forks using the checked-out LineageOS manifest in android/.",
        epilog="Sync android/ to the desired LineageOS release before running this tool.",
    )
    parser.add_argument(
        "--manifest",
        default=".repo/manifests/default.xml",
        help="Manifest used to discover DumberOS projects (default: %(default)s).",
    )
    parser.add_argument(
        "--project",
        action="append",
        default=[],
        metavar="PATH",
        help="Only process the given project path. Can be passed multiple times.",
    )
    parser.add_argument(
        "--lineage-aosp-only",
        action="store_true",
        help="Limit merges to LineageOS and AOSP projects listed in android/default.xml.",
    )
    parser.add_argument(
        "--remote-name",
        default="upstream",
        help="Git remote name used for upstream fetches (default: %(default)s).",
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow merges in repos with tracked local changes.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check local state and preview commands without fetching or changing checkouts.",
    )
    parser.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop after the first repo failure instead of continuing.",
    )
    parser.add_argument(
        "--push",
        action="store_true",
        help="Push each successfully merged branch to the github remote.",
    )
    parser.add_argument(
        "--push-remote",
        default="github",
        help="Remote used for --push (default: %(default)s).",
    )
    return parser.parse_args()


def parse_manifest(manifest_path: Path) -> dict[str, Project]:
    """Resolve the default, remote and per-project revisions across repo includes."""
    root = manifest_path.parent

    def entries(path: Path):
        for element in ET.parse(path).getroot():
            if element.tag == "include":
                yield from entries(root / element.attrib["name"])
            else:
                yield element

    elements = list(entries(manifest_path))
    default = next((e for e in elements if e.tag == "default"), None)
    if default is None:
        raise ValueError(f"{manifest_path} is missing <default>")
    remotes = {e.attrib["name"]: e for e in elements if e.tag == "remote"}
    projects = {}
    for element in elements:
        if element.tag != "project":
            continue
        name = element.attrib["name"]
        path = element.get("path", name)
        remote = element.get("remote", default.attrib["remote"])
        revision = (
            element.get("revision") or remotes[remote].get("revision") or default.get("revision")
        )
        if not revision or path in projects:
            raise ValueError(f"{manifest_path}: missing revision or duplicate path for {path}")
        projects[path] = Project(path, name, remote, revision, element.get("dest-branch"))
    return projects


def resolve_upstream(
    path: str, lineage: dict[str, Project], lineage_aosp_only: bool
) -> UpstreamSpec | None:
    project = lineage.get(path)
    if project is None:
        return None if lineage_aosp_only else THIRD_PARTY.get(path)
    if project.remote == "github" and project.name.startswith("LineageOS/"):
        url = f"https://github.com/{project.name}.git"
    elif project.remote == "aosp" or project.remote.startswith("aosp-"):
        url = f"https://android.googlesource.com/{project.name}"
    else:
        return None
    return UpstreamSpec(url, project.revision)


def target_branch(project: Project) -> str:
    # repo sync checks out revision. dest-branch only determines the destination
    # when the checkout is pinned to a commit or tag.
    branch = project.revision
    if branch.startswith("refs/tags/") or re.fullmatch(r"[a-fA-F0-9]{40}", branch):
        if not project.dest_branch or project.dest_branch.startswith("refs/tags/"):
            raise ValueError(f"{project.path}: no destination branch for {branch}")
        branch = project.dest_branch
    return branch.removeprefix("refs/heads/")


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "--no-optional-locks", *args], cwd=repo, text=True
    ).strip()


def is_ancestor(repo: Path, older: str, newer: str) -> bool:
    result = subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], cwd=repo)
    if result.returncode not in (0, 1):
        result.check_returncode()
    return result.returncode == 0


def check_checkout(repo: Path, branch: str, allow_dirty: bool) -> tuple[str, list[str]]:
    """Return the destination ref and any switch needed to put it on a branch."""
    if not (repo / ".git").exists():
        raise RuntimeError("not a git checkout")
    gitdir = Path(git(repo, "rev-parse", "--absolute-git-dir"))
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-apply", "rebase-merge"):
        if (gitdir / marker).exists():
            raise RuntimeError(f"unfinished Git operation ({marker})")
    if git(repo, "ls-files", "-u"):
        raise RuntimeError("unresolved conflicts")
    if not allow_dirty and git(repo, "status", "--porcelain", "-uno", "--ignore-submodules=all"):
        raise RuntimeError("tracked local changes present")
    current = git(repo, "branch", "--show-current")
    if current == branch:
        return "HEAD", []
    if current:
        raise RuntimeError(f"on {current}, expected {branch} or a detached HEAD")
    target = f"refs/heads/{branch}"
    if target in git(repo, "for-each-ref", "--format=%(refname)", target).splitlines():
        if not is_ancestor(repo, "HEAD", target):
            raise RuntimeError(f"{branch} does not contain detached HEAD")
        return target, ["switch", branch]
    tracking = f"refs/remotes/github/{branch}"
    remote_tip = git(repo, "for-each-ref", "--format=%(objectname)", tracking)
    if remote_tip == git(repo, "rev-parse", "HEAD"):
        return "HEAD", ["switch", "-c", branch, "--track", f"github/{branch}"]
    # Keep detached local commits, even if the remote-tracking ref is older.
    return "HEAD", ["switch", "-c", branch, "HEAD"]


def merge_project(
    root: Path, project: Project, upstream: UpstreamSpec, args: argparse.Namespace
) -> str:
    repo = root / project.path
    branch = target_branch(project)
    remote = args.remote_name
    print(f"\n==> {project.path} [{branch}] <- {upstream.url} {upstream.fetch_ref}")
    destination, switch = check_checkout(repo, branch, args.allow_dirty)

    def run(*cmd: str) -> None:
        print("$", shlex.join(["git", *cmd]), flush=True)
        if not args.dry_run:
            subprocess.run(["git", *cmd], cwd=repo, check=True)

    if remote in git(repo, "remote").splitlines():
        if git(repo, "remote", "get-url", remote) != upstream.url:
            run("remote", "set-url", remote, upstream.url)
    else:
        run("remote", "add", remote, upstream.url)
    run("fetch", "--no-tags", remote, upstream.fetch_ref)
    if args.dry_run:
        if switch:
            run(*switch)
        print("    would merge FETCH_HEAD only if not already contained")
        if args.push:
            print(f"    would push {branch} to {args.push_remote}")
        return "planned"

    sha = git(repo, "rev-parse", "FETCH_HEAD^{commit}")
    contained = is_ancestor(repo, sha, destination)
    # A previous merge may exist on the branch after repo sync detached HEAD.
    if switch and (destination != "HEAD" or not contained or args.push):
        run(*switch)
    if not contained:
        run("merge", "--no-edit", "FETCH_HEAD")
    if args.push:
        run("push", args.push_remote, f"HEAD:refs/heads/{branch}")
    return "already integrated" if contained else "merged"


def main() -> int:
    args = parse_args()
    manifest = Path(args.manifest).resolve()
    root = manifest.parent.parent.parent
    if not (root / ".repo").is_dir():
        raise SystemExit(f"{root} does not look like an Android repo root.")
    if args.remote_name in {"github", "m", args.push_remote}:
        raise SystemExit("Use a separate upstream remote from the repo and push remotes.")

    checkout = parse_manifest(manifest)
    android = checkout.get("android")
    if android and re.fullmatch(r"[a-fA-F0-9]{40}", android.revision):
        if git(root / "android", "rev-parse", "HEAD") != android.revision:
            raise SystemExit("Sync android/ to the pinned manifest revision before merging.")
    projects = {p: v for p, v in checkout.items() if v.name.startswith("DumberOS/")}
    lineage = parse_manifest(root / "android/default.xml")
    selected = set(args.project)
    missing = selected.difference(projects)
    if missing:
        raise SystemExit(f"Unknown DumberOS project path(s): {', '.join(sorted(missing))}")

    counts = Counter()
    failures = []
    for path, project in projects.items():
        if selected and path not in selected:
            continue
        upstream = resolve_upstream(path, lineage, args.lineage_aosp_only)
        if upstream is None:
            print(f"Skipping {path} (no matching upstream in scope)")
            counts["skipped"] += 1
            continue
        try:
            result = merge_project(root, project, upstream, args)
            print(f"    {result}")
            counts[result] += 1
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
            failures.append(f"{path}: {exc}")
            print(f"ERROR: {failures[-1]}", file=sys.stderr)
            if args.fail_fast:
                break

    print("\nSummary")
    for result, count in counts.items():
        print(f"  {result}: {count}")
    print(f"  failed: {len(failures)}")
    for failure in failures:
        print(f"  - {failure}")
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
