"""安装固定版本的官方Codex二进制并校验npm完整性。@author wuyc"""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import tarfile
import urllib.request

arch = {'x86_64': 'x64', 'aarch64': 'arm64'}[platform.machine()]
version = '0.174.0'
url = f'https://registry.npmjs.org/@openai/codex/{version}-linux-{arch}'
with urllib.request.urlopen(url, timeout=90) as response:
    package = json.load(response)
with urllib.request.urlopen(package['dist']['tarball'], timeout=180) as response:
    data = response.read()
expected = package['dist']['integrity']
actual = 'sha512-' + base64.b64encode(hashlib.sha512(data).digest()).decode()
if actual != expected:
    raise SystemExit('Codex包完整性校验失败')
with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
    binary = next(m for m in archive.getmembers() if m.isfile() and m.name.rsplit('/', 1)[-1] == 'codex')
    target = Path('/usr/local/bin/codex')
    target.write_bytes(archive.extractfile(binary).read())
    os.chmod(target, 0o755)
print('Installed official Codex ' + version + ' linux-' + arch)
