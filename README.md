# Cloudflare Gateway Adblock Sync

通过独立的同步脚本与清理脚本，按 `sources.yml` 中来源声明顺序将 `Hagezi Pro`、`Manual`、`anti-AD` 依次合并去重后，同步为 Cloudflare Gateway 的域名列表与一条拦截策略。

- 顺序即优先级：第一个来源为基础列表，后续来源仅追加未重合域名，重合域名舍弃
- 策略：`SYNC_NAME`（默认 `auto_adblock`），优先级 `10000`
- 列表：`{SYNC_NAME}_list_{4 位编号}`，默认 `auto_adblock_list_0001`、`auto_adblock_list_0002` …
- 所有来源共用一个去重列表池；默认按版本头判断是否需要同步
- 同步前自动清理未被任何策略引用的孤儿分片；另提供独立的手动清理 workflow

## 文件说明

| 文件                              | 作用                                |
| ------------------------------- | --------------------------------- |
| `sync.py`                       | 同步脚本：下载合并去重、版本判定、差异更新、孤儿分片清理      |
| `cleanup.py`                    | 清理脚本：确认后删除本脚本管理的策略与列表             |
| `sources.yml`                   | 来源配置（远程 `urls` 或本地 `file`，顺序即优先级） |
| `manual_domains.txt`            | 手动维护的拦截域名列表（每行一个域名，空文件即空列表）       |
| `.github/workflows/sync.yml`    | **Sync Adblock**：定时与手动同步          |
| `.github/workflows/cleanup.yml` | **Cleanup Adblock**：仅手动清理（需确认短语）  |
| `requirements.txt`              | 锁定的 Python 依赖版本                   |
| `README.md`                     | 本使用说明                             |

## 前置条件

1. Cloudflare 账号与 API Token（权限 `Zero Trust Edit`，API 文档称 `Zero Trust Write`）。
2. GitHub 仓库启用 Actions，并配置下文 Secrets / Variables。
3. 核对 Cloudflare Gateway 列表配额（以账号实际为准）：
   - 单列表条目：标准版 `1,000` / 企业版 `5,000`；账号列表数文档默认 `100`
   - 当前 `Hagezi Pro`（240,778）+ `anti-AD`（112,191）并集去重后 **291,391** 个域名：  
     `SYNC_CHUNK_SIZE=1000` → `292` 个列表；`5000` → `59` 个列表

## 获取 Cloudflare 凭据

### 1. `CF_ACCOUNT_ID`（Account ID）

1. 登录 <https://dash.cloudflare.com>，多账号时先在左上角切换到目标账号。
2. 打开 **Manage Account → Account Home**（旧版可在 **Workers & Pages** 或任意域名 Overview 页）。
3. 右侧栏 **Account ID** 点击复制（32 位十六进制字符串）；也可从地址栏 `dash.cloudflare.com/<Account ID>/...` 读取。
4. 保存为 GitHub Secret `CF_ACCOUNT_ID`，不要带空格或换行。

### 2. `CF_API_TOKEN`（API Token）

1. 打开 <https://dash.cloudflare.com/profile/api-tokens>（头像 → My Profile / Settings → API Tokens）。账户级令牌路径为 **Manage Account → Account API tokens**（需超级管理员），两者均可用。
2. 点击 **Create Token** → **Start from scratch（自定义令牌）**，名称例如 `adblock-gateway`。
3. 权限：**Account → Zero Trust → Edit**（即 `Zero Trust Write`），资源 **Include → 你的账号**；不需要 Zone 权限。  
   过期时间与 IP 过滤按需设置（GitHub runner 出口 IP 不固定，IP 过滤建议留空）。
4. **Continue to summary → Create Token**，立即复制令牌（仅显示一次），保存为 GitHub Secret `CF_API_TOKEN`。

### 3. 验证

```bash
curl -sS "https://api.cloudflare.com/client/v4/user/tokens/verify" \
  -H "Authorization: Bearer $CF_API_TOKEN"

curl -sS "https://api.cloudflare.com/client/v4/accounts/$CF_ACCOUNT_ID/gateway/lists?per_page=1" \
  -H "Authorization: Bearer $CF_API_TOKEN"
```

第二条返回 `success: true` 即凭据与权限正确；`401/403` 时检查是否具备 `Zero Trust Edit`、Account ID 是否同账号。

## 仓库配置

进入 `Settings → Secrets and variables → Actions`。

### Secrets（必填）

| 名称              | 说明                    |
| --------------- | --------------------- |
| `CF_API_TOKEN`  | Cloudflare API Token  |
| `CF_ACCOUNT_ID` | Cloudflare Account ID |

### Variables（可选，未配置或留空使用默认值）

| 名称                    | 默认值            | 说明                                                                                                            |
| --------------------- | -------------- | ------------------------------------------------------------------------------------------------------------- |
| `SYNC_NAME`           | `auto_adblock` | 策略名与列表前缀基名：策略 `{SYNC_NAME}`、列表 `{SYNC_NAME}_list_0001`…；不能含空白、不能以下划线结尾、长度 ≤ 40                                |
| `SYNC_CHUNK_SIZE`     | `1000`         | 每个列表的域名数量，范围 `1`–`5000`（修改后建议配合一次 `SYNC_REBUILD=true`）                                                        |
| `SYNC_MAX_LISTS`      | `0`            | 允许生成的列表数量上限，`0` 不限制；按来源顺序先到先得，达到 `SYNC_MAX_LISTS × SYNC_CHUNK_SIZE` 后舍弃后续域名/跳过后续来源下载并输出 WARNING；修改该值会自动触发一次同步 |
| `SYNC_TIMEOUT`        | `30`           | 单次 HTTP 请求超时（秒），必须 > 0                                                                                        |
| `SYNC_CONCURRENCY`    | `5`            | 并发 API 请求数，必须 > 0                                                                                             |
| `SYNC_CHECK_VERSIONS` | `true`         | `true` 按上游版本头决定是否同步；`false` 每次运行都同步                                                                           |
| `SYNC_REBUILD`        | `false`        | `true` 时删除现有策略与分片并全量重建                                                                                        |

布尔值支持 `true/false`、`1/0`、`yes/no`、`on/off`。

## 工作流说明

两个 workflow 共用 `concurrency: adblock-gateway`，不会同时执行。

### Sync Adblock（`.github/workflows/sync.yml`）

- 定时 `cron: '30 3,11,19 * * *'`（UTC 03:30/11:30/19:30，对应 Hagezi mirror 每日 03:00/11:00/19:00 UTC 构建，并覆盖 anti-AD 约每 3 天 18:30 UTC 的更新）
- 手动 `Actions → Sync Adblock → Run workflow`（无输入项）
- `ubuntu-latest` + Python `3.14`，超时 `30` 分钟；步骤：checkout → setup-python → `pip install -r requirements.txt` → `python -u sync.py`
- 环境变量：`CF_API_TOKEN`、`CF_ACCOUNT_ID` 及全部 `SYNC_*` Variables

> 定时任务使用 UTC 且可能延迟，workflow 需在默认分支。  
> 全量重建：临时设 `SYNC_REBUILD=true` 手动运行一次 Sync Adblock，完成后改回 `false`。  
> 修改 `SYNC_CHUNK_SIZE` 后配合一次 `SYNC_REBUILD=true` 重组分片。

### Cleanup Adblock（`.github/workflows/cleanup.yml`）

仅手动触发，表单只有确认输入：

1. `Actions → Cleanup Adblock → Run workflow`。
2. `confirm` 输入 `DELETE_ADBLOCK`（区分大小写）。
3. job `Cleanup Adblock` 运行 `python -u cleanup.py`。

- 先删除策略 `SYNC_NAME`，再删除前缀 `{SYNC_NAME}_list_` 的全部列表；不触碰其它自定义策略/列表
- 环境变量仅 `CF_API_TOKEN`、`CF_ACCOUNT_ID`、`SYNC_NAME`、`CLEANUP_CONFIRM`，其余用默认值
- 确认短语不匹配时在调用任何 API 前退出 `1`；删除失败返回 `1`
- 清理后防护失效，直到下一次同步重新创建
- 本地清理：`CLEANUP_CONFIRM=DELETE_ADBLOCK python cleanup.py`

## 上游数据源

配置位于 `sources.yml`（与脚本同目录），**列表顺序即优先级**（第一个为基础列表），默认：

- `Hagezi Pro`：`https://hagezi-mirror.dnsbunker.org/wildcard/pro-onlydomains.txt` 及 GitHub、GitLab、jsDelivr 镜像
- `Manual`：本地文件 `manual_domains.txt`（位于第 2 顺位，优先级高于 anti-AD）
- `anti-AD`：`https://anti-ad.net/domains.txt` 及 GitHub、jsDelivr、Fastly 镜像

```yaml
sources:
  - name: Hagezi Pro
    urls:
      - https://hagezi-mirror.dnsbunker.org/wildcard/pro-onlydomains.txt
      - https://raw.githubusercontent.com/hagezi/dns-blocklists/main/wildcard/pro-onlydomains.txt
  - name: Manual
    file: manual_domains.txt
  - name: anti-AD
    urls:
      - https://anti-ad.net/domains.txt
      - https://raw.githubusercontent.com/privacy-protection-tools/anti-AD/master/anti-ad-domains.txt
```

- `sources` 非空；`name` 非空且唯一、不能含 `;` 或 `=`；每个来源在 `urls`（http/https 地址列表，按顺序回退）与 `file`（同目录相对路径）中二选一
- 本地 `file` 不要求版本头，脚本用文件内容 SHA256 前 12 位作为版本写入策略描述；文件修改后自动识别并同步
- **空文件即空列表**：`manual_domains.txt` 为空（或仅注释）时视为手动清单为空，同步会移除仅来自 Manual 的域名；远程来源为空仍会中止同步
- 顺序即优先级：`Manual` 放在 `Hagezi Pro` 之后、`anti-AD` 之前，达到上限时优先保留 Hagezi 与 Manual，anti-AD 尾部可能被丢弃
- 列表内容：每行一个根域名，支持 `#` 注释；域名统一转小写去重；远程来源支持版本头 `# Version: X` 与 `#VER=X`  
  |  |  |  |  
  | --- | --- | --- |
- 不支持 AdGuard / hosts / dnsmasq 语法（`||a.com^`、`*.a.com`、`0.0.0.0 a.com` 等）
- 脚本启动时校验 `sources.yml`（含本地文件存在性），错误会以中文提示退出 `1`

## 同步逻辑

1. 读取环境变量与 `sources.yml`，校验配置
2. 获取现有 Gateway rules/lists
3. 清理孤儿分片：前缀 `{SYNC_NAME}_list_` 且未被任何策略引用的列表会被删除，失败计入退出码
4. 判断是否同步：`SYNC_REBUILD=true` / 禁用版本检查 / 策略不存在 / 优先级不符 / 列表上限变化 / 任一源版本变化
5. 同步：
   - 按 `sources.yml` 顺序逐个读取并解析来源；第一个来源作为基础列表，后续来源中已在集合内的域名记为重合舍弃、未重合的加入集合
   - 远程来源不可用或为空立即中止；本地 Manual 文件允许为空（视为空列表），其版本取内容哈希
   - 达到 `SYNC_MAX_LISTS × SYNC_CHUNK_SIZE` 上限后，当前来源剩余未重合域名舍弃，后续来源不再读取列表数据（仅取版本保持版本映射）并输出 WARNING（含丢弃/跳过统计与示例）
   - 每个来源输出统计：输入数量、重合舍弃、新增、超限舍弃；最后对保留的域名全局排序后分片
   - 与现有分片做差异并通过 PATCH 增删；跨分片重复域名保留首次归属并清理其余副本
   - 目标减少时排空多余分片，分片数收敛到 `ceil(域名数 / SYNC_CHUNK_SIZE)`
   - 必要时新建分片（失败自动回滚已建分片并提示配额问题）
   - 先更新策略引用，再删除被排空的分片
   - 将各源版本映射与 `Limit: max_lists=...` 写入策略描述（列表上限变化时也会触发同步）

策略描述示例：

```
Block domains from Hagezi Pro + Manual + anti-AD (292 lists, 291391 domains), Limit: max_lists=0, Version: Hagezi Pro=2026.1225.0307.08;Manual=9f3a1c2b7d10;anti-AD=20261223072444
```

多个来源更新不同步时，每次同步都按顺序重新读取全部来源合并，不会因某源未更新而丢域名。

## 本地运行

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt

export CF_API_TOKEN="your-token"
export CF_ACCOUNT_ID="your-account-id"
# 可选：SYNC_NAME / SYNC_CHUNK_SIZE / SYNC_MAX_LISTS / SYNC_TIMEOUT / SYNC_CONCURRENCY / SYNC_CHECK_VERSIONS / SYNC_REBUILD

python -u sync.py
echo $?
```

## 退出码与故障排查

| 退出码 | 含义                         |
| --- | -------------------------- |
| `0` | 成功或上游版本未变化                 |
| `1` | 配置错误、上游不可用/为空、API 失败、清理失败等 |

| 现象                                                                  | 排查                                                                                     |
| ------------------------------------------------------------------- | -------------------------------------------------------------------------------------- |
| `缺少环境变量: ...` / `CF_ACCOUNT_ID 应为 32 位十六进制` / `CF_API_TOKEN 不能包含空白` | 重新配置 Secrets，确保非空、无空格换行、不是 Zone ID                                                     |
| `SYNC_* 必须为整数/true 或 false` / `SYNC_NAME` 校验错误                      | 检查 Repository Variables，留空即用默认值                                                        |
| `sources.yml` 相关错误                                                  | 检查 YAML 缩进、`sources` 非空、`name` 唯一、`urls` 为 http/https，或 `file` 为存在的同目录相对路径             |
| HTTP `401/403`                                                      | 检查 Token 权限是否 `Zero Trust Edit`、Account ID 是否一致                                        |
| `2017 Maximum number of lists reached`                              | 账号列表配额不足：清理旧列表/提升配额；或确认单列表上限后调大 `SYNC_CHUNK_SIZE`（企业版 5000 条/列表）                       |
| `已达到列表上限 ...`（WARNING）                                              | 触发 `SYNC_MAX_LISTS` 上限，按来源顺序保留基础列表优先；被丢弃/跳过的来源域名不再拦截；可调大 `SYNC_CHUNK_SIZE`、减少上游来源或提高上限 |
| `策略表达式长度 ... 超过 140000`                                             | 调大 `SYNC_CHUNK_SIZE` 减少分片数                                                             |
| 版本未变化但没有同步                                                          | 确认上游是否更新版本号；强制同步用 `SYNC_REBUILD=true` 或 `SYNC_CHECK_VERSIONS=false`                    |
| 孤儿清理失败退出 1                                                          | 查看日志；被其它策略引用的列表会自动保留                                                                   |

## 资源命名与边界

- 仅管理：策略 `name == SYNC_NAME`；列表名以 `{SYNC_NAME}_list_` 开头（默认 `auto_adblock` / `auto_adblock_list_0001` …）
- 不删除/修改其它自定义策略与列表；被其它策略引用的本前缀列表在孤儿清理时保留
- 存在旧命名资源（非当前 `SYNC_NAME`）需另行清理
- 版本检测依赖上游版本头；上游改内容不改版本号时需手动强制同步
- `SYNC_REBUILD=true` 为高影响操作，仅在手动排障时使用

## 许可与致谢

原脚本作者：SeriousHoax（MIT License）；本脚本在其思路基础上重构为多源合并、增量同步与同步/清理分离方案。
