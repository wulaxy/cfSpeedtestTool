#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CF_Speedtest_Tool

从 input/ 读取 VLESS 节点配置和 IP 列表，通过 Xray 核心逐个 IP 测速，
将结果写入 results/ 目录。

用法:
    python3 -u src/speedtest.py

配置文件:
    input/config.txt    — VLESS 链接 + 测速参数
    input/ip.txt        — 待测 IP 列表（每行一个）
"""

from __future__ import annotations

import contextlib
import json
import os
import platform
import socket
import subprocess
import traceback
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import ProxyHandler, Request, build_opener


# Global: 跟踪当前正在运行的 Xray 进程，防止 Ctrl+C 泄漏
_current_xray: subprocess.Popen | None = None


# ============================================================
# 默认值（当 input/config.txt 中未设置时使用）
# ============================================================
DEFAULT_TEST_URL = "http://cachefly.cachefly.net/50mb.test"
DEFAULT_TARGET_PORT = 443
XRAY_HTTP_PORT = 10808
XRAY_START_TIMEOUT = 6
REQUEST_TIMEOUT = 15
MAX_TEST_SECONDS = 8
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
CHUNK_SIZE = 256 * 1024

# ============================================================
# 路径
# ============================================================
SRC_DIR = Path(__file__).resolve().parent           # src/
ROOT_DIR = SRC_DIR.parent                            # 项目根目录
CORE_DIR = SRC_DIR / "cores"
INPUT_DIR = ROOT_DIR / "input"
OUTPUT_DIR = ROOT_DIR / "output"
RESULTS_DIR = ROOT_DIR / "results"
LOGS_DIR = ROOT_DIR / "logs"
RUNTIME_DIR = OUTPUT_DIR / "runtime"

CONFIG_FILE = INPUT_DIR / "config.txt"
IP_FILE = INPUT_DIR / "ip.txt"
RESULT_FILE = RESULTS_DIR / "speed_results.txt"
LOG_FILE = LOGS_DIR / "speedtest_run.log"
XRAY_CONFIG_FILE = RUNTIME_DIR / "xray_config.json"


@dataclass(frozen=True)
class NodeConfig:
    """解析后的 VLESS 节点配置"""
    uuid: str = ""
    address: str = ""
    port: int = 443
    sni: str = ""
    host: str = ""
    path: str = "/"
    fingerprint: str = "ios"
    encryption: str = "none"
    security: str = "tls"


@dataclass(frozen=True)
class SpeedtestConfig:
    """测速参数"""
    test_url: str = DEFAULT_TEST_URL
    default_target_port: int = DEFAULT_TARGET_PORT
    local_http_port: int = XRAY_HTTP_PORT
    xray_start_timeout: int = XRAY_START_TIMEOUT
    request_timeout: int = REQUEST_TIMEOUT
    max_test_seconds: int = MAX_TEST_SECONDS
    max_download_mb: int = MAX_DOWNLOAD_BYTES // 1024 // 1024
    chunk_kb: int = CHUNK_SIZE // 1024


@dataclass(frozen=True)
class Target:
    host: str
    port: int

    @property
    def label(self) -> str:
        return f"{self.host}:{self.port}"


@dataclass(frozen=True)
class SpeedResult:
    target: Target
    ok: bool
    avg_speed_mb_s: float = 0.0      # 平均速度
    peak_speed_mb_s: float = 0.0     # 最高速度（每秒瞬时速度峰值）
    latency_ms: float = 0.0          # 延迟 (TTFB, 毫秒)
    downloaded_bytes: int = 0
    elapsed_seconds: float = 0.0
    error: str = ""


# ============================================================
# 工具函数
# ============================================================

def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def log(message: str = "") -> None:
    text = f"[{now_text()}] {message}" if message else ""
    print(text, flush=True)
    LOG_FILE.parent.mkdir(exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(text + "\n")


def ensure_dirs() -> None:
    for d in [INPUT_DIR, OUTPUT_DIR, RESULTS_DIR, LOGS_DIR, RUNTIME_DIR, CORE_DIR]:
        d.mkdir(exist_ok=True)


def format_bytes(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.2f} MB"
    if size >= 1024:
        return f"{size / 1024:.2f} KB"
    return f"{size} B"


# ============================================================
# VLESS 链接解析
# ============================================================

def parse_vless_link(text: str) -> NodeConfig:
    """
    解析 VLESS 链接，返回 NodeConfig。

    支持格式:
        vless://uuid@host:port?key=value&...
    参数列表:
        encryption, security, sni, fp, type, host, path,
        insecure, allowInsecure, pbk, sid
    """
    text = text.strip()
    if not text.startswith("vless://"):
        raise ValueError("链接必须以 vless:// 开头")

    parsed = urlparse(text)

    if not parsed.username:
        raise ValueError("VLESS 链接缺少 UUID")

    if not parsed.hostname:
        raise ValueError("VLESS 链接缺少服务器地址")

    uuid = parsed.username
    address = parsed.hostname
    port = parsed.port or DEFAULT_TARGET_PORT

    # 解析 URL 查询参数
    params: dict[str, list[str]] = parse_qs(parsed.query, keep_blank_values=True)

    def get_param(key: str, default: str = "") -> str:
        vals = params.get(key, [])
        return unquote(vals[0]) if vals else default

    return NodeConfig(
        uuid=uuid,
        address=address,
        port=port,
        sni=get_param("sni", address),
        host=get_param("host", address),
        path=get_param("path", "/"),
        fingerprint=get_param("fp", "ios"),
        encryption=get_param("encryption", "none"),
        security=get_param("security", "tls"),
    )


# ============================================================
# 配置读取
# ============================================================

def load_config() -> tuple[NodeConfig, SpeedtestConfig]:
    """
    从 input/config.txt 读取配置。

    文件格式:
        第一行有效内容: VLESS 链接
        后续行: key=value（测速参数）

    如果文件不存在，则创建示例文件并抛出异常。
    """
    if not CONFIG_FILE.exists():
        _write_example_config()
        raise FileNotFoundError(
            f"配置文件不存在，已创建示例文件: {CONFIG_FILE}\n"
            f"请编辑后重新运行。"
        )

    lines = CONFIG_FILE.read_text(encoding="utf-8-sig").splitlines()

    # 找到第一个非空、非注释行（VLESS 链接）
    vless_line = None
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("vless://"):
            vless_line = stripped
            break

    if vless_line is None:
        raise ValueError(f"在 {CONFIG_FILE} 中未找到 VLESS 链接")

    node = parse_vless_link(vless_line)

    # 解析 key=value 参数行
    settings: dict[str, str] = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("vless://"):
            continue
        if "=" in stripped:
            key, _, value = stripped.partition("=")
            settings[key.strip()] = value.strip()

    speed = SpeedtestConfig(
        test_url=settings.get("test_url", DEFAULT_TEST_URL),
        default_target_port=int(settings.get("default_target_port", str(DEFAULT_TARGET_PORT))),
        local_http_port=int(settings.get("local_http_port", str(XRAY_HTTP_PORT))),
        xray_start_timeout=int(settings.get("xray_start_timeout", str(XRAY_START_TIMEOUT))),
        request_timeout=int(settings.get("request_timeout", str(REQUEST_TIMEOUT))),
        max_test_seconds=int(settings.get("max_test_seconds", str(MAX_TEST_SECONDS))),
        max_download_mb=int(settings.get("max_download_mb", str(MAX_DOWNLOAD_BYTES // 1024 // 1024))),
        chunk_kb=int(settings.get("chunk_kb", str(CHUNK_SIZE // 1024))),
    )

    return node, speed


def _write_example_config() -> None:
    """创建示例 config.txt"""
    config_lines = """# ============================================================
# 节点配置（VLESS 链接）
# 第一行有效内容必须是 VLESS 链接
# 把下面的链接换成你自己的 VLESS 节点即可
# ============================================================
vless://**@**:****?encryption=none&security=tls&sni=**&fp=ios&type=ws&host=**&path=**

# ============================================================
# 测速地址
#   测速时下载的文件地址。可选，不设置则使用默认值。
#   默认: http://cachefly.cachefly.net/50mb.test
#   建议用 CDN 上的大文件（10MB+），结果更准确
# ============================================================
test_url=http://cachefly.cachefly.net/50mb.test

# ============================================================
# 测速参数（可选，不设置则使用默认值）
# ============================================================

# 默认目标端口 — ip.txt 中不写端口时使用此端口
# 默认: 443
default_target_port=443

# 本地 HTTP 代理端口 — Xray 在本机监听的端口，一般不用改
# 默认: 10808
local_http_port=10808

# 单 IP 测速时长（秒）— 每个 IP 最多测多少秒
# 值越大结果越准，但总耗时越长。推荐 5~10 秒
# 默认: 8
max_test_seconds=8

# 单 IP 最大下载量（MB）— 达到此量即停止，防止流量浪费
# 默认: 20
max_download_mb=20

# Xray 启动超时（秒）— 等待 Xray 代理就绪的最长时间
# 如果网络慢或机器性能差可适当调高
# 默认: 6
xray_start_timeout=6

# HTTP 请求超时（秒）— 下载时的整体超时
# 默认: 15
request_timeout=15

# 下载块大小（KB）— 每次读取的数据块大小
# 默认: 256
chunk_kb=256
"""
    CONFIG_FILE.write_text(config_lines.lstrip(), encoding="utf-8")


# ============================================================
# IP 文件读取
# ============================================================

def find_ip_file() -> Path:
    """查找 ip.txt，优先 input/ip.txt"""
    if IP_FILE.exists():
        return IP_FILE

    # 尝试根目录 ip.txt（兼容旧版）
    root_ip = ROOT_DIR / "ip.txt"
    if root_ip.exists():
        return root_ip

    # 创建示例文件
    IP_FILE.write_text(
        "# 每行一个 IP 或 IP:port。默认端口见 config.txt 中的 default_target_port。\n"
        "104.16.2.2:443\n"
        "1.1.1.1:443\n",
        encoding="utf-8",
    )
    raise FileNotFoundError(f"IP 文件不存在，已创建示例: {IP_FILE}")


def parse_targets(lines: Iterable[str], default_port: int) -> list[Target]:
    targets: list[Target] = []

    for line_no, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        if line.startswith("[") and "]" in line:
            # IPv6: [2606:4700::6810:0202]:443
            host, _, port_text = line[1:].partition("]:")
        elif line.count(":") == 1:
            host, port_text = line.rsplit(":", 1)
        else:
            host, port_text = line, str(default_port)

        host = host.strip()
        port_text = port_text.strip() or str(default_port)

        if not host:
            log(f"跳过第 {line_no} 行: host 为空: {raw_line.rstrip()}")
            continue

        try:
            port = int(port_text)
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            log(f"跳过第 {line_no} 行: 无效端口: {raw_line.rstrip()}")
            continue

        targets.append(Target(host=host, port=port))

    return targets


# ============================================================
# Xray 核心查找与启动
# ============================================================

def find_xray_executable(node: NodeConfig) -> Path:
    """根据当前平台查找 Xray 核心"""
    # 环境变量覆盖
    env_core = os.environ.get("CF_XRAY_CORE", "").strip()
    if env_core:
        env_path = Path(env_core)
        if not env_path.is_absolute():
            env_path = ROOT_DIR / env_path
        if env_path.exists():
            return env_path
        raise FileNotFoundError(f"CF_XRAY_CORE 指向的 Xray 不存在: {env_path}")

    system = platform.system().lower()
    candidates: list[Path]

    if system == "windows":
        candidates = [
            CORE_DIR / "Xray-windows-64" / "xray.exe",
        ]
    elif system == "linux":
        machine = platform.machine().lower()
        folder = "Xray-linux-arm64-v8a" if "aarch64" in machine or "arm64" in machine else "Xray-linux-64"
        candidates = [
            CORE_DIR / folder / "xray",
        ]
    else:
        candidates = [CORE_DIR / "xray", CORE_DIR / "xray.exe"]

    for candidate in candidates:
        if candidate.exists():
            return candidate

    candidate_text = "\n".join(f"  - {path}" for path in candidates)
    raise FileNotFoundError(f"Xray 核心未找到。期望路径之一:\n{candidate_text}")


def build_xray_config(target: Target, node: NodeConfig, local_port: int) -> dict:
    """为指定目标生成 Xray 出站配置"""
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {
                "listen": "127.0.0.1",
                "port": local_port,
                "protocol": "http",
                "settings": {},
            }
        ],
        "outbounds": [
            {
                "protocol": "vless",
                "settings": {
                    "vnext": [
                        {
                            "address": target.host,
                            "port": target.port,
                            "users": [{"id": node.uuid, "encryption": node.encryption}],
                        }
                    ]
                },
                "streamSettings": {
                    "network": "ws",
                    "security": node.security,
                    "tlsSettings": {
                        "serverName": node.sni,
                        "fingerprint": node.fingerprint,
                        "allowInsecure": False,
                    },
                    "wsSettings": {
                        "path": node.path,
                        "headers": {"Host": node.host},
                    },
                },
            }
        ],
    }


def write_xray_config(target: Target, node: NodeConfig, local_port: int) -> None:
    """写入当前目标的 Xray 配置"""
    XRAY_CONFIG_FILE.write_text(
        json.dumps(build_xray_config(target, node, local_port), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def wait_for_port(port: int, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
            sock.settimeout(0.2)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.1)
    return False


def start_xray(xray_exe: Path) -> subprocess.Popen:
    creationflags = 0
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    return subprocess.Popen(
        [str(xray_exe), "-config", str(XRAY_CONFIG_FILE)],
        cwd=str(xray_exe.parent),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=creationflags,
    )


def stop_xray(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)


# ============================================================
# 测速
# ============================================================

def download_speed_test(
    target: Target,
    index: int,
    total: int,
    speed_cfg: SpeedtestConfig,
) -> SpeedResult:
    """通过 Xray 代理测速：延迟(TTFB) + 下载测速(追踪峰值)"""
    proxy_url = f"http://127.0.0.1:{speed_cfg.local_http_port}"
    opener = build_opener(ProxyHandler({"http": proxy_url, "https": proxy_url}))
    request = Request(speed_cfg.test_url, headers={"User-Agent": "CF_Speedtest_Tool/1.0"})

    max_bytes = speed_cfg.max_download_mb * 1024 * 1024
    chunk_size = speed_cfg.chunk_kb * 1024

    t0 = time.time()
    ttfb_ms = 0.0
    downloaded = 0
    peak_speed = 0.0
    started_at = t0

    try:
        response = opener.open(request, timeout=speed_cfg.request_timeout)
        ttfb_ms = (time.time() - t0) * 1000

        total_str = response.headers.get("Content-Length", "")
        total_label = f" / {format_bytes(int(total_str))}" if total_str.isdigit() else ""

        last_check_time = time.time()
        last_check_bytes = 0
        started_at = time.time()

        try:
            while True:
                chunk = response.read(chunk_size)
                if not chunk:
                    break
                downloaded += len(chunk)

                now = time.time()
                window_elapsed = now - last_check_time
                if window_elapsed >= 1.0:
                    delta_bytes = downloaded - last_check_bytes
                    instant_speed = delta_bytes / 1024 / 1024 / max(window_elapsed, 0.001)
                    if instant_speed > peak_speed:
                        peak_speed = instant_speed
                    last_check_time = now
                    last_check_bytes = downloaded

                    log(
                        f"[{index}/{total}] {target.label} 下载中: "
                        f"{format_bytes(downloaded)}{total_label}, {instant_speed:.2f} MB/s"
                    )

                elapsed = now - started_at
                if elapsed >= speed_cfg.max_test_seconds or downloaded >= max_bytes:
                    break
        finally:
            response.close()

        elapsed = max(time.time() - started_at, 0.001)
        avg_speed = downloaded / 1024 / 1024 / elapsed
        return SpeedResult(
            target=target,
            ok=downloaded > 0,
            avg_speed_mb_s=avg_speed,
            peak_speed_mb_s=peak_speed,
            latency_ms=ttfb_ms,
            downloaded_bytes=downloaded,
            elapsed_seconds=elapsed,
        )
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        elapsed = max(time.time() - started_at, 0.001)
        return SpeedResult(
            target=target,
            ok=False,
            avg_speed_mb_s=0.0,
            peak_speed_mb_s=0.0,
            latency_ms=ttfb_ms,
            downloaded_bytes=downloaded,
            elapsed_seconds=elapsed,
            error=str(exc),
        )


def test_target(xray_exe: Path, target: Target, index: int, total: int, node: NodeConfig, speed_cfg: SpeedtestConfig) -> SpeedResult:
    """启动 Xray → 测速 → 停止 Xray"""
    global _current_xray
    write_xray_config(target, node, speed_cfg.local_http_port)
    process: subprocess.Popen | None = None

    try:
        log(f"[{index}/{total}] 启动 Xray，目标: {target.label}")
        process = start_xray(xray_exe)
        _current_xray = process  # 注册到全局，防止 Ctrl+C 泄漏

        if not wait_for_port(speed_cfg.local_http_port, speed_cfg.xray_start_timeout):
            stderr = ""
            if process.poll() is not None and process.stderr:
                stderr = process.stderr.read().strip()
            return SpeedResult(target=target, ok=False, error=stderr or "Xray 未在超时内启动")

        log(f"[{index}/{total}] Xray 就绪。测试下载: {speed_cfg.test_url}")
        return download_speed_test(target, index, total, speed_cfg)
    finally:
        _current_xray = None  # 已清理，注销全局引用
        stop_xray(process)
        time.sleep(0.2)


# ============================================================
# 结果写入
# ============================================================

def write_results(results: list[SpeedResult], test_url: str) -> None:
    """将结果按平均速度从快到慢排序并写入文件"""
    sorted_results = sorted(results, key=lambda item: item.avg_speed_mb_s, reverse=True)
    lines = [
        "=== CF VLESS WS TLS 测速结果（从快到慢） ===",
        f"测试地址: {test_url}",
        f"生成时间: {now_text()}",
        "",
        "IP:Port\t延迟(ms)\t最高(MB/s)\t平均(MB/s)\t下载量\t耗时(s)\t状态",
    ]

    for item in sorted_results:
        if item.ok:
            status = "OK"
            peak_s = f"{item.peak_speed_mb_s:.2f}"
            avg_s = f"{item.avg_speed_mb_s:.2f}"
            lat_s = f"{item.latency_ms:.1f}"
        else:
            status = f"失败: {item.error}" if item.error else "失败"
            peak_s = "-"
            avg_s = "-"
            lat_s = "-"

        lines.append(
            f"{item.target.label}\t{lat_s}\t{peak_s}\t{avg_s}\t"
            f"{format_bytes(item.downloaded_bytes)}\t{item.elapsed_seconds:.2f}\t{status}"
        )

    RESULTS_DIR.mkdir(exist_ok=True)
    RESULT_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ============================================================
# 主流程
# ============================================================

def main() -> int:
    ensure_dirs()

    # 清空上次日志
    LOG_FILE.parent.mkdir(exist_ok=True)
    LOG_FILE.write_text("", encoding="utf-8")

    # 读取配置
    try:
        node, speed_cfg = load_config()
    except (FileNotFoundError, ValueError) as exc:
        log(str(exc))
        return 1

    # 查找 IP 文件
    try:
        ip_file = find_ip_file()
    except FileNotFoundError as exc:
        log(str(exc))
        return 1

    # 查找 Xray 核心
    try:
        xray_exe = find_xray_executable(node)
    except FileNotFoundError as exc:
        log(str(exc))
        return 1

    # 解析 IP 列表
    targets = parse_targets(ip_file.read_text(encoding="utf-8-sig").splitlines(), speed_cfg.default_target_port)
    if not targets:
        log(f"未找到有效 IP 目标，请编辑: {ip_file}")
        return 1

    log("CF_Speedtest_Tool 启动")
    log(f"配置文件: {CONFIG_FILE}")
    log(f"节点: {node.address}:{node.port}")
    log(f"IP 列表: {ip_file} ({len(targets)} 个目标)")
    log(f"Xray 核心: {xray_exe}")
    log(f"测速地址: {speed_cfg.test_url}")
    log(f"运行日志: {LOG_FILE}")
    log(f"结果文件: {RESULT_FILE}")
    log("")

    # 逐个测试
    results: list[SpeedResult] = []
    try:
        for index, target in enumerate(targets, start=1):
            result = test_target(xray_exe, target, index, len(targets), node, speed_cfg)
            results.append(result)

            if result.ok:
                log(
                    f"> {target.label}  {result.latency_ms:.1f}ms  "
                    f"↑{result.peak_speed_mb_s:.2f}  "
                    f"∅{result.avg_speed_mb_s:.2f} MB/s  "
                    f"({format_bytes(result.downloaded_bytes)}, {result.elapsed_seconds:.2f}s)"
                )
            else:
                log(f"> {target.label}  失败: {result.error or '连接失败或超时'}")
            log("")
    except KeyboardInterrupt:
        log("")
        # 兜底：杀掉可能还活着的 Xray（比如双击 Ctrl+C 打断了 finally 的情况）
        stop_xray(_current_xray)
        _current_xray = None
        log("用户中断测速，正在保存已有结果...")

    # 最终结果
    write_results(results, speed_cfg.test_url)
    ok_count = sum(1 for r in results if r.ok)
    log(f"")
    log(f"{'='*50}")
    if results:
        log(f"完成！成功: {ok_count}/{len(results)}")
        if ok_count:
            best = sorted(results, key=lambda r: r.avg_speed_mb_s, reverse=True)[0]
            log(f"最快节点: {best.target.label}  {best.latency_ms:.1f}ms  {best.avg_speed_mb_s:.2f} MB/s")
    else:
        log("未完成任何测速")
    log(f"结果已保存: {RESULT_FILE}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        ensure_dirs()
        error_text = traceback.format_exc()
        print(error_text, flush=True)
        LOG_FILE.parent.mkdir(exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write("\n致命错误\n")
            f.write(error_text)
        raise SystemExit(1)
