import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from session_bridge.backend import APIError
from session_bridge import native


class FolderPickerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name).resolve() / '项目 "中文"; $(test)'
        self.folder.mkdir()
        platform = patch('session_bridge.native.sys.platform', 'darwin')
        platform.start()
        self.addCleanup(platform.stop)
        runner = patch('session_bridge.native.subprocess.run')
        self.run = runner.start()
        self.addCleanup(runner.stop)

    def result(self, path):
        self.run.return_value = SimpleNamespace(returncode=0, stdout=json.dumps({'path': path}), stderr='')

    def test_selection_preserves_unicode_and_passes_path_as_data(self):
        self.result(str(self.folder))
        self.assertEqual(native.choose_project_folder(str(self.folder)),
                         {'path': str(self.folder), 'cancelled': False})
        command = self.run.call_args.args[0]
        self.assertEqual(command[-1], str(self.folder))
        self.assertNotIn(str(self.folder), command[-2])
        self.assertFalse(self.run.call_args.kwargs.get('shell', False))

    def test_cancel_does_not_choose_a_folder(self):
        self.result(None)
        self.assertEqual(native.choose_project_folder(), {'path': None, 'cancelled': True})

    def test_missing_initial_folder_starts_at_existing_parent(self):
        self.result(None)
        native.choose_project_folder(str(self.folder / 'removed' / 'nested'))
        self.assertEqual(self.run.call_args.args[0][-1], str(self.folder))

    def test_rejects_invalid_path_arguments_before_opening_window(self):
        for value in ('relative/path', 123, [], {'path': '/tmp'}, '\0'):
            with self.subTest(value=value), self.assertRaises(APIError) as ctx:
                native.choose_project_folder(value)
            self.assertEqual(ctx.exception.code, 'invalid_argument')
        self.run.assert_not_called()

    def test_single_dialog_and_lock_released_after_timeout(self):
        native._picker_lock.acquire()
        try:
            with self.assertRaises(APIError) as ctx:
                native.choose_project_folder()
            self.assertEqual(ctx.exception.code, 'folder_picker_busy')
            self.run.assert_not_called()
        finally:
            native._picker_lock.release()
        self.run.side_effect = subprocess.TimeoutExpired('osascript', 300)
        with self.assertRaises(APIError) as ctx:
            native.choose_project_folder()
        self.assertEqual(ctx.exception.code, 'folder_picker_timeout')
        self.assertFalse(native._picker_lock.locked())

    def test_launch_failure_and_malformed_result_release_dialog_lock(self):
        for result in (SimpleNamespace(returncode=1, stdout='', stderr='private details'),
                       SimpleNamespace(returncode=0, stdout='bad json', stderr='')):
            self.run.return_value = result
            with self.assertRaises(APIError) as ctx:
                native.choose_project_folder()
            self.assertEqual(ctx.exception.code, 'folder_picker_failed')
            self.assertNotIn('private details', str(ctx.exception))
            self.assertFalse(native._picker_lock.locked())

    def test_selected_file_or_removed_folder_is_rejected(self):
        file = self.folder / 'file.txt'
        file.write_text('test')
        for path in (file, self.folder / 'missing'):
            self.result(str(path))
            with self.assertRaises(APIError) as ctx:
                native.choose_project_folder()
            self.assertEqual(ctx.exception.code, 'folder_unavailable')

    def test_other_platform_can_use_manual_input(self):
        with patch('session_bridge.native.sys.platform', 'linux'), self.assertRaises(APIError) as ctx:
            native.choose_project_folder()
        self.assertEqual(ctx.exception.code, 'unsupported_platform')
        self.run.assert_not_called()

    def test_reveal_passes_selected_path_as_argument_without_shell(self):
        native.reveal_project_file(str(self.folder))
        self.run.assert_called_once_with(['/usr/bin/open', '-R', str(self.folder)], check=True, capture_output=True, timeout=10)

    def test_reveal_rejects_missing_file_before_launch(self):
        with self.assertRaises(APIError):
            native.reveal_project_file(str(self.folder / 'missing'))
        self.run.assert_not_called()
