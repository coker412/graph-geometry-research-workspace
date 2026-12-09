#!/usr/bin/env bash
set -euo pipefail

WORKSPACE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
PYTHON_BIN="${PYTHON_BIN:-python3}"
verification_mode="workspace"

if [[ $# -gt 1 ]] || { [[ $# -eq 1 ]] && \
  [[ "$1" != "--distribution" ]] && [[ "$1" != "--public-source" ]]; }; then
  echo "用法：./tools/verify_teacher_framework.sh [--distribution|--public-source]" >&2
  exit 2
fi
if [[ $# -eq 1 ]] && [[ "$1" == "--distribution" ]]; then
  verification_mode="distribution"
elif [[ $# -eq 1 ]] && [[ "$1" == "--public-source" ]]; then
  verification_mode="public-source"
fi

public_skill_files=(
  ".agents/skills/math-paper-writing/scripts/pdf_pages.py"
  ".agents/skills/math-paper-writing/scripts/check_tex_log.py"
  ".agents/skills/math-paper-study-guide/scripts/pdf_pages.py"
  ".agents/skills/math-paper-study-guide/scripts/check_tex_log.py"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/LICENSE"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/SKILL.md"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/UPSTREAM.json"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/references/workflow.en.md"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/skills/lieflat-less-ai-tone/SKILL.md"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/README.md"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/en/README.md"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/en/Writing-DNA.md"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/en/_meta/example.schema.json"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/en/cognitive-framework.md"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/en/language-dna.md"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/en/raw/.gitkeep"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/en/structure-patterns.md"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/en/visual-style-guide.md"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/zh/README.md"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/zh/Writing-DNA.md"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/zh/_meta/example.schema.json"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/zh/raw/.gitkeep"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/zh/写作视角与认知框架.md"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/zh/文章结构模板.md"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/zh/视觉风格指南.md"
  ".agents/skills/math-paper-writing/assets/writing-dna-skill/templates/author-corpus/zh/语言DNA.md"
  ".agents/skills/math-paper-writing/references/profile-tao.md"
  ".agents/skills/math-paper-writing/references/profiles/tao/Writing-DNA.md"
  ".agents/skills/math-paper-writing/references/profiles/tao/cognitive-framework.md"
  ".agents/skills/math-paper-writing/references/profiles/tao/language-dna.md"
  ".agents/skills/math-paper-writing/references/profiles/tao/sources.json"
  ".agents/skills/math-paper-writing/references/profiles/tao/statistics.json"
  ".agents/skills/math-paper-writing/references/profiles/tao/structure-patterns.md"
  ".agents/skills/math-paper-writing/references/profiles/tao/visual-style-guide.md"
  ".agents/skills/math-paper-writing/references/delivery-checks.md"
  ".agents/skills/math-paper-study-guide/SKILL.md"
  ".agents/skills/math-paper-study-guide/agents/openai.yaml"
  ".agents/skills/math-paper-study-guide/assets/main-study-zh-template.tex"
  ".agents/skills/math-paper-study-guide/references/chinese-study-edition-method.md"
  ".agents/skills/math-paper-writing/SKILL.md"
  ".agents/skills/math-paper-writing/agents/openai.yaml"
  ".agents/skills/math-paper-writing/references/evaluation-baseline.md"
  ".agents/skills/math-paper-writing/references/evaluation-suite.md"
  ".agents/skills/math-paper-writing/references/exposition-and-structure.md"
  ".agents/skills/math-paper-writing/references/figures-tables-and-diagrams.md"
  ".agents/skills/math-paper-writing/references/humanizer-interface.md"
  ".agents/skills/math-paper-writing/references/latex-and-bilingual-writing.md"
  ".agents/skills/math-paper-writing/references/mathematical-integrity.md"
  ".agents/skills/math-paper-writing/references/sources.md"
  ".agents/skills/math-paper-writing/references/submission-and-peer-review.md"
  ".agents/skills/math-paper-writing/references/voice-and-genre.md"
  ".agents/skills/math-paper-writing/scripts/check_skill_resources.py"
  ".agents/skills/math-paper-study-guide/LICENSE"
  ".agents/skills/math-paper-study-guide/references/mathematics-education-psychology.md"
  ".agents/skills/math-paper-writing/LICENSE"
  ".agents/skills/math-paper-writing/licenses/anti-defensive-MIT.txt"
  ".agents/skills/math-paper-writing/licenses/writing-dna-MIT.txt"
  ".agents/skills/math-paper-writing/references/anti-defensive-interface.md"
  ".agents/skills/math-paper-writing/references/author-models.md"
  ".agents/skills/math-paper-writing/references/field-profiles.md"
  ".agents/skills/math-paper-writing/references/profile-applications.md"
  ".agents/skills/math-paper-writing/references/profile-evans.md"
  ".agents/skills/math-paper-writing/references/profile-milnor.md"
  ".agents/skills/math-paper-writing/references/profile-mumford.md"
  ".agents/skills/math-paper-writing/references/profile-stanley.md"
  ".agents/skills/math-paper-writing/references/profiles/evans/Writing-DNA.md"
  ".agents/skills/math-paper-writing/references/profiles/evans/cognitive-framework.md"
  ".agents/skills/math-paper-writing/references/profiles/evans/language-dna.md"
  ".agents/skills/math-paper-writing/references/profiles/evans/structure-patterns.md"
  ".agents/skills/math-paper-writing/references/profiles/evans/visual-style-guide.md"
  ".agents/skills/math-paper-writing/references/profiles/milnor/Writing-DNA.md"
  ".agents/skills/math-paper-writing/references/profiles/milnor/cognitive-framework.md"
  ".agents/skills/math-paper-writing/references/profiles/milnor/language-dna.md"
  ".agents/skills/math-paper-writing/references/profiles/milnor/structure-patterns.md"
  ".agents/skills/math-paper-writing/references/profiles/milnor/visual-style-guide.md"
  ".agents/skills/math-paper-writing/references/profiles/mumford/Writing-DNA.md"
  ".agents/skills/math-paper-writing/references/profiles/mumford/cognitive-framework.md"
  ".agents/skills/math-paper-writing/references/profiles/mumford/language-dna.md"
  ".agents/skills/math-paper-writing/references/profiles/mumford/structure-patterns.md"
  ".agents/skills/math-paper-writing/references/profiles/mumford/visual-style-guide.md"
  ".agents/skills/math-paper-writing/references/profiles/stanley/Writing-DNA.md"
  ".agents/skills/math-paper-writing/references/profiles/stanley/cognitive-framework.md"
  ".agents/skills/math-paper-writing/references/profiles/stanley/language-dna.md"
  ".agents/skills/math-paper-writing/references/profiles/stanley/structure-patterns.md"
  ".agents/skills/math-paper-writing/references/profiles/stanley/visual-style-guide.md"
  ".agents/skills/math-paper-writing/references/style-distillation.md"
)

required_files=(
  "tools/tests/test_paper_tools.py"
  "tools/tests/writing-quality.md"
  "tools/tests/research-runtime-cases.zh-CN.md"
  "examples/math-paper-skills/01-conditional-abstract.md"
  "examples/math-paper-skills/02-proof-overview.md"
  "examples/math-paper-skills/03-hessian-study.md"
  "examples/math-paper-skills/04-selected-revisions.md"
  "examples/math-paper-skills/OPENAI-MATH-LICENSE"
  "examples/math-paper-skills/README.md"
  "examples/math-paper-skills/check_examples.py"
  "examples/math-paper-skills/sources.json"
  "tools/tests/test_setup.py"
  "agents/protocols/geometry-scope.md"
  "agents/protocols/cross-field.md"
  "agents/instructions/personal-research.md"
  "tools/research_tasks.py"
  "tools/tests/test_research_tasks.py"
  "${public_skill_files[@]}"
  "agents/core/research-core.md"
  "agents/core/queue-core.md"
  "agents/protocols/computation.md"
  "agents/protocols/counterexample-audit.md"
  "agents/protocols/escalation.md"
  "agents/protocols/explore.md"
  "agents/protocols/literature-check.md"
  "agents/protocols/multi-agent.md"
  "agents/protocols/proof-audit.md"
  "agents/protocols/round-result.md"
  "tools/research_runtime.py"
  "tools/research_progress.py"
  "tools/tests/test_research_runtime.py"
  "tools/tests/test_research_progress.py"

  "shared/runtime-v2-guide.md"
  "shared/research-progress-guide.md"
  "AGENTS.md"
  "LICENSE"
  "agents/instructions/research-workflow.md"
  "agents/instructions/queue-and-escalation.md"
  "agents/instructions/paper-writing.md"
  "README.md"
  "README.zh-CN.md"
  "TEACHER_FRAMEWORK_HANDOFF.md"
  "TEACHER_SETUP_README.md"
  "RETHLAS使用教程.md"
  "SETUP_AI_PROMPT.md"
  "TEACHER_QUEUE_QUICKSTART.md"
  "setup.sh"
  "queue.sh"
  ".gitignore"
  "problems/readme.md"
  "problems/important-conjectures/README.md"
  "problems/important-conjectures/runner.toml"
  "templates/important-conjecture/problem.md"
  "templates/important-conjecture/config.toml"
  "templates/blind-research-packet.md"
  "templates/project_template/CURRENT_STATE.md"
  "tools/conjecture_queue.py"
  "tools/conjecture_queue.sh"
  "tools/workspace_hygiene.py"
  "tools/project_state.py"
  "tools/update_manifest.py"
  "tools/tests/test_conjecture_queue.py"
  "tools/tests/test_workspace_hygiene.py"
  "tools/tests/test_project_state.py"
  "tools/tests/test_update_manifest.py"
  "tools/configure_teacher_workspace.sh"
  "tools/export_teacher_framework.sh"
  "tools/verify_teacher_framework.sh"
  "examples/tree-edge-count/README.md"
  "examples/tree-edge-count/problem.md"
  "examples/tree-edge-count/CURRENT_STATE.md"
  "examples/tree-edge-count/ideas.md"
  "examples/tree-edge-count/progress.md"
  "examples/tree-edge-count/research-tree.md"
  "examples/tree-edge-count/proof-map.md"
  "examples/tree-edge-count/verification-ledger.md"
  "examples/tree-edge-count/notes/proof.md"
)

failed=false
if [[ "$verification_mode" == "public-source" ]] && \
   [[ ! -f "$WORKSPACE_ROOT/.github/workflows/ci.yml" ]]; then
  echo "公开源码缺少：.github/workflows/ci.yml" >&2
  failed=true
fi
for relative in "${required_files[@]}"; do
  if [[ ! -f "$WORKSPACE_ROOT/$relative" ]]; then
    echo "缺少：$relative" >&2
    failed=true
  fi
done

required_dirs=(projects archive index library shared agents environments)
for relative in "${required_dirs[@]}"; do
  if [[ ! -d "$WORKSPACE_ROOT/$relative" ]]; then
    echo "缺少目录：$relative/" >&2
    failed=true
  fi
done

for forbidden in .git .codex .claude .vscode; do
  if [[ "$verification_mode" == "distribution" ]] && [[ -e "$WORKSPACE_ROOT/$forbidden" ]]; then
    echo "分发包不应包含：$forbidden" >&2
    failed=true
  fi
done

# The hidden skill directory is public source only for this explicit allowlist.
if [[ "$verification_mode" != "workspace" ]] && [[ -d "$WORKSPACE_ROOT/.agents" ]]; then
  while IFS= read -r path; do
    relative="${path#"$WORKSPACE_ROOT/"}"
    allowed=false
    for skill_file in "${public_skill_files[@]}"; do
      if [[ "$relative" == "$skill_file" ]] && [[ ! -L "$path" ]]; then
        allowed=true
        break
      fi
    done
    if [[ "$allowed" != true ]]; then
      echo "技能目录中发现未获准的文件或链接：$relative" >&2
      failed=true
    fi
  done < <(find "$WORKSPACE_ROOT/.agents" \( -type f -o -type l \) -print)
fi

if [[ "$verification_mode" != "workspace" ]]; then
  for data_dir in projects archive shared index library environments; do
    while IFS= read -r path; do
      relative_path="${path#"$WORKSPACE_ROOT/"}"
      if [[ "$relative_path" == "shared/runtime-v2-guide.md" || "$relative_path" == "shared/research-progress-guide.md" ]]; then
        continue
      fi
      if [[ "$(basename "$path")" != ".gitkeep" ]]; then
        echo "分发包数据目录中发现文件：${path#"$WORKSPACE_ROOT/"}" >&2
        failed=true
      fi
    done < <(find "$WORKSPACE_ROOT/$data_dir" -type f -print)
  done
fi

while IFS= read -r path; do
  echo "发现禁止的文件类型或秘密文件名：${path#"$WORKSPACE_ROOT/"}" >&2
  failed=true
done < <(
  find "$WORKSPACE_ROOT" -type f \
    -not -path "$WORKSPACE_ROOT/.git/*" \
    -not -path "$WORKSPACE_ROOT/exports/*" \
    \( -name '.env' -o -name '*.env' -o -name '*.pem' -o -name '*.key' \
       -o -name '*.p12' -o -name '*.pfx' -o -name '*.pdf' -o -name '*.zip' \
       -o -name '*.7z' -o -name '*.jsonl' -o -iname '*credential*' \
       -o -iname '*secret*' -o -iname '*token*' \) -print
)

secret_pattern='(OPENAI_API_KEY|ANTHROPIC_API_KEY|DANUS_CODEX_API_KEY|BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY)[[:space:]]*[=:]'
if command -v rg >/dev/null 2>&1; then
  if rg --hidden -n -I "$secret_pattern" "$WORKSPACE_ROOT" \
      -g '!.git/**' -g '!exports/**' \
      -g '!tools/verify_teacher_framework.sh' >/dev/null; then
    echo "发现疑似密钥赋值；请运行 rg 手工检查。" >&2
    failed=true
  fi
else
  if grep -R -I -E "$secret_pattern" "$WORKSPACE_ROOT" \
      --exclude-dir='.git' --exclude-dir='exports' \
      --exclude='verify_teacher_framework.sh' >/dev/null; then
    echo "发现疑似密钥赋值；请运行 grep 手工检查。" >&2
    failed=true
  fi
fi

if [[ "$verification_mode" != "workspace" ]] && [[ -f "$WORKSPACE_ROOT/MANIFEST.sha256" ]]; then
  if ! "$PYTHON_BIN" "$WORKSPACE_ROOT/tools/update_manifest.py" check; then
    echo "MANIFEST.sha256 校验失败。" >&2
    failed=true
  fi
fi

if [[ "$failed" == true ]]; then
  echo "框架检查失败。" >&2
  exit 1
fi

echo "框架检查通过。"
if [[ "$verification_mode" == "distribution" ]]; then
  echo "数据目录仅含占位文件与公开运行指南，未发现禁止目录、文件类型或常见密钥赋值。"
elif [[ "$verification_mode" == "public-source" ]]; then
  echo "公开源码边界通过：研究数据目录仅含占位文件与公开运行指南，清单与源码一致。"
fi
