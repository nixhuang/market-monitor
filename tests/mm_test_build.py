"""M7 离线回归：仅用独立临时 Git 仓库，不 fetch/reset/commit/push 真实仓库。"""
import ast
import contextlib
import html
import copy
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch, mock_open
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_support as b
import page_assets as assets

ROOT = Path(__file__).resolve().parents[1]


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mm-build-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "repo with spaces"
        self.root.mkdir()
        # 禁掉 Git 全部网络协议及全局配置；所有对象和提交历史仅用本地 plumbing 生成。
        guard = patch.dict(os.environ, {
            "GIT_ALLOW_PROTOCOL": "", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "offline-test", "GIT_AUTHOR_EMAIL": "test@offline.invalid",
            "GIT_COMMITTER_NAME": "offline-test", "GIT_COMMITTER_EMAIL": "test@offline.invalid",
            "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
        })
        guard.start()
        self.addCleanup(guard.stop)
        self.git("init", "--quiet", "--initial-branch=main")
        self.git("config", "core.autocrlf", "false")
        self.files = {name: "{}" if name.endswith(".json") else "初始输入\n" for name in b.REQUIRED_INPUTS}
        self.files.update({"settings.json": '{"rsi_low":35}', "groups.json": "[]",
                           "index.html": "旧页面", "status.json": "{}", "README.md": "说明"})
        for name, value in self.files.items():
            (self.root / name).write_text(value, encoding="utf-8")
        self.git("add", "--", ".")
        tree = self.git("write-tree").strip().decode()
        self.base = self.git("commit-tree", tree, input=b"fixture\n").strip().decode()
        self.git("update-ref", "refs/heads/main", self.base)
        self.frozen = b.snapshot(self.root, "123-1")
        self.bundle = Path(self.temp.name) / "bundle"

    def git(self, *args, input=None):
        result = subprocess.run(["git", "-C", str(self.root), *args], input=input,
                                capture_output=True, env=os.environ.copy(), check=False)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        return result.stdout

    def revision(self, changes, modes=None):
        # 独立 index，不更改 checkout 或其真实 index；便于模拟构建期间 main 前进。
        index = Path(self.temp.name) / "revision-index"
        with patch.dict(os.environ, {"GIT_INDEX_FILE": str(index)}):
            self.git("read-tree", self.base)
            for name, content in changes.items():
                if content is None:
                    self.git("update-index", "--force-remove", "--", name)
                else:
                    payload = content.encode("utf-8") if isinstance(content, str) else content
                    oid = self.git("hash-object", "-w", "--stdin", input=payload).strip().decode()
                    mode = (modes or {}).get(name, "100644")
                    self.git("update-index", "--add", "--cacheinfo", f"{mode},{oid},{name}")
            tree = self.git("write-tree").strip().decode()
            return self.git("commit-tree", tree, "-p", self.base, input=b"update\n").strip().decode()

    def generated(self):
        (self.root / "index.html").write_text("<html>本轮生成</html>", encoding="utf-8")
        status = {k: self.frozen[k] for k in ("source_sha", "input_hash", "build_id")}
        (self.root / "status.json").write_text(json.dumps(status), encoding="utf-8")
        return status

    def sealed(self):
        self.generated()
        b.seal_artifacts(self.root, self.frozen, self.bundle)

    def test_snapshot_is_stable_and_has_actual_source(self):
        other = b.snapshot(self.root, "123-2")
        self.assertEqual(self.frozen["input_hash"], other["input_hash"])
        self.assertEqual(self.frozen["source_sha"], self.base)
        self.assertEqual(list(self.frozen["files"]), sorted(self.frozen["files"]))
        self.assertNotEqual(self.frozen["build_id"], other["build_id"])
        self.assertEqual(b.verify_inputs(self.root, self.frozen, self.base), self.frozen["input_hash"])

    def test_all_production_input_changes_are_rejected(self):
        for name in ("monitor.py", "holdings.json", "settings.json", "cost_panel.css", "cost_panel.js",
                     "edit.html", "run-status.js", "official-earnings.json",
                     "position-costs.seed.json", "requirements.txt", "build_support.py"):
            with self.subTest(path=name):
                sha = self.revision({name: "新输入"})
                with self.assertRaisesRegex(b.InputChanged, re.escape(name)):
                    b.verify_inputs(self.root, self.frozen, sha)

    def test_new_modules_and_resources_are_discovered(self):
        for name in ("quote_adapter.py", "rules_config.py", "page_assets.py", "future.js", "future.css",
                     "new-config.json", "new-editor.html", "templates/cards/item.html",
                     "assets/cards/theme.css", "static/tools.js", "icons/new.png", "config/new.json"):
            with self.subTest(path=name):
                sha = self.revision({name: "新模块或资源"})
                with self.assertRaises(b.InputChanged):
                    b.verify_inputs(self.root, self.frozen, sha)

    def test_missing_required_input_fails_closed(self):
        sha = self.revision({"holdings.json": None})
        with self.assertRaisesRegex(b.BuildError, "缺少必要"):
            b.verify_inputs(self.root, self.frozen, sha)

    def test_optional_input_removal_and_rename_are_detected(self):
        first = self.revision({"future.py": "value=1"})
        frozen = copy.deepcopy(self.frozen)
        frozen["source_sha"] = first
        frozen["files"] = b.input_manifest(self.root, first)
        frozen["input_hash"] = b._digest(frozen["files"])
        for target in (self.base, self.revision({"renamed.py": "value=1"})):
            with self.subTest(target=target), self.assertRaises(b.InputChanged):
                b.verify_inputs(self.root, frozen, target)

    def test_unrelated_changes_allow_reuse(self):
        sha = self.revision({"README.md": "新文档", "tests/test_new.py": "assert True",
                             "outputs/report.html": "报告", ".cache/market-monitor.json": "{}",
                             "run-receipt.json": "{}", "status.json": "{}", "index.html": "另一个产物",
                             "position-costs.json": "{}",
                             ".github/workflows/tests.yml": "独立测试变更"})
        self.assertEqual(b.verify_inputs(self.root, self.frozen, sha), self.frozen["input_hash"])
        self.assertEqual(self.frozen["source_sha"], self.base)

    def test_retry_rechecks_each_new_target(self):
        first = self.revision({"README.md": "无关更新"})
        b.verify_inputs(self.root, self.frozen, first)
        second = self.revision({"holdings.json": "下一次 main 已变"})
        with self.assertRaises(b.InputChanged):
            b.verify_inputs(self.root, self.frozen, second)

    def test_failed_git_lookup_is_not_no_change(self):
        with self.assertRaises(b.BuildError):
            b.verify_inputs(self.root, self.frozen, "missing-ref")
        self.sealed()
        with self.assertRaises(b.BuildError):
            b.artifacts_changed(self.root, self.frozen, self.bundle, "missing-ref")

    def test_symlink_input_is_rejected(self):
        sha = self.revision({"future.py": "monitor.py"}, {"future.py": "120000"})
        with self.assertRaisesRegex(b.BuildError, "普通文件"):
            b.verify_inputs(self.root, self.frozen, sha)

    def test_file_mode_change_is_input_change(self):
        sha = self.revision({"monitor.py": self.files["monitor.py"]}, {"monitor.py": "100755"})
        with self.assertRaises(b.InputChanged):
            b.verify_inputs(self.root, self.frozen, sha)

    def test_dirty_tracked_input_cannot_be_frozen(self):
        (self.root / "monitor.py").write_text("new", encoding="utf-8")
        with self.assertRaisesRegex(b.BuildError, "未提交"):
            b.snapshot(self.root, "123-1")

    def test_untracked_production_module_cannot_be_frozen(self):
        (self.root / "future.py").write_text("new", encoding="utf-8")
        with self.assertRaisesRegex(b.BuildError, "未提交"):
            b.snapshot(self.root, "123-1")

    def test_cache_and_test_edits_do_not_dirty_inputs(self):
        (self.root / ".cache").mkdir()
        (self.root / ".cache/market-monitor.json").write_text("{}", encoding="utf-8")
        (self.root / "tests").mkdir()
        (self.root / "tests/new.py").write_text("assert True", encoding="utf-8")
        self.assertEqual(b.snapshot(self.root, "123-2")["input_hash"], self.frozen["input_hash"])

    def test_changed_inputs_during_generation_cannot_be_sealed(self):
        self.generated()
        self.assertNotEqual((self.root / "settings.json").read_bytes(), b"{}")
        (self.root / "settings.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(b.BuildError):
            b.seal_artifacts(self.root, self.frozen, self.bundle)
        self.assertFalse(self.bundle.exists())

    def test_same_size_same_mtime_input_is_verified_when_git_reports_clean(self):
        self.generated()
        path = self.root / "settings.json"
        before = path.read_bytes()
        after = before.replace(b"35", b"36")
        self.assertNotEqual(before, after)
        self.assertEqual(len(before), len(after))
        stamp = path.stat()
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                self.git("update-index", "--" + flag, "--", "settings.json")
                try:
                    path.write_bytes(after)
                    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                    self.assertEqual(path.stat().st_mtime_ns, stamp.st_mtime_ns)
                    self.assertEqual(path.stat().st_size, stamp.st_size)
                    self.assertEqual(self.git("diff", "--name-only", "HEAD", "--", "settings.json"), b"")
                    for action in (lambda: b.snapshot(self.root, "123-2"),
                                   lambda: b.seal_artifacts(self.root, self.frozen, self.bundle)):
                        with self.assertRaisesRegex(b.BuildError, "未提交内容修改：settings.json"):
                            action()
                    self.assertFalse(self.bundle.exists())
                finally:
                    path.write_bytes(before)
                    self.git("update-index", "--no-" + flag, "--", "settings.json")

    def test_identical_input_rewrite_is_still_allowed_by_content_proof(self):
        path = self.root / "settings.json"
        path.write_bytes(path.read_bytes())
        self.assertEqual(b.snapshot(self.root, "123-2")["input_hash"], self.frozen["input_hash"])
        self.sealed()
        self.assertTrue(self.bundle.is_dir())

    def test_unreadable_content_fails_closed_even_with_clean_git_diff(self):
        self.generated()
        with patch.object(Path, "read_bytes", side_effect=PermissionError("合成输入不可读")):
            with self.assertRaisesRegex(b.BuildError, "构建输入无法读取") as raised:
                b.seal_artifacts(self.root, self.frozen, self.bundle)
        self.assertIsInstance(raised.exception.__cause__, PermissionError)
        self.assertFalse(self.bundle.exists())

    def cleaning_checkout(self, changes, worktree, *, autocrlf):
        # 全部对象按 LF/原始二进制建立；只在临时仓库手动构造合法 checkout，不调用外部过滤器。
        contents = {name: value.encode("utf-8") for name, value in self.files.items()}
        contents.update(changes)
        self.git("config", "core.autocrlf", autocrlf)
        sha = self.revision(contents)
        self.git("read-tree", sha)
        self.git("update-ref", "refs/heads/main", sha)
        for name, content in contents.items():
            (self.root / name).write_bytes(worktree.get(name, content))
        self.base = sha

    def test_git_cleaning_accepts_crlf_and_blocks_same_stat_edits(self):
        content = b'{"rsi_low":35}\n'
        checkout = b'{"rsi_low":35}\r\n'
        self.cleaning_checkout({"settings.json": content}, {"settings.json": checkout}, autocrlf="true")
        index = self.root / ".git/index"
        before_index = index.read_bytes()
        objects = self.root / ".git/objects"
        before_objects = {str(p.relative_to(objects)): p.read_bytes() for p in objects.rglob("*") if p.is_file()}
        with patch.object(b, "_git", wraps=b._git) as calls:
            self.frozen = b.snapshot(self.root, "crlf-1")
            self.generated()
            b.seal_artifacts(self.root, self.frozen, Path(self.temp.name) / "clean-crlf-bundle")
        hash_calls = [call for call in calls.call_args_list if "hash-object" in call.args]
        self.assertEqual(len(hash_calls), 2)
        for call in hash_calls:
            self.assertIn("--stdin-paths", call.args)
            self.assertNotIn("-w", call.args)
            self.assertNotIn("--no-filters", call.args)
            self.assertIn(b'"settings.json"\n', call.kwargs["input"])
        self.assertEqual(index.read_bytes(), before_index)
        self.assertEqual({str(p.relative_to(objects)): p.read_bytes() for p in objects.rglob("*") if p.is_file()}, before_objects)
        path = self.root / "settings.json"
        self.assertEqual(path.read_bytes(), checkout)
        self.assertEqual(self.git("show", "HEAD:settings.json"), content)
        stamp = path.stat()
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                self.git("update-index", "--" + flag, "--", "settings.json")
                try:
                    path.write_bytes(checkout.replace(b"35", b"36"))
                    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                    self.assertEqual((path.stat().st_size, path.stat().st_mtime_ns), (stamp.st_size, stamp.st_mtime_ns))
                    self.assertEqual(self.git("diff", "--name-only", "HEAD", "--", "settings.json"), b"")
                    flagged_index = index.read_bytes()
                    for action in (lambda: b.snapshot(self.root, "crlf-2"),
                                   lambda: b.seal_artifacts(self.root, self.frozen, self.bundle)):
                        with self.assertRaisesRegex(b.BuildError, "未提交内容修改：settings.json"):
                            action()
                    self.assertEqual(index.read_bytes(), flagged_index)
                    self.assertFalse(self.bundle.exists())
                finally:
                    path.write_bytes(checkout)
                    self.git("update-index", "--no-" + flag, "--", "settings.json")

        # 暂存区必须独立校验，不能被工作树已经恢复到 HEAD 的内容掩盖。
        changed_oid = self.git("hash-object", "-w", "--stdin", input=content.replace(b"35", b"36")).decode().strip()
        for mode, oid in (("100644", changed_oid), ("100755", self.frozen["files"]["settings.json"]["oid"])):
            with self.subTest(staged_mode=mode):
                self.git("update-index", "--cacheinfo", f"{mode},{oid},settings.json")
                staged_index = index.read_bytes()
                try:
                    with self.assertRaisesRegex(b.BuildError, "未提交修改：settings.json"):
                        b.snapshot(self.root, "staged-change")
                    self.assertEqual(index.read_bytes(), staged_index)
                finally:
                    self.git("read-tree", self.base)
        untracked = self.root / "future.py"
        untracked.write_bytes(b"new_input = True\n")
        try:
            with self.assertRaisesRegex(b.BuildError, "未提交修改：future.py"):
                b.snapshot(self.root, "untracked-change")
        finally:
            untracked.unlink()
        # Windows 无法可靠 chmod 执行位，用 lstat 边界模拟；清洗和 Git 证明仍使用真实实现。
        real_lstat = Path.lstat
        def executable_stat(candidate):
            result = real_lstat(candidate)
            return os.stat_result((result.st_mode | 0o100, *result[1:])) if candidate == path else result
        for enabled in ("true", "false"):
            with self.subTest(filemode=enabled):
                self.git("config", "core.filemode", enabled)
                mode_index = index.read_bytes()
                with patch.object(Path, "lstat", executable_stat):
                    if enabled == "true":
                        with self.assertRaisesRegex(b.BuildError, "未提交模式修改：settings.json"):
                            b.snapshot(self.root, "mode-change")
                    else:
                        self.assertEqual(b.snapshot(self.root, "mode-ignored")["input_hash"], self.frozen["input_hash"])
                self.assertEqual(index.read_bytes(), mode_index)

    def test_git_cleaning_respects_text_binary_and_eol_attributes(self):
        attributes = b'settings.json text eol=crlf\nfuture.py -text\nbinary.js binary\nauto.png text=auto\n'
        changes = {".gitattributes": attributes, "settings.json": b'{"rsi_low":35}\n',
                   "future.py": b"A\nB\n", "binary.js": b"A\nB\n", "auto.png": b"A\0\nB\n"}
        self.cleaning_checkout(changes, {"settings.json": b'{"rsi_low":35}\r\n'}, autocrlf="false")
        self.frozen = b.snapshot(self.root, "attributes-1")
        self.assertEqual(self.frozen["source_sha"], self.base)
        for name in ("future.py", "binary.js", "auto.png"):
            with self.subTest(path=name):
                self.git("update-index", "--assume-unchanged", "--", name)
                try:
                    # 这些路径不能因换行归一化而掩盖真实二进制/显式 -text 内容变化。
                    (self.root / name).write_bytes(changes[name].replace(b"\n", b"\r\n"))
                    self.assertEqual(self.git("diff", "--name-only", "HEAD", "--", name), b"")
                    with self.assertRaisesRegex(b.BuildError, "未提交内容修改：" + re.escape(name)):
                        b.snapshot(self.root, "attributes-2")
                finally:
                    (self.root / name).write_bytes(changes[name])
                    self.git("update-index", "--no-assume-unchanged", "--", name)

    def test_git_cleaning_never_runs_external_filters_or_optional_index_updates(self):
        self.cleaning_checkout({".gitattributes": b"settings.json filter=audit\n"}, {}, autocrlf="false")
        for key in ("filter.audit.clean", "filter.audit.process", "diff.external", "core.fsmonitor"):
            self.git("config", key, "mm-forbidden-external-command")
        self.git("config", "filter.audit.required", "true")
        with patch.object(b, "_git", wraps=b._git) as calls:
            with self.assertRaisesRegex(b.BuildError, "依赖外部过滤器"):
                b.snapshot(self.root, "filter-1")
        self.assertFalse(any("diff" in call.args or "hash-object" in call.args for call in calls.call_args_list))
        # 非构建输入的工作树变更不参与内容证明；所有可能执行外部命令的配置仍须禁用。
        (self.root / ".gitattributes").write_bytes(b"README.md filter=audit diff=audit\n")
        (self.root / "README.md").write_bytes(b"unrelated edit\n")
        self.git("config", "diff.audit.textconv", "mm-forbidden-external-command")
        before_index = (self.root / ".git/index").read_bytes()
        with patch.object(b.subprocess, "run", wraps=b.subprocess.run) as commands:
            self.assertEqual(b.snapshot(self.root, "filter-2")["source_sha"], self.base)
        self.assertEqual((self.root / ".git/index").read_bytes(), before_index)
        for call in commands.call_args_list:
            self.assertFalse(call.kwargs.get("shell", False))
            self.assertIn("core.fsmonitor=false", call.args[0])
            self.assertIn("diff.autoRefreshIndex=false", call.args[0])
            self.assertEqual(call.kwargs["env"]["GIT_OPTIONAL_LOCKS"], "0")
            if "hash-object" in call.args[0] or "diff" in call.args[0]:
                for setting in ("filter.audit.clean=", "filter.audit.process=", "filter.audit.required=false"):
                    self.assertIn(setting, call.args[0])
            if "diff" in call.args[0]:
                self.assertIn("--cached", call.args[0])
                self.assertIn("--no-ext-diff", call.args[0])
                self.assertIn("--no-textconv", call.args[0])

    def test_old_or_mislabelled_status_cannot_be_sealed(self):
        for field in ("source_sha", "input_hash", "build_id"):
            with self.subTest(field=field):
                status = self.generated()
                status[field] = "old"
                (self.root / "status.json").write_text(json.dumps(status), encoding="utf-8")
                with self.assertRaisesRegex(b.BuildError, "禁止复用旧产物"):
                    b.seal_artifacts(self.root, self.frozen, self.bundle)
        self.assertFalse(self.bundle.exists())

    def test_legacy_status_without_identity_is_rejected(self):
        with self.assertRaises(b.BuildError):
            b.seal_artifacts(self.root, self.frozen, self.bundle)

    def test_no_change_skips_commit_even_when_main_sha_differs(self):
        self.sealed()
        changes = {name: (self.bundle / name).read_bytes() for name in b.ARTIFACTS}
        changes["README.md"] = "同时有无关变更"
        sha = self.revision(changes)
        b.verify_inputs(self.root, self.frozen, sha)
        self.assertFalse(b.artifacts_changed(self.root, self.frozen, self.bundle, sha))
        self.assertEqual(json.loads((self.bundle / "status.json").read_bytes())["source_sha"], self.base)

    def test_changed_artifacts_need_commit(self):
        self.sealed()
        self.assertTrue(b.artifacts_changed(self.root, self.frozen, self.bundle, self.base))

    def test_absent_target_artifacts_need_commit(self):
        self.sealed()
        sha = self.revision({"index.html": None, "status.json": None})
        self.assertTrue(b.artifacts_changed(self.root, self.frozen, self.bundle, sha))

    def test_tampered_bundle_fails_closed(self):
        self.sealed()
        (self.bundle / "index.html").write_text("被改过", encoding="utf-8")
        with self.assertRaisesRegex(b.BuildError, "封存产物摘要"):
            b.artifacts_changed(self.root, self.frozen, self.bundle, self.base)

    def test_missing_or_empty_artifact_fails_closed(self):
        self.generated()
        (self.root / "index.html").unlink()
        with self.assertRaises(b.BuildError):
            b.seal_artifacts(self.root, self.frozen, self.bundle)
        (self.root / "index.html").write_bytes(b"")
        with self.assertRaises(b.BuildError):
            b.seal_artifacts(self.root, self.frozen, self.bundle)

    def test_corrupt_snapshot_fails_closed(self):
        for changes in ({"files": {}}, {"input_hash": "bad"}, {"source_sha": ""},
                        {"schema_version": 99}, {"build_id": "123\nMM_INPUT_HASH=bad"}):
            with self.subTest(changes=changes), self.assertRaises(b.BuildError):
                b.verify_inputs(self.root, dict(self.frozen, **changes), self.base)

    def test_corrupt_json_configuration_is_rejected_before_generation(self):
        for name in ("holdings.json", "settings.json", "config/new.json"):
            with self.subTest(path=name):
                sha = self.revision({name: '{"broken":'})
                with patch.object(b, "_check_clean_inputs"), patch.object(b, "_source_sha", return_value=sha):
                    with self.assertRaisesRegex(b.BuildError, "配置 JSON 损坏"):
                        b.snapshot(self.root, "123-2")

    def test_wrong_configuration_container_is_rejected_before_generation(self):
        for name, content in (("settings.json", "[]"), ("holdings.json", "null"), ("groups.json", "{}")):
            with self.subTest(path=name):
                sha = self.revision({name: content})
                with patch.object(b, "_check_clean_inputs"), patch.object(b, "_source_sha", return_value=sha):
                    with self.assertRaisesRegex(b.BuildError, "配置必须是"):
                        b.snapshot(self.root, "123-2")

    def test_cli_exports_identity_and_does_not_overwrite_snapshot(self):
        path = str(Path(self.temp.name) / "build-inputs.json")
        args = ["snapshot", "--root", str(self.root), "--snapshot", path, "--build-id", "456-2"]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(b.main(args), 0)
        env = dict(line.split("=", 1) for line in output.getvalue().splitlines())
        self.assertEqual(env, {"MM_SOURCE_SHA": self.base, "MM_INPUT_HASH": self.frozen["input_hash"],
                               "MM_BUILD_ID": "456-2"})
        before = Path(path).read_bytes()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(b.main(args), 1)
        self.assertEqual(Path(path).read_bytes(), before)

    def test_cli_failure_exit_codes(self):
        path = Path(self.temp.name) / "build-inputs.json"
        path.write_text(json.dumps(self.frozen), encoding="utf-8")
        args = ["verify", "--root", str(self.root), "--snapshot", str(path), "--ref"]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(b.main(args + ["missing-ref"]), 1)
            sha = self.revision({"monitor.py": "changed"})
            self.assertEqual(b.main(args + [sha]), 3)
            path.write_text("not-json", encoding="utf-8")
            self.assertEqual(b.main(args + [self.base]), 1)


class RetryPolicyTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 10, 20, 21, 0, tzinfo=ZoneInfo("America/New_York"))
        self.steps = {
            "inputs": {"outcome": "success"}, "prepare": {"outcome": "success"},
            "receipt": {"outcome": "success"}, "cache-proof": {"outcome": "success"},
            "gen": {"outcome": "success", "outputs": {"publish": "no", "retry_reason": "missing-data"}},
            "seal": {"outcome": "skipped"}, "commit": {"outcome": "skipped"},
        }

    def plan(self, **overrides):
        options = dict(event="schedule", started_at=self.now.isoformat(), attempt="0",
                       day=self.now.date().isoformat(), test_result="success", steps=self.steps)
        options.update(overrides)
        return b.schedule_retry_plan(self.now, **options)

    def test_generation_failure_classification_is_explicit_and_fail_closed(self):
        import requests
        for exc in (requests.Timeout(), requests.ConnectionError(), requests.exceptions.ConnectTimeout()):
            self.assertEqual(b.generation_failure_reason(exc), "network")
        for status in (400, 401, 403, 404, 408, 422, 425, 429, 500, 501, 502, 503, 504, 599):
            response = requests.Response()
            response.status_code = status
            reason = b.generation_failure_reason(requests.HTTPError(response=response))
            self.assertEqual(reason, "network" if status in (408, 425, 429, 500, 502, 503, 504) else "blocked")
        for exc in (ValueError("配置损坏"), TypeError("代码异常"), KeyError("字段缺失"),
                    OSError("磁盘满"), RuntimeError("timeout connection reset"), requests.HTTPError(),
                    requests.exceptions.SSLError(), requests.exceptions.ProxyError()):
            self.assertEqual(b.generation_failure_reason(exc), "blocked")
        wrapped = ValueError("不能因 cause 是网络异常而重跑配置错误")
        wrapped.__cause__ = requests.Timeout()
        self.assertEqual(b.generation_failure_reason(wrapped), "blocked")

    def test_git_failures_only_allow_network_or_local_push_race(self):
        for operation in ("fetch", "push"):
            for error in ("fatal: unable to access: Could not resolve host: github.com",
                          "fatal: Failed to connect to github.com port 443",
                          "fatal: the requested URL returned error: 503", "error: RPC failed; curl 56 Recv failure:"):
                with self.subTest(operation=operation, error=error):
                    self.assertEqual(b.git_failure_reason(operation, 128, error), "network")
            for error in ("fatal: Authentication failed", "Permission denied", "Repository not found",
                          "GH013 protected branch", "pre-receive hook declined", "SSL certificate problem",
                          "disk full", "unknown timeout", "the requested URL returned error: 403"):
                self.assertEqual(b.git_failure_reason(operation, 1, error), "blocked")
        race = "! [rejected] HEAD -> main (fetch first)"
        self.assertEqual(b.git_failure_reason("push", 1, race), "race")
        self.assertEqual(b.git_failure_reason("fetch", 1, race), "blocked")
        self.assertEqual(b.git_failure_reason("verify", 1, "Connection reset by peer"), "blocked")
        self.assertEqual(b.git_failure_reason("push", 0, "Connection reset by peer"), "blocked")
        self.assertEqual(b.git_failure_reason("push", 1, "Permission denied\nConnection reset by peer"), "blocked")

    def test_three_retry_reasons_have_fixed_delay_and_incremented_bound(self):
        self.assertEqual(self.plan(), {"allowed": True, "retry_day": "2026-10-20",
            "retry_attempt": 1, "delay_minutes": 30, "reason": "missing-data"})
        self.steps["gen"] = {"outcome": "failure", "outputs": {"retry_reason": "network"}}
        self.assertEqual(self.plan()["reason"], "generation-network")
        self.steps["gen"] = {"outcome": "success", "outputs": {"retry_reason": "none"}}
        self.steps["seal"] = {"outcome": "success"}
        self.steps["commit"] = {"outcome": "failure", "outputs": {"retry_reason": "network"}}
        self.assertEqual(self.plan()["reason"], "commit-network")
        self.assertEqual(self.plan(attempt="6")["retry_attempt"], 7)
        self.assertFalse(self.plan(attempt="7")["allowed"])

    def test_unknown_failure_missing_outputs_and_skipped_gen_never_retry(self):
        for outcome in ("failure", "skipped", "cancelled", "success"):
            for reason in ("", "none", "blocked", "exception"):
                with self.subTest(outcome=outcome, reason=reason):
                    self.steps["gen"] = {"outcome": outcome, "outputs": {"retry_reason": reason}}
                    self.assertFalse(self.plan()["allowed"])
        self.steps["gen"] = {"outcome": "success", "outputs": {"publish": "no"}}
        self.assertFalse(self.plan()["allowed"])

    def test_any_proof_or_test_failure_blocks_retry_even_with_network_failure(self):
        self.steps["gen"] = {"outcome": "failure", "outputs": {"retry_reason": "network"}}
        for test in ("failure", "cancelled", "skipped", ""):
            self.assertFalse(self.plan(test_result=test)["allowed"])
        for key in ("inputs", "prepare", "cache-proof", "cache-save", "receipt", "seal", "other-step"):
            for outcome in ("failure", "cancelled"):
                steps = copy.deepcopy(self.steps)
                steps[key] = {"outcome": outcome}
                self.assertFalse(self.plan(steps=steps)["allowed"], (key, outcome))
        for event in ("workflow_dispatch", "push", "local", ""):
            self.assertFalse(self.plan(event=event)["allowed"])

    def test_commit_proof_failure_race_or_success_never_restarts_generation(self):
        self.steps["gen"] = {"outcome": "success", "outputs": {"retry_reason": "none"}}
        self.steps["seal"] = {"outcome": "success"}
        for outcome, reason in (("failure", "blocked"), ("failure", "race"), ("failure", ""),
                                ("success", "network"), ("cancelled", "network")):
            self.steps["commit"] = {"outcome": outcome, "outputs": {"retry_reason": reason}}
            self.assertFalse(self.plan()["allowed"])
        self.steps["commit"] = {"outcome": "failure", "outputs": {"retry_reason": "network"}}
        self.steps["gen"]["outputs"]["retry_reason"] = "blocked"
        self.assertFalse(self.plan()["allowed"], "已隔离的代码异常也不能当作缺数续链")

    def test_window_delay_and_same_day_boundaries_in_both_dst_offsets(self):
        for month in (1, 7, 11):
            for hour, minute, expected in ((19, 59, False), (20, 0, True), (23, 29, True),
                                            (23, 30, False), (23, 59, False), (0, 0, False)):
                with self.subTest(month=month, hour=hour, minute=minute):
                    self.now = datetime(2026, month, 20, hour, minute, tzinfo=ZoneInfo("America/New_York"))
                    self.assertEqual(self.plan()["allowed"], expected)
        self.now = datetime(2026, 10, 21, 21, 0, tzinfo=ZoneInfo("America/New_York"))
        self.assertFalse(self.plan(day="2026-10-20")["allowed"])
        self.assertFalse(self.plan(started_at=(self.now - timedelta(days=1)).isoformat())["allowed"])
        for started in ("", "bad", "2026-10-21T21:00:00"):
            self.assertFalse(self.plan(started_at=started)["allowed"])

    def test_context_rejects_invalid_counts_dates_and_non_thirty_minute_delay(self):
        self.assertEqual(b.retry_context(self.now)["retry_attempt"], 0)
        for attempt, day, delay in (("8", "2026-10-20", "30"), ("-1", "2026-10-20", ""),
                ("1", "", "30"), ("", "", "30"), ("0", "2026-10-20", "30"),
                ("1", "2026-02-30", "30"), ("1", "2026-10-20", "0"),
                ("01", "2026-10-20", "30"), ("1", "2026-10-20", "35"),
                ("1\n2", "2026-10-20", "30")):
            with self.subTest(attempt=attempt, day=day, delay=delay), self.assertRaises(b.BuildError):
                b.retry_context(self.now, attempt, day, delay)
        self.assertFalse(b.retry_context(self.now, "1", "2026-10-19", "30")["allowed"])
        self.assertTrue(b.retry_context(self.now, "7", "2026-10-20", "30")["allowed"])
        with self.assertRaises(b.BuildError):
            b.retry_context(self.now.replace(tzinfo=None))
        with self.assertRaises(b.BuildError):
            b.retry_context(self.now, "1", "2026-10-20", require_delay=True)

    def test_cli_retry_outputs_and_git_classification_are_offline(self):
        from unittest.mock import Mock
        clock = Mock(wraps=b.datetime)
        clock.now.return_value = self.now
        env = {"MM_EVENT": "schedule", "MM_STARTED_AT": self.now.isoformat(),
               "MM_RETRY_ATTEMPT": "2", "MM_RETRY_DAY": "2026-10-20", "MM_TEST_RESULT": "success",
               "MM_STEP_RESULTS": json.dumps(self.steps)}
        expected = self.plan()
        with patch.dict(os.environ, env, clear=True), patch.object(b, "datetime", clock), \
                patch.object(socket, "socket", side_effect=AssertionError("禁止联网")):
            with patch.object(b, "schedule_retry_plan", return_value=expected) as plan:
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(b.main(["retry-plan"]), 0)
                self.assertIn("allowed=true", output.getvalue())
                self.assertEqual(plan.call_args.kwargs["attempt"], "2")
        with patch.object(sys, "stdin", io.StringIO("fatal: Could not resolve host: github.com")):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(b.main(["git-failure", "--operation", "fetch", "--returncode", "128"]), 0)
            self.assertEqual(output.getvalue(), "network\n")

    def test_monitor_failure_outputs_preserve_exception_and_do_not_write_real_receipts(self):
        import monitor as m
        with tempfile.TemporaryDirectory(prefix="mm-retry-output-") as directory:
            output = Path(directory) / "github-output"
            for exc in (m.requests.Timeout("合成网络故障"), ValueError("合成配置错误"), TypeError("合成代码错误")):
                output.write_text("", encoding="utf-8")
                with patch.object(m, "RuntimeState") as runtime, patch.object(m, "_main", side_effect=exc), \
                        patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}), \
                        patch.object(socket, "socket", side_effect=AssertionError("禁止联网")):
                    with self.assertRaises(type(exc)) as raised:
                        m.main([])
                    self.assertIs(raised.exception, exc)
                    runtime.return_value.receipt.assert_called_once()
                self.assertEqual(output.read_text(encoding="utf-8"), "retry_reason=" + b.generation_failure_reason(exc) + "\n")

    def test_retry_output_io_failures_preserve_original_exception_and_real_receipt(self):
        import monitor as m
        failures = (
            ("open", FileNotFoundError("合成输出目录缺失")),
            ("open", PermissionError("合成输出权限不足")),
            ("open", UnicodeDecodeError("utf-8", b"\xff", 0, 1, "合成编码损坏")),
            ("write", OSError("合成输出写入失败")),
            ("write", ValueError("合成输出流已关闭")),
            ("close", OSError("合成输出关闭失败")),
        )
        for stage, output_error in failures:
            with self.subTest(stage=stage, error=type(output_error).__name__), \
                    tempfile.TemporaryDirectory(prefix="mm-output-failure-") as directory:
                root = Path(directory)
                output = root / "github-output"
                original = ValueError("holdings.json 读取失败：合成原始根因")
                original.__cause__ = FileNotFoundError("合成清单缺失")
                opened = mock_open()
                if stage == "open":
                    opened.side_effect = output_error
                elif stage == "write":
                    opened.return_value.write.side_effect = output_error
                else:
                    opened.return_value.__exit__.side_effect = output_error
                with patch.object(m, "BASE", directory), patch.object(m, "_main", side_effect=original), \
                        patch.dict(os.environ, {"GITHUB_OUTPUT": str(output)}), \
                        patch("builtins.open", opened), \
                        patch.object(socket, "socket", side_effect=AssertionError("禁止联网")):
                    with self.assertRaises(ValueError) as raised:
                        m.main([])
                self.assertIs(raised.exception, original)
                self.assertIsInstance(raised.exception.__cause__, FileNotFoundError)
                receipt = json.loads((root / "run-receipt.json").read_bytes())
                self.assertEqual(receipt["result"], "failed")
                self.assertEqual(receipt["reason"], "ValueError: " + str(original))
                opened.assert_called_once_with(str(output), "a", encoding="utf-8")
                self.assertFalse(output.exists())
                self.assertFalse((root / "index.html").exists())
                self.assertFalse((root / "status.json").exists())

    def test_missing_retry_output_does_not_authorize_network_failure_retry(self):
        self.steps["gen"] = {"outcome": "failure", "outputs": {}}
        self.assertFalse(self.plan()["allowed"])
        self.steps["gen"] = {"outcome": "success", "outputs": {"publish": "no"}}
        self.assertFalse(self.plan()["allowed"])

    def test_isolated_analysis_error_is_structured_not_a_missing_quote(self):
        import monitor as m
        m._RETRY_BLOCKED.clear()
        self.addCleanup(m._RETRY_BLOCKED.clear)
        with patch.object(m, "analyze_symbol", side_effect=TypeError("合成代码异常")):
            _, _, detail = m._analyze_symbol_safely("TEST", {}, {"source": "offline"}, "watchlist")
        self.assertTrue(m._RETRY_BLOCKED.is_set())
        self.assertIsNone(detail["price"])

    def test_swallowed_quote_code_errors_block_missing_data_retry_outputs(self):
        import monitor as m
        self.addCleanup(m._RETRY_BLOCKED.clear)
        for loader in (m._fetch_quote, m.nasdaq_history, m.stooq_history, m.yahoo_history):
            for exc, reason in ((TypeError("合成代码异常"), "blocked"), (m.requests.Timeout(), "missing-data")):
                m._RETRY_BLOCKED.clear()
                output = mock_open()
                with patch.object(m, "fetch_history", side_effect=exc), \
                        patch.object(m.requests, "get", side_effect=exc), patch.object(m, "log"), \
                        patch.object(m, "QUOTE_DEADLINE", None), patch.object(m, "RUN_DEADLINE", None), \
                        patch.object(m.YAHOO_GATE, "allow", return_value=True), \
                        patch.object(m.STOOQ_GATE, "allow", return_value=True), \
                        patch.object(socket, "socket", side_effect=AssertionError("禁止联网")), \
                        patch.dict(os.environ, {"GITHUB_OUTPUT": "synthetic-output"}), patch("builtins.open", output):
                    self.assertIsNone(loader("TEST"))
                    m.retry_output("missing-data")
                output().write.assert_called_once_with("retry_reason=" + reason + "\n")

    def test_ensure_dispatch_preserves_retry_day_and_attempt(self):
        import monitor as m
        from unittest.mock import Mock
        clock = Mock(wraps=m.datetime)
        clock.now.return_value = self.now
        env = {"MM_RETRY_DAY": "2026-10-20", "MM_RETRY_ATTEMPT": "3"}
        with patch.dict(os.environ, env), patch.object(m, "datetime", clock), \
                patch.object(m, "plan_run", return_value={"target": "2026-10-20"}), \
                patch("builtins.open", mock_open(read_data="{}")), patch.object(m, "RuntimeState"), \
                patch.object(m.requests, "get") as get, patch.object(m.requests, "post") as post, \
                patch.object(socket, "socket", side_effect=AssertionError("禁止联网")), \
                contextlib.redirect_stdout(io.StringIO()):
            get.return_value.json.return_value = {"workflow_runs": []}
            self.assertEqual(m.ensure_schedule_run(), 0)
        self.assertEqual(post.call_args.kwargs["json"], {"ref": "main", "inputs": {
            "source": "schedule-fallback", "retry_day": "2026-10-20", "retry_attempt": "3"}})


@unittest.skipUnless(shutil.which("bash"), "本机没有 Bash；提交步骤仿真须在 CI 验证")
class RetryCommitShellTests(unittest.TestCase):
    """执行真实工作流 Shell；git 全部为函数桩，证明命令仅记录顺序，分类器真实运行。"""
    def run_commit(self, scenario):
        daily = (ROOT / ".github/workflows/daily.yml").read_text(encoding="utf-8")
        block = daily.split("      - name: 校验最新输入并提交更新", 1)[1].split("      - name:", 1)[0]
        script = "\n".join(line[10:] for line in block.split("        run: |", 1)[1].splitlines() if line.strip())
        harness = r'''
function git() {
  printf 'git %s\n' "$*" >> "$TRACE"
  case "$1" in
    config|reset|add|commit) return 0 ;;
    fetch)
      n=$(< "$COUNT"); printf '%s' "$((n+1))" > "$COUNT"
      if [ "$SCENARIO" = fetch-network ]; then printf 'fatal: Could not resolve host: github.com\n'; return 128; fi
      return 0 ;;
    rev-parse) printf 'target-%s\n' "$(< "$COUNT")"; return 0 ;;
    push)
      case "$SCENARIO" in
        denied) printf 'fatal: Authentication failed\n'; return 128 ;;
        race|input-changed) printf '! [rejected] HEAD -> main (fetch first)\n'; return 1 ;;
        success) return 0 ;;
        *) printf 'fatal: the requested URL returned error: 503\n'; return 128 ;;
      esac ;;
    *) return 91 ;;
  esac
}
function python() {
  printf 'python %s\n' "$*" >> "$TRACE"
  case "$2" in
    stage) printf 'staged\n' ;;
    git-failure) "$REAL_PYTHON" -B "$HELPER" "${@:2}" ;;
    verify)
      if [ "$SCENARIO" = input-changed ] && [ "$(< "$COUNT")" = 2 ]; then return 3; fi
      return 0 ;;
    artifact-state)
      if [ "$SCENARIO" = no-change ]; then printf 'no-change\n'; else printf 'changed\n'; fi ;;
    *) return 92 ;;
  esac
}
'''
        with tempfile.TemporaryDirectory(prefix="mm-retry-shell-") as directory:
            root = Path(directory)
            (root / 'rolling-base').write_text('prior', encoding='ascii')
            bundle = root / "build-artifacts"
            bundle.mkdir()
            for name in b.ARTIFACTS:
                (bundle / name).write_text("合成产物", encoding="utf-8")
            output, trace, count = root / "output", root / "trace", root / "count"
            output.write_text("", encoding="utf-8")
            count.write_text("0", encoding="utf-8")
            env = dict(os.environ, RUNNER_TEMP=root.as_posix(), GITHUB_OUTPUT=output.as_posix(),
                       TRACE=trace.as_posix(), COUNT=count.as_posix(), SCENARIO=scenario,
                       REAL_PYTHON=Path(sys.executable).as_posix(), HELPER=(ROOT / "build_support.py").as_posix(),
                       GIT_ALLOW_PROTOCOL="", BASH_ENV="")
            result = subprocess.run([shutil.which("bash"), "--noprofile", "--norc", "-c", harness + script],
                cwd=root, env=env, text=True, encoding="utf-8", capture_output=True, timeout=30)
            events = trace.read_text(encoding="utf-8").splitlines()
            outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
            return result, events, outputs

    def test_five_network_pushes_verify_full_inputs_before_every_reset_and_push(self):
        result, events, outputs = self.run_commit("network")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(outputs["retry_reason"], "network")
        self.assertEqual(events.count("git push --force-with-lease=refs/heads/mm-snapshots-v1:prior origin staged:refs/heads/mm-snapshots-v1"), 5)
        self.assertEqual(events.count("git fetch origin main"), 5)
        for attempt in range(1, 6):
            verify = next(i for i, event in enumerate(events) if " verify " in event and event.endswith(f"--ref target-{attempt}"))
            state = next(i for i, event in enumerate(events) if " artifact-state " in event and event.endswith(f"--ref target-{attempt}"))
            reset = events.index(f"python snapshot_store.py stage target-{attempt}")
            push = events.index("git push --force-with-lease=refs/heads/mm-snapshots-v1:prior origin staged:refs/heads/mm-snapshots-v1", reset)
            self.assertLess(verify, state)
            self.assertLess(state, reset)
            self.assertLess(reset, push)

    def test_input_change_after_push_race_stops_before_second_reset(self):
        result, events, outputs = self.run_commit("input-changed")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(outputs["retry_reason"], "blocked")
        self.assertEqual(events.count("git fetch origin main"), 2)
        self.assertEqual(events.count("git push --force-with-lease=refs/heads/mm-snapshots-v1:prior origin staged:refs/heads/mm-snapshots-v1"), 1)
        self.assertNotIn("python snapshot_store.py stage target-2", events)

    def test_permanent_push_failure_stops_immediately_and_keeps_job_failed(self):
        result, events, outputs = self.run_commit("denied")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(outputs["retry_reason"], "blocked")
        self.assertEqual(events.count("git push --force-with-lease=refs/heads/mm-snapshots-v1:prior origin staged:refs/heads/mm-snapshots-v1"), 1)

    def test_exhausted_races_do_not_schedule_a_new_generation(self):
        result, events, outputs = self.run_commit("race")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(outputs["retry_reason"], "blocked")
        self.assertEqual(events.count("git push --force-with-lease=refs/heads/mm-snapshots-v1:prior origin staged:refs/heads/mm-snapshots-v1"), 5)

    def test_fetch_network_failure_is_bounded_and_never_uses_unverified_target(self):
        result, events, outputs = self.run_commit("fetch-network")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(outputs["retry_reason"], "network")
        self.assertEqual(events.count("git fetch origin main"), 5)
        self.assertFalse(any(event.startswith("git reset") or event.startswith("git push") for event in events))

    def test_success_and_no_change_keep_existing_commit_results(self):
        for scenario, expected in (("success", "committed"), ("no-change", "no-change")):
            with self.subTest(scenario=scenario):
                result, events, outputs = self.run_commit(scenario)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(outputs["result"], expected)
                self.assertEqual(events.count("git push --force-with-lease=refs/heads/mm-snapshots-v1:prior origin staged:refs/heads/mm-snapshots-v1"), int(scenario == "success"))


class WorkflowContractTests(unittest.TestCase):
    def test_defer_non_position_edits(self):
        html=(ROOT/'edit.html').read_text(encoding='utf8')
        js=html[html.index('const isSectorGroup='):html.index('function parseTarget(')]
        js+=html[html.index('function deferListPublish('):html.index("$('btnSave').onclick=")]
        js+="""
const assert=require('node:assert/strict');
const GROUPS=['positions','focus','technology','energy'].map(key=>({key}));
const old={positions:{P:{hold:'long'}},focus:{},technology:{T:{note:'a',target:50}},energy:{},group_monitoring:{focus:true}};
const moved={...old,technology:{},focus:{T:{note:'a',target:50,sector:'technology'}}};
assert(deferListPublish(old,moved));assert(deferListPublish(moved,old));
assert(deferListPublish(old,{...old,technology:{},energy:old.technology}));
assert(deferListPublish(old,{...old,technology:{T:{note:'b',target:50}}}));
// 2026-12-17 用户：持仓内长持↔短持与改备注一样延迟发布，下次运行才生效。
assert(deferListPublish(old,{...old,positions:{P:{hold:'short'}}}));
assert(deferListPublish({...old,positions:{P:{hold:'short'}}},old));
assert(deferListPublish(moved,{...moved,positions:{P:{hold:'short'}}}));
for(const edit of [old,{...moved,positions:{}},{...moved,focus:{}},{...moved,energy:{Z:{}}},
 {...moved,focus:{T:{note:'a',target:51,sector:'technology'}}},{...moved,group_monitoring:{focus:false}},
 {...old,positions:{P:{hold:'bogus'}}},{...old,positions:{P:{hold:'long',cost:10}}},
 {...old,positions:{},focus:{P:{hold:'short'}}},{...old,positions:{...old.positions,T:{}},technology:{}}])assert(!deferListPublish(old,edit));
"""
        subprocess.run(['node'],input=js.encode(),check=True)

    def test_partial_days_merge_and_restore(self):
        import snapshot_store as st
        from monitor_snapshot import track_signals
        day='2026-12-15'
        def part(symbol,active):
            snap={'mode':'closed','target_trade_date':day,'signal_members':{'rsi':{'red':[{'symbol':symbol,'rsi_hits':'RSI 3条 ↓超卖'}]}} if active else {}}
            track_signals(snap,{},[symbol])
            details={symbol:{'data_date':day,'price':103,'boll_dn':100,'track_touch':[105,102],'ma_gap':23.0,'ma_dev_threshold':20.0}}
            return st.collect_close(snap,details,{'AAA','BBB','CCC'})
        first=part('AAA',True)
        archive=st.rotate({},first,first)
        for symbol in ['BBB','BBB']:
            close=part(symbol,True)
            archive=st.rotate(archive,close,close)
        latest={'track_closes':{},'track_age_version':3}
        st.recover(latest,archive)
        base=latest['track_closes'][day]
        self.assertEqual(base['valid'],['AAA','BBB'])
        self.assertEqual(base['rows']['AAA|tech'][5],1)
        self.assertEqual(first['facts']['AAA']['boll_dn_gap'],2)
        amended=part('AAA',False)
        archive=st.rotate(archive,amended,amended)
        st.recover(latest,archive)
        self.assertEqual(set(latest['track_closes'][day]['rows']),{'BBB|tech'})
        nextday={'mode':'closed','target_trade_date':'2026-12-16','signal_members':{}}
        track_signals(nextday,latest,{'AAA','BBB','CCC'})
        self.assertEqual(set(nextday['tracking']),{'BBB'})
        self.assertEqual(len(archive),1)
        with self.assertRaises(ValueError):
            st.rotate(archive,dict(first,mode='intraday'),first)

    def test_archive_rotation_and_parentless_roundtrip(self):
        import snapshot_store as store
        from market_sessions import preceding_sessions
        dates = preceding_sessions('2026-12-15', 62)
        archive = {}
        snap = {'mode':'closed','summary':{'today_prices':1,'total':1},'data_lag':{'fresh':True}}
        for day in dates:
            snap.update(target_trade_date=day,track_closes={day:{'rows':{},'valid':['TEST']}})
            archive = store.rotate(archive,snap)
        self.assertEqual(sorted(archive), dates[-60:])
        self.assertEqual(store.rotate(archive,dict(snap, mode='manual_or_config')),archive)
        self.assertEqual(store.rotate(archive,dict(snap, data_lag={})),archive)
        with self.assertRaises(ValueError):
            store.rotate(archive,dict(snap,target_trade_date=dates[0]))
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(['git','init','-q',folder],check=True)
            env = {'GIT_DIR':str(Path(folder)/'.git'),'GIT_WORK_TREE':folder,
                   'GIT_AUTHOR_NAME':'Test','GIT_AUTHOR_EMAIL':'test@example.org',
                   'GIT_COMMITTER_NAME':'Test','GIT_COMMITTER_EMAIL':'test@example.org'}
            with patch.dict(os.environ,env):
                for n in range(2):
                    snap['run_id']=n
                    oid=store.save_root(json.dumps(snap).encode(),archive)
                    self.assertEqual(store.git('rev-list','--count',oid).strip(),b'1')
                    self.assertEqual(store.load(oid),(snap,archive))


    def test_path_policy_covers_production_but_not_tests_or_outputs(self):
        for path in b.REQUIRED_INPUTS | {"quote_adapter.py", "page_assets.py", "rules_config.py",
                                       "assets/deep/card.css", "manifest.webmanifest"}:
            with self.subTest(path=path):
                self.assertTrue(b.is_build_input(path))
        for path in b.EXCLUDED_INPUTS | {"tests/new.py", "tests/new.js", "outputs/report.html",
                                        "README.md", ".cache/market-monitor.json"}:
            with self.subTest(path=path):
                self.assertFalse(b.is_build_input(path))

    def test_daily_trigger_patterns_match_helper(self):
        daily = (ROOT / ".github/workflows/daily.yml").read_text(encoding="utf-8")
        paths = re.findall(r"^      - '([^']+)'$", daily, re.M)
        self.assertEqual([p for p in paths if not p.startswith("!")], list(b.BUILD_INPUT_PATTERNS))
        self.assertEqual({p[1:] for p in paths if p.startswith("!")}, b.EXCLUDED_INPUTS)

    def test_ci_cache_artifact_matrix_and_publish_order(self):
        daily = (ROOT / ".github/workflows/daily.yml").read_text(encoding="utf-8")
        tests = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
        ensure = (ROOT / ".github/workflows/ensure-morning.yml").read_text(encoding="utf-8")
        self.assertIn("python-version: ['3.11', '3.13']", tests)
        for workflow in (daily, tests, ensure):
            self.assertIn("python -m pip install -r requirements.txt", workflow)
            self.assertNotRegex(workflow, r"(?m)^\s+schedule:")
        self.assertIn("python-version: '3.11'", daily)
        self.assertIn("python-version: '3.11'", ensure)
        self.assertIn("      - 'tests/**'", tests)
        self.assertNotIn("      - '*.py'", tests)
        self.assertIn("actions/cache/restore@v4", daily)
        save_block = daily[daily.index("      - name: 保存成功辅助缓存"):daily.index("      - name: 上传运行回执")]
        self.assertIn("actions/cache/save@v4", save_block)
        self.assertNotIn("publish", save_block)
        self.assertIn("always()", save_block)
        self.assertLess(daily.index("actions/cache/save@v4"), daily.index("python snapshot_store.py stage"))
        self.assertLess(daily.index("actions/upload-artifact@v4"), daily.index("python snapshot_store.py stage"))
        self.assertIn("run-receipt.json", daily)
        loop = daily[daily.index("for i in 1 2 3 4 5;"):]
        self.assertLess(loop.index('verify \\'), loop.index('python snapshot_store.py stage "$target"'))
        self.assertLess(loop.index('artifact-state \\'), loop.index('python snapshot_store.py stage "$target"'))
        self.assertLess(loop.index("no-change"), loop.index("python snapshot_store.py stage"))
        self.assertIn('ref=refs/heads/mm-snapshots-v1', loop)
        self.assertIn('git push --force-with-lease="$ref:$expected" origin "$oid:$ref"', loop)
        self.assertNotIn('HEAD:main', loop)
        self.assertNotIn('git push --force ', loop)
        self.assertIn('actions/deploy-pages@v4', loop)

    def test_mixed_push_dedup_keeps_publishing_manual_and_browser_gates(self):
        tests = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
        daily = (ROOT / ".github/workflows/daily.yml").read_text(encoding="utf-8")
        self.assertIn("called_by_daily: true", daily)
        self.assertIn("workflow_call:", tests)
        self.assertIn("workflow_dispatch:", tests)
        self.assertIn("pull_request:", tests)
        self.assertIn("fetch-depth: 0", tests)
        self.assertIn("--ci-should-run", tests)
        self.assertEqual(tests.count("if: ${{ needs.scope.outputs.run_tests == 'true' }}"), 2)
        self.assertIn('"$GITHUB_EVENT_NAME" != push', tests)
        self.assertIn("python-version: ['3.11', '3.13']", tests)
        self.assertIn("tests/mm_test_render.py --chrome", tests)
        self.assertIn("runner 缺少 Chromium/Chrome", tests)
        self.assertNotIn("continue-on-error", tests)
        self.assertNotIn("npm install", tests)
        self.assertNotIn("playwright install", tests)
        self.assertIn("needs: test", daily)

    def test_ensure_serializes_check_and_dispatch_without_taking_daily_lock(self):
        ensure = (ROOT / ".github/workflows/ensure-morning.yml").read_text(encoding="utf-8")
        daily = (ROOT / ".github/workflows/daily.yml").read_text(encoding="utf-8")
        self.assertRegex(ensure, r"concurrency:\s+group: market-monitor-ensure\s+cancel-in-progress: false")
        self.assertRegex(daily, r"concurrency:\s+#[^\n]+\s+group: .*'monitor-deferred' \|\| 'market-monitor' \}\}\s+cancel-in-progress: false")
        self.assertIn("if: github.event_name != 'push' || github.event.head_commit.message != '更新分组/备注/长短持 [defer-monitor]'", daily)
        self.assertLess(ensure.index("concurrency:"), ensure.index("jobs:"))
        self.assertIn("python monitor.py --ensure-schedule-run", ensure)
        self.assertNotRegex(ensure, r"(?m)^\s+schedule:")

    def test_delayed_ensure_checks_latest_main_and_validates_metadata(self):
        ensure = (ROOT / ".github/workflows/ensure-morning.yml").read_text(encoding="utf-8")
        checkout = ensure.split("uses: actions/checkout@v4", 1)[1].split("      - name:", 1)[0]
        self.assertIn("ref: main", checkout)
        self.assertLess(ensure.index("sleep $((DELAY * 60))"), ensure.index("uses: actions/checkout@v4"))
        self.assertIn('if [ "$DELAY" != 30 ]', ensure)
        self.assertNotIn("DELAY=35", ensure)
        self.assertIn("python build_support.py retry-context", ensure)
        for name in ("MM_RETRY_ATTEMPT", "MM_RETRY_DAY", "MM_RETRY_DELAY"):
            self.assertIn(name, ensure)
        self.assertEqual(ensure.count("if: ${{ steps.retry-context.outputs.allowed == 'true' }}"), 2)

    def test_retry_dispatch_is_after_commit_always_without_failure_masking(self):
        daily = (ROOT / ".github/workflows/daily.yml").read_text(encoding="utf-8")
        retry = daily[daily.index("      - name: 判断是否允许延迟重试"):]
        self.assertLess(daily.index("git push --force-with-lease="), daily.index("id: retry-plan"))
        # 2026-12-11：AI 报告整个撤掉，notify-ai job 不再存在；延迟重试链恒两处。
        self.assertNotIn("notify-ai", daily)
        self.assertEqual(retry.count("always() && !cancelled()"), 2)
        self.assertIn("MM_TEST_RESULT: ${{ needs.test.result }}", retry)
        self.assertIn("MM_STEP_RESULTS: ${{ toJSON(steps) }}", retry)
        self.assertIn('python "$RUNNER_TEMP/build_support.py" retry-plan', retry)
        self.assertIn('gh workflow run ensure-morning.yml --ref main', retry)
        self.assertIn('-f delay_minutes=30 -f retry_attempt="$RETRY_ATTEMPT" -f retry_day="$RETRY_DAY"', retry)
        self.assertNotIn("continue-on-error", daily)
        self.assertEqual(daily.count("gh workflow run ensure-morning.yml"), 1)
        for step_id in ("inputs", "prepare", "cache-proof", "cache-save", "receipt", "seal", "commit"):
            self.assertIn("id: " + step_id, daily)
        self.assertIn("needs: test", daily)

    def test_commit_failures_are_classified_only_at_transport_boundaries(self):
        daily = (ROOT / ".github/workflows/daily.yml").read_text(encoding="utf-8")
        commit = daily.split("      - name: 校验最新输入并提交更新", 1)[1].split("      - name:", 1)[0]
        self.assertIn('echo "retry_reason=blocked"', commit)
        self.assertIn("git-failure --operation fetch", commit)
        self.assertIn("git-failure --operation push", commit)
        self.assertIn('case "$reason" in network|race)', commit)
        self.assertIn('if [ "$reason" = network ]; then echo "retry_reason=network"', commit)
        self.assertTrue(commit.rstrip().endswith("exit 1"))
        self.assertNotIn("|| true", commit)
        loop = commit[commit.index("for i in 1 2 3 4 5;"):]
        for proof in ('verify \\', 'artifact-state \\'):
            self.assertLess(loop.index(proof), loop.index('python snapshot_store.py stage "$target"'))

    def test_runtime_dependency_closure_is_pinned_for_both_python_versions(self):
        # 不依赖联网解析：先验证每项均精确固定，以及已知运行依赖闭包未遗漏。
        lines = [line.strip() for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
                 if line.strip() and not line.startswith("#")]
        names = set()
        for line in lines:
            match = re.fullmatch(r'([A-Za-z0-9_-]+)==([0-9][0-9a-z.]*)(?:; python_version (?:<|>=) "3.12")?', line)
            self.assertIsNotNone(match, line)
            names.add(match[1].lower().replace("_", "-"))
        self.assertEqual(names, {"requests", "exchange-calendars", "certifi", "charset-normalizer", "idna",
                                 "urllib3", "numpy", "pandas", "pyluach", "toolz", "tzdata",
                                 "korean-lunar-calendar", "python-dateutil", "six"})
        self.assertIn('numpy==2.2.6; python_version < "3.12"', lines)
        self.assertIn('numpy==2.5.3; python_version >= "3.12"', lines)

    def test_preview_ignores_do_not_hide_production_or_future_data(self):
        patterns = (ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("/data/empty-snapshot.json", patterns)
        for forbidden in ("data/", "/data/", "*.json", "*.html", "*.py", "assets/", "config/"):
            self.assertNotIn(forbidden, patterns.splitlines())
        files = sorted(b.REQUIRED_INPUTS | {"data/production.json", "assets/card.css", "config/settings.json"})
        result = subprocess.run(["git", "check-ignore", "--no-index", "--stdin"],
                                cwd=ROOT, input="\n".join(files) + "\n", text=True,
                                encoding="utf-8", capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")


class RulesTemplateTests(unittest.TestCase):
    """独立纯内存模板专项，不导入 monitor、不生成正式产物。"""

    @staticmethod
    def plain(markup):
        return html.unescape(re.sub(r'<[^>]+>', '', markup))

    def test_templates_render_without_files_network_or_monitor(self):
        with patch.object(Path, 'read_text', side_effect=AssertionError('禁止读临时素材')), \
                patch.object(Path, 'read_bytes', side_effect=AssertionError('禁止读文件')), \
                patch.object(socket, 'socket', side_effect=AssertionError('禁止联网')):
            markup = assets.rules_template({}, {})
        self.assertEqual(markup.count('<template id="rulesTpl">'), 1)
        self.assertEqual(markup.count('<template id="glossaryTpl">'), 1)
        self.assertNotIn('${', markup)
        self.assertNotIn('<details', markup)
        self.assertNotIn('<script', markup)
        self.assertNotRegex(self.plain(markup), r'灰灯|不计灰|转灰列|紫(?:红)?虚线空心灯')
        for summary in ('预警规则', '名词解释和抓取'):
            self.assertIn('<summary>' + summary + '</summary>', markup)

    def test_rule_ids_remain_unique_without_internal_links_or_navigation(self):
        rules = assets.rules_body({}, {})
        glossary = assets.glossary_body({}, {})
        ids = re.findall(r'\bid="([^"]+)"', rules + glossary)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertFalse(hasattr(assets, 'RULE_CROSS_LINKS'))
        self.assertFalse(hasattr(assets, 'RULE_LINK_LABELS'))
        for markup in (rules, glossary, assets.rules_template({}, {})):
            self.assertNotRegex(markup, r'href\s*=\s*[\"\']\s*#')
            self.assertNotRegex(markup, r'<nav\b|rule-jump|rule-cross-link|rule-cross-nav')
            self.assertNotRegex(markup, r'\bon\w+\s*=|\btabindex\s*=')
        source_links = re.findall(r'<a\b[^>]+href="([^"]+)"[^>]*>.*?</a>', glossary, re.S)
        self.assertTrue(source_links, '保留外部来源链接，不能将所有链接一起删除')
        self.assertTrue(all(link.startswith('https://') for link in source_links))
        self.assertIn('History of Market', self.plain(glossary))
        for alias in ('alerts', 'display', 'quiet', 'loss', 'space', 'reached',
                      'earnings', 'missing', 'terms', 'fetch',
                      'change-terms', 'boll-terms', 'rsi-terms',
                      'volume-terms', 'ma-terms', 'target-terms', 'earnings-terms',
                      'fetch-consensus', 'fetch-after-earnings', 'fetch-earnings-cache',
                      'dataSourceRules'):
            self.assertIn(alias, ids)

    @unittest.skip("2026-12-15 新规则表口径：旧档位守门已由规则表一致性测试取代")
    def test_latest_rules_and_sorting_keep_gray_and_group_conditions(self):
        rules = assets.rules_body({}, {})
        text = self.plain(rules)
        for term in ('RSI 3条 ↓超卖红灯', 'RSI 3条 ↑超买黄灯白灯白灯',
                     '持仓盈亏 持仓分组',
                     '浮盈或浮亏达到 ±10%', '只作提示，不再出红灯。',
                     '两者只保留在主表，不进入“无异动”，不计入统计面板',
                     '仅紫灯（空间达标或达到目标价的实心紫）且描述区无其它文字同样折叠',
                     '布林下轨▼ + RSI 0条黄灯白灯',
                     'RSI 2条 ↓超卖黄灯',
                     '布林上轨▲ + RSI 1条 ↑超买黄灯仅文字无提示',
                      '布林上轨▲ + RSI 1条 ↓超卖（反）白灯仅文字无提示',
                      '均线偏离', '均线（现价在±1%内）'):
            self.assertIn(term, text)
        for deleted in ('加仓价', '减仓价', '点亮橙色', '点亮青色', '已读', '可点红灯', '浮亏≥20%', '进入下轨报警区（逼近自适应）', '排除指数、期货', '行灯取最严重',
                        '单独RSI 3条向上超买 → 文字。', '基本面黄灯'):
            self.assertNotIn(deleted, text)
        second = rules.split('<section id="rule-text">')[1].split('</section>')[0]
        self.assertNotIn('id="nav-up-sell-other"', second)
        self.assertLess(second.index('id="rule-earnings"'), second.index('id="rule-quotes"'))
        third = rules.split('<section id="rule-folded">')[1]
        headings = re.findall(r'<h5 class="rule-layout-heading">(.*?)</h5>', third)
        self.assertEqual(headings, ['目标／共识价', '财报'])
        # 2026-12-05：又有一格白灯说明随「布林下轨▼ + RSI 1条 ↓超卖」改黄，白灯说明从 14 降到 13。
        self.assertEqual(rules.count('class="nav-gray"'), 13)  # 整体下线加仓、减仓、浮亏三处已读转白说明。

    def test_threshold_tables_are_only_in_glossary_and_follow_settings_and_constants(self):
        settings = {'chg_yellow': 7, 'chg_red': 11,
                    'ma_short': 25, 'ma_long': 180, 'boll_n': 30, 'boll_k': 2.7,
                    'boll_near_band_pct': 10, 'boll_near_pct': 0.9,
                    'rsi_high': 82, 'rsi_low1': 18, 'rsi_low2': 21, 'rsi_low': 24, 'near_52w_low_pct': 2.2,
                    'vol_ratio': 2.2, 'vol_ratio_red': 4.4, 'vol_ratio_z': 2.1, 'vol_ratio_red_z': 4.2}
        constants = {'vol_mult': '×0.5 / ×1.1 / ×1.8', 'rsi_periods': '5／10／21',
                     'vol_low_sigma': 0.8, 'vol_high_sigma': 3.1, 'vol_min_returns': 33,
                     'ma_long_band_pct': 1.7, 'ma_confirm_lookback': 8,
                     'ma_confirm_min': 0.75, 'ma_confirm_max': 1.25, 'ma_confirm_default': 0.8,
                     'vol_ratio_base': 22, 'intraday_vol_quiet_min': 19,
                     'boll_sigma_factor': 1.5, 'target_space_pct': 40,
                     'target_high_space_pct': 90, 'earn_soon_days': 5, 'earn_list_days': 12}
        before = copy.deepcopy((settings, constants))
        rules = assets.rules_body(settings, constants)
        glossary = assets.glossary_body(settings, constants)
        self.assertEqual(re.findall(r'<table[^>]*id="([^"]+)"', rules), ['rules-lamp-table'])
        self.assertNotIn('glossary-chg-table', rules)
        self.assertNotIn('glossary-amp-table', glossary)      # 振幅已整体删除
        self.assertEqual(glossary.count('<table'), 8)
        for kind, expected in (('chg', ['≥3.5%', '≥5.5%', '≥7.7%', '≥12.1%', '≥12.6%', '≥19.8%']),):
            table = re.search(r'<table[^>]+id="glossary-' + kind + r'-table">.*?</table>', glossary, re.S)[0]
            for threshold in expected:
                self.assertIn(threshold, table)
            self.assertIn('1.8% ×1.1', table)
        combined = self.plain(rules + glossary)
        for dynamic in ('均线 · 固定 200 日', '日内触及、穿越不报灯', '不报灯', '持平归入上方',
                        '布林为30日、±2.7倍', '×0.6（当前10%设置）',
                        '≥82超买', '1条线≤18', '2条线都≤21', '3条线都≤24',
                        '红k＝4.2', '黄k＝2.1', '红F＝4.4×', '黄F＝2.2×',
                        '红≥4.4×、黄≥2.2×', '新门槛＝√(T×F)',
                         '此前22日', '不足19分钟',
                        '有效空间≥40%', '≥90%', '未来6～12天', '日波动从0.8%升至2.8%', '不足33个时用基准'):
            self.assertIn(html.unescape(dynamic), combined)
        self.assertNotIn('52周低位（距低点', combined)   # 2026-12-12：规则表只写条件名，不写当前值
        self.assertIn('有效空间≥40%', self.plain(rules))
        self.assertEqual((settings, constants), before)

    @unittest.skip("2026-12-15 新规则表口径：旧档位守门已由规则表一致性测试取代")
    def test_focus_upper_single_rsi_table_cells_are_text_only_in_both_directions(self):
        for markup in (assets.LAMP_RULE_TABLE, assets.rules_body({}, {})):
            table = re.search(r'<table[^>]*id="rules-lamp-table"[^>]*>.*?</table>', markup, re.S)[0]
            self.assertEqual([self.plain(cell) for cell in re.findall(r'<th[^>]*scope="col"[^>]*>(.*?)</th>', table)],
                             ['分类', '条件', '持仓分组', '重点', '其他分组'])
            # 2026-12-03：持仓「上轨 + RSI 1条 ↑超买」白灯→黄灯；反向单条超卖仍白灯。
            for condition, position, css_class in (
                    ('布林上轨▲ + RSI 1条 ↑超买', '黄灯', 'cell-yellow'),
                    ('布林上轨▲ + RSI 1条 ↓超卖（反）', '白灯', 'cell-gray')):
                with self.subTest(condition=condition, rendered=markup != assets.LAMP_RULE_TABLE):
                    rows = [row for row in re.findall(r'<tr\b[^>]*>.*?</tr>', table, re.S)
                            if '<td' in row and self.plain(re.search(r'<td\b[^>]*>(.*?)</td>', row, re.S)[1]) == condition]
                    self.assertEqual(len(rows), 1, condition + '规则行必须唯一')
                    cells = [(attrs, self.plain(body)) for attrs, body in
                             re.findall(r'<td\b([^>]*)>(.*?)</td>', rows[0], re.S)]
                    self.assertEqual(cells, [('', condition), (' class="' + css_class + '"', position),
                                             ('', '仅文字'), ('', '无提示')])
                    self.assertNotRegex(cells[2][0], r'cell-gray|nav-gray|colspan')
                    self.assertIn('<td>仅文字</td>', rows[0])

    @unittest.skip("2026-12-15 新规则表口径：旧档位守门已由规则表一致性测试取代")
    def test_current_three_rule_rows_sync_only_authorized_cells(self):
        cases = (
            ('布林上轨▲ + RSI 1条 ↓超卖（反）', [(' class="cell-gray"', '白灯'), ('', '仅文字'), ('', '无提示')]),
            ('RSI 2条 ↑超买', [(' class="cell-yellow"', '黄灯'), ('', '仅文字'), ('', '无提示')]),
            ('RSI 1条 ↓超卖', [(' class="cell-gray"', '白灯'), (' colspan="2"', '仅文字')]),
            # 2026-12-05：持仓单条 RSI 仅文字改白灯；「布林下轨▼ + RSI 1条 ↓超卖」持仓／重点改黄。
            ('RSI 1条 ↑超买', [(' class="cell-gray"', '白灯'), ('', '无提示'), ('', '无提示')]),
            ('RSI 2条 ↓超卖', [(' class="cell-yellow" colspan="3"', '黄灯')]),
            ('布林下轨▼ + RSI 1条 ↓超卖', [(' class="cell-yellow"', '黄灯'),
                                          (' class="cell-yellow"', '黄灯'), (' class="cell-gray"', '白灯')]),
        )
        for markup in (assets.LAMP_RULE_TABLE, assets.rules_body({}, {}), assets.rules_template({}, {})):
            table = re.search(r'<table[^>]*id="rules-lamp-table"[^>]*>.*?</table>', markup, re.S)[0]
            for condition, expected in cases:
                with self.subTest(condition=condition, source=markup[:35]):
                    rows = [row for row in re.findall(r'<tr\b[^>]*>.*?</tr>', table, re.S)
                            if '<td' in row and self.plain(re.search(r'<td\b[^>]*>(.*?)</td>', row, re.S)[1]) == condition]
                    self.assertEqual(len(rows), 1)
                    cells = [(attrs, self.plain(body)) for attrs, body in
                             re.findall(r'<td\b([^>]*)>(.*?)</td>', rows[0], re.S)]
                    self.assertEqual(cells, [('', condition)] + expected)

    def test_reverse_condition_text_and_all_group_price_rules_are_scoped(self):
        rules = assets.rules_body({}, {})
        reverse = re.findall(r'<span class="rule-reverse">(.*?)</span></td>', rules, re.S)
        self.assertEqual(len(reverse), 6)
        for text in reverse:
            self.assertIn('（反）', self.plain(text))
            self.assertEqual(len(re.findall(r'<span class="ar-(?:band|rsi)-(?:up|down)">', text)), 2)
        self.assertIn('.card .rules-body #rules-lamp-table .rule-reverse{color:var(--dim)}', assets.RULES_CSS)
        self.assertNotIn('rule-reverse', assets.glossary_body({}, {}))
        for condition in ('涨跌幅 · 自适应',):
            row = next(row for row in re.findall(r'<tr\b[^>]*>.*?</tr>', rules, re.S)
                       if condition in self.plain(row))
            cells = re.findall(r'<td\b([^>]*)>(.*?)</td>', row, re.S)
            self.assertEqual([(attrs, self.plain(text)) for attrs, text in cells],
                             [('', condition), (' colspan="3"', '红灯／黄灯')])
            self.assertEqual(self.plain(row).count('红灯／黄灯'), 1)
            self.assertNotIn('cell-gray', row)
        glossary = self.plain(assets.glossary_body({}, {}))
        self.assertNotIn('振幅', glossary)
        self.assertNotIn('不设门槛、不升红黄', glossary)

    def test_condition_arrows_white_only_in_lamp_table_and_earnings_list_note(self):
        css = re.sub(r'/\*.*?\*/', '', assets.RULES_CSS, flags=re.S)
        expected = {f'#rules-lamp-table tbody td:first-of-type .{name}'
                    for name in assets.ARROW_COLORS.values()}
        scoped = []
        for selectors, declarations in re.findall(r'([^{}]+)\{([^{}]*)\}', css):
            names = {selector.strip() for selector in selectors.split(',')}
            if names & expected:
                self.assertEqual(names, expected)
                self.assertEqual(declarations, 'color:var(--white)')
                scoped.append(names)
        self.assertEqual(len(scoped), 1)
        for name, color in (('ar-band-up', 'var(--green)'), ('ar-band-down', 'var(--red)'),
                            ('ar-rsi-up', 'var(--rsi-up)'), ('ar-rsi-down', 'var(--rsi-down)')):
            self.assertIn(f'.card .rules-body .{name}{{color:{color}}}', css)
        rules = assets.rules_body({}, {})
        note = re.search(r'<div\b[^>]*id="nav-earnings-list-note"[^>]*>\s*<p\b[^>]*>(.*?)</p>', rules, re.S)
        self.assertIsNotNone(note)
        self.assertEqual(self.plain(note[1]), '还有 8～15天 → 仅文字，进入统计财报，可折叠。')
        self.assertLess(rules.index('id="nav-earnings-near"'), note.start())
        self.assertLess(note.end(), rules.index('id="rule-quotes"'))

    def test_requested_glossary_sentences_and_fed_rules_removed(self):
        glossary = self.plain(assets.glossary_body({}, {}))
        for removed in ('已读只撤页面追加的该项红灯，不撤生成红灯或其他原因的灯。',
                        '是否进入“无异动”，按剩余报灯与保留条件判断。',
                        '只显示个股财报，ETF／指数／期货除外。',
                        '指数、跟踪ETF、期货不是同一标的。',
                        '财报日期颜色不计交易灯，竖条灯保留。',
                        '首次只展开统计，不等于标的进入“无异动”的判定。', '美联储决议'):
            self.assertNotIn(removed, glossary)
        for retained in ('失败时沿用有效旧日期', 'VIX与标普指数仅在市场风险显示。',
                         '主表描述按指标级别着色', '金融压力NFCI', 'WTI原油'):
            self.assertIn(retained, glossary)

    def test_category_column_section_borders_only(self):
        self.assertNotIn('border-top:3px solid var(--rules-group-border)', assets.RULES_CSS)  # 报灯表只留横向细线，不再有逐组粗上框
        self.assertIn('#rules-lamp-table tr.rule-group-end>th,.card .rules-body #rules-lamp-table tr.rule-group-end>td{border-bottom:1px solid var(--rules-group-border)}', assets.RULES_CSS)
        rows = re.findall(r'<tr\b[^>]*>.*?</tr>', assets.LAMP_RULE_TABLE, re.S)
        sections = [row for row in rows if 'class="cat-col" rowspan=' in row]
        self.assertEqual(len(sections), 4)
        self.assertEqual([self.plain(re.search(r'<th\b[^>]*>(.*?)</th>', row)[1]) for row in sections],
                         ['布林+RSI', '单独RSI', '单独布林', '价格与量能'])
        self.assertNotIn('border-bottom:2px solid var(--rules-group-border)', assets.RULES_CSS)

    def test_lamp_table_horizontal_center_is_scoped_and_keeps_other_layout(self):
        css = assets.RULES_CSS
        for name, background in (('cell-red', 'var(--rules-red-bg)'),
                                 ('cell-yellow', 'var(--rules-yellow-bg)'),
                                 ('cell-gray', 'var(--rules-gray-bg)')):
            self.assertIn('.card .rules-body .rule-table td.' + name
                          + '{background:' + background + ';text-align:center}', css)
        self.assertNotIn('cell-gray-fold', css)
        self.assertIn('#signalRulesBody .nav-gray{color:var(--rules-muted)}', css)
        self.assertIn('tr.gray td{color:var(--dim)}', assets.PAGE_CSS)
        self.assertIn('.stat-badge.gray{color:var(--dim)}', assets.PAGE_CSS)
        blocks = re.findall(r'([^{}]+)\{([^{}]*)\}', css)
        centered = set()
        for selectors, declarations in blocks:
            selector_list = [selector.strip() for selector in selectors.split(',')]
            targets = [selector for selector in selector_list
                       if re.search(r'#rules-lamp-table\s+(?:th|td)$', selector)]
            if targets:
                self.assertEqual(len(targets), len(selector_list), '水平居中不得覆盖其它表')
                self.assertEqual(declarations.strip().rstrip(';'), 'text-align:center;border:0;border-bottom:1px solid var(--rules-cell-border)', '只允许水平居中和报灯表横向细线')
                centered.update(selector.rsplit(' ', 1)[1] for selector in targets)
        self.assertEqual(centered, {'th', 'td'}, '分类、表头、条件及全部灯级单元格均需居中')
        common = re.search(r'\.card \.rules-body \.rule-table th,\.card \.rules-body \.rule-table td\{([^}]*)\}', css)[1]
        for unchanged in ('text-align:left', 'vertical-align:top', 'padding:3px 7px',
                          'border:1px solid var(--rules-cell-border)'):
            self.assertIn(unchanged, common)
        # 说明正文保持 15px、报灯表 14px；行盒 14px×1.2＝16.8px，单元格上下各收 3px。
        self.assertIn('font-size:inherit', common)
        self.assertIn('line-height:16.8px', common)
        self.assertIn('.card .rules-body{padding:6px 12px 8px;color:var(--dim);font-size:15px;', css)
        self.assertIn('#rules-lamp-table{font-size:14px;', css)
        category = re.search(r'\.card \.rules-body \.rule-table th\.cat-col\{([^}]*)\}', css)[1]
        for unchanged in ('vertical-align:middle', 'writing-mode:vertical-rl', 'padding:3px 0', 'width:18px'):
            self.assertIn(unchanged, category)

    @unittest.skip("2026-12-15 新规则表口径：旧档位守门已由规则表一致性测试取代")
    def test_four_authorized_rule_rows_preserve_adjacent_group_cells(self):
        cases = (
            ('布林下轨▼ + RSI 0条', [(' class="cell-yellow"', '黄灯'),
                                     (' class="cell-gray" colspan="2"', '白灯')]),
            ('RSI 3条 ↑超买', [(' class="cell-yellow"', '黄灯'), (' class="cell-gray"', '白灯'),
                               (' class="cell-gray"', '白灯')]),
            # 2026-12-05：重点「上轨 + RSI 2条 ↑超买」白灯改仅文字。
            ('布林上轨▲ + RSI 2条 ↑超买', [(' class="cell-yellow"', '黄灯'),
                                        ('', '仅文字'), ('', '仅文字')]),
            ('布林上轨▲ + RSI 2条 ↓超卖（反）', [(' class="cell-yellow"', '黄灯'),
                                               (' class="cell-gray"', '白灯'), ('', '仅文字')]),
            ('布林上轨▲ + RSI 3条 ↓超卖（反）', [(' class="cell-yellow"', '黄灯'),
                                               (' class="cell-yellow"', '黄灯'),
                                               (' class="cell-gray"', '白灯')]),
        )
        for markup in (assets.LAMP_RULE_TABLE, assets.rules_body({}, {}), assets.rules_template({}, {})):
            table = re.search(r'<table[^>]*id="rules-lamp-table"[^>]*>.*?</table>', markup, re.S)[0]
            for condition, expected in cases:
                with self.subTest(condition=condition, source=markup[:35]):
                    rows = [row for row in re.findall(r'<tr\b[^>]*>.*?</tr>', table, re.S)
                            if '<td' in row and self.plain(re.search(r'<td\b[^>]*>(.*?)</td>', row, re.S)[1]) == condition]
                    self.assertEqual(len(rows), 1)
                    cells = [(attrs, self.plain(body)) for attrs, body in
                             re.findall(r'<td\b([^>]*)>(.*?)</td>', rows[0], re.S)]
                    self.assertEqual(cells, [('', condition)] + expected)
        # 上轨三反向超卖持仓/重点实际黄灯，与既有规则表一致；其他组仍是白灯（不折叠）。
        self.assertIn('<td class="cell-yellow">黄灯</td><td class="cell-yellow">黄灯</td>'
                      '<td class="cell-gray">白灯</td>', assets.LAMP_RULE_TABLE)

    def test_volume_example_table_follows_all_four_settings_and_constant_overrides(self):
        defaults = dict(vol_ratio=1.5, vol_ratio_red=3, vol_ratio_z=2, vol_ratio_red_z=3.6)
        cases = [('默认', {}, {}, [('2.27', '1.42'), ('2.97', '1.65'), ('4.26', '2.02')])]
        for name, value in (('vol_ratio', 2.2), ('vol_ratio_red', 4.4),
                            ('vol_ratio_z', 2.7), ('vol_ratio_red_z', 4.2)):
            cases.append((name, {name: value}, {}, None))
        cases += [('全部设置', dict(vol_ratio=2.2, vol_ratio_red=4.4,
                                   vol_ratio_z=2.1, vol_ratio_red_z=4.2), {}, None),
                  ('常量覆盖', dict(vol_ratio=2.2, vol_ratio_red=4.4),
                   dict(vol_ratio=1.8, vol_ratio_red=3.5, vol_ratio_z=2.5, vol_ratio_red_z=4), None)]
        for label, settings, constants, expected in cases:
            with self.subTest(case=label):
                before = copy.deepcopy((settings, constants))
                values = dict(defaults, **settings)
                values.update(constants)
                glossary = assets.glossary_body(settings, constants)
                self.assertEqual(glossary.count('id="glossary-vol-table"'), 1)
                self.assertNotIn('id="glossary-vol-table"', assets.rules_body(settings, constants))
                table = re.search(r'<table[^>]*id="glossary-vol-table"[^>]*>.*?</table>', glossary, re.S)[0]
                self.assertEqual(re.findall(r'<th scope="col">(.*?)</th>', table), ['波动', '红灯', '黄灯'])
                rows = re.findall(r'<tr><th scope="row">(.*?)</th><td>(.*?)</td><td>(.*?)</td></tr>', table)
                if expected is None:
                    expected = [(f'{math.sqrt(math.exp(values["vol_ratio_red_z"] * s) * values["vol_ratio_red"]):.2f}',
                                 f'{math.sqrt(math.exp(values["vol_ratio_z"] * s) * values["vol_ratio"]):.2f}')
                                for s in (0.15, 0.30, 0.50)]
                self.assertEqual(rows, [(name, '≥约' + red + '倍', '≥约' + yellow + '倍')
                                        for name, (red, yellow) in zip(('低', '中', '高'), expected)])
                volume = self.plain(glossary.split('id="glossary-vol"', 1)[1].split('id="glossary-ma"', 1)[0])
                for term in ('1.4826×MAD', 'T＝exp(m＋k×s)', '新门槛＝√(T×F)',
                             '不是固定三档', '达到红门槛优先报红', '两条自适应参数启用且量比≥1×时',
                             '自适应未命中，不再用固定倍数补灯', '收盘分布无效或自适应关闭用固定门槛'):
                    self.assertIn(term, volume)
                for prefix, key in (('红k＝', 'vol_ratio_red_z'), ('黄k＝', 'vol_ratio_z'),
                                    ('红F＝', 'vol_ratio_red'), ('黄F＝', 'vol_ratio')):
                    self.assertIn(prefix + str(values[key]), volume)
                self.assertNotRegex(volume, r'≥[\d.]+σ|σ 或|两条σ阈值')
                self.assertEqual((settings, constants), before)
        self.assertIn('#glossary-vol-table thead th:nth-child(2){color:var(--lamp-red)}', assets.RULES_CSS)
        self.assertIn('#glossary-vol-table thead th:nth-child(3){color:var(--lamp-yellow)}', assets.RULES_CSS)

    def test_disabled_and_equal_moving_averages_and_adaptive_settings_keep_rules(self):
        for short, long in ((0, 0), (0, 250), (50, 50), (25, 180)):
            with self.subTest(short=short, long=long):
                markup = assets.rules_template({'ma_short': short, 'ma_long': long,
                    'boll_near_band_pct': 0, 'vol_ratio_z': 0, 'vol_ratio_red_z': 0}, {})
                text = self.plain(markup)
                self.assertIn('均线（现价在±1%内）', text)
                self.assertIn('均线偏离', text)
                self.assertNotRegex(text, r'(?:短|长)均线（(?:启用|关闭)）')
                self.assertNotRegex(text, r'当前\d+日|\d+日均线|第一条|第二条|2～250')
                self.assertIn('持平归入上方', text)
                self.assertIn('关闭自适应或波动无效时固定0.5%', text)
                self.assertIn('两条自适应参数启用', text)
                self.assertIn('收盘分布无效或自适应关闭用固定门槛', text)
                self.assertIn('均线（现价在±1%内）', text)
                self.assertNotIn('${', markup)

    def test_unique_tables_and_dual_track_sentence_remain(self):
        glossary = assets.glossary_body({}, {})
        self.assertEqual(glossary.count('class="glossary-entry"'), 15)   # 2026-12-12：均线／均线偏离拆成两节
        self.assertNotIn('可点红灯与已读', glossary)
        for unique in ('均线 · 固定 200 日', '连续失败', '正常缓存＋已记录财报事件',
                       '来源更新日期不早于财报日', '供应商确认', '官方核验', '估算日期',
                       'BAMLH0A0HYM2', 'Cboe官方VIX日线优先', 'History of Market',
                       '金融压力NFCI', '至少隔1小时重试', '不是实时夜盘报价'):
            self.assertIn(unique, glossary)
        self.assertIn('双轨命中时，只选带符号距离较小的一轨；越轨距离为负，相等选上轨。',
                      self.plain(glossary))

    def test_fetch_quote_wording_uses_actual_loader_order_and_explicit_override(self):
        import monitor

        day = '2026-10-20'
        dates = monitor.market_sessions.preceding_sessions(day, 34) + [day]
        fixture = {'dates': dates, 'closes': [100.0] * 35, 'highs': [105.0] * 35,
                   'lows': [95.0] * 35, 'volumes': [1000.0] * 35,
                   'price': 100.0, 'prev_close': 100.0, 'source': 'offline_fixture'}
        labels = {'nasdaq': 'Nasdaq', 'yahoo': 'Yahoo', 'stooq': 'stooq'}
        constants = monitor._rule_constants()

        def fetch(providers, closed, symbol='AAPL-US'):
            calls = []

            def load(name, requested):
                calls.append((name, requested))
                return copy.deepcopy(providers.get(name))

            # 只替换外部行情接口，真实执行规范化、分源循环和日线校验。
            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(socket, 'socket', side_effect=AssertionError('禁止联网')))
                stack.enter_context(patch.object(monitor.requests.sessions.Session, 'request',
                                                 side_effect=AssertionError('禁止 HTTP 请求')))
                stack.enter_context(patch.object(monitor, 'CLOSED_ONLY', closed))
                stack.enter_context(patch.object(monitor, 'TARGET_DATE', day))
                stack.enter_context(patch.object(monitor, 'S', dict(monitor.DEFAULT_SETTINGS, use_realtime=1)))
                stack.enter_context(patch.object(monitor, 'log'))
                stack.enter_context(patch.object(monitor, '_note_source_day'))
                live = stack.enter_context(patch.object(monitor, 'nasdaq_realtime', return_value=None))
                closing = stack.enter_context(patch.object(monitor, 'nasdaq_closing_quote', return_value=None))
                for name in labels:
                    stack.enter_context(patch.object(monitor, name + '_history',
                        side_effect=lambda requested, name=name: load(name, requested)))
                result = monitor.fetch_history(symbol)
                closing.assert_not_called()
                if closed or symbol != 'AAPL-US':
                    live.assert_not_called()
            return result, calls

        for closed, order in ((True, ('nasdaq', 'yahoo', 'stooq')),
                              (False, ('yahoo', 'stooq', 'nasdaq'))):
            key = 'quote_closed_sources' if closed else 'quote_intraday_sources'
            result, calls = fetch({}, closed)
            self.assertIsNone(result)
            self.assertEqual(calls, [(name, 'AAPL') for name in order])
            self.assertEqual(constants[key], ' → '.join(labels[name] for name, _ in calls))
            self.assertEqual(assets._rule_values({}, constants)[key], constants[key])
            for index, source in enumerate(order):
                with self.subTest(closed=closed, source=source):
                    providers = {name: fixture for name in order[index:]}
                    result, calls = fetch(providers, closed)
                    self.assertEqual(calls, [(name, 'AAPL') for name in order[:index + 1]])
                    self.assertEqual((result['source'], result['dates'][-1]), (source, day))
                    self.assertEqual(fixture['source'], 'offline_fixture')
            for symbol, requested in (('.SPX', '^GSPC'), ('^VIX', '^VIX'),
                                      ('ESMAIN', 'ES=F'), ('ES=F', 'ES=F')):
                with self.subTest(closed=closed, symbol=symbol):
                    data = copy.deepcopy(fixture)
                    if requested == 'ES=F':
                        data.update(quote_symbol='ES=F', quote_type='FUTURE', currency='USD',
                                    quote_timezone='America/New_York', quote_name='E-Mini S&P 500 Dec 26')
                    result, calls = fetch({'yahoo': data}, closed, symbol)
                    self.assertEqual(calls, [('yahoo', requested)])
                    self.assertEqual(result['source'], 'yahoo')
                    result, calls = fetch({}, closed, symbol)
                    self.assertIsNone(result)
                    self.assertEqual(calls, [('yahoo', requested)])

        text = self.plain(assets.glossary_body({}, constants))
        self.assertIn('收盘日线：Nasdaq → Yahoo → stooq；盘中日线：Yahoo → stooq → Nasdaq', text)
        self.assertIn('Nasdaq收盘报价可补当日一根，不冒充有效日内高低', text)
        override = dict(constants, quote_closed_sources='stooq → Yahoo → Nasdaq')
        self.assertIn('收盘日线：stooq → Yahoo → Nasdaq', self.plain(assets.glossary_body({}, override)))

    def test_no_drawn_arrows_and_escapes_values(self):
        """2026-11-26 用户要求删掉设置页自绘箭头；术语纯文字，转义与弱链接保护不变。"""
        markup = assets.rules_template({}, {'rsi_periods': '<script>超买</script>"&'})
        self.assertNotIn('<script>', markup)
        self.assertIn('&lt;script&gt;', markup)
        self.assertNotIn('<svg', markup)
        self.assertNotIn('dir-arrow', markup)
        self.assertNotIn('signal-term', markup)
        for attribute in re.findall(r'(?:data-original|aria-label)="([^"]*)"', markup):
            self.assertNotIn('<', attribute)
        for link in re.findall(r'<a\b[^>]*>.*?</a>', markup, re.S):
            self.assertNotIn('<svg', link)
            self.assertNotIn('<span', link)

    def test_filter_arrows_preserve_html_as_text_and_use_existing_classes(self):
        if not shutil.which('node'):
            self.skipTest('Node 未安装，跳过箭头离线执行')
        script = assets.PAGE_INTERACTION_JS
        start = script.index('function appendRsiArrows(')
        end = script.index('function renderSignalFilter(', start)
        code = r'''
const assert=require('assert/strict'),vm=require('vm'),fs=require('fs');
const input=JSON.parse(fs.readFileSync(0,'utf8'));
const node=()=>({children:[],appendChild(n){this.children.push(n);}});
let htmlWrites=0;
const document={createTextNode:text=>({textContent:text}),createElement:tag=>{
  const n=node();n.tag=tag;Object.defineProperty(n,'innerHTML',{set(){htmlWrites++;throw Error('不能解析HTML');}});return n;
}};
const context={document};vm.createContext(context);vm.runInContext(input.js,context);
const parent=node();context.appendRsiArrows(parent,input.text);
assert.equal(parent.children.map(n=>n.textContent).join(''),input.text);
assert.equal(parent.children.filter(n=>n.className==='arrow-rsi-up').length,1);
assert.equal(parent.children.filter(n=>n.className==='arrow-rsi-down').length,1);
assert.equal(parent.children.filter(n=>n.className==='arrow-band-up').length,1);
assert.equal(parent.children.filter(n=>n.className==='arrow-band-down').length,1);
assert.equal(htmlWrites,0);assert(parent.children.some(n=>n.textContent.includes('<img')));
'''
        text = '布林上轨▲ / 下轨▼ · RSI 3条 ↓超卖 / RSI ↑超买 <img onerror=bad()> & <script>bad()</script>'
        result = subprocess.run(['node', '-e', code], input=json.dumps({'js': script[start:end], 'text': text}),
                                text=True, encoding='utf-8', capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_export_contract_and_python311_syntax(self):
        self.assertTrue(assets.PAGE_CSS.endswith(assets.RULES_CSS))
        self.assertTrue(assets.PAGE_INTERACTION_JS.startswith(assets.RULES_INTERACTION_JS))
        self.assertEqual(assets.RULES_INTERACTION_JS, '')
        for removed in ('revealRuleAnchor', 'initRuleAnchors', 'ruleHighlightTimer', 'nav-hit'):
            self.assertNotIn(removed, assets.PAGE_INTERACTION_JS)
        self.assertIn('function revealSignalPanel(', assets.PAGE_INTERACTION_JS)
        # 2026-12-17 用户：共识价「变」展开的昨日／今日／调整幅度同排显示，不再强制拆三排。
        self.assertIn("' · '+(snap.mode==='closed'?'今日':'盘中')", assets.TRACK_JS)
        self.assertNotIn("+before+'\\n'", assets.TRACK_JS)
        # 2026-12-18 用户：「全部」「仅变化」两颗按钮管显示范围，右侧下拉只管分组（默认「全组」）；
        # 持仓不拆长短持，筛选时个股清单与数字胶囊一起按组重算。
        for rule in ('.track-switch{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));width:max-content;gap:6px;margin-left:auto;margin-right:-10.5px;',
                     '@media(max-width:600px){.track-switch{margin-right:-4.5px}}',
                     '#signalCounts li.group-filtered-out{display:none!important}',
                     '#signalCounts .signal-member-belong.belong-pos{color:var(--text)}',
                     'text-overflow:ellipsis;outline:none;'):  # 去掉浏览器自带的焦点描边
            self.assertIn(rule, assets.TRACK_STYLE)
        for js in ("for(const [i,text] of ['全部','仅变化'].entries()){",
                   "const groupSel=make('select','track-group-select');",
                   "const allOpt=make('option','','全组');",
                   "const groupOfOwner=owner=>owner==='long'||owner==='short'?'持仓':owner==='focus'?'重点':'其他';",
                   "for(const label of ['持仓','重点','其他']){",
                   'window.__mmRefreshGroupFilter=applyGroupFilter;'):
            self.assertIn(js, assets.TRACK_JS)
        self.assertNotIn('opt.title=', assets.TRACK_JS)  # 悬停提示是长期禁忌
        # 2026-12-18 用户：变化描述两行补齐布林三角／RSI 箭头并按涨跌色上色。
        for text in ('function compareText(text){',
                     "const arrowClasses={'▲':'arrow-band-up','▼':'arrow-band-down',"
                     "'↑':'arrow-rsi-up','↓':'arrow-rsi-down'};",
                     r"s=s.replace(/(上轨|下轨)(?![\u25b2\u25bc])/g",
                     "node.append(compareText(e[4]))", "node.append(compareText(e[5]))"):
            self.assertIn(text, assets.TRACK_JS)
        # 2026-12-18 用户：抬头三控件右移到「下拉右边距＝上边距」，两档 CSS 固定值，不用运行时测量。
        self.assertNotIn('alignSwitch', assets.TRACK_JS)
        # 2026-12-18 用户：达到态百分比改涨跌色；高/低/撤的数字跟着分组筛选重算。
        self.assertIn('--tgt-neg-on:#ff4dcb;', assets.PAGE_CSS)
        self.assertIn('--tgt-pos-on:var(--tgt-pos);', assets.PAGE_CSS)
        self.assertIn("buttons.push([b,b.textContent,n,panel,kind==='low52']);", assets.TRACK_JS)
        self.assertIn('for(const [b,original,n,p,infoOnly] of buttons)', assets.TRACK_JS)
        # 分组＋仅变化叠加：数字只数点开后真能看见的条目。
        self.assertIn('function visibleMembers(p){', assets.TRACK_JS)
        self.assertIn('const n=panel?visibleMembers(panel):0;', assets.TRACK_JS)
        self.assertIn('const num=key?visibleMembers(p):0;', assets.TRACK_JS)
        # 2026-12-18 用户：分类筛选后没有个股的分组标题一起藏掉。
        self.assertIn("block.hidden=!!key&&members.length>0&&", assets.TRACK_JS)
        self.assertIn('window.__mmStatGroup=()=>groupSel.value;', assets.TRACK_JS)
        # 2026-12-18 用户：统计「今解除」与个股解除描述一并撤掉。
        self.assertIn("if(e[0]==='解除')continue;", assets.TRACK_JS)
        self.assertNotIn("'今解除'", assets.TRACK_JS)
        self.assertNotIn('releaseText(', assets.TRACK_JS)
        # 下拉三角不再用各平台原生外观，统一一枚向下单三角。
        self.assertIn('-webkit-appearance:none;appearance:none;', assets.TRACK_STYLE)
        self.assertIn("add_overlay_filter(\"target_purple\", \"共识价\"",
                      (ROOT / 'monitor_render.py').read_text(encoding='utf-8'))
        js = assets.PAGE_INTERACTION_JS
        # 2026-12-18 用户：两排显示（第一排条件链＋只数，第二排只列有重叠的指标）、
        # 点条件收起灯清单、展开灯清单清掉多选条件。
        for text in ('function signalCandidates(data, kinds) {',
                     'if (chosenTech && technical.indexOf(kind) >= 0) return;',
                     'if (result.pending || !result.members || !result.members.length) return;',
                     'function renderSignalCandidates(box, data, kinds) {',
                     'title.textContent = names[0] + " · " + one;',
                     'closeSignalMemberPanels();\n    renderSignalFilter();',
                     'if (opening) clearSignalFilters();'):
            self.assertIn(text, js)
        # 2026-12-18 用户：候选顺序沿用统计表格（涨跌幅→量比→布林+RSI→…→财报），不按只数重排。
        # 2026-12-18 用户：单独栏目（均线／高低撤／共识价／财报）与多选条件互斥，和灯展开同口径。
        self.assertIn('if (typeof closeSignalExtras === "function") closeSignalExtras(null);', js)
        self.assertIn('if (typeof clearSignalFilters === "function") clearSignalFilters();', js)
        self.assertNotIn('out.sort(', js)
        self.assertIn('顺序跟统计表格一致', js)
        self.assertIn('#signalCounts .signal-filter-candidates{display:flex;', assets.PAGE_CSS)
        self.assertIn('#signalCounts .signal-filter-head>span{min-width:0;flex:1 1 auto;font-size:var(--track-note-size,13px)}',
                      assets.PAGE_CSS)
        self.assertIn('if (window.__mmRefreshGroupFilter) window.__mmRefreshGroupFilter();', js)
        for source in ('page_assets.py', 'tests/mm_test_build.py'):
            ast.parse((ROOT / source).read_text(encoding='utf-8'), feature_version=(3, 11))
        if not shutil.which('node'):
            self.skipTest('Node 未安装，跳过 JS 语法检查')
        code = 'const vm=require("vm"),fs=require("fs");new vm.Script(fs.readFileSync(0,"utf8"));'
        for script in (assets.RULES_INTERACTION_JS, assets.PAGE_INTERACTION_JS, assets.TRACK_JS):
            result = subprocess.run(['node', '-e', code], input=script, text=True,
                                    encoding='utf-8', capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(os.environ.get('MM_RULES_BROWSER_TEST') == '1',
                         '设置 MM_RULES_BROWSER_TEST=1 可运行本机已有 Playwright/Chrome 离线验收')
    def test_browser_rules_navigation_and_compact_styles_without_network(self):
        code = r'''
const assert=require('assert/strict'),fs=require('fs'),vm=require('vm'),{chromium}=require('playwright');
(async()=>{
  const input=JSON.parse(fs.readFileSync(0,'utf8'));
  new vm.Script(input.js);
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try{
    for(const width of [1280,390]){
      const context=await browser.newContext({viewport:{width,height:900},serviceWorkers:'block'});
      let requests=0;await context.route('**/*',route=>{requests++;return route.abort();});
      const page=await context.newPage();
      await page.setContent('<style>'+input.css+'</style>'+input.html,{waitUntil:'domcontentloaded'});
      await page.evaluate(()=>{
        for(const [id,target] of [['rulesTpl','signalRules'],['glossaryTpl','glossaryRules']]){
          const box=document.createElement('details');box.className='card rule-card';box.id=target;
          box.innerHTML=document.getElementById(id).innerHTML;document.body.appendChild(box);
        }
        window.__timers=new Map();let seq=0;
        window.setTimeout=(fn,ms)=>{window.__timers.set(++seq,{fn,ms});return seq;};
        window.clearTimeout=id=>window.__timers.delete(id);
      });
      if(input.js)await page.addScriptTag({content:input.js});
      assert.deepEqual(await page.locator('details[open]').evaluateAll(ds=>ds.map(d=>d.id)),['signalCounts']);
      assert.equal(await page.locator('.runbar a[href="#signalRules"]').count(),0);
      assert.equal(await page.locator('#signalRules a[href^="#"],#glossaryRules a[href^="#"],.rule-cross-nav').count(),0);
      assert.equal(await page.evaluate(()=>window.__timers.size),0);
      assert.equal(await page.evaluate(()=>typeof window.revealRuleAnchor),'undefined');
      // 原生折叠仍有效，移除跳转不能影响查看完整正文。
      await page.locator('#signalRules > summary').click();
      await page.locator('#glossaryRules > summary').click();
      assert(await page.locator('#signalRules').evaluate(d=>d.open));
      assert.equal(await page.locator('#signalRulesBody svg').count(),0);
      assert.equal(await page.locator('#glossaryRulesBody svg').count(),0);
      const appearance=await page.evaluate(()=>{
        document.getElementById('glossaryRules').open=true;
        const p=document.querySelector('#signalRulesBody p.rule-original');
        const g=document.querySelector('#glossaryRulesBody p');
        const table=document.getElementById('glossary-chg-table');
        return {pMargin:getComputedStyle(p).marginTop,gMargin:getComputedStyle(g).marginTop,
          yellow:getComputedStyle(table.rows[0].cells[1]).color,
          red:getComputedStyle(table.rows[0].cells[2]).color,
          horizontal:document.documentElement.scrollWidth>window.innerWidth};
      });
      assert.equal(appearance.pMargin,'1px');assert.equal(appearance.gMargin,'2px');
      assert.equal(appearance.yellow,'rgb(240, 198, 116)');
      assert.equal(appearance.red,'rgb(255, 133, 128)');assert(!appearance.horizontal);
      await page.locator('#signalRules > summary').click();
      await page.locator('#glossaryRules > summary').click();
      assert.deepEqual(await page.locator('details[open]').evaluateAll(ds=>ds.map(d=>d.id)),['signalCounts']);
      assert.equal(requests,0);await context.close();
    }
  }finally{await browser.close();}
  console.log('桌面与手机无规则跳转、原生折叠及正文样式验收通过');
})().catch(e=>{console.error(e);process.exit(1);});
'''
        markup = (assets.rules_template({}, {}) + '<div class="runbar"></div>'
                  '<details id="signalCounts" open><summary>统计</summary></details>'
                  '<details class="card" id="marketRiskRules"><summary>宏观细则</summary></details>')
        rule_body = re.search(r'<div[^>]*id="signalRulesBody"[^>]*>(.*?)</template>', markup, re.S)
        self.assertIsNotNone(rule_body, '规则模板须包含完整正文')
        glossary_body = re.search(r'<div[^>]*id="glossaryRulesBody"[^>]*>(.*?)</template>', markup, re.S)
        self.assertIsNotNone(glossary_body, '名词模板须包含完整正文')
        payload = {'html': markup, 'css': assets.PAGE_CSS,
                   'js': assets.RULES_INTERACTION_JS}
        result = subprocess.run(['node', '-e', code], input=json.dumps(payload), text=True,
                                encoding='utf-8', capture_output=True, check=False, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_removed_navigation_registers_no_listeners_timers_or_dom_changes(self):
        if not shutil.which('node'):
            self.skipTest('Node 未安装，跳过离线执行')
        code = r'''
const assert=require('assert/strict'),vm=require('vm'),fs=require('fs');
const input=JSON.parse(fs.readFileSync(0,'utf8'));
for(const hash of ['', '#nav-up-buy-three', '#glossary-chg-table']){
  let calls=0;
  const forbidden=()=>{calls++;throw Error('删除后的规则脚本不应操作DOM、注册监听或计时器');};
  const context={document:new Proxy({},{get:()=>forbidden}),
    window:{location:{hash},addEventListener:forbidden,setTimeout:forbidden},
    requestAnimationFrame:forbidden};
  vm.createContext(context);vm.runInContext(input.js,context);
  assert.equal(calls,0);assert.equal(typeof context.revealRuleAnchor,'undefined');
  assert.equal(typeof context.initRuleAnchors,'undefined');
}
console.log('无规则跳转处理器、监听或高亮计时器');
'''
        result = subprocess.run(['node', '-e', code], input=json.dumps({'js': assets.RULES_INTERACTION_JS}),
                                text=True, encoding='utf-8', capture_output=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)


class HttpSnapshotSafetyTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ, {"FRED_API_KEY": ""}, clear=True))
        import monitor
        self.monitor = monitor
        self.base = Path(self.stack.enter_context(tempfile.TemporaryDirectory(prefix="mm-http-")))
        self.path = self.base / "http.json"
        self.transport = self.stack.enter_context(patch.object(monitor.requests.Session, "request",
            side_effect=AssertionError("禁止真实 HTTP 外发")))
        self.stack.enter_context(patch.object(monitor.requests.Session, "send",
            side_effect=AssertionError("禁止 PreparedRequest 真实外发")))
        self.stack.enter_context(patch.object(socket, "socket", side_effect=AssertionError("禁止联网")))
        self.logger = self.stack.enter_context(patch.object(monitor, "log"))

    def response(self, text, content_type="application/json", encoding="utf-8"):
        return self.monitor._ReplayResponse(200, text, {"Content-Type": content_type}, encoding)

    def install(self, data):
        self.path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return self.monitor.install_http_snapshot("replay", str(self.path))

    def test_replay_blocks_all_non_get_and_get_misses_without_original_transport(self):
        m = self.monitor
        state = self.install({"GET https://offline.invalid/data": {"status": 200, "text": '{"ok": true}'}})
        self.assertEqual(m.requests.get("https://offline.invalid/data").json(), {"ok": True})
        for method in ("POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "post"):
            with self.subTest(method=method), self.assertRaisesRegex(m.requests.ConnectionError, "禁止非 GET"):
                m.requests.request(method, "https://offline.invalid/canary-not-in-error")
        missed = m.requests.get("https://offline.invalid/missing")
        self.assertEqual(missed.status_code, 599)
        with self.assertRaises(m.requests.HTTPError):
            missed.raise_for_status()
        self.assertEqual((state["miss"], state["blocked"]), (1, 7))
        self.transport.assert_not_called()

    def test_replay_notification_returns_before_reading_credentials_or_posting(self):
        m = self.monitor
        self.install({})
        with patch.object(os.environ, "get", side_effect=AssertionError("不得读取通知凭据")), \
                patch.object(m.requests, "post", side_effect=AssertionError("通知不得发送")) as post:
            self.assertIsNone(m.push_serverchan({}, [{"symbol": "AAA", "level": "red"}]))
        post.assert_not_called()
        self.assertIn("跳过微信推送", self.logger.call_args.args[0])
        self.transport.assert_not_called()

    def test_replay_streams_official_earnings_with_context_close_and_original_media_type(self):
        m = self.monitor
        page = '<html><body>合成财报页面 ' + '内容' * 20000 + '</body></html>'
        self.install({"GET https://offline.invalid/earnings": {
            "status": 200, "text": page, "headers": {"Content-Type": "text/html; charset=utf-8"},
            "encoding": "utf-8"}})
        with m.requests.Session() as session:
            actual = m.earnings_sources._download(session, "https://offline.invalid/earnings", 5,
                                                  m.time.monotonic() + 10)
            self.assertEqual(actual, page)
            with session.get("https://offline.invalid/earnings", stream=True) as response:
                chunks = list(response.iter_content(chunk_size=1024))
                self.assertGreater(len(chunks), 1)
                self.assertEqual(b"".join(chunks), page.encode("utf-8"))
            response.close()
            response.close()
        self.transport.assert_not_called()

    def test_replay_legacy_html_without_headers_is_stream_compatible(self):
        m = self.monitor
        self.install({"GET https://offline.invalid/legacy": {"status": 200, "text": "合成旧页面"}})
        with m.requests.Session() as session:
            self.assertEqual(m.earnings_sources._download(session, "https://offline.invalid/legacy", 5,
                m.time.monotonic() + 10), "合成旧页面")
        self.transport.assert_not_called()

    def test_dump_redacts_canaries_in_keys_json_headers_and_echoes_then_replays(self):
        m = self.monitor
        canaries = ["canary-key-A+/%", "canary-token-B", "canary-auth-C", "canary-response-D"]
        body = {"value": 42, "api_key": canaries[0], "nested": [{"refresh_token": canaries[3]}],
                "echo": " ".join(canaries), "url": "https://offline.invalid/?token=" + canaries[1]}
        self.transport.side_effect = None
        self.transport.return_value = self.response(json.dumps(body))
        self.transport.return_value.headers["Set-Cookie"] = "session=" + canaries[3]
        state = m.install_http_snapshot("dump", str(self.path))
        url = "https://offline.invalid/observations?series_id=SERIES&token=" + canaries[1]
        response = m.requests.get(url, params={"api_key": canaries[0]},
                                  headers={"Authorization": "Bearer " + canaries[2]})
        self.assertEqual(response.json(), body, "脱敏不能改变调用方收到的原始响应")
        m.dump_http_snapshot(state)
        encoded = json.dumps(state["data"]) + self.path.read_text(encoding="utf-8")
        for canary in canaries:
            self.assertNotIn(canary, encoded)
            self.assertNotIn(m.quote(canary, safe=""), encoded)
        self.assertNotIn("Set-Cookie", encoded)
        self.assertIn("SERIES", encoded)
        self.transport.reset_mock()
        self.transport.side_effect = AssertionError("回放禁止原始请求")
        replay = m.install_http_snapshot("replay", str(self.path))
        restored = m.requests.get("https://offline.invalid/observations?series_id=SERIES&token=changed-token",
                                  params={"api_key": "changed-key"})
        self.assertEqual(restored.json()["value"], 42)
        self.assertEqual(restored.json()["api_key"], m._HTTP_REDACTED)
        self.assertEqual(replay["miss"], 0)
        self.transport.assert_not_called()

    def test_dump_plain_text_redacts_secret_assignments_and_keeps_request_params_separate(self):
        m = self.monitor
        self.transport.side_effect = None
        self.transport.return_value = self.response(
            'token=canary-plain api_key="canary-quoted" Authorization: Bearer canary-bearer '
            'echo=canary-plain/canary-bearer ok=1', "text/plain")
        state = m.install_http_snapshot("dump", str(self.path))
        with m.requests.Session() as session:
            session.params = {"api_key": "canary-session"}
            for series in ("FIRST", "SECOND"):
                session.get("https://offline.invalid/data", params={"series_id": series})
        m.dump_http_snapshot(state)
        content = self.path.read_text(encoding="utf-8")
        for canary in ("canary-plain", "canary-quoted", "canary-session", "canary-bearer"):
            self.assertNotIn(canary, content)
        self.assertEqual(len(state["data"]), 2)
        self.assertIn("FIRST", content)
        self.assertIn("SECOND", content)

    def test_legacy_keys_are_sanitized_on_load_and_export_without_leaking_canaries(self):
        m = self.monitor
        canary = "canary-legacy-secret"
        raw = {"GET https://offline.invalid/data?api_key=" + canary + "&series_id=SERIES": {
            "status": 200, "text": json.dumps({"value": 7, "echo": canary})}}
        state = self.install(raw)
        self.assertNotIn(canary, json.dumps(state["data"]))
        actual = m.requests.get("https://offline.invalid/data?series_id=SERIES&api_key=other-key")
        self.assertEqual(actual.json(), {"value": 7, "echo": m._HTTP_REDACTED})
        state["mode"] = "dump"
        m.dump_http_snapshot(state)
        self.assertNotIn(canary, self.path.read_text(encoding="utf-8"))
        self.transport.assert_not_called()

    def test_url_userinfo_and_basic_auth_are_redacted_without_breaking_replay(self):
        m = self.monitor
        canaries = ("canary-user", "canary-pass", "canary-basic-user", "canary-basic-password")
        self.transport.side_effect = None
        self.transport.return_value = self.response(json.dumps({"echo": ":".join(canaries)}))
        state = m.install_http_snapshot("dump", str(self.path))
        m.requests.get("https://canary-user:canary-pass@offline.invalid/data",
                       auth=m.requests.auth.HTTPBasicAuth(canaries[2], canaries[3]))
        m.dump_http_snapshot(state)
        for canary in canaries:
            self.assertNotIn(canary, self.path.read_text(encoding="utf-8"))
        self.transport.reset_mock()
        self.transport.side_effect = AssertionError("回放禁止原始请求")
        m.install_http_snapshot("replay", str(self.path))
        response = m.requests.get("https://other-user:other-pass@offline.invalid/data")
        self.assertEqual(response.status_code, 200)
        self.transport.assert_not_called()

    def test_header_auth_and_cookie_only_secrets_are_removed_from_url_and_echo(self):
        m = self.monitor
        cases = ("header", "basic", "cookie-header", "cookie-kwargs", "cookie-jar", "set-cookie")
        for source in cases:
            with self.subTest(source=source):
                canary = "canary-only-" + source + "+/%"
                self.transport.side_effect = None
                self.transport.return_value = self.response(json.dumps({"echo": canary, "ok": 1}))
                state = m.install_http_snapshot("dump", str(self.path))
                with m.requests.Session() as session:
                    kwargs = {}
                    if source == "header":
                        kwargs["headers"] = {"Authorization": "Bearer " + canary}
                    elif source == "basic":
                        kwargs["auth"] = ("synthetic-user", canary)
                    elif source == "cookie-header":
                        kwargs["headers"] = {"Cookie": "sid=" + canary + "; another=fixture"}
                    elif source == "cookie-kwargs":
                        kwargs["cookies"] = {"sid": canary}
                    elif source == "cookie-jar":
                        session.cookies.set("sid", canary)
                    else:
                        self.transport.return_value.headers["Set-Cookie"] = "sid=" + canary + "; Path=/; HttpOnly"
                    url = "https://offline.invalid/" + m.quote(canary, safe="")
                    session.get(url, params={"ordinary": canary}, **kwargs)
                m.dump_http_snapshot(state)
                encoded = self.path.read_text(encoding="utf-8")
                for form in (canary, m.quote(canary, safe=""), m.quote_plus(canary)):
                    self.assertNotIn(form, encoded)
                self.assertIn('"ok": 1', encoded.replace('\\"', '"'))
                m.restore_http_snapshot(state)

    def test_dump_real_request_send_path_has_no_secondary_unsanitized_record(self):
        m = self.monitor
        canary = "canary-real-send-password"
        with patch.object(m.requests.Session, "send", return_value=self.response(json.dumps({"echo": canary}))) as send:
            # 模拟 request 委托链，prepare_request 和认证头仍由 requests 真实实现。
            self.transport.side_effect = lambda session, method, url, **kw: session.send(
                session.prepare_request(m.requests.Request(method, url, auth=kw.get("auth"))))
            state = m.install_http_snapshot("dump", str(self.path))
            try:
                m.requests.get("https://offline.invalid/" + canary, auth=("synthetic-user", canary))
                m.dump_http_snapshot(state)
                self.assertNotIn(canary, self.path.read_text(encoding="utf-8"))
                self.assertEqual(len(state["data"]), 1)
                send.assert_called_once()
            finally:
                m.restore_http_snapshot(state)

    def test_prepared_send_replays_or_blocks_without_transport_and_restores(self):
        m = self.monitor
        original_request, original_send = m.requests.Session.request, m.requests.Session.send
        state = self.install({"GET https://offline.invalid/data": {"status": 200, "text": "ok"}})
        try:
            with m.requests.Session() as session:
                request = m.requests.Request("GET", "https://offline.invalid/data").prepare()
                response = session.send(request)
                self.assertEqual(response.text, "ok")
                self.assertIs(response.request, request)
                request = m.requests.Request("GET", "https://offline.invalid/miss").prepare()
                self.assertEqual(session.send(request).status_code, 599)
                request = m.requests.Request("POST", "https://offline.invalid/data").prepare()
                with self.assertRaises(m.requests.ConnectionError):
                    session.send(request)
            self.assertEqual((state["miss"], state["blocked"]), (1, 1))
            self.transport.assert_not_called()
            original_send.assert_not_called()
        finally:
            m.restore_http_snapshot(state)
        self.assertIs(m.requests.Session.request, original_request)
        self.assertIs(m.requests.Session.send, original_send)

    def test_main_dumps_and_restores_on_success_and_failure_without_exit_callbacks(self):
        m = self.monitor
        original_request, original_send = m.requests.Session.request, m.requests.Session.send
        for failure in (False, True):
            with self.subTest(failure=failure):
                self.transport.side_effect = None
                self.transport.return_value = self.response('{"ok": 1}')
                def prepare():
                    m.requests.get("https://offline.invalid/data")
                    if failure:
                        raise ValueError("synthetic failure")
                with patch.object(m, "RuntimeState"), patch.object(m, "prepare_run", side_effect=prepare):
                    if failure:
                        with self.assertRaisesRegex(ValueError, "synthetic failure"):
                            m.main(["--dump-http", str(self.path), "--prepare-run"])
                    else:
                        self.assertEqual(m.main(["--dump-http", str(self.path), "--prepare-run"]), 0)
                self.assertIn("GET https://offline.invalid/data", json.loads(self.path.read_text(encoding="utf-8")))
                self.assertIs(m.requests.Session.request, original_request)
                self.assertIs(m.requests.Session.send, original_send)
                with patch.object(m, "RuntimeState"), patch.object(m, "prepare_run"):
                    self.assertEqual(m.main(["--prepare-run"]), 0)
                self.assertIs(m.requests.Session.request, original_request)

    def test_response_preserves_encoding_and_requests_stream_api(self):
        response = self.response("café", "text/plain", "latin-1")
        with response as entered:
            self.assertIs(entered, response)
            self.assertEqual(response.content, b"caf\xe9")
            self.assertEqual(list(response.iter_content(2, decode_unicode=True)), ["ca", "fé"])
            self.assertEqual(response.text, "café")
        response.close()

    def test_dump_sanitizes_legacy_data_even_without_install(self):
        m = self.monitor
        canary = "canary-direct-export"
        m.dump_http_snapshot({"mode": "dump", "path": str(self.path), "data": {
            "GET https://offline.invalid/data?access_token=" + canary: {"status": 200, "text": canary}}})
        self.assertNotIn(canary, self.path.read_text(encoding="utf-8"))

    def test_legacy_params_fallback_does_not_alias_new_format_series(self):
        m = self.monitor
        self.install({"GET https://offline.invalid/legacy": {"status": 200, "text": "old"},
            "GET https://offline.invalid/new": {"status": 200, "text": "new", "headers": {}, "encoding": "utf-8"}})
        self.assertEqual(m.requests.get("https://offline.invalid/legacy", params={"id": "ONE"}).text, "old")
        self.assertEqual(m.requests.get("https://offline.invalid/new", params={"id": "ONE"}).status_code, 599)
        self.transport.assert_not_called()

    def test_invalid_snapshot_fails_closed_without_echoing_document_content(self):
        m = self.monitor
        self.path.write_text('{"canary-invalid-document": invalid}', encoding="utf-8")
        state = m.install_http_snapshot("replay", str(self.path))
        self.assertEqual(state["data"], {})
        self.assertEqual(m.requests.get("https://offline.invalid/data").status_code, 599)
        self.assertNotIn("canary-invalid-document", str(self.logger.call_args_list))
        self.transport.assert_not_called()

    def test_replay_is_installed_before_dispatch_and_conflicting_modes_are_rejected(self):
        m = self.monitor
        self.path.write_text("{}", encoding="utf-8")
        runtime = object()
        with patch.object(m.atexit, "register"), patch.object(m, "ensure_schedule_run",
                side_effect=lambda _runtime: m.requests.post("https://offline.invalid/dispatch")):
            with self.assertRaisesRegex(m.requests.ConnectionError, "禁止非 GET"):
                m._main(["--replay-http", str(self.path), "--ensure-schedule-run"], runtime)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            m._main(["--replay-http", str(self.path), "--dump-http", str(self.path)], runtime)
        self.assertEqual(error.exception.code, 2)
        self.transport.assert_not_called()


class HistoryValidationTests(unittest.TestCase):
    def test_bool_is_not_a_valid_ohlcv_price_or_previous_close(self):
        import monitor as m
        dates = [f"2026-01-{day:02d}" for day in range(1, 31)]
        valid = {"dates": dates, "closes": [1.0] * 30, "highs": [1.0] * 30,
                 "lows": [1.0] * 30, "volumes": [1.0] * 30, "price": 1.0, "prev_close": 1.0}
        original = copy.deepcopy(valid)
        self.assertTrue(m.valid_history(valid))
        for key in ("closes", "highs", "lows", "volumes", "price", "prev_close"):
            for value in (True, False):
                with self.subTest(key=key, value=value):
                    data = copy.deepcopy(valid)
                    if isinstance(data[key], list):
                        data[key][0] = value
                    else:
                        data[key] = value
                    self.assertFalse(m.valid_history(data))
        for key in ("highs", "lows", "volumes"):
            self.assertFalse(m.valid_history(dict(valid, **{key: False})))
        self.assertEqual(valid, original)
        valid["volumes"][0] = 0
        self.assertTrue(m.valid_history(valid), "真实零成交量仍合法")


if __name__ == "__main__":
    unittest.main()
