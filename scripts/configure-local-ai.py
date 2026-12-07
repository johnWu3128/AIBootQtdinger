"""将本人Claude Code网关配置写入本项目私有.env，输出不含密钥。@author wuyc"""
import argparse
import json
import os
from pathlib import Path
import re


def main():
    """固定使用用户指定的网关，凭据只在进程内转存。"""
    parser = argparse.ArgumentParser()
    parser.add_argument('--source', type=Path, default=Path.home() / '.claude' / 'settings.json')
    args = parser.parse_args()
    source = args.source.read_text(encoding='utf-8-sig')
    def field(name):
        """仅提取白名单字段，避免坏JSON异常打印整个含密钥文件。"""
        found = re.search(r'"' + re.escape(name) + r'"\s*:\s*"([^"\r\n]*)"', source)
        return found.group(1) if found else ''
    key = field('ANTHROPIC_AUTH_TOKEN') or field('ANTHROPIC_API_KEY')
    model = field('ANTHROPIC_MODEL')
    if not key or not model:
        raise SystemExit('未找到本人Claude Code的网关密钥或模型；未修改配置。')
    target = Path(__file__).resolve().parent.parent / 'backend_api_python' / '.env'
    updates = {'LLM_PROVIDER': 'custom', 'CUSTOM_API_URL': 'https://superaibot.ccwu.cc/v1',
               'CUSTOM_BASE_URL': 'https://superaibot.ccwu.cc/v1', 'CUSTOM_API_KEY': key,
               'CUSTOM_MODEL': model, 'AI_CODE_GEN_MODEL': model}
    original = target.read_text(encoding='utf-8-sig') if target.exists() else ''
    lines = original.splitlines()
    for name, value in updates.items():
        indexes = [i for i, line in enumerate(lines) if re.match(r'^\s*' + name + r'\s*=', line)]
        for i in indexes:
            lines[i] = name + '=' + value
        if not indexes:
            lines.append(name + '=' + value)
    target.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    print(json.dumps({'configured': True, 'provider': 'custom',
                      'base_url': updates['CUSTOM_API_URL'], 'model': model, 'key': '[hidden]'}))


if __name__ == '__main__':
    main()
