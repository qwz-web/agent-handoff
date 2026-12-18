"""Local desktop actions invoked explicitly from the authenticated console."""
import json
from pathlib import Path
import subprocess
import sys
import threading

from .backend import APIError


_picker_lock = threading.Lock()
_FOLDER_PANEL = r'''
ObjC.import('AppKit');
function run(argv) {
    var app = $.NSApplication.sharedApplication;
    app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);
    var panel = $.NSOpenPanel.openPanel;
    panel.title = '选择项目文件夹';
    panel.message = '选择文件夹以查看对应的 Codex 与 Claude 对话。';
    panel.prompt = '选择文件夹';
    panel.canChooseFiles = false;
    panel.canChooseDirectories = true;
    panel.allowsMultipleSelection = false;
    panel.canCreateDirectories = false;
    panel.resolvesAliases = true;
    panel.directoryURL = $.NSURL.fileURLWithPath(argv[0]);
    app.activateIgnoringOtherApps(true);
    if (panel.runModal === $.NSModalResponseOK) {
        return JSON.stringify({path: ObjC.unwrap(panel.URL.path)});
    }
    return JSON.stringify({path: null});
}
'''


def choose_project_folder(initial_directory=None):
    if initial_directory is not None and (not isinstance(initial_directory, str)
                                          or '\0' in initial_directory
                                          or not Path(initial_directory).expanduser().is_absolute()):
        raise APIError('invalid_argument', 'initial_directory 必须是文件夹的绝对路径。')
    if sys.platform != 'darwin':
        raise APIError('unsupported_platform', '系统文件夹选择器目前支持 macOS，请使用手动输入路径。', 501)
    start = Path(initial_directory).expanduser().resolve() if initial_directory else Path.home()
    while not start.is_dir() and start.parent != start:
        start = start.parent
    if not _picker_lock.acquire(blocking=False):
        raise APIError('folder_picker_busy', '已有文件夹选择窗口打开，请先完成选择或取消。', 409)
    try:
        try:
            # Pass the path as an argument, never interpolate it into code.
            result = subprocess.run(['/usr/bin/osascript', '-l', 'JavaScript', '-e', _FOLDER_PANEL, str(start)],
                                    capture_output=True, text=True, timeout=300)
            if result.returncode:
                raise APIError('folder_picker_failed', '无法打开系统文件夹选择窗口，请使用手动输入路径。', 503)
            chosen = json.loads(result.stdout)['path']
            if chosen is None:
                return {'path': None, 'cancelled': True}
            if not isinstance(chosen, str) or not Path(chosen).is_absolute():
                raise ValueError('Invalid folder selection')
            folder = Path(chosen).resolve()
            if not folder.is_dir():
                raise APIError('folder_unavailable', '所选文件夹已不可用，请重新选择。', 422)
            return {'path': str(folder), 'cancelled': False}
        except subprocess.TimeoutExpired:
            raise APIError('folder_picker_timeout', '文件夹选择已超时，请重新打开选择窗口。', 408)
        except (OSError, ValueError, KeyError, TypeError):
            raise APIError('folder_picker_failed', '无法读取系统选择结果，请重试或手动输入路径。', 503)
    finally:
        _picker_lock.release()


def reveal_project_file(path):
    if sys.platform != 'darwin':
        raise APIError('unsupported_platform', '访达定位功能目前支持 macOS。', 501)
    target = Path(path)
    if not target.is_absolute() or not target.exists():
        raise APIError('file_unavailable', '当前项目中未找到对应文件。', 404)
    try:
        subprocess.run(['/usr/bin/open', '-R', str(target)], check=True, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        raise APIError('reveal_failed', '无法在访达中显示文件。', 503)
    return {'opened': True, 'path': str(target)}
