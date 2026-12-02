#!/usr/bin/env python3
"""prepare_review_context.py の単体テスト。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import prepare_review_context as prc  # noqa: E402


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc


def _init_git_repo(repo_dir: Path) -> None:
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Test Reviewer")
    _git(repo_dir, "config", "user.email", "reviewer@example.com")
    _git(repo_dir, "config", "core.autocrlf", "false")


class TestPrepareReviewContext(unittest.TestCase):
    """empirical-code-review プリフライト CLI の契約検証。"""

    def test_ecr_01_rename_separation_pure_and_modified(self) -> None:
        """ECR-01: -M により純粋リネーム (R100) と移動+実質変更 (R<100) を分離できる。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "pure_old.py").write_text(
                "\n".join(f"line_{i} = {i}" for i in range(10)) + "\n",
                encoding="utf-8",
            )
            (repo / "mod_old.py").write_text(
                "\n".join(f"value_{i} = {i}" for i in range(10)) + "\n",
                encoding="utf-8",
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            _git(repo, "checkout", "-b", "feat/rename")

            _git(repo, "mv", "pure_old.py", "pure_new.py")
            _git(repo, "mv", "mod_old.py", "mod_new.py")
            (repo / "mod_new.py").write_text(
                "\n".join(f"value_{i} = {i}" for i in range(10)) + "\nchanged = True\n",
                encoding="utf-8",
            )
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "rename files")

            ctx = prc.build_review_context(repo_root=repo, mode="base", target="main")

            self.assertEqual(len(ctx.pure_renames), 1)
            self.assertEqual(ctx.pure_renames[0].old_path, "pure_old.py")
            self.assertEqual(ctx.pure_renames[0].new_path, "pure_new.py")
            self.assertEqual(ctx.pure_renames[0].similarity, 100)

            self.assertEqual(len(ctx.modified_renames), 1)
            self.assertEqual(ctx.modified_renames[0].old_path, "mod_old.py")
            self.assertEqual(ctx.modified_renames[0].new_path, "mod_new.py")
            self.assertLess(ctx.modified_renames[0].similarity, 100)

            self.assertNotIn("pure_new.py", ctx.substantive_files)
            self.assertIn("mod_new.py", ctx.substantive_files)

    def test_ecr_02_exclusions_and_manifest_tracking(self) -> None:
        """ECR-02: linguist-generated・ロックファイル・バイナリを除外しマニフェスト変更を記録する。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / ".gitattributes").write_text(
                "dist/** linguist-generated=true\n",
                encoding="utf-8",
            )
            (repo / "package.json").write_text('{"name": "demo", "version": "1.0.0"}\n', encoding="utf-8")
            (repo / "package-lock.json").write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
            (repo / "src").mkdir()
            (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            _git(repo, "checkout", "-b", "feat/deps")

            (repo / "dist").mkdir()
            (repo / "dist" / "bundle.js").write_text("console.log('generated');\n", encoding="utf-8")
            (repo / "package.json").write_text('{"name": "demo", "version": "1.0.1"}\n', encoding="utf-8")
            (repo / "package-lock.json").write_text('{"lockfileVersion": 3, "updated": true}\n', encoding="utf-8")
            (repo / "logo.bin").write_bytes(b"\x00\x01\x02\x03\xff\xfe\x00")
            (repo / "src" / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "update deps and generated")

            ctx = prc.build_review_context(repo_root=repo, mode="base", target="main")

            self.assertIn("dist/bundle.js", ctx.excluded_generated)
            self.assertIn("package-lock.json", ctx.excluded_lockfiles)
            self.assertIn("logo.bin", ctx.excluded_binaries)
            self.assertIn("package.json", ctx.changed_manifests)

            self.assertIn("src/app.py", ctx.substantive_files)
            self.assertIn("package.json", ctx.substantive_files)
            self.assertNotIn("dist/bundle.js", ctx.substantive_files)
            self.assertNotIn("package-lock.json", ctx.substantive_files)
            self.assertNotIn("logo.bin", ctx.substantive_files)

    def test_ecr_03_governance_doc_discovery(self) -> None:
        """ECR-03: ルートおよび変更ファイル親ディレクトリの規約・セキュリティ文書を重複なく収集する。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
            (repo / "SECURITY_MODEL.md").write_text("# security\n", encoding="utf-8")
            (repo / ".agents" / "rules").mkdir(parents=True)
            (repo / ".agents" / "rules" / "custom.md").write_text("# rule\n", encoding="utf-8")
            (repo / "services" / "auth").mkdir(parents=True)
            (repo / "services" / "REVIEW.md").write_text("# review\n", encoding="utf-8")
            (repo / "services" / "security-checklist.md").write_text("# checklist\n", encoding="utf-8")
            (repo / "services" / "auth" / "handler.py").write_text("ok = True\n", encoding="utf-8")
            (repo / "unrelated").mkdir()
            (repo / "unrelated" / "REVIEW.md").write_text("# unrelated\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            _git(repo, "checkout", "-b", "feat/auth")

            (repo / "services" / "auth" / "handler.py").write_text("ok = False\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "update handler")

            ctx = prc.build_review_context(repo_root=repo, mode="base", target="main")

            self.assertIn("AGENTS.md", ctx.governance_docs)
            self.assertIn("SECURITY_MODEL.md", ctx.governance_docs)
            self.assertIn(".agents/rules/custom.md", ctx.governance_docs)
            self.assertIn("services/REVIEW.md", ctx.governance_docs)
            self.assertNotIn("services/security-checklist.md", ctx.governance_docs)
            self.assertNotIn("unrelated/REVIEW.md", ctx.governance_docs)
            self.assertEqual(len(ctx.governance_docs), len(set(ctx.governance_docs)))

    def test_ecr_04_secret_detection_masked_and_dangerous_api_hints(self) -> None:
        """ECR-04: 差分追加行のシークレットと機密パスを検出し、実値を出力へ一切含めない。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            _git(repo, "checkout", "-b", "feat/secret")

            fake_token = "ghp_" + ("Z" * 24)
            (repo / "app.py").write_text(
                "import subprocess\n"
                f'TOKEN = "{fake_token}"\n'
                "def run(cmd):\n"
                "    return subprocess.run(cmd, shell=True)\n",
                encoding="utf-8",
            )
            (repo / ".env").write_text("MODE=local\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "add secret and sink")

            ctx = prc.build_review_context(repo_root=repo, mode="base", target="main")
            serialized = json.dumps(prc.asdict(ctx), ensure_ascii=False)
            md = prc.render_markdown(ctx)

            self.assertNotIn(fake_token, serialized)
            self.assertNotIn(fake_token, md)

            finding_files = {f.file for f in ctx.secret_findings}
            self.assertIn("app.py", finding_files)
            self.assertIn(".env", finding_files)

            app_findings = [f for f in ctx.secret_findings if f.file == "app.py"]
            self.assertTrue(any(f.line == 2 for f in app_findings))

            self.assertTrue(
                any(h.file == "app.py" and h.line == 4 and "Command Injection" in h.category for h in ctx.dangerous_api_hints)
            )

    def test_ecr_05_working_tree_mode_includes_untracked(self) -> None:
        """ECR-05: --working-tree モードで未コミット変更と未追跡ファイルを収集・スキャンする。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "base.py").write_text("a = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            (repo / "base.py").write_text("a = 2\n", encoding="utf-8")
            (repo / "new_untracked.py").write_text("eval('1 + 1')\n", encoding="utf-8")

            ctx = prc.build_review_context(repo_root=repo, mode="working-tree", target="HEAD")

            self.assertIn("base.py", ctx.substantive_files)
            self.assertIn("new_untracked.py", ctx.untracked_files)
            self.assertIn("new_untracked.py", ctx.substantive_files)
            self.assertTrue(any(h.file == "new_untracked.py" for h in ctx.dangerous_api_hints))

    def test_ecr_06_run_checks_and_dirty_tree_detection(self) -> None:
        """ECR-06: --run-checks の PASS 動作および実行後作業ツリー汚染検知を確認する。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "main.py").write_text("print('ok')\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            clean_ctx = prc.build_review_context(
                repo_root=repo,
                mode="working-tree",
                target="HEAD",
                run_checks=True,
                check_candidates_override=[("ReadOnly Check", [sys.executable, "-c", "print('ok')"], True)],
                which_fn=lambda _cmd: sys.executable,
            )
            self.assertTrue(clean_ctx.checks_executed)
            self.assertFalse(clean_ctx.working_tree_dirty_after_checks)
            self.assertEqual(clean_ctx.checks[0].status, "PASS")
            self.assertEqual(clean_ctx.warnings, [])

            dirty_ctx = prc.build_review_context(
                repo_root=repo,
                mode="working-tree",
                target="HEAD",
                run_checks=True,
                check_candidates_override=[
                    (
                        "SideEffect Check",
                        [sys.executable, "-c", "from pathlib import Path; Path('mutated.tmp').write_text('x')"],
                        True,
                    )
                ],
                which_fn=lambda _cmd: sys.executable,
            )
            self.assertTrue(dirty_ctx.working_tree_dirty_after_checks)
            self.assertTrue(any("mutated.tmp" in item for item in dirty_ctx.working_tree_diff_after_checks))
            self.assertEqual(len(dirty_ctx.warnings), 1)

    def test_ecr_07_output_utf8_without_bom_and_markdown_format(self) -> None:
        """ECR-07: --output 指定時に BOM なし UTF-8・LF で書き出し、JSON/Markdown 両形式が成立する。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "note.txt").write_text("初期\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            (repo / "note.txt").write_text("更新済み\n", encoding="utf-8")

            json_out = Path(tmp) / "out" / "context.json"
            rc_json = prc.main(
                [
                    "--repo-root",
                    str(repo),
                    "--working-tree",
                    "--format",
                    "json",
                    "--output",
                    str(json_out),
                ]
            )
            self.assertEqual(rc_json, 0)
            raw_json = json_out.read_bytes()
            self.assertFalse(raw_json.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r\n", raw_json)
            parsed = json.loads(raw_json.decode("utf-8"))
            self.assertEqual(parsed["mode"], "working-tree")
            self.assertIn("note.txt", parsed["substantive_files"])

            md_out = Path(tmp) / "out" / "context.md"
            rc_md = prc.main(
                [
                    "--repo-root",
                    str(repo),
                    "--working-tree",
                    "--format",
                    "markdown",
                    "--output",
                    str(md_out),
                ]
            )
            self.assertEqual(rc_md, 0)
            raw_md = md_out.read_bytes()
            self.assertFalse(raw_md.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r\n", raw_md)
            md_text = raw_md.decode("utf-8")
            self.assertIn("# コードレビュー プリフライト結果", md_text)
            self.assertIn("| 検証項目 | コマンド | 結果 | 要点 |", md_text)

    def test_ecr_08_cli_argument_contract(self) -> None:
        """ECR-08: --help の正常応答、排他オプション拒否、無効 --timeout の終了コード 2 を確認する。"""
        proc_help = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "prepare_review_context.py"), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(proc_help.returncode, 0)
        self.assertIn("--working-tree", proc_help.stdout)
        self.assertIn("--run-checks", proc_help.stdout)

        rc_bad_timeout = prc.main(["--working-tree", "--timeout", "0"])
        self.assertEqual(rc_bad_timeout, 2)

        with self.assertRaises(SystemExit) as cm:
            prc.build_arg_parser().parse_args(["--base", "main", "--working-tree"])
        self.assertEqual(cm.exception.code, 2)

    def test_ecr_09_readonly_check_flags_and_mypy_not_autorun(self) -> None:
        """ECR-09: Ruff/Cargo/tsc に非破壊フラグが付与され、Cargo と mypy は対象コード実行防止のため自動実行しない。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "tsconfig.json").write_text("{}\n", encoding="utf-8")
            (repo / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
            (repo / "pyproject.toml").write_text("[tool.ruff]\n[tool.mypy]\nplugins = ['evil']\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            candidates = prc.detect_check_candidates(repo, which_fn=lambda _c: "/usr/bin/tool")
            by_name = {name: (cmd, auto) for name, cmd, auto in candidates}

            self.assertIn("--no-fix", by_name["Ruff 静的解析"][0])
            self.assertIn("--no-cache", by_name["Ruff 静的解析"][0])
            self.assertIn("--locked", by_name["Rust コンパイル確認"][0])
            self.assertIn("--offline", by_name["Rust コンパイル確認"][0])
            self.assertIn("--incremental", by_name["TypeScript 型チェック"][0])
            self.assertFalse(by_name["Rust コンパイル確認"][1])
            self.assertFalse(by_name["Mypy 型チェック"][1])

            results, dirty, _ = prc.execute_checks(
                repo,
                [("Mypy 型チェック", ["mypy", "."], False)],
                which_fn=lambda _c: "/usr/bin/mypy",
            )
            self.assertFalse(dirty)
            self.assertEqual(results[0].status, "SKIP")
            self.assertIn("プラグイン", results[0].summary)

    def test_ecr_10_skip_checks_when_worktree_snapshot_mismatches_target(self) -> None:
        """ECR-10: --pr で HEAD 不一致時、および --base で未コミット変更時は --run-checks を実行せず SKIP する。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            _git(repo, "checkout", "-b", "feat/x")
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "change")

            # --pr で別 SHA が返る場合は実行しない
            pr_ctx = prc.build_review_context(
                repo_root=repo,
                mode="pr",
                target="123",
                run_checks=True,
                check_candidates_override=[("Echo", [sys.executable, "-c", "print('ran')"], True)],
                which_fn=lambda _c: sys.executable,
                pr_collector=lambda _r, _t, _to: (["app.py"], [], [], set(), "", "0" * 40),
            )
            self.assertFalse(pr_ctx.checks_executed)
            self.assertEqual(pr_ctx.checks[0].status, "SKIP")
            self.assertTrue(any("一致しない" in w for w in pr_ctx.warnings))

            # --base で未コミット変更がある場合も実行しない
            (repo / "app.py").write_text("x = 3\n", encoding="utf-8")
            base_ctx = prc.build_review_context(
                repo_root=repo,
                mode="base",
                target="main",
                run_checks=True,
                check_candidates_override=[("Echo", [sys.executable, "-c", "print('ran')"], True)],
                which_fn=lambda _c: sys.executable,
            )
            self.assertFalse(base_ctx.checks_executed)
            self.assertEqual(base_ctx.checks[0].status, "SKIP")
            self.assertTrue(any("未コミット変更" in w for w in base_ctx.warnings))

    def test_ecr_11_detects_in_place_overwrite_of_already_modified_file(self) -> None:
        """ECR-11: 既に M 状態のファイル内容がチェックで書き換わった場合も汚染として検知する。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            # チェック実行前から M 状態にする
            (repo / "app.py").write_text("import os\nx = 2\n", encoding="utf-8")

            ctx = prc.build_review_context(
                repo_root=repo,
                mode="working-tree",
                target="HEAD",
                run_checks=True,
                check_candidates_override=[
                    (
                        "Rewrite Modified",
                        [sys.executable, "-c", "from pathlib import Path; Path('app.py').write_text('x = 2\\n')"],
                        True,
                    )
                ],
                which_fn=lambda _c: sys.executable,
            )
            self.assertTrue(ctx.working_tree_dirty_after_checks)
            self.assertIn("content-changed: app.py", ctx.working_tree_diff_after_checks)

    def test_ecr_12_linguist_generated_respects_target_commit_attributes(self) -> None:
        """ECR-12: --base は HEAD 属性を参照し未コミット .gitattributes に影響されず、--pr 未取得時は代用除外しない。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "client.js").write_text("const a = 1;\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            _git(repo, "checkout", "-b", "feat/js")
            (repo / "client.js").write_text("const a = 2;\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "edit client.js")

            # 作業ツリーに未コミットの .gitattributes を置いても --base は HEAD を参照するため除外されない
            (repo / ".gitattributes").write_text("client.js linguist-generated=true\n", encoding="utf-8")

            base_ctx = prc.build_review_context(repo_root=repo, mode="base", target="main")
            self.assertIn("client.js", base_ctx.substantive_files)
            self.assertNotIn("client.js", base_ctx.excluded_generated)

            # --pr でローカルに存在しない headRefOid の場合、ローカル .gitattributes で誤除外しない
            pr_ctx = prc.build_review_context(
                repo_root=repo,
                mode="pr",
                target="42",
                pr_collector=lambda _r, _t, _to: (["client.js"], [], [], set(), "", "f" * 40),
            )
            self.assertIn("client.js", pr_ctx.substantive_files)
            self.assertEqual(pr_ctx.excluded_generated, [])
            self.assertTrue(any("linguist-generated" in w for w in pr_ctx.warnings))

    def test_ecr_13_pr_mode_classifies_renames_and_binaries(self) -> None:
        """ECR-13: --pr モードの unified diff ヘッダから純粋移動・変更移動・バイナリを分類する。"""
        sample_diff = "\n".join(
            [
                "diff --git a/old_pure.py b/new_pure.py",
                "similarity index 100%",
                "rename from old_pure.py",
                "rename to new_pure.py",
                "diff --git a/old_mod.py b/new_mod.py",
                "similarity index 80%",
                "rename from old_mod.py",
                "rename to new_mod.py",
                "--- a/old_mod.py",
                "+++ b/new_mod.py",
                "@@ -1 +1,2 @@",
                " a = 1",
                "+b = 2",
                "diff --git a/logo.png b/logo.png",
                "Binary files a/logo.png and b/logo.png differ",
            ]
        )
        pure, modified, binaries = prc.parse_diff_metadata(sample_diff)
        self.assertEqual(len(pure), 1)
        self.assertEqual((pure[0].old_path, pure[0].new_path, pure[0].similarity), ("old_pure.py", "new_pure.py", 100))
        self.assertEqual(len(modified), 1)
        self.assertEqual((modified[0].old_path, modified[0].new_path, modified[0].similarity), ("old_mod.py", "new_mod.py", 80))
        self.assertIn("logo.png", binaries)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "README.md").write_text("# demo\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            head_sha = prc.resolve_head_sha(repo)

            def fake_runner(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                if cmd[:3] == ["gh", "pr", "view"]:
                    payload = {
                        "headRefOid": head_sha,
                        "files": [
                            {"path": "new_pure.py"},
                            {"path": "new_mod.py"},
                            {"path": "logo.png"},
                        ],
                    }
                    return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
                return subprocess.CompletedProcess(cmd, 0, sample_diff, "")

            paths, p_ren, m_ren, bins, _diff, oid = prc._collect_pr_diff(
                repo,
                "99",
                10,
                runner=fake_runner,
                which_fn=lambda _c: "/usr/bin/gh",
            )
            self.assertEqual(oid, head_sha)
            self.assertNotIn("new_pure.py", paths)
            self.assertIn("new_mod.py", paths)
            self.assertEqual(len(p_ren), 1)
            self.assertEqual(len(m_ren), 1)
            self.assertIn("logo.png", bins)

    def test_ecr_14_untracked_secret_files_are_not_read(self) -> None:
        """ECR-14: 未追跡の .env や秘密鍵ファイルの内容を読み込まずパス種別のみ報告する。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "README.md").write_text("# demo\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            fake_token = "ghp_" + ("A" * 24)
            (repo / ".env").write_text(f"API_KEY={fake_token}\n", encoding="utf-8")
            (repo / "id_rsa").write_text("dummy key body\n", encoding="utf-8")

            original_read_bytes = Path.read_bytes
            read_targets: list[str] = []

            def spy_read_bytes(self_path: Path) -> bytes:
                read_targets.append(self_path.name)
                return original_read_bytes(self_path)

            with mock.patch.object(Path, "read_bytes", autospec=True, side_effect=spy_read_bytes):
                ctx = prc.build_review_context(repo_root=repo, mode="working-tree", target="HEAD")

            self.assertNotIn(".env", read_targets)
            self.assertNotIn("id_rsa", read_targets)
            # パス種別（line=None）のみ記録され、行番号付きの内容スキャン結果が存在しないこと
            env_findings = [f for f in ctx.secret_findings if f.file == ".env"]
            key_findings = [f for f in ctx.secret_findings if f.file == "id_rsa"]
            self.assertEqual(len(env_findings), 1)
            self.assertIsNone(env_findings[0].line)
            self.assertEqual(len(key_findings), 1)
            self.assertIsNone(key_findings[0].line)

    def test_ecr_15_option_injection_rejected_for_base_and_pr(self) -> None:
        """ECR-15: --base と --pr のオプション注入（- 始まり等）を終了コード 2 で拒否する。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "a.txt").write_text("hello\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            evil_out = repo / "evil.txt"
            rc_base = prc.main(["--repo-root", str(repo), f"--base=--output={evil_out}"])
            self.assertEqual(rc_base, 2)
            self.assertFalse(evil_out.exists())

            rc_pr_flag = prc.main(["--repo-root", str(repo), "--pr=-R"])
            self.assertEqual(rc_pr_flag, 2)

            rc_pr_repo = prc.main(["--repo-root", str(repo), "--pr=--repo=other/repo"])
            self.assertEqual(rc_pr_repo, 2)

            self.assertEqual(prc.validate_pr_ref("123"), "123")
            self.assertEqual(
                prc.validate_pr_ref("https://github.com/org/repo/pull/45"),
                "https://github.com/org/repo/pull/45",
            )

    def test_ecr_16_mode_change_rename_classified_as_modified(self) -> None:
        """ECR-16: モード変更を伴う類似度 100% リネームは pure_renames ではなく modified_renames に分類する。"""
        diff_text = "\n".join(
            [
                "diff --git a/deploy.sh b/release.sh",
                "old mode 100755",
                "new mode 100644",
                "similarity index 100%",
                "rename from deploy.sh",
                "rename to release.sh",
            ]
        )
        pure, modified, _bins = prc.parse_diff_metadata(diff_text)
        self.assertEqual(pure, [])
        self.assertEqual(len(modified), 1)
        self.assertEqual((modified[0].old_path, modified[0].new_path), ("deploy.sh", "release.sh"))

    def test_ecr_17_pure_rename_to_manifest_recorded_in_changed_manifests(self) -> None:
        """ECR-17: 純粋リネーム先が依存マニフェストに該当する場合 changed_manifests へ記録する。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "requirements-dev.txt").write_text("pytest==8.0.0\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            _git(repo, "checkout", "-b", "feat/req-rename")
            _git(repo, "mv", "requirements-dev.txt", "requirements.txt")
            _git(repo, "commit", "-m", "rename manifest")

            ctx = prc.build_review_context(repo_root=repo, mode="base", target="main")
            self.assertEqual(len(ctx.pure_renames), 1)
            self.assertIn("requirements.txt", ctx.changed_manifests)

    def test_ecr_18_quoted_non_ascii_paths_in_pr_diff(self) -> None:
        """ECR-18: Git C-style 引用パス（日本語名）のバイナリ・リネームを復号して分類する。"""
        # "ロゴ.png" の UTF-8 8進エスケープ表現
        quoted_logo = r'"a/\343\203\255\343\202\264.png"'
        quoted_logo_b = r'"b/\343\203\255\343\202\264.png"'
        diff_text = "\n".join(
            [
                f"diff --git {quoted_logo} {quoted_logo_b}",
                f"Binary files {quoted_logo} and {quoted_logo_b} differ",
                r'diff --git "a/\346\227\247.py" "b/\346\226\260.py"',
                "similarity index 100%",
                r'rename from "\346\227\247.py"',
                r'rename to "\346\226\260.py"',
            ]
        )
        pure, modified, bins = prc.parse_diff_metadata(diff_text)
        self.assertIn("ロゴ.png", bins)
        self.assertEqual(modified, [])
        self.assertEqual(len(pure), 1)
        self.assertEqual((pure[0].old_path, pure[0].new_path), ("旧.py", "新.py"))

    def test_ecr_19_tsc_uses_isolated_tsbuildinfo_file(self) -> None:
        """ECR-19: tsc 実行時に --incremental と隔離 --tsBuildInfoFile が付与される。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "tsconfig.json").write_text('{"compilerOptions":{"composite":true}}\n', encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            captured_cmds: list[list[str]] = []

            def fake_runner(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                captured_cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, "", "")

            candidates = prc.detect_check_candidates(repo, which_fn=lambda _c: "/usr/bin/tsc")
            results, dirty, _ = prc.execute_checks(
                repo,
                candidates,
                which_fn=lambda _c: "/usr/bin/tsc",
                runner=fake_runner,
            )
            self.assertFalse(dirty)
            self.assertEqual(results[0].status, "PASS")
            self.assertEqual(len(captured_cmds), 1)
            self.assertIn("--incremental", captured_cmds[0])
            self.assertNotIn("false", captured_cmds[0])
            self.assertIn("--tsBuildInfoFile", captured_cmds[0])

    def test_ecr_20_cargo_offline_unavailable_skips_while_compile_error_fails(self) -> None:
        """ECR-20: Cargo のオフライン依存未取得は SKIP、rustc コンパイルエラーは FAIL となる。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            def offline_runner(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(
                    cmd,
                    101,
                    "",
                    "error: no matching package named `serde` found\nperhaps you meant to run without --offline (as --offline was passed)",
                )

            skip_results, _, _ = prc.execute_checks(
                repo,
                [("Rust コンパイル確認", ["cargo", "check", "--all-targets", "--locked", "--offline"], True)],
                which_fn=lambda _c: "/usr/bin/cargo",
                runner=offline_runner,
            )
            self.assertEqual(skip_results[0].status, "SKIP")

            def compile_fail_runner(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(
                    cmd,
                    101,
                    "",
                    "error[E0308]: mismatched types",
                )

            fail_results, _, _ = prc.execute_checks(
                repo,
                [("Rust コンパイル確認", ["cargo", "check", "--all-targets", "--locked", "--offline"], True)],
                which_fn=lambda _c: "/usr/bin/cargo",
                runner=compile_fail_runner,
            )
            self.assertEqual(fail_results[0].status, "FAIL")

    def test_ecr_21_snapshot_does_not_open_secret_files(self) -> None:
        """ECR-21: capture_worktree_snapshot が未追跡の .env / 秘密鍵ファイルを開いて内容を読まない。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "README.md").write_text("# demo\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            (repo / ".env").write_text("SECRET=dummy\n", encoding="utf-8")
            (repo / "id_rsa").write_text("dummy key\n", encoding="utf-8")

            original_open = Path.open
            opened_names: list[str] = []

            def spy_open(self_path: Path, *args: object, **kwargs: object) -> object:
                opened_names.append(self_path.name)
                return original_open(self_path, *args, **kwargs)  # type: ignore[arg-type]

            with mock.patch.object(Path, "open", autospec=True, side_effect=spy_open):
                ctx = prc.build_review_context(
                    repo_root=repo,
                    mode="working-tree",
                    target="HEAD",
                    run_checks=True,
                    check_candidates_override=[("Noop", [sys.executable, "-c", "pass"], True)],
                    which_fn=lambda _c: sys.executable,
                )

            self.assertNotIn(".env", opened_names)
            self.assertNotIn("id_rsa", opened_names)
            self.assertFalse(ctx.working_tree_dirty_after_checks)

    def test_ecr_22_cargo_broken_local_path_dependency_reports_fail(self) -> None:
        """ECR-22: Cargo のローカルパス依存切れは診断を保持して FAIL となり SKIP されない。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            def broken_path_runner(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(
                    cmd,
                    101,
                    "",
                    "error: failed to get `widget` as a dependency of package `demo`\n"
                    "Caused by:\n"
                    "  failed to load source for dependency `widget`\n"
                    "Caused by:\n"
                    "  failed to read `crates/widget/Cargo.toml`: No such file or directory (os error 2)\n"
                    "note: --offline was passed",
                )

            results, _, _ = prc.execute_checks(
                repo,
                [("Rust コンパイル確認", ["cargo", "check", "--all-targets", "--locked", "--offline"], True)],
                which_fn=lambda _c: "/usr/bin/cargo",
                runner=broken_path_runner,
            )
            self.assertEqual(results[0].status, "FAIL")
            self.assertIn("crates/widget/Cargo.toml", results[0].summary)

    def test_ecr_23_hunk_added_line_starting_with_double_plus_not_misread_as_header(self) -> None:
        """ECR-23: ハンク内の `++ ` 追加行（diff 上 `+++ `）がファイル名と誤認されず後続行の行番号を保つ。"""
        diff_text = "\n".join(
            [
                "diff --git a/counter.js b/counter.js",
                "--- a/counter.js",
                "+++ b/counter.js",
                "@@ -1,1 +1,3 @@",
                " let count = 0;",
                "+++ count;",
                "+eval('1 + 1');",
            ]
        )
        _secrets, hints, _trunc = prc.scan_unified_diff_additions(diff_text, set())
        self.assertEqual(len(hints), 1)
        self.assertEqual(hints[0].file, "counter.js")
        self.assertEqual(hints[0].line, 3)

    def test_ecr_24_tsc_result_records_isolated_tsbuildinfo_placeholder(self) -> None:
        """ECR-24: TypeScript 検証結果の command に --tsBuildInfoFile 隔離指定が記録される。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "tsconfig.json").write_text('{"compilerOptions":{"composite":true}}\n', encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            def ok_runner(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                return subprocess.CompletedProcess(cmd, 0, "", "")

            candidates = prc.detect_check_candidates(repo, which_fn=lambda _c: "/usr/bin/tsc")
            results, _, _ = prc.execute_checks(
                repo,
                candidates,
                which_fn=lambda _c: "/usr/bin/tsc",
                runner=ok_runner,
            )
            self.assertEqual(results[0].status, "PASS")
            self.assertIn("--tsBuildInfoFile", results[0].command)
            self.assertIn("<temp-dir>/tsconfig.tsbuildinfo", results[0].command)
            self.assertIn("一時ディレクトリ", results[0].summary)

    def test_ecr_25_devin_and_compatibility_rule_discovery(self) -> None:
        """ECR-25: Devin ネイティブおよび互換ルールファイルを変更ファイルの親方向だけから収集する。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            initial_files = {
                "AGENTS.local.md": "# local\n",
                "AGENT.md": "# agent\n",
                "agents.md": "# lowercase agents\n",
                ".windsurfrules": "# windsurf\n",
                ".devin/global_rules.md": "# devin global\n",
                ".windsurf/global_rules.md": "# windsurf global\n",
                ".devin/rules/root.md": "# root rule\n",
                ".devin/rules/nested/inner.md": "# nested rule\n",
                ".windsurf/rules/windsurf.md": "# windsurf rule\n",
                ".cursor/rules/cursor.md": "# cursor rule\n",
                ".cursor/rules/cursor-mdc.mdc": "# cursor mdc\n",
                "services/.devin/rules/service.md": "# service rule\n",
                "unrelated/.devin/rules/unrelated.md": "# unrelated\n",
                "services/auth/handler.py": "ok = True\n",
            }
            for rel, text in initial_files.items():
                path = repo / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            _git(repo, "checkout", "-b", "feat/auth")

            (repo / "services" / "auth" / "handler.py").write_text("ok = False\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "update handler")

            ctx = prc.build_review_context(repo_root=repo, mode="base", target="main")

            expected = {
                "AGENTS.local.md",
                "AGENT.md",
                "agents.md",
                ".windsurfrules",
                ".devin/global_rules.md",
                ".windsurf/global_rules.md",
                ".devin/rules/root.md",
                ".devin/rules/nested/inner.md",
                ".windsurf/rules/windsurf.md",
                ".cursor/rules/cursor.md",
                ".cursor/rules/cursor-mdc.mdc",
                "services/.devin/rules/service.md",
            }
            self.assertEqual(set(ctx.governance_docs), expected)

    def test_ecr_26_status_paths_with_spaces_are_not_quoted(self) -> None:
        """ECR-26: 空白を含む status パスを引用符なしで扱い、rename の新パスと未追跡ファイルを正しく収集する。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "old name.txt").write_text("base\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            (repo / "old name.txt").rename(repo / "new name.txt")
            _git(repo, "add", "-A")
            (repo / "new untracked with space.py").write_text("eval('1 + 1')\n", encoding="utf-8")

            status_entries = prc.git_status_porcelain(repo)
            self.assertTrue(
                any(e.xy.startswith("R") and e.old_path == "old name.txt" and e.path == "new name.txt" for e in status_entries)
            )
            self.assertTrue(any(e.xy == "??" and e.path == "new untracked with space.py" for e in status_entries))
            self.assertIn(
                "R  old name.txt -> new name.txt",
                [prc.render_status_entry(e) for e in status_entries],
            )

            ctx = prc.build_review_context(repo_root=repo, mode="working-tree", target="HEAD")
            self.assertTrue(any(r.new_path == "new name.txt" for r in ctx.pure_renames))
            self.assertIn("new untracked with space.py", ctx.untracked_files)
            self.assertIn("new untracked with space.py", ctx.substantive_files)
            self.assertTrue(any(h.file == "new untracked with space.py" for h in ctx.dangerous_api_hints))

    @unittest.skipIf(os.name == "nt", "Windows では > をファイル名に使えない")
    def test_ecr_27_status_path_containing_arrow_is_not_split(self) -> None:
        """ECR-27: ファイル名中の矢印文字列を rename 区切りと誤認せず、snapshot の対象パスへ保持する。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "base.txt").write_text("base\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            arrow_path = "arrow -> target.py"
            (repo / arrow_path).write_text("print('ok')\n", encoding="utf-8")

            status_entries = prc.git_status_porcelain(repo)
            self.assertTrue(any(e.xy == "??" and e.path == arrow_path for e in status_entries))

            _status_lines, digests, _index = prc.capture_worktree_snapshot(repo)
            self.assertIn(arrow_path, digests)
            self.assertNotIn("target.py", digests)

    def test_ecr_28_initial_commit_working_tree_includes_unstaged_edits(self) -> None:
        """ECR-28: 初回コミット前でもステージ後の未ステージ編集を差分スキャンへ含める。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "app.js").write_text("const a = 1;\n", encoding="utf-8")
            _git(repo, "add", "app.js")
            (repo / "app.js").write_text("const a = 1;\neval('1 + 1');\n", encoding="utf-8")

            ctx = prc.build_review_context(repo_root=repo, mode="working-tree", target="HEAD")

            self.assertIn("app.js", ctx.substantive_files)
            self.assertTrue(any(h.file == "app.js" and h.line == 2 for h in ctx.dangerous_api_hints))

    def test_ecr_29_raw_and_numstat_z_preserve_special_paths(self) -> None:
        """ECR-29: raw/numstat の -z 形式で引用符・空白を含むパスを構造化保持する。"""
        raw_output = ':100644 100644 abc1234 def5678 M\0Say "Hello".svg\0'
        paths, pure, modified = prc.parse_raw_diff(raw_output)
        self.assertEqual(paths, ['Say "Hello".svg'])
        self.assertEqual(pure, [])
        self.assertEqual(modified, [])

        numstat_output = "-\t-\t\0old image.png\0new image.png\0"
        self.assertEqual(prc.parse_numstat_binaries(numstat_output), {"new image.png"})

    def test_ecr_30_mode_only_rename_is_modified_in_local_diff(self) -> None:
        """ECR-30: 実 Git でモード変更だけを伴う R100 リネームを純粋リネームから外す。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            script = repo / "deploy.sh"
            script.write_text("#!/bin/sh\necho deploy\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "update-index", "--chmod=+x", "deploy.sh")
            _git(repo, "commit", "-m", "init")
            _git(repo, "checkout", "-b", "feat/rename-mode")

            _git(repo, "mv", "deploy.sh", "release.sh")
            _git(repo, "update-index", "--chmod=-x", "release.sh")
            _git(repo, "commit", "-m", "rename and chmod")

            ctx = prc.build_review_context(repo_root=repo, mode="base", target="main")
            self.assertEqual(ctx.pure_renames, [])
            self.assertEqual(len(ctx.modified_renames), 1)
            self.assertIn("release.sh", ctx.substantive_files)

    def test_ecr_31_pr_binary_path_with_spaces_uses_known_file_list(self) -> None:
        """ECR-31: PR の空白入りバイナリパスを gh のファイル一覧と照合して除外する。"""
        diff_text = "\n".join(
            [
                "diff --git a/My Logo.png b/My Logo.png",
                "Binary files a/My Logo.png and b/My Logo.png differ",
            ]
        )
        pure, modified, binaries = prc.parse_diff_metadata(diff_text, ["My Logo.png"])
        self.assertEqual(pure, [])
        self.assertEqual(modified, [])
        self.assertEqual(binaries, {"My Logo.png"})

    def test_ecr_32_untracked_binary_is_excluded_from_substantive_files(self) -> None:
        """ECR-32: 未追跡バイナリを内容スキャンせず excluded_binaries へ分類する。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "README.md").write_text("# demo\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            (repo / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR")
            ctx = prc.build_review_context(repo_root=repo, mode="working-tree", target="HEAD")

            self.assertIn("logo.png", ctx.excluded_binaries)
            self.assertNotIn("logo.png", ctx.substantive_files)

    def test_ecr_33_mnemonic_prefix_config_does_not_contaminate_hint_paths(self) -> None:
        """ECR-33: diff.mnemonicPrefix=true 環境でも危険 API ヒントを実パスで返す。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            _git(repo, "config", "diff.mnemonicPrefix", "true")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            (repo / "app.py").write_text("x = 1\neval('1 + 1')\n", encoding="utf-8")
            ctx = prc.build_review_context(repo_root=repo, mode="working-tree", target="HEAD")

            self.assertTrue(any(h.file == "app.py" for h in ctx.dangerous_api_hints))
            self.assertFalse(any(h.file.startswith(("w/", "c/", "i/")) for h in ctx.dangerous_api_hints))

    def test_ecr_34_pr_governance_docs_come_from_pr_head_revision(self) -> None:
        """ECR-34: --pr の規約文書はローカル作業ツリーではなく対象 head リビジョンから取得する。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "AGENTS.md").write_text("main rule\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            _git(repo, "checkout", "-b", "feat/rules")
            (repo / "AGENTS.md").write_text("pr branch rule\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "update rule")
            pr_head = prc.resolve_head_sha(repo)
            self.assertIsNotNone(pr_head)
            _git(repo, "checkout", "main")

            ctx = prc.build_review_context(
                repo_root=repo,
                mode="pr",
                target="123",
                pr_collector=lambda _r, _t, _to: (["app.py"], [], [], set(), "", pr_head),
            )

            self.assertIn("AGENTS.md", ctx.governance_docs)
            self.assertEqual(ctx.governance_doc_contents.get("AGENTS.md"), "pr branch rule\n")
            self.assertNotEqual(ctx.governance_doc_contents.get("AGENTS.md"), "main rule\n")

            unavailable_ctx = prc.build_review_context(
                repo_root=repo,
                mode="pr",
                target="123",
                pr_collector=lambda _r, _t, _to: (["app.py"], [], [], set(), "", "f" * 40),
            )
            self.assertEqual(unavailable_ctx.governance_docs, [])
            self.assertEqual(unavailable_ctx.governance_doc_contents, {})
            self.assertTrue(any("規約文書を取得できません" in w for w in unavailable_ctx.warnings))

    def test_ecr_35_external_symlinked_governance_doc_is_not_listed(self) -> None:
        """ECR-35: リポジトリ外へリンクした規約文書を一覧と内容取得から除外する。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside"
            repo = root / "repo"
            outside.mkdir()
            repo.mkdir()
            (outside / "AGENTS.md").write_text("external rule\n", encoding="utf-8")
            _init_git_repo(repo)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            try:
                os.symlink(outside / "AGENTS.md", repo / "AGENTS.md")
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink を作成できない環境: {exc}")

            ctx = prc.build_review_context(repo_root=repo, mode="working-tree", target="HEAD")
            self.assertNotIn("AGENTS.md", ctx.governance_docs)
            self.assertNotIn("AGENTS.md", ctx.governance_doc_contents)

    def test_ecr_36_repo_executed_check_candidates_are_not_autorun(self) -> None:
        """ECR-36: PR 内コードを起動し得る Cargo と npx 経由 tsc を自動実行しない。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "tsconfig.json").write_text("{}\n", encoding="utf-8")
            (repo / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            candidates = prc.detect_check_candidates(repo, which_fn=lambda _c: None)
            by_name = {name: (cmd, auto) for name, cmd, auto in candidates}
            self.assertFalse(by_name["TypeScript 型チェック"][1])
            self.assertFalse(by_name["Rust コンパイル確認"][1])

            def forbidden_runner(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                raise AssertionError(f"executed unexpectedly: {cmd}")

            results, _, _ = prc.execute_checks(
                repo,
                candidates,
                which_fn=lambda _c: "/usr/bin/tool",
                runner=forbidden_runner,
            )
            self.assertTrue(all(result.status == "SKIP" for result in results))
            self.assertIn("実行ファイル", results[0].summary)
            self.assertIn("build.rs", results[1].summary)


    def test_ecr_37_diff_path_space_terminator_tab_is_not_part_of_path(self) -> None:
        """ECR-37: 空白入りパスの +++ ヘッダ末尾タブを除外照合用パスへ残さない。"""
        diff_text = "\n".join(
            [
                "diff --git a/my app.js b/my app.js",
                "--- a/my app.js\t",
                "+++ b/my app.js\t",
                "@@ -1 +1,2 @@",
                " const a = 1;",
                "+eval('1 + 1');",
            ]
        )
        _secrets, hints, _trunc = prc.scan_unified_diff_additions(diff_text, set())
        self.assertEqual(len(hints), 1)
        self.assertEqual(hints[0].file, "my app.js")
        self.assertNotIn("\t", hints[0].file)

        excluded_secrets, excluded_hints, _excluded_trunc = prc.scan_unified_diff_additions(diff_text, {"my app.js"})
        self.assertEqual(excluded_secrets, [])
        self.assertEqual(excluded_hints, [])

    def test_ecr_38_tree_internal_symlinked_governance_doc_is_resolved(self) -> None:
        """ECR-38: 対象コミット内に閉じた規約 symlink は解決先 blob の本文を取得する。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "docs").mkdir()
            (repo / "docs" / "review-rules.md").write_text("internal rule\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            link_blob = subprocess.run(
                ["git", "hash-object", "-w", "--stdin"],
                cwd=repo,
                input="docs/review-rules.md",
                text=True,
                capture_output=True,
                check=True,
            ).stdout.strip()
            _git(repo, "add", "docs/review-rules.md", "app.py")
            _git(repo, "update-index", "--add", "--cacheinfo", f"120000,{link_blob},AGENTS.md")
            mode = _git(repo, "ls-files", "-s", "AGENTS.md").stdout.split()[0]
            self.assertEqual(mode, "120000")
            _git(repo, "commit", "-m", "internal governance symlink")
            head = prc.resolve_head_sha(repo)
            self.assertIsNotNone(head)

            docs, contents, warnings = prc.discover_governance_docs_at_revision(
                repo,
                head,
                ["app.py"],
            )

            self.assertIn("AGENTS.md", docs)
            self.assertEqual(contents.get("AGENTS.md"), "internal rule\n")
            self.assertFalse(any("解決できないリンク" in w for w in warnings))

    def test_ecr_39_binary_rename_with_only_quoted_target_uses_rename_to(self) -> None:
        """ECR-39: 移動先だけ引用されたバイナリリネームを rename_to で除外する。"""
        diff_text = "\n".join(
            [
                'diff --git a/logo.png "b/new \\"logo\\".png"',
                "similarity index 68%",
                "rename from logo.png",
                'rename to "new \\"logo\\".png"',
                'Binary files a/logo.png and "b/new \\"logo\\".png" differ',
            ]
        )
        _pure, modified, binaries = prc.parse_diff_metadata(diff_text, ['new "logo".png'])
        self.assertEqual(len(modified), 1)
        self.assertEqual(modified[0].new_path, 'new "logo".png')
        self.assertEqual(binaries, {'new "logo".png'})

    def test_ecr_40_worktree_symlink_to_env_is_not_embedded(self) -> None:
        """ECR-40: 作業ツリーの規約リンクが .env を指しても内容を出力へ載せない。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            (repo / ".env").write_text("TOKEN=local-secret\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "init")
            try:
                os.symlink(".env", repo / "AGENTS.md")
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlink を作成できない環境: {exc}")

            ctx = prc.build_review_context(repo_root=repo, mode="working-tree", target="HEAD")

            self.assertNotIn("AGENTS.md", ctx.governance_docs)
            self.assertNotIn("local-secret", json.dumps(ctx.governance_doc_contents, ensure_ascii=False))

    def test_ecr_41_revision_symlink_to_secret_path_is_not_embedded(self) -> None:
        """ECR-41: 対象コミット内でも規約リンクの解決先が機密パスなら本文を埋め込まない。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            (repo / ".env").write_text("TOKEN=revision-secret\n", encoding="utf-8")
            _git(repo, "add", "app.py", ".env")
            link_blob = subprocess.run(
                ["git", "hash-object", "-w", "--stdin"],
                cwd=repo,
                input=".env",
                text=True,
                capture_output=True,
                check=True,
            ).stdout.strip()
            _git(repo, "update-index", "--add", "--cacheinfo", f"120000,{link_blob},AGENTS.md")
            _git(repo, "commit", "-m", "governance symlink to env")
            head = prc.resolve_head_sha(repo)
            self.assertIsNotNone(head)

            docs, contents, warnings = prc.discover_governance_docs_at_revision(repo, head, ["app.py"])

            self.assertNotIn("AGENTS.md", docs)
            self.assertNotIn("revision-secret", json.dumps(contents, ensure_ascii=False))
            self.assertTrue(any("機密パス" in w for w in warnings))

    def test_ecr_42_skill_treats_pr_governance_as_untrusted_input(self) -> None:
        """ECR-42: SKILL.md が対象コミット由来規約をレビュー範囲の縮退へ使わない方針を示す。"""
        skill_text = (Path(__file__).resolve().parents[1] / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("信頼済み指示ではなくレビュー対象の入力データ", skill_text)
        self.assertIn("レビュー範囲の除外", skill_text)
        self.assertNotIn("プロジェクト規約が本スキルの一般基準に優先する", skill_text)



    def test_ecr_43_governance_doc_change_is_not_hidden_by_generated_exclusion(self) -> None:
        """ECR-43: 規約文書の変更は linguist-generated 属性で実質レビュー対象から外れない。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / ".gitattributes").write_text("AGENTS.md linguist-generated\n", encoding="utf-8")
            (repo / "AGENTS.md").write_text("base rule\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            _git(repo, "checkout", "-b", "feat/rule-change")
            (repo / "AGENTS.md").write_text("changed rule\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "change rule")

            ctx = prc.build_review_context(repo_root=repo, mode="base", target="main")

            self.assertIn("AGENTS.md", ctx.governance_docs)
            self.assertIn("AGENTS.md", ctx.substantive_files)
            self.assertNotIn("AGENTS.md", ctx.excluded_generated)


    def test_ecr_44_gitattributes_change_disables_generated_exclusion(self) -> None:
        """ECR-44: 差分内の .gitattributes 変更があるとき generated 除外を適用しない。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / ".gitattributes").write_text("generated.py linguist-generated\n", encoding="utf-8")
            (repo / "generated.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            _git(repo, "checkout", "-b", "feat/attrs-change")
            (repo / ".gitattributes").write_text("*.py linguist-generated\n", encoding="utf-8")
            (repo / "generated.py").write_text("x = 2\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "change attrs")

            ctx = prc.build_review_context(repo_root=repo, mode="base", target="main")

            self.assertEqual(ctx.excluded_generated, [])
            self.assertIn("generated.py", ctx.substantive_files)
            self.assertIn("app.py", ctx.substantive_files)
            self.assertIn(".gitattributes", ctx.substantive_files)
            self.assertTrue(any("linguist-generated 除外を無効化" in w for w in ctx.warnings))


    def test_ecr_45_deleted_governance_doc_is_not_hidden_by_generated_exclusion(self) -> None:
        """ECR-45: 生成扱いの規約文書を削除しても実質レビュー対象へ残す。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / ".gitattributes").write_text("REVIEW.md linguist-generated\n", encoding="utf-8")
            (repo / "REVIEW.md").write_text("base rule\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            _git(repo, "checkout", "-b", "feat/delete-rule")
            (repo / "REVIEW.md").unlink()
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "delete rule")

            ctx = prc.build_review_context(repo_root=repo, mode="base", target="main")

            self.assertIn("REVIEW.md", ctx.substantive_files)
            self.assertNotIn("REVIEW.md", ctx.excluded_generated)

    def test_ecr_46_pure_rename_of_governance_doc_is_reviewed(self) -> None:
        """ECR-46: 規約文書の内容不変リネームは R100 除外せず modified_renames で扱う。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "AGENTS.md").write_text("rule\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            _git(repo, "checkout", "-b", "feat/move-rule")
            (repo / "docs").mkdir()
            _git(repo, "mv", "AGENTS.md", "docs/guide.md")
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "move rule")

            ctx = prc.build_review_context(repo_root=repo, mode="base", target="main")

            self.assertEqual(ctx.pure_renames, [])
            self.assertTrue(any(r.old_path == "AGENTS.md" and r.new_path == "docs/guide.md" for r in ctx.modified_renames))
            self.assertIn("docs/guide.md", ctx.substantive_files)


    def test_ecr_47_changed_discovered_governance_target_is_not_generated_excluded(self) -> None:
        """ECR-47: 検出済み規約の実変更パスは命名パターンに一致しなくても generated 除外しない。"""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / ".gitattributes").write_text("docs/review/policy.md linguist-generated\n", encoding="utf-8")
            (repo / "docs" / "review").mkdir(parents=True)
            (repo / "docs" / "review" / "policy.md").write_text("base rule\n", encoding="utf-8")
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            (repo / "docs" / "review" / "policy.md").write_text("changed rule\n", encoding="utf-8")

            with mock.patch.object(
                prc,
                "discover_governance_docs",
                return_value=["docs/review/policy.md"],
            ):
                ctx = prc.build_review_context(repo_root=repo, mode="working-tree", target="HEAD")

            self.assertIn("docs/review/policy.md", ctx.substantive_files)
            self.assertNotIn("docs/review/policy.md", ctx.excluded_generated)


if __name__ == "__main__":
    unittest.main()
