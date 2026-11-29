import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

# 强制直连（不走代理）的域名后缀，写入 NO_PROXY 环境变量。
# requests（字幕 API / 短链解析）与 yt-dlp（视频下载）都会 honor NO_PROXY：
# - requests: merge_environment_settings → should_bypass_proxies → proxy_bypass_environment
# - yt-dlp:   select_proxy → proxy_bypass_environment
# 域名后缀匹配规则：条目带前导点或不带都行，Python 的 proxy_bypass_environment
# 按 value.endswith(host) 逻辑匹配，写 ".bilibili.com" 可同时命中
# api.bilibili.com / www.bilibili.com / upos-*.bilivideo.com（CDN 在 bilivideo.com）。
BYPASS_DOMAINS = [
    ".bilibili.com",   # 主站 + api.bilibili.com（字幕/播放 API）
    ".bilivideo.com",  # 视频/音频 CDN（upos-sz-mirror*.bilivideo.com）
    ".biliapi.net",    # CDN 调度备用域
    ".hdslb.com",      # 图片/封面 CDN（i0.hdslb.com 等）
    "b23.tv",          # 短链域名（url_parser.resolve_bilibili_short_url）
]


class ProxyConfigManager:
    """全局代理配置，存 JSON 文件，支持前端动态修改。

    作用范围：LLM API + 转写 API（Groq 等）+ yt-dlp 视频下载。
    优先级：配置文件里 enabled=true 的 url > 环境变量 HTTP_PROXY/HTTPS_PROXY/ALL_PROXY。
    这样桌面端/web 用户在设置页填，docker/服务器部署用环境变量兜底。

    B 站流量始终直连不走代理：B 站是国内 CDN，走代理（尤其是境外节点）
    容易被 CDN 风控/掐断，见 logs 里 "876464 bytes read, 36814024 more
    expected. Giving up after 3 retries" 的下载断流记录。
    """

    def __init__(self, filepath: str = "config/proxy.json"):
        self.path = Path(filepath)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def _read(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {}
        try:
            with self.path.open("r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _write(self, data: Dict[str, Any]):
        with self.path.open("w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    def get_config(self) -> Dict[str, Any]:
        data = self._read()
        return {
            "enabled": bool(data.get("enabled", False)),
            "url": data.get("url", "") or "",
        }

    def update_config(self, enabled: bool, url: Optional[str] = None) -> Dict[str, Any]:
        data = self._read()
        data["enabled"] = bool(enabled)
        if url is not None:
            data["url"] = url.strip()
        self._write(data)
        return self.get_config()

    def get_proxy_url(self) -> Optional[str]:
        """返回当前生效的代理 URL；没有则 None。

        - 配置文件 enabled=true 且 url 非空 → 用配置的 url
        - 否则回退到环境变量（标准的 HTTP_PROXY / HTTPS_PROXY / ALL_PROXY，大小写都认）
        """
        cfg = self.get_config()
        if cfg["enabled"] and cfg["url"]:
            return cfg["url"]
        for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            val = os.environ.get(key)
            if val:
                return val
        return None

    def apply_to_env(self) -> Optional[str]:
        """把当前生效的代理 URL 写进进程环境变量，返回生效的 url（无则 None）。

        为什么需要（issue #417）：huggingface_hub / requests 这类库**只认**环境变量
        HTTP_PROXY / HTTPS_PROXY / ALL_PROXY，不读我们 UI 配置文件。whisper 模型用
        snapshot_download 从 HuggingFace 拉取，如果用户只在设置页填了代理，下载根本
        不走代理 —— 就是用户说的「Docker 容器里代理没生效」。在下载前/启动时调用本
        方法，把 UI 配的代理 export 到环境变量，HF 下载就能复用同一个代理。

        大小写别名都写，覆盖不同库的读取习惯。

        同时写入 NO_PROXY（BYPASS_DOMAINS）：代理通过环境变量传播后，B 站的
        请求（yt-dlp 下载、字幕 API、短链解析）也会被"顺带"送进代理，而 B 站
        国内 CDN 对境外代理出口有风控，传输中途掐流（下载断流）。
        requests 和 yt-dlp 都 honor NO_PROXY，按域名后缀匹配放行直连。
        注意：无论本方法有没有代理可导出，NO_PROXY 都要写——用户的 shell 里
        可能自带 HTTP_PROXY，B 站直连策略必须无条件生效。
        """
        self._apply_no_proxy()
        url = self.get_proxy_url()
        if not url:
            return None
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                    "http_proxy", "https_proxy", "all_proxy"):
            os.environ[key] = url
        return url

    @staticmethod
    def ensure_no_proxy() -> None:
        """确保 NO_PROXY（B 站直连域名）已写入环境变量。

        供 B 站网络路径入口（BilibiliDownloader / BilibiliSubtitleFetcher）在
        main.py 之外兜底调用；幂等，重复调用只做一次字符串拼接。
        """
        ProxyConfigManager._apply_no_proxy()

    @staticmethod
    def _apply_no_proxy() -> None:
        """把 BYPASS_DOMAINS 合并进进程的 NO_PROXY / no_proxy 环境变量。

        合并而非覆盖：用户可能已经自己配了 NO_PROXY（比如内网直连），
        不能抹掉。大小写都写（Linux 大小写敏感，有的库只认其一）。
        """
        existing = os.environ.get("NO_PROXY", "") or os.environ.get("no_proxy", "")
        items = [x.strip() for x in existing.split(",") if x.strip()]
        for domain in BYPASS_DOMAINS:
            if domain not in items:
                items.append(domain)
        value = ",".join(items)
        os.environ["NO_PROXY"] = value
        os.environ["no_proxy"] = value
