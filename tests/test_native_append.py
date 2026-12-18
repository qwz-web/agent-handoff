"""Native imported messages, distinct from model-only reference context."""
import copy
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from session_bridge import service
from session_bridge.backend import APIError, Backend, BackendConfig, NativeAdapter
from session_bridge.history import BridgeError, SessionBusy, encoded_project, read_claude
from session_bridge.rpc import AppServer
from session_bridge.sync_native import append_imported
from tests.test_bridge import claude_fixture, dump_lines
from tests.test_backend import BackendFixture


class NativeAppendTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        self.source = self.root / 'source.jsonl'
        self.rows = claude_fixture(self.project)
        dump_lines(self.source, self.rows)
        self.old_raw = self.source.read_bytes()
        self.old = read_claude(self.source)
        more = claude_fixture(self.project, self.rows[0]['sessionId'])
        more[0]['parentUuid'] = self.rows[-1]['uuid']
        more[0]['message']['content'] = '新的用户消息'
        more[1]['message']['content'] = [{'type': 'text', 'text': '新的助手消息'}]
        dump_lines(self.source, self.rows + more)
        self.raw = self.source.read_bytes()
        self.snapshot = (read_claude(self.source), self.raw, '.jsonl')
        self.code = self.root / '.codex'
        self.code.mkdir()
        self.ledger = self.code / 'external_agent_session_imports.json'
        self.ledger.write_text(json.dumps({'records': [{'source_path': str(self.source),
            'imported_thread_id': 'imported-thread', 'content_sha256': service.digest(self.old_raw)}]}))
        self.config = SimpleNamespace(codex_home=self.code, codex_bin='codex', state_dir=self.root/'state', env={})
        checkpoint=self.config.state_dir/'conversions/snapshots'/service.digest(self.old_raw)/'source.jsonl'
        checkpoint.parent.mkdir(parents=True)
        checkpoint.write_bytes(self.old_raw)
        self.adapter = SimpleNamespace(config=self.config)
        self.endpoint = {'vendor': 'claude', 'path': str(self.source), 'session_id': self.old.session_id}
        self.destination = {'vendor': 'codex', 'session_id': 'imported-thread'}

    def test_only_exact_mapping_and_append_prefix_use_official_importer(self):
        with patch('session_bridge.service.to_codex', return_value={'status': 'appended'}) as convert:
            result = append_imported(self.adapter, self.endpoint, self.destination, self.project,
                                     self.snapshot, (self.old, b'', '.json'))
        self.assertEqual(result['status'], 'appended')
        self.assertEqual(convert.call_args.kwargs['source'], self.source)
        self.assertEqual(convert.call_args.kwargs['expected_thread_id'], 'imported-thread')
        self.assertEqual(self.source.read_bytes(), self.raw)

    def test_unrelated_target_source_edit_and_ambiguous_mapping_are_not_appended(self):
        edited = copy.deepcopy(self.snapshot[0])
        edited.messages[0].text = '目标已有独立修改'
        with patch('session_bridge.service.to_codex') as convert:
            self.assertIsNone(append_imported(self.adapter, self.endpoint,
                {**self.destination, 'session_id': 'unrelated'}, self.project, self.snapshot, (self.old,b'','.json')))
            self.assertIsNone(append_imported(self.adapter, self.endpoint, self.destination,
                self.project, (edited,self.raw,'.jsonl'), (self.old,b'','.json')))
            data=json.loads(self.ledger.read_text())
            data['records'].append({**data['records'][0], 'imported_thread_id': 'another'})
            self.ledger.write_text(json.dumps(data))
            self.assertIsNone(append_imported(self.adapter, self.endpoint, self.destination,
                self.project, self.snapshot, (self.old,b'','.json')))
            convert.assert_not_called()

    def test_changed_source_and_busy_native_target_never_fall_back_to_write(self):
        with patch('session_bridge.service.to_codex', side_effect=SessionBusy('native writer is loaded')):
            with self.assertRaises(SessionBusy):
                append_imported(self.adapter,self.endpoint,self.destination,self.project,self.snapshot,(self.old,b'','.json'))
        self.source.write_bytes(self.raw+b'\n')
        with patch('session_bridge.service.to_codex') as convert:
            with self.assertRaises(SessionBusy):
                append_imported(self.adapter,self.endpoint,self.destination,self.project,self.snapshot,(self.old,b'','.json'))
            convert.assert_not_called()

    def test_expected_target_is_checked_before_any_native_rpc(self):
        with patch('session_bridge.service.AppServer') as rpc:
            with self.assertRaises(BridgeError):
                service.to_codex(source=self.source, project=self.project, state_dir=self.root/'state',
                    codex_home=self.code, apply=True, expected_thread_id='unrelated')
            rpc.assert_not_called()

    def test_corrupt_source_checkpoint_cannot_authorize_an_append(self):
        checkpoint=self.config.state_dir/'conversions/snapshots'/service.digest(self.old_raw)/'source.jsonl'
        checkpoint.write_bytes(self.old_raw+b'\n')
        with patch('session_bridge.service.to_codex') as convert:
            with self.assertRaises(BridgeError):
                append_imported(self.adapter,self.endpoint,self.destination,self.project,self.snapshot,(self.old,b'','.json'))
            convert.assert_not_called()

    def test_finished_sdk_source_is_readable_but_its_open_history_cannot_be_written(self):
        rows=[json.loads(line) for line in self.source.read_text().splitlines()]
        rows[-1]['message']['stop_reason']='end_turn'
        dump_lines(self.source,rows);os.utime(self.source,(time.time()-3,time.time()-3))
        config=BackendConfig(self.root/'backend',self.code,self.root/'.claude')
        registry=config.claude_home/'sessions'/'sdk.json';registry.parent.mkdir(parents=True)
        registry.write_text(json.dumps({'sessionId':self.old.session_id,'pid':os.getpid(),'entrypoint':'sdk-cli'}))
        native=NativeAdapter(config)
        native.check_ready(self.endpoint)
        snapshot=native.read(self.endpoint,self.project)
        with self.assertRaises(SessionBusy):
            native.rename(self.endpoint,self.project,'不得改写',snapshot)
        self.assertEqual(self.source.read_bytes(),snapshot[1])


class RetiredContextBindingTests(BackendFixture):
    def test_retired_context_binding_is_inert_and_not_reused(self):
        existing=self.switch(self.bind(),'claude')['conversation']
        retired={**existing,'live':{'enabled':True}}
        with self.backend.db() as db:
            db.execute('UPDATE conversations SET payload=? WHERE id=?',(json.dumps(retired),retired['id']))
        result=self.backend.sync_once(retired['id'])
        self.assertEqual(result['sync']['status'],'retired')
        self.assertEqual(result['endpoints'],existing['endpoints'])
        native=self.backend.bind(str(self.root),'codex','original')
        self.assertNotEqual(native['id'],retired['id'])
        with self.assertRaises(APIError):
            self.backend.switch(retired['id'],'codex',retired['revision'],'retired-switch')


@unittest.skipUnless(os.environ.get('SESSION_BRIDGE_INTEGRATION') == '1', 'set SESSION_BRIDGE_INTEGRATION=1 for native append')
class NativeAppendIntegration(unittest.TestCase):
    def test_auto_sync_preserves_imported_id_and_waits_for_loaded_writer(self):
        work = Path(__file__).resolve().parents[1] / 'work/native-visible'
        work.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=work, prefix='auto-append-') as temp:
            root=Path(temp).resolve(); project=root/'project'; project.mkdir()
            code=root/'.codex'; code.mkdir(); claude=root/'.claude'
            env={k:v for k,v in os.environ.items() if not k.startswith(('OPENAI_','ANTHROPIC_','CODEX_','CLAUDE_'))}
            env.update(HOME=str(root), USERPROFILE=str(root), CODEX_HOME=str(code))
            binary=shutil.which('codex')
            rows=claude_fixture(project)
            rows[0]['message']['content']=[{'type':'text','text':'FIRST_BLOCK'},{'type':'text','text':'SECOND_BLOCK'}]
            rows.append({'type':'custom-title','sessionId':rows[0]['sessionId'],'customTitle':'Native append test'})
            for row in rows:row['timestamp']=datetime.now(timezone.utc).isoformat()
            source=claude/'projects'/encoded_project(project)/(rows[0]['sessionId']+'.jsonl')
            dump_lines(source,rows);os.utime(source,(time.time()-3,time.time()-3))
            first=service.to_codex(source=source,project=project,state_dir=root/'seed',
                codex_home=code,binary=binary,env=env,apply=True)
            tid=first['target_session_id']
            with AppServer(binary,code,env=env,timeout=15) as rpc:
                rpc.call('thread/name/set',{'threadId':tid,'name':'Native append test'})
            backend=Backend(BackendConfig(root/'backend',code,claude,binary,env=env))
            try:
                binding=backend.bind(str(project),'claude',rows[0]['sessionId'])
                binding=backend.switch(binding['id'],'codex',binding['revision'],'first-native')['conversation']
                self.assertEqual(binding['endpoints']['codex']['session_id'],tid)
                self.assertNotEqual(read_claude(source).messages[0].text,
                    backend.session_history(str(project),'codex',tid)['history']['messages'][0]['text'])
                original_revision=binding['revision']
                with AppServer(binary,code,env=env,timeout=15) as loaded:
                    loaded.call('thread/resume',{'threadId':tid})
                    more=claude_fixture(project,rows[0]['sessionId'])
                    more[0]['parentUuid']=rows[1]['uuid']
                    more[0]['message']['content']='APPENDED_NATIVE_USER_713'
                    more[1]['message']['content']=[{'type':'text','text':'APPENDED_NATIVE_ASSISTANT_914'}]
                    for row in more:row['timestamp']=datetime.now(timezone.utc).isoformat()
                    dump_lines(source,rows+more);os.utime(source,(time.time()-3,time.time()-3))
                    source_bytes=source.read_bytes()
                    self.assertEqual(backend.sync_once(binding['id'])['sync']['status'],'pending')
                    waiting=backend.sync_once(binding['id'])
                    self.assertEqual(waiting['sync']['status'],'waiting',str(waiting['sync']))
                    self.assertEqual(waiting['endpoints']['codex']['session_id'],tid)
                    self.assertEqual(len(loaded.read_thread(tid)['turns']),1)
                result=backend.sync_once(binding['id'])
                self.assertEqual(result['sync']['status'],'synced',str(result['sync']))
                self.assertTrue(result['sync']['last_transfer']['in_place'])
                self.assertEqual(result['endpoints']['codex']['session_id'],tid)
                self.assertEqual(result['revision'],original_revision+1)
                self.assertFalse(result.get('endpoint_history'))
                with AppServer(binary,code,env=env,timeout=15) as rpc:
                    native=rpc.read_thread(tid)
                    self.assertEqual(sum(i['type']=='userMessage' for t in native['turns'] for i in t['items']),2)
                    self.assertEqual(sum(i.get('text')=='APPENDED_NATIVE_ASSISTANT_914' for t in native['turns'] for i in t['items']),1)
                self.assertEqual(backend.session_history(str(project),'codex',tid)['total'],4)
                for _ in range(2):
                    retry=backend.sync_once(binding['id'])
                    self.assertEqual(retry['revision'],result['revision'])
                    self.assertEqual(retry['sync']['status'],'synced')
                self.assertEqual(source.read_bytes(),source_bytes)
                self.assertEqual(backend.session_history(str(project),'codex',tid)['total'],4)
            finally:
                backend.close()
