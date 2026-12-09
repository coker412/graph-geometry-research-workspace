#!/usr/bin/env python3
"""Long-running, file-backed scheduler for important conjectures."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime as dt
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib


# Load the same section schema used by the standalone state audit, including
# when this script is imported by tests or launched outside the workspace.
_STATE_SPEC = importlib.util.spec_from_file_location(
    "queue_state_schema", Path(__file__).with_name("project_state.py")
)
assert _STATE_SPEC is not None and _STATE_SPEC.loader is not None
state_schema = importlib.util.module_from_spec(_STATE_SPEC)
_STATE_SPEC.loader.exec_module(state_schema)
_PROGRESS_SPEC = importlib.util.spec_from_file_location(
    "queue_research_progress", Path(__file__).with_name("research_progress.py")
)
assert _PROGRESS_SPEC is not None and _PROGRESS_SPEC.loader is not None
research_progress = importlib.util.module_from_spec(_PROGRESS_SPEC)
_PROGRESS_SPEC.loader.exec_module(research_progress)

_RUNTIME_SPEC = importlib.util.spec_from_file_location(
    "queue_research_runtime", Path(__file__).with_name("research_runtime.py")
)
assert _RUNTIME_SPEC is not None and _RUNTIME_SPEC.loader is not None
runtime = importlib.util.module_from_spec(_RUNTIME_SPEC)
_RUNTIME_SPEC.loader.exec_module(runtime)

ROOT = Path(__file__).resolve().parents[1]
QUEUE_ROOT = ROOT / "problems" / "important-conjectures"
ITEMS_ROOT = QUEUE_ROOT / "items"
RUNNER_CONFIG = QUEUE_ROOT / "runner.toml"
ITEM_TEMPLATE_ROOT = ROOT / "templates" / "important-conjecture"
RUNTIME_ROOT = ROOT / "agents" / "important-conjectures"
LANE_RUNTIME_ROOT = Path.home() / ".cache" / "graph-geometry-codex-lanes"
STOP_FILE = RUNTIME_ROOT / "STOP"
LOCK_FILE = RUNTIME_ROOT / "runner.lock"
CURRENT_STATE_NAME = "CURRENT_STATE.md"
CURRENT_STATE_MAX_LINES = 300
CURRENT_STATE_MAX_BYTES = 32 * 1024
CURRENT_STATE_REQUIRED_HEADINGS = state_schema.REQUIRED_HEADINGS

RUNNABLE_STATUSES = {"queued", "pushing"}
KNOWN_STATUSES = RUNNABLE_STATUSES | {
    "paused",
    "needs-human-review",
    "solved-awaiting-human-verification",
    "needs-human-input",
    "needs-escalation-approval",
    "blocked",
    "attempt-limit",
    "runtime-error",
    "completed",
}
HUMAN_SETTABLE_STATUSES = {
    "queued",
    "pushing",
    "paused",
    "blocked",
    "completed",
}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
SEARCH_CONTRACTS = {"affirmative-proof", "counterexample", "either"}
INFORMATION_MODES = {"offline", "connected", "mixed-isolated"}
PROJECT_BUSY_EXIT = 75


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def load_toml(path: Path) -> dict:
    with path.open("rb") as handle:
        return tomllib.load(handle)


def load_runner_config() -> dict:
    if not RUNNER_CONFIG.is_file():
        raise RuntimeError(f"找不到调度配置：{RUNNER_CONFIG}")
    config = load_toml(RUNNER_CONFIG)
    defaults = {
        "session_name": "important_conjectures",
        "runtime_version": 2,
        "phase": "research",
        "attempt_timeout_minutes": 90,
        "max_wall_hours": 24,
        "idle_seconds": 60,
        "max_idle_cycles": 0,
        "information_mode": "",
        "web_search": True,
        "max_consecutive_runtime_failures": 3,
    }
    defaults.update(config)
    if type(defaults.get('global_pause', False)) is not bool or defaults.get(
            'candidate_hold_scope', 'project') not in {'project', 'global'}:
        raise ValueError('invalid global_pause or candidate_hold_scope')
    if defaults["runtime_version"] not in (1, 2):
        raise ValueError("runtime_version must be 1 or 2")
    runtime.phase_config(defaults, {})
    resolve_information_mode(defaults)
    return defaults


def resolve_information_mode(config: dict) -> str:
    """Resolve the explicit mode, falling back to the legacy web_search flag."""
    explicit = str(config.get("information_mode", "")).strip()
    if explicit:
        if explicit not in INFORMATION_MODES:
            allowed = ", ".join(sorted(INFORMATION_MODES))
            raise ValueError(f"未知 information_mode：{explicit}；可选值：{allowed}")
        return explicit
    return "connected" if bool(config.get("web_search", True)) else "offline"


def effective_information_mode(item: dict, config: dict) -> str:
    item_mode = str(item.get("information_mode", "")).strip()
    if item_mode:
        if item_mode not in INFORMATION_MODES:
            allowed = ", ".join(sorted(INFORMATION_MODES))
            raise ValueError(f"未知 information_mode：{item_mode}；可选值：{allowed}")
        return item_mode
    return resolve_information_mode(config)


def item_dir(slug: str) -> Path:
    return ITEMS_ROOT / slug


def project_dir(slug: str) -> Path:
    config_path = item_dir(slug) / "config.toml"
    if config_path.is_file():
        configured = str(load_toml(config_path).get("project_path", "")).strip()
        if configured:
            relative = Path(configured)
            if relative.is_absolute():
                raise ValueError("project_path 必须是工作区内的相对路径。")
            candidate = (ROOT / relative).resolve()
            projects_root = (ROOT / "projects").resolve()
            try:
                candidate.relative_to(projects_root)
            except ValueError as exc:
                raise ValueError("project_path 必须位于 projects/ 目录内。") from exc
            return candidate
    return ROOT / "projects" / f"conjecture-{slug}"


def validate_slug(slug: str) -> None:
    if not SLUG_RE.fullmatch(slug):
        raise ValueError("题目标识只能使用小写字母、数字、点、下划线和连字符。")


def discover_items() -> list[dict]:
    found: list[dict] = []
    if not ITEMS_ROOT.is_dir():
        return found
    for directory in ITEMS_ROOT.iterdir():
        if not directory.is_dir() or directory.name.startswith("."):
            continue
        config_path = directory / "config.toml"
        problem_path = directory / "problem.md"
        if not config_path.is_file() or not problem_path.is_file():
            continue
        try:
            config = load_toml(config_path)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            found.append({"slug": directory.name, "invalid": str(exc), "dir": directory})
            continue
        if "phase" in config and config["phase"] not in runtime.PHASES:
            found.append({"slug": directory.name, "invalid": "unknown phase", "dir": directory})
            continue
        search_contract = str(config.get("search_contract", "either")).strip()
        if search_contract not in SEARCH_CONTRACTS:
            found.append(
                {
                    "slug": directory.name,
                    "invalid": f"未知 search_contract：{search_contract}",
                    "dir": directory,
                }
            )
            continue
        information_mode = str(config.get("information_mode", "")).strip()
        if information_mode and information_mode not in INFORMATION_MODES:
            found.append(
                {
                    "slug": directory.name,
                    "invalid": f"未知 information_mode：{information_mode}",
                    "dir": directory,
                }
            )
            continue
        try:
            stagnation_rounds = int(
                config.get("stagnation_rounds_before_blocked", 3)
            )
        except (TypeError, ValueError):
            stagnation_rounds = 0
        if stagnation_rounds < 0:
            found.append(
                {
                    "slug": directory.name,
                    "invalid": "stagnation_rounds_before_blocked 必须是非负整数",
                    "dir": directory,
                }
            )
            continue
        found.append(
            {
                "slug": directory.name,
                "dir": directory,
                "config": config,
                "title": str(config.get("title", directory.name)),
                "ready": bool(config.get("ready", False)),
                "enabled": bool(config.get("enabled", True)),
                "priority": int(config.get("priority", 100)),
                "max_attempts": int(config.get("max_attempts", 0)),
                "project_path": str(config.get("project_path", "")).strip(),
                "search_contract": search_contract,
                "information_mode": information_mode,
                "stagnation_rounds_before_blocked": stagnation_rounds,
            }
        )
    return sorted(found, key=lambda item: (-item.get("priority", -10**9), item["slug"]))


def status_path(slug: str) -> Path:
    return project_dir(slug) / ".conjecture-status"


def runtime_state_path(slug: str) -> Path:
    return project_dir(slug) / ".queue-runtime.json"


def read_status(slug: str) -> str:
    path = status_path(slug)
    if not path.exists():
        return "queued"
    status = path.read_text(encoding="utf-8").strip()
    if not status:
        raise ValueError(f"empty queue status; preserve and reconcile: {path}")
    return status


def write_status(slug: str, status: str) -> None:
    if status not in KNOWN_STATUSES:
        raise ValueError(f"未知状态：{status}")
    runtime.atomic(status_path(slug), (status + "\n").encode("utf-8"))
    # CURRENT_STATE is a readable projection; the machine status remains
    # authoritative. Refresh only this field, never mathematical conclusions.
    index = project_dir(slug) / 'CURRENT_STATE.md'
    if index.is_file():
        old = index.read_text(encoding='utf-8')
        new = re.sub(r'^- queue-status:.*$', f'- queue-status: `{status}`', old, flags=re.M)
        if new != old:
            runtime.atomic(index, new.encode('utf-8'))


def read_runtime_state(slug: str) -> dict:
    path = runtime_state_path(slug)
    if not path.exists():
        return {"attempts": 0, "consecutive_runtime_failures": 0}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"unreadable runtime state; preserve and reconcile: {path}") from exc
    if not isinstance(state, dict):
        raise ValueError(f"invalid runtime state object: {path}")
    for key in ("attempts", "consecutive_runtime_failures"):
        value = state.get(key, 0 if key == "consecutive_runtime_failures" else None)
        if type(value) is not int or value < 0:
            raise ValueError(f"invalid runtime state counter {key}: {path}")
    if "active_execution" in state:
        active = state["active_execution"]
        if (not isinstance(active, dict) or type(active.get("attempt")) is not int
                or active["attempt"] != state["attempts"]):
            raise ValueError(f"invalid runtime state active_execution: {path}")
    return state


def write_runtime_state(slug: str, state: dict) -> None:
    runtime.write_json(runtime_state_path(slug), state)


def unfinished_execution(slug: str, state: dict, *, update_status: bool) -> bool:
    if "active_execution" not in state:
        return False
    # Preserve stronger main-result holds and deliberate paused/completed states.
    if update_status and read_status(slug) in RUNNABLE_STATUSES | {"attempt-limit", "runtime-error"}:
        write_status(slug, "needs-human-review")
    print(f"Unfinished execution for {slug}: {state['active_execution']}. "
          "Reconcile its artifacts and runtime bookkeeping before resuming; no model called.",
          file=sys.stderr)
    return True


def current_state_template(item: dict, *, migration_status: str) -> str:
    legacy = migration_status == "pending"
    evidence_ceiling = "unmigrated-see-verification-ledger" if legacy else "conjecture"
    status_summary = (
        "历史状态尚未迁移；此文件不改变任何证据等级。"
        if legacy
        else "主命题仍为猜想。"
    )
    return f"""# 当前研究状态

这是下一回合的短入口，不替代引用的原始证据。最多 {CURRENT_STATE_MAX_LINES} 行；
目标 6 KiB，超过 8 KiB 提醒，V2 新写限 12 KiB（历史兼容 32 KiB）。

## 控制信息

- schema-version: 1
- updated-at: {now_iso()}
- migration-status: `{migration_status}`
- queue-status: `{read_status(item['slug'])}`
- search-contract: `{item.get('search_contract', 'either')}`
- evidence-ceiling: `{evidence_ceiling}`

## 问题与范围

- 正式输入：`CURRENT_INPUT.md` 及其不可变快照。
- 定义与归一化：尚未审计。
- 排除范围：尚未记录。

## 当前数学状态

- 可用结果：{'见既有 verification-ledger.md 的原始证据' if legacy else '尚未记录'}。
- 当前结论：{status_summary}
- 待研究者决定事项：无。

## 当前证明缺口

- 当前缺口：审计问题陈述与定义。
- 活动路线：尚未选择。
- 受阻路线：尚未记录。

## 下一有界回合

- 目标：审计定义，按 explore 协议比较可信的方法族并实际检验主路线。
- 验收：保存精确缺口、中间推导、反例测试、可复现实验或核对后的文献差异。

## 证据指针

- 证据台账 ID：无。
- 证明依赖节点：`P0`。
- 直接证据文件：无。

## 历史访问

- 仅按本轮所需的具名缺口、节点、路线或证据指针读取历史台账。
- 历史原始证据控制数学结论；本摘要不得暗中加强、削弱或替代它。
"""


def initialize_current_state(item: dict, project: Path, *, force_pending: bool) -> bool:
    path = project / CURRENT_STATE_NAME
    if path.exists():
        return False
    path.write_text(
        current_state_template(
            item, migration_status="pending" if force_pending else "complete"
        ),
        encoding="utf-8",
    )
    return True


def validate_current_state(project: Path) -> list[str]:
    path = project / CURRENT_STATE_NAME
    if not path.is_file():
        return [f"missing {CURRENT_STATE_NAME}"]
    content = path.read_text(encoding="utf-8")
    issues: list[str] = []
    byte_count = len(content.encode("utf-8"))
    line_count = len(content.splitlines())
    if byte_count > CURRENT_STATE_MAX_BYTES:
        issues.append(
            f"{CURRENT_STATE_NAME} is {byte_count} bytes; limit is {CURRENT_STATE_MAX_BYTES}"
        )
    if line_count > CURRENT_STATE_MAX_LINES:
        issues.append(
            f"{CURRENT_STATE_NAME} is {line_count} lines; limit is {CURRENT_STATE_MAX_LINES}"
        )
    for heading in state_schema.missing_headings(content):
        issues.append(f"{CURRENT_STATE_NAME} missing heading: {heading}")
    if "- schema-version: 1" not in content:
        issues.append(f"{CURRENT_STATE_NAME} missing schema-version 1")
    if "- migration-status: `pending`" not in content and (
        "- migration-status: `complete`" not in content
    ):
        issues.append(f"{CURRENT_STATE_NAME} has invalid migration-status")
    return issues


def ensure_project(item: dict) -> Path:
    slug = item["slug"]
    source = item["dir"]
    project = project_dir(slug)
    marker = project / ".conjecture-queue-project.json"
    explicit_project = bool(str(item.get("project_path", "")).strip())
    if project.exists() and not project.is_dir():
        raise RuntimeError(f"目标项目路径不是目录：{project}")
    if project.exists() and not marker.is_file() and not explicit_project:
        raise RuntimeError(
            f"目标目录已经存在但不是队列创建的项目，拒绝覆盖：{project}"
        )

    marker_preexisting = marker.is_file()
    adopted_existing = project.exists() and not marker_preexisting
    project.mkdir(parents=True, exist_ok=True)
    for name in ("notes", "code", "rethlas", "input-snapshots"):
        (project / name).mkdir(exist_ok=True)

    if not marker.is_file():
        marker.write_text(
            json.dumps(
                {
                    "slug": slug,
                    "source": str(source.relative_to(ROOT)),
                    "created_at": now_iso(),
                    "adopted_existing": adopted_existing,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

    initial_files = {
        "README.md": (
            f"# {item['title']}\n\n"
            "本目录由重要猜想队列创建。正式题目以 `CURRENT_INPUT.md` 指向的快照为准。\n\n"
            f"- 搜索承诺：`{item.get('search_contract', 'either')}`\n\n"
            "## 研究入口\n\n"
            "当前范围、证据等级、缺口及下一步见 `CURRENT_STATE.md`；"
            "依赖见 `proof-map.md`，路线见 `research-tree.md`，直接证据按 `verification-ledger.md` 的ID读取。"
            "本文件仅保留稳定项目说明，不复制逐轮状态。\n"
        ),
        "references.md": "# References\n\n尚未开始文献审计。\n",
        "ideas.md": (
            "# Ideas\n\n"
            "按核心数学机制记录可信的方法族；不足三种时说明依据，不为凑数更名。"
            "普通回合由单研究者推进；只有研究者明确授权才能增加Agent。"
            "当前路线及缺口由 CURRENT_STATE.md 索引，空表不表示未做研究。\n\n"
            "## 覆盖审计\n\n"
            f"- 搜索承诺：`{item.get('search_contract', 'either')}`\n"
            f"- 阻塞前所需连续再发散轮次：{item.get('stagnation_rounds_before_blocked', 3)}（0 = 不因停滞自动 blocked）\n"
            "- 连续无新机制回合数：须依据实际评估，不从模板推断。\n\n"
            "## 方法族登记表\n\n"
            "| Family | 核心机制/表示 | 信息来源 | 暴露范围 | 决定性子目标 | 状态 | 结构性障碍 | 重开条件 |\n"
            "|---|---|---|---|---|---|---|---|\n"
        ),
        "progress.md": "# Progress\n\n",
        "verification-ledger.md": (
            "# Verification Ledger\n\n"
            "每条新增数学推进都必须登记；未经审查的观察不得进入证明依赖。\n\n"
            "| ID | 日期 | 数学陈述 | 信息来源/隔离 | 证据等级 | 十项检查与反例测试 | 结论 | 证据文件 |\n"
            "|---|---|---|---|---|---|---|---|\n"
        ),
        "research-tree.md": (
            "# Research Tree\n\n"
            "## 当前状态\n\n- 主问题：待审计\n- 当前主路线：待选择\n"
            "- 最新关键事件：队列项目已建立\n- 最大障碍：待审计\n- 下一步：定义审计\n\n"
            "## 路线图\n\n```mermaid\nflowchart TD\n"
            "    P0[\"P0 主问题<br/>conjecture\"]\n```\n"
        ),
        "proof-map.md": (
            "# Proof Map\n\n"
            "## 当前状态\n\n- 目标定理：待审计\n- 当前证据等级：`conjecture`\n"
            "- 当前最小缺口：尚无候选证明\n- 候选证明文件：无\n"
            "- 最近一次验证报告：无\n\n"
            "## 依赖图\n\n```mermaid\nflowchart BT\n"
            "    T0[\"T0 主猜想<br/>conjecture\"]\n```\n"
        ),
    }
    for relative, content in initial_files.items():
        path = project / relative
        if not path.exists():
            path.write_text(content, encoding="utf-8")

    initialize_current_state(
        item,
        project,
        force_pending=adopted_existing or marker_preexisting,
    )

    if not status_path(slug).exists():
        write_status(slug, "queued")
    if not runtime_state_path(slug).exists():
        write_runtime_state(slug, {"attempts": 0, "consecutive_runtime_failures": 0})
    return project


def effective_problem(source: Path) -> Path:
    revised = source / 'effective-problem.md'
    return revised if revised.is_file() else source / 'problem.md'


def source_files(source: Path) -> list[Path]:
    files = [source / "problem.md", source / "config.toml"]
    if effective_problem(source).name != 'problem.md':
        files.append(effective_problem(source))
    for folder in ('references', 'starting'):
        refs = source / folder
        if refs.is_dir():
            files.extend(path for path in sorted(refs.rglob('*')) if path.is_file() and not path.is_symlink())
    return files


def create_input_snapshot(item: dict, project: Path) -> Path:
    source = item["dir"]
    files = source_files(source)
    if any(p.is_symlink() for p in source.rglob('*')):
        raise ValueError('input snapshot source contains a symlink')
    relative_files = [p.relative_to(source) for p in files]

    def content_hash(base: Path) -> str:
        digest = hashlib.sha256()
        for relative in relative_files:
            digest.update(str(relative).encode('utf-8') + b'\0')
            digest.update((base / relative).read_bytes())
            digest.update(b'\0')
        return digest.hexdigest()

    expected_hash = content_hash(source)
    short_hash = expected_hash[:16]
    destination = project / "input-snapshots" / short_hash
    # Resolve neither a linked snapshot nor its parent before checking it.
    if destination.is_symlink() or destination.parent.is_symlink():
        raise ValueError('input snapshot path contains a symlink')
    identity = dict(source=str(source.relative_to(ROOT)), sha256_prefix=short_hash)

    def verify(base: Path) -> None:
        paths = list(base.rglob('*'))
        if any(p.is_symlink() or not (p.is_file() or p.is_dir()) for p in paths):
            raise ValueError('input snapshot contains a symlink or non-regular file')
        actual = {p.relative_to(base) for p in paths if p.is_file()}
        if actual != set(relative_files) | {Path('SNAPSHOT.json')}:
            raise ValueError('input snapshot file set changed')
        metadata = runtime.read_json(base / 'SNAPSHOT.json')
        if any(metadata.get(k) != v for k, v in identity.items()) or content_hash(base) != expected_hash:
            raise ValueError('input snapshot integrity mismatch; preserve it for recovery')

    if not destination.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=destination.parent, prefix='.snapshot-') as tmp:
            staging = Path(tmp) / 'complete'
            staging.mkdir()
            for path, relative in zip(files, relative_files):
                target = staging / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
            runtime.write_json(staging / 'SNAPSHOT.json', {**identity, 'created_at': now_iso()})
            verify(staging)
            staging.rename(destination)
    verify(destination)
    current = project / "CURRENT_INPUT.md"
    current.write_text(
        "# Current Input\n\n"
        f"- 来源：`{source.relative_to(ROOT)}`\n"
        f"- 不可变快照：`input-snapshots/{short_hash}/`\n"
        f"- 题目：`input-snapshots/{short_hash}/{effective_problem(destination).name}`\n"
        f"- 更新时间：{now_iso()}\n",
        encoding="utf-8",
    )
    return destination


def build_prompt(
    item: dict, project: Path, snapshot: Path, web_search: bool = True
) -> str:
    slug = item["slug"]
    search_contract = str(item.get("search_contract", "either"))
    stagnation_rounds = int(item.get("stagnation_rounds_before_blocked", 3))
    if stagnation_rounds == 0:
        blocked_instruction = "不得仅因现有路线耗尽或连续停滞而把题目设为 blocked；保持 pushing，在后续有边界回合持续生成新表述和新机制，直到完整结果、人工停止或其他必须暂停的状态。"
    else:
        blocked_instruction = f"只有所有主要路线均结构性阻塞，并且已经连续完成至少 {stagnation_rounds} 个没有发现新机制的再发散回合时才使用 blocked；写明最强中间结果、每条路线的精确障碍和停滞计数。发现新机制时把计数归零。"
    if search_contract == "affirmative-proof":
        search_instruction = f"""本题的搜索承诺为 `affirmative-proof`。在搜索调度上假定存在完整肯定证明，并把找到通过审计的完整肯定证明作为预期终点。不得因问题公开、困难、当前方法失败或已登记路线耗尽而降低目标或停止；应持续生成新的表述、不变量、分解、嵌入或构造。这个工作假定不是数学证据，主命题仍为 conjecture。任何主命题反例候选都必须完整记录和认证；若严格成立，它在逻辑上推翻工作假定并触发人工复核。"""
    elif search_contract == "counterexample":
        search_instruction = """本题的搜索承诺为 `counterexample`。持续寻找并严格认证足以否定主命题的反例，不以候选构造或有限参数检验代替证明。若出现完整肯定证明候选，同样必须记录并认证。"""
    else:
        search_instruction = """本题的搜索承诺为 `either`。完整肯定证明或经严格认证的决定性反例都可以成为预期终点；普通归约、局部计算和未闭合引理不能作为完成。"""
    if web_search:
        information_mode = """本次启动的信息模式为 `connected`：可以联网核查，但必须优先使用原始来源，逐项核对定义与假设。外部路线只能作为输入，不能替代关键证明。"""
        evidence_instruction = "文献结论必须核对原始定理、全部假设和定义一致性。"
        input_instruction = (
            f"2. {project / 'CURRENT_INPUT.md'} 及其指向的题目、配置和参考资料"
        )
    else:
        information_mode = """本次启动的信息模式为 `offline`：禁止公共互联网、连接器和新增外部数据源；不得读取题目快照 references/ 或项目 references.md 中的外部文献内容。只使用正式题目、明确允许的基础事实、内部生成且来源可追踪的项目状态、计算和推理。记忆中的外部定理只能登记为待核查线索，不能作为证明依据；不得宣称结果新颖或问题开放。"""
        evidence_instruction = "外部记忆只可记录为待核查线索，不得进入证明依赖。"
        input_instruction = (
            f"2. {project / 'CURRENT_INPUT.md'} 及其指向的 {effective_problem(snapshot).name} 和 config.toml；"
            "不要读取快照 references/"
        )
    return f"""你正在执行“重要猜想队列”的一个独立研究回合（兼容回合，由根 Agent 收尾）。

题目标识：{slug}
{item.get('_progress_instruction', '')}
题目快照：{effective_problem(snapshot)}
研究项目：{project}

先完整读取：
1. 当前阶段的 research-core 与协议（已加载则不重复读）
{input_instruction}
3. {project / CURRENT_STATE_NAME}
4. CURRENT_STATE.md 明确指向的 ledger 行、proof-map 节点、路线和直接证据
5. notes/ 中与本次所选问题有关的推导和证据

渐进读取规则：
- CURRENT_STATE.md 是下一回合的短入口，目标 6 KiB，超过 8 KiB 提醒，新摘要至多 12 KiB/{CURRENT_STATE_MAX_LINES} 行；旧摘要暂兼容 {CURRENT_STATE_MAX_BYTES // 1024} KiB。保留量词、假设、等级和证据指针，不截断证明来满足大小。
- 保留标准章节名：{'、'.join(CURRENT_STATE_REQUIRED_HEADINGS)}。结束前运行 `./queue.sh state-audit --slug {slug}`，自行修复格式错误；格式检查不构成数学认证。
- 由当前有效原题、相关证据、新信息和你的数学判断选择本次目标。CURRENT_STATE.md 的下一步供参考；开工写明所选问题、拟改变的数学机制和证伪测试。结束时用具体命题比较缺口前后，区分真正关闭、条件性改写和仍原样未闭合。分支数量、审计次数、链接检查及台账更新不计作数学推进。
- 不得默认完整重读 progress.md、ideas.md、research-tree.md、proof-map.md 或 verification-ledger.md。只读取当前目标实际需要的段落、节点和证据。
- 若 CURRENT_STATE.md 的 migration-status 为 `pending`，先读取 README/proof-map 的当前状态段、最近一个完整 progress 回合和其中引用的 ledger/证据，建立保守摘要；遗漏的旧结果按未知处理，不得自行降低或提高证据等级。随后把 migration-status 改为 `complete`。

{information_mode}

{search_instruction}

本回合要求：
- 直接推进搜索承诺指定的目标；不得以问题可能公开为理由停止。
- 普通回合使用一个 researcher，选择一个主路线深入。初始发散或结构重规划按 explore 协议比较可信方法族，不为凑数虚构路线；旧路线即使有局部成果，也可就其与主问题的联系决定继续或另选机制，并在本轮实际检验。未经研究者明确要求，不新增探索或审查 Agent；保留显式配置的 mixed-isolated 两支与汇合。当前不开展形式化。
- ideas.md 方法族登记表只在机制或结构改变时更新；等强改写不计缺口缩小。
- 研究者明确要求多智能体时，按 agents/protocols/multi-agent.md 执行；子 Agent 只写独立产物，根 Agent 统一收尾。
- 优先产生可复用的严格中间结果、反例测试、计算证据或精确缺口。{evidence_instruction}
- 探索可沿明确标为 conditional/GAP 的引理继续；局部自检检查实际变化的假设、推导和边界，证明细节写充分。自检不构成独立验证；新探索结果最多 proof-draft。
- 只允许修改本研究项目 {project}；不得修改题目源目录、其他项目、AGENTS.md 或工作区规则；不得提交 Git。
- 普通计算实验使用 graphlab 环境，记录命令、参数、随机种子和误差风险。
- 不得自动调用 Rethlas、网页端 Pro 或其他付费升级。同一机制在同一精确缺口两次失败且适合升级时，先准备交接稿；只在后续确实依赖未获授权的外部调用时设 needs-escalation-approval。仍有可推进路线时保持 pushing。
- 不写论文，不把计算观察写成定理，不把任何 Agent 结果升级为 human-verified。

证明冻结规则：
- 完整候选解、决定性反例、高风险共同依赖或证据升级触发适用认证，执行 agents/protocols/proof-audit.md；反例另读 counterexample-audit.md。重要辅助候选先加强逐步自查、反例测试和必要计算，冻结其作为已认证前提的使用；可明确假设候选继续条件推导，所有下游结论保留条件和错误传播，也可走独立路线。普通条件引理不默认触发完整十项审计。
- 需要独立验证但没有获授权的审查者时，保存冻结材料并如实报待审查，不冒充独立 REVIEW，不因这一点停下可继续的条件探索；自查不提高证据等级。
- 经审查成立但尚未完整解决主猜想的中间引理或部分结果，应准确标为 partial-result 或 proof-draft，记录其适用范围和下一缺口；只要仍有明确路线，状态可以保持 pushing，之后继续公平轮询。
- 重要中间结果、可发表性或辅助候选尚缺独立认证，本身都不触发 needs-human-review。加强自查后保持 pushing，并在后续报告重要性、证据和待核项。只有具体研究者决定实际阻止授权工作，或原题完整候选的审计未完成时，才使用数学原因的 needs-human-review；运行完整性故障仍按原恢复规则处理。
- 只有在已经给出主猜想的完整候选证明，或者给出并严格核验了足以彻底否定主猜想的反例，而且十项验证清单全部通过时，才把 {project / '.conjecture-status'} 改成单独一行 solved-awaiting-human-verification。这会暂停该项目，等待老师逐步复核。单个 Codex 回合即使自检通过也最多是 proof-draft；只有独立 Agent/Rethlas 审查通过后才可标为 agent-verified。
- 如果题目有实质歧义，把状态改为 needs-human-input，并记录必须由老师决定的精确问题。
- 如果后续确实依赖尚未获授权的 Rethlas 调用，把状态改为 needs-escalation-approval；不得启动 Rethlas。
- 如果仍有明确可推进的下一步，状态保持 pushing。
- {blocked_instruction}
- blocked 路线只有出现能直接攻击原 gap 的新机制、不变量、构造、假设或工具才能重开；增加 Agent 数量、重复推导或改写措辞不是重开理由。

回合结束前必须：
1. 按 AGENTS.md 格式追加 progress.md；
2. 只把实质数学推进、关键失败或证据等级变化登记到 verification-ledger.md；
3. 重写 CURRENT_STATE.md，使其准确反映当前最小缺口、可用结果、活动路线、下一回合和证据指针，并通过大小与章节约束；
4. 仅当对应结构真的变化时更新 ideas.md、research-tree.md 或 proof-map.md；仅当项目稳定范围变化时更新 README.md，禁止向 README 追加逐回合日志；
5. 把证明草稿、计算或交接稿放入正确子目录；
6. 在 {project / '.conjecture-status'} 写入一个合法状态；
7. 最终答复简要列出本回合产物、检查、证据等级、未关闭缺口和下一步。
"""


def locate_codex(config: dict) -> str:
    explicit = str(config.get("codex_path", "")).strip()
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file() or not os.access(path, os.X_OK):
            raise RuntimeError(f"codex_path 不可执行：{path}")
        return str(path)
    found = shutil.which("codex")
    if not found:
        raise RuntimeError("PATH 中找不到 codex；请在 runner.toml 设置 codex_path。")
    return found


def codex_command(
    config: dict,
    project: Path,
    prompt: str,
    last_message: Path,
    *,
    web_search: bool | None = None,
    sandbox: str = "workspace-write",
) -> list[str]:
    command = [
        locate_codex(config),
        "-C",
        str(project),
        "-s",
        sandbox,
        "-a",
        "never",
    ]
    if config.get('context_strategy') == 'independent':
        command.extend(['-c', 'features.memories=false'])
    if web_search is None:
        web_search = resolve_information_mode(config) == "connected"
    if web_search:
        command.append("--search")
    else:
        command.extend(["-c", 'web_search="disabled"'])
    model = str(config.get("model", "")).strip()
    if model:
        command.extend(["-m", model])
    effort = str(config.get("reasoning_effort", "")).strip()
    if effort:
        command.extend(["-c", f'model_reasoning_effort="{effort}"'])
    command.extend(
        [
            "exec",
            "--skip-git-repo-check",
            "--ephemeral",
            "--json",
            "--output-last-message",
            str(last_message),
            prompt,
        ]
    )
    return command


def bubblewrap_command(
    command: list[str],
    cwd: Path,
    *,
    writable_dirs: list[Path],
    hidden_dirs: list[Path],
    environment: dict[str, str] | None = None,
    writable_bindings: list[tuple[Path, Path]] | None = None,
) -> list[str]:
    """Wrap a lane command in an OS mount namespace without network isolation."""
    bubblewrap = shutil.which("bwrap")
    if not bubblewrap:
        raise RuntimeError(
            "mixed-isolated 需要 bubblewrap 提供文件系统隔离；当前 PATH 中找不到 bwrap。"
        )
    wrapped = [
        bubblewrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--ro-bind",
        "/",
        "/",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
    ]
    for directory in writable_dirs:
        resolved = directory.resolve()
        if not resolved.is_dir():
            raise RuntimeError(f"mixed-isolated 可写目录不存在：{resolved}")
        wrapped.extend(["--bind", str(resolved), str(resolved)])
    for directory in hidden_dirs:
        resolved = directory.resolve()
        if not resolved.is_dir():
            raise RuntimeError(f"mixed-isolated 隐藏目录不存在：{resolved}")
        wrapped.extend(["--tmpfs", str(resolved)])
    for source, target in writable_bindings or []:
        resolved_source = source.resolve()
        resolved_target = target.resolve()
        if not resolved_source.is_dir():
            raise RuntimeError(
                f"mixed-isolated 私有绑定源不存在：{resolved_source}"
            )
        if not resolved_target.is_dir():
            raise RuntimeError(
                f"mixed-isolated 私有绑定目标不存在：{resolved_target}"
            )
        wrapped.extend(
            ["--bind", str(resolved_source), str(resolved_target)]
        )
    for name, value in (environment or {}).items():
        wrapped.extend(["--setenv", name, value])
    wrapped.extend(["--chdir", str(cwd.resolve()), "--", *command])
    return wrapped


def prepare_lane_codex_home(destination: Path) -> Path:
    """Create a private writable Codex runtime with only login bootstrap files."""
    destination.mkdir(parents=True, mode=0o700, exist_ok=True)
    source = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).resolve()
    for name in ("auth.json", "installation_id", "models_cache.json"):
        candidate = source / name
        if candidate.is_file() and not candidate.is_symlink():
            shutil.copy2(candidate, destination / name)
    return destination.resolve()


def append_history(slug: str, record: dict) -> None:
    history = RUNTIME_ROOT / "history.jsonl"
    RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    with history.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"slug": slug, **record}, ensure_ascii=False) + "\n")


def process_group_running(pgid: int) -> bool:
    """Check descendants too; Linux zombies cannot execute or keep writing files."""
    if Path('/proc').is_dir():
        for entry in Path('/proc').iterdir():
            if not entry.name.isdigit():
                continue
            try:
                # comm may contain spaces and parentheses; fields after its last
                # closing parenthesis begin with state, ppid, process group.
                fields = (entry / 'stat').read_text().rsplit(')', 1)[1].split()
                if int(fields[2]) == pgid and fields[0] not in {'Z', 'X'}:
                    return True
            except (OSError, ValueError, IndexError):
                continue
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False


def stop_process_group(
    process: subprocess.Popen, *, grace_periods: tuple[float, float, float] = (30, 10, 5)
) -> int:
    """Stop this launch's entire group, even after the group leader has exited."""
    for sig, grace in zip((signal.SIGINT, signal.SIGTERM, signal.SIGKILL), grace_periods):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + grace
        while True:
            try:
                return_code = process.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                return_code = None
            if return_code is not None and not process_group_running(process.pid):
                return return_code
            if time.monotonic() >= deadline:
                break
            time.sleep(0.05)
    raise RuntimeError("process group did not exit after SIGKILL")


def run_codex_process(
    command: list[str],
    cwd: Path,
    event_log: Path,
    timeout_seconds: int,
    label: str = "",
    cancel_event: threading.Event | None = None,
) -> dict:
    """Run one Codex process and stream its output to a dedicated event log."""
    event_log.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    timed_out = False
    cancelled = False
    model_calls = 0
    return_code = 1
    try:
        with event_log.open("w", encoding="utf-8") as output:
            if cancel_event is not None and cancel_event.is_set():
                return {"return_code": 130, "timed_out": False, "cancelled": True,
                        "model_calls": 0, "duration_seconds": 0, "usage": runtime.telemetry(event_log)}
            process = subprocess.Popen(
                command,
                cwd=cwd,
                # The queue supplies the complete prompt on argv. Piped terminal
                # input would otherwise be appended to the model's launch context.
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
            )

            model_calls = 1

            def pump_output() -> None:
                assert process.stdout is not None
                for line in process.stdout:
                    output.write(line)
                    output.flush()
                    prefix = f"[{label}] " if label else ""
                    print(prefix + line, end="", flush=True)

            output_thread = threading.Thread(target=pump_output, daemon=True)
            output_thread.start()
            try:
                try:
                    if cancel_event is None:
                        return_code = process.wait(
                            timeout=None if timeout_seconds <= 0 else timeout_seconds
                        )
                    else:
                        deadline = started + timeout_seconds if timeout_seconds > 0 else None
                        while True:
                            if cancel_event.is_set():
                                cancelled = True
                                return_code = stop_process_group(process)
                                break
                            remaining = deadline - time.monotonic() if deadline else None
                            if remaining is not None and remaining <= 0:
                                raise subprocess.TimeoutExpired(command, timeout_seconds)
                            try:
                                return_code = process.wait(timeout=min(0.2, remaining) if remaining else 0.2)
                                break
                            except subprocess.TimeoutExpired:
                                continue
                    # A successful group leader can leave tool subprocesses behind.
                    if process_group_running(process.pid):
                        stop_process_group(process)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    return_code = stop_process_group(process)
                except BaseException:
                    # KeyboardInterrupt is not an ordinary failed research round.
                    # Stop the child, then propagate so the recovery marker stays.
                    stop_process_group(process)
                    raise
            finally:
                output_thread.join(timeout=10)
                if process.stdout is not None:
                    process.stdout.close()
    except OSError as exc:
        # Existing events are evidence for recovery; never replace them with an error.
        with event_log.open("a", encoding="utf-8") as output:
            output.write(f"runner error: {exc}\n")
        print(f"[{label or 'codex'}] runner error: {exc}", file=sys.stderr, flush=True)
    return {"return_code": return_code, "timed_out": timed_out, "cancelled": cancelled, "model_calls": model_calls,
            "duration_seconds": round(time.monotonic() - started, 3),
            "usage": runtime.telemetry(event_log)}


def copy_connected_workspace(
    project: Path, snapshot: Path, destination: Path
) -> tuple[Path, Path]:
    """Create a frozen workspace for the connected lane outside the live project."""
    # Frozen copies include large experiment archives. Fail before filling the
    # destination filesystem; /tmp may be a small RAM-backed mount.
    ignored_names = {".git", ".queue-runtime.json", ".conjecture-status", "__pycache__"}
    required_bytes = 0
    for directory, directories, names in os.walk(project, followlinks=False):
        directories[:] = [name for name in directories
                          if name not in ignored_names and not (Path(directory) / name).is_symlink()]
        for name in names:
            path = Path(directory) / name
            if name not in ignored_names and not path.is_symlink() and path.is_file():
                required_bytes += path.stat().st_size
    free_bytes = shutil.disk_usage(destination).free
    if required_bytes + 64 * 1024 * 1024 > free_bytes:
        raise RuntimeError(
            f"mixed snapshot insufficient disk space: need {required_bytes} bytes "
            f"plus 64 MiB reserve, available {free_bytes} at {destination}"
        )
    lane_root = destination / "workspace"
    lane_project = lane_root / "project"
    lane_root.mkdir(parents=True)
    for relative in (
        Path("AGENTS.md"),
        Path("agents/instructions/research-workflow.md"),
        Path("agents/instructions/queue-and-escalation.md"),
        Path("shared/research-progress-guide.md"),
    ):
        source = ROOT / relative
        if source.is_file():
            target = lane_root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)

    for protocol_dir in ("agents/core", "agents/protocols"):
        source = ROOT / protocol_dir
        if source.is_dir():
            shutil.copytree(source, lane_root / protocol_dir, dirs_exist_ok=True)

    def ignore_untrusted_entries(directory: str, names: list[str]) -> set[str]:
        ignored = {
            ".git",
            ".queue-runtime.json",
            ".conjecture-status",
            "__pycache__",
        }
        return {
            name
            for name in names
            if name in ignored or (Path(directory) / name).is_symlink()
        }

    shutil.copytree(
        project,
        lane_project,
        ignore=ignore_untrusted_entries,
    )
    replacements = (
        (str(project.resolve()), str(lane_project.resolve())),
        (str(ROOT.resolve()), str(lane_root.resolve())),
    )
    for path in lane_root.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        if path.suffix not in {".md", ".toml", ".json", ".txt"}:
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rewritten = content
        for old, new in replacements:
            rewritten = rewritten.replace(old, new)
        if rewritten != content:
            path.write_text(rewritten, encoding="utf-8")
    lane_snapshot = lane_project / snapshot.relative_to(project)
    if not (lane_snapshot / "problem.md").is_file():
        raise RuntimeError("联网隔离工作区缺少题目快照。")
    return lane_root, lane_project


def build_connected_lane_prompt(
    item: dict, lane_root: Path, lane_project: Path, lane_snapshot: Path
) -> str:
    return f"""你是 mixed-isolated 研究回合中的联网核查分支。

题目标识：{item['slug']}
冻结题目：{effective_problem(lane_snapshot)}
冻结项目副本：{lane_project}

先完整读取：
1. {lane_root / 'agents/core/research-core.md'}
2. {lane_root / 'agents/protocols/literature-check.md'}
3. {lane_root / 'agents/core/queue-core.md'}
4. 冻结项目副本中的 CURRENT_STATE.md、它明确指向的证据和直接相关 notes

本分支允许使用公共互联网做文献核查。优先读取论文正文、出版方页面和作者版本，逐项核对
定理的定义、归一化与全部假设。每条外部结论都要给出可追踪链接并标记 `web-source`。

本分支不再派生 Agent，不开展形式化。离线分支与本分支并行运行，汇合点之前看不到你的结果。你只能修改冻结项目
副本，不得访问或修改原研究项目、题目源目录或 Git 仓库，不得调用 Rethlas 或网页端 Pro。
不要改写共享台账或状态文件，也不要把文献中的断言当作已经证明的当前结论。

选择一个信息增益最高的动作：核查当前关键缺口是否已有可用定理，寻找能改变方法族的新机制，
或对冻结项目中的脆弱断言进行联网对抗审计。返回具体定理、公式、反例或精确适用性差异，
拒绝只有状态和泛泛建议的报告。

把完整结果写入 {lane_project / 'CONNECTED_RESULT.md'}。文件必须列出检索范围、来源链接、
可安全导入的结论、不能直接导入的线索、对离线路线的潜在影响及仍需独立验证的缺口。
将需要汇合回读的原文、摘录及来源说明保存到冻结项目的 CONNECTED_SOURCES/ 目录，
报告用相对路径 CONNECTED_SOURCES/... 引用，并记录 URL、版本及具体页码或定理号。
该目录会在两支结束后连同报告导入；其他临时路径不会交付。不得用符号链接代替原文。
最终答复只简要概括该文件。
"""


def build_mixed_integration_prompt(
    item: dict, project: Path, checkpoint: Path
) -> str:
    return f"""你正在执行 mixed-isolated 兼容回合的汇合审计，由根 Agent 收尾。

题目标识：{item['slug']}
{item.get('_progress_integration_instruction', '')}
汇合阶段不得重写或重新封存离线 PLAN.json；最终 RESULT 可涵盖汇合实际引入的变化，逐条保持来源标签。
研究项目：{project}
联网隔离结果：{checkpoint / 'connected' / 'RESULT.md'}
联网原文材料：{checkpoint / 'connected' / 'CONNECTED_SOURCES'}
隔离清单：{checkpoint / 'CHECKPOINT.json'}

按需读取 agents/core/research-core.md、agents/protocols/proof-audit.md、agents/core/queue-core.md，以及项目的
CURRENT_STATE.md、它明确指向的 ledger 行、proof-map 节点和直接证据。不要默认完整重读
progress.md、ideas.md、research-tree.md、proof-map.md 或 verification-ledger.md。
离线分支已经在本项目完成本轮推进。联网分支只看过回合开始时的冻结副本，其结果直到现在
才被复制到项目中。

本汇合回合不新增 Agent，不开展形式化，也不新增互联网检索。只审计拟导入的联网结果，核对来源、定义、假设和归一化；外部
材料只能关闭它实际证明的步骤。保留离线独立得到的节点为 `internal-offline`。从联网材料
导入的节点标为 `web-source`，受其影响的新推导标为 `mixed`。不得追溯性地把 mixed 节点
记为独立发现。

只导入经过审查且对当前项目有用的信息。无法核实或不能直接适用的内容保留为线索，不进入
proof map 的已证明依赖。同步本回合影响到的共享台账和状态，重写 CURRENT_STATE.md，并在 progress.md 记录汇合点、
来源污染边界、接受或拒绝的联网结论以及下一步。候选完整证明或决定性反例仍须执行十项
认证，证据等级不得自动升级为 human-verified。

辅助候选只冻结其无条件/已认证使用；先加强自查，继续保留假设的条件探索或独立路线。不得仅因重要性、可发表性或缺少独立审查就把全题设为 needs-human-review；在报告中提醒待核项。主问题完整候选和确需研究者决定的阻塞仍按原认证规则暂停。

只能修改 {project}，不得修改题目源、其他项目、工作区规则或 Git 仓库。回合结束时给出
产物、检查、证据等级、未关闭缺口和下一步。
"""


def persist_connected_checkpoint(
    project: Path,
    attempt_number: int,
    connected_result: Path,
    metadata: dict,
    connected_sources: Path | None = None,
) -> Path:
    checkpoint = (
        project
        / "notes"
        / "mixed-isolated"
        / f"attempt-{attempt_number:04d}"
    )
    connected_dir = checkpoint / "connected"
    connected_dir.mkdir(parents=True, exist_ok=True)
    destination = connected_dir / "RESULT.md"
    if connected_result.is_file() and not connected_result.is_symlink():
        shutil.copy2(connected_result, destination)
    else:
        destination.write_text(
            "# Connected lane result\n\n联网分支没有生成可导入的结果。\n",
            encoding="utf-8",
        )
    source_files = []
    if connected_sources is not None and connected_sources.exists():
        if connected_sources.is_symlink() or not connected_sources.is_dir():
            raise ValueError("CONNECTED_SOURCES must be a real directory")
        for source in sorted(connected_sources.rglob("*")):
            if source.is_symlink():
                raise ValueError("CONNECTED_SOURCES must not contain symlinks")
            if source.is_dir():
                continue
            if not source.is_file():
                raise ValueError("CONNECTED_SOURCES must contain regular files")
            relative = source.relative_to(connected_sources)
            target = connected_dir / "CONNECTED_SOURCES" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as output, source.open("rb") as input_file:
                shutil.copyfileobj(input_file, output)
            source_files.append({
                "path": str(target.relative_to(checkpoint)),
                "sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                "bytes": target.stat().st_size,
            })
    metadata["connected_source_files"] = source_files
    (checkpoint / "CHECKPOINT.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return checkpoint


def execute_mixed_isolated_attempt(
    item: dict,
    config: dict,
    project: Path,
    snapshot: Path,
    logs: Path,
    attempt_number: int,
    timestamp: str,
) -> dict:
    """Run offline and connected lanes concurrently, then integrate at a checkpoint."""
    timeout_seconds = int(config.get("attempt_timeout_minutes", 90)) * 60
    offline_event = logs / f"attempt-{attempt_number:04d}-{timestamp}-offline.jsonl"
    offline_last = logs / f"attempt-{attempt_number:04d}-{timestamp}-offline-last.md"
    connected_event = logs / f"attempt-{attempt_number:04d}-{timestamp}-connected.jsonl"
    connected_last = logs / f"attempt-{attempt_number:04d}-{timestamp}-connected-last.md"
    integration_event = logs / f"attempt-{attempt_number:04d}-{timestamp}-integration.jsonl"
    integration_last = logs / f"attempt-{attempt_number:04d}-{timestamp}-last.md"

    offline_prompt = build_prompt(item, project, snapshot, web_search=False)
    offline_prompt += """

你是 mixed-isolated 的离线分支。另一个联网分支正在隔离工作区并行核查，但其输入和输出
在本回合汇合前对你不可见。保持 internal-offline 来源边界，不要搜索运行日志或隔离目录。
"""
    offline_codex_command = codex_command(
        config,
        project,
        offline_prompt,
        offline_last,
        web_search=False,
        sandbox="danger-full-access",
    )

    LANE_RUNTIME_ROOT.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (
        tempfile.TemporaryDirectory(
            prefix=f"conjecture-{item['slug']}-mixed-",
            dir=LANE_RUNTIME_ROOT,
        ) as raw,
        tempfile.TemporaryDirectory(
            prefix=f"conjecture-{item['slug']}-offline-codex-",
            dir=LANE_RUNTIME_ROOT,
        ) as offline_codex_raw,
        tempfile.TemporaryDirectory(
            prefix=f"conjecture-{item['slug']}-connected-codex-",
            dir=LANE_RUNTIME_ROOT,
        ) as connected_codex_raw,
    ):
        isolated_root = Path(raw)
        offline_codex_home = prepare_lane_codex_home(Path(offline_codex_raw))
        connected_codex_home = prepare_lane_codex_home(Path(connected_codex_raw))
        sandbox_registry_target = Path(
            f"/tmp/codex-bwrap-synthetic-mount-targets-{os.getuid()}"
        )
        sandbox_registry_target.mkdir(mode=0o700, exist_ok=True)
        offline_sandbox_registry = offline_codex_home / "bwrap-registry"
        connected_sandbox_registry = connected_codex_home / "bwrap-registry"
        offline_sandbox_registry.mkdir(mode=0o700)
        connected_sandbox_registry.mkdir(mode=0o700)
        lane_root, lane_project = copy_connected_workspace(
            project, snapshot, isolated_root
        )
        lane_snapshot = lane_project / snapshot.relative_to(project)
        connected_prompt = build_connected_lane_prompt(
            item, lane_root, lane_project, lane_snapshot
        )
        temporary_connected_event = isolated_root / "connected.jsonl"
        temporary_connected_last = isolated_root / "connected-last.md"
        connected_codex_command = codex_command(
            runtime.phase_config({**config, "phase": "literature"}, {}),
            lane_project,
            connected_prompt,
            temporary_connected_last,
            web_search=True,
            sandbox="danger-full-access",
        )
        offline_command = bubblewrap_command(
            offline_codex_command,
            project,
            writable_dirs=[project, logs, offline_codex_home],
            hidden_dirs=[isolated_root, connected_codex_home],
            environment={"CODEX_HOME": str(offline_codex_home)},
            writable_bindings=[
                (offline_sandbox_registry, sandbox_registry_target)
            ],
        )
        connected_command = bubblewrap_command(
            connected_codex_command,
            lane_project,
            writable_dirs=[isolated_root, connected_codex_home],
            hidden_dirs=[ROOT, offline_codex_home],
            environment={"CODEX_HOME": str(connected_codex_home)},
            writable_bindings=[
                (connected_sandbox_registry, sandbox_registry_target)
            ],
        )

        results: dict[str, dict] = {}
        lane_errors: dict[str, BaseException] = {}
        cancel_lanes = threading.Event()
        lane_finished = {name: threading.Event() for name in ('offline', 'connected')}

        def run_lane(
            name: str, command: list[str], cwd: Path, event_log: Path
        ) -> None:
            try:
                results[name] = run_codex_process(
                    command, cwd, event_log, timeout_seconds, label=name,
                    cancel_event=cancel_lanes,
                )
            except BaseException as exc:
                lane_errors[name] = exc
                cancel_lanes.set()
            finally:
                lane_finished[name].set()

        offline_thread = threading.Thread(
            target=run_lane,
            args=("offline", offline_command, project, offline_event),
        )
        connected_thread = threading.Thread(
            target=run_lane,
            args=(
                "connected",
                connected_command,
                lane_project,
                temporary_connected_event,
            ),
        )
        started_lanes: list[tuple[str, threading.Thread]] = []
        try:
            for name, thread in (('offline', offline_thread), ('connected', connected_thread)):
                started_lanes.append((name, thread))
                thread.start()
            for name, thread in started_lanes:
                # Waiting on our completion event avoids Thread.join's interrupted
                # lock acquisition marking an actually running thread as stopped.
                lane_finished[name].wait()
                thread.join()
            if lane_errors:
                raise next(iter(lane_errors.values()))
        except BaseException:
            cancel_lanes.set()
            # TemporaryDirectory must outlive both processes. Cancellation applies
            # only to the process groups launched for these two lanes.
            for name, thread in started_lanes:
                if thread.ident is None:
                    continue
                while True:
                    try:
                        lane_finished[name].wait()
                        thread.join()
                        break
                    except KeyboardInterrupt:
                        # A repeated Ctrl-C cannot tear down a live lane's cwd.
                        continue
            raise

        if temporary_connected_event.is_file():
            shutil.copy2(temporary_connected_event, connected_event)
        if temporary_connected_last.is_file():
            shutil.copy2(temporary_connected_last, connected_last)
        lane_result = lane_project / "CONNECTED_RESULT.md"
        connected_result = lane_result if lane_result.is_file() else temporary_connected_last
        metadata = {
            "mode": "mixed-isolated",
            "attempt": attempt_number,
            "created_at": now_iso(),
            "input_snapshot": str(snapshot.relative_to(project)),
            "offline": results.get("offline", {}),
            "connected": results.get("connected", {}),
            "visibility_rule": (
                "connected output copied into the live project only after both lanes ended"
            ),
            "provenance": {
                "offline": "internal-offline",
                "connected": "web-source",
                "post-checkpoint": "mixed",
            },
        }
        checkpoint = persist_connected_checkpoint(
            project, attempt_number, connected_result, metadata,
            connected_sources=lane_project / "CONNECTED_SOURCES",
        )

    offline_result = results.get("offline", {"return_code": 1, "timed_out": False})
    connected_result_state = results.get(
        "connected", {"return_code": 1, "timed_out": False}
    )
    lane_failed = (
        offline_result["return_code"] != 0
        or connected_result_state["return_code"] != 0
        or offline_result["timed_out"]
        or connected_result_state["timed_out"]
    )
    lane_calls = sum(lane.get("model_calls", 1) for lane in results.values())
    if lane_failed:
        metadata["integration"] = {
            "status": "skipped",
            "reason": "offline or connected lane failed or timed out",
        }
        (checkpoint / "CHECKPOINT.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return {
            "return_code": 1,
            "timed_out": bool(
                offline_result["timed_out"] or connected_result_state["timed_out"]
            ),
            "model_calls": lane_calls, "event_log": offline_event,
            "last_message": offline_last if offline_last.is_file() else None,
            "lane_event_logs": {
                "offline": offline_event,
                "connected": connected_event,
            },
        }

    integration_prompt = build_mixed_integration_prompt(item, project, checkpoint)
    integration_command = codex_command(
        runtime.phase_config({**config, "phase": "audit"}, {}),
        project,
        integration_prompt,
        integration_last,
        web_search=False,
    )
    integration_result = run_codex_process(
        integration_command,
        project,
        integration_event,
        timeout_seconds,
        label="integration",
    )
    metadata["integration"] = integration_result
    metadata["finished_at"] = now_iso()
    (checkpoint / "CHECKPOINT.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return {
        **integration_result, "model_calls": lane_calls + integration_result.get("model_calls", 1),
        "event_log": integration_event,
        "last_message": integration_last if integration_last.is_file() else None,
        "lane_event_logs": {
            "offline": offline_event,
            "connected": connected_event,
            "integration": integration_event,
        },
    }


def project_execution_lock_file(slug: str) -> Path:
    project = project_dir(slug).resolve()
    key = hashlib.sha256(os.fsencode(project)).hexdigest()
    return RUNTIME_ROOT / f'project.{key}.lock'


@contextmanager
def project_execution_lock(slug: str, *, create: bool = True):
    lock_file = project_execution_lock_file(slug)
    if not create and not lock_file.is_file():
        # Read-only previews never create lock files and never reconcile status.
        yield True
        return
    if create:
        lock_file.parent.mkdir(parents=True, exist_ok=True)
    with lock_file.open('a' if create else 'r', encoding='utf-8') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def execute_attempt(item: dict, config: dict, dry_run: bool = False) -> int:
    if dry_run:
        return _execute_attempt(item, config, dry_run=True)
    # Different item slugs may adopt the same project, including through symlinks.
    # Hold the canonical-project lock before reading counters or touching state.
    project = project_dir(item['slug']).resolve()
    with project_execution_lock(item['slug']) as acquired:
        if not acquired:
            print(f'Project already executing; no model called: {project}', file=sys.stderr)
            return PROJECT_BUSY_EXIT
        return _execute_attempt(item, config)


def research_context(config: dict, item: dict, mode: str, report: dict | None, project: Path) -> str:
    strategy = config.get('call_overrides', {}).get('context_strategy',
        item.get('config', {}).get('context_strategy', config.get('context_strategy', 'continue')))
    if strategy not in {'continue', 'independent', 'auto'}:
        raise ValueError(f'unknown context strategy: {strategy}')
    ordinary = config.get('runtime_version', 2) == 2 and config['phase'] == 'research' and mode != 'mixed-isolated'
    if strategy == 'independent' and ordinary and item.get('dir'):
        source = effective_problem(item['dir'])
        if source.name == 'problem.md' and runtime.includes_history(source.read_text()):
            raise ValueError('legacy problem contains research history: prepare the complete effective-problem.md with confirmed constraints')
    if strategy == 'independent' and not ordinary:
        raise ValueError('independent context requires ordinary V2 research; keep the configured lane and audit policy')
    if strategy == 'independent' and 'context_strategy' not in config.get('call_overrides', {}) and working_comparison_due(project, mode):
        return 'continue'
    if strategy != 'auto':
        return strategy
    if not ordinary or working_comparison_due(project, mode):
        return 'continue'
    repeat = report and (report['decision'].get('repeat_rounds', 0) >= 2
                         or report['scheduling'].get('repeated_without_derivation'))
    source = effective_problem(item['dir']) if item.get('dir') else None
    request = runtime.working_manifest(project).get('next_independent')
    requested = (request and source and (mode == 'connected' or request['mode'] == 'offline')
                 and request['problem_sha256'] == runtime.digest(source))
    if requested or repeat:
        if source and source.name == 'problem.md' and runtime.includes_history(source.read_text()):
            return 'continue'
        return 'independent'
    return 'continue'


def working_comparison_due(project: Path, mode: str) -> bool:
    return any(mode == 'connected' or entry['mode'] == 'offline'
               for entry in runtime.working_manifest(project).get('pending_explorations', []))


def _execute_attempt(item: dict, config: dict, dry_run: bool = False) -> int:
    slug = item["slug"]
    holds = solution_holds() if config.get('candidate_hold_scope') == 'global' or item.get('config', {}).get('depends_on') else []
    held = queue_hold(config, holds, item)
    if held or (RUNNER_CONFIG.is_file() and load_toml(RUNNER_CONFIG).get('global_pause') is True):
        print(held or 'explicit global_pause', file=sys.stderr)
        return 3
    state = read_runtime_state(slug)
    if unfinished_execution(slug, state, update_status=not dry_run):
        return 1
    status = read_status(slug)
    if status not in RUNNABLE_STATUSES:
        print(f'Project status is {status}; no model called: {slug}', file=sys.stderr)
        return 3 if status == 'solved-awaiting-human-verification' else 1
    max_attempts = int(item.get('max_attempts', 0))
    if max_attempts > 0 and state['attempts'] >= max_attempts:
        if not dry_run and read_status(slug) in RUNNABLE_STATUSES:
            write_status(slug, 'attempt-limit')
        print(f'Attempt limit reached for {slug}; no model called.', file=sys.stderr)
        return 0
    attempt_number = int(state.get("attempts", 0)) + 1
    logs = RUNTIME_ROOT / "logs" / slug
    timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    event_log = logs / f"attempt-{attempt_number:04d}-{timestamp}.jsonl"
    last_message = logs / f"attempt-{attempt_number:04d}-{timestamp}-last.md"
    information_mode = effective_information_mode(item, config)
    # Spend stronger reasoning on decisions, route generation, and certification;
    # keep ordinary execution of an established route at the configured research
    # effort.  The compatibility runner plans and executes within one call, so a
    # decision round stays high for that whole bounded attempt.
    previous_progress = None
    candidate_project = project_dir(slug)
    if candidate_project.is_dir():
        previous_progress = research_progress.summary(
            candidate_project,
            search_contract=item.get("search_contract", "either"),
            stagnation_limit=item.get("stagnation_rounds_before_blocked", 0),
        )
    previous_action = (research_progress.scheduling_decision(previous_progress).get("action")
                       if previous_progress else None)
    decision_round = attempt_number == 1 or previous_action in {
        "switch-route", "review-strategy"
    }
    config = runtime.phase_config(config, item, decision=decision_round)
    if previous_action == "certify":
        config = runtime.phase_config(config, item, phase="critical-audit")
    use_v2 = config.get("runtime_version", 2) == 2 and information_mode != "mixed-isolated"
    strategy = research_context(config, item, information_mode, previous_progress, candidate_project)
    independent = strategy == 'independent'
    config['context_strategy'] = strategy
    task_version = config.get('research_task_version', 0) if (use_v2 or information_mode == 'mixed-isolated') else 0
    if (runtime.tasks.read(candidate_project, runtime.tasks.TASK_FILE).get("active")
            and task_version != 1):
        raise ValueError("active research task requires research_task_version=1; "
                         "reconcile the task explicitly before changing execution mode")
    round_id = f"attempt-{attempt_number:08d}-{timestamp}"
    round_directory = None
    packet_metadata = None
    attempt_started = time.monotonic()

    if dry_run:
        project = project_dir(slug)
        snapshot = project / "input-snapshots" / "<computed-at-run-time>"
        print(f"[dry-run] 将运行：{slug}")
        print(f"[dry-run] 项目：{project}")
        print(f"[dry-run] 快照：{snapshot}")
        print(f"[dry-run] 信息模式：{information_mode}")
        print(f"[dry-run] context={strategy}")
        print(f"[dry-run] phase={config['phase']} effort={config['reasoning_effort']} runtime={2 if use_v2 else 1}")
        print(f"[dry-run] model={config['model'] or 'CLI default'} sources={config['selection_sources']} "
              f"default_adjustment={config['default_adjustment']}")
        if information_mode == "mixed-isolated":
            isolated = project / "<temporary-connected-copy>"
            offline_command = codex_command(
                config,
                project,
                "<离线研究提示词>",
                logs / "<offline-last.md>",
                web_search=False,
                sandbox="danger-full-access",
            )
            connected_command = codex_command(
                runtime.phase_config({**config, "phase": "literature"}, {}),
                isolated,
                "<联网核查提示词>",
                logs / "<connected-last.md>",
                web_search=True,
                sandbox="danger-full-access",
            )
            integration_command = codex_command(
                runtime.phase_config({**config, "phase": "audit"}, {}),
                project,
                "<汇合审计提示词>",
                logs / "<integration-last.md>",
                web_search=False,
            )
            print(
                "[dry-run] 并行离线分支："
                f"{shlex.join(offline_command[:-1])} <离线研究提示词>"
            )
            print(
                "[dry-run] 并行联网分支："
                f"{shlex.join(connected_command[:-1])} <联网核查提示词>"
            )
            print(
                "[dry-run] 汇合审计："
                f"{shlex.join(integration_command[:-1])} <汇合审计提示词>"
            )
            print("[dry-run] 额度提示：一次 mixed-isolated 回合包含三次 Codex 调用。")
        else:
            command = codex_command(
                config,
                Path("<fresh-cwd>") if independent else project,
                "<研究提示词>",
                Path("<fresh-cwd>/result.json") if independent else last_message,
                sandbox="read-only" if independent else "workspace-write",
                web_search=information_mode == "connected",
            )
            print(f"[dry-run] 命令：{shlex.join(command[:-1])} <研究提示词>")
        return 0

    project = ensure_project(item)
    # A partially applied multi-file commit must never be silently continued.
    for journal in (project / ".runtime/rounds").glob("*/COMMIT.json"):
        if not (journal.parent / "APPLIED.json").exists():
            write_status(slug, "needs-human-review")
            print(f"Incomplete state transaction: {journal}", file=sys.stderr)
            return 1
    try:
        snapshot = create_input_snapshot(item, project)
    except (OSError, ValueError) as exc:
        state['packet_error'] = str(exc)
        write_runtime_state(slug, state)
        write_status(slug, 'needs-human-review')
        print(f'Input snapshot preflight failed, no model called: {exc}', file=sys.stderr)
        return 1
    if previous_progress is None:
        previous_progress = research_progress.summary(
            project, search_contract=item.get("search_contract", "either"),
            stagnation_limit=item.get("stagnation_rounds_before_blocked", 0),
        )
    progress_round = None
    item = dict(item)
    if not independent:
        progress_round = research_progress.prepare(
            project, round_id, attempt_number, research_task_version=task_version,
            problem_sha256=runtime.digest(effective_problem(snapshot)),
            revision_source=str(effective_problem(snapshot).relative_to(project)),
            choose_task=config['phase'] == 'research',
        )
        item["_progress_instruction"] = research_progress.instruction(
            project, progress_round, previous_progress, round_result=use_v2,
        )
    if information_mode == "mixed-isolated":
        item["_progress_integration_instruction"] = research_progress.instruction(
            project, progress_round, previous_progress, integration=True,
        )
    logs.mkdir(parents=True, exist_ok=True)
    if use_v2:
        round_directory = project / ".runtime/rounds" / round_id
        extra = (f"Round directory: {round_directory}\nRound ID: {round_id}\n"
                 "Write ROUND_RESULT.json here with the packet hash supplied at launch.\n"
                 + item.get("_progress_instruction", ""))
        try:
            issues = validate_current_state(project)
            if independent:
                temp_parent = Path(tempfile.gettempdir()).resolve()
                if temp_parent.is_relative_to(ROOT.resolve()):
                    temp_parent = Path('/tmp')
                if temp_parent.is_relative_to(ROOT.resolve()) or any((parent / name).exists()
                        for parent in (temp_parent, *temp_parent.parents) for name in ('AGENTS.md', 'AGENTS.override.md')):
                    raise ValueError('fresh working directory would inherit workspace instructions')
                for directory in (project, *project.parents):
                    settings = directory / '.codex'
                    if (settings / 'config.toml').is_file() or any((settings / 'rules').glob('*.rules')):
                        raise ValueError(f"independent cwd would omit project CLI policy at {settings}; preserve it before launching")
                    if directory == ROOT:
                        break
            if issues:
                raise ValueError("invalid baseline state: " + "; ".join(issues))
            packet, packet_metadata = runtime.compile_packet(
                ROOT, project, effective_problem(snapshot), config, item,
                information_mode, extra,
            )
            state.pop("packet_error", None)
        except (OSError, ValueError) as exc:
            state["packet_error"] = str(exc)
            write_runtime_state(slug, state)
            write_status(slug, "needs-human-review")
            print(f"Packet preflight failed, no model called: {exc}", file=sys.stderr)
            return 1
    write_status(slug, "pushing")
    if use_v2:
        runtime.prepare_round(project, round_directory, packet, packet_metadata)
        baseline_digest = runtime.digest(round_directory / "BASELINE.json")
    started_at = now_iso()
    # Reserve before launching. An unexpected exit leaves an explicit recovery
    # marker and cannot erase spent attempts or silently replay partial work.
    state["attempts"] = attempt_number
    state["active_execution"] = dict(
        attempt=attempt_number, round_id=round_id, started_at=started_at,
        information_mode=information_mode,
        log_prefix=str((logs / f"attempt-{attempt_number:04d}-{timestamp}").relative_to(ROOT)),
    )
    write_runtime_state(slug, state)
    print(
        f"[{started_at}] 开始 {slug}，第 {attempt_number} 次执行，"
        f"mode={information_mode}",
        flush=True,
    )
    if information_mode == "mixed-isolated":
        outcome = execute_mixed_isolated_attempt(
            item,
            config,
            project,
            snapshot,
            logs,
            attempt_number,
            timestamp,
        )
    elif independent:
        # Outside the repository's instruction hierarchy. The CLI retains user settings,
        # its approval policy and source mode. Read-only tools may still read known paths.
        with tempfile.TemporaryDirectory(prefix="independent-research-", dir=temp_parent) as tmp:
            cwd = Path(tmp).resolve()
            answer = cwd / 'result.json'
            command = codex_command(config, cwd, packet, answer,
                                     web_search=information_mode == 'connected', sandbox='read-only')
            result = run_codex_process(command, cwd, event_log, int(config.get('attempt_timeout_minutes', 90)) * 60)
            if answer.is_file() and not answer.is_symlink():
                shutil.copyfile(answer, last_message)
        outcome = {**result, "event_log": event_log,
                   "last_message": last_message if last_message.is_file() else None,
                   "lane_event_logs": {information_mode: event_log}}
    else:
        prompt = (
            f"Execute one bounded {config['phase']} step in {project} under the effective problem. "
            f"Read {round_directory / 'RESEARCH_PACKET.md'}. packet_sha256={packet_metadata['packet_sha256']}. "
            "Included instructions are already loaded; follow evidence slices, not full histories. "
            "Write ROUND_RESULT.json in that round directory. Do not edit protected state files. "
            f"Before finishing, run the read-only check: {shlex.quote(sys.executable)} "
            f"{shlex.quote(str(ROOT / 'tools/research_runtime.py'))} check-result "
            f"--project {shlex.quote(str(project))} "
            f"--round {shlex.quote(str(round_directory.relative_to(project)))}. "
            "Fix reported submission errors before returning; this check does not certify mathematics."
            if use_v2 else build_prompt(
                item, project, snapshot, web_search=information_mode == "connected",
            )
        )
        command = codex_command(
            config,
            project,
            prompt,
            last_message,
            web_search=information_mode == "connected",
        )
        timeout_seconds = int(config.get("attempt_timeout_minutes", 90)) * 60
        result = run_codex_process(
            command, project, event_log, timeout_seconds
        )
        outcome = {
            **result,
            "event_log": event_log,
            "last_message": last_message if last_message.is_file() else None,
            "lane_event_logs": {information_mode: event_log},
        }

    return_code = int(outcome["return_code"])
    timed_out = bool(outcome["timed_out"])
    if information_mode == "mixed-isolated" and return_code == 0 and not timed_out:
        try:
            issues = validate_current_state(project)
            if issues:
                raise ValueError("invalid final state: " + "; ".join(issues))
            closure = close_mixed_result(project, progress_round, read_status(slug))
            runtime.write_json(progress_round / "MECHANICAL_CLOSE.json", closure)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            state["round_result_error"] = str(exc)
            write_status(slug, "needs-human-review")
            print(f"Mechanical close failed; artifacts preserved: {exc}", file=sys.stderr)
            return_code = 1
    result_record = None
    if use_v2 and return_code == 0 and not timed_out:
        try:
            if (runtime.digest(round_directory / 'BASELINE.json') != baseline_digest or
                    runtime.read_json(round_directory / 'PACKET.json') != packet_metadata or
                    runtime.digest(round_directory / 'RESEARCH_PACKET.md') != packet_metadata['packet_sha256']):
                raise ValueError('prepared baseline or packet changed during research')
            if independent:
                authored = runtime.read_json(last_message)
                if set(authored) != {'derivation', 'main_candidate'}:
                    raise ValueError('independent response requires derivation and main_candidate only')
                research_progress.write_new(round_directory / 'ROUND_RESULT.json', dict(**authored,
                    round_id=round_id, schema_version=1, packet_sha256=packet_metadata['packet_sha256'],
                    round_status='independent-exploration', information_mode=information_mode,
                    problem_sha256=packet_metadata['problem_sha256'], new_claims=[], evidence=[]))
            result_record = runtime.apply_result(project, round_directory)
            state.pop("round_result_error", None)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            state["round_result_error"] = str(exc)
            write_status(slug, "needs-human-review")
            return_code = 1
            print(f"Round result rejected: {exc}", file=sys.stderr)
        if result_record is not None:
            try:
                value = runtime.read_json(round_directory / "ROUND_RESULT.json")
                if "progress" in value:
                    research_progress.import_round_result(project, progress_round)
                state.pop("progress_import_error", None)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                # An assessment bookkeeping failure is not a mathematical failure.
                state["progress_import_error"] = str(exc)
                print(f"Progress view unavailable; preserve existing assessment: {exc}", file=sys.stderr)
    elif use_v2:
        # Failed processes may have bypassed the writer; retain their artifacts,
        # require review, and never treat a half-written candidate as complete.
        baseline = runtime.read_json(round_directory / "BASELINE.json")
        if any(runtime.digest(project / name) != expected for name, expected in baseline.items()):
            write_status(slug, "needs-human-review")
    usage = runtime.aggregate_usage(outcome.get("lane_event_logs", {}))
    if information_mode == "mixed-isolated":
        connected_request = runtime.phase_config(
            {**config, "phase": "literature"}, {}
        )
        integration_request = runtime.phase_config(
            {**config, "phase": "audit"}, {}
        )
        lane_requests = {
            "offline": {
                "model": config.get("model") or "cli-default (unresolved)",
                "reasoning_effort": config["reasoning_effort"],
            },
            "connected": {
                "model": connected_request.get("model") or "cli-default (unresolved)",
                "reasoning_effort": connected_request["reasoning_effort"],
            },
            "integration": {
                "model": integration_request.get("model") or "cli-default (unresolved)",
                "reasoning_effort": integration_request["reasoning_effort"],
            },
        }
    else:
        lane_requests = {
            information_mode: {
                "model": config.get("model") or "cli-default (unresolved)",
                "reasoning_effort": config["reasoning_effort"],
            }
        }
    telemetry_record = {
        "model_requested": config.get("model") or "cli-default (unresolved)",
        "reasoning_effort": config["reasoning_effort"], "phase": config["phase"],
        "lane_requests": lane_requests, "selection_sources": config["selection_sources"],
        "default_adjustment": config["default_adjustment"],
        "model_calls": outcome.get("model_calls"),
        "duration_seconds": round(time.monotonic() - attempt_started, 3),
        "usage": usage, "packet": packet_metadata, "result": result_record,
    }
    runtime.write_json(logs / f"attempt-{attempt_number:04d}-{timestamp}-telemetry.json", telemetry_record)
    state["last_telemetry"] = telemetry_record
    if progress_round is not None:
        research_progress.finish(project, progress_round, return_code, timed_out)
        progress_report = research_progress.summary(
            project, search_contract=item.get("search_contract", "either"),
            stagnation_limit=item.get("stagnation_rounds_before_blocked", 0),
        )
        state["progress_assessment"] = {
            "round": str(progress_round.relative_to(project)),
            "status": (progress_report["latest"] or {}).get("status", "unknown"),
            "decision": progress_report["decision"],
            "scheduling": progress_report.get("scheduling", {}),
        }
    else:
        state['progress_assessment'] = {'round': str(round_directory.relative_to(project)),
                                        'status': 'pending-comparison' if result_record else 'execution-error'}
    outcome_event_log = Path(outcome["event_log"])
    outcome_last_message = outcome.get("last_message")

    state["attempts"] = attempt_number
    state["last_started_at"] = started_at
    state["last_finished_at"] = now_iso()
    state["last_return_code"] = return_code
    state["last_timed_out"] = timed_out
    state["last_information_mode"] = information_mode
    state["last_event_log"] = str(outcome_event_log.relative_to(ROOT))
    state["last_message"] = (
        str(Path(outcome_last_message).relative_to(ROOT))
        if outcome_last_message is not None
        else None
    )
    state["last_lane_event_logs"] = {
        name: str(Path(path).relative_to(ROOT))
        for name, path in outcome.get("lane_event_logs", {}).items()
        if Path(path).is_file()
    }
    if return_code == 0 and not timed_out:
        state["consecutive_runtime_failures"] = 0
    else:
        state["consecutive_runtime_failures"] = int(
            state.get("consecutive_runtime_failures", 0)
        ) + 1
        if state["consecutive_runtime_failures"] >= int(
            config.get("max_consecutive_runtime_failures", 3)
        ):
            write_status(slug, "runtime-error")

    if (
        information_mode == "mixed-isolated"
        and (return_code != 0 or timed_out)
        and read_status(slug) == "solved-awaiting-human-verification"
    ):
        state["mixed_audit_incomplete"] = True
        write_status(slug, "needs-human-review")

    state_issues = validate_current_state(project)
    if state_issues:
        state["current_state_validation_errors"] = state_issues
        write_status(slug, "needs-human-review")
        print(
            f"CURRENT_STATE 验证失败，已暂停 {slug}：" + "; ".join(state_issues),
            file=sys.stderr,
            flush=True,
        )
    else:
        state.pop("current_state_validation_errors", None)

    status = read_status(slug)
    if status not in KNOWN_STATUSES:
        state["invalid_agent_status"] = status
        write_status(slug, "needs-human-input")
        status = "needs-human-input"
    append_history(
        slug,
        {
            "attempt": attempt_number,
            "started_at": started_at,
            "finished_at": state["last_finished_at"],
            "return_code": return_code,
            "timed_out": timed_out,
            "status": status,
            "information_mode": information_mode,
            "event_log": state["last_event_log"],
            "lane_event_logs": state["last_lane_event_logs"],
            "telemetry": telemetry_record,
        },
    )
    state.pop("active_execution", None)
    write_runtime_state(slug, state)
    print(
        f"[{state['last_finished_at']}] 结束 {slug}：return={return_code}，status={status}",
        flush=True,
    )
    return return_code


def eligible_items(items: list[dict], *, update_status: bool = True) -> list[dict]:
    eligible: list[dict] = []
    for item in items:
        if item.get("invalid") or not item.get("ready") or not item.get("enabled"):
            continue
        # Keep status reconciliation inside the same mutex as actual execution;
        # checking and releasing it first would race with a newly started call.
        # A never-created project has no status to reconcile; its discovery should
        # remain read-only. If another process creates it now, this scan still does
        # no writes, and execution will recheck under the project mutex.
        reconcile = update_status and project_dir(item['slug']).is_dir()
        with project_execution_lock(item['slug'], create=reconcile) as acquired:
            if not acquired:
                continue
            state = read_runtime_state(item["slug"])
            if unfinished_execution(item["slug"], state, update_status=reconcile):
                continue
            attempts = int(state.get("attempts", 0))
            max_attempts = int(item.get("max_attempts", 0))
            if max_attempts > 0 and attempts >= max_attempts:
                if reconcile and read_status(item["slug"]) in RUNNABLE_STATUSES:
                    write_status(item["slug"], "attempt-limit")
                continue
            if read_status(item["slug"]) in RUNNABLE_STATUSES:
                eligible.append(item)
    return eligible


def close_mixed_result(project: Path, directory: Path, queue_status: str) -> dict:
    """Seal integration once and persist its task without adding a model call.

    The project execution lock is held by the caller. The writer lock and START
    digest protect the single task-state update from manual/concurrent changes.
    Legacy START packets retain their original version, even after an upgrade.
    """
    start = research_progress.read(directory / 'START.json')
    if not start.get('research_task_version'):
        return research_progress.finalize_result(project, directory)
    lock = runtime.local(project, '.runtime/state-writer.lock', exists=False)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        result_path = runtime.local(project, str((directory / 'RESULT.json').relative_to(project)))
        if result_path.stat().st_size > research_progress.ASSESSMENT_LIMIT:
            raise ValueError('mixed result too large')
        result_bytes = result_path.read_bytes()
        result = json.loads(result_bytes)
        result_hash = hashlib.sha256(result_bytes).hexdigest()
        bundle = research_progress.sealed_bundle(project, directory)
        if bundle['result_sha256'] != result_hash:
            raise ValueError('mixed result changed during closure')
        if result.get('route_changes'):
            raise ValueError('mixed integration does not accept route_changes')
        adapted = dict(
            progress={k: result[k] for k in ('claimed_kind', 'main_problem_effect',
                                            'scope_limitations', 'evidence_level')},
            research_task=result.get('research_task'),
            evidence=[{'file': name} for name in result['evidence']],
            round_status=('candidate-solution' if result['claimed_kind'] == 'candidate-solution'
                          else 'no-progress' if result['claimed_kind'] in {'repeat', 'inconclusive'}
                          else 'progress'), queue_status=queue_status)
        if adapted['round_status'] == 'candidate-solution' and queue_status != 'solved-awaiting-human-verification':
            raise ValueError('main candidate requires the project certification hold')
        runtime.tasks.validate(project, directory, {
            'research_task_version': start['research_task_version'],
            'problem_sha256': start['research_task']['problem_sha256']}, adapted)
        state = runtime.tasks.read(project, runtime.tasks.TASK_FILE)
        marker = {'round_id': directory.name, 'result_sha256': bundle['result_sha256']}
        previous = state.get('mixed_commit', {})
        if previous.get('round_id') == directory.name:
            if previous != marker:
                raise ValueError('applied mixed task result changed')
            return research_progress.finalize_result(project, directory)
        path = runtime.local(project, runtime.tasks.TASK_FILE, exists=False)
        if (runtime.digest(path) if path.exists() else None) != start.get('task_state_sha256'):
            raise ValueError('research task changed since mixed round START')
        updates, _ = runtime.tasks.render(project, directory, adapted, result_name='RESULT.json')
        updated = json.loads(updates[runtime.tasks.TASK_FILE])
        updated['mixed_commit'] = marker
        encoded = (json.dumps(updated, ensure_ascii=False, indent=2) + '\n').encode()
        if len(encoded) > 128 * 1024:
            raise ValueError('mixed task state too large')
        closure = research_progress.finalize_result(project, directory)
        if closure['result_sha256'] != result_hash or runtime.digest(result_path) != result_hash:
            raise ValueError('mixed result changed during closure')
        if (runtime.digest(path) if path.exists() else None) != start.get('task_state_sha256'):
            raise ValueError('research task changed during mixed closure')
        runtime.atomic(path, encoded)
        return closure


def solution_holds(items: list[dict] | None = None) -> list[str]:
    # Registration is independent of a mutable/invalid scheduling config.
    # Do not inspect historical status copies under a project's artifacts.
    holds = set()
    excluded = {'notes', 'code', 'lean', 'paper', 'rethlas', 'input-snapshots'}
    for directory, children, names in os.walk(ROOT / 'projects', followlinks=False):
        registered = '.conjecture-queue-project.json' in names
        children[:] = [n for n in children if not (Path(directory) / n).is_symlink()
                       and not (registered and (n.startswith('.') or n in excluded))]
        if '.conjecture-queue-project.json' not in names:
            continue
        project = Path(directory)
        status = project / '.conjecture-status'
        if status.is_file() and status.read_text().strip() == 'solved-awaiting-human-verification':
            marker = runtime.read_json(project / '.conjecture-queue-project.json')
            validate_slug(marker['slug'])
            holds.add(marker['slug'])
    # Include configured legacy projects which predate registration markers.
    for item in discover_items() if items is None else items:
        try:
            project = project_dir(item['slug'])
        except (OSError, ValueError):
            continue  # registered projects above remain visible
        status = project / '.conjecture-status'
        if status.is_file() and status.read_text().strip() == 'solved-awaiting-human-verification':
            holds.add(item['slug'])
    return sorted(holds)


def queue_hold(config: dict, holds: list[str], item: dict | None = None) -> str:
    if config.get('global_pause', False):
        return 'explicit global_pause'
    if holds and config.get('candidate_hold_scope', 'project') == 'global':
        return 'global candidate hold: ' + ', '.join(holds)
    if item:
        deps = item.get('config', {}).get('depends_on', [])
        if not isinstance(deps, list) or not all(isinstance(d, str) and SLUG_RE.fullmatch(d) for d in deps):
            raise ValueError('depends_on must list explicit queue slugs')
        affected = set(holds).intersection([item['slug'], *deps])
        if affected:
            return 'candidate awaiting review: ' + ', '.join(sorted(affected))
    return ''


def focus_lock_file(slug: str) -> Path:
    validate_slug(slug)
    return RUNTIME_ROOT / f"runner.{slug}.lock"


def focus_stop_file(slug: str) -> Path:
    validate_slug(slug)
    return RUNTIME_ROOT / f"STOP.{slug}"


def focus_session_name(config: dict, slug: str) -> str:
    validate_slug(slug)
    return f"{config['session_name']}__{slug}"


def lock_held(path: Path) -> bool:
    if not path.is_file():
        return False
    with path.open("a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
    return False


def runner_lock_held(slug: str | None = None) -> bool:
    return lock_held(focus_lock_file(slug) if slug else LOCK_FILE)


def active_focus_slugs(items: list[dict] | None = None) -> list[str]:
    candidates = discover_items() if items is None else items
    return [
        item["slug"]
        for item in candidates
        if not item.get("invalid") and runner_lock_held(item["slug"])
    ]


def wait_for_rescan(seconds: int, stop_file: Path | None = STOP_FILE) -> bool:
    """Wait up to seconds; return early when a safe-stop request appears."""
    deadline = time.monotonic() + max(1, seconds)
    while time.monotonic() < deadline:
        if stop_file is not None and stop_file.exists():
            return True
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    return bool(stop_file is not None and stop_file.exists())


def consume_stop_request(stop_file: Path | None = STOP_FILE) -> bool:
    if stop_file is None or not stop_file.exists():
        return False
    stop_file.unlink(missing_ok=True)
    return True


def run_loop(args: argparse.Namespace) -> int:
    config = load_runner_config()
    config["call_overrides"] = call_overrides(args)
    if args.dry_run:
        return run_loop_body(args, config, None)

    RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    slug = args.slug
    if slug:
        validate_slug(slug)
    lock_file = focus_lock_file(slug) if slug else LOCK_FILE
    stop_file = focus_stop_file(slug) if slug else STOP_FILE
    with lock_file.open("w", encoding="utf-8") as lock_handle:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            label = f"题目 {slug}" if slug else "公平队列"
            print(f"错误：{label} 的 runner 已经在运行。", file=sys.stderr)
            return 1
        if slug and runner_lock_held():
            print("错误：公平队列正在运行；请先安全停止后再启动单题 runner。", file=sys.stderr)
            return 1
        if not slug:
            focused = active_focus_slugs()
            if focused:
                print(
                    "错误：以下单题 runner 正在运行：" + ", ".join(focused),
                    file=sys.stderr,
                )
                return 1
        stop_file.unlink(missing_ok=True)
        return run_loop_body(args, config, stop_file)


def run_loop_body(args: argparse.Namespace, config: dict, stop_file: Path | None) -> int:
    started = time.monotonic()
    max_wall_hours = float(config.get("max_wall_hours", 24))
    idle_cycles = 0
    while True:
        if consume_stop_request(stop_file):
            print("检测到停止请求；将在当前回合边界退出。")
            return 0
        if max_wall_hours > 0 and time.monotonic() - started >= max_wall_hours * 3600:
            print(f"达到 max_wall_hours={max_wall_hours}；正常退出。")
            return 0

        # An operator's durable global pause also applies at live round boundaries.
        if RUNNER_CONFIG.is_file() and load_toml(RUNNER_CONFIG).get('global_pause') is True:
            print("explicit global_pause", file=sys.stderr)
            return 3
        items = discover_items()
        holds = solution_holds(items)
        held = queue_hold(config, holds)
        if held:
            print(held, file=sys.stderr)
            return 3
        if args.slug:
            items = [item for item in items if item["slug"] == args.slug]
            if not items:
                print(f"错误：找不到题目 {args.slug}", file=sys.stderr)
                return 2
        if args.slug and queue_hold(config, holds, items[0]):
            print(queue_hold(config, holds, items[0]), file=sys.stderr)
            return 3
        runnable = eligible_items([i for i in items if not queue_hold(config, holds, i)],
                                  update_status=not args.dry_run)
        if not runnable:
            idle_cycles += 1
            if args.once or args.dry_run:
                print("当前没有可运行题目。")
                return 0
            max_idle = int(config.get("max_idle_cycles", 0))
            if max_idle > 0 and idle_cycles >= max_idle:
                print(f"连续空闲 {idle_cycles} 次；正常退出。")
                return 0
            if wait_for_rescan(int(config.get("idle_seconds", 60)), stop_file):
                consume_stop_request(stop_file)
                print("检测到停止请求；在空闲扫描边界退出。")
                return 0
            continue

        idle_cycles = 0
        for item in runnable:
            if consume_stop_request(stop_file):
                return 0
            if read_status(item["slug"]) not in RUNNABLE_STATUSES:
                continue
            attempt_code = execute_attempt(item, config, dry_run=args.dry_run)
            if attempt_code == PROJECT_BUSY_EXIT:
                # A second alias runner must not spin while another owns the same
                # project, or change the owning runner's shared status to a hold.
                return attempt_code
            if config.get('call_overrides', {}).get('context_strategy') == 'independent':
                config['call_overrides'].pop('context_strategy')  # One requested fresh call.
            if (read_status(item["slug"]) == "solved-awaiting-human-verification" and
                    (args.slug or args.once or config.get('candidate_hold_scope') == 'global')):
                print("完整候选已保留，等待该题审查。", flush=True)
                return 3
            if args.once or args.dry_run:
                return attempt_code


def add_item(args: argparse.Namespace) -> int:
    validate_slug(args.slug)
    destination = item_dir(args.slug)
    if destination.exists():
        print(f"错误：题目已存在：{destination}", file=sys.stderr)
        return 1
    destination.mkdir(parents=True)
    (destination / "references").mkdir()
    title = args.title or args.slug
    problem_template = (ITEM_TEMPLATE_ROOT / "problem.md").read_text(encoding="utf-8")
    config_template = (ITEM_TEMPLATE_ROOT / "config.toml").read_text(encoding="utf-8")
    (destination / "problem.md").write_text(
        problem_template.replace("{{TITLE}}", title), encoding="utf-8"
    )
    escaped_title = title.replace("\\", "\\\\").replace('"', '\\"')
    (destination / "config.toml").write_text(
        config_template.replace("{{TITLE}}", escaped_title), encoding="utf-8"
    )
    print(f"已创建：{destination.relative_to(ROOT)}")
    print("请填写 problem.md，核对 config.toml，然后把 ready = false 改为 ready = true。")
    return 0


def list_items() -> int:
    items = discover_items()
    if not items:
        print("队列为空。使用：./tools/conjecture_queue.sh add <slug> \"题目标题\"")
        return 0
    config = load_runner_config()
    print(
        f"{'SLUG':28} {'READY':5} {'ON':3} {'PRI':4} "
        f"{'ATTEMPTS':8} {'CONTRACT':17} {'MODE':16} STATUS"
    )
    for item in items:
        if item.get("invalid"):
            print(f"{item['slug']:28} ERROR: {item['invalid']}")
            continue
        slug = item["slug"]
        state = read_runtime_state(slug) if project_dir(slug).is_dir() else {"attempts": 0}
        print(
            f"{slug:28} {str(item['ready']):5} {str(item['enabled']):3} "
            f"{item['priority']:4} {int(state.get('attempts', 0)):8} "
            f"{item['search_contract']:17} "
            f"{effective_information_mode(item, config):16} "
            f"{read_status(slug)}"
        )
    return 0


def selected_state_items(slug: str | None) -> list[dict]:
    items = [item for item in discover_items() if not item.get("invalid")]
    if slug is None:
        return items
    validate_slug(slug)
    selected = [item for item in items if item["slug"] == slug]
    if not selected:
        raise ValueError(f"找不到题目：{slug}")
    return selected


def initialize_project_states(args: argparse.Namespace) -> int:
    created = 0
    for item in selected_state_items(args.slug):
        project = project_dir(item["slug"])
        if not project.is_dir():
            print(f"SKIP {item['slug']}: 项目尚未建立")
            continue
        if initialize_current_state(item, project, force_pending=True):
            created += 1
            print(f"CREATED {project / CURRENT_STATE_NAME}")
        else:
            print(f"EXISTS {project / CURRENT_STATE_NAME}")
    print(f"current-state initialized: {created}")
    return 0


def audit_project_states(args: argparse.Namespace) -> int:
    failed = False
    pending = 0
    checked = 0
    for item in selected_state_items(args.slug):
        project = project_dir(item["slug"])
        if not project.is_dir():
            print(f"SKIP {item['slug']}: 项目尚未建立")
            continue
        checked += 1
        issues = validate_current_state(project)
        if issues:
            failed = True
            for issue in issues:
                print(f"FAIL {item['slug']}: {issue}")
            continue
        content = (project / CURRENT_STATE_NAME).read_text(encoding="utf-8")
        if len(content.encode()) > state_schema.WARNING_BYTES:
            print(f"WARN {item['slug']}: above 8 KiB; V2 target 6 KiB, hard limit 12 KiB")
        if "- migration-status: `pending`" in content:
            pending += 1
            print(f"PENDING {item['slug']}: 下一研究回合先完成保守迁移")
        else:
            print(f"OK {item['slug']}")
    print(f"current-state checked={checked} pending={pending} failed={failed}")
    return 1 if failed else 0


def doctor(slug: str | None = None) -> int:
    errors: list[str] = []
    warnings: list[str] = []
    try:
        config = load_runner_config()
        print(f"runner.toml: OK ({RUNNER_CONFIG.relative_to(ROOT)})")
    except Exception as exc:  # diagnostic boundary
        print(f"runner.toml: FAIL ({exc})")
        return 1
    print(f"python: OK ({sys.executable}; {sys.version.split()[0]})")
    if os.environ.get("CONDA_DEFAULT_ENV") != "graphlab":
        warnings.append("当前 Python 不在 graphlab conda 环境中。")
    try:
        codex = locate_codex(config)
        result = subprocess.run(
            [codex, "--version"], capture_output=True, text=True, timeout=10, check=False
        )
        if result.returncode == 0:
            print(f"codex: OK ({codex}; {result.stdout.strip()})")
            login = subprocess.run(
                [codex, "login", "status"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if login.returncode == 0:
                login_message = (login.stdout or login.stderr).strip()
                print(f"codex login: OK ({login_message or 'authenticated'})")
            else:
                errors.append("Codex 尚未登录或登录状态检查失败")
        else:
            errors.append(f"codex --version 失败：{result.stderr.strip()}")
    except Exception as exc:
        errors.append(str(exc))
    tmux = shutil.which("tmux")
    if tmux:
        print(f"tmux: OK ({tmux})")
    else:
        errors.append("PATH 中找不到 tmux")
    items = selected_state_items(slug) if slug else discover_items()
    print(f"items: {len(items)}")
    missing_current_state = 0
    invalid_current_state = 0
    pending_current_state = 0
    for item in items:
        if item.get("invalid") or not project_dir(item["slug"]).is_dir():
            continue
        issues = validate_current_state(project_dir(item["slug"]))
        if issues == [f"missing {CURRENT_STATE_NAME}"]:
            missing_current_state += 1
        elif issues:
            invalid_current_state += 1
            errors.append(f"{item['slug']}: " + "; ".join(issues))
        else:
            content = (project_dir(item["slug"]) / CURRENT_STATE_NAME).read_text(
                encoding="utf-8"
            )
            if "- migration-status: `pending`" in content:
                pending_current_state += 1
    if missing_current_state:
        warnings.append(
            f"{missing_current_state} 个已有项目缺少 {CURRENT_STATE_NAME}；运行 state-init。"
        )
    if pending_current_state:
        warnings.append(
            f"{pending_current_state} 个项目的 {CURRENT_STATE_NAME} 等待保守迁移。"
        )
    if invalid_current_state:
        errors.append(
            f"{invalid_current_state} 个项目的 {CURRENT_STATE_NAME} 未通过结构或大小检查。"
        )
    mixed_requested = any(
        not item.get("invalid")
        and effective_information_mode(item, config) == "mixed-isolated"
        for item in items
    ) or (not slug and resolve_information_mode(config) == "mixed-isolated")
    if mixed_requested:
        bubblewrap = shutil.which("bwrap")
        if bubblewrap:
            print(f"mixed isolation: OK ({bubblewrap})")
        else:
            errors.append("mixed-isolated 已启用，但 PATH 中找不到 bwrap")
    if not (ROOT / ".git" / "HEAD").is_file():
        warnings.append("当前工作区的 .git 不完整；队列可运行，但无法依赖 Git 审计。")
    for warning in warnings:
        print(f"WARNING: {warning}")
    for error in errors:
        print(f"ERROR: {error}", file=sys.stderr)
    return 1 if errors else 0


def start_runner(args: argparse.Namespace) -> int:
    config = load_runner_config()
    slug = args.slug
    if slug:
        validate_slug(slug)
        matching = [item for item in discover_items() if item["slug"] == slug]
        if not matching:
            print(f"错误：找不到题目 {slug}", file=sys.stderr)
            return 2
        item = matching[0]
        if item.get("invalid") or not item.get("ready") or not item.get("enabled"):
            print(f"错误：题目 {slug} 当前不可运行。", file=sys.stderr)
            return 2
        if lock_held(project_execution_lock_file(slug)):
            print(f"错误：该研究项目已有执行者（可能使用另一题目标识）：{project_dir(slug)}", file=sys.stderr)
            return PROJECT_BUSY_EXIT
        if read_status(slug) == 'solved-awaiting-human-verification':
            print(f"{slug}: candidate awaiting review", file=sys.stderr)
            return 3
        if read_status(slug) not in RUNNABLE_STATUSES:
            print(
                f"错误：题目 {slug} 的状态为 {read_status(slug)}，不能自动继续。",
                file=sys.stderr,
            )
            return 2
    session = focus_session_name(config, slug) if slug else str(config["session_name"])
    holds = solution_holds()
    held = queue_hold(config, holds, item if slug else None)
    if held:
        print(held, file=sys.stderr)
        return 3
    if slug and runner_lock_held():
        print("错误：公平队列正在运行；请先安全停止。", file=sys.stderr)
        return 1
    if not slug:
        focused = active_focus_slugs()
        if focused:
            print(
                "错误：以下单题 runner 正在运行：" + ", ".join(focused),
                file=sys.stderr,
            )
            return 1
    if runner_lock_held(slug):
        label = f"单题 runner {slug}" if slug else "队列 runner"
        print(f"{label} 已经在运行（可能是前台模式）。")
        return 0
    if doctor(slug) != 0:
        print("错误：启动前健康检查未通过。", file=sys.stderr)
        return 1
    tmux = shutil.which("tmux")
    if not tmux:
        print("错误：PATH 中找不到 tmux。", file=sys.stderr)
        return 1
    existing = subprocess.run(
        [tmux, "has-session", "-t", session], capture_output=True, check=False
    )
    if existing.returncode == 0:
        print(f"错误：session 已存在但未持有 runner 锁，不能确认正在运行：{session}", file=sys.stderr)
        print(f"查看：tmux attach -t {session}")
        return 1
    RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    stop_file = focus_stop_file(slug) if slug else STOP_FILE
    stop_file.unlink(missing_ok=True)
    command = [sys.executable, str(Path(__file__).resolve()), "run"]
    if slug:
        command.extend(["--slug", slug])
    for key, flag in (("model", "--model"), ("reasoning_effort", "--effort"), ("context_strategy", "--context")):
        if key in call_overrides(args):
            command.extend([flag, getattr(args, key)])
    result = subprocess.run(
        [tmux, "new-session", "-d", "-s", session, shlex.join(command)], check=False
    )
    if result.returncode != 0:
        print("错误：无法启动 tmux 队列。", file=sys.stderr)
        return result.returncode
    # A successful tmux spawn is not evidence that the runner survived startup.
    deadline = time.monotonic() + 5
    while True:
        alive = subprocess.run(
            [tmux, "has-session", "-t", session], capture_output=True, check=False
        ).returncode == 0
        if not alive:
            print(f"错误：后台 session 启动后已退出：{session}；未确认运行。", file=sys.stderr)
            return 1
        if runner_lock_held(slug):
            break
        if time.monotonic() >= deadline:
            print(f"错误：session 存在但 runner 未取得锁：{session}；请检查终端。", file=sys.stderr)
            return 1
        time.sleep(0.1)
    if slug:
        print(f"已启动独立单题 runner：{slug}（{session}）")
    else:
        print(f"已启动重要猜想公平队列：{session}")
    print(f"查看实时输出：tmux attach -t {session}")
    print("退出查看但不中断：Ctrl-b，然后 d")
    if slug:
        print(f"安全停止：./tools/conjecture_queue.sh stop --slug {slug}")
    else:
        print("安全停止：./tools/conjecture_queue.sh stop")
    return 0


def stop_runner(args: argparse.Namespace) -> int:
    RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    if args.all:
        targets = [("公平队列", STOP_FILE)] + [
            (item["slug"], focus_stop_file(item["slug"]))
            for item in discover_items()
            if not item.get("invalid")
        ]
        for _, stop_file in targets:
            stop_file.write_text(f"requested_at={now_iso()}\n", encoding="utf-8")
        print("已请求停止全部 runner；各自会在当前 Codex 回合结束后退出。")
        return 0
    if args.slug:
        validate_slug(args.slug)
        stop_file = focus_stop_file(args.slug)
        label = f"单题 runner {args.slug}"
    else:
        stop_file = STOP_FILE
        label = "公平队列 runner"
    stop_file.write_text(f"requested_at={now_iso()}\n", encoding="utf-8")
    print(f"已请求停止{label}；它会在当前 Codex 回合结束后退出，不会强杀研究进程。")
    return 0


def show_status() -> int:
    config = load_runner_config()
    session = str(config["session_name"])
    tmux = shutil.which("tmux")
    running = False
    if tmux:
        running = (
            subprocess.run(
                [tmux, "has-session", "-t", session], capture_output=True, check=False
            ).returncode
            == 0
        )
    locked = runner_lock_held()
    if running:
        runner_status = f"running in tmux ({session})"
    elif locked:
        runner_status = "running in foreground or another supervisor"
    else:
        runner_status = f"not-running ({session})"
    print(f"runner: {runner_status}")
    print(f"stop-requested: {STOP_FILE.exists()}")
    focus_rows: list[str] = []
    for item in discover_items():
        if item.get("invalid"):
            continue
        slug = item["slug"]
        focus_session = focus_session_name(config, slug)
        in_tmux = bool(
            tmux
            and subprocess.run(
                [tmux, "has-session", "-t", focus_session],
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )
        locked = runner_lock_held(slug)
        if in_tmux or locked or focus_stop_file(slug).exists():
            where = f"tmux:{focus_session}" if in_tmux else "foreground"
            focus_rows.append(
                f"{slug} ({where}, running={locked}, "
                f"stop-requested={focus_stop_file(slug).exists()})"
            )
    print("focused-runners: " + ("; ".join(focus_rows) if focus_rows else "none"))
    list_items()
    return show_usage(argparse.Namespace(slug=None, json=False))


def show_progress(args: argparse.Namespace) -> int:
    reports = []
    for item in discover_items():
        if item.get("invalid") or (args.slug and item["slug"] != args.slug):
            continue
        project = project_dir(item["slug"])
        report = research_progress.summary(
            project, search_contract=item.get("search_contract", "either"),
            stagnation_limit=item.get("stagnation_rounds_before_blocked", 0),
        )
        report["slug"] = item["slug"]
        reports.append(report)
    if args.slug and not reports:
        print(f"错误：找不到题目 {args.slug}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(reports, ensure_ascii=False, indent=2))
        return 0
    print("研究进展：认证评估与作者自报调度分列；脚本不验证数学、不自动停止整题")
    for report in reports:
        latest = report["latest"] or {}
        verdict = research_progress.KINDS.get(latest.get("kind"), latest.get("status", "unknown"))
        if latest and not latest.get("prospective"):
            verdict += "（历史回看）"
        suggestion = report["decision"]
        print(f"{report['slug']}: {verdict} | {suggestion['action']} | "
              f"连续未缩小核心缺口={suggestion['no_frontier_rounds']}")
        print(f"  {suggestion['reason']}")
        signal = report.get('scheduling', {})
        if signal.get('action'):
            print(f"  自报调度（非认证）：{signal['action']} | {signal['reason']}")
        task_state = report.get('research_tasks', {})
        if task_state:
            totals = task_state['totals']
            current = task_state.get('active')
            print(f"  新协议执行步骤={totals['steps']}；作者报告达到任务验收={totals['acceptance_reported']}；"
                  f"路线结算={totals['routes_exhausted']}；未结任务={current['contract']['id'] if current else '无'}；非数学认证")
        if latest:
            print(f"  证据：{project_dir(report['slug']) / research_progress.DIRECTORY / latest['round_id']}")
        if args.slug:
            for row in report["rounds"][-args.history:]:
                print(f"  {row['round_id']}: {row['status']} / {row.get('kind')} / {row['reason']}")
    return 0


def watch_runner(args: argparse.Namespace) -> int:
    config = load_runner_config()
    session = (
        focus_session_name(config, args.slug)
        if args.slug
        else str(config["session_name"])
    )
    tmux = shutil.which("tmux")
    if not tmux:
        print("错误：PATH 中找不到 tmux。", file=sys.stderr)
        return 1
    exists = subprocess.run(
        [tmux, "has-session", "-t", session], capture_output=True, check=False
    )
    if exists.returncode != 0:
        print(f"错误：tmux session 不存在：{session}", file=sys.stderr)
        return 1
    return subprocess.run([tmux, "attach", "-t", session], check=False).returncode


def set_item_status(args: argparse.Namespace) -> int:
    validate_slug(args.slug)
    matching = [item for item in discover_items() if item["slug"] == args.slug]
    if not matching:
        print(f"错误：找不到题目 {args.slug}", file=sys.stderr)
        return 2
    ensure_project(matching[0])
    if args.status not in HUMAN_SETTABLE_STATUSES:
        print(f"错误：不允许人工设置状态 {args.status}", file=sys.stderr)
        return 2
    write_status(args.slug, args.status)
    print(f"{args.slug}: {args.status}")
    return 0


def show_usage(args: argparse.Namespace) -> int:
    rows = {}
    history = RUNTIME_ROOT / "history.jsonl"
    if history.is_file():
        with history.open(encoding="utf-8") as handle:
            for line in handle:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict) or not event.get("slug"):
                    continue
                slug = event["slug"]
                if args.slug and slug != args.slug:
                    continue
                row = rows.setdefault(slug, dict(rounds=0, measured=0, input_tokens=None,
                    output_tokens=None, cached_input_tokens=None, xhigh=None, reported_progress=None,
                    model_calls=None, duration_seconds=None, calls_recorded_rounds=0, timed_rounds=0))
                row["rounds"] += 1
                record = event.get("telemetry") or {}
                usage = record.get("usage") or {}
                for key, coverage in (("model_calls", "calls_recorded_rounds"), ("duration_seconds", "timed_rounds")):
                    if record.get(key) is not None:
                        row[key] = (row[key] or 0) + record[key]
                        row[coverage] += 1
                row["measured"] += int(bool(usage.get("complete")))
                if record.get("reasoning_effort"):
                    row["xhigh"] = (row["xhigh"] or 0) + int(record["reasoning_effort"] == "xhigh")
                for key in ("input_tokens", "output_tokens", "cached_input_tokens"):
                    if usage.get(key) is not None:
                        row[key] = (row[key] or 0) + usage[key]
                if record.get("result"):
                    row["reported_progress"] = (row["reported_progress"] or 0) + int(record["result"]["result_class"] == "progress")
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        print("usage: historical missing telemetry is unknown; progress is self-reported, not verified")
        print("slug  rounds  measured  calls  seconds  input  cached  output  xhigh  reported-progress")
        for slug, row in sorted(rows.items()):
            values = [str(row[k]) for k in ("rounds", "measured")]
            values += [str(row[k]) if row[k] is not None else "?" for k in
                       ("model_calls", "duration_seconds", "input_tokens", "cached_input_tokens", "output_tokens", "xhigh", "reported_progress")]
            print(slug + "  " + "  ".join(values))
    return 0


def call_overrides(args: argparse.Namespace) -> dict:
    return {key: getattr(args, key) for key in ('model', 'reasoning_effort', 'context_strategy')
            if getattr(args, key, None) is not None}


def preview_packet(args: argparse.Namespace) -> int:
    items = [i for i in discover_items() if i["slug"] == args.slug and not i.get("invalid")]
    if not items:
        raise ValueError("unknown item")
    item = items[0]
    project = project_dir(args.slug)
    config = runtime.phase_config({**load_runner_config(), "call_overrides": call_overrides(args)}, item)
    mode = effective_information_mode(item, config)
    if mode == "mixed-isolated":
        raise ValueError("mixed-isolated uses the compatibility lane protocol; packet preview is for ordinary rounds")
    previous = research_progress.summary(project) if project.is_dir() else None
    if previous and research_progress.scheduling_decision(previous).get('action') == 'certify':
        config = runtime.phase_config(config, item, phase='critical-audit')
    config['context_strategy'] = research_context(config, item, mode, previous, project)
    initial = current_state_template(item, migration_status='complete') if not project.exists() else None
    text, metadata = runtime.compile_packet(ROOT, project, effective_problem(item["dir"]), config, item, mode,
                                            initial_state=initial)
    print(text if args.content else json.dumps(metadata, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="重要猜想 Codex 长跑队列")
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add", help="建立一个老师填写的猜想条目")
    add.add_argument("slug")
    add.add_argument("title", nargs="?")
    sub.add_parser("list", help="列出全部猜想及状态")
    doctor_parser = sub.add_parser("doctor", help="只读健康检查")
    doctor_parser.add_argument("--slug", help="只检查指定题目及其运行依赖")
    state_init = sub.add_parser(
        "state-init", help=f"为已有项目补建 {CURRENT_STATE_NAME}，不覆盖现有文件"
    )
    state_init.add_argument("--slug", help="只处理指定题目；默认处理全部已有项目")
    state_audit = sub.add_parser(
        "state-audit", help=f"检查 {CURRENT_STATE_NAME} 的结构和大小"
    )
    state_audit.add_argument("--slug", help="只检查指定题目；默认检查全部已有项目")
    run = sub.add_parser("run", help="前台运行队列")
    run.add_argument("--once", action="store_true", help="只运行一个研究回合")
    run.add_argument("--dry-run", action="store_true", help="只展示下一回合，不调用 Codex")
    run.add_argument("--slug", help="只调度指定题目")
    start = sub.add_parser("start", help="在 tmux 中后台启动")
    start.add_argument("--slug", help="启动固定题目的独立 tmux runner")
    stop = sub.add_parser("stop", help="在当前回合结束后安全停止")
    stop_group = stop.add_mutually_exclusive_group()
    stop_group.add_argument("--slug", help="只停止指定单题 runner")
    stop_group.add_argument("--all", action="store_true", help="停止公平队列和全部单题 runner")
    sub.add_parser("status", help="显示 runner 和题目状态")
    usage = sub.add_parser("usage", help="显示已记录回合的用量，缺失数据保持未知")
    usage.add_argument("--slug")
    usage.add_argument("--json", action="store_true")
    claim = sub.add_parser("claim", help="查找声明及其原始哈希证据")
    claim.add_argument("--slug", required=True)
    claim.add_argument("id")
    packet = sub.add_parser("packet", help="只读预览研究包，不调用模型或写项目")
    packet.add_argument("--slug", required=True)
    packet.add_argument("--content", action="store_true")
    context_aliases = dict.fromkeys(
        ("重新想", "换个思路", "不要受之前路线限制", "从原问题重新开始", "这些内容一直在重复"), "independent")
    for command in (run, start, packet):
        command.add_argument("--model")
        command.add_argument("--effort", dest="reasoning_effort", help="reasoning effort supported by the selected backend")
        command.add_argument("--context", dest="context_strategy", choices=("continue", "independent", "auto"),
                             type=lambda s: context_aliases.get(s, s))
    progress = sub.add_parser("progress", help="比较核心缺口与证据，给出继续或换路线建议")
    progress.add_argument("--slug", help="只查看一个题目")
    progress.add_argument("--json", action="store_true", help="输出完整评估数据")
    progress.add_argument("--history", type=int, choices=range(1, 51), default=5)
    watch = sub.add_parser("watch", help="进入队列的 tmux 实时终端")
    watch.add_argument("--slug", help="进入指定单题 runner 的 tmux")
    set_status = sub.add_parser("set-status", help="人工改变题目状态")
    set_status.add_argument("slug")
    set_status.add_argument("status", choices=sorted(HUMAN_SETTABLE_STATUSES))
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "add":
            return add_item(args)
        if args.command == "list":
            return list_items()
        if args.command == "doctor":
            return doctor(args.slug)
        if args.command == "state-init":
            return initialize_project_states(args)
        if args.command == "state-audit":
            return audit_project_states(args)
        if args.command == "run":
            return run_loop(args)
        if args.command == "start":
            return start_runner(args)
        if args.command == "stop":
            return stop_runner(args)
        if args.command == "status":
            return show_status()
        if args.command == "usage":
            return show_usage(args)
        if args.command == "claim":
            item = selected_state_items(args.slug)[0]
            mode = effective_information_mode(item, load_runner_config())
            # A standalone lookup cannot assume the connected lane's permission.
            claim, slices = runtime.recover_claim(project_dir(args.slug), args.id,
                'connected' if mode == 'connected' else 'offline')
            print(json.dumps({'claim': claim, 'evidence': slices}, ensure_ascii=False, indent=2))
            return 0
        if args.command == "packet":
            return preview_packet(args)
        if args.command == "progress":
            return show_progress(args)
        if args.command == "watch":
            return watch_runner(args)
        if args.command == "set-status":
            return set_item_status(args)
    except (OSError, RuntimeError, ValueError, tomllib.TOMLDecodeError) as exc:
        if args.command == "run" and not args.dry_run:
            # Startup can fail before a model event log exists. Preserve its
            # cause even after the tmux session disappears; do not alter quota
            # or mathematical holds from an infrastructure exception.
            slug = getattr(args, "slug", None) or "fair-queue"
            try:
                validate_slug(slug)
                directory = RUNTIME_ROOT / "logs" / slug
                directory.mkdir(parents=True, exist_ok=True)
                with (directory / "runner-errors.jsonl").open("a", encoding="utf-8") as log:
                    log.write(json.dumps({"at": now_iso(), "type": type(exc).__name__,
                                          "error": str(exc)}, ensure_ascii=False) + "\n")
            except (OSError, ValueError):
                pass
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
