"""在既有澄策Compose上增量启用浏览器，先做私有备份，不改实盘开关。@author wuyc"""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess


def main():
    """只替换项目后端和新增浏览器服务；保留原有服务镜像及数据卷。@author wuyc"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--compose', type=Path, required=True)
    parser.add_argument('--backend-image', required=True)
    parser.add_argument('--browser-image', required=True)
    args = parser.parse_args()
    path = args.compose.resolve()
    command = ['docker', 'compose', '-f', str(path)]
    cfg = json.loads(subprocess.check_output(command + ['config', '--format', 'json']))
    if cfg.get('name') != 'quantdinger' or not all(s in cfg['services'] for s in ('backend', 'frontend', 'postgres')):
        raise ValueError('不是预期的澄策独立部署项目')
    if not args.backend_image.startswith('localhost/quantdinger-follow-backend:') or not args.browser_image.startswith('localhost/clearsignal-telegram-web:'):
        raise ValueError('只能使用已验证的本地项目镜像')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    backup = Path('/opt/quantdinger/backups') / ('web-' + stamp)
    backup.mkdir(parents=True, mode=0o700)
    for name in (path.name, '.env', 'backend.env'):
        source = path.parent / name
        if source.exists():
            shutil.copy2(source, backup / name)
            (backup / name).chmod(0o600)
    sqlite_name = 'follow-web-backup-' + stamp + '.sqlite3'
    code = "import sqlite3; a=sqlite3.connect('/app/data/follow-trading.sqlite3'); b=sqlite3.connect('/app/data/" + sqlite_name + "'); a.backup(b); b.close(); a.close()"
    subprocess.run(command + ['exec', '-T', 'backend', 'python', '-c', code], check=True)
    subprocess.run(command + ['cp', 'backend:/app/data/' + sqlite_name, str(backup / 'follow-trading.sqlite3')], check=True, capture_output=True)
    with (backup / 'postgres.dump').open('wb') as output:
        subprocess.run(command + ['exec', '-T', 'postgres', 'pg_dump', '-U', 'quantdinger', '-d', 'quantdinger', '-Fc'], stdout=output, check=True)
    for file in backup.iterdir():
        file.chmod(0o600)
    backend = cfg['services']['backend']
    backend['image'] = args.backend_image
    backend.setdefault('environment', {}).update(FOLLOW_WEB_BRIDGE_URL='http://telegram-web:8092',
                                               FOLLOW_WEB_BRIDGE_TOKEN_FILE='/run/telegram-web/token')
    volumes = backend.setdefault('volumes', [])
    if not any(v.get('target') == '/run/telegram-web' for v in volumes):
        volumes.append({'type': 'volume', 'source': 'telegram_web_auth', 'target': '/run/telegram-web', 'read_only': True})
    cfg['services']['telegram-web'] = {
        'image': args.browser_image, 'restart': 'unless-stopped',
        'environment': {'FOLLOW_WEB_BACKEND': 'http://backend:5000', 'FOLLOW_WEB_MAX_USERS': '2', 'TZ': 'Asia/Shanghai'},
        'volumes': [{'type': 'volume', 'source': 'telegram_web_profiles', 'target': '/telegram-web'},
                    {'type': 'volume', 'source': 'telegram_web_auth', 'target': '/run/telegram-web'}],
        'security_opt': ['no-new-privileges:true'], 'cap_drop': ['ALL'], 'pids_limit': 768,
        'mem_limit': '1800m', 'shm_size': '256m', 'networks': {'default': None}}
    for name in ('telegram_web_auth', 'telegram_web_profiles'):
        cfg.setdefault('volumes', {})[name] = {'name': 'quantdinger_' + name}
    staged = path.with_name('compose.web-staged.json')
    staged.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')
    staged.chmod(0o600)
    subprocess.run(['docker', 'compose', '-f', str(staged), 'config', '--quiet'], check=True)
    staged.replace(path)
    subprocess.run(command + ['up', '-d', '--no-deps', 'telegram-web', 'backend'], check=True)
    subprocess.run(command + ['restart', 'frontend'], check=True)
    print('Backup: ' + str(backup))
    print('Frontend and existing data preserved; live-trading flags unchanged.')


if __name__ == '__main__':
    main()
