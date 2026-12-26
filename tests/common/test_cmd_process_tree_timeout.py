"""run_cmd_with_process_tree_timeout：命令留下持有管道的孤儿进程时也必须有界返回。

父进程已退出、它启动的后台进程继承了 stdout/stderr 时管道没有 EOF。旧实现在
第二次 communicate 超时后 close 管道，会被阻塞在 read() 里的读取线程持有的文件锁
卡死，Worker 任务线程永远不返回（僵尸命令的根因）。
"""

import os
import subprocess
import sys
import threading
import time

import pytest

from common.utils import run_cmd_with_process_tree_timeout


@pytest.mark.skipif(os.name != "nt", reason="依赖 Windows 进程句柄继承行为")
def test_returns_when_orphan_grandchild_keeps_pipes_open(tmp_path):
    pid_file = tmp_path / "grandchild.pid"
    # 父进程启动一个继承了自己标准输出的后台进程后立即退出
    root_code = (
        "import pathlib, subprocess, sys\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))\n"
    )
    outcome: dict = {}

    def run() -> None:
        try:
            run_cmd_with_process_tree_timeout([sys.executable, "-c", root_code], timeout=1)
        except subprocess.TimeoutExpired as exc:
            outcome["timeout"] = exc
        except BaseException as exc:  # noqa: BLE001 - 记录任意失败供断言
            outcome["error"] = exc
        else:
            outcome["returned"] = True

    started = time.monotonic()
    caller = threading.Thread(target=run, daemon=True)
    caller.start()
    try:
        caller.join(20)
        assert not caller.is_alive(), "命令超时后调用线程卡死没有返回"
        assert "timeout" in outcome, outcome
        assert time.monotonic() - started < 20
    finally:
        if pid_file.exists():
            subprocess.run(
                ["taskkill", "/F", "/PID", pid_file.read_text().strip()],
                capture_output=True, timeout=5, check=False,
            )


@pytest.mark.skipif(os.name != "nt", reason="依赖 Windows 进程树终止")
def test_timeout_kills_long_running_command():
    with pytest.raises(subprocess.TimeoutExpired):
        run_cmd_with_process_tree_timeout(
            [sys.executable, "-c", "import time; time.sleep(60)"], timeout=1
        )


def test_completed_process_returns_output():
    result = run_cmd_with_process_tree_timeout(
        [sys.executable, "-c", "print('tree_ok')"], timeout=20
    )

    assert result.returncode == 0
    assert "tree_ok" in result.stdout
