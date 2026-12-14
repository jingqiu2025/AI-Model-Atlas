"""本地启动器与每日任务共用的更新入口；不依赖浏览器、Git 或 GitHub 凭证。"""
import argparse
import contextlib
import json
import os
import sys
import traceback
from datetime import datetime, timezone, timedelta

import update_data as atlas

STATUS = atlas.ATLAS_DIR / "local-status.js"
LOCK = atlas.ATLAS_DIR / ".atlas-update.lock"
PREFIX = "window.__ATLAS_LOCAL__ = "


def read_status():
    try:
        data = json.loads(STATUS.read_text(encoding="utf-8").removeprefix(PREFIX).strip().removesuffix(";"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status(data):
    atlas.write_if_changed(STATUS, PREFIX + json.dumps(data, ensure_ascii=False) + ";\n")


def fresh(state, now):
    when = atlas._parse_time(state.get("checked_at"))
    if not when:
        return False
    ttl = timedelta(hours=6) if state.get("state") == "ok" else timedelta(minutes=15)
    return timedelta(0) <= now - when < ttl and state.get("state") != "running"


@contextlib.contextmanager
def single_writer():
    # 操作系统在进程退出时释放文件锁，包括意外终止。空锁文件本身不代表任务在运行。
    with LOCK.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def run(if_stale=False):
    with single_writer() as acquired:
        if not acquired:
            print("[本地] 正在更新，跳过重复请求")
            return 0
        old = read_status()
        if if_stale and atlas.DATA_JS.exists() and atlas.DATA_FILE.exists() and fresh(old, datetime.now(timezone.utc)):
            print("[本地] 已在检查周期内，跳过联网")
            return 0
        state = {"state": "running", "started_at": atlas._now_iso(), "success_at": old.get("success_at")}
        write_status(state)
        try:
            result = atlas.run_online(60, False, report=state)
        except Exception:
            traceback.print_exc()
            result = 1
        state["checked_at"] = atlas._now_iso()
        if result:
            state["state"] = "failed"
        else:
            state["state"] = "partial" if state["failures"] or state["news_errors"] else "ok"
            state["success_at"] = state["checked_at"]
        write_status(state)
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="刷新本地图谱并记录最近检查结果")
    parser.add_argument("--if-stale", action="store_true", help="刚刚检查过时不重复联网")
    args = parser.parse_args()
    if sys.stdout is None or sys.stderr is None:
        # pythonw 没有控制台，只保留最近一次执行的本地日志。
        with (atlas.ATLAS_DIR / "local-update.log").open("w", encoding="utf-8") as log:
            with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
                sys.exit(run(args.if_stale))
    sys.exit(run(args.if_stale))
