import argparse
import json
import os
from pathlib import Path
import sys

from .history import BridgeError, read_claude, read_codex_file
from .service import list_sessions, to_claude, to_codex


def parser():
    p = argparse.ArgumentParser(description='Codex ↔ Claude Code 本地历史转换（默认只预览；不调用模型）')
    sub = p.add_subparsers(dest='command', required=True)
    # Retired context-injection hook. Stale native configs may still call it;
    # it must exit silently rather than fail every prompt.
    hook = sub.add_parser('hook', help=argparse.SUPPRESS)
    hook.add_argument('--vendor')
    hook.add_argument('--connection')
    cleanup = sub.add_parser('remove-hooks', help='移除本 App 旧版写入的上下文接续钩子（默认只预览）')
    cleanup.add_argument('--codex-home', default=os.environ.get('CODEX_HOME', str(Path.home() / '.codex')))
    cleanup.add_argument('--claude-home', default=os.environ.get('CLAUDE_CONFIG_DIR', str(Path.home() / '.claude')))
    cleanup.add_argument('--backup-dir', default=str(Path(__file__).resolve().parent.parent / '.session-bridge/backend/hook-backups'))
    cleanup.add_argument('--apply', action='store_true', help='实际移除；先备份原文件')
    for name in ['serve', 'mcp']:
        backend = sub.add_parser(name, help='启动本地 HTTP 后端' if name == 'serve' else '启动 MCP stdio 插件接口')
        backend.add_argument('--state-dir', default=str(Path(__file__).resolve().parent.parent / '.session-bridge/backend'))
        backend.add_argument('--codex-home', default=os.environ.get('CODEX_HOME', str(Path.home() / '.codex')))
        backend.add_argument('--claude-home', default=os.environ.get('CLAUDE_CONFIG_DIR', str(Path.home() / '.claude')))
        backend.add_argument('--codex-bin', default='codex')
        backend.add_argument('--desktop', action='store_true', help='接力到 Claude 时通过 Desktop 链接打开目标会话')
        backend.add_argument('--cli-only', action='store_true', help='仅使用命令行会话，不打开桌面应用')
        backend.add_argument('--desktop-support', help='指定 Claude / Claude-3p 数据目录')
        if name == 'serve':
            backend.add_argument('--port', type=int, default=8765)
            backend.add_argument('--allow-origin', action='append', default=[], help='允许的前端 Origin（可重复）')
    sessions = sub.add_parser('sessions', help='列出指定项目的会话，供明确选择；不会自动合并')
    sessions.add_argument('--project')
    sessions.add_argument('--recent', action='store_true', help='跨项目查找最近会话，并识别服务启动来源对话')
    sessions.add_argument('--vendor', choices=['both', 'claude', 'codex'], default='both')
    sessions.add_argument('--codex-bin', default='codex')
    sessions.add_argument('--codex-home', default=os.environ.get('CODEX_HOME', str(Path.home() / '.codex')))
    sessions.add_argument('--claude-home', default=os.environ.get('CLAUDE_CONFIG_DIR', str(Path.home() / '.claude')))
    inspect = sub.add_parser('inspect', help='检查单个会话，输出摘要或统一格式')
    inspect.add_argument('--from', dest='vendor', choices=['codex', 'claude'], required=True)
    inspect.add_argument('--source', required=True)
    inspect.add_argument('--project', required=True)
    inspect.add_argument('--full', action='store_true', help='输出完整统一消息格式，含聊天内容')
    for command in ['to-claude', 'to-codex']:
        cmd = sub.add_parser(command)
        cmd.add_argument('--project', required=True)
        cmd.add_argument('--state-dir', help='本地归档/收据目录；默认 <project>/.session-bridge')
        cmd.add_argument('--codex-home', default=os.environ.get('CODEX_HOME', str(Path.home() / '.codex')))
        cmd.add_argument('--codex-bin', default='codex')
        cmd.add_argument('--apply', action='store_true', help='实际导入；未提供时只预览')
        if command == 'to-claude':
            source = cmd.add_mutually_exclusive_group(required=True)
            source.add_argument('--source', help='Codex rollout JSONL 或 thread/read JSON 文件')
            source.add_argument('--thread', help='通过官方接口加载 thread，包括分页历史（推荐）')
            cmd.add_argument('--claude-home', default=os.environ.get('CLAUDE_CONFIG_DIR', str(Path.home() / '.claude')))
            desktop = cmd.add_mutually_exclusive_group()
            desktop.add_argument('--desktop', action='store_true', help='同时注册到当前账户的 Claude Desktop Code 列表')
            desktop.add_argument('--desktop-template', help='明确指定本地 Desktop 会话卡片模板（高级/测试）')
            cmd.add_argument('--desktop-support', help='配合 --desktop 明确指定 Claude 或 Claude-3p 数据目录；默认自动识别')
        else:
            cmd.add_argument('--source', required=True, help='~/.claude/projects 中的 Claude Code JSONL')
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == 'hook':
            return 0
        if getattr(args, 'codex_bin', None):
            from .rpc import resolve_codex_bin
            args.codex_bin = resolve_codex_bin(args.codex_bin)
        if args.command == 'remove-hooks':
            from .legacy_hooks import remove
            print(json.dumps(remove(args.codex_home, args.claude_home, args.backup_dir, apply=args.apply),
                             ensure_ascii=False, indent=2))
            return 0
        if args.command in ('serve', 'mcp'):
            from .backend import Backend, BackendConfig
            config = BackendConfig(state_dir=Path(args.state_dir), codex_home=Path(args.codex_home),
                                   claude_home=Path(args.claude_home), codex_bin=args.codex_bin,
                                   codex_desktop=args.command == 'serve' and not args.cli_only,
                                   desktop_support=(args.desktop_support or 'auto')
                                   if not args.cli_only and (args.command == 'serve' or args.desktop or args.desktop_support) else None)
            backend = Backend(config)
            try:
                if args.command == 'serve':
                    from .http_server import serve
                    serve(backend, args.port, args.allow_origin)
                else:
                    from .mcp_server import serve
                    serve(backend)
            finally:
                backend.close()
            return 0
        elif args.command == 'sessions':
            value = list_sessions(project=args.project, vendor=args.vendor, binary=args.codex_bin,
                                  codex_home=args.codex_home, claude_home=args.claude_home, scope='recent' if args.recent else 'project')
        elif args.command == 'inspect':
            source = Path(args.source).expanduser()
            project = Path(args.project).expanduser()
            session = read_claude(source, project=project) if args.vendor == 'claude' else read_codex_file(source).check(project)
            value = session.to_dict()
            if not args.full:
                value['message_count'] = len(value.pop('messages'))
        else:
            common = dict(project=args.project, state_dir=args.state_dir or str(Path(args.project).expanduser() / '.session-bridge'),
                          codex_home=args.codex_home, binary=args.codex_bin, apply=args.apply)
            if args.command == 'to-claude':
                value = to_claude(**common, source=args.source, thread_id=args.thread, claude_home=args.claude_home,
                                  template=args.desktop_template,
                                  desktop_support=(args.desktop_support or 'auto') if args.desktop else None)
            else:
                value = to_codex(**common, source=args.source)
        print(json.dumps(value, ensure_ascii=False, indent=2))
        return 0
    except (BridgeError, OSError, ValueError, KeyError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
