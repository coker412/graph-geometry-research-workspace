from __future__ import annotations

import argparse
import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
import unittest
from unittest import mock


SOURCE_ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "conjecture_queue", SOURCE_ROOT / "tools" / "conjecture_queue.py"
)
assert SPEC is not None and SPEC.loader is not None
queue = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(queue)


class ConjectureQueueTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.lane_temporary = tempfile.TemporaryDirectory(prefix="queue-test-lanes-")
        root = Path(self.temporary.name)
        queue.ROOT = root
        queue.QUEUE_ROOT = root / "problems" / "important-conjectures"
        queue.ITEMS_ROOT = queue.QUEUE_ROOT / "items"
        queue.RUNNER_CONFIG = queue.QUEUE_ROOT / "runner.toml"
        queue.ITEM_TEMPLATE_ROOT = SOURCE_ROOT / "templates" / "important-conjecture"
        queue.RUNTIME_ROOT = root / "agents" / "important-conjectures"
        # Real lane storage is outside ROOT, which the connected namespace hides.
        queue.LANE_RUNTIME_ROOT = Path(self.lane_temporary.name)
        queue.STOP_FILE = queue.RUNTIME_ROOT / "STOP"
        queue.LOCK_FILE = queue.RUNTIME_ROOT / "runner.lock"
        queue.ITEMS_ROOT.mkdir(parents=True)
        queue.RUNNER_CONFIG.write_text(
            'session_name = "test_queue"\nreasoning_effort = "high"\nruntime_version = 1\n',
            encoding="utf-8",
        )
        (root / "projects").mkdir()
        (root / "AGENTS.md").write_text("test rules\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.temporary.cleanup()
        self.lane_temporary.cleanup()

    def test_focused_doctor_ignores_unrelated_invalid_state(self) -> None:
        for slug in ("healthy", "broken"):
            queue.add_item(argparse.Namespace(slug=slug, title=slug))
        for item in queue.discover_items():
            queue.ensure_project(item)
        (queue.project_dir("broken") / "CURRENT_STATE.md").write_text("broken\n")
        ok = mock.Mock(returncode=0, stdout="ok", stderr="")
        with mock.patch.object(queue, "locate_codex", return_value="/bin/codex"), \
             mock.patch.object(queue.subprocess, "run", return_value=ok), \
             mock.patch.object(queue.shutil, "which", return_value="/bin/tool"), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(queue.doctor("healthy"), 0)
            self.assertEqual(queue.doctor("broken"), 1)
            self.assertEqual(queue.doctor(), 1)

    def test_snapshot_checks_capacity_before_copying(self) -> None:
        project = queue.ROOT / "projects" / "large"
        project.mkdir()
        (project / "data.bin").write_bytes(b"data")
        destination = queue.ROOT / "snapshot"
        destination.mkdir()
        with mock.patch.object(queue.shutil, "disk_usage", return_value=mock.Mock(free=0)):
            with self.assertRaisesRegex(RuntimeError, "insufficient disk space"):
                queue.copy_connected_workspace(project, project / "input", destination)
        self.assertFalse((destination / "workspace").exists())

    def test_mixed_snapshot_uses_disk_runtime_not_default_tmp(self) -> None:
        project = queue.ROOT / "projects" / "mixed"
        project.mkdir()
        seen = []
        original = queue.tempfile.TemporaryDirectory
        def temporary(*args, **kwargs):
            seen.append(kwargs)
            return original(*args, **kwargs)
        with mock.patch.object(queue, "build_prompt", return_value="test"), \
             mock.patch.object(queue, "codex_command", return_value=["/bin/true"]), \
             mock.patch.object(queue.tempfile, "TemporaryDirectory", side_effect=temporary), \
             mock.patch.object(queue, "prepare_lane_codex_home", side_effect=RuntimeError("test-stop-before-auth")):
            with self.assertRaisesRegex(RuntimeError, "test-stop-before-auth"):
                queue.execute_mixed_isolated_attempt({"slug": "mixed"}, {}, project,
                                                    project / "input", project, 1, "test")
        self.assertEqual(len(seen), 3)
        self.assertTrue(all(call["dir"] == queue.LANE_RUNTIME_ROOT for call in seen))

    def _startup_case(self, session_codes, lock_codes):
        ok = mock.Mock(returncode=0)
        def run(command, **kwargs):
            if command[1] == "has-session":
                return mock.Mock(returncode=next(session_codes))
            return ok
        with mock.patch.object(queue, "solution_holds", return_value=[]), \
             mock.patch.object(queue, "active_focus_slugs", return_value=[]), \
             mock.patch.object(queue, "runner_lock_held", side_effect=lock_codes), \
             mock.patch.object(queue, "doctor", return_value=0), \
             mock.patch.object(queue.shutil, "which", return_value="/bin/tmux"), \
             mock.patch.object(queue.subprocess, "run", side_effect=run), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return queue.start_runner(argparse.Namespace(slug=None))

    def test_start_rejects_stale_session(self) -> None:
        self.assertEqual(self._startup_case(iter([0]), [False]), 1)

    def test_start_rejects_child_exiting_before_lock(self) -> None:
        self.assertEqual(self._startup_case(iter([1, 1]), [False]), 1)

    def test_start_confirms_live_session_and_lock(self) -> None:
        self.assertEqual(self._startup_case(iter([1, 0]), [False, True]), 0)

    def test_focused_start_preserves_global_solution_hold(self) -> None:
        with queue.RUNNER_CONFIG.open("a") as f:
            f.write('candidate_hold_scope = "global"\n')
        queue.add_item(argparse.Namespace(slug="held", title="Held"))
        item = queue.discover_items()[0]
        queue.ensure_project(item)
        queue.write_status("held", "solved-awaiting-human-verification")
        with mock.patch.object(queue.subprocess, "run") as run, \
             contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(queue.start_runner(argparse.Namespace(slug=None)), 3)
        run.assert_not_called()

    def test_pending_candidate_allows_independent_item_and_respects_explicit_pause(self):
        for slug in ('main-a','unrelated-b','uses-a'):
            queue.add_item(argparse.Namespace(slug=slug, title=slug))
            path = queue.item_dir(slug) / 'config.toml'
            path.write_text(path.read_text().replace('ready = false','ready = true') +
                            ('\ndepends_on = ["main-a"]\n' if slug == 'uses-a' else ''))
        items = queue.discover_items()
        for item in items:
            queue.ensure_project(item)
        queue.write_status('main-a','solved-awaiting-human-verification')
        frozen = queue.project_dir('main-a')/'notes/proof.md'
        frozen.write_text('Candidate awaiting its original review.')
        config = queue.load_runner_config()
        config['codex_path'] = '/bin/true'
        for slug, code in [('unrelated-b',0),('uses-a',3),('main-a',3)]:
            args = argparse.Namespace(slug=slug,once=True,dry_run=True)
            self.assertEqual(queue.run_loop_body(args,config,None),code)
        with mock.patch.object(queue,'execute_attempt',return_value=0) as execute:
            self.assertEqual(queue.run_loop_body(argparse.Namespace(slug=None,once=True,dry_run=True),config,None),0)
            self.assertEqual(execute.call_args.args[0]['slug'],'unrelated-b')
        with queue.RUNNER_CONFIG.open('a') as handle:
            handle.write('global_pause = true\n')
        with mock.patch.object(queue, 'run_codex_process') as model:
            self.assertEqual(queue.execute_attempt(next(i for i in items if i['slug']=='unrelated-b'),config),3)
            model.assert_not_called()
        self.assertEqual(queue.read_status('main-a'),'solved-awaiting-human-verification')
        self.assertEqual(frozen.read_text(),'Candidate awaiting its original review.')

    def test_add_prepare_snapshot_and_status(self) -> None:
        args = argparse.Namespace(slug="sample-problem", title="Sample Problem")
        self.assertEqual(queue.add_item(args), 0)
        item_path = queue.ITEMS_ROOT / "sample-problem"
        config_path = item_path / "config.toml"
        config_path.write_text(
            config_path.read_text(encoding="utf-8").replace(
                "ready = false", "ready = true"
            ),
            encoding="utf-8",
        )

        items = queue.discover_items()
        self.assertEqual([item["slug"] for item in items], ["sample-problem"])
        self.assertEqual(items[0]["search_contract"], "affirmative-proof")
        self.assertEqual(items[0]["stagnation_rounds_before_blocked"], 0)
        project = queue.ensure_project(items[0])
        first_snapshot = queue.create_input_snapshot(items[0], project)
        self.assertTrue((project / "progress.md").is_file())
        self.assertTrue((project / "verification-ledger.md").is_file())
        current_state = (project / "CURRENT_STATE.md").read_text(encoding="utf-8")
        self.assertIn("- migration-status: `complete`", current_state)
        self.assertEqual(queue.validate_current_state(project), [])
        self.assertIn(
            "方法族登记表", (project / "ideas.md").read_text(encoding="utf-8")
        )
        self.assertIn(
            "信息来源/隔离",
            (project / "verification-ledger.md").read_text(encoding="utf-8"),
        )
        self.assertIn(
            "搜索承诺：`affirmative-proof`",
            (project / "README.md").read_text(encoding="utf-8"),
        )
        self.assertTrue((first_snapshot / "problem.md").is_file())
        self.assertEqual(queue.read_status("sample-problem"), "queued")

        problem_path = item_path / "problem.md"
        problem_path.write_text(
            problem_path.read_text(encoding="utf-8") + "\nNew assumption.\n",
            encoding="utf-8",
        )
        second_snapshot = queue.create_input_snapshot(items[0], project)
        self.assertNotEqual(first_snapshot, second_snapshot)
        self.assertTrue(first_snapshot.is_dir())

        queue.write_status("sample-problem", "needs-human-review")
        self.assertEqual(queue.eligible_items(queue.discover_items()), [])
        self.assertEqual(queue.solution_holds(), [])
        queue.write_status("sample-problem", "solved-awaiting-human-verification")
        self.assertEqual(queue.solution_holds(), ["sample-problem"])

    def test_priority_and_prompt_boundaries(self) -> None:
        for slug, title, priority in (("lower", "Lower", 10), ("higher", "Higher", 200)):
            queue.add_item(argparse.Namespace(slug=slug, title=title))
            config_path = queue.ITEMS_ROOT / slug / "config.toml"
            content = config_path.read_text(encoding="utf-8")
            content = content.replace("ready = false", "ready = true")
            content = content.replace("priority = 100", f"priority = {priority}")
            config_path.write_text(content, encoding="utf-8")

        items = queue.discover_items()
        self.assertEqual([item["slug"] for item in items], ["higher", "lower"])
        project = queue.ensure_project(items[0])
        snapshot = queue.create_input_snapshot(items[0], project)
        prompt = queue.build_prompt(items[0], project, snapshot)
        self.assertIn("不得自动调用 Rethlas", prompt)
        self.assertIn("needs-human-review", prompt)
        self.assertIn("solved-awaiting-human-verification", prompt)
        self.assertIn("只允许修改本研究项目", prompt)
        self.assertIn("信息模式为 `connected`", prompt)
        self.assertIn("方法族登记表", prompt)
        self.assertIn("搜索承诺为 `affirmative-proof`", prompt)
        self.assertIn("不得仅因现有路线耗尽或连续停滞", prompt)
        self.assertIn("一个主路线", prompt)
        self.assertIn("冻结其作为已认证前提的使用", prompt)
        self.assertIn("所有下游结论保留条件和错误传播", prompt)
        self.assertIn("本身都不触发 needs-human-review", prompt)
        self.assertIn("十项验证清单全部通过", prompt)
        self.assertIn("加强自查后保持 pushing", prompt)
        self.assertIn("CURRENT_STATE.md 是下一回合的短入口", prompt)
        self.assertIn("不得默认完整重读 progress.md", prompt)
        self.assertIn("禁止向 README 追加逐回合日志", prompt)
        self.assertIn("当前不开展形式化", prompt)
        self.assertIn("未经研究者明确要求", prompt)
        self.assertIn("conditional/GAP", prompt)
        self.assertNotIn("若有编排能力且额度允许", prompt)
        self.assertNotIn("每一条数学推进都必须立即", prompt)
        self.assertNotIn("每回合只深入一个路线", prompt)
        self.assertNotIn("停止本回合的其他研究动作", prompt)

        offline_prompt = queue.build_prompt(
            items[0], project, snapshot, web_search=False
        )
        self.assertIn("信息模式为 `offline`", offline_prompt)
        self.assertIn("不要读取快照 references/", offline_prompt)
        self.assertIn("不得宣称结果新颖或问题开放", offline_prompt)

        command_config = queue.load_runner_config()
        command_config["codex_path"] = "/bin/true"
        connected_command = queue.codex_command(
            command_config, project, prompt, project / "connected-last.md"
        )
        self.assertIn("--search", connected_command)
        command_config["web_search"] = False
        offline_command = queue.codex_command(
            command_config,
            project,
            offline_prompt,
            project / "offline-last.md",
            sandbox="danger-full-access",
        )
        self.assertNotIn("--search", offline_command)
        self.assertIn("danger-full-access", offline_command)

        counterexample_item = dict(items[0])
        counterexample_item["search_contract"] = "counterexample"
        counterexample_item["stagnation_rounds_before_blocked"] = 3
        counterexample_prompt = queue.build_prompt(
            counterexample_item, project, snapshot
        )
        self.assertIn("搜索承诺为 `counterexample`", counterexample_prompt)
        self.assertIn("至少 3 个没有发现新机制的再发散回合", counterexample_prompt)

        queue.write_status("higher", "needs-human-review")
        runnable = queue.eligible_items(queue.discover_items())
        self.assertEqual([item["slug"] for item in runnable], ["lower"])

    def test_explicit_project_path_adopts_existing_project(self) -> None:
        queue.add_item(argparse.Namespace(slug="existing", title="Existing"))
        existing = queue.ROOT / "projects" / "existing-research"
        existing.mkdir()
        preserved = existing / "README.md"
        preserved.write_text("existing material\n", encoding="utf-8")

        config_path = queue.ITEMS_ROOT / "existing" / "config.toml"
        content = config_path.read_text(encoding="utf-8")
        content = content.replace("ready = false", "ready = true")
        content = content.replace(
            'project_path = ""', 'project_path = "projects/existing-research"'
        )
        config_path.write_text(content, encoding="utf-8")

        item = queue.discover_items()[0]
        self.assertEqual(queue.project_dir("existing"), existing.resolve())
        project = queue.ensure_project(item)
        self.assertEqual(project, existing.resolve())
        self.assertEqual(preserved.read_text(encoding="utf-8"), "existing material\n")
        self.assertTrue((project / "verification-ledger.md").is_file())
        current_state = (project / "CURRENT_STATE.md").read_text(encoding="utf-8")
        self.assertIn("- migration-status: `pending`", current_state)
        marker = project / ".conjecture-queue-project.json"
        self.assertIn('"adopted_existing": true', marker.read_text(encoding="utf-8"))

    def test_current_state_validation_and_non_destructive_initialization(self) -> None:
        queue.add_item(argparse.Namespace(slug="stateful", title="Stateful"))
        config_path = queue.ITEMS_ROOT / "stateful" / "config.toml"
        config_path.write_text(
            config_path.read_text(encoding="utf-8").replace(
                "ready = false", "ready = true"
            ),
            encoding="utf-8",
        )
        item = queue.discover_items()[0]
        project = queue.ensure_project(item)
        state_path = project / "CURRENT_STATE.md"
        original = state_path.read_text(encoding="utf-8")

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(
                queue.initialize_project_states(argparse.Namespace(slug="stateful")), 0
            )
        self.assertIn("EXISTS", output.getvalue())
        self.assertEqual(state_path.read_text(encoding="utf-8"), original)

        state_path.write_text("# Current State\n", encoding="utf-8")
        issues = queue.validate_current_state(project)
        self.assertTrue(any("missing heading" in issue for issue in issues))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(
                queue.audit_project_states(argparse.Namespace(slug="stateful")), 1
            )
        self.assertIn("FAIL stateful", output.getvalue())

    def test_invalid_search_contract_is_rejected(self) -> None:
        queue.add_item(argparse.Namespace(slug="invalid-contract", title="Invalid"))
        config_path = queue.ITEMS_ROOT / "invalid-contract" / "config.toml"
        content = config_path.read_text(encoding="utf-8")
        content = content.replace(
            'search_contract = "affirmative-proof"',
            'search_contract = "wishful-thinking"',
        )
        config_path.write_text(content, encoding="utf-8")

        item = queue.discover_items()[0]
        self.assertIn("未知 search_contract", item["invalid"])
        self.assertEqual(queue.eligible_items([item]), [])

    def test_information_mode_resolution_and_item_override(self) -> None:
        self.assertEqual(
            queue.resolve_information_mode({"web_search": False}), "offline"
        )
        self.assertEqual(
            queue.resolve_information_mode({"web_search": True}), "connected"
        )
        self.assertEqual(
            queue.resolve_information_mode(
                {"information_mode": "mixed-isolated", "web_search": False}
            ),
            "mixed-isolated",
        )
        self.assertEqual(
            queue.effective_information_mode(
                {"information_mode": "offline"},
                {"information_mode": "connected"},
            ),
            "offline",
        )
        with self.assertRaisesRegex(ValueError, "未知 information_mode"):
            queue.resolve_information_mode({"information_mode": "hybrid"})

    def test_invalid_item_information_mode_is_rejected(self) -> None:
        queue.add_item(argparse.Namespace(slug="invalid-mode", title="Invalid Mode"))
        config_path = queue.ITEMS_ROOT / "invalid-mode" / "config.toml"
        content = config_path.read_text(encoding="utf-8").replace(
            'information_mode = ""', 'information_mode = "hybrid"'
        )
        config_path.write_text(content, encoding="utf-8")

        item = queue.discover_items()[0]
        self.assertIn("未知 information_mode", item["invalid"])
        self.assertEqual(queue.eligible_items([item]), [])

    def test_mixed_isolated_dry_run_shows_three_capability_lanes(self) -> None:
        queue.add_item(argparse.Namespace(slug="mixed", title="Mixed"))
        config_path = queue.ITEMS_ROOT / "mixed" / "config.toml"
        content = config_path.read_text(encoding="utf-8")
        content = content.replace("ready = false", "ready = true")
        content = content.replace(
            'information_mode = ""', 'information_mode = "mixed-isolated"'
        )
        config_path.write_text(content, encoding="utf-8")
        item = queue.discover_items()[0]
        config = queue.load_runner_config()
        config["codex_path"] = "/bin/true"

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(queue.execute_attempt(item, config, dry_run=True), 0)
        rendered = output.getvalue()
        self.assertIn("并行离线分支", rendered)
        self.assertIn("并行联网分支", rendered)
        self.assertIn("汇合审计", rendered)
        self.assertIn("三次 Codex 调用", rendered)
        connected_line = next(
            line for line in rendered.splitlines() if "并行联网分支" in line
        )
        offline_line = next(
            line for line in rendered.splitlines() if "并行离线分支" in line
        )
        integration_line = next(
            line for line in rendered.splitlines() if "汇合审计：" in line
        )
        self.assertIn("--search", connected_line)
        self.assertNotIn("--search", offline_line)
        self.assertNotIn("--search", integration_line)
        self.assertIn("danger-full-access", offline_line)
        self.assertIn("danger-full-access", connected_line)
        self.assertIn("workspace-write", integration_line)
        self.assertFalse(queue.project_dir("mixed").exists())
        self.assertFalse(queue.RUNTIME_ROOT.exists())

    def test_connected_lane_uses_a_frozen_project_copy(self) -> None:
        queue.add_item(argparse.Namespace(slug="frozen", title="Frozen"))
        config_path = queue.ITEMS_ROOT / "frozen" / "config.toml"
        config_path.write_text(
            config_path.read_text(encoding="utf-8").replace(
                "ready = false", "ready = true"
            ),
            encoding="utf-8",
        )
        item = queue.discover_items()[0]
        project = queue.ensure_project(item)
        snapshot = queue.create_input_snapshot(item, project)
        (project / "progress.md").write_text("before checkpoint\n", encoding="utf-8")
        (project / "notes" / "absolute-path.md").write_text(
            f"see {project / 'progress.md'}\n", encoding="utf-8"
        )
        (project / "notes" / "outside-link").symlink_to(queue.ROOT / "AGENTS.md")

        with tempfile.TemporaryDirectory() as raw:
            lane_root, lane_project = queue.copy_connected_workspace(
                project, snapshot, Path(raw)
            )
            (project / "progress.md").write_text(
                "offline branch changed\n", encoding="utf-8"
            )
            self.assertEqual(
                (lane_project / "progress.md").read_text(encoding="utf-8"),
                "before checkpoint\n",
            )
            rewritten = (lane_project / "notes" / "absolute-path.md").read_text(
                encoding="utf-8"
            )
            self.assertNotIn(str(project), rewritten)
            self.assertIn(str(lane_project), rewritten)
            self.assertFalse((lane_project / "notes" / "outside-link").exists())
            lane_snapshot = lane_project / snapshot.relative_to(project)
            prompt = queue.build_connected_lane_prompt(
                item, lane_root, lane_project, lane_snapshot
            )
            self.assertIn("联网核查分支", prompt)
            self.assertIn("汇合点之前看不到你的结果", prompt)
            self.assertIn("web-source", prompt)
            with mock.patch.object(queue.shutil, "which", return_value="/usr/bin/bwrap"):
                wrapped = queue.bubblewrap_command(
                    ["/bin/true"],
                    lane_project,
                    writable_dirs=[lane_project],
                    hidden_dirs=[queue.ROOT],
                    writable_bindings=[
                        (lane_project, lane_root)
                    ],
                )
            self.assertIn("--ro-bind", wrapped)
            self.assertIn("--dev", wrapped)
            self.assertIn("--tmpfs", wrapped)
            binding_index = wrapped.index(str(lane_root.resolve()))
            self.assertEqual(wrapped[binding_index - 2], "--bind")
            self.assertEqual(wrapped[binding_index - 1], str(lane_project.resolve()))
            self.assertEqual(wrapped[-1], "/bin/true")

    def test_lane_codex_home_excludes_prior_state(self) -> None:
        source = queue.ROOT / "source-codex-home"
        source.mkdir()
        (source / "auth.json").write_text("login\n", encoding="utf-8")
        (source / "installation_id").write_text("install\n", encoding="utf-8")
        (source / "state_5.sqlite").write_text("prior state\n", encoding="utf-8")
        destination = queue.ROOT / "lane-codex-home"
        with mock.patch.dict(queue.os.environ, {"CODEX_HOME": str(source)}):
            prepared = queue.prepare_lane_codex_home(destination)
        self.assertEqual(prepared, destination.resolve())
        self.assertTrue((destination / "auth.json").is_file())
        self.assertTrue((destination / "installation_id").is_file())
        self.assertFalse((destination / "state_5.sqlite").exists())

    def test_connected_sources_survive_temporary_lane_cleanup(self) -> None:
        project = queue.ROOT / "project"
        with tempfile.TemporaryDirectory() as lane:
            root = Path(lane)
            report = root / "CONNECTED_RESULT.md"
            report.write_text("See CONNECTED_SOURCES/paper.txt")
            sources = root / "CONNECTED_SOURCES"
            sources.mkdir()
            (sources / "paper.txt").write_bytes(b"original theorem")
            checkpoint = queue.persist_connected_checkpoint(
                project, 1, report, {}, connected_sources=sources
            )
        metadata = queue.json.loads((checkpoint / "CHECKPOINT.json").read_text())
        entry = metadata["connected_source_files"][0]
        self.assertEqual((checkpoint / entry["path"]).read_bytes(), b"original theorem")
        self.assertEqual(entry["sha256"], queue.hashlib.sha256(b"original theorem").hexdigest())
        self.assertEqual(entry["bytes"], 16)

    def test_connected_sources_reject_symlinks(self) -> None:
        sources = queue.ROOT / "CONNECTED_SOURCES"
        sources.mkdir()
        report = queue.ROOT / "CONNECTED_RESULT.md"
        report.write_text("report")
        (sources / "outside").symlink_to(report)
        with self.assertRaises(ValueError):
            queue.persist_connected_checkpoint(
                queue.ROOT / "project", 1, report, {}, connected_sources=sources
            )

    @unittest.skipUnless(queue.shutil.which("bwrap"), "bubblewrap is required")
    def test_mixed_isolated_attempt_runs_two_lanes_then_integration(self) -> None:
        queue.add_item(argparse.Namespace(slug="mixed-run", title="Mixed Run"))
        config_path = queue.ITEMS_ROOT / "mixed-run" / "config.toml"
        content = config_path.read_text(encoding="utf-8")
        content = content.replace("ready = false", "ready = true")
        content = content.replace(
            'information_mode = ""', 'information_mode = "mixed-isolated"'
        )
        config_path.write_text(content, encoding="utf-8")
        item = queue.discover_items()[0]

        with tempfile.TemporaryDirectory() as binary_dir:
            fake_codex = Path(binary_dir) / "fake-codex"
            fake_codex.write_text(
                """#!/usr/bin/env python3
from pathlib import Path
import sys

arguments = sys.argv[1:]
prompt = arguments[-1]
if 'mixed-isolated 兼容回合的汇合审计' in prompt:
    assert ' seal-plan ' not in prompt
    assert '不要手动 seal-result' in prompt
    assert '不新增独立评审调用' in prompt
output = Path(arguments[arguments.index('--output-last-message') + 1])
output.parent.mkdir(parents=True, exist_ok=True)
output.write_text('fake final message\\n', encoding='utf-8')
if '--search' in arguments:
    Path('CONNECTED_SOURCES').mkdir()
    Path('CONNECTED_SOURCES/paper.txt').write_text('primary source')
    Path('CONNECTED_RESULT.md').write_text(
        '# Connected result\\n\\nweb-source test result\\n', encoding='utf-8'
    )
""",
                encoding="utf-8",
            )
            fake_codex.chmod(0o755)
            config = queue.load_runner_config()
            config["codex_path"] = str(fake_codex)
            config["attempt_timeout_minutes"] = 1
            with mock.patch.object(queue.research_progress, 'finalize_result',
                                   return_value={'sealed': True}) as close:
                self.assertEqual(queue.execute_attempt(item, config), 0)
                close.assert_called_once()

        project = queue.project_dir("mixed-run")
        checkpoint = (
            project / "notes" / "mixed-isolated" / "attempt-0001"
        )
        self.assertIn(
            "web-source test result",
            (checkpoint / "connected" / "RESULT.md").read_text(encoding="utf-8"),
        )
        metadata = queue.json.loads(
            (checkpoint / "CHECKPOINT.json").read_text(encoding="utf-8")
        )
        self.assertEqual(metadata["mode"], "mixed-isolated")
        self.assertEqual(
            (checkpoint / 'connected/CONNECTED_SOURCES/paper.txt').read_text(),
            'primary source',
        )
        self.assertEqual(len(metadata['connected_source_files']), 1)
        self.assertEqual(metadata["offline"]["return_code"], 0)
        self.assertEqual(metadata["connected"]["return_code"], 0)
        self.assertEqual(metadata["integration"]["return_code"], 0)
        runtime = queue.read_runtime_state("mixed-run")
        self.assertEqual(runtime["last_information_mode"], "mixed-isolated")
        self.assertEqual(
            set(runtime["last_lane_event_logs"]),
            {"offline", "connected", "integration"},
        )

    def test_failed_mixed_audit_cannot_freeze_as_solved(self) -> None:
        queue.add_item(argparse.Namespace(slug="mixed-failure", title="Mixed Failure"))
        config_path = queue.ITEMS_ROOT / "mixed-failure" / "config.toml"
        content = config_path.read_text(encoding="utf-8")
        content = content.replace("ready = false", "ready = true")
        content = content.replace(
            'information_mode = ""', 'information_mode = "mixed-isolated"'
        )
        config_path.write_text(content, encoding="utf-8")
        item = queue.discover_items()[0]
        config = queue.load_runner_config()

        def failed_mixed(*args: object, **kwargs: object) -> dict:
            logs = Path(args[4])
            event_log = logs / "failed.jsonl"
            event_log.parent.mkdir(parents=True, exist_ok=True)
            event_log.write_text("failure\n", encoding="utf-8")
            queue.write_status("mixed-failure", "solved-awaiting-human-verification")
            return {
                "return_code": 1,
                "timed_out": False,
                "event_log": event_log,
                "last_message": None,
                "lane_event_logs": {"offline": event_log},
            }

        with mock.patch.object(
            queue, "execute_mixed_isolated_attempt", side_effect=failed_mixed
        ):
            self.assertEqual(queue.execute_attempt(item, config), 1)
        self.assertEqual(queue.read_status("mixed-failure"), "needs-human-review")
        runtime = queue.read_runtime_state("mixed-failure")
        self.assertTrue(runtime["mixed_audit_incomplete"])

    def test_invalid_current_state_pauses_successful_attempt(self) -> None:
        queue.add_item(argparse.Namespace(slug="bad-state", title="Bad State"))
        config_path = queue.ITEMS_ROOT / "bad-state" / "config.toml"
        config_path.write_text(
            config_path.read_text(encoding="utf-8").replace(
                "ready = false", "ready = true"
            ),
            encoding="utf-8",
        )
        item = queue.discover_items()[0]
        config = queue.load_runner_config()
        config["codex_path"] = "/bin/true"

        def corrupt_state(*args: object, **kwargs: object) -> dict:
            project = Path(args[1])
            event_log = Path(args[2])
            event_log.parent.mkdir(parents=True, exist_ok=True)
            event_log.write_text("ok\n", encoding="utf-8")
            (project / "CURRENT_STATE.md").write_text(
                "# Current State\n", encoding="utf-8"
            )
            return {"return_code": 0, "timed_out": False}

        with mock.patch.object(queue, "run_codex_process", side_effect=corrupt_state):
            self.assertEqual(queue.execute_attempt(item, config), 0)
        self.assertEqual(queue.read_status("bad-state"), "needs-human-review")
        runtime = queue.read_runtime_state("bad-state")
        self.assertTrue(runtime["current_state_validation_errors"])

    def test_equivalent_headings_do_not_pause_completed_research(self) -> None:
        queue.add_item(argparse.Namespace(slug="alias-state", title="Alias State"))
        item = queue.discover_items()[0]
        config = queue.load_runner_config()
        config["codex_path"] = "/bin/true"

        def completed_research(*args: object, **kwargs: object) -> dict:
            project, event_log = Path(args[1]), Path(args[2])
            event_log.parent.mkdir(parents=True, exist_ok=True)
            event_log.write_text("ok\n", encoding="utf-8")
            path = project / "CURRENT_STATE.md"
            content = path.read_text(encoding="utf-8")
            for canonical, alias in (
                ("## 问题与范围", "## Problem and source boundary"),
                ("## 当前数学状态", "## Mathematical status retained from offline work"),
                ("## 证据指针", "## Precise evidence pointers"),
            ):
                content = content.replace(canonical, alias)
            path.write_text(content, encoding="utf-8")
            queue.write_status("alias-state", "pushing")
            return {"return_code": 0, "timed_out": False}

        with mock.patch.object(queue, "run_codex_process", side_effect=completed_research):
            self.assertEqual(queue.execute_attempt(item, config), 0)
        self.assertEqual(queue.read_status("alias-state"), "pushing")
        self.assertNotIn("current_state_validation_errors", queue.read_runtime_state("alias-state"))
        # The progress hook captures the baseline before the model edits it.
        runtime = queue.read_runtime_state("alias-state")
        assessment = runtime["progress_assessment"]
        self.assertEqual(assessment["status"], "unknown")
        self.assertEqual(assessment["decision"]["action"], "assess")
        packet = queue.project_dir("alias-state") / assessment["round"]
        self.assertIn("## 证据指针", (packet / "BEFORE.md").read_text())
        self.assertTrue((packet / "FINISH.json").is_file())

    def test_foreground_restart_clears_old_stop_request(self) -> None:
        queue.RUNTIME_ROOT.mkdir(parents=True)
        queue.STOP_FILE.write_text("old stop request\n", encoding="utf-8")
        args = argparse.Namespace(slug=None, once=True, dry_run=False)
        self.assertEqual(queue.run_loop(args), 0)
        self.assertFalse(queue.STOP_FILE.exists())
        self.assertFalse(queue.runner_lock_held())

    def test_focused_runner_has_independent_runtime_controls(self) -> None:
        queue.add_item(argparse.Namespace(slug="focused", title="Focused"))
        stop_file = queue.focus_stop_file("focused")
        lock_file = queue.focus_lock_file("focused")
        self.assertNotEqual(stop_file, queue.STOP_FILE)
        self.assertNotEqual(lock_file, queue.LOCK_FILE)
        self.assertEqual(
            queue.focus_session_name(queue.load_runner_config(), "focused"),
            "test_queue__focused",
        )

        queue.RUNTIME_ROOT.mkdir(parents=True)
        stop_file.write_text("old focused stop request\n", encoding="utf-8")
        args = argparse.Namespace(slug="focused", once=True, dry_run=False)
        self.assertEqual(queue.run_loop(args), 0)
        self.assertFalse(stop_file.exists())
        self.assertFalse(queue.runner_lock_held("focused"))

    def test_stop_can_target_one_focused_runner(self) -> None:
        args = argparse.Namespace(slug="one-problem", all=False)
        self.assertEqual(queue.stop_runner(args), 0)
        self.assertTrue(queue.focus_stop_file("one-problem").is_file())
        self.assertFalse(queue.STOP_FILE.exists())

    def test_dry_run_does_not_create_project_or_runtime_files(self) -> None:
        queue.add_item(argparse.Namespace(slug="dry-only", title="Dry Only"))
        config_path = queue.ITEMS_ROOT / "dry-only" / "config.toml"
        config_path.write_text(
            config_path.read_text(encoding="utf-8").replace(
                "ready = false", "ready = true"
            ),
            encoding="utf-8",
        )
        config = queue.load_runner_config()
        config["codex_path"] = "/bin/true"
        item = queue.eligible_items(queue.discover_items())[0]
        self.assertEqual(queue.execute_attempt(item, config, dry_run=True), 0)
        self.assertFalse(queue.project_dir("dry-only").exists())
        self.assertFalse(queue.RUNTIME_ROOT.exists())

    def test_dry_run_does_not_consume_a_real_stop_request(self) -> None:
        queue.RUNTIME_ROOT.mkdir(parents=True)
        queue.STOP_FILE.write_text("keep this request\n", encoding="utf-8")
        args = argparse.Namespace(slug=None, once=False, dry_run=True)
        self.assertEqual(queue.run_loop(args), 0)
        self.assertTrue(queue.STOP_FILE.is_file())


if __name__ == "__main__":
    unittest.main()
