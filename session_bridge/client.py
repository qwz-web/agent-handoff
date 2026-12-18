"""Small HTTP client for a plugin or another local Python application."""
import json
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import uuid


class ClientError(Exception):
    def __init__(self, payload):
        self.payload = payload
        super().__init__(json.dumps(payload, ensure_ascii=False))


class BridgeClient:
    def __init__(self, connection_file):
        connection = json.loads(Path(connection_file).expanduser().read_text())
        self.base_url = connection['base_url']
        self.token = connection['token']

    def request(self, path, body=None):
        request = Request(self.base_url + path,
                          data=json.dumps(body, ensure_ascii=False).encode() if body is not None else None,
                          headers={'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json'})
        try:
            with urlopen(request, timeout=120) as response:
                return json.loads(response.read())
        except HTTPError as exc:
            raise ClientError(json.loads(exc.read())) from exc

    def sessions(self, project=None, vendor='both', scope='project'):
        query = {'vendor': vendor, 'scope': scope}
        if project is not None:
            query['project'] = project
        return self.request('/v1/sessions?' + urlencode(query))

    def bind(self, project, source_vendor, session_id, title=None):
        body = {'project': project, 'source_vendor': source_vendor, 'session_id': session_id}
        if title is not None:
            body['title'] = title
        return self.request('/v1/conversations', body)

    def relocate_project(self, current_path, previous_path, apply=False):
        return self.request('/v1/projects/relocations', {'current_path': current_path, 'previous_path': previous_path, 'apply': apply})

    def project_status(self, project):
        return self.request('/v1/projects/status?' + urlencode({'project': project}))

    def unlink_project(self, current_path, previous_path):
        return self.request('/v1/projects/unlink', {'current_path': current_path, 'previous_path': previous_path})

    def resolve_project_file(self, project, original_path):
        return self.request('/v1/projects/resolve-file', {'project': project, 'original_path': original_path})

    def continuation(self, project, original_cwd, source_vendor, session_id):
        from urllib.parse import quote
        return self.request('/v1/sessions/' + quote(source_vendor, safe='') + '/' + quote(session_id, safe='') + '/continuation',
                            {'project': project, 'original_cwd': original_cwd})

    def session_history(self, project, source_vendor, session_id, offset=0, limit=50, *, include_tools=False):
        from urllib.parse import quote
        path = '/v1/sessions/' + quote(source_vendor, safe='') + '/' + quote(session_id, safe='') + '/history'
        query = {'project': project, 'offset': offset, 'limit': limit}
        if include_tools:
            query['include_tools'] = 'true'
        return self.request(path + '?' + urlencode(query))

    def get(self, conversation_id):
        return self.request('/v1/conversations/' + conversation_id)

    def switch(self, conversation_id, target, expected_revision, request_id=None):
        return self.request('/v1/conversations/' + conversation_id + '/switch-jobs', {
            'target': target, 'expected_revision': expected_revision, 'request_id': request_id or str(uuid.uuid4())})

    def job(self, job_id):
        return self.request('/v1/jobs/' + job_id)

    def wait_job(self, job_id, timeout=310):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = self.job(job_id)
            if job['status'] == 'failed':
                raise ClientError(job['error'])
            if job['status'] == 'succeeded':
                return job['result']
            time.sleep(0.25)
        raise TimeoutError('切换任务仍未完成；可继续使用同一个 job_id 查询。')
