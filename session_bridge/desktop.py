"""Open native sessions in the corresponding macOS desktop apps.

Desktop caches its session list in memory, so a card written to its data directory
while it runs can be overwritten. `claude://resume?session=<id>` asks the running
app to adopt the transcript itself (it writes the card and opens the session), so
Claude Desktop never has to be quit.
"""
import json
from pathlib import Path
import subprocess
import sys
import time
from uuid import UUID

from . import service
from .history import BridgeError, SessionBusy, read_claude
from .sync_native import claude_cards

APP = Path('/Applications/Claude.app')
CODEX_BUNDLE_ID = 'com.openai.codex'


def open_codex_thread(link):
    subprocess.run(['/usr/bin/open', '-b', CODEX_BUNDLE_ID, link], check=True, capture_output=True, timeout=10)


def open_codex_session(config, session_id, *, opener=open_codex_thread):
    result = {'session_id': session_id}
    if not config.codex_desktop or sys.platform != 'darwin':
        return {**result, 'status': 'disabled', 'message': '可在终端继续 Codex 会话。'}
    if config.codex_home != (Path.home() / '.codex').resolve():
        return {**result, 'status': 'disabled', 'message': '此会话使用独立的 Codex 数据目录，请在对应环境的终端继续。'}
    try:
        thread_id = str(UUID(session_id))
    except ValueError:
        return {**result, 'status': 'error', 'message': '无法识别 Codex 会话 ID，请使用终端接续命令。'}
    link = 'codex://threads/' + thread_id
    try:
        opener(link)
    except (OSError, subprocess.SubprocessError):
        return {**result, 'status': 'error', 'message': '无法通过链接打开 Codex 桌面，可用终端接续命令继续。'}
    return {**result, 'link': link, 'status': 'requested', 'message': '已请求 Codex 桌面打开目标会话。'}


def resume_link(session_id):
    return 'claude://resume?session=' + session_id


def open_resume(session_id):
    # Name the app: another bundle (e.g. a backup copy) may claim claude:// too.
    argv = ['/usr/bin/open'] + (['-a', str(APP)] if APP.is_dir() else []) + [resume_link(session_id)]
    subprocess.run(argv, check=True, capture_output=True, timeout=15)


def registration(config, endpoint, project, *, open_app=False, opener=open_resume):
    result = {'session_id': endpoint['session_id'], 'link': resume_link(endpoint['session_id'])}
    if not config.desktop_support:
        return {**result, 'status': 'disabled', 'message': '仅准备 Claude Code 命令行会话，未启用 Desktop 列表。'}
    receipt = config.state_dir / 'desktop-registration' / (endpoint['session_id'] + '.json')
    try:
        cards = claude_cards(config, endpoint, project)
        if cards and not open_app:
            return {**result, 'status': 'registered', 'card_path': str(cards[0][0]),
                    'message': '已在 Claude Desktop 的 Code 会话列表中。'}
        # Desktop resolves the id against its own ~/.claude, not ours.
        if config.claude_home != (Path.home() / '.claude').resolve():
            return {**result, 'status': 'disabled', 'message': 'Claude 数据目录不是当前用户的 ~/.claude，Desktop 无法导入。'}
        if sys.platform != 'darwin':
            return {**result, 'status': 'disabled', 'message': 'Desktop 导入链接目前仅支持 macOS。'}
        path = Path(endpoint['path']).resolve()
        if not path.is_relative_to(config.claude_home / 'projects'):
            raise BridgeError('Claude 历史文件超出配置的数据目录。')
        session = read_claude(path, project=project)
        if session.session_id != endpoint['session_id']:
            raise BridgeError('Desktop 导入的历史会话 ID 不一致。')
        result['title'] = session.title
        if open_app:
            opener(endpoint['session_id'])
            receipt.parent.mkdir(parents=True, exist_ok=True)
            service._replace_json(receipt, {**result, 'status': 'opening', 'at': time.time()})
            return {**result, 'status': 'opening' if not cards else 'registered',
                    **({'card_path': str(cards[0][0])} if cards else {}),
                    'message': '已在 Claude Desktop 打开这条会话，无需退出 Claude。' if cards else
                               '已请求 Claude Desktop 导入并打开这条会话，无需退出 Claude。'}
        if receipt.is_file() and time.time() - json.loads(receipt.read_text()).get('at', 0) < 60:
            return {**result, 'status': 'opening', 'message': '等待 Claude Desktop 完成导入。'}
        return {**result, 'status': 'ready',
                'message': '历史已就绪。点击“在 Claude Desktop 打开”即可加入列表，无需退出 Claude。'}
    except SessionBusy as exc:
        return {**result, 'status': 'waiting', 'message': str(exc)}
    except subprocess.SubprocessError as exc:
        return {**result, 'status': 'error', 'message': '无法打开 Claude Desktop 导入链接：' + str(exc)}
    except (BridgeError, OSError, ValueError, KeyError) as exc:
        return {**result, 'status': 'error', 'message': 'Desktop 列表登记未完成：' + str(exc)}
