"""手动清理脚本：删除策略与指定前缀的全部分片列表。

使用环境变量：
- CF_API_TOKEN / CF_ACCOUNT_ID：Cloudflare 凭据
- CLEANUP_CONFIRM：必须等于 DELETE_ADBLOCK 才会执行删除
- SYNC_NAME：策略名与列表前缀的基名，默认 auto_adblock
  （策略名 auto_adblock，列表前缀 auto_adblock_list_）
- SYNC_TIMEOUT / SYNC_CONCURRENCY：可选，默认 30 秒 / 5

清理完成后，下一次同步会重新创建策略与分片。
"""

from __future__ import annotations

import asyncio
import os
import sys

import aiohttp

from sync import (
    CloudflareAPIError,
    Config,
    GatewayAPI,
    delete_lists,
    log,
)

CLEANUP_CONFIRM_PHRASE = "DELETE_ADBLOCK"


async def cleanup_all(api: GatewayAPI, rules: list[dict], lists: list[dict],
                      policy_name: str, list_prefix: str) -> int:
    """先删策略，再删前缀匹配的列表，返回失败项数量。"""
    failures = 0
    policy = next((rule for rule in rules if rule["name"] == policy_name), None)
    if policy:
        log.info("删除策略: %s", policy_name)
        try:
            await api.delete_rule(policy["id"])
            log.info("已删除策略: %s", policy_name)
        except CloudflareAPIError as exc:
            log.error("删除策略失败: %s", exc)
            failures += 1
    else:
        log.info("策略 %s 不存在，跳过", policy_name)

    owned = [lst for lst in lists if lst["name"].startswith(list_prefix)]
    if not owned:
        log.info("未发现 %s* 列表", list_prefix)
        return failures
    deleted = await delete_lists(api, owned)
    log.info("已删除列表 %s/%s", deleted, len(owned))
    return failures + (len(owned) - deleted)


async def main() -> int:
    config = Config.from_env()
    confirm = os.environ.get("CLEANUP_CONFIRM", "").strip()
    if confirm != CLEANUP_CONFIRM_PHRASE:
        log.error("清理需要设置环境变量 CLEANUP_CONFIRM=%s", CLEANUP_CONFIRM_PHRASE)
        return 1

    log.info("开始清理: 策略 %s 与 %s* 列表", config.name, config.list_prefix)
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
        failures = await cleanup_all(api, rules, lists, config.name, config.list_prefix)

    if failures:
        log.error("清理完成但仍有 %s 项失败，请查看日志", failures)
        return 1
    log.info("清理完成：已删除策略 %s 与全部 %s* 列表，下次同步将重新创建",
             config.name, config.list_prefix)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
