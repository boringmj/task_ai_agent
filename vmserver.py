#!/usr/bin/env python3
"""Alpine 沙箱管理服务端:单入口(带 token)+ 执行命令 + 按需代理 guest 端口。

协议:每个连接先读一行 JSON 请求(换行结尾)。
  {"token":"...", "cmd":"exec",  "command":"...", "timeout":30}
  {"token":"...", "cmd":"proxy", "host":"127.0.0.1", "port":8080}

exec  响应一行 JSON: {"ok":bool, "output":str, "rc":int, "timed_out":bool}
proxy 先回 {"ok":true,"proxy":true},之后该连接转为到 guest:host:port 的原始双向透传。

安全:
- token 每次请求都读 /root/.vm_token;无 token 文件 => 全部拒绝(镜像刚起时锁死)
- token 不对 => 拒绝
- 命令用**无 TTY 的 subprocess** 跑,自带超时,超时就杀掉**整个进程组** ——
  只 kill `/bin/sh` 的话,管道里真正干活的子进程(apk、composer…)会活下来继续下载;
  交互程序(vim/top)因为没有 TTY 会自动失败,不会接管终端卡会话
"""
import json
import os
import signal
import socket
import subprocess
import sys
import threading

PORT = int(os.environ.get("VMSERVER_PORT", "40000"))
TOKEN_FILE = os.environ.get("VMSERVER_TOKEN_FILE", "/root/.vm_token")
MAX_OUTPUT = 200_000       # 单次命令输出上限,防撑爆内存
# proxy 链路的空闲超时。原来 conn/upstream 两边都设 30 秒 —— 后果是 SSH 挂上半分钟不动
# 就断,而且断得莫名其妙(HTTP 那种请求-响应太快,根本碰不到这条路径,所以一直没暴露)。
# 给足 3 小时,和宿主侧 relay 的 VM_TUNNEL_IDLE_TIMEOUT 对齐;对端**真的**断开时 recv 会
# 返回空串正常收尾,不靠这个超时兜底,所以放大是安全的。
PROXY_IDLE_TIMEOUT = 10800
DEFAULT_TIMEOUT = 60
# 请求里没带 timeout 时的上限。这不是"命令该跑多久"的旋钮 —— 额度由宿主传进来
# (VM_CMD_TIMEOUT / VM_LONG_TIMEOUT),这里只是兜底,给得比宿主宽,免得把它的额度切掉。
# 但它不能是"永不超时":超时是回收挂死命令的**唯一**机制,一条等输入的 cat 会永久占着
# 一个线程,而调用方早就忘了它。
MAX_TIMEOUT = 10800


def current_token() -> str:
    try:
        with open(TOKEN_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""


def respond(conn, obj) -> None:
    conn.sendall((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))


def handle_exec(conn, req) -> None:
    command = req.get("command", "").strip()
    if not command:
        respond(conn, {"ok": False, "error": "empty command"})
        return
    timeout = max(1, min(int(req.get("timeout", DEFAULT_TIMEOUT)), MAX_TIMEOUT))
    # 无 TTY:交互程序(vim/top)拿不到终端,直接快速失败。
    # `start_new_session=True` 让这条命令自成一个进程组/session —— 超时时才能整组杀掉。
    proc = subprocess.Popen(command, shell=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            start_new_session=True)
    timed_out = False
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        # **杀整个进程组,不是只杀 `/bin/sh`。** 管道里真正干活的是子进程(apk 下载、
        # composer 解包),只 kill sh 的话它们会继续跑,占着 CPU/带宽/磁盘 —— 而宿主
        # 那边以为"已中断",可能重发一条,于是两个任务同时在跑。
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()          # 进程组都拿不到(极少见)时退回只杀外壳
            except Exception:
                pass
        try:
            out, _ = proc.communicate(timeout=3)
        except subprocess.TimeoutExpired as again:
            # 组里还有进程没被收掉(比如它自己 setsid 跑了):把已经收到的输出捡回来。
            # 超时的命令往往正是靠那半截报错才看得懂,不能白扔。
            out = again.output or exc.output or b""
        except Exception:
            out = exc.output or b""
        timed_out = True
    output = out[:MAX_OUTPUT].decode("utf-8", "replace")
    respond(conn, {"ok": True, "output": output, "rc": proc.returncode,
                   "timed_out": timed_out})


def _pump(src, dst) -> None:
    """把一个 socket 的数据透传到另一个。"""
    try:
        while True:
            data = src.recv(4096)
            if not data:
                break
            dst.sendall(data)
    except Exception:
        pass
    try:
        dst.shutdown(socket.SHUT_WR)
    except Exception:
        pass


def handle_proxy(conn, req) -> None:
    host = req.get("host", "127.0.0.1")
    try:
        port = int(req.get("port", 0))
    except (TypeError, ValueError):
        respond(conn, {"ok": False, "error": "bad port"})
        return
    try:
        upstream = socket.create_connection((host, port), timeout=10)
    except OSError as exc:
        respond(conn, {"ok": False, "error": f"connect {host}:{port} failed: {exc}"})
        return
    respond(conn, {"ok": True, "proxy": True})
    conn.settimeout(PROXY_IDLE_TIMEOUT)
    upstream.settimeout(PROXY_IDLE_TIMEOUT)
    t1 = threading.Thread(target=_pump, args=(conn, upstream), daemon=True)
    t2 = threading.Thread(target=_pump, args=(upstream, conn), daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    try:
        conn.close()
        upstream.close()
    except Exception:
        pass


def handle(conn) -> None:
    conn.settimeout(20)
    try:
        line = conn.makefile("rb").readline()
        if not line:
            return
        req = json.loads(line.decode("utf-8", "replace"))
    except Exception:
        respond(conn, {"ok": False, "error": "bad request"})
        return
    # 必须是 JSON 对象,否则是坏请求 —— 防非 dict(如 [1,2])让 req.get 崩掉线程
    if not isinstance(req, dict):
        respond(conn, {"ok": False, "error": "bad request"})
        return
    # 每次请求都读 token(改 token 立即生效,无需重启服务)
    stored = current_token()
    if not stored:
        respond(conn, {"ok": False, "error": "locked: no token set"})
        return
    if req.get("token") != stored:
        respond(conn, {"ok": False, "error": "auth failed"})
        return
    cmd = req.get("cmd")
    if cmd == "exec":
        try:
            handle_exec(conn, req)
        except Exception:
            respond(conn, {"ok": False, "error": "internal error"})
    elif cmd == "proxy":
        # proxy 连接成功后会回 "ok" 并起 relay 线程(自带错误处理),这里不包 try 以免二次 respond
        handle_proxy(conn, req)
    else:
        respond(conn, {"ok": False, "error": f"unknown cmd {cmd!r}"})


def main() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", PORT))
    srv.listen(32)
    sys.stdout.write(f"vmserver listening on :{PORT}\n")
    sys.stdout.flush()
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
