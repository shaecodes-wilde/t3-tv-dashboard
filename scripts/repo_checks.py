#!/usr/bin/env python3
"""Cheap repository hygiene checks used by scripts/verify.

Run from the repository root:
    python3 -I scripts/repo_checks.py [--wikilinks] [--skip-links DIR ...]

Checks every tracked (and untracked, not ignored) file:
  - JSON / JSON Lines / YAML / CSV files parse (YAML needs PyYAML, else SKIP)
  - YAML front matter in Markdown parses (needs PyYAML)
  - relative Markdown links and image paths resolve
    (and Obsidian [[wikilinks]] with --wikilinks)
  - no file over 50 MB outside Git LFS
  - no committed secrets (private keys, GitHub/OpenAI/AWS/Slack tokens)
  - shell scripts pass `bash -n` (and shellcheck -S warning when installed)
  - Python files compile

Prints PASS/FAIL/SKIP lines and exits 1 if anything failed.
A line containing "verify:allow-secret" is exempt from the secret scan.
"""
import argparse
import csv
import glob
import io
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
from pathlib import Path

MAX_BYTES = 50 * 1024 * 1024
LFS_HEADER = b"version https://git-lfs.github.com/spec/v1"
JSONC_NAMES = re.compile(r"^(tsconfig|jsconfig)(\..*)?\.json$")
SECRET_PATTERNS = [
    ("private key", re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("GitHub fine-grained token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}")),
    ("OpenAI/Anthropic-style key", re.compile(r"\bsk-(?:[A-Za-z0-9]+-)*[A-Za-z0-9_]{20,}")),
    ("AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[bp]-[A-Za-z0-9-]{10,}")),
]

failures = 0
skips = []


def report(name, problems, count, always=False):
    global failures
    if not problems and not count and not always:
        return  # nothing of this kind in the repository
    if problems:
        failures += 1
        print(f"FAIL: {name} ({len(problems)} problem(s))")
        for p in problems[:200]:
            print(f"  {p}")
        if len(problems) > 200:
            print(f"  ... and {len(problems) - 200} more")
    else:
        print(f"PASS: {name} ({count} checked)")


def skip(name, reason):
    skips.append(name)
    print(f"SKIP: {name} ({reason})")


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True).stdout


def list_files():
    out = git("ls-files", "-z", "--cached", "--others", "--exclude-standard")
    paths = sorted({p for p in out.decode("utf-8", "surrogateescape").split("\0") if p})
    return [p for p in paths if os.path.isfile(p) and not os.path.islink(p)]


def blob_sizes():
    """Size of each indexed blob (an LFS file's blob is its small pointer)."""
    out = git("ls-files", "-s", "-z").decode("utf-8", "surrogateescape")
    entries = [e.split("\t", 1) for e in out.split("\0") if e]
    oids = [meta.split()[1] for meta, _ in entries]
    if not oids:
        return {}
    res = subprocess.run(["git", "cat-file", "--batch-check=%(objectsize)"],
                         input="\n".join(oids).encode(), check=True, capture_output=True)
    sizes = res.stdout.decode().split()
    return {path: int(size) for (_, path), size in zip(entries, sizes) if size.isdigit()}


def head(path, n=8192):
    with open(path, "rb") as f:
        return f.read(n)


def is_lfs_pointer(path):
    return head(path, len(LFS_HEADER)) == LFS_HEADER


def is_text(path):
    return b"\0" not in head(path)


def read_text(path):
    with open(path, "rb") as f:
        return f.read().decode("utf-8-sig")


def ext(path):
    return os.path.splitext(path)[1].lower()


# ---------------------------------------------------------------- data files

def check_data(files):
    try:
        import yaml  # noqa: F401
    except ImportError:
        yaml = None

    def parse_yaml(text):
        list(yaml.safe_load_all(text))

    groups = {"JSON": [], "YAML": [], "CSV": []}
    problems = {k: [] for k in groups}
    for p in files:
        e = ext(p)
        kind = ("JSON" if e in (".json", ".geojson", ".jsonl", ".ndjson") else
                "YAML" if e in (".yaml", ".yml") else
                "CSV" if e in (".csv", ".tsv") else None)
        if not kind or is_lfs_pointer(p):
            continue
        if kind == "JSON" and (JSONC_NAMES.match(os.path.basename(p)) or p.startswith(".vscode/")):
            continue  # JSON-with-comments; validated by the tool that reads it
        if kind == "YAML" and yaml is None:
            continue
        groups[kind].append(p)
        try:
            text = read_text(p)
            if kind == "JSON" and e in (".jsonl", ".ndjson"):
                for i, line in enumerate(text.splitlines(), 1):
                    if line.strip():
                        try:
                            json.loads(line)
                        except ValueError as err:
                            raise ValueError(f"line {i}: {err}") from None
            elif kind == "JSON":
                json.loads(text)
            elif kind == "YAML":
                parse_yaml(text)
            else:
                # strict: unbalanced quotes or stray characters after a quote fail.
                # Row widths may differ (multi-section exports are valid CSV).
                for _ in csv.reader(io.StringIO(text, newline=""),
                                    delimiter="\t" if e == ".tsv" else ",", strict=True):
                    pass
        except Exception as err:  # json, yaml, csv and decoding errors
            msg = str(err).replace("\n", " ")[:300]
            problems[kind].append(f"{p}: {msg}")

    for kind in groups:
        if kind == "YAML" and yaml is None:
            n = sum(ext(p) in (".yaml", ".yml") for p in files)
            if n:
                skip("YAML parses", f"PyYAML not installed; {n} file(s) unchecked")
            continue
        report(f"{kind} parses", problems[kind], len(groups[kind]))

    md = [p for p in files if ext(p) == ".md" and not is_lfs_pointer(p)]
    with_fm = []
    if yaml is None:
        skip("Markdown front matter parses", "PyYAML not installed")
        return
    fm_problems = []
    for p in md:
        lines = read_text(p).splitlines()
        if not lines or lines[0].strip() != "---":
            continue
        try:
            end = next(i for i in range(1, len(lines)) if lines[i].strip() in ("---", "..."))
        except StopIteration:
            continue  # a horizontal rule, not front matter
        with_fm.append(p)
        try:
            parse_yaml("\n".join(lines[1:end]))
        except Exception as err:
            fm_problems.append(f"{p}: {str(err).replace(chr(10), ' ')[:300]}")
    report("Markdown front matter parses", fm_problems, len(with_fm))


# --------------------------------------------------------------------- links

FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)+?\1")
HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
MD_LINK = re.compile(r"\]\(\s*(<[^>\n]*>|(?:[^()\s]|\([^()\s]*\))+)(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?\s*\)")
REF_DEF = re.compile(r"^ {0,3}\[[^\]]+\]:\s*(<[^>]*>|\S+)", re.M)
HTML_SRC = re.compile(r"<(?:img|a|source|video|audio|link|script)\b[^>]*?\s(?:src|href)\s*=\s*[\"']([^\"']+)[\"']", re.I)
WIKILINK = re.compile(r"!?\[\[([^\]\n]*)\]\]")
SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def strip_code(text):
    out, fence = [], None
    for line in text.splitlines():
        m = FENCE.match(line)
        if fence:
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
            out.append("")
            continue
        if m:
            fence = m.group(1)
            out.append("")
            continue
        out.append(INLINE_CODE.sub("", line))
    return HTML_COMMENT.sub("", "\n".join(out))


def check_links(files, skip_dirs, wikilinks):
    root = Path.cwd().resolve()
    lower_names = {}
    for p in files:
        base = os.path.basename(p).lower()
        lower_names.setdefault(base, []).append(p)
        if base.endswith(".md"):
            lower_names.setdefault(base[:-3], []).append(p)
    lower_paths = {p.lower() for p in files} | {p.lower()[:-3] for p in files if p.lower().endswith(".md")}

    md_problems, wiki_problems, n_md, n_wiki = [], [], 0, 0
    docs = [p for p in files if ext(p) in (".md", ".markdown") and not is_lfs_pointer(p)
            and not any(p.startswith(d.rstrip("/") + "/") for d in skip_dirs)]
    for p in docs:
        text = strip_code(read_text(p))
        targets = MD_LINK.findall(text) + REF_DEF.findall(text) + HTML_SRC.findall(text)
        for raw in targets:
            t = raw.strip()
            if t.startswith("<") and t.endswith(">"):
                t = t[1:-1].strip()
            if not t or t.startswith("#") or t.startswith("//") or SCHEME.match(t) or "{{" in t:
                continue
            n_md += 1
            path = urllib.parse.unquote(t.split("#", 1)[0].split("?", 1)[0])
            base = root if path.startswith("/") else (root / p).parent
            target = (base / path.lstrip("/")).resolve()
            try:
                target.relative_to(root)
            except ValueError:
                md_problems.append(f"{p}: link leaves the repository: {t}")
                continue
            if not target.exists():
                md_problems.append(f"{p}: missing link target: {t}")
        for inner in (WIKILINK.findall(text) if wikilinks else []):
            name = re.split(r"[|#^]", inner, maxsplit=1)[0].strip()
            if not name:
                continue
            n_wiki += 1
            key = name.lower()
            if "/" in key:
                ok = key.lstrip("/") in lower_paths
            else:
                ok = key in lower_names
            if not ok:
                wiki_problems.append(f"{p}: unresolved wikilink [[{name}]]")
    report("relative Markdown links and images resolve", md_problems, n_md, always=True)
    if wikilinks:
        report("Obsidian [[wikilinks]] resolve", wiki_problems, n_wiki)


# ------------------------------------------------------------- size, secrets

def check_sizes(files):
    sizes = blob_sizes()
    problems = []
    for p in files:
        size = sizes.get(p)
        if size is None:  # untracked: judge the file on disk
            size = 0 if is_lfs_pointer(p) else os.path.getsize(p)
        if size > MAX_BYTES:
            problems.append(f"{p}: {size / 1048576:.1f} MB committed outside Git LFS")
    report("no file over 50 MB outside Git LFS", problems, len(files))


def check_secrets(files):
    problems, n = [], 0
    for p in files:
        if os.path.getsize(p) > 20 * 1024 * 1024 or is_lfs_pointer(p) or not is_text(p):
            continue
        n += 1
        with open(p, "rb") as f:
            text = f.read().decode("utf-8", "replace")
        for label, rx in SECRET_PATTERNS:
            for m in rx.finditer(text):
                line_start = text.rfind("\n", 0, m.start()) + 1
                line_end = text.find("\n", m.end())
                line = text[line_start:line_end if line_end != -1 else len(text)]
                if "verify:allow-secret" in line:
                    continue
                lineno = text.count("\n", 0, m.start()) + 1
                problems.append(f"{p}:{lineno}: possible {label} ({m.group(0)[:6]}...)")
    report("no committed secrets", problems, n)


# ------------------------------------------------------------ shell, python

def find_shellcheck():
    """shellcheck on PATH, else a user-space mise install (mise shims may be inactive)."""
    home = os.path.expanduser("~/.local/share/mise/installs/shellcheck")
    candidates = [shutil.which("shellcheck")] + sorted(glob.glob(f"{home}/*/shellcheck*/shellcheck"),
                                                       reverse=True)
    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            try:
                if subprocess.run([c, "--version"], capture_output=True).returncode == 0:
                    return c
            except OSError:
                pass
    return None


def shell_scripts(files):
    out = []
    for p in files:
        if is_lfs_pointer(p) or not is_text(p):
            continue
        if ext(p) in (".sh", ".bash"):
            out.append(p)
        elif ext(p) == "":
            first = head(p, 200).split(b"\n", 1)[0]
            if first.startswith(b"#!") and re.search(rb"\b(ba)?sh\b", first):
                out.append(p)
    return out


def check_shell(files):
    scripts = shell_scripts(files)
    problems = []
    for p in scripts:
        r = subprocess.run(["bash", "-n", p], capture_output=True, text=True)
        if r.returncode:
            problems.append(f"{p}: {r.stderr.strip()}")
    report("shell scripts pass bash -n", problems, len(scripts))
    if not scripts:
        return
    sc = find_shellcheck()
    if not sc:
        skip("shellcheck", "shellcheck not installed; `mise install shellcheck` enables it")
        return
    r = subprocess.run([sc, "-S", "warning", "-x", *scripts], capture_output=True, text=True)
    report("shellcheck -S warning", [(r.stdout + r.stderr).strip()] if r.returncode else [], len(scripts))


def check_python(files):
    py = [p for p in files if ext(p) == ".py" and not is_lfs_pointer(p)]
    problems = []
    for p in py:
        try:
            with open(p, "rb") as f:
                compile(f.read(), p, "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as err:
            problems.append(f"{p}: {err}")
    report(f"Python files compile (python {sys.version.split()[0]})", problems, len(py))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--skip-links", action="append", default=[], metavar="DIR",
                    help="do not check links in Markdown under DIR (e.g. note templates)")
    ap.add_argument("--wikilinks", action="store_true",
                    help="also require Obsidian [[wikilinks]] to resolve (for Obsidian vaults)")
    args = ap.parse_args()
    files = list_files()
    check_data(files)
    check_links(files, args.skip_links, args.wikilinks)
    check_sizes(files)
    check_secrets(files)
    check_shell(files)
    check_python(files)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
