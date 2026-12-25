"""Cloudflare Gateway Adblock Updater.

从脚本同目录的 sources.yml 读取多个上游域名黑名单，合并去重后生成
Cloudflare Gateway 的域名列表和一条拦截策略。每次运行会清理未被任何
策略引用的孤儿分片；其它历史资源不在本脚本职责内。

Original script by SeriousHoax (MIT).
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Sequence

import aiohttp
import requests
import yaml

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("sync-adblock")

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

# 统一的 Gateway 资源命名：一个策略引用全部去重后的分片列表
POLICY_NAME = "Gateway Adblock"
# 1-9999 预留给自定义策略，数值越小优先级越高
POLICY_PRIORITY = 10000
# 由 POLICY_NAME 按 _slug 规则生成，修改 POLICY_NAME 时需同步调整
# 分片编号使用 4 位补零，从 0001 开始：Gateway_Adblock_List_0001、0002...
LIST_PREFIX = "Gateway_Adblock_List_"
# 手动清理模式必须输入该确认短语，防止误触发删除
CLEANUP_CONFIRM_PHRASE = "DELETE_ADBLOCK"

# Hagezi 与 anti-AD 的版本头格式
VERSION_HEADERS = ("# Version:", "#VER=")
# 从策略描述中提取版本信息
VERSION_RE = re.compile(r",\s*Version:\s*(.+)$")
LAYOUT_RE = re.compile(r"Layout:\s*chunk=(\d+),\s*max_lists=(\d+)")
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
    rebuild: bool = False
    check_versions: bool = True
    mode: str = "sync"
    cleanup_confirm: str = ""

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

        mode = os.environ.get("SYNC_MODE", "sync").strip().lower() or "sync"
        if mode not in ("sync", "cleanup"):
            raise SystemExit(f"环境变量 SYNC_MODE 仅支持 sync 或 cleanup，当前值: {mode}")

        return cls(
            token=token,
            account_id=account_id,
            timeout=timeout,
            concurrency=concurrency,
            chunk_size=chunk_size,
            max_lists=max_lists,
            rebuild=_env_bool("SYNC_REBUILD", False),
            check_versions=_env_bool("SYNC_CHECK_VERSIONS", True),
            mode=mode,
            cleanup_confirm=os.environ.get("SYNC_CLEANUP_CONFIRM", "").strip(),
        )


@dataclass(frozen=True)
class Source:
    """一个上游域名源；urls 按顺序尝试，第一个可用地址即停止。"""

    name: str
    urls: tuple[str, ...]


# 上游配置文件固定放在脚本同目录下
SOURCES_FILE = Path(__file__).with_name("sources.yml")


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
        if not isinstance(name, str) or not name.strip():
            raise CloudflareAPIError(f"{path}: sources 第 {index} 项缺少有效的 name")
        name = name.strip()
        if ";" in name or "=" in name:
            raise CloudflareAPIError(f"{path}: 源名称不能包含 ';' 或 '=': {name}")
        if not isinstance(urls, list) or not urls or not all(isinstance(url, str) for url in urls):
            raise CloudflareAPIError(f"{path}: 源 {name} 必须配置非空的 urls 列表")
        cleaned = [url.strip() for url in urls]
        if any(not url.startswith(("http://", "https://")) for url in cleaned):
            raise CloudflareAPIError(f"{path}: 源 {name} 的 urls 仅支持 http/https 地址")
        sources.append(Source(name=name, urls=tuple(cleaned)))
    return tuple(sources)


# ── 上游纯文本列表读取（少量请求，保持同步实现） ─────────────────────────────


def download_source(bl: Source, timeout: int) -> Optional[str]:
    """依次尝试主地址与备用地址，返回列表全文。"""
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
    """流式读取列表头部，只取版本号，避免下载整份列表。"""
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


def validate_sources(sources: Sequence[Source]) -> None:
    """校验上游配置：名称唯一，且每个源至少配置一个地址。"""
    names = [source.name for source in sources]
    duplicated = sorted({name for name in names if names.count(name) > 1})
    if duplicated:
        raise CloudflareAPIError(f"sources.yml 存在重复的源名称: {', '.join(duplicated)}")
    empty = [source.name for source in sources if not source.urls]
    if empty:
        raise CloudflareAPIError(f"sources.yml 中以下源未配置地址: {', '.join(empty)}")


def load_targets(config: Config, sources: Sequence[Source]) -> tuple[list[str], dict[str, str]]:
    """并发下载全部上游并合并去重，返回排序后的域名与各源版本号。"""
    validate_sources(sources)
    log.info("开始并发下载 %s 个上游源...", len(sources))
    with ThreadPoolExecutor(max_workers=max(1, len(sources))) as pool:
        futures = [pool.submit(download_source, source, config.timeout) for source in sources]
        contents = [future.result() for future in futures]
    log.info("上游下载完成，开始解析与合并...")

    merged: set[str] = set()
    versions: dict[str, str] = {}
    for bl, content in zip(sources, contents):
        if content is None:
            raise CloudflareAPIError(f"{bl.name}: 所有上游地址均不可用")
        domains, version = parse_source(content)
        versions[bl.name] = version or "unknown"
        log.info("%s: %s 个域名，版本 %s", bl.name, f"{len(domains):,}", versions[bl.name])
        if not domains:
            raise CloudflareAPIError(f"{bl.name}: 源内容为空，中止同步以防误删")
        merged.update(domains)
    log.info("合并去重后共 %s 个域名", f"{len(merged):,}")
    sorted_domains = sorted(merged)
    if config.max_lists > 0:
        limit = config.max_lists * config.chunk_size
        if len(sorted_domains) > limit:
            dropped = sorted_domains[limit:]
            log.warning(
                "域名总数 %s 超过上限 %s（SYNC_MAX_LISTS=%s × SYNC_CHUNK_SIZE=%s），"
                "按字典序保留前 %s 个，丢弃 %s 个域名（示例: %s）",
                f"{len(sorted_domains):,}", f"{limit:,}", config.max_lists,
                config.chunk_size, f"{limit:,}", f"{len(dropped):,}",
                ", ".join(dropped[:5]),
            )
            sorted_domains = sorted_domains[:limit]
    return sorted_domains, versions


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
                    versions: dict[str, str], chunk_size: int, max_lists: int) -> str:
    names = " + ".join(source.name for source in sources)
    return (
        f"Block domains from {names} ({list_count} lists, {domain_count} domains), "
        f"Layout: chunk={chunk_size}, max_lists={max_lists}, "
        f"Version: {encode_versions(versions)}"
    )


def decode_layout(description: Optional[str]) -> Optional[tuple[int, int]]:
    match = LAYOUT_RE.search(description or "")
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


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

    policy = next((rule for rule in rules if rule["name"] == POLICY_NAME), None)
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

    expected_layout = (config.chunk_size, config.max_lists)
    actual_layout = decode_layout(policy.get("description"))
    if actual_layout != expected_layout:
        return f"分片配置变化 {actual_layout} -> {expected_layout}", versions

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


def _chunk_number(lst: dict) -> int:
    suffix = lst["name"][len(LIST_PREFIX):]
    return int(suffix) if suffix.isdigit() else 999_999


async def delete_lists(api: GatewayAPI, lists: Sequence[dict]) -> int:
    """尽力删除列表；残留空列表无害，部分失败只记录警告。"""
    if not lists:
        return 0
    total = len(lists)
    log.info("开始删除 %s 个列表...", total)
    progress_step = max(1, total // 10)
    done = deleted = 0

    async def remove(lst: dict) -> bool:
        nonlocal done, deleted
        ok = False
        try:
            await api.delete_list(lst["id"])
            ok = True
        except Exception as exc:
            log.warning("删除列表失败 (%s): %s", lst.get("name", lst["id"]), exc)
        done += 1
        if ok:
            deleted += 1
        if total >= 10 and (done % progress_step == 0 or done == total):
            log.info("删除列表进度: %s/%s（成功 %s）", done, total, deleted)
        return ok

    results = await asyncio.gather(*(remove(lst) for lst in lists))
    return sum(1 for ok in results if ok)


async def create_lists(api: GatewayAPI, parts: Sequence[Sequence[str]],
                       first_number: int, total_hint: int) -> list[str]:
    """按分片批量创建列表；任一片失败即中止，避免策略引用不完整数据。"""
    if not parts:
        return []
    total = len(parts)
    log.info("开始创建 %s 个分片列表...", total)
    progress_step = max(1, total // 10)
    completed = 0

    async def create(offset: int, part: Sequence[str]) -> str:
        nonlocal completed
        number = first_number + offset
        try:
            return await api.create_list(
                f"{LIST_PREFIX}{number:04d}",
                f"{POLICY_NAME} chunk {number:04d}/{total_hint:04d}",
                part,
            )
        finally:
            completed += 1
            if total >= 10 and (completed % progress_step == 0 or completed == total):
                log.info("创建分片进度: %s/%s", completed, total)

    results = await asyncio.gather(
        *(create(offset, part) for offset, part in enumerate(parts)), return_exceptions=True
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
    total = len(jobs)
    log.info("开始更新 %s 个分片...", total)
    progress_step = max(1, total // 10)
    completed = 0

    async def patch_one(list_id: str, patch: dict) -> None:
        nonlocal completed
        try:
            await api.patch_list(list_id, patch["remove"], patch["append"])
        finally:
            completed += 1
            if total >= 10 and (completed % progress_step == 0 or completed == total):
                log.info("分片更新进度: %s/%s", completed, total)

    results = await asyncio.gather(
        *(patch_one(list_id, patch) for list_id, patch in jobs),
        return_exceptions=True,
    )
    failures = [result for result in results if isinstance(result, BaseException)]
    if failures:
        raise CloudflareAPIError(f"{len(failures)}/{len(jobs)} 个列表更新失败: {failures[0]}")
    removed = sum(len(patch["remove"]) for _, patch in jobs)
    added = sum(len(patch["append"]) for _, patch in jobs)
    return len(jobs), removed, added


async def cleanup_stale(api: GatewayAPI, lists: Sequence[dict],
                        rules: Sequence[dict]) -> tuple[bool, int]:
    """清理未被任何策略引用的孤儿分片，返回 (是否有删除成功, 失败数量)。"""
    log.info("检查孤儿分片...")
    # 任何策略（含用户自定义策略）引用的列表都保留；Cloudflare 列表 ID 带连字符
    referenced: set[str] = set()
    for rule in rules:
        referenced.update(re.findall(r"\$([\w-]+)", str(rule.get("traffic", ""))))
    orphans = [
        lst for lst in lists
        if lst["name"].startswith(LIST_PREFIX) and lst["id"] not in referenced
    ]
    if not orphans:
        log.info("未发现孤儿分片")
        return False, 0
    log.info("删除孤儿分片 %s 个", len(orphans))
    deleted = await delete_lists(api, orphans)
    return deleted > 0, len(orphans) - deleted


async def cleanup_all(api: GatewayAPI, rules: Sequence[dict],
                      lists: Sequence[dict]) -> int:
    """删除本脚本管理的策略与全部分片列表，返回失败项数量。"""
    failures = 0
    policy = next((rule for rule in rules if rule["name"] == POLICY_NAME), None)
    if policy:
        log.info("删除策略: %s", POLICY_NAME)
        try:
            await api.delete_rule(policy["id"])
            log.info("已删除策略: %s", POLICY_NAME)
        except CloudflareAPIError as exc:
            log.error("删除策略失败: %s", exc)
            failures += 1
    else:
        log.info("策略 %s 不存在，跳过", POLICY_NAME)

    owned = [lst for lst in lists if lst["name"].startswith(LIST_PREFIX)]
    if not owned:
        log.info("未发现 %s* 列表", LIST_PREFIX)
        return failures
    deleted = await delete_lists(api, owned)
    log.info("已删除列表 %s/%s", deleted, len(owned))
    return failures + (len(owned) - deleted)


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
        "description": describe_policy(
            sources, len(list_ids), domain_count, versions, config.chunk_size, config.max_lists
        ),
        "enabled": True,
        "filters": ["dns"],
        "name": POLICY_NAME,
        "precedence": POLICY_PRIORITY,
        "traffic": traffic,
    }
    existing = next((rule for rule in rules if rule["name"] == POLICY_NAME), None)
    if existing:
        log.info("更新策略 %s: %s 个分片，%s 个域名", POLICY_NAME, len(list_ids), f"{domain_count:,}")
        await api.update_rule(existing["id"], payload)
    else:
        log.info("创建策略 %s: %s 个分片，%s 个域名", POLICY_NAME, len(list_ids), f"{domain_count:,}")
        await api.create_rule(payload)
    log.info("策略 %s 已生效", POLICY_NAME)


async def sync(api: GatewayAPI, config: Config, cached_lists: Sequence[dict],
               cached_rules: Sequence[dict], sources: Sequence[Source]) -> tuple[int, int]:
    """拉取全部上游，按需全量重建或增量同步。"""
    target, versions = load_targets(config, sources)
    log.info("目标域名 %s 个，分片大小 %s", f"{len(target):,}", config.chunk_size)
    existing = sorted(
        (lst for lst in cached_lists if lst["name"].startswith(LIST_PREFIX)),
        key=_chunk_number,
    )
    log.info("发现 %s 个现有分片列表", len(existing))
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
    policy = next((rule for rule in known if rule["name"] == POLICY_NAME), None)
    if policy:
        log.info("删除旧策略: %s", POLICY_NAME)
        try:
            await api.delete_rule(policy["id"])
            known = [rule for rule in known if rule["id"] != policy["id"]]
        except CloudflareAPIError as exc:
            log.warning("删除旧策略失败: %s", exc)

    await delete_lists(api, existing)
    parts = chunks(target, chunk_size)
    new_ids = await create_lists(api, parts, first_number=1, total_hint=len(parts))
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
        total = len(existing)
        log.info("读取现有 %s 个分片内容...", total)
        progress_step = max(1, total // 10)
        completed = 0

        async def read_items(lst: dict) -> list[str]:
            nonlocal completed
            try:
                return await api.list_items(lst["id"])
            finally:
                completed += 1
                if total >= 10 and (completed % progress_step == 0 or completed == total):
                    log.info("读取分片进度: %s/%s", completed, total)

        contents = await asyncio.gather(*(read_items(lst) for lst in existing))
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
        numbers = [_chunk_number(lst) for lst in existing]
        last = max((num for num in numbers if num < 999_999), default=0)
        parts = chunks(to_add, chunk_size)
        new_ids = await create_lists(api, parts, first_number=last + 1,
                                     total_hint=last + len(parts))

    # 6. 先更新策略（移除对空分片的引用），再删除被排空的分片
    survivors = [lst["id"] for lst in existing if capacity.get(lst["id"], 0) > 0]
    emptied = [lst for lst in existing if capacity.get(lst["id"], 0) == 0]
    final_ids = survivors + new_ids

    await upsert_policy(api, final_ids, len(target), rules, versions, sources, config)
    deleted = await delete_lists(api, emptied)
    log.info("同步完成: %s 个分片 (+%s 新建, -%s 删除)", len(final_ids), len(new_ids), deleted)
    return len(target), len(final_ids)


# ── 入口 ─────────────────────────────────────────────────────────────────────


async def run_cleanup(config: Config) -> int:
    """手动清理模式：确认短语匹配后删除本脚本的策略与全部列表。"""
    if config.cleanup_confirm != CLEANUP_CONFIRM_PHRASE:
        log.error("清理模式需要设置 SYNC_CLEANUP_CONFIRM=%s", CLEANUP_CONFIRM_PHRASE)
        return 1

    log.info("开始清理模式: 策略 %s 与 %s* 列表", POLICY_NAME, LIST_PREFIX)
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
        failures = await cleanup_all(api, rules, lists)
    if failures:
        log.error("清理完成但仍有 %s 项失败，请查看日志", failures)
        return 1
    log.info("清理完成：已删除策略 %s 与全部 %s* 列表，下次同步将重新创建", POLICY_NAME, LIST_PREFIX)
    return 0


async def main() -> int:
    config = Config.from_env()
    if config.mode == "cleanup":
        return await run_cleanup(config)
    try:
        sources = load_sources()
        validate_sources(sources)
    except CloudflareAPIError as exc:
        log.error("%s", exc)
        return 1
    started = time.time()
    log.info("Gateway 同步开始: rebuild=%s check_versions=%s concurrency=%s chunk_size=%s",
             config.rebuild, config.check_versions, config.concurrency, config.chunk_size)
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
        cleanup_changed, cleanup_failures = await cleanup_stale(api, lists, rules)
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
