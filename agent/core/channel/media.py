"""三渠道共享的入站附件存储与受限下载。

save_media_bytes 统一做 MIME 推断、文件名净化和大小限制；平台没给文件名时用 fallback_name。
download_media 复用渠道自己的 httpx.Client，只接受白名单域名的 HTTPS，不跟随重定向。
模型层读取已缓存图片时用这里的 MEDIA_ROOT / config.image_mimes / config.max_bytes，不再另定义一份。
"""
from __future__ import annotations

import mimetypes
import re
import uuid
from pathlib import Path
from urllib.parse import urlparse

from agent.types.conversation import ContentPart
from ..provider import ROOT

### 这里也应该鉴权？ 保存为用户级别的目录
MEDIA_ROOT = ROOT / "data" / "channel" / "media"
from agent.types.media import MediaConfig


def _safe_name(name: str, config: MediaConfig) -> str:
    base = Path(str(name).replace("\\", "/")).name
    return re.sub(r"[^\w.\-]", "_", base, flags=re.UNICODE).strip("._")[:config.filename_chars]


def save_media_bytes(
    data: bytes,
    *,
    channel: str,
    file_name: str = "",
    mime_type: str = "",
    fallback_name: str = "attachment",
    image: bool = False,
    config: MediaConfig | None = None,
) -> ContentPart:
    """落盘一个附件。MIME 缺省按文件名推断；平台没给文件名时用 fallback_name 加推断出的扩展名。"""
    config = config or MediaConfig()
    if not data:
        raise ValueError("附件为空")
    if len(data) > config.max_bytes:
        raise ValueError(f"附件超过 {config.max_bytes / (1024 * 1024):g} MiB 限制")
    mime = (mime_type or mimetypes.guess_type(file_name)[0] or "application/octet-stream")
    mime = mime.split(";", 1)[0].strip().lower()
    if mime == "image/jpg":
        mime = "image/jpeg"
    if image and not mime.startswith("image/"):
        mime = "image/jpeg"
    name = _safe_name(file_name, config) or _safe_name(fallback_name + (mimetypes.guess_extension(mime) or ".bin"), config)
    directory = (config.root if config.root is not None else MEDIA_ROOT) / channel
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{uuid.uuid4().hex}-{name}"
    path.write_bytes(data)
    return ContentPart(
        type="image" if mime in config.image_mimes else "file",
        path=str(path.resolve()),
        file_name=name,
        mime_type=mime,
        size_bytes=len(data),
    )


def download_media(url: str, *, client, allowed_domains: tuple[str, ...], config: MediaConfig | None = None) -> bytes:
    """只读平台 CDN 的 HTTPS 地址；不跟随重定向，也不下载超限内容。"""
    config = config or MediaConfig()
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not any(
        host == domain or host.endswith("." + domain) for domain in allowed_domains
    ):
        raise ValueError("附件地址不在平台 CDN 允许范围")
    with client.stream("GET", url, timeout=config.timeout_seconds, follow_redirects=False) as response:
        response.raise_for_status()
        if int(response.headers.get("content-length") or 0) > config.max_bytes:
            raise ValueError(f"附件超过 {config.max_bytes / (1024 * 1024):g} MiB 限制")
        chunks = []
        size = 0
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > config.max_bytes:
                raise ValueError(f"附件超过 {config.max_bytes / (1024 * 1024):g} MiB 限制")
            chunks.append(chunk)
    return b"".join(chunks)
