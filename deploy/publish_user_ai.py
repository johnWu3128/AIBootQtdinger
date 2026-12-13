"""日本站增量发布：先离线回归、备份，再更换后端并校验。@author wuyc"""
import json
import argparse
from pathlib import Path
import shutil
import subprocess
import tarfile
import time
from datetime import datetime, timezone


def run(args, **kwargs):
    """失败即停止，不输出包含环境凭据的完整配置。@author wuyc"""
    return subprocess.run(args, check=True, **kwargs)


def main():
    """仅替换已确认的日本后端；不改动浏览器登录资料。@author wuyc"""
    parser = argparse.ArgumentParser()
    parser.add_argument('--expected-image', default='localhost/quantdinger-follow-backend:discovery-20261213T085240Z')
    args = parser.parse_args()
    assert subprocess.check_output(['hostname']).decode().strip() == 'ser764183291015'
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    stage = Path('/opt/quantdinger') / ('user-ai-' + stamp)
    stage.mkdir(mode=0o700)
    with tarfile.open('/tmp/clearsignal-user-ai.tar.gz') as archive:
        for member in archive.getmembers():
            target = (stage / member.name).resolve()
            if not target.is_relative_to(stage) or not member.isfile():
                raise ValueError('发布包包含非预期路径')
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as source, target.open('wb') as dest:
                shutil.copyfileobj(source, dest)
    compose = Path('/opt/quantdinger/current/compose.yml').resolve()
    cmd = ['docker', 'compose', '-f', str(compose)]
    cfg = json.loads(subprocess.check_output(cmd + ['config', '--format', 'json']))
    assert cfg['name'] == 'quantdinger'
    old_image = cfg['services']['backend']['image']
    assert old_image == args.expected_image
    browser_id = subprocess.check_output(cmd + ['ps', '-q', 'telegram-web']).strip()
    image = 'localhost/quantdinger-follow-backend:user-ai-' + stamp
    run(['docker', 'build', '-f', str(stage/'deploy/Dockerfile.user-ai-backend'), '-t', image,
         str(stage/'backend_api_python')], stdout=subprocess.DEVNULL)
    for pattern in ('test_binance_paper.py', 'test_rational_access.py', 'test_follow_trading.py', 'test_web_collector.py',
                    'test_sanma_semantics.py', 'test_history_replay.py', 'test_user_ai.py', 'test_ai_failover.py'):
        run(['docker', 'run', '--rm', '--network', 'none', '-e', 'SECRET_KEY=isolated-user-ai-regression-key',
             '-e', 'FOLLOW_WORKER_ENABLED=false', image, 'python', '-m', 'unittest', 'discover',
             '-s', 'tests', '-p', pattern])
    backup = Path('/opt/quantdinger/backups') / ('user-ai-' + stamp)
    backup.mkdir(mode=0o700)
    for name in ('compose.yml', '.env', 'backend.env'):
        if (compose.parent/name).exists():
            shutil.copy2(compose.parent/name, backup/name)
    # SQLite在线备份接口保证快照一致；不直接复制正在写入的主库。@author wuyc
    for name in ('follow-trading.sqlite3', 'binance-paper.sqlite3'):
        code = ('import pathlib,sqlite3; p=pathlib.Path("/app/data/'+name+'"); '
                'a=sqlite3.connect(p) if p.exists() else None; '
                'b=sqlite3.connect("/app/data/user-ai-backup-'+name+'") if a else None; '
                'a.backup(b) if a else None; b.close() if b else None; a.close() if a else None')
        run(cmd+['exec', '-T', 'backend', 'python', '-c', code])
        result = subprocess.run(cmd+['cp', 'backend:/app/data/user-ai-backup-'+name, str(backup/name)], capture_output=True)
        if name == 'follow-trading.sqlite3':
            assert result.returncode == 0
    with (backup/'postgres.dump').open('wb') as out:
        run(cmd+['exec', '-T', 'postgres', 'pg_dump', '-U', 'quantdinger', '-d', 'quantdinger', '-Fc'], stdout=out)
    for file in backup.iterdir():
        file.chmod(0o600)
    assert all((backup/name).stat().st_size > 0 for name in ('compose.yml', 'follow-trading.sqlite3', 'postgres.dump'))
    cfg['services']['backend']['image'] = image
    candidate = compose.with_name('compose.user-ai-staged.json')
    candidate.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')
    candidate.chmod(0o600)
    run(['docker', 'compose', '-f', str(candidate), 'config', '--quiet'])
    candidate.replace(compose)
    try:
        run(cmd+['up', '-d', '--no-deps', 'backend'])
        for _ in range(30):
            cid = subprocess.check_output(cmd+['ps', '-q', 'backend']).decode().strip()
            status = subprocess.check_output(['docker', 'inspect', '--format', '{{.State.Health.Status}}', cid]).decode().strip()
            if status == 'healthy':
                break
            time.sleep(2)
        else:
            raise RuntimeError('后端健康检查未通过')
        run(cmd+['exec', '-T', 'backend', 'python', '-c',
            "from dotenv import load_dotenv; load_dotenv('/app/.env', override=False); from app.services.user_ai import seed_existing_model; import json; print(json.dumps(seed_existing_model('jason3120')))"])
        run(cmd+['restart', 'frontend'])
        assert subprocess.check_output(cmd+['ps', '-q', 'telegram-web']).strip() == browser_id
    except Exception:
        shutil.copy2(backup/'compose.yml', compose)
        run(cmd+['up', '-d', '--no-deps', 'backend'])
        run(cmd+['restart', 'frontend'])
        raise
    report = {'image': image, 'previous_image': old_image, 'backup': str(backup),
              'browser_container_unchanged': True, 'tests': 'eight suites passed'}
    (stage/'release.json').write_text(json.dumps(report, indent=2))
    print(json.dumps(report))


if __name__ == '__main__':
    main()
