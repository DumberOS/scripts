#!/usr/bin/env python3
"""Find likely translation work introduced by local commits or by a given author.

This helper scans a git project, or selected projects in a repo checkout, for:
1. hardcoded UI text added in the selected changes
2. new translatable resources added under default values/ that are still missing
   from localized values-* directories, including resource directories merged by
   an explicit literal resource_dirs list in Android.bp

It is intentionally heuristic-driven. The goal is to surface likely translation
work quickly, not to replace Android Lint.
Soong variables, defaults, dependencies, and conditional resource directories are
not evaluated; resources outside literal lists keep per-directory coverage.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import textwrap
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple


ResourceKey = Tuple[str, str]
ResourceGroup = Tuple[str, ...]
LocaleCoverage = Tuple[Set[str], Dict[ResourceKey, Set[str]]]

DIFF_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
RESOURCE_TAG_RE = re.compile(
    r"<(string|string-array|plurals)\b[^>]*\bname=(['\"])([^'\"]+)\2[^>]*>",
)
XML_HARDCODED_ATTR_RE = re.compile(
    r'''\b(?:android:)?(
        text|title|summary|contentDescription|hint|label|dialogTitle|
        dialogMessage|textOn|textOff|switchTextOn|switchTextOff
    )\s*=\s*"([^"@?][^"]*)"''',
    re.VERBOSE,
)
CODE_UI_LITERAL_RE = re.compile(
    r'''\b(
        setText|setTitle|setSummary|setMessage|setHint|setSubtitle|
        setContentDescription|setTextOn|setTextOff
    )\s*\(\s*"([^"]+)"''',
    re.VERBOSE,
)
TOAST_LITERAL_RE = re.compile(r'\bToast\.makeText\s*\([^,\n]+,\s*"([^"]+)"')


@dataclass
class HardcodedTextFinding:
    path: str
    line_number: int
    detail: str
    commit: Optional[str] = None


@dataclass
class MissingTranslationFinding:
    path: str
    resource_type: str
    name: str
    total_locales: int
    present_locales: int
    missing_examples: List[str]
    res_root: str
    commits: List[str]
    resource_roots: ResourceGroup = ()


@dataclass
class ProjectResult:
    project: str
    scope: str
    scope_desc: str
    commit_count: int
    hardcoded: List[HardcodedTextFinding]
    missing_translations: List[MissingTranslationFinding]


class GitError(RuntimeError):
    pass


def run(
    cmd: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    check: bool = True,
) -> str:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if check and proc.returncode != 0:
        raise GitError(proc.stderr.strip() or "command failed")
    return proc.stdout


def git(project: Path, *args: str, check: bool = True) -> str:
    return run(["git", "-C", str(project), *args], check=check)


def repo_root_for(path: Path) -> Optional[Path]:
    current = path.resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".repo" / "project.list").is_file():
            return candidate
    return None


def git_toplevel_for(path: Path) -> Optional[Path]:
    try:
        top = run(["git", "-C", str(path), "rev-parse", "--show-toplevel"]).strip()
    except GitError:
        return None
    return Path(top)


def project_relpath(project: Path, root: Optional[Path]) -> str:
    if root is None:
        return str(project)
    try:
        return str(project.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(project)


def read_repo_projects(root: Path) -> List[Path]:
    lines = (root / ".repo" / "project.list").read_text(encoding="utf-8").splitlines()
    return [root / line.strip() for line in lines if line.strip()]


def local_only_commit_count(project: Path) -> int:
    output = git(project, "rev-list", "--count", "HEAD", "--not", "--remotes").strip()
    return int(output or "0")


def author_commit_count(project: Path, author: str, base: Optional[str]) -> int:
    args = ["log", "--format=%H", "--no-merges", f"--author={author}"]
    args.append(f"{base}..HEAD" if base else "HEAD")
    return len([line for line in git(project, *args).splitlines() if line.strip()])


def merge_base(project: Path, lhs: str, rhs: str) -> Optional[str]:
    try:
        return git(project, "merge-base", lhs, rhs).strip()
    except GitError:
        return None


def rev_list_count(project: Path, range_expr: str) -> int:
    output = git(project, "rev-list", "--count", range_expr).strip()
    return int(output or "0")


def choose_base(project: Path, explicit_base: Optional[str]) -> Tuple[Optional[str], str]:
    if explicit_base:
        base = merge_base(project, "HEAD", explicit_base)
        if base is None:
            return None, f"could not compute merge-base with {explicit_base}"
        return base, f"merge-base with {explicit_base}"

    try:
        branch = git(project, "symbolic-ref", "--short", "HEAD").strip()
    except GitError:
        branch = ""
    if branch:
        try:
            upstream = git(
                project,
                "rev-parse",
                "--abbrev-ref",
                "--symbolic-full-name",
                "@{upstream}",
            ).strip()
        except GitError:
            upstream = ""
        if upstream:
            base = merge_base(project, "HEAD", upstream)
            if base:
                return base, f"merge-base with {upstream}"

    remote_refs = [
        line.strip()
        for line in git(project, "for-each-ref", "--format=%(refname:short)", "refs/remotes").splitlines()
        if line.strip()
    ]
    best: Optional[Tuple[int, int, str, str]] = None
    for remote_ref in remote_refs:
        base = merge_base(project, "HEAD", remote_ref)
        if base is None:
            continue
        ahead = rev_list_count(project, f"{base}..HEAD")
        behind = rev_list_count(project, f"{base}..{remote_ref}")
        candidate = (behind, ahead, remote_ref, base)
        if best is None or candidate < best:
            best = candidate
    if best is None:
        return None, "no suitable remote ref found"
    _, _, remote_ref, base = best
    return base, f"merge-base with {remote_ref}"


def is_probably_user_facing(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    if stripped.startswith(("@", "?", "{", "}")):
        return False
    if stripped.lower() in {"true", "false"}:
        return False
    return bool(re.search(r"[A-Za-z][A-Za-z0-9 _:/().,'!-]*", stripped))


def short_commit(project: Path, commit: str) -> str:
    return git(project, "rev-parse", "--short", commit).strip()


def first_parent(project: Path, commit: str) -> Optional[str]:
    parents = git(project, "rev-list", "--parents", "-n", "1", commit).split()
    if len(parents) < 2:
        return None
    return parents[1]


def parse_hardcoded_text_diff(
    diff: str,
    *,
    commit: Optional[str] = None,
) -> List[HardcodedTextFinding]:
    findings: List[HardcodedTextFinding] = []
    current_path: Optional[str] = None
    current_line: Optional[int] = None
    current_is_values_file = False

    for raw_line in diff.splitlines():
        if raw_line.startswith("+++ b/"):
            current_path = raw_line[6:]
            current_is_values_file = is_default_values_file(current_path) or is_localized_values_file(current_path)
            continue
        hunk = DIFF_HUNK_RE.match(raw_line)
        if hunk:
            current_line = int(hunk.group(1))
            continue
        if current_path is None or current_line is None:
            continue
        if raw_line.startswith("+") and not raw_line.startswith("+++"):
            added = raw_line[1:]
            if not current_is_values_file:
                if current_path.endswith(".xml"):
                    match = XML_HARDCODED_ATTR_RE.search(added)
                    if match and is_probably_user_facing(match.group(2)):
                        findings.append(
                            HardcodedTextFinding(
                                path=current_path,
                                line_number=current_line,
                                detail=f'{match.group(1)}="{match.group(2).strip()}"',
                                commit=commit,
                            )
                        )
                if current_path.endswith((".java", ".kt")):
                    match = CODE_UI_LITERAL_RE.search(added)
                    if match and is_probably_user_facing(match.group(2)):
                        findings.append(
                            HardcodedTextFinding(
                                path=current_path,
                                line_number=current_line,
                                detail=f'{match.group(1)}("{match.group(2).strip()}")',
                                commit=commit,
                            )
                        )
                    toast_match = TOAST_LITERAL_RE.search(added)
                    if toast_match and is_probably_user_facing(toast_match.group(1)):
                        findings.append(
                            HardcodedTextFinding(
                                path=current_path,
                                line_number=current_line,
                                detail=f'Toast.makeText(..., "{toast_match.group(1).strip()}")',
                                commit=commit,
                            )
                        )
            current_line += 1
        elif raw_line.startswith(" "):
            current_line += 1

    return findings


def analyze_hardcoded_text(project: Path, base: str) -> List[HardcodedTextFinding]:
    diff = git(project, "diff", "--unified=0", "--no-color", f"{base}..HEAD")
    return parse_hardcoded_text_diff(diff)


def commits_by_author(project: Path, author: str, base: Optional[str]) -> List[str]:
    args = ["log", "--format=%H", "--reverse", "--no-merges", f"--author={author}"]
    args.append(f"{base}..HEAD" if base else "HEAD")
    return [line.strip() for line in git(project, *args).splitlines() if line.strip()]


def analyze_hardcoded_text_for_commits(project: Path, commits: Sequence[str]) -> List[HardcodedTextFinding]:
    findings: List[HardcodedTextFinding] = []
    for commit in commits:
        diff = git(project, "show", "--unified=0", "--no-color", "--format=", commit)
        findings.extend(parse_hardcoded_text_diff(diff, commit=short_commit(project, commit)))
    return findings


def is_default_values_file(path: str) -> bool:
    return resource_root_and_values_dir(path)[1] == "values"


def is_localized_values_file(path: str) -> bool:
    values_dir = resource_root_and_values_dir(path)[1]
    return values_dir.startswith("values-")


def resource_root_and_values_dir(path: str) -> Tuple[str, str]:
    parts = Path(path).parts
    for idx in range(len(parts) - 1):
        if parts[idx].startswith("res") and parts[idx + 1].startswith("values"):
            return str(Path(*parts[: idx + 1])), parts[idx + 1]
    return "", ""


def parse_resource_xml(text: str) -> Set[ResourceKey]:
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return parse_resource_xml_fallback(text)

    resources: Set[ResourceKey] = set()
    for node in root:
        tag = node.tag
        if tag not in {"string", "string-array", "plurals"}:
            continue
        name = node.attrib.get("name")
        if not name:
            continue
        if node.attrib.get("translatable") == "false":
            continue
        resources.add((tag, name))
    return resources


def parse_resource_xml_fallback(text: str) -> Set[ResourceKey]:
    resources: Set[ResourceKey] = set()
    for match in RESOURCE_TAG_RE.finditer(text):
        tag = match.group(1)
        full_tag = match.group(0)
        if 'translatable="false"' in full_tag or "translatable='false'" in full_tag:
            continue
        resources.add((tag, match.group(3)))
    return resources


def cat_file_from_ref(project: Path, ref: Optional[str], relpath: str) -> str:
    if not ref:
        return ""
    try:
        return git(project, "show", f"{ref}:{relpath}")
    except GitError:
        return ""


def locale_values_dir(directory: str) -> Optional[str]:
    """Extract the locale, excluding screen size, night mode, and other qualifiers."""
    parts = directory.split("-")
    if parts[0] != "values":
        return None
    index = 1
    # MCC/MNC qualifiers precede the locale in Android resource directory names.
    while index < len(parts) and re.fullmatch(r"mcc\d{3}|mnc\d{1,3}", parts[index]):
        index += 1
    if index == len(parts):
        return None
    language = parts[index]
    if re.fullmatch(r"b\+[a-z]{2,3}(?:\+[A-Za-z0-9]{2,8})*", language):
        return "values-" + language
    if not re.fullmatch(r"[a-z]{2,3}", language) or language == "car":
        return None
    if index + 1 < len(parts) and re.fullmatch(r"r[A-Z]{2}", parts[index + 1]):
        language += "-" + parts[index + 1]
    return "values-" + language


def literal_resource_lists(text: str) -> List[List[str]]:
    """Read unconditional literal resource_dirs lists from Soong resource modules.

    This deliberately does not evaluate Blueprint variables, defaults, filegroups,
    dependencies, or product-specific properties. Unknown layouts retain the
    per-directory heuristic instead of merging unrelated resources project-wide.
    """
    tokens = re.findall(
        r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/|[A-Za-z_]\w*|[^\s]', text, re.S,
    )
    tokens = [token for token in tokens if not token.startswith(("//", "/*"))]
    module_types = {"android_app", "android_library", "android_test", "android_test_helper_app"}
    lists: List[List[str]] = []
    depth = 0
    resource_module = False
    for index, token in enumerate(tokens):
        if token == "{" and depth == 0:
            resource_module = index > 0 and tokens[index - 1] in module_types
        if token in ("{", "["):
            depth += 1
        elif token in ("}", "]"):
            depth -= 1
        elif resource_module and depth == 1 and token == "resource_dirs":
            if tokens[index + 1:index + 3] != [":", "["]:
                continue
            cursor = index + 3
            paths: List[str] = []
            while cursor < len(tokens) and tokens[cursor].startswith('"'):
                paths.append(json.loads(tokens[cursor]))
                cursor += 1
                if cursor < len(tokens) and tokens[cursor] == ",":
                    cursor += 1
                else:
                    break
            if (tokens[cursor:cursor + 1] == ["]"]
                    and tokens[cursor + 1:cursor + 2] in ([","], ["}"])):
                lists.append(paths)
    return lists


def resource_groups(project: Path) -> Dict[str, Set[ResourceGroup]]:
    """Index resource roots merged by each explicit Soong resource_dirs list.

    Keep overlapping modules separate: a translation present only in one app
    must not satisfy a different app that happens to share a resource root.
    """
    groups: Dict[str, Set[ResourceGroup]] = {}
    build_files = git(
        project, "ls-files", "--cached", "--others", "--exclude-standard",
        "--", "Android.bp", "**/Android.bp",
    ).splitlines()
    project = project.resolve()
    for relpath in sorted(set(build_files)):
        build_file = project / relpath
        try:
            text = build_file.read_text(encoding="utf-8")
        except OSError:
            continue
        for paths in literal_resource_lists(text):
            roots = []
            for path in paths:
                if path.startswith(":") or any(char in path for char in "*?[$"):
                    break
                try:
                    roots.append(str((build_file.parent / path).resolve().relative_to(project)))
                except ValueError:
                    break
            else:
                group = tuple(sorted(set(roots)))
                for root in group:
                    groups.setdefault(root, set()).add(group)
    return groups


def build_locale_cache(project: Path, res_root: str) -> LocaleCoverage:
    root = project / res_root
    locales: Set[str] = set()
    coverage: Dict[ResourceKey, Set[str]] = {}
    if not root.is_dir():
        return locales, coverage

    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        qualifier = locale_values_dir(child.name)
        if qualifier is None:
            continue
        locales.add(qualifier)
        # A French night/landscape-only value does not cover French in general.
        if child.name != qualifier:
            continue
        for xml_path in child.glob("*.xml"):
            try:
                text = xml_path.read_text(encoding="utf-8")
            except OSError:
                continue
            for key in parse_resource_xml(text):
                coverage.setdefault(key, set()).add(qualifier)
    return locales, coverage


class TranslationCoverage:
    def __init__(self, project: Path):
        self.project = project
        self.groups = resource_groups(project)
        self.roots: Dict[str, LocaleCoverage] = {}
        self.merged: Dict[ResourceGroup, LocaleCoverage] = {}

    def for_root(self, res_root: str) -> List[Tuple[ResourceGroup, LocaleCoverage]]:
        results = []
        for group in sorted(self.groups.get(res_root, {(res_root,)})):
            if group not in self.merged:
                locales: Set[str] = set()
                coverage: Dict[ResourceKey, Set[str]] = {}
                for root in group:
                    if root not in self.roots:
                        self.roots[root] = build_locale_cache(self.project, root)
                    root_locales, root_coverage = self.roots[root]
                    locales.update(root_locales)
                    for key, translated_locales in root_coverage.items():
                        coverage.setdefault(key, set()).update(translated_locales)
                self.merged[group] = locales, coverage
            results.append((group, self.merged[group]))
        return results

    def missing(
        self, relpath: str, key: ResourceKey, commits: List[str], max_examples: int,
    ) -> List[MissingTranslationFinding]:
        res_root, _ = resource_root_and_values_dir(relpath)
        findings = []
        for group, (locales, coverage) in self.for_root(res_root):
            present = coverage.get(key, set())
            missing = sorted(locales - present)
            if locales and not missing:
                continue
            findings.append(MissingTranslationFinding(
                path=relpath,
                resource_type=key[0],
                name=key[1],
                total_locales=len(locales),
                present_locales=len(present),
                missing_examples=missing[:max_examples],
                res_root=res_root,
                commits=commits,
                resource_roots=group,
            ))
        return findings


def analyze_missing_translations(
    project: Path,
    base: str,
    *,
    max_examples: int,
) -> List[MissingTranslationFinding]:
    changed_files = [
        line.strip()
        for line in git(project, "diff", "--name-only", "--diff-filter=ACMRT", f"{base}..HEAD").splitlines()
        if line.strip()
    ]
    translations = TranslationCoverage(project)
    findings: List[MissingTranslationFinding] = []

    for relpath in changed_files:
        if not is_default_values_file(relpath):
            continue
        base_text = cat_file_from_ref(project, base, relpath)
        try:
            head_text = (project / relpath).read_text(encoding="utf-8")
        except OSError:
            continue
        added_keys = parse_resource_xml(head_text) - parse_resource_xml(base_text)
        if not added_keys:
            continue

        for key in sorted(added_keys):
            findings.extend(translations.missing(relpath, key, [], max_examples))

    return findings


def added_resources_for_commit(project: Path, commit: str) -> Dict[str, Set[ResourceKey]]:
    changed_files = [
        line.strip()
        for line in git(
            project,
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "--diff-filter=ACMRT",
            commit,
        ).splitlines()
        if line.strip()
    ]
    parent = first_parent(project, commit)
    additions: Dict[str, Set[ResourceKey]] = {}

    for relpath in changed_files:
        if not is_default_values_file(relpath):
            continue
        base_text = cat_file_from_ref(project, parent, relpath)
        head_text = cat_file_from_ref(project, commit, relpath)
        added_keys = parse_resource_xml(head_text) - parse_resource_xml(base_text)
        if added_keys:
            additions.setdefault(relpath, set()).update(added_keys)
    return additions


def analyze_missing_translations_for_commits(
    project: Path,
    commits: Sequence[str],
    *,
    max_examples: int,
) -> List[MissingTranslationFinding]:
    translations = TranslationCoverage(project)
    additions: Dict[Tuple[str, str, str], Set[str]] = {}

    for commit in commits:
        short = short_commit(project, commit)
        for relpath, keys in added_resources_for_commit(project, commit).items():
            for resource_type, name in keys:
                additions.setdefault((relpath, resource_type, name), set()).add(short)

    findings: List[MissingTranslationFinding] = []
    for relpath, resource_type, name in sorted(additions):
        findings.extend(translations.missing(
            relpath,
            (resource_type, name),
            sorted(additions[(relpath, resource_type, name)]),
            max_examples,
        ))

    return findings


def analyze_project(project: Path, base: str, base_desc: str, max_examples: int) -> ProjectResult:
    ahead_count = rev_list_count(project, f"{base}..HEAD")
    return ProjectResult(
        project=str(project),
        scope=base,
        scope_desc=base_desc,
        commit_count=ahead_count,
        hardcoded=analyze_hardcoded_text(project, base),
        missing_translations=analyze_missing_translations(project, base, max_examples=max_examples),
    )


def analyze_project_for_author(
    project: Path,
    author: str,
    base: Optional[str],
    max_examples: int,
) -> ProjectResult:
    commits = commits_by_author(project, author, base)
    scope = f"{base}..HEAD" if base else "HEAD"
    return ProjectResult(
        project=str(project),
        scope=scope,
        scope_desc=f'commits by author "{author}"',
        commit_count=len(commits),
        hardcoded=analyze_hardcoded_text_for_commits(project, commits),
        missing_translations=analyze_missing_translations_for_commits(
            project,
            commits,
            max_examples=max_examples,
        ),
    )


def select_projects(args: argparse.Namespace, cwd: Path) -> Tuple[List[Path], Optional[Path]]:
    repo_root = repo_root_for(cwd)
    if args.project:
        base_root = repo_root or cwd
        projects = [(base_root / rel).resolve() for rel in args.project]
        return projects, repo_root

    git_root = git_toplevel_for(cwd)
    if git_root is not None:
        return [git_root], repo_root

    if repo_root is not None:
        projects = read_repo_projects(repo_root)
        if not args.all_projects:
            if args.author:
                projects = [project for project in projects if author_commit_count(project, args.author, args.base) > 0]
            else:
                projects = [project for project in projects if local_only_commit_count(project) > 0]
        return projects, repo_root

    raise SystemExit("run this from a git project, pass --project, or run from the top of a repo checkout")


def format_result(result: ProjectResult, repo_root: Optional[Path]) -> str:
    rel_project = project_relpath(Path(result.project), repo_root)
    lines = [
        f"Project: {rel_project}",
        f"Scope: {result.scope} ({result.scope_desc})",
        f"Commits scanned: {result.commit_count}",
    ]

    if result.hardcoded:
        lines.append("Potential hardcoded UI text:")
        for finding in result.hardcoded:
            prefix = f"{finding.commit}  " if finding.commit else ""
            lines.append(f"  {prefix}{finding.path}:{finding.line_number}  {finding.detail}")
    else:
        lines.append("Potential hardcoded UI text: none")

    if result.missing_translations:
        lines.append("New resources missing locale entries:")
        for finding in result.missing_translations:
            scope = (f"{len(finding.resource_roots)} merged resource dirs"
                     if len(finding.resource_roots) > 1 else finding.res_root)
            if finding.total_locales == 0:
                lines.append(
                    "  "
                    f"{finding.path}  {finding.resource_type}/{finding.name} "
                    f"has no translated locales in {scope}"
                )
            else:
                lines.append(
                    "  "
                    f"{finding.path}  {finding.resource_type}/{finding.name} "
                    f"missing {finding.total_locales - finding.present_locales}/{finding.total_locales} "
                    f"locales in {scope}"
                )
            if len(finding.resource_roots) > 1:
                roots = ", ".join(finding.resource_roots[:3])
                if len(finding.resource_roots) > 3:
                    roots += f", … (+{len(finding.resource_roots) - 3} more)"
                lines.append(f"    resource dirs: {roots}")
            if finding.commits:
                lines.append(f"    introduced by: {', '.join(finding.commits)}")
            if finding.missing_examples:
                lines.append(f"    examples: {', '.join(finding.missing_examples)}")
    else:
        lines.append("New resources missing locale entries: none")

    return "\n".join(lines)


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent(
            """\
            Examples:
              development/scripts/find_untranslated_strings.py --project frameworks/base
              development/scripts/find_untranslated_strings.py --project frameworks/base --base github/new_status_bar
              development/scripts/find_untranslated_strings.py --project frameworks/base --author 'Michal Brzozowski'
              development/scripts/find_untranslated_strings.py --project frameworks/base --author 'Michal Brzozowski' --base m/master
              cd frameworks/base && ../../development/scripts/find_untranslated_strings.py
            """
        ),
    )
    parser.add_argument(
        "--project",
        action="append",
        default=[],
        help="project path relative to the repo checkout root; may be passed multiple times",
    )
    parser.add_argument(
        "--base",
        help="git ref used as the comparison base; with --author this is the lower bound of the commit search",
    )
    parser.add_argument(
        "--author",
        help="scan only commits whose author matches this git log --author pattern",
    )
    parser.add_argument(
        "--all-projects",
        action="store_true",
        help="when run from the repo checkout root, scan every project instead of only projects with matching local history",
    )
    parser.add_argument(
        "--max-missing-examples",
        type=int,
        default=5,
        help="maximum missing locale dir examples to print per added resource",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str]) -> int:
    args = parse_args(argv)
    cwd = Path.cwd()
    projects, repo_root = select_projects(args, cwd)
    if not projects:
        print("No matching projects to scan.", file=sys.stderr)
        return 1

    results: List[ProjectResult] = []
    skipped: List[str] = []

    for project in projects:
        rel_project = project_relpath(project, repo_root)
        if args.author:
            result = analyze_project_for_author(project, args.author, args.base, args.max_missing_examples)
        else:
            base, base_desc = choose_base(project, args.base)
            if base is None:
                skipped.append(f"{rel_project}: {base_desc}")
                continue
            result = analyze_project(project, base, base_desc, args.max_missing_examples)
        if args.project or args.all_projects or result.commit_count > 0 or result.hardcoded or result.missing_translations:
            results.append(result)

    for idx, result in enumerate(results):
        if idx:
            print()
        print(format_result(result, repo_root))

    if skipped:
        if results:
            print()
        print("Skipped projects:", file=sys.stderr)
        for item in skipped:
            print(f"  {item}", file=sys.stderr)

    if not results:
        print("No likely translation work found in the selected range.")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
