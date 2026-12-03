"""systemd ExecStopPost hook for the actual standby pull and apply service."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import tempfile


DIRECTORY = Path('/opt/astrogate-img/data')


def main():
    result = os.environ.get('SERVICE_RESULT', 'unknown')
    timestamp = datetime.now(timezone.utc).isoformat()
    timer = subprocess.run(['systemctl', 'is-active', '--quiet', 'astrogate-standby-pull.timer'], check=False)
    status = {'last_run_at': timestamp,
              'timer_active': timer.returncode == 0,
              'result': 'success' if result == 'success' else 'failed',
              'interval_seconds': 120, 'error': None}
    if result != 'success':
        error = {'timeout': '同步超时', 'signal': '同步进程被信号中断',
                 'exit-code': '授权快照拉取或应用失败', 'resources': '同步进程资源不足'}.get(result, '同步任务未成功退出')
        # Inspect only this execution and expose only fixed error descriptions.
        invocation = os.environ.get('INVOCATION_ID')
        if invocation:
            logs = subprocess.run(['journalctl', '--no-pager', '-o', 'cat', '-n', '32',
                                   '_SYSTEMD_INVOCATION_ID=' + invocation], capture_output=True, timeout=6)
            for signature, reason in ((b'checksum', '授权快照校验失败'), (b'Permission denied', '快照读取权限被拒绝'),
                                      (b'Local account bridge returned', '本地授权同步接口返回错误'),
                                      (b'Connection refused', '同步目标拒绝连接'), (b'timed out', '快照拉取或授权同步超时')):
                if signature.lower() in logs.stdout.lower():
                    error = reason
                    break
        status['error'] = error
    # Contains public timing/status only. UID 10001 must be able to read it.
    with tempfile.NamedTemporaryFile(dir=DIRECTORY, delete=False) as file:
        file.write(json.dumps(status, ensure_ascii=False).encode())
        os.fchmod(file.fileno(), 0o644)
    os.replace(file.name, DIRECTORY / 'image-admin-sync.json')


if __name__ == '__main__':
    main()
