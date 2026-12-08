"""企业级共享媒体路径安全与逻辑 URL 规范化模块。

负责：
1. 统一规范化 `/assets/...`、`/output/...` 以及 `/api/view`、`/api/media-preview`、
   `/api/image-jpeg`、`/api/download-output` 中的本地及内网同服务媒体引用；
2. 拦截目录穿越（`..`、反斜杠、控制字符、多层编码）、Windows 路径与文件名别名
   （尾部点、尾部空格、NTFS ADS 冒号、保留设备名、目录前缀大小写变体）及一切指向 `/.blobs/` 的直接或间接访问；
3. 识别物理路径是否位于不可变 CAS 目录 `.blobs/` 内，避免外部逻辑对其做原地改写。
"""
from __future__ import annotations

import ipaddress
import os
import re
import socket
import subprocess
from functools import lru_cache
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

BLOBS_DIR_NAME = ".blobs"
BLOBS_RELATIVE_PREFIX = f"assets/{BLOBS_DIR_NAME}"
_WINDOWS_DEVICE_RE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$", re.IGNORECASE)
_SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,12}$")
_CONTROL_OR_ILLEGAL_SEGMENT_RE = re.compile(r'[\x00-\x1f\x7f<>:"|?*]')
_CANONICAL_ASSET_SUBDIRS = frozenset({"input", "output", "uploads", "library", "images"})
_MEDIA_PROXY_PATHS = frozenset({
    "/api/download-output",
    "/api/media-preview",
    "/api/image-jpeg",
    "/api/view",
})
_MAX_DECODE_PASSES = 5
_MAX_QUERY_DEPTH = 4


def _decode_url_iteratively(value: str, *, max_passes: int = _MAX_DECODE_PASSES) -> tuple[str, bool, list[str]]:
    """迭代执行 URL 解码直至收敛，并返回每一轮的解码轨迹以拦截多层编码绕过。"""
    current = str(value or "")
    stages = [current]
    for _ in range(max_passes):
        decoded = unquote(current)
        if decoded == current:
            return current, True, stages
        current = decoded
        stages.append(current)
    return current, False, stages


def _is_blob_segment(segment: str) -> bool:
    """判定单个路径段在剥离 Windows 尾部点、尾部空格与 NTFS ADS 冒号后是否指向 `.blobs`。"""
    raw = str(segment or "")
    if not raw:
        return False
    base = raw.split(":", 1)[0].strip().rstrip(". ").lower()
    return base == BLOBS_DIR_NAME


def _is_unsafe_segment(segment: str) -> bool:
    """判定单个已解码媒体路径段是否包含目录穿越或 Windows 路径/文件名别名特征。"""
    if segment == "":
        return False
    if segment in {".", ".."}:
        return True
    if _CONTROL_OR_ILLEGAL_SEGMENT_RE.search(segment):
        return True
    # Windows NTFS 会静默裁剪路径段尾部的点（.）与空格，构成同名别名
    if segment != segment.rstrip(". "):
        return True
    if _is_blob_segment(segment):
        return True
    cleaned_base = segment.split(":", 1)[0].rstrip(". ")
    if _WINDOWS_DEVICE_RE.fullmatch(cleaned_base):
        return True
    return False


def _split_clean_segments(raw_path: str, *, allow_backslash: bool = False) -> list[str] | None:
    """拆解并严格校验路径段，发现穿越、控制字符、Windows 别名或 `.blobs` 返回 None。"""
    if not allow_backslash and "\\" in raw_path:
        return None
    normalized = raw_path.replace("\\", "/") if allow_backslash else raw_path
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in normalized):
        return None
    parts: list[str] = []
    for seg in normalized.split("/"):
        if seg == "":
            continue
        if _is_unsafe_segment(seg):
            return None
        parts.append(seg)
    return parts


@lru_cache(maxsize=1)
def _local_resource_hosts() -> frozenset[str]:
    """收集本机回环、主机名与本机网卡 IP，与网关既有内网访问口径保持一致。"""
    hosts = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
    try:
        hostname = socket.gethostname()
        if hostname:
            hosts.add(hostname.lower())
            for info in socket.getaddrinfo(hostname, None):
                if info and info[4]:
                    hosts.add(str(info[4][0]).lower())
    except Exception:
        pass

    sock = None
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        hosts.add(str(sock.getsockname()[0]).lower())
    except Exception:
        pass
    finally:
        if sock is not None:
            sock.close()

    if os.name == "nt":
        try:
            output = subprocess.run(
                ["ipconfig"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=2,
                check=False,
            ).stdout
            for match in re.finditer(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])", output):
                hosts.add(match.group(0).lower())
        except Exception:
            pass

    return frozenset(host.strip("[]").lower() for host in hosts if host)


def is_local_resource_host(hostname: str) -> bool:
    """判断主机名是否属于本机回环、本机网卡、RFC1918 内网私有网段或链路本地地址。"""
    host = str(hostname or "").strip("[]").lower()
    if not host:
        return False
    if host in _local_resource_hosts():
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def _configured_local_ports() -> set[int]:
    try:
        from enterprise import config as ecfg

        return {int(ecfg.GATEWAY_PORT), int(ecfg.UPSTREAM_PORT)}
    except Exception:
        return {8000, 3001}


def is_local_absolute_url(parsed, *, allowed_ports: set[int] | None = None) -> bool:
    """判定绝对 URL 或协议相对 URL（`//host[:port]/...`）是否指向本机/内网同服务。"""
    scheme = (parsed.scheme or "").lower()
    if not scheme and not parsed.netloc:
        return True
    if scheme and scheme not in {"http", "https"}:
        return False
    if not is_local_resource_host(parsed.hostname or ""):
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port is None:
        return True
    ports = allowed_ports if allowed_ports is not None else _configured_local_ports()
    return port in ports


def is_forbidden_blob_url(raw_url: str | None, *, _depth: int = 0) -> bool:
    """判定任意 URL 或相对路径是否试图访问不可变 `.blobs` 目录（含多层编码、尾点/尾空格/ADS 与查询参数变体）。"""
    text = str(raw_url or "").strip()
    if not text:
        return False
    if _depth > _MAX_QUERY_DEPTH:
        return True

    decoded, converged, stages = _decode_url_iteratively(text)
    for stage in stages:
        parsed_stage = urlparse(stage)
        stage_path = (parsed_stage.path or "").replace("\\", "/")
        for seg in stage_path.split("/"):
            if _is_blob_segment(seg):
                return True
        if parsed_stage.query:
            qs = parse_qs(parsed_stage.query, keep_blank_values=False)
            for key in ("url", "filename", "subfolder", "path"):
                for val in qs.get(key, []):
                    if is_forbidden_blob_url(val, _depth=_depth + 1):
                        return True
    if not converged and "blob" in decoded.lower():
        return True
    return False


def has_unsafe_media_path_segment(
    raw_url: str | None,
    *,
    check_query: bool = True,
    allowed_ports: set[int] | None = None,
    _depth: int = 0,
) -> bool:
    """判定本地/内网媒体 URL 是否包含 Windows 路径别名、目录穿越、过度编码或前缀大小写变体。

    注意：外部公网 URL（如第三方 CDN 带 `:large` 等后缀）不在此拦截，避免误杀合法远程资源。
    """
    text = str(raw_url or "")
    if not text:
        return False
    if not text.strip():
        # 非空纯空白路径段在 Windows 下属于非法别名
        return True
    if _depth > _MAX_QUERY_DEPTH:
        return True
    if is_forbidden_blob_url(text, _depth=_depth):
        return True

    probe = "/" + text if text.startswith("api/") else text
    parsed = urlparse(probe)
    has_authority = bool(parsed.scheme or parsed.netloc)
    if has_authority and not is_local_absolute_url(parsed, allowed_ports=allowed_ports):
        return False

    raw_path = parsed.path or ""
    decoded_path, converged, stages = _decode_url_iteratively(raw_path)
    if not converged:
        return True

    for stage in stages:
        if "\\" in stage or any(ord(ch) < 32 or ord(ch) == 127 for ch in stage):
            return True
        for seg in stage.split("/"):
            if seg == "":
                continue
            if _is_unsafe_segment(seg):
                return True

    # 校验规范媒体目录前缀，拦截 `/ASSETS/...`、`/OUTPUT/...`、`/assets/OUTPUT/...` 等大小写别名
    non_empty_parts = [seg for seg in decoded_path.split("/") if seg]
    if non_empty_parts:
        first_raw = non_empty_parts[0]
        first_low = first_raw.lower()
        if first_low in {"assets", "output"} and first_raw != first_low:
            return True
        if first_low == "assets" and len(non_empty_parts) >= 2:
            second_raw = non_empty_parts[1]
            second_low = second_raw.lower()
            if second_low in _CANONICAL_ASSET_SUBDIRS and second_raw != second_low:
                return True

    if check_query and parsed.query:
        path_low = decoded_path.lower()
        is_media_proxy = (
            path_low in _MEDIA_PROXY_PATHS
            or (path_low in {"", "/"} and any(k in parsed.query for k in ("url=", "filename=", "subfolder=", "path=")))
        )
        if is_media_proxy:
            qs = parse_qs(parsed.query, keep_blank_values=False)
            for key in ("url", "filename", "subfolder", "path"):
                for val in qs.get(key, []):
                    if has_unsafe_media_path_segment(
                        val,
                        check_query=True,
                        allowed_ports=allowed_ports,
                        _depth=_depth + 1,
                    ):
                        return True
    return False


def is_path_inside_blobs(path: Path | str, upload_root: Path | str) -> bool:
    """判定物理路径是否落在不可变 `UPLOAD_ROOT/assets/.blobs` 目录内。"""
    try:
        candidate = Path(path).resolve()
        blobs_root = (Path(upload_root) / "assets" / BLOBS_DIR_NAME).resolve()
        return candidate == blobs_root or blobs_root in candidate.parents
    except (OSError, ValueError):
        return False


def _resource_from_api_view_query(simple_query: dict[str, str]) -> str:
    raw_filename = str(simple_query.get("filename") or "")
    raw_subfolder = str(simple_query.get("subfolder") or "")
    if not raw_filename:
        return ""
    if is_forbidden_blob_url(raw_filename) or is_forbidden_blob_url(raw_subfolder):
        return ""
    if has_unsafe_media_path_segment(raw_filename, check_query=False):
        return ""
    if raw_subfolder and has_unsafe_media_path_segment(raw_subfolder, check_query=False):
        return ""
    media_type = str(simple_query.get("type") or "input").strip().lower()
    if media_type not in {"input", "output"}:
        return ""
    filename_decoded, fn_ok, _ = _decode_url_iteratively(raw_filename)
    subfolder_decoded, sf_ok, _ = _decode_url_iteratively(raw_subfolder)
    if not fn_ok or not sf_ok:
        return ""
    fn_parts = _split_clean_segments(filename_decoded)
    if not fn_parts or len(fn_parts) != 1:
        return ""
    sf_parts: list[str] = []
    if subfolder_decoded:
        parsed_sf = _split_clean_segments(subfolder_decoded)
        if parsed_sf is None:
            return ""
        sf_parts = parsed_sf
    prefix = "/assets/input" if media_type == "input" else "/assets/output"
    joined = f"{prefix}/{'/'.join(sf_parts)}/{fn_parts[0]}" if sf_parts else f"{prefix}/{fn_parts[0]}"
    return normalize_media_logical_url(joined)


def normalize_media_logical_url(
    raw_url: str | None,
    *,
    allowed_ports: set[int] | None = None,
    allow_input_shorthand: bool = True,
) -> str:
    """将本机/内网同服务逻辑媒体引用规范化为 `/assets/...` 或 `/output/...`。

    远程外链、非同服务端口、`.blobs` 变体及 Windows 路径别名一律返回空串。
    """
    text = str(raw_url or "")
    if not text or not text.strip() or is_forbidden_blob_url(text):
        return ""
    if text.startswith("api/"):
        text = "/" + text
    parsed = urlparse(text)
    if (parsed.scheme or parsed.netloc) and not is_local_absolute_url(parsed, allowed_ports=allowed_ports):
        return ""
    if has_unsafe_media_path_segment(text, check_query=True, allowed_ports=allowed_ports):
        return ""

    raw_path, converged, _ = _decode_url_iteratively(parsed.path or text.split("?", 1)[0])
    if not converged or "\\" in raw_path:
        return ""
    qs = parse_qs(parsed.query or "")
    simple_query = {k: vals[-1] if vals else "" for k, vals in qs.items()}

    if raw_path in {"/api/download-output", "/api/media-preview", "/api/image-jpeg"}:
        return normalize_media_logical_url(
            simple_query.get("url", ""),
            allowed_ports=allowed_ports,
            allow_input_shorthand=allow_input_shorthand,
        )
    if raw_path == "/api/view":
        return _resource_from_api_view_query(simple_query)

    if allow_input_shorthand and raw_path.startswith("/input/"):
        raw_path = "/assets" + raw_path

    if not (raw_path.startswith("/assets/") or raw_path.startswith("/output/")):
        return ""

    segments = _split_clean_segments(raw_path)
    if not segments or len(segments) < 2:
        return ""
    if any(_is_blob_segment(seg) for seg in segments):
        return ""
    return "/" + "/".join(segments)


def normalize_extension(ext: str | None, fallback: str = ".bin") -> str:
    """规范化物理 Blob 后缀为安全小写扩展名（防止注入非法文件名字符）。"""
    raw = str(ext or "").strip().lower()
    if raw and not raw.startswith("."):
        raw = "." + raw
    if _SAFE_EXT_RE.fullmatch(raw):
        return raw
    fb = str(fallback or ".bin").strip().lower()
    if fb and not fb.startswith("."):
        fb = "." + fb
    return fb if _SAFE_EXT_RE.fullmatch(fb) else ".bin"


def safe_join_under(root: Path, *relative_parts: str) -> Path | None:
    """安全拼接相对路径并保证严格位于 `root` 内（拒绝目录穿越、Windows 别名与 `.blobs` 误入）。"""
    cleaned: list[str] = []
    for part in relative_parts:
        segs = _split_clean_segments(str(part or ""), allow_backslash=True)
        if segs is None:
            return None
        cleaned.extend(segs)
    if not cleaned:
        return None
    try:
        root_abs = root.resolve()
        candidate = root_abs.joinpath(*cleaned).resolve()
        if os.path.commonpath([str(root_abs), str(candidate)]) != str(root_abs):
            return None
        if candidate == root_abs:
            return None
        return candidate
    except (OSError, ValueError):
        return None
