"""One loopback engine and two compatible releases of the selected checkout."""
import contextlib
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time


@contextlib.contextmanager
def sandbox(checkout):
    sys.path.insert(0, str(checkout / 'tests'))
    import _sandbox
    import test_handoff as handoff
    from test_peers import lmstudio_home, ps_row
    from localmodels import llmshare

    state = Path(_sandbox.BOX)
    model = 'test/family'
    gate = threading.Event()
    arrived = {}

    class Engine(handoff.Fake):
        def do_GET(self):
            data = json.dumps(dict(data=[dict(id=model, state='loaded', loaded_context_length=4096)])).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            text = body['messages'][-1]['content']
            key = text.splitlines()[0]
            arrived[key] = time.monotonic()
            if key == 'hold' and not gate.wait(90):
                self.send_error(504)
                return
            if body.get('stream'):
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                for delta, reason in [({'role': 'assistant'}, None), ({'content': 'OK'}, None), ({}, 'stop')]:
                    event = dict(choices=[dict(index=0, delta=delta, finish_reason=reason)])
                    self.wfile.write(b'data: ' + json.dumps(event).encode() + b'\n\n')
                    self.wfile.flush()
                    time.sleep(.03)
                self.wfile.write(b'data: [DONE]\n\n')
            else:
                time.sleep(.2)
                invoice = re.search(r'Invoice number: (\d+)', text)[1]
                message = dict(content=json.dumps(dict(invoice=invoice)))
                data = json.dumps(dict(choices=[dict(message=message, finish_reason='stop')])).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

    lms = lmstudio_home(str(state / 'lmstudio'), 'model: test/family\n')
    (state / 'lmstudio/ps.json').write_text(json.dumps([dict(ps_row(model, parallel=1), modelKey=model)]))
    (state / 'models.json').write_text(json.dumps(dict(families={model: dict(key=model, copies=1, parallel=1, context=4096, recycle=False)})))
    first = handoff.build(str(state), 'first')
    # Keep the staged copy beneath this fixture (build() normally stages beside state).
    staged = state / 'staged'
    from localmodels import cli, dash
    for rel in dash.deploy_files(first):
        dest = staged / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(first) / rel, dest)
    (staged / 'localmodels/qualification.txt').write_text('compatible release\n')
    second = cli.build_release(str(staged), str(state))
    (state / 'hub').symlink_to(first)
    port = int(os.environ['LOCALMODELS_PORT'])
    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Engine) as engine:
        threading.Thread(target=engine.serve_forever, daemon=True).start()
        env = dict(os.environ, LMS=lms, LMSTUDIO_URL=f'http://127.0.0.1:{engine.server_port}',
                   LOCALMODELS_NO_KEEPER='1', LOCALMODELS_PY=sys.executable,
                   LOCALMODELS_TIMINGS=json.dumps(dict(SOAK=.5, PROBATION=1)))
        with (state / 'gateway.log').open('w') as log:
            sup = subprocess.Popen([sys.executable, str(state / 'hub/bin/localmodels'), 'gateway'],
                                   cwd=state, env=env, stdout=log, stderr=log)
            try:
                if not handoff.wait_for(lambda: handoff.health(port).get('code') == Path(first).name and
                                        handoff.call(str(state), 'status').get('current') == Path(first).name, 40):
                    raise RuntimeError('sandbox supervisor did not start: ' + (state / 'gateway.log').read_text()[-1500:])

                deployment = {}
                def deploy(target):
                    result = handoff.call(str(state), 'deploy', release=Path(target).name)
                    if not result.get('ok') or not handoff.wait_for(lambda: handoff.health(port).get('code') == Path(target).name, 10):
                        raise RuntimeError(f'sandbox handoff failed: {result}')
                    deployment['end'] = time.monotonic()

                yield dict(url=llmshare.HUB, model=model, code=Path(first).name, gate=gate, arrived=arrived,
                           deploy=lambda: deploy(second), redeploy=lambda: deploy(first),
                           handoff_end=lambda: deployment['end'], inflight=llmshare.inflight, env=env,
                           cli=str(state / 'hub/bin/localmodels'))
            finally:
                gate.set()
                sup.terminate()
                sup.wait(20)
                engine.shutdown()
