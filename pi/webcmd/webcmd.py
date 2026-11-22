#!/usr/bin/env python3
import base64, json, subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PASS = open('/etc/webcmd.pass').read().strip()
EXPECTED = 'Basic ' + base64.b64encode(('yosef:' + PASS).encode()).decode()

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>laserpi command runner</title>
<style>body{font-family:monospace;background:#1e1e1e;color:#ddd;margin:16px}textarea{width:100%;height:120px;background:#111;color:#fff;font-family:monospace;font-size:14px}button{font-size:16px;padding:6px 18px;margin:8px 0}pre{white-space:pre-wrap;background:#111;padding:10px;min-height:200px}</style></head>
<body><h3>laserpi command runner</h3>
<textarea id="cmd" placeholder="type or paste a command"></textarea><br>
<button id="run">Run</button> <span id="status"></span>
<pre id="out"></pre>
<script>
document.getElementById('run').onclick = async () => {
  const cmd = document.getElementById('cmd').value;
  const st = document.getElementById('status'); const out = document.getElementById('out');
  st.textContent = 'running...'; out.textContent = '';
  try {
    const r = await fetch('/run', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({cmd: cmd})});
    const j = await r.json();
    st.textContent = 'finished, exit code ' + j.code; out.textContent = j.output;
  } catch (e) { st.textContent = 'error: ' + e; }
};
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def _auth(self):
        if self.headers.get('Authorization') == EXPECTED:
            return True
        self.send_response(401)
        self.send_header('WWW-Authenticate', 'Basic realm="laserpi"')
        self.end_headers()
        return False

    def _send(self, body, ctype):
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self._auth():
            self._send(PAGE.encode(), 'text/html; charset=utf-8')

    def do_POST(self):
        if not self._auth():
            return
        n = int(self.headers.get('Content-Length', 0))
        cmd = json.loads(self.rfile.read(n) or b'{}').get('cmd', '')
        try:
            p = subprocess.run(['bash', '-lc', cmd], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               timeout=1800, cwd='/home/yosef')
            res = {'code': p.returncode, 'output': p.stdout.decode(errors='replace')}
        except subprocess.TimeoutExpired as e:
            res = {'code': -1, 'output': (e.stdout or b'').decode(errors='replace') + '\n[stopped after 30 minutes]'}
        self._send(json.dumps(res).encode(), 'application/json')

ThreadingHTTPServer(('0.0.0.0', 8080), H).serve_forever()
