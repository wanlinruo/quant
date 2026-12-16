"""在临时目录模拟 Compose，验证部署重建前的停机顺序。"""

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "deploy" / "remote_deploy.sh"


@pytest.mark.parametrize(
    ("running", "stops", "failure"),
    [
        ("", [], ""),
        ("scheduler", ["stop scheduler"], ""),
        ("scheduler-live", ["stop scheduler-live"], ""),
        ("scheduler\nscheduler-live", ["stop scheduler scheduler-live"], ""),
        ("scheduler", [], "ps"),
        ("scheduler-live", ["stop scheduler-live"], "stop"),
    ],
)
def test_stop_running_schedulers(
    tmp_path: Path, running: str, stops: list[str], failure: str
) -> None:
    # 仅运行至服务重建，隔离后续镜像清理和 crontab 安装。
    script = SCRIPT.read_text()
    script = script[script.index("C=(docker compose") : script.index("docker image prune")]
    stub = r"""
set -euo pipefail
docker() {
  shift 5  # compose -f compose.yml -f compose.server.yml
  echo "$*" >> calls
  if [[ "$1" == "$FAILURE" ]]; then return 42; fi
  if [[ "$1" == ps ]]; then
    echo postgres
    echo scheduler-monitor
    echo "$RUNNING"
  fi
}
"""
    result = subprocess.run(
        ["bash", "-c", stub + script],
        cwd=tmp_path,
        env={"RUNNING": running, "FAILURE": failure},
        check=False,
    )
    assert result.returncode == (42 if failure else 0)
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls[calls.index("ps --services --status running") :] == [
        "ps --services --status running",
        *stops,
        *([] if failure else ["up -d --remove-orphans --wait"]),
    ]
