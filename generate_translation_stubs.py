#!/usr/bin/env python3
"""Generate translation stub strings.xml files from a base values directory."""

from __future__ import annotations

import argparse
import copy
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple


DEFAULT_REFERENCE_RES = Path("packages/apps/DumbdroidUpdater/res")
STRING_START_RE = re.compile(r'<string\b([^>]*)\bname=(["\'])([^"\']+)\2')
TRANSLATABLE_FALSE_RE = re.compile(r'\btranslatable=(["\'])false\1')


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Create or update locale-specific strings.xml files by copying missing "
            "entries from the English base values/strings.xml."
        )
    )
    parser.add_argument(
        "target",
        help="Path to the target res directory or target res/values directory.",
    )
    parser.add_argument(
        "--reference-res",
        default=str(DEFAULT_REFERENCE_RES),
        help=(
            "Reference res directory used to determine which locale-specific values-* "
            "directories should exist."
        ),
    )
    parser.add_argument(
        "--author",
        help=(
            "Only add stubs for strings whose current git blame author matches this "
            "regular expression."
        ),
    )
    return parser.parse_args()


def resolve_res_dir(path_str: str) -> Path:
    path = Path(path_str).resolve()
    if path.name == "values":
        return path.parent
    if path.name == "res":
        return path
    raise SystemExit(f"Expected a path to res or res/values, got: {path}")


def parse_xml(path: Path) -> ET.ElementTree:
    try:
        return ET.parse(path)
    except ET.ParseError as exc:
        raise SystemExit(f"Failed to parse {path}: {exc}") from exc


def run(cmd: List[str], *, cwd: Optional[Path] = None) -> str:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if proc.returncode != 0:
        raise SystemExit(proc.stderr.strip() or f"Command failed: {' '.join(cmd)}")
    return proc.stdout


def git_toplevel_for(path: Path) -> Path:
    top = run(["git", "-C", str(path), "rev-parse", "--show-toplevel"]).strip()
    return Path(top)


def blame_authors_by_line(base_strings_path: Path) -> Dict[int, str]:
    git_root = git_toplevel_for(base_strings_path.parent)
    relpath = str(base_strings_path.resolve().relative_to(git_root.resolve()))
    output = run(
        ["git", "-C", str(git_root), "blame", "--line-porcelain", relpath],
    )

    authors: Dict[int, str] = {}
    final_line: Optional[int] = None
    current_author = ""
    for raw_line in output.splitlines():
        if raw_line.startswith("\t"):
            if final_line is not None:
                authors[final_line] = current_author
            continue
        if re.match(r"^[0-9a-f]{7,40} ", raw_line):
            parts = raw_line.split()
            final_line = int(parts[2])
            current_author = ""
            continue
        if raw_line.startswith("author "):
            current_author = raw_line[len("author ") :]
    return authors


def selected_string_names(base_strings_path: Path, author_pattern: Optional[str]) -> Optional[Set[str]]:
    if not author_pattern:
        return None

    author_re = re.compile(author_pattern)
    authors_by_line = blame_authors_by_line(base_strings_path)
    selected: Set[str] = set()
    lines = base_strings_path.read_text(encoding="utf-8").splitlines()

    line_no = 1
    while line_no <= len(lines):
        line = lines[line_no - 1]
        match = STRING_START_RE.search(line)
        if not match:
            line_no += 1
            continue

        attrs = match.group(1)
        name = match.group(3)
        if TRANSLATABLE_FALSE_RE.search(attrs):
            line_no += 1
            continue

        start_line = line_no
        end_line = line_no
        if "</string>" not in line:
            end_line += 1
            while end_line <= len(lines) and "</string>" not in lines[end_line - 1]:
                end_line += 1
            if end_line > len(lines):
                raise SystemExit(f"Unterminated <string> block for {name} in {base_strings_path}")

        block_authors = {authors_by_line.get(i, "") for i in range(start_line, end_line + 1)}
        if any(author_re.search(author) for author in block_authors if author):
            selected.add(name)
        line_no = end_line + 1

    return selected


def english_strings(
    base_strings_path: Path,
    selected_names: Optional[Set[str]],
) -> Tuple[ET.Element, List[ET.Element], Dict[str, ET.Element]]:
    tree = parse_xml(base_strings_path)
    root = tree.getroot()
    if root.tag != "resources":
        raise SystemExit(f"{base_strings_path} is not an Android resources XML file")

    ordered_strings: List[ET.Element] = []
    by_name: Dict[str, ET.Element] = {}
    for child in root:
        if child.tag != "string":
            continue
        name = child.attrib.get("name")
        if not name:
            continue
        if child.attrib.get("translatable") == "false":
            continue
        if selected_names is not None and name not in selected_names:
            continue
        ordered_strings.append(child)
        by_name[name] = child
    return root, ordered_strings, by_name


def locale_dirs(reference_res: Path) -> List[str]:
    dirs: List[str] = []
    for child in sorted(reference_res.iterdir()):
        if not child.is_dir():
            continue
        if child.name == "values":
            continue
        if not child.name.startswith("values-"):
            continue
        if not is_locale_values_dir(child.name):
            continue
        if not (child / "strings.xml").is_file():
            continue
        dirs.append(child.name)
    return dirs


def is_locale_values_dir(dirname: str) -> bool:
    qualifier = dirname.removeprefix("values-")
    if qualifier.startswith("b+"):
        return True
    parts = qualifier.split("-r", 1)
    language = parts[0]
    if not language.isalpha() or not language.islower():
        return False
    if len(language) < 2 or len(language) > 3:
        return False
    if len(parts) == 2:
        region = parts[1]
        if len(region) != 2 or not region.isalpha() or not region.isupper():
            return False
    return True


def existing_strings(root: ET.Element) -> Dict[str, ET.Element]:
    result: Dict[str, ET.Element] = {}
    for child in root:
        if child.tag != "string":
            continue
        name = child.attrib.get("name")
        if name:
            result[name] = child
    return result


def normalize_whitespace(elem: ET.Element) -> None:
    if elem.text is not None and not elem.text.strip():
        elem.text = None
    if elem.tail is not None and not elem.tail.strip():
        elem.tail = None
    for child in list(elem):
        normalize_whitespace(child)


def rebuild_locale_file(
    locale_root: ET.Element,
    english_root: ET.Element,
    english_order: Iterable[ET.Element],
) -> Tuple[int, int]:
    preserved = existing_strings(locale_root)
    extras: List[ET.Element] = []
    for child in list(locale_root):
        if child.tag != "string":
            extras.append(child)
        else:
            name = child.attrib.get("name")
            if name and name not in {eng.attrib["name"] for eng in english_order if "name" in eng.attrib}:
                extras.append(child)

    for child in list(locale_root):
        locale_root.remove(child)

    copied = 0
    kept = 0
    for english in english_order:
        name = english.attrib["name"]
        if name in preserved:
            locale_root.append(copy.deepcopy(preserved[name]))
            kept += 1
        else:
            locale_root.append(copy.deepcopy(english))
            copied += 1

    for extra in extras:
        locale_root.append(copy.deepcopy(extra))

    locale_root.attrib.clear()
    locale_root.attrib.update(english_root.attrib)
    normalize_whitespace(locale_root)
    return kept, copied


def process_locale_dir(
    res_dir: Path,
    locale_dir_name: str,
    english_root: ET.Element,
    english_order: List[ET.Element],
) -> Tuple[bool, int]:
    locale_dir = res_dir / locale_dir_name
    locale_dir.mkdir(parents=True, exist_ok=True)
    locale_strings_path = locale_dir / "strings.xml"

    created = False
    if locale_strings_path.exists():
        tree = parse_xml(locale_strings_path)
        root = tree.getroot()
        if root.tag != "resources":
            raise SystemExit(f"{locale_strings_path} is not an Android resources XML file")
    else:
        created = True
        root = ET.Element("resources", attrib=dict(english_root.attrib))
        tree = ET.ElementTree(root)

    _, copied = rebuild_locale_file(root, english_root, english_order)
    ET.indent(tree, space="    ")
    tree.write(locale_strings_path, encoding="utf-8", xml_declaration=False)
    return created, copied


def main() -> int:
    args = parse_args()
    res_dir = resolve_res_dir(args.target)
    reference_res = resolve_res_dir(args.reference_res)

    base_strings_path = res_dir / "values" / "strings.xml"
    if not base_strings_path.is_file():
        raise SystemExit(f"Missing base strings file: {base_strings_path}")

    if not reference_res.is_dir():
        raise SystemExit(f"Reference res directory does not exist: {reference_res}")

    selected_names = selected_string_names(base_strings_path, args.author)
    english_root, english_order, _ = english_strings(base_strings_path, selected_names)
    wanted_locale_dirs = locale_dirs(reference_res)
    if not wanted_locale_dirs:
        raise SystemExit(f"No locale strings.xml files found under {reference_res}")

    created_dirs = 0
    updated_files = 0
    copied_strings = 0
    for locale_dir_name in wanted_locale_dirs:
        created, copied = process_locale_dir(res_dir, locale_dir_name, english_root, english_order)
        if created:
            created_dirs += 1
        updated_files += 1
        copied_strings += copied

    print(f"Target: {res_dir}")
    print(f"Reference locales: {len(wanted_locale_dirs)}")
    if args.author:
        print(f"Author filter: {args.author}")
    print(f"English strings selected: {len(english_order)}")
    print(f"Locale files processed: {updated_files}")
    print(f"Locale dirs created: {created_dirs}")
    print(f"Missing strings copied from English: {copied_strings}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
