#!/bin/sh
set -eu

project_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
uv_bin=$(command -v uv || true)
claude_bin=$(command -v claude || true)

if [ -z "$uv_bin" ]; then
    echo "错误：未找到 uv，请先安装：https://docs.astral.sh/uv/" >&2
    exit 1
fi
if [ -z "$claude_bin" ]; then
    echo "错误：未找到 Claude Code，请先安装：https://docs.anthropic.com/en/docs/claude-code/getting-started" >&2
    exit 1
fi

"$uv_bin" sync --directory "$project_dir"

if "$claude_bin" mcp get byr >/dev/null 2>&1; then
    echo "Claude Code 中已经存在名为 byr 的 MCP；未覆盖现有配置。" >&2
    echo "如需重装：claude mcp remove byr --scope user" >&2
    exit 1
fi

"$claude_bin" mcp add --scope user --transport stdio byr -- \
    "$uv_bin" run --directory "$project_dir" byr-mcp
"$claude_bin" mcp get byr

echo
echo "安装完成。打开 Claude Code 后运行 /mcp 可查看 byr，随后直接用自然语言检索北邮人论坛。"
