"""Cloudflare Gateway Adblock Updater.

从脚本同目录的 sources.yml 读取多个上游域名黑名单，合并去重后生成
Cloudflare Gateway 的域名列表和一条拦截策略。每次运行会清理未被任何
策略引用的孤儿分片；其它历史资源不在本脚本职责内。

Original script by SeriousHoax (MIT).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import os
import re
import sys
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Sequence

import aiohttp
import requests
import yaml

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("adblock-gateway")

# 每个 Gateway 列表承载的域名数量（默认值，可用 SYNC_CHUNK_SIZE 覆盖）
CHUNK_SIZE = 1000
# Cloudflare 限制：标准版单列表 1000 条，企业版 5000 条
MAX_CHUNK_SIZE = 5000
# Cloudflare Gateway 策略表达式字符上限
MAX_EXPRESSION_CHARS = 140_000
MAX_RETRIES = 3
BACKOFF_FACTOR = 5
# Gateway API 调用间隔（秒）
REQUEST_INTERVAL = 0.5

# 策略名称与列表前缀共用同一个基名，可通过环境变量 SYNC_NAME 配置
# 默认策略名为 auto_adblock，列表名为 auto_adblock_list_0001、auto_adblock_list_0002...
DEFAULT_NAME = "auto_adblock"
# 1-9999 预留给自定义策略，数值越小优先级越高
POLICY_PRIORITY = 10000

# Hagezi 与 anti-AD 的版本头格式
VERSION_HEADERS = ("# Version:", "#VER=")
# 从策略描述中提取版本信息与列表上限
VERSION_RE = re.compile(r",\s*Version:\s*(.+)$")
LIMIT_RE = re.compile(r"Limit:\s*max_lists=(\d+)")
DOMAIN_RE = re.compile(r"(?i)^([a-z0-9]+(-+[a-z0-9]+)*\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class CloudflareAPIError(RuntimeError):
    """Cloudflare API 调用失败，或返回了不可用结果。"""


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"环境变量 {name} 必须为整数，当前值: {raw}")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise SystemExit(f"环境变量 {name} 必须为 true 或 false，当前值: {raw}")


@dataclass(frozen=True)
class Config:
    """运行配置，全部来自环境变量。"""

    token: str
    account_id: str
    timeout: int = 30
    concurrency: int = 5
    chunk_size: int = CHUNK_SIZE
    max_lists: int = 0
    name: str = DEFAULT_NAME
    rebuild: bool = False
    check_versions: bool = True

    @property
    def list_prefix(self) -> str:
        return f"{self.name}_list_"

    @classmethod
    def from_env(cls) -> "Config":
        token = os.environ.get("CF_API_TOKEN", "").strip()
        account_id = os.environ.get("CF_ACCOUNT_ID", "").strip()
        missing = [
            name for name, value in (("CF_API_TOKEN", token), ("CF_ACCOUNT_ID", account_id))
            if not value
        ]
        if missing:
            raise SystemExit(f"缺少环境变量: {', '.join(missing)}")
        if any(char.isspace() for char in token):
            raise SystemExit("环境变量 CF_API_TOKEN 不能包含空白字符")
        if not re.fullmatch(r"[0-9a-fA-F]{32}", account_id):
            raise SystemExit("环境变量 CF_ACCOUNT_ID 应为 32 位十六进制 Account ID")

        timeout = _env_int("SYNC_TIMEOUT", 30)
        concurrency = _env_int("SYNC_CONCURRENCY", 5)
        chunk_size = _env_int("SYNC_CHUNK_SIZE", CHUNK_SIZE)
        max_lists = _env_int("SYNC_MAX_LISTS", 0)
        if timeout <= 0:
            raise SystemExit("环境变量 SYNC_TIMEOUT 必须大于 0")
        if concurrency <= 0:
            raise SystemExit("环境变量 SYNC_CONCURRENCY 必须大于 0")
        if not 1 <= chunk_size <= MAX_CHUNK_SIZE:
            raise SystemExit(f"环境变量 SYNC_CHUNK_SIZE 必须在 1-{MAX_CHUNK_SIZE} 之间")
        if max_lists < 0:
            raise SystemExit("环境变量 SYNC_MAX_LISTS 不能小于 0（0 表示不限制）")

        name = os.environ.get("SYNC_NAME", "").strip() or DEFAULT_NAME
        if any(char.isspace() for char in name):
            raise SystemExit("环境变量 SYNC_NAME 不能包含空白字符")
        if name.endswith("_"):
            raise SystemExit("环境变量 SYNC_NAME 不能以下划线结尾（列表名会在此基础上追加 _list_0001）")
        if len(name) > 40:
            raise SystemExit("环境变量 SYNC_NAME 过长（列表名称上限 50 字符，需预留 _list_0000 后缀 10 字符）")

        return cls(
            token=token,
            account_id=account_id,
            timeout=timeout,
            concurrency=concurrency,
            chunk_size=chunk_size,
            max_lists=max_lists,
            name=name,
            rebuild=_env_bool("SYNC_REBUILD", False),
            check_versions=_env_bool("SYNC_CHECK_VERSIONS", True),
        )


@dataclass(frozen=True)
class Source:
    """一个域名来源：urls 为远程地址（按顺序回退），file 为同目录本地文件，二者互斥。"""

    name: str
    urls: tuple[str, ...] = ()
    file: Optional[str] = None


# 上游配置文件固定放在脚本同目录下
SOURCES_FILE = Path(__file__).with_name("sources.yml")


def local_version(content: str) -> str:
    """本地文件来源使用内容 SHA256 前 12 位作为版本号。"""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]


def load_sources(path: Path = SOURCES_FILE) -> tuple[Source, ...]:
    """从 YAML 读取上游配置并校验字段，返回 Source 元组。"""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        raise CloudflareAPIError(f"读取上游配置失败 ({path}): {exc}")
    except yaml.YAMLError as exc:
        raise CloudflareAPIError(f"上游配置 YAML 格式错误 ({path}): {exc}")

    items = data.get("sources") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        raise CloudflareAPIError(f"{path}: 顶层必须包含非空的 sources 列表")

    sources: list[Source] = []
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise CloudflareAPIError(f"{path}: sources 第 {index} 项必须是映射")
        name = item.get("name")
        urls = item.get("urls")
        file_value = item.get("file")
        if not isinstance(name, str) or not name.strip():
            raise CloudflareAPIError(f"{path}: sources 第 {index} 项缺少有效的 name")
        name = name.strip()
        if ";" in name or "=" in name:
            raise CloudflareAPIError(f"{path}: 源名称不能包含 ';' 或 '=': {name}")
        if urls is not None and file_value is not None:
            raise CloudflareAPIError(f"{path}: 源 {name} 不能同时配置 urls 与 file")
        if file_value is not None:
            if not isinstance(file_value, str) or not file_value.strip():
                raise CloudflareAPIError(f"{path}: 源 {name} 的 file 必须是非空相对路径")
            file_value = file_value.strip()
            rel = Path(file_value)
            if rel.is_absolute() or ".." in rel.parts:
                raise CloudflareAPIError(f"{path}: 源 {name} 的 file 必须是同目录下的相对路径")
            if not (path.parent / rel).is_file():
                raise CloudflareAPIError(f"{path}: 源 {name} 的 file 文件不存在: {file_value}")
            sources.append(Source(name=name, file=file_value))
            continue
        if not isinstance(urls, list) or not urls or not all(isinstance(url, str) for url in urls):
            raise CloudflareAPIError(f"{path}: 源 {name} 必须配置非空的 urls 列表或 file")
        cleaned = [url.strip() for url in urls]
        if any(not url.startswith(("http://", "https://")) for url in cleaned):
            raise CloudflareAPIError(f"{path}: 源 {name} 的 urls 仅支持 http/https 地址")
        sources.append(Source(name=name, urls=tuple(cleaned)))
    duplicated = sorted({source.name for source in sources if sum(s.name == source.name for s in sources) > 1})
    if duplicated:
        raise CloudflareAPIError(f"{path}: 源名称重复: {', '.join(duplicated)}")
    return tuple(sources)


# ── 上游纯文本列表读取（少量请求，保持同步实现） ─────────────────────────────


def download_source(bl: Source, timeout: int) -> Optional[str]:
    """本地来源读取文件；远程来源依次尝试主地址与备用地址，返回列表全文。"""
    if bl.file:
        path = SOURCES_FILE.parent / bl.file
        log.info("读取本地来源 %s: %s", bl.name, path)
        try:
            return path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            log.warning("读取本地来源失败 (%s): %s", path, exc)
            return None
    for index, url in enumerate(bl.urls, 1):
        log.info("下载 %s (%s/%s): %s", bl.name, index, len(bl.urls), url)
        try:
            response = requests.get(url, timeout=timeout)
            if response.status_code == 200:
                log.info("已下载 %s: %s", bl.name, url)
                return response.text
        except requests.RequestException as exc:
            log.warning("下载失败 (%s): %s", url, exc)
    return None


def _header_version(line: str) -> Optional[str]:
    """识别 '# Version: X'（Hagezi）或 '#VER=X'（anti-AD）两种版本头。"""
    for tag in VERSION_HEADERS:
        if line.startswith(tag):
            return line[len(tag):].strip()
    return None


def fetch_remote_version(bl: Source, timeout: int) -> Optional[str]:
    """本地来源按内容哈希取版本；远程来源流式读取头部版本号。"""
    if bl.file:
        try:
            content = (SOURCES_FILE.parent / bl.file).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            log.warning("读取本地来源失败 (%s): %s", bl.file, exc)
            return None
        return local_version(content)
    for url in bl.urls:
        try:
            with requests.get(url, timeout=timeout, stream=True) as response:
                if response.status_code != 200:
                    continue
                for index, raw in enumerate(response.iter_lines(decode_unicode=True)):
                    # 版本头只出现在文件开头
                    if index > 15:
                        break
                    version = _header_version(raw.strip())
                    if version:
                        return version
        except requests.RequestException as exc:
            log.warning("版本检查失败 (%s): %s", url, exc)
    return None


def parse_source(content: str) -> tuple[list[str], Optional[str]]:
    """解析域名与版本号；域名统一转小写、去重并排序返回，保证分片归属稳定。"""
    domains: set[str] = set()
    version: Optional[str] = None
    for raw in content.splitlines():
        line = raw.strip()
        if not line:
            continue
        header = _header_version(line)
        if header is not None:
            version = version or header
        elif len(line) <= 253 and DOMAIN_RE.match(line):
            domains.add(line.lower())
    return sorted(domains), version


def chunks(items: Sequence[str], size: int = CHUNK_SIZE) -> list[list[str]]:
    return [list(items[i:i + size]) for i in range(0, len(items), size)]


def load_targets(config: Config, sources: Sequence[Source]) -> tuple[list[str], dict[str, str]]:
    """按 sources.yml 顺序合并：首个来源为基准，后续来源仅追加未重合域名，达上限后跳过后续列表下载。"""
    log.info("按顺序处理 %s 个上游源...", len(sources))
    cap = config.max_lists * config.chunk_size if config.max_lists > 0 else None
    selected: set[str] = set()
    versions: dict[str, str] = {}
    total_discarded = 0
    dropped_examples: list[str] = []
    skipped_sources: list[str] = []

    for index, source in enumerate(sources):
        if cap is not None and len(selected) >= cap and index > 0:
            version = fetch_remote_version(source, config.timeout) or "unknown"
            versions[source.name] = version
            skipped_sources.append(source.name)
            log.warning("%s: 已达上限 %s，跳过该来源的数据读取（版本 %s）",
                        source.name, f"{cap:,}", version)
            continue

        content = download_source(source, config.timeout)
        if content is None:
            raise CloudflareAPIError(f"{source.name}: 上游地址不可用或本地文件读取失败")
        domains, version = parse_source(content)
        if source.file:
            version = local_version(content)
        versions[source.name] = version or "unknown"
        log.info("%s: 解析 %s 个域名，版本 %s",
                 source.name, f"{len(domains):,}", versions[source.name])
        if not domains and not source.file:
            raise CloudflareAPIError(f"{source.name}: 源内容为空，中止同步以防误删")

        duplicate = added = discarded = 0
        for domain in domains:
            if domain in selected:
                duplicate += 1
                continue
            if cap is not None and len(selected) >= cap:
                discarded += 1
                if len(dropped_examples) < 5:
                    dropped_examples.append(domain)
                continue
            selected.add(domain)
            added += 1
        total_discarded += discarded
        log.info("%s: 输入 %s，重合舍弃 %s，新增 %s，超限舍弃 %s",
                 source.name, f"{len(domains):,}", f"{duplicate:,}",
                 f"{added:,}", f"{discarded:,}")

    log.info("合并完成: 共保留 %s 个唯一域名", f"{len(selected):,}")
    if cap is not None and (total_discarded or skipped_sources):
        detail = []
        if total_discarded:
            detail.append(f"超限丢弃 {total_discarded:,} 个域名")
        if dropped_examples:
            detail.append(f"示例: {', '.join(dropped_examples)}")
        if skipped_sources:
            detail.append(f"跳过来源: {', '.join(skipped_sources)}")
        log.warning("已达到列表上限 %s（SYNC_MAX_LISTS=%s × SYNC_CHUNK_SIZE=%s）；%s",
                    f"{cap:,}", config.max_lists, config.chunk_size, "；".join(detail))
    return sorted(selected), versions


# ── 策略描述与版本记录 ───────────────────────────────────────────────────────


def encode_versions(versions: dict[str, str]) -> str:
    """编码为 name=version;name=version，写入策略描述用于下次比对。"""
    return ";".join(f"{name}={version}" for name, version in versions.items())


def decode_versions(description: Optional[str]) -> dict[str, str]:
    """从策略描述中还原各源版本号。"""
    match = VERSION_RE.search(description or "")
    if not match:
        return {}
    result: dict[str, str] = {}
    for item in match.group(1).split(";"):
        name, sep, version = item.partition("=")
        if sep:
            result[name.strip()] = version.strip()
    return result


def describe_policy(sources: Sequence[Source], list_count: int, domain_count: int,
                    versions: dict[str, str], max_lists: int) -> str:
    names = " + ".join(source.name for source in sources)
    return (
        f"Block domains from {names} ({list_count} lists, {domain_count} domains), "
        f"Limit: max_lists={max_lists}, Version: {encode_versions(versions)}"
    )


def decode_max_lists(description: Optional[str]) -> Optional[int]:
    match = LIMIT_RE.search(description or "")
    return int(match.group(1)) if match else None


def update_reason(rules: Sequence[dict], config: Config,
                  sources: Sequence[Source]) -> tuple[Optional[str], dict[str, str]]:
    """判断是否需要同步，返回 (原因, 上游版本)；原因为 None 表示已是最新。"""
    if config.rebuild:
        return "全量重建", {}
    if not config.check_versions:
        return "已禁用版本检查", {}

    log.info("检查上游版本...")
    versions: dict[str, str] = {}
    for bl in sources:
        versions[bl.name] = fetch_remote_version(bl, config.timeout) or "unknown"
    log.info("上游版本: %s", encode_versions(versions))
    unknown = [name for name, version in versions.items() if version == "unknown"]
    if unknown:
        return f"上游版本未知: {', '.join(unknown)}", versions

    policy = next((rule for rule in rules if rule["name"] == config.name), None)
    if not policy:
        return "策略不存在", versions

    known = decode_versions(policy.get("description"))
    if known != versions:
        changed = [
            f"{name}: {known.get(name, '-')} -> {version}"
            for name, version in versions.items()
            if known.get(name) != version
        ]
        return f"版本变化 ({'; '.join(changed)})", versions

    known_max_lists = decode_max_lists(policy.get("description"))
    if known_max_lists != config.max_lists:
        return f"列表上限变化 {known_max_lists} -> {config.max_lists}", versions

    if policy.get("precedence") != POLICY_PRIORITY:
        return f"优先级变化 {policy.get('precedence')} -> {POLICY_PRIORITY}", versions
    return None, versions


# ── Cloudflare Gateway 客户端 ────────────────────────────────────────────────


class GatewayAPI:
    """Gateway 规则、列表与列表条目的最小异步封装。"""

    def __init__(self, session: aiohttp.ClientSession, config: Config) -> None:
        self._session = session
        self._timeout = aiohttp.ClientTimeout(total=config.timeout)
        self._base = f"https://api.cloudflare.com/client/v4/accounts/{config.account_id}/gateway"
        self._gate = asyncio.Semaphore(config.concurrency)

    async def _send(self, method: str, path: str, payload: Optional[dict] = None,
                    params: Optional[dict] = None) -> tuple[int, dict]:
        """带退避重试的请求；429/5xx/网络错误重试，400 不重试。"""
        url = self._base + path
        last: object = None
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                async with self._session.request(
                    method, url, json=payload, params=params, timeout=self._timeout
                ) as response:
                    status = response.status
                    try:
                        body = await response.json(content_type=None)
                    except (aiohttp.ContentTypeError, ValueError):
                        body = {"success": False, "raw": await response.text()}

                    if status == 429:
                        wait = _retry_after(response, BACKOFF_FACTOR * 2 ** (attempt - 1))
                        log.warning("%s %s 触发限流，%s 秒后重试 (%s/%s)",
                                    method, path, wait, attempt, MAX_RETRIES)
                        await asyncio.sleep(wait)
                        last = "HTTP 429"
                        continue
                    if status >= 500 and attempt < MAX_RETRIES:
                        wait = BACKOFF_FACTOR * 2 ** (attempt - 1)
                        log.warning("%s %s 返回 %s，%s 秒后重试 (%s/%s)",
                                    method, path, status, wait, attempt, MAX_RETRIES)
                        await asyncio.sleep(wait)
                        last = f"HTTP {status}"
                        continue
                    if status != 400:
                        await asyncio.sleep(REQUEST_INTERVAL)
                    return status, body
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last = exc
                if attempt == MAX_RETRIES:
                    break
                wait = BACKOFF_FACTOR * 2 ** (attempt - 1)
                log.warning("%s %s 请求异常 (%s)，%s 秒后重试 (%s/%s)",
                            method, path, exc, wait, attempt, MAX_RETRIES)
                await asyncio.sleep(wait)
        raise CloudflareAPIError(f"{method} {path} 重试 {MAX_RETRIES} 次后仍失败: {last}")

    async def _call(self, method: str, path: str, payload: Optional[dict] = None,
                    params: Optional[dict] = None) -> dict:
        status, body = await self._send(method, path, payload, params)
        if status != 200 or not body.get("success"):
            detail = body.get("errors") or body.get("raw") or body
            raise CloudflareAPIError(f"{method} {path} -> HTTP {status}: {detail}")
        return body

    async def _paged(self, path: str, per_page: int = 100) -> list[dict]:
        """自动翻页取回全部结果；兼容不支持分页或重复返回相同页的接口。"""
        items: list[dict] = []
        seen: set[object] = set()
        page = 1
        while True:
            body = await self._call("GET", path, params={"per_page": per_page, "page": page})
            batch = body.get("result") or []
            new_items: list[dict] = []
            for item in batch:
                key = item.get("id") or item.get("value")
                if key is not None:
                    if key in seen:
                        continue
                    seen.add(key)
                new_items.append(item)
            items.extend(new_items)
            if not batch or not new_items:
                return items
            info = body.get("result_info") or {}
            total = info.get("total_count")
            if total is not None:
                if page * info.get("per_page", per_page) >= total:
                    return items
            elif len(batch) < per_page:
                return items
            page += 1

    async def rules(self) -> list[dict]:
        return await self._paged("/rules")

    async def lists(self) -> list[dict]:
        return await self._paged("/lists")

    async def list_items(self, list_id: str) -> list[str]:
        return [item["value"] for item in await self._paged(f"/lists/{list_id}/items", 1000)]

    async def create_rule(self, payload: dict) -> None:
        await self._call("POST", "/rules", payload)

    async def update_rule(self, rule_id: str, payload: dict) -> None:
        await self._call("PUT", f"/rules/{rule_id}", payload)

    async def delete_rule(self, rule_id: str) -> None:
        await self._call("DELETE", f"/rules/{rule_id}")

    async def create_list(self, name: str, description: str, domains: Sequence[str]) -> str:
        payload = {
            "name": name,
            "type": "DOMAIN",
            "description": description,
            "items": [{"value": domain} for domain in domains],
        }
        async with self._gate:
            body = await self._call("POST", "/lists", payload)
        return body["result"]["id"]

    async def delete_list(self, list_id: str) -> None:
        async with self._gate:
            await self._call("DELETE", f"/lists/{list_id}")

    async def patch_list(self, list_id: str, remove: Sequence[str], append: Sequence[str]) -> None:
        """增量更新列表条目；删除已不存在的域名视为成功。"""
        if not remove and not append:
            return
        payload: dict[str, Any] = {}
        if remove:
            payload["remove"] = list(remove)
        if append:
            payload["append"] = [{"value": domain} for domain in append]

        async with self._gate:
            status, body = await self._send("PATCH", f"/lists/{list_id}", payload)
        if status == 200 and body.get("success"):
            return
        errors = body.get("errors") or []
        if status == 400 and errors and all("not found in list" in e.get("message", "") for e in errors):
            return
        raise CloudflareAPIError(f"PATCH /lists/{list_id} -> HTTP {status}: {errors or body}")


def _retry_after(response: aiohttp.ClientResponse, fallback: int) -> int:
    try:
        return int(response.headers.get("Retry-After", fallback))
    except ValueError:
        return fallback


# ── 同步逻辑：统一的去重列表池 + 单一策略 ─────────────────────────────────────


def _chunk_number(lst: dict, list_prefix: str) -> int:
    suffix = lst["name"][len(list_prefix):]
    return int(suffix) if suffix.isdigit() else 999_999


async def _gather_progress(awaitables: Sequence[Any], label: str) -> list[Any]:
    """并发执行并返回原顺序结果（异常作为结果返回），每约 10% 输出进度。"""
    total = len(awaitables)
    if not total:
        return []
    step = max(1, total // 10)
    done = 0

    async def track(awaitable: Any) -> Any:
        nonlocal done
        try:
            return await awaitable
        finally:
            done += 1
            if total >= 10 and (done % step == 0 or done == total):
                log.info("%s: %s/%s", label, done, total)

    return await asyncio.gather(*(track(item) for item in awaitables),
                                return_exceptions=True)


async def delete_lists(api: GatewayAPI, lists: Sequence[dict]) -> int:
    """尽力删除列表；残留空列表无害，部分失败只记录警告。"""
    if not lists:
        return 0
    log.info("开始删除 %s 个列表...", len(lists))

    async def remove(lst: dict) -> bool:
        try:
            await api.delete_list(lst["id"])
            return True
        except Exception as exc:
            log.warning("删除列表失败 (%s): %s", lst.get("name", lst["id"]), exc)
            return False

    results = await _gather_progress([remove(lst) for lst in lists], "删除列表进度")
    return sum(1 for ok in results if ok)


async def create_lists(api: GatewayAPI, parts: Sequence[Sequence[str]],
                       first_number: int, total_hint: int,
                       list_prefix: str, policy_name: str) -> list[str]:
    """按分片批量创建列表；任一片失败即中止，避免策略引用不完整数据。"""
    if not parts:
        return []
    total = len(parts)
    log.info("开始创建 %s 个分片列表（前缀 %s）...", total, list_prefix)

    async def create(offset: int, part: Sequence[str]) -> str:
        number = first_number + offset
        return await api.create_list(
            f"{list_prefix}{number:04d}",
            f"{policy_name} chunk {number:04d}/{total_hint:04d}",
            part,
        )

    results = await _gather_progress(
        [create(offset, part) for offset, part in enumerate(parts)], "创建分片进度"
    )
    failures = [result for result in results if isinstance(result, BaseException)]
    if failures:
        # 创建失败时回滚本次已创建的分片，避免留下孤儿列表占用账号配额
        created = [result for result in results if isinstance(result, str)]
        if created:
            log.warning("分片创建失败，回滚已创建的 %s 个列表", len(created))
            await asyncio.gather(
                *(api.delete_list(list_id) for list_id in created), return_exceptions=True
            )
        detail = str(failures[0])
        hint = ""
        if "2017" in detail or "Maximum number of lists reached" in detail:
            hint = (
                "；账号 Gateway 列表数量已达上限：请清理旧列表、提升账号配额，"
                "或在确认单列表条目上限允许后调大 SYNC_CHUNK_SIZE"
            )
        raise CloudflareAPIError(f"{len(failures)}/{len(parts)} 个分片创建失败: {detail}{hint}")
    return list(results)


async def apply_patches(api: GatewayAPI, patches: dict[str, dict[str, list[str]]]) -> tuple[int, int, int]:
    """并发执行列表增删；任一失败即抛错，不再静默成功。"""
    jobs = [(list_id, patch) for list_id, patch in patches.items()
            if patch["remove"] or patch["append"]]
    if not jobs:
        return 0, 0, 0
    log.info("开始更新 %s 个分片...", len(jobs))
    results = await _gather_progress(
        [api.patch_list(list_id, patch["remove"], patch["append"]) for list_id, patch in jobs],
        "分片更新进度",
    )
    failures = [result for result in results if isinstance(result, BaseException)]
    if failures:
        raise CloudflareAPIError(f"{len(failures)}/{len(jobs)} 个列表更新失败: {failures[0]}")
    removed = sum(len(patch["remove"]) for _, patch in jobs)
    added = sum(len(patch["append"]) for _, patch in jobs)
    return len(jobs), removed, added


async def cleanup_stale(api: GatewayAPI, lists: Sequence[dict],
                        rules: Sequence[dict], list_prefix: str) -> tuple[bool, int]:
    """清理未被任何策略引用的孤儿分片，返回 (是否有删除成功, 失败数量)。"""
    log.info("检查孤儿分片...")
    # 任何策略（含用户自定义策略）引用的列表都保留；Cloudflare 列表 ID 带连字符
    referenced: set[str] = set()
    for rule in rules:
        referenced.update(re.findall(r"\$([\w-]+)", str(rule.get("traffic", ""))))
    orphans = [
        lst for lst in lists
        if lst["name"].startswith(list_prefix) and lst["id"] not in referenced
    ]
    if not orphans:
        log.info("未发现孤儿分片")
        return False, 0
    log.info("删除孤儿分片 %s 个", len(orphans))
    deleted = await delete_lists(api, orphans)
    return deleted > 0, len(orphans) - deleted


async def upsert_policy(api: GatewayAPI, list_ids: Sequence[str], domain_count: int,
                        rules: Sequence[dict], versions: dict[str, str],
                        sources: Sequence[Source], config: Config) -> None:
    """创建或更新唯一的拦截策略，使其引用全部分片列表。"""
    if not list_ids:
        raise CloudflareAPIError("没有可引用的列表，放弃更新策略")
    traffic = " or ".join(f"any(dns.domains[*] in ${list_id})" for list_id in list_ids)
    if len(traffic) > MAX_EXPRESSION_CHARS:
        raise CloudflareAPIError(
            f"策略表达式长度 {len(traffic)} 超过 Cloudflare 上限 {MAX_EXPRESSION_CHARS}，"
            "请调大 SYNC_CHUNK_SIZE 以减少分片数"
        )
    payload = {
        "action": "block",
        "description": describe_policy(sources, len(list_ids), domain_count, versions,
                                       config.max_lists),
        "enabled": True,
        "filters": ["dns"],
        "name": config.name,
        "precedence": POLICY_PRIORITY,
        "traffic": traffic,
    }
    existing = next((rule for rule in rules if rule["name"] == config.name), None)
    if existing:
        log.info("更新策略 %s: %s 个分片，%s 个域名", config.name, len(list_ids), f"{domain_count:,}")
        await api.update_rule(existing["id"], payload)
    else:
        log.info("创建策略 %s: %s 个分片，%s 个域名", config.name, len(list_ids), f"{domain_count:,}")
        await api.create_rule(payload)
    log.info("策略 %s 已生效", config.name)


async def sync(api: GatewayAPI, config: Config, cached_lists: Sequence[dict],
               cached_rules: Sequence[dict], sources: Sequence[Source]) -> tuple[int, int]:
    """拉取全部上游，按需全量重建或增量同步。"""
    target, versions = load_targets(config, sources)
    log.info("目标域名 %s 个，分片大小 %s", f"{len(target):,}", config.chunk_size)
    existing = sorted(
        (lst for lst in cached_lists if lst["name"].startswith(config.list_prefix)),
        key=lambda lst: _chunk_number(lst, config.list_prefix),
    )
    log.info("发现 %s 个现有分片列表（前缀 %s）", len(existing), config.list_prefix)
    # 调小 SYNC_CHUNK_SIZE 后，旧分片可能超过新上限；此时重建以重新均匀分片
    oversized = any(
        isinstance(lst.get("count"), int) and lst["count"] > config.chunk_size
        for lst in existing
    )
    if config.rebuild or oversized:
        if oversized and not config.rebuild:
            log.info("存在超过 SYNC_CHUNK_SIZE=%s 的分片，执行全量重建", config.chunk_size)
        return await rebuild_all(api, target, versions, existing, cached_rules,
                                 config, sources)
    return await diff_sync(api, target, versions, existing, cached_rules,
                           config, sources)


async def rebuild_all(api: GatewayAPI, target: Sequence[str], versions: dict[str, str],
                      existing: Sequence[dict], rules: Sequence[dict],
                      config: Config, sources: Sequence[Source]) -> tuple[int, int]:
    """全量重建：先删策略（否则列表不可删），再删旧列表并重新分片创建。"""
    chunk_size = config.chunk_size
    if not target:
        raise CloudflareAPIError("目标域名为空，拒绝全量重建")
    log.info("全量重建: 删除旧策略与 %s 个旧列表", len(existing))
    known = list(rules)
    policy = next((rule for rule in known if rule["name"] == config.name), None)
    if policy:
        log.info("删除旧策略: %s", config.name)
        try:
            await api.delete_rule(policy["id"])
            known = [rule for rule in known if rule["id"] != policy["id"]]
        except CloudflareAPIError as exc:
            log.warning("删除旧策略失败: %s", exc)

    await delete_lists(api, existing)
    parts = chunks(target, chunk_size)
    new_ids = await create_lists(api, parts, first_number=1, total_hint=len(parts),
                                 list_prefix=config.list_prefix,
                                 policy_name=config.name)
    await upsert_policy(api, new_ids, len(target), known, versions, sources, config)
    return len(target), len(new_ids)


async def diff_sync(api: GatewayAPI, target: Sequence[str], versions: dict[str, str],
                    existing: Sequence[dict], rules: Sequence[dict],
                    config: Config, sources: Sequence[Source]) -> tuple[int, int]:
    """增量同步：读取远端分片 → 计算差集 → 增删改 → 必要时补齐新分片。"""
    chunk_size = config.chunk_size
    wanted = set(target)

    # 1. 读取远端现状：域名出现的分片、域名首次归属、各分片容量
    owner: dict[str, str] = {}
    occurrences: dict[str, list[str]] = {}
    capacity: dict[str, int] = {}
    if existing:
        log.info("读取现有 %s 个分片内容...", len(existing))
        contents = await _gather_progress(
            [api.list_items(lst["id"]) for lst in existing], "读取分片进度"
        )
        failures = [result for result in contents if isinstance(result, BaseException)]
        if failures:
            raise CloudflareAPIError(f"读取现有分片失败: {failures[0]}")
        log.info("已读取现有分片内容: %s 个域名", f"{sum(len(domains) for domains in contents):,}")
        for lst, domains in zip(existing, contents):
            capacity[lst["id"]] = len(domains)
            for domain in domains:
                owner.setdefault(domain, lst["id"])
                holders = occurrences.setdefault(domain, [])
                if lst["id"] not in holders:
                    holders.append(lst["id"])

    # 2. 与目标集合求差集
    to_remove = sorted(set(occurrences) - wanted)
    to_add = sorted(wanted - set(occurrences))
    log.info("差异: 删除 %s，新增 %s，不变 %s", len(to_remove), len(to_add),
             len(target) - len(to_add))

    patches: dict[str, dict[str, list[str]]] = defaultdict(lambda: {"remove": [], "append": []})
    for domain in to_remove:
        for list_id in occurrences[domain]:
            patches[list_id]["remove"].append(domain)
            capacity[list_id] -= 1

    # 清理跨分片重复域名：保留首次归属，其余分片中的副本一并删除
    duplicate_count = 0
    for domain, holders in occurrences.items():
        if domain in wanted and len(holders) > 1:
            for list_id in holders[1:]:
                patches[list_id]["remove"].append(domain)
                capacity[list_id] -= 1
                duplicate_count += 1
    if duplicate_count:
        log.warning("发现跨分片重复域名 %s 处，已安排清理", duplicate_count)

    # 3. 收缩时排空尾部多余分片，使分片数收敛到 ceil(域名数 / chunk_size)
    ideal = max(1, math.ceil(len(wanted) / chunk_size))
    if len(existing) > ideal:
        surplus = existing[ideal:]
        log.info("分片收缩: %s -> %s，排空 %s 个分片", len(existing), ideal, len(surplus))
        for lst in surplus:
            list_id = lst["id"]
            members = [domain for domain, current in owner.items() if current == list_id]
            rehome = [domain for domain in members if domain in wanted]
            to_add.extend(rehome)
            for domain in rehome:
                del owner[domain]
            patches[list_id]["remove"] = members
            capacity[list_id] = 0

    # 4. 把新增域名填入仍有空位的保留分片
    for lst in existing[:ideal]:
        list_id = lst["id"]
        room = chunk_size - capacity.get(list_id, 0)
        if room <= 0 or not to_add:
            continue
        addition, to_add = to_add[:room], to_add[room:]
        patches[list_id]["append"] = addition
        capacity[list_id] += len(addition)

    # 5. 执行分片增删；剩余域名另建新分片
    patched, removed, added = await apply_patches(api, patches)
    if patched:
        log.info("已更新 %s 个分片 (-%s +%s)", patched, removed, added)

    new_ids: list[str] = []
    if to_add:
        numbers = [_chunk_number(lst, config.list_prefix) for lst in existing]
        last = max((num for num in numbers if num < 999_999), default=0)
        parts = chunks(to_add, chunk_size)
        new_ids = await create_lists(api, parts, first_number=last + 1,
                                     total_hint=last + len(parts),
                                     list_prefix=config.list_prefix,
                                     policy_name=config.name)

    # 6. 先更新策略（移除对空分片的引用），再删除被排空的分片
    survivors = [lst["id"] for lst in existing if capacity.get(lst["id"], 0) > 0]
    emptied = [lst for lst in existing if capacity.get(lst["id"], 0) == 0]
    final_ids = survivors + new_ids

    await upsert_policy(api, final_ids, len(target), rules, versions, sources, config)
    deleted = await delete_lists(api, emptied)
    log.info("同步完成: %s 个分片 (+%s 新建, -%s 删除)", len(final_ids), len(new_ids), deleted)
    return len(target), len(final_ids)


# ── 入口 ─────────────────────────────────────────────────────────────────────


async def main() -> int:
    config = Config.from_env()
    try:
        sources = load_sources()
    except CloudflareAPIError as exc:
        log.error("%s", exc)
        return 1
    started = time.time()
    log.info("Gateway 同步开始: name=%s rebuild=%s check_versions=%s concurrency=%s chunk_size=%s",
             config.name, config.rebuild, config.check_versions,
             config.concurrency, config.chunk_size)
    log.info("已加载上游源: %s", " + ".join(source.name for source in sources))

    headers = {"Authorization": f"Bearer {config.token}"}
    async with aiohttp.ClientSession(headers=headers) as session:
        api = GatewayAPI(session, config)
        log.info("获取现有 Gateway 规则与列表...")
        try:
            rules, lists = await api.rules(), await api.lists()
        except CloudflareAPIError as exc:
            log.error("获取现有规则/列表失败: %s", exc)
            return 1
        log.info("现有资源: %s 条规则，%s 个列表", len(rules), len(lists))

        # 每次运行都先清理未被任何策略引用的孤儿分片
        cleanup_changed, cleanup_failures = await cleanup_stale(
            api, lists, rules, config.list_prefix
        )
        if cleanup_failures:
            log.error("孤儿分片清理失败 %s 个", cleanup_failures)
        if cleanup_changed:
            try:
                rules, lists = await api.rules(), await api.lists()
            except CloudflareAPIError as exc:
                log.error("清理后刷新规则/列表失败: %s", exc)
                return 1

        reason, _ = update_reason(rules, config, sources)
        if reason is None:
            log.info("上游版本未变化，跳过同步")
            return 1 if cleanup_failures else 0
        log.info("开始同步: %s", reason)

        try:
            domains, list_count = await sync(api, config, lists, rules, sources)
        except CloudflareAPIError as exc:
            log.error("同步失败: %s", exc)
            return 1
        except Exception:
            log.exception("同步出现未预期错误")
            return 1

        log.info("全部完成: %s 个域名，%s 个分片，耗时 %.1fs",
                 f"{domains:,}", list_count, time.time() - started)
        return 1 if cleanup_failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
