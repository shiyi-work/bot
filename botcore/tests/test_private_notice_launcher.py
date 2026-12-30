"""私聊通知始终由统一监督进程调度，所有服务和端口探测都用替身。"""

import os
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


class PrivateNoticeLauncherTests(unittest.TestCase):
    def setUp(self):
        project = Path(__file__).resolve().parents[2]
        root = Path(self.enterContext(TemporaryDirectory()))
        self.script = root / "scripts/start-dev.sh"
        self.script.parent.mkdir()
        shutil.copyfile(project / "scripts/start-dev.sh", self.script)
        (root / "botcore").symlink_to(project / "botcore", target_is_directory=True)
        (root / "frontend/apps/web-antd").mkdir(parents=True)
        (root / "frontend/node_modules/.bin").mkdir(parents=True)
        (root / "pyproject.toml").write_text('version = "0.0.0"\n')
        tools = root / ".venv/bin"
        tools.mkdir(parents=True)
        self.stopped = root / "stopped"
        self.env = {
            "PATH": f"{tools}{os.pathsep}{os.defpath}", "BACKEND_HOST": "0.0.0.0",
            "ENABLE_TELEGRAM_NETWORK": "0", "ENABLE_TELEGRAM_ACCOUNT_NETWORK": "0",
            "ENABLE_TRON_NETWORK": "0", "PYTHON_DOTENV_DISABLED": "1", "STOPPED": str(self.stopped),
        }
        for path, body in {
            tools / "lsof": "exit 1",
            root / "frontend/node_modules/.bin/vite": """
for i in {1..50}; do
  if [[ -f "$STOPPED.ready" ]]; then exit 7; fi
  sleep 0.1
done
exit 8
""",
            tools / "python": """
case "$3" in
  runserver)
    echo "web notice=${ENABLE_PRIVATE_NOTICE_NETWORK:-0}"
    exec sleep 6
    ;;
  supervise_network_workers)
    echo "supervisor notice=${ENABLE_PRIVATE_NOTICE_NETWORK:-0} bot=$ENABLE_TELEGRAM_NETWORK account=$ENABLE_TELEGRAM_ACCOUNT_NETWORK $*"
    trap 'touch "$STOPPED"; exit 0' TERM
    touch "$STOPPED.ready"
    for i in {1..60}; do sleep 0.1; done
    ;;
  deliver_private_notices) echo "direct notice worker"; exit 9 ;;
esac
""",
        }.items():
            path.write_text(f"#!/bin/bash\n{body}\n")
            path.chmod(0o755)

    def launch(self, **options):
        result = subprocess.run(
            ["bash", str(self.script), "--debug"], env={**self.env, **options},
            capture_output=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertNotIn("direct notice worker", result.stdout)
        self.assertTrue(self.stopped.is_file())
        return result.stdout.splitlines()

    def test_supervisor_is_available_even_when_notice_network_is_off(self):
        lines = self.launch()
        self.assertIn("web notice=0", lines)
        self.assertIn(
            "supervisor notice=0 bot=0 account=0 -u manage.py supervise_network_workers --local-launcher --verbosity 2",
            lines,
        )

    def test_enabled_notice_network_is_forwarded_without_starting_a_second_worker(self):
        lines = self.launch(ENABLE_PRIVATE_NOTICE_NETWORK="1")
        self.assertIn("web notice=1", lines)
        self.assertIn(
            "supervisor notice=1 bot=0 account=0 -u manage.py supervise_network_workers --local-launcher --verbosity 2",
            lines,
        )

    def test_dotenv_presence_does_not_cause_a_separate_notice_process(self):
        # 旧脚本看到本地 .env 存在时会额外启动通知命令；现在由 Django 读取和应用初始值。
        (self.script.parent.parent / ".env").write_text("ENABLE_PRIVATE_NOTICE_NETWORK=1\n")
        lines = self.launch(PYTHON_DOTENV_DISABLED="0")
        self.assertEqual(sum(line.startswith("supervisor notice=") for line in lines), 1)
