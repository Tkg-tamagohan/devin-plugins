#!/usr/bin/env python3
"""実証的・非破壊コードレビュー用 Read-Only プリフライト CLI。

変更差分の取得、-M による純粋リネーム分離、linguist-generated・ロック・バイナリ除外、
規約文書探索、差分追加行のシークレット検出（実値マスク）と危険 API ヒント抽出、
check-only 検証コマンド候補検出およびオプトイン実行（前後スナップショット検証付き）を行う。
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Callable

_TRIAGE_SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "devin-review-triage" / "scripts"
if str(_TRIAGE_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TRIAGE_SCRIPTS_DIR))

import decision_hygiene  # noqa: E402

DEFAULT_TIMEOUT_SECONDS = 60
MAX_UNTRACKED_SCAN_BYTES = 512 * 1024
MAX_DANGEROUS_HINTS = 100
MAX_OUTPUT_EXCERPT_CHARS = 800
MAX_GOVERNANCE_DOC_BYTES = 256 * 1024
EMPTY_TREE_OID = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

LOCKFILE_NAMES: frozenset[str] = frozenset(
    {
        "Cargo.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lock",
        "bun.lockb",
        "uv.lock",
        "poetry.lock",
        "Pipfile.lock",
        "Gemfile.lock",
        "composer.lock",
        "go.sum",
        "flake.lock",
        "pubspec.lock",
        "Podfile.lock",
        "packages.lock.json",
    }
)

MANIFEST_NAMES: frozenset[str] = frozenset(
    {
        "package.json",
        "Cargo.toml",
        "pyproject.toml",
        "requirements.txt",
        "go.mod",
        "Gemfile",
        "composer.json",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "pubspec.yaml",
    }
)

GOVERNANCE_DOC_EXACT_NAMES: tuple[str, ...] = (
    "REVIEW.md",
    "AGENTS.md",
    "AGENTS.local.md",
    "AGENT.md",
    "agents.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".windsurfrules",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "SECURITY_MODEL.md",
    "THREAT_MODEL.md",
)

GOVERNANCE_DOC_REL_PATHS: tuple[str, ...] = (
    ".devin/global_rules.md",
    ".windsurf/global_rules.md",
)

# (rules ディレクトリ, glob パターン, 再帰検索するか)
GOVERNANCE_RULE_DIR_SPECS: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    (".agents/rules", ("*.md",), False),
    (".devin/rules", ("*.md",), True),
    (".windsurf/rules", ("*.md",), True),
    (".cursor/rules", ("*.md", "*.mdc"), False),
)

SECRET_SCAN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    *decision_hygiene.SECRET_DETECT_PATTERNS,
    ("Bearer トークン", decision_hygiene.BEARER_TOKEN_RE),
)

DANGEROUS_API_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("Injection / 動的実行", "eval/exec/new Function", re.compile(r"\b(?:eval|exec)\s*\(|\bnew\s+Function\s*\(")),
    ("Command Injection", "shell=True / os.system / child_process", re.compile(r"\bshell\s*=\s*True\b|\bos\.system\s*\(|\bchild_process\b")),
    ("XSS / DOM 注入", "innerHTML / outerHTML / dangerouslySetInnerHTML / document.write", re.compile(r"\b(?:innerHTML|outerHTML|dangerouslySetInnerHTML)\b|\bdocument\.write\s*\(")),
    ("安全でないデシリアライズ", "pickle.loads / yaml.load", re.compile(r"\bpickle\.loads?\s*\(|\byaml\.load\s*\(")),
    ("TLS 検証無効化", "verify=False / rejectUnauthorized: false", re.compile(r"\bverify\s*=\s*False\b|\brejectUnauthorized\s*:\s*false\b")),
    ("メモリ安全性 (Rust)", "unsafe ブロック/関数", re.compile(r"\bunsafe\s*(?:\{|fn\b|impl\b)")),
)

DIFF_GIT_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
DIFF_PLUS_HEADER_RE = re.compile(r"^\+\+\+ b/(.+)$")
HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
PR_NUMBER_RE = re.compile(r"^\d+$")
PR_URL_RE = re.compile(r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/\d+/?$")
BASE_REF_FORBIDDEN_RE = re.compile(r"[\x00-\x1f\x7f\s]")
COMMIT_HEX_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")


class ReviewContextError(RuntimeError):
    """プリフライト収集時の実行エラー。"""


@dataclass(frozen=True)
class StatusEntry:
    """git status --porcelain=v1 -z の 1 エントリ。"""

    xy: str
    path: str
    old_path: str | None = None


@dataclass
class RenameEntry:
    """-M または diff ヘッダで検出されたリネームまたは移動ファイル。"""

    old_path: str
    new_path: str
    similarity: int


@dataclass
class SecretFinding:
    """差分追加行または機密パスから検出したシークレット候補（実値は保持しない）。"""

    file: str
    line: int | None
    kinds: list[str]


@dataclass
class DangerousApiHint:
    """要 Traced 精査の危険 API シンク候補。"""

    file: str
    line: int
    category: str
    pattern: str


@dataclass
class CheckResult:
    """非破壊チェックコマンドの候補および実行結果。"""

    name: str
    command: list[str]
    status: str  # PASS | FAIL | SKIP
    exit_code: int | None = None
    summary: str = ""


@dataclass
class ReviewContext:
    """プリフライト CLI が生成する構造化コンテキスト。"""

    repo_root: str
    mode: str
    target: str
    substantive_files: list[str] = field(default_factory=list)
    pure_renames: list[RenameEntry] = field(default_factory=list)
    modified_renames: list[RenameEntry] = field(default_factory=list)
    untracked_files: list[str] = field(default_factory=list)
    excluded_generated: list[str] = field(default_factory=list)
    excluded_lockfiles: list[str] = field(default_factory=list)
    excluded_binaries: list[str] = field(default_factory=list)
    changed_manifests: list[str] = field(default_factory=list)
    governance_docs: list[str] = field(default_factory=list)
    governance_doc_contents: dict[str, str] = field(default_factory=dict)
    secret_findings: list[SecretFinding] = field(default_factory=list)
    dangerous_api_hints: list[DangerousApiHint] = field(default_factory=list)
    dangerous_api_hints_truncated: bool = False
    checks: list[CheckResult] = field(default_factory=list)
    checks_executed: bool = False
    working_tree_dirty_after_checks: bool = False
    working_tree_diff_after_checks: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _normalize_rel_path(path_str: str) -> str:
    """パス区切りを POSIX 形式に正規化する。"""
    return path_str.replace("\\", "/").removeprefix("./")


def _run_cmd(
    cmd: list[str],
    *,
    cwd: Path,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """UTF-8 デコード付きで外部コマンドを実行する。"""
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        check=False,
    )


def resolve_repo_root(repo_root_arg: str | None, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> Path:
    """対象 Git リポジトリのルートディレクトリを解決する。"""
    start_dir = Path(repo_root_arg).resolve() if repo_root_arg else Path.cwd().resolve()
    if not start_dir.exists():
        raise ReviewContextError(f"指定されたパスが存在しません: {start_dir}")
    res = _run_cmd(["git", "rev-parse", "--show-toplevel"], cwd=start_dir, timeout=timeout)
    if res.returncode != 0 or not res.stdout.strip():
        raise ReviewContextError(f"Git リポジトリのルートを解決できません: {start_dir}")
    return Path(res.stdout.strip()).resolve()


def has_head_commit(repo_root: Path, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> bool:
    """リポジトリに HEAD コミットが存在するか判定する。"""
    res = _run_cmd(["git", "rev-parse", "--verify", "HEAD"], cwd=repo_root, timeout=timeout)
    return res.returncode == 0


def resolve_head_sha(repo_root: Path, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> str | None:
    """ローカル HEAD のコミット SHA を返す（未コミットリポは None）。"""
    res = _run_cmd(["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=repo_root, timeout=timeout)
    if res.returncode != 0:
        return None
    sha = res.stdout.strip()
    return sha if sha else None


def commit_exists(repo_root: Path, rev: str, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> bool:
    """指定コミットがローカルリポジトリに存在するか判定する。"""
    if not rev or rev.startswith("-"):
        return False
    res = _run_cmd(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}"],
        cwd=repo_root,
        timeout=timeout,
    )
    return res.returncode == 0


def validate_base_ref(repo_root: Path, base_ref: str, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> str:
    """--base 参照値を検証し、オプション注入を防いだうえでコミット SHA へ解決する。"""
    cleaned = base_ref.strip()
    if not cleaned or cleaned.startswith("-") or BASE_REF_FORBIDDEN_RE.search(cleaned) or ".." in cleaned:
        raise ReviewContextError(f"不正な --base 参照です: {base_ref!r}")
    res = _run_cmd(
        ["git", "rev-parse", "--verify", "--end-of-options", f"{cleaned}^{{commit}}"],
        cwd=repo_root,
        timeout=timeout,
    )
    if res.returncode != 0 or not res.stdout.strip():
        raise ReviewContextError(f"--base 参照をコミットとして解決できません: {base_ref!r}")
    return res.stdout.strip()


def validate_pr_ref(pr_ref: str) -> str:
    """--pr 指定値が正の整数または GitHub PR URL であることを検証し、gh オプション注入を防ぐ。"""
    cleaned = pr_ref.strip()
    if PR_NUMBER_RE.match(cleaned) or PR_URL_RE.match(cleaned):
        return cleaned
    raise ReviewContextError(
        f"不正な --pr 指定です（PR 番号または GitHub PR URL のみ許可）: {pr_ref!r}"
    )


def git_status_porcelain(repo_root: Path, timeout: int = DEFAULT_TIMEOUT_SECONDS) -> list[StatusEntry]:
    """git status --porcelain=v1 -z のエントリを引用符なしの構造化形式で返す。"""
    res = _run_cmd(
        ["git", "-c", "core.quotePath=false", "status", "--porcelain=v1", "-z", "-uall"],
        cwd=repo_root,
        timeout=timeout,
    )
    if res.returncode != 0:
        raise ReviewContextError(f"git status の実行に失敗しました: {res.stderr.strip()}")

    entries = res.stdout.split("\0")
    if entries and entries[-1] == "":
        entries.pop()

    status_entries: list[StatusEntry] = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        xy = entry[:2]
        path = entry[3:]
        # -z 形式の rename/copy は「XY 新パス\0旧パス\0」の順で返る。
        old_path: str | None = None
        if "R" in xy or "C" in xy:
            if i < len(entries):
                old_path = entries[i]
                i += 1
        status_entries.append(StatusEntry(xy=xy, path=path, old_path=old_path))
    return status_entries


def render_status_entry(entry: StatusEntry) -> str:
    """status エントリを人が読む行形式へ変換する。"""
    if entry.old_path is not None:
        return f"{entry.xy} {entry.old_path} -> {entry.path}"
    return f"{entry.xy} {entry.path}"


def _extract_porcelain_paths(status_entries: list[StatusEntry]) -> list[str]:
    """git status の構造化エントリから対象ファイルパスを抽出する。"""
    return sorted({_normalize_rel_path(entry.path) for entry in status_entries})


def capture_worktree_snapshot(
    repo_root: Path,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[list[str], dict[str, tuple[int | None, str | None]], str]:
    """作業ツリーの状態（status 一覧、変更/未追跡ファイルのモードと指紋、インデックス差分ハッシュ）を採取する。

    .env や秘密鍵などの機密パスは内容を読み込まず stat メタデータのみで変化を検知する。
    """
    status_entries = git_status_porcelain(repo_root, timeout=timeout)
    status_lines = [render_status_entry(entry) for entry in status_entries]
    file_digests: dict[str, tuple[int | None, str | None]] = {}

    for rel in _extract_porcelain_paths(status_entries):
        full_path = repo_root / rel
        if full_path.is_symlink():
            try:
                link_target = os.readlink(full_path)
                digest = hashlib.sha256(link_target.encode("utf-8", errors="replace")).hexdigest()
                file_digests[rel] = (full_path.lstat().st_mode, digest)
            except OSError:
                file_digests[rel] = (None, None)
        elif full_path.is_file():
            try:
                st = full_path.stat()
                if decision_hygiene.classify_secret_path(rel) is not None:
                    # 機密ファイルは内容を一切読まずメタデータ指紋のみで変化を検知する
                    file_digests[rel] = (st.st_mode, f"stat:{st.st_size}:{st.st_mtime_ns}")
                    continue
                h = hashlib.sha256()
                with full_path.open("rb") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
                file_digests[rel] = (st.st_mode, h.hexdigest())
            except OSError:
                file_digests[rel] = (None, None)
        else:
            file_digests[rel] = (None, None)

    cached_proc = _run_cmd(
        ["git", "-c", "core.quotePath=false", "diff", "--cached", "--raw", "--no-abbrev"],
        cwd=repo_root,
        timeout=timeout,
    )
    index_digest = hashlib.sha256(cached_proc.stdout.encode("utf-8", errors="replace")).hexdigest()
    return status_lines, file_digests, index_digest


def diff_worktree_snapshots(
    before: tuple[list[str], dict[str, tuple[int | None, str | None]], str],
    after: tuple[list[str], dict[str, tuple[int | None, str | None]], str],
) -> tuple[bool, list[str]]:
    """実行前後の作業ツリースナップショットを比較し、変化有無と変化項目一覧を返す。"""
    before_status, before_digests, before_index = before
    after_status, after_digests, after_index = after

    diffs: set[str] = set()
    if before_status != after_status:
        diffs.update(set(before_status) ^ set(after_status))

    all_paths = set(before_digests.keys()) | set(after_digests.keys())
    for rel in all_paths:
        if before_digests.get(rel) != after_digests.get(rel):
            diffs.add(f"content-changed: {rel}")

    if before_index != after_index:
        diffs.add("index-changed")

    return bool(diffs), sorted(diffs)


def parse_raw_diff(output: str) -> tuple[list[str], list[RenameEntry], list[RenameEntry]]:
    """git diff --raw -z -M の出力から変更パス・純粋移動・移動+変更を分離する。"""
    all_paths: list[str] = []
    pure_renames: list[RenameEntry] = []
    modified_renames: list[RenameEntry] = []

    entries = output.split("\0")
    if entries and entries[-1] == "":
        entries.pop()

    i = 0
    while i < len(entries):
        meta = entries[i]
        i += 1
        if not meta.startswith(":"):
            continue
        fields = meta.split()
        if len(fields) < 5:
            continue
        old_mode = fields[0].lstrip(":")
        new_mode = fields[1]
        status = fields[4]

        if status.startswith(("R", "C")):
            if i + 1 >= len(entries):
                break
            old_path = _normalize_rel_path(entries[i])
            new_path = _normalize_rel_path(entries[i + 1])
            i += 2
            if status.startswith("C"):
                all_paths.append(new_path)
                continue
            similarity_str = status[1:]
            similarity = int(similarity_str) if similarity_str.isdigit() else 0
            entry = RenameEntry(old_path=old_path, new_path=new_path, similarity=similarity)
            if similarity >= 100 and old_mode == new_mode:
                pure_renames.append(entry)
            else:
                modified_renames.append(entry)
                all_paths.append(new_path)
            continue

        if i >= len(entries):
            break
        all_paths.append(_normalize_rel_path(entries[i]))
        i += 1

    return all_paths, pure_renames, modified_renames


def _unquote_git_path(raw: str) -> str:
    """Git の C-style 引用パス（8 進エスケープを含む）を UTF-8 文字列へ復号する。"""
    text = raw
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        inner = text[1:-1]
        buf = bytearray()
        i = 0
        n = len(inner)
        escape_map = {
            "a": 0x07,
            "b": 0x08,
            "f": 0x0C,
            "n": 0x0A,
            "r": 0x0D,
            "t": 0x09,
            "v": 0x0B,
            "\\": 0x5C,
            '"': 0x22,
        }
        while i < n:
            ch = inner[i]
            if ch == "\\" and i + 1 < n:
                nxt = inner[i + 1]
                if nxt in "01234567":
                    oct_digits = nxt
                    j = i + 2
                    while j < n and len(oct_digits) < 3 and inner[j] in "01234567":
                        oct_digits += inner[j]
                        j += 1
                    buf.append(int(oct_digits, 8) & 0xFF)
                    i = j
                    continue
                if nxt in escape_map:
                    buf.append(escape_map[nxt])
                    i += 2
                    continue
                buf.extend(nxt.encode("utf-8"))
                i += 2
                continue
            buf.extend(ch.encode("utf-8"))
            i += 1
        text = buf.decode("utf-8", errors="replace")
    return _normalize_rel_path(text)


def _parse_diff_git_header(raw_line: str, known_paths: list[str] | None = None) -> tuple[str | None, str | None]:
    """diff --git 行（引用付きパスを含む）から (old_path, new_path) を抽出する。"""
    if not raw_line.startswith("diff --git "):
        return None, None
    rest = raw_line[len("diff --git ") :]

    if rest.startswith('"'):
        tokens: list[str] = []
        i = 0
        n = len(rest)
        while i < n and len(tokens) < 2:
            while i < n and rest[i] == " ":
                i += 1
            if i >= n:
                break
            if rest[i] == '"':
                j = i + 1
                while j < n:
                    if rest[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if rest[j] == '"':
                        j += 1
                        break
                    j += 1
                tokens.append(rest[i:j])
                i = j
            else:
                j = rest.find(" ", i)
                if j == -1:
                    tokens.append(rest[i:])
                    i = n
                else:
                    tokens.append(rest[i:j])
                    i = j
        if len(tokens) != 2:
            return None, None
        old_token, new_token = tokens
    else:
        normalized_known = sorted(
            {_normalize_rel_path(path) for path in (known_paths or []) if path},
            key=len,
            reverse=True,
        )
        matched: tuple[str, str] | None = None
        for candidate in normalized_known:
            suffix = f" b/{candidate}"
            if rest.endswith(suffix):
                matched = (rest[: -len(suffix)], f"b/{candidate}")
                break
        if matched is None:
            split_at = rest.rfind(" b/")
            if split_at == -1:
                return None, None
            matched = (rest[:split_at], rest[split_at + 1 :])
        old_token, new_token = matched

    old_p = _unquote_git_path(old_token)
    new_p = _unquote_git_path(new_token)
    if old_p.startswith("a/"):
        old_p = old_p[2:]
    if new_p.startswith("b/"):
        new_p = new_p[2:]
    return old_p, new_p


def parse_diff_metadata(
    diff_text: str,
    known_paths: list[str] | None = None,
) -> tuple[list[RenameEntry], list[RenameEntry], set[str]]:
    """unified diff ヘッダから純粋移動・移動+変更（モード変更含む）・バイナリファイルを抽出する（--pr モード用）。"""
    pure_renames: list[RenameEntry] = []
    modified_renames: list[RenameEntry] = []
    binaries: set[str] = set()

    current_old: str | None = None
    current_new: str | None = None
    file_open = False
    rename_from: str | None = None
    rename_to: str | None = None
    similarity: int | None = None
    old_mode: str | None = None
    new_mode: str | None = None
    has_hunk = False
    is_binary = False

    def flush() -> None:
        nonlocal current_old, current_new, rename_from, rename_to, similarity, old_mode, new_mode, has_hunk, is_binary
        if not file_open:
            return
        binary_path = rename_to if rename_to is not None else current_new
        if is_binary and binary_path is not None:
            binaries.add(binary_path)
        if rename_from is not None and rename_to is not None:
            sim = similarity if similarity is not None else (100 if not has_hunk else 0)
            mode_changed = old_mode is not None and new_mode is not None and old_mode != new_mode
            entry = RenameEntry(old_path=rename_from, new_path=rename_to, similarity=sim)
            if sim >= 100 and not has_hunk and not mode_changed:
                pure_renames.append(entry)
            else:
                modified_renames.append(entry)

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("diff --git "):
            flush()
            current_old, current_new = _parse_diff_git_header(raw_line, known_paths)
            file_open = True
            rename_from = None
            rename_to = None
            similarity = None
            old_mode = None
            new_mode = None
            has_hunk = False
            is_binary = False
            continue
        if not file_open:
            continue
        if raw_line.startswith("rename from "):
            rename_from = _unquote_git_path(raw_line[len("rename from ") :])
        elif raw_line.startswith("rename to "):
            rename_to = _unquote_git_path(raw_line[len("rename to ") :])
        elif raw_line.startswith("+++ "):
            plus_rest = raw_line[4:].removesuffix("\t")
            if plus_rest == "/dev/null":
                current_new = None
            else:
                decoded = _unquote_git_path(plus_rest)
                current_new = decoded[2:] if decoded.startswith("b/") else decoded
        elif raw_line.startswith("old mode "):
            old_mode = raw_line[len("old mode ") :].strip()
        elif raw_line.startswith("new mode "):
            new_mode = raw_line[len("new mode ") :].strip()
        elif raw_line.startswith("similarity index "):
            m = re.search(r"(\d+)%", raw_line)
            if m:
                similarity = int(m.group(1))
        elif raw_line.startswith("Binary files ") or raw_line == "GIT binary patch":
            is_binary = True
        elif raw_line.startswith("@@ "):
            has_hunk = True

    flush()
    return pure_renames, modified_renames, binaries


def parse_numstat_binaries(output: str) -> set[str]:
    """git diff --numstat -z -M の出力からバイナリファイル集合を抽出する。"""
    binaries: set[str] = set()
    entries = output.split("\0")
    if entries and entries[-1] == "":
        entries.pop()

    i = 0
    while i < len(entries):
        header = entries[i]
        i += 1
        if not header:
            continue
        parts = header.split("\t", 2)
        if len(parts) < 3:
            continue
        added, deleted, path_part = parts
        if path_part:
            path = path_part
        else:
            if i + 1 >= len(entries):
                break
            path = entries[i + 1]
            i += 2
        if added == "-" and deleted == "-":
            binaries.add(_normalize_rel_path(path))
    return binaries


def check_linguist_generated(
    repo_root: Path,
    paths: list[str],
    *,
    source_rev: str | None = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[set[str], str | None]:
    """git check-attr linguist-generated で生成ファイル集合を判定する。

    source_rev 指定時はコミット済みツリー（--source <rev>）の属性を参照する。
    """
    if not paths:
        return set(), None
    generated: set[str] = set()
    batch_size = 100
    for i in range(0, len(paths), batch_size):
        batch = paths[i : i + batch_size]
        cmd = ["git", "-c", "core.quotePath=false", "check-attr"]
        if source_rev:
            cmd.extend(["--source", source_rev])
        cmd.extend(["linguist-generated", "--", *batch])
        res = _run_cmd(cmd, cwd=repo_root, timeout=timeout)
        if res.returncode != 0:
            if source_rev:
                return (
                    set(),
                    f"git check-attr --source {source_rev} の実行に失敗したため linguist-generated 判定をスキップしました。",
                )
            continue
        for line in res.stdout.splitlines():
            if ": linguist-generated: " not in line:
                continue
            path_part, value = line.rsplit(": linguist-generated: ", 1)
            if value.strip().lower() in {"set", "true"}:
                generated.add(_normalize_rel_path(path_part))
    return generated, None


def is_lockfile(path_str: str) -> bool:
    """パスがロックファイルに該当するか判定する。"""
    name = _normalize_rel_path(path_str).rsplit("/", 1)[-1]
    return name in LOCKFILE_NAMES


def is_manifest(path_str: str) -> bool:
    """パスが依存マニフェストに該当するか判定する。"""
    name = _normalize_rel_path(path_str).rsplit("/", 1)[-1]
    return name in MANIFEST_NAMES


def discover_governance_docs(repo_root: Path, changed_files: list[str]) -> list[str]:
    """リポジトリルートおよび変更ファイルの親ディレクトリ配下から規約・セキュリティ文書を収集する。"""
    candidate_dirs: set[Path] = {repo_root}
    for rel in changed_files:
        norm = _normalize_rel_path(rel)
        parent = (repo_root / norm).parent
        while True:
            try:
                parent.relative_to(repo_root)
            except ValueError:
                break
            candidate_dirs.add(parent)
            if parent == repo_root:
                break
            parent = parent.parent

    found: set[str] = set()
    seen_real_paths: set[str] = set()
    repo_root_resolved = repo_root.resolve()

    def add_file(target: Path) -> None:
        if target.is_symlink() or not target.is_file():
            return
        try:
            canonical = target.resolve(strict=True)
        except (OSError, RuntimeError):
            return
        real_key = os.path.normcase(str(canonical))
        if real_key in seen_real_paths:
            return
        seen_real_paths.add(real_key)

        try:
            canonical_rel = canonical.relative_to(repo_root_resolved)
        except ValueError:
            return
        output_target = repo_root_resolved / canonical_rel
        try:
            rel = output_target.relative_to(repo_root_resolved)
        except ValueError:
            return
        rel_posix = rel.as_posix()
        if decision_hygiene.classify_secret_path(rel_posix) is not None:
            return
        found.add(_normalize_rel_path(rel_posix))

    for directory in candidate_dirs:
        if not directory.is_dir():
            continue
        for name in (*GOVERNANCE_DOC_EXACT_NAMES, *GOVERNANCE_DOC_REL_PATHS):
            add_file(directory / name)
        for sec_file in directory.glob("SECURITY*.md"):
            if sec_file.name.startswith("SECURITY"):
                add_file(sec_file)
        for rules_dir_name, patterns, recursive in GOVERNANCE_RULE_DIR_SPECS:
            rules_dir = directory / rules_dir_name
            if not rules_dir.is_dir():
                continue
            for pattern in patterns:
                rule_files = rules_dir.rglob(pattern) if recursive else rules_dir.glob(pattern)
                for rule_file in rule_files:
                    add_file(rule_file)

    return sorted(found)


def _decode_governance_doc_bytes(raw: bytes) -> tuple[str, bool]:
    truncated = len(raw) > MAX_GOVERNANCE_DOC_BYTES
    if truncated:
        raw = raw[:MAX_GOVERNANCE_DOC_BYTES]
    return raw.decode("utf-8", errors="replace"), truncated


def read_governance_docs_from_worktree(
    repo_root: Path,
    paths: list[str],
) -> tuple[dict[str, str], list[str]]:
    """作業ツリー内の規約文書をリポジトリ境界内に限定して読み込む。"""
    contents: dict[str, str] = {}
    warnings: list[str] = []
    repo_root_resolved = repo_root.resolve()
    for rel in paths:
        try:
            target = (repo_root_resolved / rel).resolve(strict=True)
            target.relative_to(repo_root_resolved)
        except (OSError, RuntimeError, ValueError):
            continue
        if not target.is_file():
            continue
        try:
            with target.open("rb") as fh:
                raw = fh.read(MAX_GOVERNANCE_DOC_BYTES + 1)
        except OSError:
            continue
        text, truncated = _decode_governance_doc_bytes(raw)
        contents[rel] = decision_hygiene.mask_secret(text)
        if truncated:
            warnings.append(f"規約文書 {rel} はサイズ上限のため先頭部分のみ取得しました。")
    return contents, warnings


def _join_rel_path(directory: str, name: str) -> str:
    return name if not directory else f"{directory}/{name}"


def _candidate_dir_relpaths(changed_files: list[str]) -> set[str]:
    candidate_dirs = {""}
    for rel in changed_files:
        norm = _normalize_rel_path(rel)
        parts = [part for part in norm.split("/")[:-1] if part not in {"", "."}]
        current = ""
        for part in parts:
            current = part if not current else f"{current}/{part}"
            candidate_dirs.add(current)
    return candidate_dirs


def _is_governance_doc_path(rel: str, candidate_dirs: set[str]) -> bool:
    parent, _, basename = rel.rpartition("/")
    for directory in candidate_dirs:
        for name in (*GOVERNANCE_DOC_EXACT_NAMES, *GOVERNANCE_DOC_REL_PATHS):
            if rel == _join_rel_path(directory, name):
                return True
        if (
            parent == directory
            and basename.startswith("SECURITY")
            and fnmatch.fnmatchcase(basename, "SECURITY*.md")
        ):
            return True
        for rules_dir_name, patterns, recursive in GOVERNANCE_RULE_DIR_SPECS:
            rules_dir = _join_rel_path(directory, rules_dir_name)
            prefix = f"{rules_dir}/"
            if not rel.startswith(prefix):
                continue
            rest = rel[len(prefix) :]
            if not recursive and "/" in rest:
                continue
            filename = rest.rsplit("/", 1)[-1]
            if any(fnmatch.fnmatchcase(filename, pattern) for pattern in patterns):
                return True
    return False


def _resolve_git_link_target(link_path: str, target: str) -> str | None:
    """Git ツリー内の symlink ターゲットをリポジトリ境界内で字句解決する。"""
    if not target or target.startswith("/") or "\x00" in target:
        return None
    parts = link_path.split("/")[:-1]
    for part in target.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return "/".join(parts) if parts else None


def _resolve_revision_blob_path(
    repo_root: Path,
    source_rev: str,
    rel: str,
    entries: dict[str, tuple[str, str]],
    *,
    timeout: int,
) -> str | None:
    """対象リビジョンのツリー内だけで symlink を解決し、通常 blob のパスを返す。"""
    current = rel
    seen: set[str] = set()
    for _depth in range(16):
        entry = entries.get(current)
        if entry is None:
            return None
        mode, object_type = entry
        if object_type != "blob":
            return None
        if mode != "120000":
            return current if mode.startswith("100") else None
        if current in seen:
            return None
        seen.add(current)
        show = _run_cmd(
            ["git", "show", f"{source_rev}:{current}"],
            cwd=repo_root,
            timeout=timeout,
        )
        if show.returncode != 0:
            return None
        resolved = _resolve_git_link_target(current, show.stdout)
        if resolved is None:
            return None
        current = resolved
    return None


def discover_governance_docs_at_revision(
    repo_root: Path,
    source_rev: str,
    changed_files: list[str],
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> tuple[list[str], dict[str, str], list[str]]:
    """コミット済みリビジョンから規約文書を探索して内容を読み込む。"""
    if not COMMIT_HEX_RE.fullmatch(source_rev):
        return [], {}, ["対象リビジョンを検証できないため規約文書を取得できませんでした。"]
    tree = _run_cmd(
        ["git", "-c", "core.quotePath=false", "ls-tree", "-r", "-z", "--full-tree", source_rev, "--"],
        cwd=repo_root,
        timeout=timeout,
    )
    if tree.returncode != 0:
        return [], {}, ["対象リビジョンのツリー取得に失敗したため規約文書を取得できませんでした。"]

    candidate_dirs = _candidate_dir_relpaths(changed_files)
    entries: dict[str, tuple[str, str]] = {}
    for entry in tree.stdout.split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, rel = entry.split("\t", 1)
        fields = meta.split()
        if len(fields) < 3:
            continue
        entries[_normalize_rel_path(rel)] = (fields[0], fields[1])

    warnings: list[str] = []
    doc_paths: set[str] = set()
    content_sources: dict[str, str] = {}
    seen_source_paths: set[str] = set()
    for rel, (mode, object_type) in sorted(entries.items()):
        if object_type != "blob" or not _is_governance_doc_path(rel, candidate_dirs):
            continue
        if mode == "120000":
            source_rel = _resolve_revision_blob_path(repo_root, source_rev, rel, entries, timeout=timeout)
            if source_rel is None:
                warnings.append(f"規約文書 {rel} はツリー内で解決できないリンクのため除外しました。")
                continue
        elif mode.startswith("100"):
            source_rel = rel
        else:
            continue
        if decision_hygiene.classify_secret_path(source_rel) is not None:
            warnings.append(f"規約文書 {rel} の解決先が機密パスに該当するため除外しました。")
            continue
        source_key = os.path.normcase(source_rel)
        if source_key in seen_source_paths:
            continue
        seen_source_paths.add(source_key)
        doc_paths.add(rel)
        content_sources[rel] = source_rel

    contents: dict[str, str] = {}
    for rel in sorted(doc_paths):
        source_rel = content_sources[rel]
        show = _run_cmd(
            ["git", "show", f"{source_rev}:{source_rel}"],
            cwd=repo_root,
            timeout=timeout,
        )
        if show.returncode != 0:
            warnings.append(f"規約文書 {rel} の対象リビジョンからの取得に失敗しました。")
            continue
        raw = show.stdout.encode("utf-8", errors="replace")
        text, truncated = _decode_governance_doc_bytes(raw)
        contents[rel] = decision_hygiene.mask_secret(text)
        if truncated:
            warnings.append(f"規約文書 {rel} はサイズ上限のため先頭部分のみ取得しました。")
    return sorted(doc_paths), contents, warnings


def detect_untracked_binaries(
    repo_root: Path,
    untracked_files: list[str],
) -> set[str]:
    """未追跡ファイルの先頭バイトからバイナリ候補を検出する。"""
    binaries: set[str] = set()
    for rel in untracked_files:
        if decision_hygiene.classify_secret_path(rel) is not None:
            continue
        full_path = repo_root / rel
        if not full_path.is_file():
            continue
        try:
            with full_path.open("rb") as fh:
                prefix = fh.read(8192)
        except OSError:
            continue
        if b"\x00" in prefix:
            binaries.add(rel)
    return binaries


def scan_unified_diff_additions(
    diff_text: str,
    excluded_paths: set[str],
    *,
    max_hints: int = MAX_DANGEROUS_HINTS,
) -> tuple[list[SecretFinding], list[DangerousApiHint], bool]:
    """Unified diff の追加行（+）を走査し、シークレット候補（実値マスク済み）と危険 API ヒントを返す。"""
    secret_findings: list[SecretFinding] = []
    dangerous_hints: list[DangerousApiHint] = []
    hints_truncated = False

    current_file: str | None = None
    current_line = 0
    in_hunk = False

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("diff --git "):
            _old_p, new_p = _parse_diff_git_header(raw_line)
            current_file = new_p
            current_line = 0
            in_hunk = False
            continue
        if not in_hunk and raw_line.startswith("+++ "):
            plus_rest = raw_line[4:].removesuffix("\t")
            if plus_rest == "/dev/null":
                current_file = None
            else:
                decoded = _unquote_git_path(plus_rest)
                current_file = decoded[2:] if decoded.startswith("b/") else decoded
            continue
        if raw_line.startswith("@@ "):
            hunk_match = HUNK_HEADER_RE.match(raw_line)
            if hunk_match:
                current_line = int(hunk_match.group(1))
                in_hunk = True
            continue

        if not in_hunk or current_file is None or current_file in excluded_paths:
            continue

        if raw_line.startswith("+"):
            added_text = raw_line[1:]
            kinds = decision_hygiene.scan_text_for_secrets(added_text, patterns=SECRET_SCAN_PATTERNS)
            if kinds:
                secret_findings.append(SecretFinding(file=current_file, line=current_line, kinds=kinds))

            for category, pattern_label, regex in DANGEROUS_API_PATTERNS:
                if regex.search(added_text):
                    if len(dangerous_hints) < max_hints:
                        dangerous_hints.append(
                            DangerousApiHint(
                                file=current_file,
                                line=current_line,
                                category=category,
                                pattern=pattern_label,
                            )
                        )
                    else:
                        hints_truncated = True
            current_line += 1
        elif raw_line.startswith(" "):
            current_line += 1

    return secret_findings, dangerous_hints, hints_truncated


def scan_untracked_files(
    repo_root: Path,
    untracked_files: list[str],
    excluded_paths: set[str],
    *,
    max_hints: int = MAX_DANGEROUS_HINTS,
) -> tuple[list[SecretFinding], list[DangerousApiHint], bool]:
    """未追跡テキストファイルを走査し、シークレット候補と危険 API ヒントを返す（機密パスは内容を読まない）。"""
    secret_findings: list[SecretFinding] = []
    dangerous_hints: list[DangerousApiHint] = []
    hints_truncated = False

    for rel in untracked_files:
        if rel in excluded_paths:
            continue
        # .env や秘密鍵など機密パスは内容を読み込まない（パス検出は上位で実施済み）
        if decision_hygiene.classify_secret_path(rel) is not None:
            continue
        full_path = repo_root / rel
        if not full_path.is_file():
            continue
        try:
            raw_bytes = full_path.read_bytes()
        except OSError:
            continue
        if len(raw_bytes) > MAX_UNTRACKED_SCAN_BYTES or b"\x00" in raw_bytes[:4096]:
            continue
        text = raw_bytes.decode("utf-8", errors="replace")
        for line_no, line_text in enumerate(text.splitlines(), start=1):
            kinds = decision_hygiene.scan_text_for_secrets(line_text, patterns=SECRET_SCAN_PATTERNS)
            if kinds:
                secret_findings.append(SecretFinding(file=rel, line=line_no, kinds=kinds))
            for category, pattern_label, regex in DANGEROUS_API_PATTERNS:
                if regex.search(line_text):
                    if len(dangerous_hints) < max_hints:
                        dangerous_hints.append(
                            DangerousApiHint(
                                file=rel,
                                line=line_no,
                                category=category,
                                pattern=pattern_label,
                            )
                        )
                    else:
                        hints_truncated = True

    return secret_findings, dangerous_hints, hints_truncated


def detect_check_candidates(
    repo_root: Path,
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> list[tuple[str, list[str], bool]]:
    """リポジトリのマニフェスト構成からホワイトリスト範囲の check-only 検証コマンド候補を検出する。

    戻り値タプル: (検証名, コマンド配列, --run-checks 時の自動実行許可フラグ)
    """
    candidates: list[tuple[str, list[str], bool]] = []

    if (repo_root / "tsconfig.json").is_file():
        if which_fn("tsc"):
            candidates.append(("TypeScript 型チェック", ["tsc", "--noEmit", "--incremental"], True))
        else:
            candidates.append(
                ("TypeScript 型チェック", ["npx", "--no-install", "tsc", "--noEmit", "--incremental"], False)
            )

    if (repo_root / "Cargo.toml").is_file():
        candidates.append(
            ("Rust コンパイル確認", ["cargo", "check", "--all-targets", "--locked", "--offline"], False)
        )

    if (repo_root / "go.mod").is_file():
        candidates.append(("Go 静的解析", ["go", "vet", "./..."], True))

    pyproject_path = repo_root / "pyproject.toml"
    pyproject_text = ""
    if pyproject_path.is_file():
        try:
            pyproject_text = pyproject_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pyproject_text = ""

    has_ruff_cfg = (
        (repo_root / "ruff.toml").is_file()
        or (repo_root / ".ruff.toml").is_file()
        or "[tool.ruff" in pyproject_text
    )
    if has_ruff_cfg:
        candidates.append(("Ruff 静的解析", ["ruff", "check", "--no-fix", "--no-cache", "."], True))

    has_mypy_cfg = (
        (repo_root / "mypy.ini").is_file()
        or (repo_root / ".mypy.ini").is_file()
        or "[tool.mypy" in pyproject_text
    )
    if has_mypy_cfg:
        # mypy は設定ファイルの plugins 指定経由で対象リポジトリの任意 Python コードを実行し得るため自動実行しない
        candidates.append(("Mypy 型チェック", ["mypy", "."], False))

    return candidates


def _summarize_output(stdout: str, stderr: str) -> str:
    """検証コマンド出力をシークレットマスク済みで短く要約する。"""
    combined = "\n".join(part.strip() for part in (stdout, stderr) if part and part.strip())
    if not combined:
        return "出力なし"
    masked = decision_hygiene.mask_secrets(
        combined,
        extra_patterns=(decision_hygiene.BEARER_TOKEN_RE,),
    )
    first_lines = " / ".join(line.strip() for line in masked.splitlines()[:5] if line.strip())
    if len(first_lines) > MAX_OUTPUT_EXCERPT_CHARS:
        return first_lines[:MAX_OUTPUT_EXCERPT_CHARS] + "..."
    return first_lines


CARGO_LOCK_MISMATCH_RE = re.compile(
    r"needs to be updated but --locked was passed|cannot update the lock file",
    re.IGNORECASE,
)
CARGO_OFFLINE_CACHE_MISS_RE = re.compile(
    r"(?:no matching package named|not found in cache|not cached locally|"
    r"failed to select a version for).*?(?:--offline|offline mode)|"
    r"(?:--offline|offline mode).*?(?:no matching package named|not found in cache|not cached locally)",
    re.IGNORECASE | re.DOTALL,
)
CARGO_LOCAL_PATH_ERROR_RE = re.compile(
    r"failed to read `|failed to load manifest for dependency|No such file or directory|"
    r"cannot find the path specified|os error 2\b|os error 3\b",
    re.IGNORECASE,
)
RUSTC_ERROR_CODE_RE = re.compile(r"\berror\[E\d{4}\]")


def _is_cargo_offline_unavailable(stdout: str, stderr: str) -> bool:
    """Cargo がコンパイル前のレジストリキャッシュ不足・ロック不整合で停止したかを判定する。

    ローカルパス依存の欠損や rustc コンパイルエラーは False（FAIL 扱い）を返す。
    """
    combined = f"{stdout}\n{stderr}"
    if RUSTC_ERROR_CODE_RE.search(combined):
        return False
    if CARGO_LOCAL_PATH_ERROR_RE.search(combined):
        return False
    return bool(CARGO_LOCK_MISMATCH_RE.search(combined) or CARGO_OFFLINE_CACHE_MISS_RE.search(combined))


def _auto_skip_summary(name: str, command: list[str]) -> str:
    if command[0] == "cargo":
        return "build.rs や procedural macro など対象コードの実行リスクを回避するため自動実行対象外"
    if command[0] == "npx":
        return "対象リポジトリ内の実行ファイル起動リスクを回避するため自動実行対象外"
    if name.startswith("Mypy"):
        return "未信頼設定のプラグイン実行リスクを回避するため自動実行対象外"
    return "対象コードの実行リスクを回避するため自動実行対象外"


def execute_checks(
    repo_root: Path,
    candidates: list[tuple[str, list[str], bool]],
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    which_fn: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _run_cmd,
) -> tuple[list[CheckResult], bool, list[str]]:
    """ホワイトリスト候補をタイムアウト付きで実行し、実行前後の作業ツリースナップショット一致を検証する。"""
    before_snapshot = capture_worktree_snapshot(repo_root, timeout=timeout)
    results: list[CheckResult] = []

    with tempfile.TemporaryDirectory(prefix="ecr-check-isolated-") as isolated_dir:
        for name, command, auto_runnable in candidates:
            if not auto_runnable:
                results.append(
                    CheckResult(
                        name=name,
                        command=command,
                        status="SKIP",
                        exit_code=None,
                        summary=_auto_skip_summary(name, command),
                    )
                )
                continue
            resolved_executable = which_fn(command[0])
            if not resolved_executable:
                results.append(
                    CheckResult(
                        name=name,
                        command=command,
                        status="SKIP",
                        exit_code=None,
                        summary=f"コマンド未導入: {command[0]}",
                    )
                )
                continue
            cmd_to_run = list(command)
            cmd_to_run[0] = resolved_executable
            displayed_command = list(command)
            cmd_env = os.environ.copy()
            tsc_isolated = False
            if command[0] == "cargo":
                cmd_env["CARGO_TARGET_DIR"] = str(Path(isolated_dir) / "cargo-target")
            elif ("tsc" in command[:3]) and ("--tsBuildInfoFile" not in cmd_to_run):
                cmd_to_run.extend(
                    ["--tsBuildInfoFile", str(Path(isolated_dir) / "tsconfig.tsbuildinfo")]
                )
                displayed_command.extend(
                    ["--tsBuildInfoFile", "<temp-dir>/tsconfig.tsbuildinfo"]
                )
                tsc_isolated = True
            try:
                proc = runner(cmd_to_run, cwd=repo_root, timeout=timeout, env=cmd_env)
            except subprocess.TimeoutExpired:
                results.append(
                    CheckResult(
                        name=name,
                        command=displayed_command,
                        status="SKIP",
                        exit_code=None,
                        summary=f"タイムアウト ({timeout}s)",
                    )
                )
                continue
            except OSError as exc:
                results.append(
                    CheckResult(
                        name=name,
                        command=displayed_command,
                        status="SKIP",
                        exit_code=None,
                        summary=f"実行不可: {exc}",
                    )
                )
                continue

            if proc.returncode == 0:
                status = "PASS"
                summary = (
                    "通過（ビルド情報は一時ディレクトリへ隔離。再実行時は一時先を指定またはプリフライト CLI を再実行）"
                    if tsc_isolated
                    else "通過"
                )
            elif command[0] == "cargo" and _is_cargo_offline_unavailable(proc.stdout, proc.stderr):
                status = "SKIP"
                summary = "オフライン環境で Rust 依存キャッシュ未取得またはロック未同期のためスキップ"
            else:
                status = "FAIL"
                summary = _summarize_output(proc.stdout, proc.stderr)
            results.append(
                CheckResult(
                    name=name,
                    command=displayed_command,
                    status=status,
                    exit_code=proc.returncode,
                    summary=summary,
                )
            )

    after_snapshot = capture_worktree_snapshot(repo_root, timeout=timeout)
    dirty, diff_entries = diff_worktree_snapshots(before_snapshot, after_snapshot)
    return results, dirty, diff_entries


def _collect_base_diff(
    repo_root: Path,
    base_ref: str,
    timeout: int,
) -> tuple[list[str], list[RenameEntry], list[RenameEntry], set[str], str]:
    """--base <ref> モードの差分データを収集する。"""
    base_sha = validate_base_ref(repo_root, base_ref, timeout=timeout)
    diff_range = f"{base_sha}...HEAD"
    ns = _run_cmd(
        ["git", "-c", "core.quotePath=false", "diff", "--raw", "-z", "-M", diff_range, "--"],
        cwd=repo_root,
        timeout=timeout,
    )
    if ns.returncode != 0:
        raise ReviewContextError(f"git diff ({base_ref}...HEAD) の取得に失敗しました: {ns.stderr.strip()}")
    paths, pure_renames, modified_renames = parse_raw_diff(ns.stdout)

    numstat = _run_cmd(
        ["git", "-c", "core.quotePath=false", "diff", "--numstat", "-z", "-M", diff_range, "--"],
        cwd=repo_root,
        timeout=timeout,
    )
    binaries = parse_numstat_binaries(numstat.stdout) if numstat.returncode == 0 else set()

    diff_proc = _run_cmd(
        [
            "git",
            "-c",
            "core.quotePath=false",
            "-c",
            "diff.mnemonicPrefix=false",
            "-c",
            "diff.noprefix=false",
            "diff",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "-M",
            "-U0",
            diff_range,
            "--",
        ],
        cwd=repo_root,
        timeout=timeout,
    )
    if diff_proc.returncode != 0:
        raise ReviewContextError(f"git diff 本文の取得に失敗しました: {diff_proc.stderr.strip()}")

    return paths, pure_renames, modified_renames, binaries, diff_proc.stdout


def _collect_working_tree_diff(
    repo_root: Path,
    timeout: int,
) -> tuple[list[str], list[RenameEntry], list[RenameEntry], list[str], set[str], str]:
    """--working-tree モードの未コミット変更と未追跡ファイルを収集する。"""
    status_entries = git_status_porcelain(repo_root, timeout=timeout)
    untracked = sorted(
        _normalize_rel_path(entry.path)
        for entry in status_entries
        if entry.xy == "??"
    )

    if has_head_commit(repo_root, timeout=timeout):
        base_args = ["HEAD"]
    else:
        base_args = [EMPTY_TREE_OID]

    ns = _run_cmd(
        ["git", "-c", "core.quotePath=false", "diff", "--raw", "-z", "-M", *base_args, "--"],
        cwd=repo_root,
        timeout=timeout,
    )
    if ns.returncode != 0:
        raise ReviewContextError(f"作業ツリー diff の取得に失敗しました: {ns.stderr.strip()}")
    paths, pure_renames, modified_renames = parse_raw_diff(ns.stdout)

    numstat = _run_cmd(
        ["git", "-c", "core.quotePath=false", "diff", "--numstat", "-z", "-M", *base_args, "--"],
        cwd=repo_root,
        timeout=timeout,
    )
    binaries = parse_numstat_binaries(numstat.stdout) if numstat.returncode == 0 else set()

    diff_proc = _run_cmd(
        [
            "git",
            "-c",
            "core.quotePath=false",
            "-c",
            "diff.mnemonicPrefix=false",
            "-c",
            "diff.noprefix=false",
            "diff",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "-M",
            "-U0",
            *base_args,
            "--",
        ],
        cwd=repo_root,
        timeout=timeout,
    )
    if diff_proc.returncode != 0:
        raise ReviewContextError(f"作業ツリー diff 本文の取得に失敗しました: {diff_proc.stderr.strip()}")

    return paths, pure_renames, modified_renames, untracked, binaries, diff_proc.stdout


def _collect_pr_diff(
    repo_root: Path,
    pr_ref: str,
    timeout: int,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = _run_cmd,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> tuple[list[str], list[RenameEntry], list[RenameEntry], set[str], str, str | None]:
    """--pr <num-or-url> モードで gh CLI 経由の Read-Only 差分とメタデータを取得する。"""
    validated_pr = validate_pr_ref(pr_ref)
    if not which_fn("gh"):
        raise ReviewContextError("--pr の利用には gh CLI が必要です。")
    view_proc = runner(
        ["gh", "pr", "view", "--json", "files,headRefOid", "--", validated_pr],
        cwd=repo_root,
        timeout=timeout,
    )
    if view_proc.returncode != 0:
        raise ReviewContextError(f"gh pr view の取得に失敗しました: {view_proc.stderr.strip()}")
    try:
        payload = json.loads(view_proc.stdout)
    except json.JSONDecodeError as exc:
        raise ReviewContextError(f"gh pr view の JSON 解析に失敗しました: {exc}") from exc
    paths = [
        _normalize_rel_path(str(item.get("path", "")))
        for item in payload.get("files", [])
        if isinstance(item, dict) and item.get("path")
    ]
    head_ref_oid = str(payload.get("headRefOid") or "").strip() or None

    diff_proc = runner(["gh", "pr", "diff", "--", validated_pr], cwd=repo_root, timeout=timeout)
    if diff_proc.returncode != 0:
        raise ReviewContextError(f"gh pr diff の取得に失敗しました: {diff_proc.stderr.strip()}")

    pure_renames, modified_renames, binaries = parse_diff_metadata(diff_proc.stdout, paths)
    pure_new_paths = {r.new_path for r in pure_renames}
    filtered_paths = [p for p in paths if p not in pure_new_paths]
    return filtered_paths, pure_renames, modified_renames, binaries, diff_proc.stdout, head_ref_oid


def build_review_context(
    *,
    repo_root: Path,
    mode: str,
    target: str,
    run_checks: bool = False,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    check_candidates_override: list[tuple[str, list[str], bool]] | None = None,
    which_fn: Callable[[str], str | None] = shutil.which,
    pr_collector: Callable[..., Any] | None = None,
) -> ReviewContext:
    """指定モードでコードレビュー用プリフライトコンテキストを組み立てる。"""
    untracked_files: list[str] = []
    pure_renames: list[RenameEntry] = []
    modified_renames: list[RenameEntry] = []
    binaries: set[str] = set()
    pr_head_oid: str | None = None
    warnings: list[str] = []

    if mode == "base":
        paths, pure_renames, modified_renames, binaries, diff_text = _collect_base_diff(
            repo_root, target, timeout
        )
    elif mode == "working-tree":
        paths, pure_renames, modified_renames, untracked_files, binaries, diff_text = (
            _collect_working_tree_diff(repo_root, timeout)
        )
    elif mode == "pr":
        collector = pr_collector or _collect_pr_diff
        paths, pure_renames, modified_renames, binaries, diff_text, pr_head_oid = collector(
            repo_root, target, timeout
        )
    else:
        raise ReviewContextError(f"未対応のモードです: {mode}")

    all_changed = sorted(set(paths) | set(untracked_files))
    all_changed_with_renames = sorted(
        set(all_changed)
        | {r.new_path for r in pure_renames}
        | {r.old_path for r in pure_renames}
        | {r.new_path for r in modified_renames}
        | {r.old_path for r in modified_renames}
    )
    governance_candidate_dirs = _candidate_dir_relpaths(all_changed_with_renames)
    governance_review_paths = {
        p for p in all_changed_with_renames if _is_governance_doc_path(p, governance_candidate_dirs)
    }
    governance_renames = [
        r
        for r in pure_renames
        if _is_governance_doc_path(r.old_path, governance_candidate_dirs)
        or _is_governance_doc_path(r.new_path, governance_candidate_dirs)
    ]
    if governance_renames:
        governance_rename_ids = {id(r) for r in governance_renames}
        pure_renames = [r for r in pure_renames if id(r) not in governance_rename_ids]
        modified_renames.extend(governance_renames)
    governance_required_paths = governance_review_paths | {r.new_path for r in governance_renames}

    # モードに応じた linguist-generated 属性参照先の決定
    if mode == "working-tree":
        generated_set, attr_warn = check_linguist_generated(repo_root, all_changed, timeout=timeout)
    elif mode == "base":
        generated_set, attr_warn = check_linguist_generated(
            repo_root, all_changed, source_rev="HEAD", timeout=timeout
        )
    else:
        if pr_head_oid and commit_exists(repo_root, pr_head_oid, timeout=timeout):
            generated_set, attr_warn = check_linguist_generated(
                repo_root, all_changed, source_rev=pr_head_oid, timeout=timeout
            )
        else:
            generated_set = set()
            attr_warn = (
                "対象 PR の head コミットがローカルに存在しないため、ローカル属性による "
                "linguist-generated 除外をスキップしました。"
            )
    if attr_warn:
        warnings.append(attr_warn)
    if any(p == ".gitattributes" or p.endswith("/.gitattributes") for p in all_changed_with_renames):
        generated_set = set()
        warnings.append(
            "差分に .gitattributes の変更が含まれるため、linguist-generated 除外を無効化しました。"
        )

    lockfile_set = {p for p in all_changed if is_lockfile(p)}
    untracked_binary_set = detect_untracked_binaries(repo_root, untracked_files)
    binary_set = {p for p in all_changed if p in binaries} | untracked_binary_set

    changed_manifests = [p for p in all_changed_with_renames if is_manifest(p)]

    if mode == "working-tree":
        governance_docs = discover_governance_docs(repo_root, all_changed_with_renames)
        governance_doc_contents, governance_warnings = read_governance_docs_from_worktree(
            repo_root, governance_docs
        )
    else:
        governance_source_rev: str | None
        if mode == "base":
            governance_source_rev = resolve_head_sha(repo_root, timeout=timeout)
        else:
            governance_source_rev = pr_head_oid
        if governance_source_rev and commit_exists(repo_root, governance_source_rev, timeout=timeout):
            governance_docs, governance_doc_contents, governance_warnings = (
                discover_governance_docs_at_revision(
                    repo_root,
                    governance_source_rev,
                    all_changed_with_renames,
                    timeout=timeout,
                )
            )
        else:
            governance_docs = []
            governance_doc_contents = {}
            if mode == "pr":
                governance_warnings = [
                    "対象 PR の head コミットがローカルに存在しないため、規約文書を取得できませんでした。"
                    "ローカル作業ツリーの規約には代用していません。"
                ]
            else:
                governance_warnings = [
                    "HEAD コミットを解決できないため、規約文書を取得できませんでした。"
                    "ローカル作業ツリーの規約には代用していません。"
                ]
    warnings.extend(governance_warnings)

    governance_required_paths.update(set(governance_docs).intersection(all_changed))
    generated_set -= governance_required_paths
    lockfile_set -= governance_required_paths
    binary_set -= governance_required_paths
    excluded_all = generated_set | lockfile_set | binary_set
    substantive_file_set = {p for p in all_changed if p not in excluded_all}
    substantive_file_set.update(p for p in governance_required_paths if p not in excluded_all)
    substantive_files = sorted(substantive_file_set)

    # 機密ファイルパス自体の変更検出（実値は読まない）
    secret_findings: list[SecretFinding] = []
    for p in all_changed_with_renames:
        path_kind = decision_hygiene.classify_secret_path(p)
        if path_kind is not None:
            label = "機密 .env ファイルパス" if path_kind == "env" else "機密鍵・認証情報ファイルパス"
            secret_findings.append(SecretFinding(file=p, line=None, kinds=[label]))

    diff_secrets, diff_hints, diff_truncated = scan_unified_diff_additions(
        diff_text, excluded_all
    )
    secret_findings.extend(diff_secrets)

    remaining_hints = max(0, MAX_DANGEROUS_HINTS - len(diff_hints))
    ut_secrets, ut_hints, ut_truncated = scan_untracked_files(
        repo_root,
        untracked_files,
        excluded_all,
        max_hints=remaining_hints,
    )
    secret_findings.extend(ut_secrets)
    dangerous_hints = diff_hints + ut_hints
    hints_truncated = diff_truncated or ut_truncated

    candidates = (
        check_candidates_override
        if check_candidates_override is not None
        else detect_check_candidates(repo_root, which_fn=which_fn)
    )

    dirty_after = False
    dirty_diff: list[str] = []
    checks_actually_executed = False

    if run_checks:
        skip_reason: str | None = None
        if mode == "pr":
            local_head = resolve_head_sha(repo_root, timeout=timeout)
            current_status = git_status_porcelain(repo_root, timeout=timeout)
            if not pr_head_oid or local_head != pr_head_oid or current_status:
                skip_reason = (
                    "ローカル作業ツリーが対象 PR の head コミットと一致しないため検証をスキップしました。"
                )
        elif mode == "base":
            current_status = git_status_porcelain(repo_root, timeout=timeout)
            if current_status:
                skip_reason = (
                    "未コミット変更が存在し、比較対象の HEAD と作業ツリーが一致しないため検証をスキップしました。"
                )

        if skip_reason is not None:
            warnings.append(skip_reason)
            checks = [
                CheckResult(
                    name=name,
                    command=command,
                    status="SKIP",
                    exit_code=None,
                    summary=skip_reason,
                )
                for name, command, _auto in candidates
            ]
        else:
            checks_actually_executed = True
            checks, dirty_after, dirty_diff = execute_checks(
                repo_root,
                candidates,
                timeout=timeout,
                which_fn=which_fn,
            )
            if dirty_after:
                warnings.append(
                    "検証コマンド実行後に作業ツリー（ファイル内容・モード・インデックス）の変化を検知しました（非破壊制約の侵害疑い）。"
                )
    else:
        checks = [
            CheckResult(
                name=name,
                command=command,
                status="SKIP",
                exit_code=None,
                summary="--run-checks 未指定（候補検出のみ）",
            )
            for name, command, _auto in candidates
        ]

    return ReviewContext(
        repo_root=str(repo_root),
        mode=mode,
        target=target,
        substantive_files=substantive_files,
        pure_renames=pure_renames,
        modified_renames=modified_renames,
        untracked_files=untracked_files,
        excluded_generated=sorted(generated_set),
        excluded_lockfiles=sorted(lockfile_set),
        excluded_binaries=sorted(binary_set),
        changed_manifests=changed_manifests,
        governance_docs=governance_docs,
        governance_doc_contents=governance_doc_contents,
        secret_findings=secret_findings,
        dangerous_api_hints=dangerous_hints,
        dangerous_api_hints_truncated=hints_truncated,
        checks=checks,
        checks_executed=checks_actually_executed,
        working_tree_dirty_after_checks=dirty_after,
        working_tree_diff_after_checks=dirty_diff,
        warnings=warnings,
    )


def render_markdown(ctx: ReviewContext) -> str:
    """ReviewContext を Markdown 形式のサマリへ整形する。"""
    lines: list[str] = [
        "# コードレビュー プリフライト結果",
        "",
        f"- **対象モード**: `{ctx.mode}` (`{ctx.target}`)",
        f"- **実質レビュー対象**: {len(ctx.substantive_files)} 件",
        f"- **純粋リネーム (R100)**: {len(ctx.pure_renames)} 件",
        f"- **移動＋実質変更 (R<100)**: {len(ctx.modified_renames)} 件",
        f"- **除外 (生成 / ロック / バイナリ)**: {len(ctx.excluded_generated)} / {len(ctx.excluded_lockfiles)} / {len(ctx.excluded_binaries)} 件",
        f"- **シークレット検出候補**: {len(ctx.secret_findings)} 件",
        f"- **危険 API ヒント**: {len(ctx.dangerous_api_hints)} 件",
        "",
    ]

    if ctx.warnings:
        lines.append("## 警告")
        lines.append("")
        for warn in ctx.warnings:
            lines.append(f"- {warn}")
        lines.append("")

    if ctx.governance_docs:
        lines.append("## 検出した規約・セキュリティ文書")
        lines.append("")
        for doc in ctx.governance_docs:
            lines.append(f"- `{doc}`")
        lines.append("")

    if ctx.substantive_files:
        lines.append("## 実質レビュー対象ファイル")
        lines.append("")
        for path in ctx.substantive_files:
            lines.append(f"- `{path}`")
        lines.append("")

    if ctx.pure_renames:
        lines.append("## 純粋リネーム (R100)")
        lines.append("")
        for item in ctx.pure_renames:
            lines.append(f"- `{item.old_path}` -> `{item.new_path}` (R{item.similarity})")
        lines.append("")

    if ctx.secret_findings:
        lines.append("## シークレット検出候補（実値非表示）")
        lines.append("")
        for finding in ctx.secret_findings:
            loc = f"{finding.file}:{finding.line}" if finding.line is not None else finding.file
            lines.append(f"- `{loc}`: {', '.join(finding.kinds)}")
        lines.append("")

    lines.append("## 機械検証結果")
    lines.append("")
    lines.append("| 検証項目 | コマンド | 結果 | 要点 |")
    lines.append("| :--- | :--- | :--- | :--- |")
    if ctx.checks:
        for chk in ctx.checks:
            cmd_str = " ".join(chk.command)
            lines.append(f"| {chk.name} | `{cmd_str}` | {chk.status} | {chk.summary} |")
    else:
        lines.append("| 検出なし | - | SKIP | 対応する check-only 検証候補を未検出 |")
    lines.append("")

    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    """CLI 引数パーサーを構築する。"""
    parser = argparse.ArgumentParser(
        description="実証的・非破壊コードレビュー用 Read-Only プリフライト CLI"
    )
    target_group = parser.add_mutually_exclusive_group()
    target_group.add_argument("--base", help="比較ベース参照（例: main, origin/main）")
    target_group.add_argument(
        "--working-tree",
        action="store_true",
        help="未コミット変更と未追跡ファイルを対象にする",
    )
    target_group.add_argument("--pr", help="PR 番号または URL（gh CLI 経由・Read-Only）")

    parser.add_argument("--repo-root", help="対象 Git リポジトリのルートパス（省略時はカレントから解決）")
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        help="出力形式（既定: json）",
    )
    parser.add_argument("--output", help="出力先ファイルパス（BOM なし UTF-8・LF で書き出し）")
    parser.add_argument(
        "--run-checks",
        action="store_true",
        help="ホワイトリスト範囲の check-only 検証コマンドを実行し、前後スナップショットを検証する",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"コマンド実行タイムアウト秒数（既定: {DEFAULT_TIMEOUT_SECONDS}）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI エントリーポイント。"""
    decision_hygiene.configure_utf8_stdio()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.timeout <= 0:
        print("エラー: --timeout には 1 以上の整数を指定してください。", file=sys.stderr)
        return 2

    try:
        repo_root = resolve_repo_root(args.repo_root, timeout=args.timeout)
        if args.working_tree:
            mode, target = "working-tree", "HEAD"
        elif args.pr:
            mode, target = "pr", args.pr
        else:
            mode, target = "base", args.base or "main"

        ctx = build_review_context(
            repo_root=repo_root,
            mode=mode,
            target=target,
            run_checks=args.run_checks,
            timeout=args.timeout,
        )
    except ReviewContextError as exc:
        print(f"エラー: {exc}", file=sys.stderr)
        return 2

    if args.format == "markdown":
        rendered = render_markdown(ctx)
    else:
        rendered = json.dumps(asdict(ctx), ensure_ascii=False, indent=2) + "\n"

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8", newline="\n")
    else:
        sys.stdout.write(rendered)

    return 1 if ctx.working_tree_dirty_after_checks else 0


if __name__ == "__main__":
    sys.exit(main())
